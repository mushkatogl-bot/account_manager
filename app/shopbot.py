"""Telegram-воркер витрины: один экран, который меняется на месте.

Запускается отдельным процессом (systemd-сервис account-manager-bot):
long polling + фоновая выдача файлов.

Экран — одно сообщение с картинкой, подписью и кнопками. Навигация
(каталог → аккаунт → условия → оплата) редактирует его через
editMessageMedia, а не шлёт новое сообщение. Плюс постоянная клавиатура под
полем ввода и список команд в меню «…».

Экраны:
  меню      — баннер + кнопки
  каталог   — баннер + список аккаунтов кнопками
  карточка  — плашка аккаунта + его условия + «Купить»
  бронь     — плашка + ссылка на оплату
  статус    — мои заказы
  правила   — общие правила + ссылка для связи
"""
from __future__ import annotations

import hashlib
import json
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

CAPTION_LIMIT = 1024

log = logging.getLogger(__name__)

# Состояние одного экрана на чат. Воркер однопоточный, словарь безопасен.
SCREENS = {}                                  # chat_id -> message_id
BANNER_FILE_ID = {"value": None}             # кэш file_id баннера
CARD_FILE_IDS = {}                            # account_id -> (сигнатура, file_id)
KEYBOARD_SENT = set()                         # чаты, где клавиатура уже показана


def _api(method, **kwargs):
    token = current_app.config["TELEGRAM_BOT_TOKEN"]
    response = requests.post(f"https://api.telegram.org/bot{token}/{method}", timeout=30, **kwargs)
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("description") or f"Telegram {method} failed")
    return data["result"]


# ============================================================
# ОТПРАВКА
# ============================================================

def send(chat_id, text, *, buttons=None, keyboard=None):
    """Обычное сообщение — для уведомлений, не для экрана."""
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    markup = {"inline_keyboard": buttons} if buttons else keyboard
    if markup:
        payload["reply_markup"] = markup
    return _api("sendMessage", json=payload)


def send_file(chat_id, filename, text):
    return _api(
        "sendDocument",
        data={"chat_id": chat_id, "caption": "Ваши данные для входа. Сохраните файл."},
        files={"document": (filename, text.encode("utf-8"), "text/plain")},
    )


def _photo_payload(chat_id, caption, markup):
    """Поля multipart-запроса sendPhoto.

    reply_markup здесь обязан быть JSON-строкой: dict requests сериализует её
    как Python-репрезентацию, Telegram отвечает 400 — и картинки в боте не
    появляется вовсе.
    """
    data = {"chat_id": chat_id, "caption": caption[:CAPTION_LIMIT], "parse_mode": "HTML"}
    if markup:
        data["reply_markup"] = json.dumps(markup, ensure_ascii=False)
    return data


# ============================================================
# КНОПКИ
# ============================================================

MENU_BUTTONS = [
    [{"text": "🛒 Каталог", "callback_data": "catalog"}],
    [{"text": "📦 Мои заказы", "callback_data": "status"},
     {"text": "ℹ️ Прочее", "callback_data": "other"}],
]

