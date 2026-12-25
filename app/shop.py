"""Бизнес-логика витрины Telegram-бота: резерв, счёт, оплата, выдача."""
from __future__ import annotations

import secrets
import time
from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError

from app import db
from app import xrocket
from app.models import Account, Log, ShopOrder, ShopSetting, ShopWebhookEvent, User

# Как глубоко в прошлое заглядывать при сверке заказов с xRocket.
RECONCILE_WINDOW_DAYS = 14


def reserve_seconds():
    return current_app.config["SHOP_RESERVE_MINUTES"] * 60


def pay_token(user_id):
    """Токен кошелька продавца.

    Свой токен — у продавца. Общий из окружения — только у администратора
    (это его кошелёк); остальным без своего токена счета выставлять нечем.
    """
    from app.models import User

    user = db.session.get(User, user_id) if user_id else None
    token = (getattr(user, "xrocket_api_token", "") or "").strip()
    if token:
        return token
    if user is None or getattr(user, "role", "") == "admin":
        return (current_app.config.get("XROCKET_API_TOKEN") or "").strip()
    return ""


def is_enabled(user_id):
    """Витрина продавца включена и ей есть куда принимать деньги.

    Без своего токена у продавца счета ушли бы в общий кошелёк, поэтому его
    аккаунты в каталог не попадают: лучше пусто, чем чужие деньги.
    """
    setting = db.session.get(ShopSetting, user_id)
    return bool(
        setting
        and setting.enabled
        and current_app.config.get("TELEGRAM_BOT_TOKEN")
        and pay_token(user_id)
    )


def order_owner_id(order):
    """Владелец аккаунта в заказе — чей кошелёк выставил счёт."""
    account = db.session.get(Account, order.account_id)
    return account.created_by if account is not None else None


def showcase(owner_ids=None):
    """Аккаунты, готовые к продаже: витрина включена, есть цена и куки, не продан.

    Продавец попадает в каталог только если ему есть куда принять деньги:
    витрина включена и задан свой токен xRocket. Иначе покупатель увидел бы
    аккаунт, а счёт выставить было бы нечем.
    """
    allowed = {u.id for u in db.session.scalars(select(User)).all() if is_enabled(u.id)}
    if owner_ids is not None:
        allowed &= set(owner_ids)

    stmt = select(Account).where(
        Account.for_sale.is_(True),
        Account.sold.is_(False),
        Account.sold_price.is_not(None),
        Account.cookies_text.is_not(None),
        Account.created_by.in_(allowed),
    )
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
            owner_id=account.created_by,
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
            owner_id=order_owner_id(order),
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
        invoice = xrocket.get_invoice(
            client_invoice_id=order.client_order_id, owner_id=order_owner_id(order)
        )
    except Exception as error:  # noqa: BLE001 — сеть/токен/лимиты: сверка не должна ронять воркер
        current_app.logger.warning("xRocket get_invoice %s failed: %s", order.client_order_id, error)
        return None
    return invoice.status if invoice else None


def _cancel_remote(order):
    """Закрывает счёт в xRocket, чтобы его нельзя было оплатить после резерва."""
    try:
        xrocket.cancel_invoice(
            client_invoice_id=order.client_order_id, owner_id=order_owner_id(order)
        )
    except Exception as error:  # noqa: BLE001 — бронь уже снята в БД, отмена счёта вторична
        current_app.logger.warning("xRocket cancel %s failed: %s", order.client_order_id, error)


def handle_event(event):
    """Идемпотентная обработка подписанного события xRocket.

    Возвращает ('paid'|'ignored'|'duplicate', order|None).
    """
    event_id = str(event.get("id", ""))
    if not event_id:
        return "ignored", None
    if event.get("type") == "personal_cheque":
        if db.session.get(ShopWebhookEvent, event_id) is not None:
            return "duplicate", None
        db.session.add(ShopWebhookEvent(event_id=event_id))
        from app import referrals
        result = referrals.handle_cheque_event(event.get("data") or {})
        # Для неизвестного чека handle_cheque_event не коммитит — фиксируем
        # событие идемпотентности, чтобы повтор не обрабатывался заново.
        db.session.commit()
        return result, None
    if event.get("type") != "invoice":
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


