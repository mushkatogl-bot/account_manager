"""Telegram-воркер витрины: меню, каталог, карточка аккаунта, оплата, выдача.

Запускается отдельным процессом (systemd-сервис account-manager-bot), а не
внутри Flask-запроса: long polling + фоновая выдача файлов.

Экраны:
  /start      — баннер магазина и кнопки меню
  /shop       — каталог: список аккаунтов кнопками
  card:<id>   — нарисованная плашка аккаунта + условия + кнопка оплаты
  buy:<id>    — резерв на SHOP_RESERVE_MINUTES и счёт xRocket
  /status     — мои заказы
  /cancel     — снять бронь
  /other      — общие правила замены/возврата и ссылка для связи
"""
from __future__ import annotations

import logging
import os
import time

import requests
from flask import current_app
from sqlalchemy import select

from app import db
from app.models import Account, ShopOrder, ShopSetting, User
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
from app.shopcard import data_from_account, font_report, render_card
from app.shopcopy import (
    CATALOG_EMPTY,
    CATALOG_HINT,
    DELIVERED_NOTE,
    GENERAL_RULES,
    RESERVED,
    WELCOME,
    contact_link,
    rules_for,
)

# Как часто сверяться с xRocket напрямую (секунды). Webhook об истечении не
# приходит, а оплаченный, но не полученный счёт не должен терять деньги.
RECONCILE_EVERY_SECONDS = 60

BANNER_PATH = os.path.join(os.path.dirname(__file__), "static", "shop_banner.jpg")

log = logging.getLogger(__name__)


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


def send_photo(chat_id, image, *, filename="image.jpg", caption="", buttons=None):
    """Отправляет картинку; caption — подписью (лимит Telegram 1024 символа)."""
    data = {"chat_id": chat_id, "caption": caption[:1024], "parse_mode": "HTML"}
    if buttons:
        data["reply_markup"] = {"inline_keyboard": buttons}
    return _api("sendPhoto", data=data,
                files={"photo": (filename, image, "image/jpeg" if filename.endswith((".jpg", ".jpeg")) else "image/png")})


def owner_ids():
    return [u.id for u in db.session.scalars(select(User)).all() if is_enabled(u.id)]


def shop_contact():
    """Ссылка для связи владельца витрины (первая включённая настройка)."""
    settings = db.session.scalars(select(ShopSetting).where(ShopSetting.enabled.is_(True))).all()
    for setting in settings:
        if setting.contact_username:
            return contact_link(setting.contact_username)
    return contact_link(None)


# ============================================================
# КНОПКИ
# ============================================================

MENU_BUTTONS = [
    [{"text": "🛒 Каталог", "callback_data": "catalog"}],
    [{"text": "📦 Мои заказы", "callback_data": "status"},
     {"text": "ℹ️ Прочее", "callback_data": "other"}],
]


def catalog_buttons(accounts):
    rows = []
    for account in accounts[:30]:
        price = f"${account.sold_price:.0f}" if account.sold_price else "—"
        name = account.nick or (account.email or "").split("@")[0] or f"#{account.id}"
        since = account.reg_date.strftime("%d.%m.%Y") if account.reg_date else ""
        label = f"{name} · {price}" + (f" · {since}" if since else "")
        rows.append([{"text": label[:64], "callback_data": f"card:{account.id}"}])
    if not rows:
        return [[{"text": "Пока нет аккаунтов", "callback_data": "noop"}]]
    rows.append([{"text": "🔄 Обновить", "callback_data": "catalog"},
                 {"text": "ℹ️ Прочее", "callback_data": "other"}])
    return rows


def card_buttons(account):
    price = f"${account.sold_price:.0f}" if account.sold_price else ""
    return [
        [{"text": f"💳 Купить{(' за ' + price) if price else ''}", "callback_data": f"buy:{account.id}"}],
        [{"text": "← Каталог", "callback_data": "catalog"}],
    ]


# ============================================================
# ЭКРАНЫ
# ============================================================

def show_menu(chat_id):
    minutes = current_app.config["SHOP_RESERVE_MINUTES"]
    caption = WELCOME + f"\n\nБронь держится {minutes} минут."
    try:
        with open(BANNER_PATH, "rb") as fh:
            send_photo(chat_id, fh.read(), filename="shop_banner.jpg",
                       caption=caption, buttons=MENU_BUTTONS)
        return
    except (OSError, RuntimeError) as error:
        log.warning("баннер витрины не отправлен (%s), показываю текст", error)
    send(chat_id, caption, buttons=MENU_BUTTONS)


def show_catalog(chat_id):
    accounts = showcase(owner_ids())
    if not accounts:
        send(chat_id, CATALOG_EMPTY, buttons=MENU_BUTTONS)
        return
    minutes = current_app.config["SHOP_RESERVE_MINUTES"]
    send(chat_id,
         f"🛒 <b>Доступные аккаунты</b> ({len(accounts)})\n\n" + CATALOG_HINT.format(minutes=minutes),
         buttons=catalog_buttons(accounts))


