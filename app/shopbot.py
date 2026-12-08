"""Telegram-воркер витрины: каталог, резерв, оплата через xRocket, выдача файла.

Запускается отдельным процессом (Render Background Worker), а не внутри Flask-запроса.
"""
from __future__ import annotations

import time

import requests
from flask import current_app
from sqlalchemy import select

from app import db
from app.models import Account, ShopOrder, User
from app.shop import (
    cancel_reservation,
    create_order,
    expire_stale_orders,
    file_for_order,
    is_enabled,
    mark_delivered,
    mark_delivery_failed,
    pending_deliveries,
    reconcile_orders,
    showcase,
)

# Как часто сверяться с xRocket напрямую (секунды). Webhook об истечении не
# приходит, а оплаченный, но не полученный счёт не должен терять деньги.
RECONCILE_EVERY_SECONDS = 60


def _api(method, **kwargs):
    token = current_app.config["TELEGRAM_BOT_TOKEN"]
    response = requests.post(f"https://api.telegram.org/bot{token}/{method}", timeout=30, **kwargs)
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("description") or f"Telegram {method} failed")
    return data["result"]


def send(chat_id, text, *, buttons=None):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    return _api("sendMessage", json=payload)


def send_file(chat_id, filename, text):
    return _api(
        "sendDocument",
        data={"chat_id": chat_id, "caption": "Ваши данные для входа. Сохраните файл."},
        files={"document": (filename, text.encode("utf-8"), "text/plain")},
    )


def owner_ids():
    return [u.id for u in db.session.scalars(select(User)).all() if is_enabled(u.id)]


def catalog_buttons(accounts):
    rows = []
    for account in accounts[:25]:
        price = f"${account.sold_price:.2f}"
        name = account.nick or account.email.split("@")[0]
        rows.append([{"text": f"{name} · {price}", "callback_data": f"buy:{account.id}"}])
    return rows or [[{"text": "Пока нет аккаунтов в продаже", "callback_data": "noop"}]]


def handle_update(update):
    if "callback_query" in update:
        return _on_callback(update["callback_query"])
    message = update.get("message") or update.get("edited_message")
    if not message:
        return
    text = (message.get("text") or "").strip().lower()
    chat_id = message["chat"]["id"]
    if text.startswith(("/start", "/shop", "/каталог", "/catalog")):
        accounts = showcase(owner_ids())
        minutes = current_app.config["SHOP_RESERVE_MINUTES"]
        send(chat_id,
             "🛒 <b>Доступные аккаунты</b>\n\n"
             f"Нажмите на аккаунт, чтобы забронировать на {minutes} минут и получить счёт в @xRocket. "
             "После оплаты файл с данными придёт сюда автоматически.",
             buttons=catalog_buttons(accounts))
    elif text.startswith("/status"):
        _status(chat_id)
    elif text.startswith("/cancel"):
        _cancel(chat_id)
    elif text.startswith("/help"):
        send(chat_id, "Команды: /shop — каталог, /status — мои заказы, /cancel — отменить бронь.")


def _on_callback(query):
    chat_id = query["message"]["chat"]["id"]
    from_user = query.get("from") or {}
    user_id = from_user.get("id")
    data = query.get("data") or ""
    if data == "status":
        _status(chat_id)
        _answer(query["id"], "")
        return
    if not data.startswith("buy:"):
        _answer(query["id"], "")
        return
    account_id = int(data.split(":", 1)[1])
    try:
        order = create_order(account_id, tg_user_id=user_id, tg_username=from_user.get("username"))
    except LookupError as error:
        _answer(query["id"], str(error), show_alert=True)
        return

    minutes = current_app.config["SHOP_RESERVE_MINUTES"]
    account = db.session.get(Account, order.account_id)
    name = account.nick or account.email.split("@")[0]
    _answer(query["id"], "Аккаунт забронирован")
    send(chat_id,
         f"🔒 <b>{name}</b> забронирован на {minutes} минут.\n"
         f"К оплате: <b>${order.amount:.2f}</b> ({order.currency})\n\n"
         f"Нажмите, чтобы оплатить через @xRocket:",
         buttons=[
             [{"text": "Оплатить", "url": order.pay_link or order_bot_link(order)}],
             [{"text": "Мой статус", "callback_data": "status"}],
         ])


def order_bot_link(order):
    """Запасной вариант для заказов без сохранённой ссылки: id invoice уже
    содержит префикс inv_, добавлять его повторно не нужно."""
    if order.xrocket_invoice_id:
        return f"https://t.me/xRocket?start={order.xrocket_invoice_id}"
    return "https://t.me/xRocket"


def _answer(callback_id, text, *, show_alert=False):
    try:
        _api("answerCallbackQuery", json={"callback_query_id": callback_id, "text": text,
                                          "show_alert": show_alert})
    except RuntimeError:
        pass


def _status(chat_id):
    orders = db.session.scalars(
        select(ShopOrder).where(ShopOrder.tg_user_id == str(chat_id)).order_by(ShopOrder.id.desc()).limit(5)
    ).all()
    if not orders:
        send(chat_id, "У вас пока нет заказов.")
        return
    lines = []
    for order in orders:
        account = db.session.get(Account, order.account_id)
        name = (account.nick or account.email.split("@")[0]) if account else f"#{order.account_id}"
        lines.append(f"{name} · ${order.amount:.2f} · <code>{order.status}</code>")
    send(chat_id, "📋 <b>Ваши заказы</b>\n\n" + "\n".join(lines))


def _cancel(chat_id):
    order = db.session.scalar(
        select(ShopOrder).where(
            ShopOrder.tg_user_id == str(chat_id), ShopOrder.status == ShopOrder.PENDING
        ).order_by(ShopOrder.id.desc()).limit(1)
    )
    if order is None:
        send(chat_id, "Нет активной брони для отмены.")
        return
    cancel_reservation(order)
    send(chat_id, "Бронь отменена, аккаунт снова в каталоге.")


def deliver_pending():
    """Отправляет файлы оплаченных заказов; повтор при сбое Telegram."""
    delivered = 0
    for order in pending_deliveries():
        result = file_for_order(order)
        if result is None or not order.tg_user_id:
            mark_delivery_failed(order, "Нет файла или получателя")
            continue
        filename, text = result
        try:
            send_file(order.tg_user_id, filename, text)
        except RuntimeError as error:
            mark_delivery_failed(order, str(error))
            continue
        mark_delivered(order)
        try:
            send(order.tg_user_id, "✅ Спасибо! Аккаунт помечен как проданный.")
        except RuntimeError:
            pass
        delivered += 1
    return delivered


def run(poll_seconds=3, idle_sleep=15):
    """Основной цикл: long polling + обслуживание заказов."""
    offset = 0
    last_reconcile = 0.0
    while True:
        try:
            expire_stale_orders()
            now = time.monotonic()
            if now - last_reconcile >= RECONCILE_EVERY_SECONDS:
                last_reconcile = now
                # webhook мог не дойти — сверяемся с xRocket напрямую
                reconcile_orders()
            deliver_pending()
            updates = _api("getUpdates", json={
                "offset": offset, "timeout": poll_seconds,
                "allowed_updates": ["message", "callback_query"],
            })
            for update in updates:
                offset = max(offset, update["update_id"] + 1)
                try:
                    handle_update(update)
                except Exception:
                    current_app.logger.exception("Telegram update handling failed")
        except (requests.RequestException, RuntimeError):
            time.sleep(idle_sleep)