def schedule_mail_wipe(account, *, when=None):
    """Разово стирает входящие и отправленные через N минут после оплаты."""
    minutes = int(current_app.config.get("MAIL_WIPE_DELAY_MINUTES", 2) or 0)
    account.mail_wipe_due_at = (when or datetime.utcnow()) + timedelta(
        minutes=max(0, minutes)
    )
    account.mail_wipe_done_at = None
    account.mail_wipe_error = None
    account.mail_wipe_attempts = 0


def _wipe_failed(account, message, now, *, permanent_after):
    """Записывает неудачу и переносит повтор (или сдаётся после N попыток)."""
    account.mail_wipe_attempts = int(account.mail_wipe_attempts or 0) + 1
    account.mail_wipe_error = (message or "")[:255]
    if account.mail_wipe_attempts >= permanent_after:
        account.mail_wipe_done_at = now
        account.mail_wipe_due_at = None
        details = f"сдались после {account.mail_wipe_attempts} попыток: {message}"
    else:
        retry = int(current_app.config.get("MAIL_WIPE_RETRY_MINUTES", 30) or 30)
        account.mail_wipe_due_at = now + timedelta(minutes=max(1, retry))
        details = f"попытка {account.mail_wipe_attempts}: {message}"
    db.session.add(Log(
        user_id=None, username="system", action="mail_wipe",
        target=account.email, details=details[:500],
    ))
    db.session.commit()
    current_app.logger.warning(
        "стирание почты %s не удалось (попытка %s): %s",
        account.email, account.mail_wipe_attempts, message,
    )


def wipe_sold_mailboxes(now=None, limit=3):
    """Стирает входящие и отправленные у проданных аккаунтов.

    Задача ставится при оплате (``schedule_mail_wipe``) и выполняется один
    раз. После стирания UID сбрасывается: опрос продолжается с чистого листа,
    чтобы новые письма «товар выставлен» и «блокировка» дошли как обычно.
    """
    from app import mailbox
    from app.models import MailMessage

    current = now or datetime.utcnow()
    rows = db.session.scalars(
        select(Account).where(
            Account.mail_wipe_due_at.is_not(None),
            Account.mail_wipe_due_at <= current,
            Account.mail_wipe_done_at.is_(None),
            Account.sold.is_(True),
        ).order_by(Account.mail_wipe_due_at.asc()).limit(limit)
    ).all()
    if not rows:
        return 0

    done = 0
    for index, account in enumerate(rows):
        if index:
            # GMX не любит частые входы — не долбим несколько ящиков подряд.
            time.sleep(2.5)
        try:
            removed = mailbox.wipe_inbox_and_sent(
                account.email, account.email_password
            )
        except mailbox.MailAuthError as error:
            _wipe_failed(account, str(error), current, permanent_after=3)
            continue
        except mailbox.MailError as error:
            _wipe_failed(account, str(error), current, permanent_after=99)
            continue

        # Писем в ящике больше нет: локальную копию тоже убираем, а опрос
        # начинаем заново — новые письма о товаре и блокировках дойдут.
        MailMessage.query.filter_by(account_id=account.id).delete(
            synchronize_session=False
        )
        account.mail_uid_last = 0
        account.mail_checked_at = None
        account.mail_error = None
        account.mail_error_at = None
        account.mail_error_count = 0
        account.mail_wipe_done_at = current
        account.mail_wipe_due_at = None
        account.mail_wipe_error = None
        account.mail_wipe_attempts = 0
        removed_text = ", ".join(f"{folder}: {count}" for folder, count in removed.items())
        db.session.add(Log(
            user_id=None, username="system", action="mail_wipe",
            target=account.email, details=f"удалено ({removed_text or 'пусто'})",
        ))
        db.session.commit()
        done += 1
        current_app.logger.info(
            "почта %s стёрта после продажи (%s)", account.email, removed_text
        )
    return done