# Постоянная клавиатура: разделы всегда под полем ввода, экран при этом один.
REPLY_KEYBOARD = {
    "keyboard": [
        [{"text": "🛒 Каталог"}, {"text": "📦 Мои заказы"}],
        [{"text": "ℹ️ Прочее"}, {"text": "🏠 Меню"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
    "input_field_placeholder": "Выбери раздел",
}

NAV_BACK = [[{"text": "← Каталог", "callback_data": "catalog"},
             {"text": "🏠 Меню", "callback_data": "menu"}]]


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
    rows.append([{"text": "🔄 Обновить", "callback_data": "catalog"}])
    rows.append(NAV_BACK[-1])
    return rows


def card_buttons(account):
    price = f"${account.sold_price:.0f}" if account.sold_price else ""
    return [
        [{"text": f"💳 Купить{(' за ' + price) if price else ''}", "callback_data": f"buy:{account.id}"}],
        NAV_BACK[-1],
    ]


def paid_buttons(order, account):
    return [
        [{"text": "Оплатить", "url": order.pay_link or order_bot_link(order)}],
        [{"text": "📦 Мой статус", "callback_data": "status"}],
        NAV_BACK[-1],
    ]


# ============================================================
# ЭКРАН
# ============================================================

def show_screen(chat_id, caption, buttons, *, media="banner", account=None):
    """Меняет экран на месте; новое сообщение — только если менять нечего."""
    caption = caption[:CAPTION_LIMIT]
    ref = _photo_ref(chat_id, media, account)
    message_id = SCREENS.get(chat_id)

    if message_id:
        if ref and _edit_media(chat_id, message_id, ref, caption, buttons):
            return
        if not ref and _edit_caption(chat_id, message_id, caption, buttons):
            return

    SCREENS[chat_id] = _send_screen(chat_id, caption, buttons, ref)
    # первый экран в чате: сразу под ним кладём постоянную клавиатуру
    if not message_id:
        ensure_keyboard(chat_id)


def _photo_ref(chat_id, media, account):
    """Описание картинки для экрана: file_id, свежие байты или None.

    None — экран отдаётся текстом (нет баннера или не удалось нарисовать).
    """
    if media == "banner":
        if BANNER_FILE_ID["value"]:
            return {"file_id": BANNER_FILE_ID["value"]}
        try:
            with open(BANNER_PATH, "rb") as fh:
                return {"bytes": fh.read(), "filename": "shop_banner.jpg"}
        except OSError:
            log.warning("баннер витрины не найден: %s", BANNER_PATH)
            return None

    if media == "card" and account is not None:
        signature = _card_signature(account)
        cached = CARD_FILE_IDS.get(account.id)
        if cached and cached[0] == signature:
            return {"file_id": cached[1]}
        try:
            image = render_card(data_from_account(account))
        except Exception:  # noqa: BLE001 — картинка не должна блокировать продажу
            log.exception("не удалось нарисовать карточку #%s", account.id)
            return None
        return {"bytes": image, "filename": f"card_{account.id}.png", "account_id": account.id,
                "signature": signature}

    return None


def _remember_file_id(ref, message):
    """Кэшируем file_id отправленной картинки, чтобы дальше только редактировать."""
    file_id = _file_id_of(message)
    if not file_id:
        return
    if ref.get("account_id") is not None:
        CARD_FILE_IDS[ref["account_id"]] = (ref["signature"], file_id)
    elif ref.get("filename") == "shop_banner.jpg":
        BANNER_FILE_ID["value"] = file_id


def _card_signature(account):
    badge = account.reliability_badge
    raw = "|".join(str(v) for v in (
        account.nick, account.email, account.status, account.sold_price, account.reg_date,
        account.is_top, bool(badge and badge.very_reliable), bool(badge and badge.especially_reliable),
    ))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _mime(filename):
    return "image/jpeg" if filename.lower().endswith((".jpg", ".jpeg")) else "image/png"


def _file_id_of(message):
    """Самый крупный вариант до 900 КБ — его можно редактировать без ограничений."""
    sizes = (message or {}).get("photo") or []
    for size in reversed(sizes):
        if size.get("file_size", 0) <= 900 * 1024:
            return size["file_id"]
    return sizes[0]["file_id"] if sizes else None


def _edit_media(chat_id, message_id, ref, caption, buttons):
    """Меняет картинку + подпись + кнопки того же сообщения.

    file_id — один JSON-запрос. Свежие байты — тот же запрос в multipart, где
    фото прикрепляется как attach://photo: отдельная «служебная» загрузка не
    нужна, и покупатель не видит лишнего мелькающего сообщения.
    """
    markup = {"inline_keyboard": buttons}
    if ref.get("file_id"):
        media = {"type": "photo", "photo": ref["file_id"], "caption": caption, "parse_mode": "HTML"}
        try:
            _api("editMessageMedia", json={
                "chat_id": chat_id, "message_id": message_id,
                "media": media, "reply_markup": markup,
            })
            return True
        except RuntimeError as error:
            return _recover_edit(chat_id, message_id, caption, buttons, error)

    media = {"type": "photo", "photo": "attach://photo", "caption": caption, "parse_mode": "HTML"}
    try:
        message = _api("editMessageMedia",
                       data={"chat_id": chat_id, "message_id": message_id,
                             "media": json.dumps(media, ensure_ascii=False),
                             "reply_markup": json.dumps(markup, ensure_ascii=False)},
                       files={"photo": (ref["filename"], ref["bytes"], _mime(ref["filename"]))})
        # ответ содержит уже загруженное фото — запоминаем file_id, чтобы
        # следующий показ этого же экрана был чистым JSON-редактированием
        _remember_file_id(ref, message)
        return True
    except RuntimeError as error:
        # attach:// в editMessageMedia формально разрешён, но капризен; если не
        # прошёл — один раз загружаем файл отдельно и редактируем по file_id.
        file_id = _upload_once(chat_id, ref["bytes"], ref["filename"])
        if file_id:
            cached = {"file_id": file_id, "account_id": ref.get("account_id"),
                      "signature": ref.get("signature"), "filename": ref["filename"]}
            _remember_file_id(cached, {"photo": [{"file_id": file_id, "file_size": 1}]})
            return _edit_media(chat_id, message_id, cached, caption, buttons)
        return _recover_edit(chat_id, message_id, caption, buttons, error)


def _upload_once(chat_id, image, filename):
    """Загрузка картинки ради file_id; служебное сообщение сразу удаляется."""
    try:
        message = _api("sendPhoto",
                       data=_photo_payload(chat_id, "·", None),
                       files={"photo": (filename, image, _mime(filename))})
    except RuntimeError as error:
        log.warning("загрузка %s не удалась: %s", filename, error)
        return None
    file_id = _file_id_of(message)
    try:
        _api("deleteMessage", json={"chat_id": chat_id, "message_id": message["message_id"]})
    except RuntimeError:
        pass
    return file_id


def _recover_edit(chat_id, message_id, caption, buttons, error):
    if "not modified" in str(error).lower():
        # картинка та же — достаточно обновить подпись и кнопки
        return _edit_caption(chat_id, message_id, caption, buttons)
    log.warning("редактирование экрана не удалось (%s) — отправлю новое сообщение", error)
    return False


def _edit_caption(chat_id, message_id, caption, buttons):
    try:
        _api("editMessageCaption", json={
            "chat_id": chat_id, "message_id": message_id,
            "caption": caption, "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": buttons},
        })
        return True
    except RuntimeError:
        return False


def _send_screen(chat_id, caption, buttons, ref):
    markup = {"inline_keyboard": buttons}
    try:
        if ref and ref.get("file_id"):
            message = _api("sendPhoto", json={
                "chat_id": chat_id, "photo": ref["file_id"], "caption": caption,
                "parse_mode": "HTML", "reply_markup": markup,
            })
        elif ref:
            message = _api("sendPhoto",
                           data=_photo_payload(chat_id, caption, markup),
                           files={"photo": (ref["filename"], ref["bytes"], _mime(ref["filename"]))})
        else:
            message = send(chat_id, caption, buttons=buttons)
        if ref:
            _remember_file_id(ref, message)
        return message.get("message_id")
    except RuntimeError as error:
        log.warning("экран не отправлен: %s", error)
        return None


def ensure_keyboard(chat_id):
    """Показывает постоянную клавиатуру один раз на чат.

    Telegram разрешает на сообщении только один reply_markup, поэтому
    клавиатура не влезает в экран с inline-кнопками. is_persistent держит её
    под полем ввода и после сообщений без разметки; если сервер её не
    поддерживает, клавиатура придёт вместе с этим коротким сообщением.
    """
    if chat_id in KEYBOARD_SENT:
        return
    try:
        send(chat_id, "Выбери раздел 👇", keyboard=REPLY_KEYBOARD)
    except RuntimeError as error:
        log.warning("клавиатура не отправлена: %s", error)
        return
    KEYBOARD_SENT.add(chat_id)


# ============================================================
# СОДЕРЖИМОЕ ЭКРАНОВ
# ============================================================

def owner_ids():
    return [u.id for u in db.session.scalars(select(User)).all() if is_enabled(u.id)]


def shop_contact():
    settings = db.session.scalars(select(ShopSetting).where(ShopSetting.enabled.is_(True))).all()
    for setting in settings:
        if setting.contact_username:
            return contact_link(setting.contact_username)
    return contact_link(None)


def show_menu(chat_id):
    minutes = current_app.config["SHOP_RESERVE_MINUTES"]
    show_screen(chat_id, WELCOME + f"\n\nБронь держится {minutes} минут.", MENU_BUTTONS)


def show_catalog(chat_id):
    accounts = showcase(owner_ids())
    minutes = current_app.config["SHOP_RESERVE_MINUTES"]
    if not accounts:
        show_screen(chat_id, f"🛒 <b>Доступные аккаунты</b>\n\n{CATALOG_EMPTY}", MENU_BUTTONS)
        return
    caption = (f"🛒 <b>Доступные аккаунты</b> ({len(accounts)})\n\n"
               + CATALOG_HINT.format(minutes=minutes))
    show_screen(chat_id, caption, catalog_buttons(accounts))


def show_card(chat_id, account_id):
    account = db.session.get(Account, account_id)
    if account is None or not account.shop_ready:
        show_screen(chat_id, "🚫 Этот аккаунт уже продали или сняли с продажи.", MENU_BUTTONS)
        return
    name = account.nick or (account.email or "").split("@")[0] or f"#{account.id}"
    price = f"${account.sold_price:.0f}" if account.sold_price else "цена по запросу"
    caption = f"<b>{name}</b> · {price}\n\n{rules_for(account)}"
    show_screen(chat_id, caption, card_buttons(account), media="card", account=account)


def show_rules(chat_id):
    buttons = [
        [{"text": "📩 Связаться с продавцом", "url": shop_contact()}],
        NAV_BACK[-1],
    ]
    show_screen(chat_id, GENERAL_RULES, buttons)


def show_status(chat_id):
    orders = db.session.scalars(
        select(ShopOrder).where(ShopOrder.tg_user_id == str(chat_id)).order_by(ShopOrder.id.desc()).limit(5)
    ).all()
    if not orders:
        show_screen(chat_id, "📋 <b>Ваши заказы</b>\n\nУ вас пока нет заказов.", MENU_BUTTONS)
        return
    lines = []
    for order in orders:
        account = db.session.get(Account, order.account_id)
        name = (account.nick or account.email.split("@")[0]) if account else f"#{order.account_id}"
        lines.append(f"{name} · ${order.amount:.2f} · <code>{order.status}</code>")
    show_screen(chat_id, "📋 <b>Ваши заказы</b>\n\n" + "\n".join(lines), MENU_BUTTONS)


# ============================================================
# ОБРАБОТКА АПДЕЙТОВ
# ============================================================

MENU_TEXTS = {
    "🛒 Каталог": "catalog",
    "/shop": "catalog",
    "/каталог": "catalog",
    "/catalog": "catalog",
    "📦 Мои заказы": "status",
    "/status": "status",
    "ℹ️ Прочее": "other",
    "/other": "other",
    "/прочее": "other",
    "/правила": "other",
    "🏠 Меню": "menu",
    "/start": "menu",
    "/help": "help",
    "/помощь": "help",
    "/cancel": "cancel",
}


def handle_update(update):
    if "callback_query" in update:
        return _on_callback(update["callback_query"])
    message = update.get("message") or update.get("edited_message")
    if not message:
        return
    chat_id = message["chat"]["id"]
    text = (message.get("text") or "").strip()
    action = MENU_TEXTS.get(text) or MENU_TEXTS.get(text.lower())

    if action == "catalog":
        show_catalog(chat_id)
    elif action == "status":
        show_status(chat_id)
    elif action == "other":
        show_rules(chat_id)
    elif action == "cancel":
        _cancel(chat_id)
    elif action == "help":
        send(chat_id,
             "Кнопки: Каталог — аккаунты в продаже, Мои заказы — статус брони, "
             "Прочее — правила замены и возврата, Меню — начало.\n"
             "Команды: /start, /shop, /status, /other, /cancel.",
             keyboard=REPLY_KEYBOARD)
    else:
        show_menu(chat_id)


def _on_callback(query):
    chat_id = query["message"]["chat"]["id"]
    # помним экран чата, чтобы менять именно его
    SCREENS.setdefault(chat_id, query["message"]["message_id"])
    from_user = query.get("from") or {}
    user_id = from_user.get("id")
    data = query.get("data") or ""

    if data == "catalog":
        _answer(query["id"], "")
        return show_catalog(chat_id)
    if data == "status":
        _answer(query["id"], "")
        return show_status(chat_id)
    if data == "other":
        _answer(query["id"], "")
        return show_rules(chat_id)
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
    account = db.session.get(Account, account_id)
    try:
        order = create_order(account_id, tg_user_id=user_id, tg_username=from_user.get("username"))
    except LookupError as error:
        _answer(query["id"], str(error), show_alert=True)
        return show_catalog(chat_id)

    minutes = current_app.config["SHOP_RESERVE_MINUTES"]
    name = (account.nick or account.email.split("@")[0]) if account else f"#{order.account_id}"
    _answer(query["id"], "Аккаунт забронирован")
    caption = (f"<b>{name}</b> · ${order.amount:.0f}\n\n"
               + RESERVED.format(name=name, minutes=minutes,
                                 amount=order.amount, currency=order.currency))
    show_screen(chat_id, caption, paid_buttons(order, account), media="card", account=account)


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


def _cancel(chat_id):
    order = db.session.scalar(
        select(ShopOrder).where(
            ShopOrder.tg_user_id == str(chat_id), ShopOrder.status == ShopOrder.PENDING
        ).order_by(ShopOrder.id.desc()).limit(1)
    )
    if order is None:
        send(chat_id, "Нет активной брони для отмены.", keyboard=REPLY_KEYBOARD)
        return
    cancel_reservation(order)
    send(chat_id, "✅ Бронь отменена, аккаунт снова в каталоге.", keyboard=REPLY_KEYBOARD)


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


# ============================================================
# НАСТРОЙКА БОТА
# ============================================================

BOT_COMMANDS = [
    {"command": "start", "description": "Меню"},
    {"command": "shop", "description": "Каталог аккаунтов"},
    {"command": "status", "description": "Мои заказы"},
    {"command": "other", "description": "Правила и контакты"},
    {"command": "cancel", "description": "Отменить бронь"},
    {"command": "help", "description": "Как пользоваться"},
]


def setup_bot():
    """Список команд в меню «…»; клавиатура приходит с каждым сообщением."""
    try:
        _api("setMyCommands", json={"commands": BOT_COMMANDS})
    except RuntimeError as error:
        log.warning("setMyCommands не прошёл: %s", error)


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

    setup_bot()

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
