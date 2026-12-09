"""Бизнес-логика витрины Telegram-бота: резерв, счёт, оплата, выдача."""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app import db
from app import xrocket
from app.models import Account, ShopOrder, ShopSetting, ShopWebhookEvent

# Как глубоко в прошлое заглядывать при сверке заказов с xRocket.
RECONCILE_WINDOW_DAYS = 14


def reserve_seconds():
    return current_app.config["SHOP_RESERVE_MINUTES"] * 60


def is_enabled(user_id):
    setting = db.session.get(ShopSetting, user_id)
    return bool(setting and setting.enabled and current_app.config.get("TELEGRAM_BOT_TOKEN"))


def showcase(owner_ids=None):
    """Аккаунты, готовые к продаже: витрина включена, есть цена и куки, не продан."""
    stmt = select(Account).where(
        Account.for_sale.is_(True),
        Account.sold.is_(False),
        Account.sold_price.is_not(None),
        Account.cookies_text.is_not(None),
    )
    if owner_ids is not None:
        stmt = stmt.where(Account.created_by.in_(owner_ids))
    accounts = db.session.scalars(
        stmt.order_by(Account.sold_price.asc(), Account.reg_date.desc())
    ).all()
    return [a for a in accounts if a.shop_ready and not has_active_order(a.id)]


def has_active_order(account_id):
    now = datetime.utcnow()
    return db.session.scalar(
        select(ShopOrder.id).where(
            ShopOrder.account_id == account_id,
            ShopOrder.status.in_([ShopOrder.PENDING, ShopOrder.PAID, ShopOrder.FAILED]),
            ShopOrder.expires_at > now - timedelta(days=1),
        ).limit(1)
    ) is not None


def active_order(account_id):
    now = datetime.utcnow()
    return db.session.scalar(
        select(ShopOrder).where(
            ShopOrder.account_id == account_id,
            ShopOrder.status == ShopOrder.PENDING,
            ShopOrder.expires_at > now,
        ).order_by(ShopOrder.id.desc()).limit(1)
    )


def create_order(account_id, *, tg_user_id, tg_username):
    """Атомарный резерв аккаунта и создание счёта в xRocket.

    Возвращает ShopOrder. Бросает LookupError, если аккаунт недоступен.
    """
    account = db.session.scalars(
        select(Account).where(Account.id == account_id).with_for_update()
    ).first()
    if account is None or not account.shop_ready or account.sold:
        raise LookupError("Аккаунт недоступен для покупки")
    if has_active_order(account.id):
        raise LookupError("Аккаунт уже зарезервирован")

    seconds = reserve_seconds()
    order = ShopOrder(
        account_id=account.id,
        client_order_id=f"ord_{secrets.token_hex(8)}",
        status=ShopOrder.PENDING,
        amount=float(account.sold_price),
        currency=current_app.config["XROCKET_ASSET"],
        tg_user_id=str(tg_user_id),
        tg_username=tg_username,
        expires_at=datetime.utcnow() + timedelta(seconds=seconds),
    )
    db.session.add(order)
    db.session.flush()

    try:
        invoice = xrocket.create_invoice(
            client_invoice_id=order.client_order_id,
            amount=order.amount,
            currency=order.currency,
            description=f"Account #{account.id}",
            expires_in_ms=seconds * 1000,
            tg_user_id=tg_user_id,
            tg_username=tg_username,
        )
    except xrocket.XRocketError as error:
        db.session.rollback()
        raise LookupError(f"Не удалось создать счёт: {error}") from error

    order.xrocket_invoice_id = invoice.invoice_id
    order.pay_link = invoice.bot_link
    db.session.commit()
    return order


def ensure_invoice(order):
    """Ссылка на оплату для экрана «Мои заказы».

    Счёт в xRocket мог не создаться (сеть/ошибка API) — тогда order.pay_link
    пуст, и покупатель видит бронь без кнопки «Оплатить». Здесь пробуем
    выпустить счёт ещё раз, не создавая новую бронь. Возвращает ссылку или
    None, если заказ уже не ждёт оплаты.
    """
    if order.status != ShopOrder.PENDING:
        return order.pay_link
    if order.pay_link:
        return order.pay_link
    seconds = max(60, int((order.expires_at - datetime.utcnow()).total_seconds()))
    try:
        invoice = xrocket.create_invoice(
            client_invoice_id=order.client_order_id,
            amount=order.amount,
            currency=order.currency,
            description=f"Account #{order.account_id}",
            expires_in_ms=seconds * 1000,
            tg_user_id=order.tg_user_id,
            tg_username=order.tg_username,
        )
    except xrocket.XRocketError as error:
        current_app.logger.warning(
            "повторный счёт %s не создан: %s", order.client_order_id, error
        )
        return None
    order.xrocket_invoice_id = invoice.invoice_id
    order.pay_link = invoice.bot_link
    db.session.commit()
    return order.pay_link


def expire_stale_orders():
    """Снимает резерв у неоплаченных заказов после истечения срока.

    xRocket никогда не присылает webhook об истечении счёта, поэтому решение
    принимается здесь. Перед отменой счёт сверяется с xRocket: если оплата всё
    же прошла (а событие не долетело), заказ становится оплаченным, а не
    просроченным.
    """
    now = datetime.utcnow()
    stale = db.session.scalars(
        select(ShopOrder).where(ShopOrder.status == ShopOrder.PENDING, ShopOrder.expires_at <= now)
    ).all()
    for order in stale:
        if _remote_status(order) == "paid":
            _mark_paid(order)
            continue
        order.status = ShopOrder.EXPIRED
        _cancel_remote(order)
    if stale:
        db.session.commit()
    return len(stale)