def _mark_paid(order):
    """Переход PENDING -> PAID ровно один раз (защита от повторов webhook)."""
    if order.status in (ShopOrder.PAID, ShopOrder.DELIVERED):
        return
    order.status = ShopOrder.PAID
    order.paid_at = datetime.utcnow()

    account = db.session.get(Account, order.account_id)
    if account is not None:
        if not account.sold:
            account.sold = True
            account.for_sale = False
            # Статус не меняем: продажа — это флаг sold, а статус описывает
            # реальное состояние аккаунта (он может быть и ALL gesperrt).
            account.sold_date = order.paid_at or datetime.utcnow()
            # Прокси после продажи больше не нужна — списываем навсегда.
            from app import proxies
            proxies.release_for_sale(account)
        # Через пару минут стираем входящие и отправленные: покупателю они
        # не нужны, а аккаунт продолжает опрашиваться на «товар выставлен»
        # и блокировки. Ставим на любую оплату, даже если аккаунт уже был
        # помечен проданным вручную.
        schedule_mail_wipe(account, when=order.paid_at)

    # Реферальные 5% начисляются в холд на 48 часов; сбой начисления не
    # должен мешать оплате и выдаче аккаунта.
    try:
        from app import referrals
        with db.session.begin_nested():
            referrals.accrue_for_order(order)
    except Exception:  # noqa: BLE001
        current_app.logger.exception("referral accrual failed for order %s", order.id)


def file_for_order(order):
    """(filename, text) — только cookies, без логина и пароля."""
    account = db.session.get(Account, order.account_id)
    if account is None or not account.cookies_text:
        return None
    email = account.email or "account"
    reg = account.reg_date.strftime("%Y-%m-%d") if account.reg_date else "no-date"
    filename = f"{email}_{reg}.txt"
    return filename, account.cookies_text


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


# ============================================================
# ADSPOWER: УДАЛЕНИЕ ПРОФИЛЯ ПОСЛЕ ПРОДАЖИ
# ============================================================
# Повторные попытки при недоступном AdsPower не чаще раза в 5 минут,
# чтобы не забивать журнал и не дёргать API каждые 15 секунд.
_ads_retry_after = 0.0
_ads_warned = set()


def _ads_warn(key, message):
    if key in _ads_warned:
        return False
    _ads_warned.add(key)
    current_app.logger.warning("AdsPower: %s", message)
    return True