def show_card(chat_id, account_id):
    """Плашка аккаунта + условия по его типу + кнопка оплаты."""
    account = db.session.get(Account, account_id)
    if account is None or not account.shop_ready:
        send(chat_id, "Этот аккаунт уже продали или сняли с продажи.",
             buttons=[{"text": "← Каталог", "callback_data": "catalog"}])
        return

    name = account.nick or (account.email or "").split("@")[0] or f"#{account.id}"
    price = f"${account.sold_price:.0f}" if account.sold_price else "цена по запросу"
    caption = f"<b>{name}</b> · {price}\n\n{rules_for(account)}"
    buttons = card_buttons(account)

    try:
        image = render_card(data_from_account(account))
    except Exception:  # noqa: BLE001 — картинка не должна ломать продажу
        log.exception("не удалось нарисовать карточку #%s", account_id)
        send(chat_id, caption, buttons=buttons)
        return

    try:
        send_photo(chat_id, image, filename=f"card_{account.id}.png", caption=caption, buttons=buttons)
    except RuntimeError:
        send(chat_id, caption, buttons=buttons)


def show_other(chat_id):
    send(chat_id, GENERAL_RULES, buttons=[
        [{"text": "📩 Связаться с продавцом", "url": shop_contact()}],
        [{"text": "🛒 Каталог", "callback_data": "catalog"}],
    ])


# ============================================================
# ОБРАБОТКА АПДЕЙТОВ
# ============================================================

def handle_update(update):
    if "callback_query" in update:
        return _on_callback(update["callback_query"])
    message = update.get("message") or update.get("edited_message")
    if not message:
        return
    text = (message.get("text") or "").strip().lower()
    chat_id = message["chat"]["id"]
    if text.startswith(("/start", "/menu")):
        show_menu(chat_id)
    elif text.startswith(("/shop", "/каталог", "/catalog")):
        show_catalog(chat_id)
    elif text.startswith("/status"):
        _status(chat_id)
    elif text.startswith("/cancel"):
        _cancel(chat_id)
    elif text.startswith(("/other", "/прочее", "/правила")):
        show_other(chat_id)
    elif text.startswith("/help"):
        send(chat_id,
             "Команды: /shop — каталог, /status — мои заказы, /cancel — отменить бронь, "
             "/other — правила замены и возврата.")
    else:
        show_menu(chat_id)


def _on_callback(query):
    chat_id = query["message"]["chat"]["id"]
    from_user = query.get("from") or {}
    user_id = from_user.get("id")
    data = query.get("data") or ""

    if data == "catalog":
        _answer(query["id"], "")
        return show_catalog(chat_id)
    if data == "status":
        _answer(query["id"], "")
        return _status(chat_id)
    if data == "other":
        _answer(query["id"], "")
        return show_other(chat_id)
    if data == "menu":
        _answer(query["id"], "")
        return show_menu(chat_id)
    if data.startswith("card:"):
        _answer(query["id"], "")
        return show_card(chat_id, int(data.split(":", 1)[1]))
    if not data.startswith("buy:"):
        _answer(query["id"], "")
        return

    account_id = int(data.split(":", 1)[1])
    try:
        order = create_order(account_id, tg_user_id=user_id, tg_username=from_user.get("username"))
    except LookupError as error:
        _answer(query["id"], str(error), show_alert=True)
        return show_catalog(chat_id)

    minutes = current_app.config["SHOP_RESERVE_MINUTES"]
    account = db.session.get(Account, order.account_id)
    name = (account.nick or account.email.split("@")[0]) if account else f"#{order.account_id}"
    _answer(query["id"], "Аккаунт забронирован")
    send(chat_id,
         RESERVED.format(name=name, minutes=minutes, amount=order.amount, currency=order.currency),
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
        send(chat_id, "У вас пока нет заказов.", buttons=MENU_BUTTONS)
        return
    lines = []
    for order in orders:
        account = db.session.get(Account, order.account_id)
        name = (account.nick or account.email.split("@")[0]) if account else f"#{order.account_id}"
        lines.append(f"{name} · ${order.amount:.2f} · <code>{order.status}</code>")
    send(chat_id, "📋 <b>Ваши заказы</b>\n\n" + "\n".join(lines), buttons=MENU_BUTTONS)


def _cancel(chat_id):
    order = db.session.scalar(
        select(ShopOrder).where(
            ShopOrder.tg_user_id == str(chat_id), ShopOrder.status == ShopOrder.PENDING
        ).order_by(ShopOrder.id.desc()).limit(1)
    )
    if order is None:
        send(chat_id, "Нет активной брони для отмены.", buttons=MENU_BUTTONS)
        return
    cancel_reservation(order)
    send(chat_id, "Бронь отменена, аккаунт снова в каталоге.", buttons=MENU_BUTTONS)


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
            send(order.tg_user_id, DELIVERED_NOTE, buttons=[
                [{"text": "📩 Связаться с продавцом", "url": shop_contact()}],
            ])
        except RuntimeError:
            pass
        delivered += 1
    return delivered


def run(poll_seconds=3, idle_sleep=15):
    """Основной цикл: long polling + обслуживание заказов."""
    path, glyphs_ok = font_report()
    if path is None:
        log.warning("шрифтов TTF не найдено — карточки могут терять ü/ß и кириллицу; "
                    "поставьте fonts-dejavu-core")
    elif not glyphs_ok:
        log.warning("шрифт %s не рисует нужные символы — проверьте набор глифов", path)
    else:
        log.info("карточки рендерятся шрифтом %s", path)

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