def reconcile_orders(limit=20):
    """Возвращает оплаченные, но «потерянные» заказы в оборот выдачи.

    Спасает от двух дыр: webhook не дошёл (ошибка nginx/секрета/рестарта) и
    заказ уже успели пометить expired/cancelled старым кодом. Заказ, по которому
    xRocket говорит «paid», помечается оплаченным и выдаётся обычным путём.
    """
    since = datetime.utcnow() - timedelta(days=RECONCILE_WINDOW_DAYS)
    candidates = db.session.scalars(
        select(ShopOrder)
        .where(
            ShopOrder.status.in_([ShopOrder.PENDING, ShopOrder.EXPIRED, ShopOrder.CANCELLED]),
            ShopOrder.created_at >= since,
        )
        .order_by(ShopOrder.id)
        .limit(limit)
    ).all()
    recovered = 0
    for order in candidates:
        if _remote_status(order) == "paid":
            _mark_paid(order)
            recovered += 1
    if recovered:
        db.session.commit()
    return recovered


def cancel_reservation(order):
    """Отменяет бронь: заказ -> cancelled, счёт в xRocket закрывается."""
    order.status = ShopOrder.CANCELLED
    db.session.commit()
    _cancel_remote(order)


def _remote_status(order):
    """Статус счёта в xRocket ('paid', 'active', ...) либо None при сбое/404."""
    try:
        invoice = xrocket.get_invoice(client_invoice_id=order.client_order_id)
    except Exception as error:  # noqa: BLE001 — сеть/токен/лимиты: сверка не должна ронять воркер
        current_app.logger.warning("xRocket get_invoice %s failed: %s", order.client_order_id, error)
        return None
    return invoice.status if invoice else None


def _cancel_remote(order):
    """Закрывает счёт в xRocket, чтобы его нельзя было оплатить после резерва."""
    try:
        xrocket.cancel_invoice(client_invoice_id=order.client_order_id)
    except Exception as error:  # noqa: BLE001 — бронь уже снята в БД, отмена счёта вторична
        current_app.logger.warning("xRocket cancel %s failed: %s", order.client_order_id, error)


def handle_event(event):
    """Идемпотентная обработка подписанного события xRocket.

    Возвращает ('paid'|'ignored'|'duplicate', order|None).
    """
    event_id = str(event.get("id", ""))
    if not event_id or event.get("type") != "invoice":
        return "ignored", None

    if db.session.get(ShopWebhookEvent, event_id) is not None:
        return "duplicate", None
    db.session.add(ShopWebhookEvent(event_id=event_id))

    data = event.get("data") or {}
    if data.get("event") != "invoice_status_changed":
        db.session.commit()
        return "ignored", None

    invoice = data.get("invoice") or {}
    client_id = invoice.get("clientInvoiceId")
    order = db.session.scalar(
        select(ShopOrder).where(ShopOrder.client_order_id == client_id).with_for_update()
    ) if client_id else None
    if order is None:
        db.session.commit()
        return "ignored", None

    status = invoice.get("status")
    if status == "paid":
        _mark_paid(order)
    elif status == "cancelled":
        if order.status == ShopOrder.PENDING:
            order.status = ShopOrder.CANCELLED
    db.session.commit()
    return ("paid" if status == "paid" else "ignored"), order


def _mark_paid(order):
    """Переход PENDING -> PAID ровно один раз (защита от повторов webhook)."""
    if order.status in (ShopOrder.PAID, ShopOrder.DELIVERED):
        return
    order.status = ShopOrder.PAID
    order.paid_at = datetime.utcnow()

    account = db.session.get(Account, order.account_id)
    if account is not None and not account.sold:
        account.sold = True
        account.for_sale = False
        # Статус не меняем: продажа — это флаг sold, а статус описывает
        # реальное состояние аккаунта (он может быть и ALL gesperrt).
        account.sold_date = order.paid_at or datetime.utcnow()


def file_for_order(order):
    """(filename, text) — тот же формат, что и ручная выгрузка куки."""
    account = db.session.get(Account, order.account_id)
    if account is None or not account.cookies_text:
        return None
    safe_email = account.email.replace("@", "_at_").replace(".", "_")
    safe_pass = (account.email_password or "").replace("/", "_").replace("\\", "_")
    reg = account.reg_date.strftime("%Y-%m-%d") if account.reg_date else "no-date"
    filename = f"{safe_email}_{safe_pass}_{reg}.txt"
    header = f"log:pass\n\n{account.email}:{account.account_password}\n\n"
    return filename, header + account.cookies_text


def mark_delivered(order):
    order.status = ShopOrder.DELIVERED
    order.delivered_at = datetime.utcnow()
    order.error = None
    db.session.commit()


def mark_delivery_failed(order, reason):
    order.status = ShopOrder.FAILED
    order.error = (reason or "")[:500]
    db.session.commit()


def pending_deliveries():
    return db.session.scalars(
        select(ShopOrder).where(ShopOrder.status.in_([ShopOrder.PAID, ShopOrder.FAILED]))
        .order_by(ShopOrder.id)
    ).all()