def delete_sold_adspower_profiles(now=None):
    """Удаляет профили AdsPower через час после выдачи заказа.

    Вызывается из цикла воркера. Возвращает количество обработанных
    аккаунтов. Сетевые ошибки не роняют бота: попытка повторится позже.
    """
    global _ads_retry_after

    from app import adspower

    moment = time.monotonic()
    if moment < _ads_retry_after:
        return 0

    current = now or datetime.utcnow()
    minutes = int(current_app.config.get("ADSPOWER_DELETE_AFTER_MINUTES", 60) or 60)
    cutoff = current - timedelta(minutes=max(0, minutes))

    rows = db.session.execute(
        select(ShopOrder, Account)
        .join(Account, ShopOrder.account_id == Account.id)
        .where(
            ShopOrder.status == ShopOrder.DELIVERED,
            ShopOrder.delivered_at.is_not(None),
            ShopOrder.delivered_at <= cutoff,
            Account.adspower_deleted_at.is_(None),
        )
        .order_by(ShopOrder.delivered_at.asc())
        .limit(50)
    ).all()

    # Один аккаунт мог попасть в выборку несколько раз (повторная выдача) —
    # удаляем профиль ровно один раз.
    accounts = {}
    for _order, account in rows:
        accounts.setdefault(account.id, account)

    # Аккаунты, проданные вручную (галочка «Продан» в карточке или кнопка
    # «Продан»): заказа бота у них нет, поэтому удаляем профиль через час
    # после sold_date. Если заказ бота ещё в работе/доставлен — ждём его
    # (там срок считается от delivered_at).
    active_order = (
        select(ShopOrder.id)
        .where(
            ShopOrder.account_id == Account.id,
            ShopOrder.status.in_([ShopOrder.PAID, ShopOrder.DELIVERED, ShopOrder.FAILED]),
        )
        .exists()
    )
    manual_rows = db.session.scalars(
        select(Account)
        .where(
            Account.sold.is_(True),
            Account.adspower_deleted_at.is_(None),
            ~active_order,
            or_(Account.sold_date.is_(None), Account.sold_date <= cutoff),
        )
        .order_by(Account.sold_date.asc())
        .limit(50)
    ).all()
    for account in manual_rows:
        accounts.setdefault(account.id, account)

    if not accounts:
        return 0

    # Проданные аккаунты освобождают прокси навсегда (если ещё не сделали).
    from app import proxies as proxy_pool
    for account in accounts.values():
        if account.sold:
            proxy_pool.release_for_sale(account)

    by_email = {a.email: a for a in accounts.values() if a.email}
    if not by_email:
        return 0

    # У каждого владельца свой AdsPower: удаляем профили по группам.
    by_owner = {}
    for account in by_email.values():
        if not adspower.configured(account.created_by):
            continue
        by_owner.setdefault(account.created_by, []).append(account.email)

    if not by_owner:
        return 0

    merged = adspower.DeleteResult()
    for owner_id, emails in by_owner.items():
        try:
            part = adspower.delete_profiles_for_emails(emails, owner_id)
        except adspower.AdsPowerError as error:
            _ads_retry_after = moment + 300
            _ads_warn(("offline", owner_id), str(error))
            db.session.rollback()
            continue
        merged.deleted.extend(part.deleted)
        merged.missing.extend(part.missing)
        merged.ambiguous.extend(part.ambiguous)
        merged.failed.extend(part.failed)

    result = merged

    done = 0
    logged = False
    for email in result.deleted:
        account = by_email.get(email)
        if account is None:
            continue
        account.adspower_deleted_at = current
        account.adspower_profile_id = None
        db.session.add(Log(
            user_id=None,
            username="system",
            action="adspower_profile_deleted",
            target=email,
            details="профиль удалён через час после продажи",
        ))
        done += 1

    for email in result.missing:
        account = by_email.get(email)
        if account is None:
            continue
        # Профиля уже нет (удалён вручную/раньше) — повторять бессмысленно.
        account.adspower_deleted_at = current
        db.session.add(Log(
            user_id=None,
            username="system",
            action="adspower_profile_missing",
            target=email,
            details="профиль не найден — считаю удалённым",
        ))
        _ads_warn(("missing", email), f"профиль {email} не найден; считаю удалённым")
        done += 1

    for email in result.ambiguous:
        if _ads_warn(
            ("ambiguous", email),
            f"несколько профилей с именем {email} — удаление отложено",
        ):
            db.session.add(Log(
                user_id=None,
                username="system",
                action="adspower_profile_failed",
                target=email,
                details="несколько профилей с таким именем — удаление отложено",
            ))
            logged = True

    for email, reason in result.failed:
        if _ads_warn(("failed", email, reason),
                     f"не удалось удалить профиль {email}: {reason}"):
            db.session.add(Log(
                user_id=None,
                username="system",
                action="adspower_profile_failed",
                target=email,
                details=f"профиль не удалён: {reason}"[:500],
            ))
            logged = True
        _ads_retry_after = moment + 300

    if done or logged:
        db.session.commit()
    return done
