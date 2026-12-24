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
import html
import json
import logging
import os
import re
import time
from datetime import datetime
from urllib.parse import quote, urlsplit

import requests
from flask import current_app
from sqlalchemy import select

from app import db
from app import referrals
from app import shopemoji
from app import mailpoll
from app import mailbot
from app import ka_bot, ka_parser, vinted_parser
from app.models import Account, PayPalAccount, ShopOrder, ShopSetting, User
from app.shop import (
    active_order,
    cancel_reservation,
    create_order,
    delete_sold_adspower_profiles,
    ensure_invoice,
    expire_stale_orders,
    file_for_order,
    is_enabled,
    mark_delivered,
    mark_delivery_failed,
    pending_deliveries,
    reconcile_orders,
    showcase,
    wipe_sold_mailboxes,
)
from app import shopcard
from app.shopcard import data_from_account, font_report, mask_nick, render_card
from app.shopcopy import (
    CATALOG_EMPTY,
    CATALOG_HINT,
    CHANNEL_TEXT,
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

# Баннер живёт в app/static/shop_banner.jpg и лежит в репозитории: его
# закидывает владелец (сейчас — через git), деплой его не трогает.
BANNER_PATH = shopcard.banner_path()

CAPTION_LIMIT = 1024

log = logging.getLogger(__name__)

# Состояние одного экрана на чат. Воркер однопоточный, словарь безопасен.
SCREENS = {}                                  # chat_id -> message_id
BANNER_FILE_ID = {"value": None}             # кэш file_id баннера
CARD_FILE_IDS = {}                            # account_id -> (сигнатура, file_id)
KEYBOARD_SENT = set()                         # чаты, где клавиатура уже показана
PENDING_SLOT = {}                             # chat_id -> слот, ждущий эмодзи
PENDING_BG = {}                               # chat_id -> фон, ждущий картинку
# Признак «фон» в PENDING_BG, означающий главную картинку, а не фон карточки
BANNER_KEY = "__banner__"
# Имя бота для реферальной ссылки: из конфига или getMe (один раз).
BOT_USERNAME = {"value": None}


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
# Все эмодзи идут через слоты app.shopemoji: если владелец привязал свой
# кастомный эмодзи (Telegram разрешает это в личных чатах), он встанет на
# кнопку через icon_custom_emoji_id; иначе остаётся обычный emoji в тексте.

def menu_buttons():
    return [
        [shopemoji.button("catalog", callback_data="catalog")],
        [shopemoji.button("orders", callback_data="status"),
         shopemoji.button("rules", callback_data="other")],
        [shopemoji.button("channel", callback_data="channel"),
         shopemoji.button("profile", callback_data="profile")],
        [shopemoji.button("download", callback_data="download_ad")],
    ]


# Постоянная клавиатура: разделы всегда под полем ввода, экран при этом один.
def reply_keyboard():
    return {
        "keyboard": [
            [shopemoji.button("catalog"), shopemoji.button("orders")],
            [shopemoji.button("download")],
            [shopemoji.button("rules"), shopemoji.button("channel")],
            [shopemoji.button("profile"), shopemoji.button("home")],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
        "input_field_placeholder": "Выбери раздел",
    }


def nav_back():
    return [[shopemoji.button("back", text="Каталог", callback_data="catalog"),
             shopemoji.button("home", callback_data="menu")]]


def catalog_buttons(accounts):
    """Строка каталога: дата реги · ник*** · цена. Иконка кнопки — плашка ТОП.

    У кнопки Telegram ровно одно место под иконку, поэтому для топовых
    аккаунтов ставим эмодзи ТОП, а обычным — ничего (пустая иконка ломает
    выравнивание, поэтому просто без icon_custom_emoji_id).
    """
    rows = []
    top_icon = shopemoji.icon_id("top")
    for account in accounts[:30]:
        price = f"${account.sold_price:.0f}" if account.sold_price else "—"
        name = mask_nick(account.nick or (account.email or "").split("@")[0] or f"#{account.id}")
        since = account.reg_date.strftime("%d.%m.%Y") if account.reg_date else "—"
        label = f"{since} · {name} · {price}"
        button = {"text": label[:64], "callback_data": f"card:{account.id}"}
        if account.is_top and top_icon:
            button["icon_custom_emoji_id"] = top_icon
        rows.append([button])
    if not rows:
        return [[{"text": "Пока нет аккаунтов", "callback_data": "noop"}]]
    rows.append([shopemoji.button("refresh", callback_data="catalog")])
    rows.append(nav_back()[-1])
    return rows


def card_buttons(account):
    price = f"${account.sold_price:.0f}" if account.sold_price else ""
    return [
        [shopemoji.button("buy", text=f"Купить{(' за ' + price) if price else ''}",
                          style="success", callback_data=f"buy:{account.id}")],
        nav_back()[-1],
    ]


def paid_buttons(order, account):
    return [
        [{"text": "Оплатить", "url": order.pay_link or order_bot_link(order),
          "style": "success"}],
        [shopemoji.button("orders", text="Мой статус", callback_data="status")],
        nav_back()[-1],
    ]


# ============================================================
# ЭКРАН
# ============================================================

def show_screen(chat_id, caption, buttons, *, media="banner", account=None, keyboard=True):
    """Меняет экран на месте; новое сообщение — только если менять нечего."""
    caption = caption[:CAPTION_LIMIT]
    ref = _photo_ref(chat_id, media, account)
    message_id = SCREENS.get(chat_id)

    if message_id:
        edited = (_edit_media(chat_id, message_id, ref, caption, buttons) if ref
                  else _edit_caption(chat_id, message_id, caption, buttons))
        if edited:
            if keyboard:
                ensure_keyboard(chat_id)
            return

    SCREENS[chat_id] = _send_screen(chat_id, caption, buttons, ref)
    if keyboard:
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
        # фон меняется независимо от аккаунта — новое поколение ломает старый кэш
        shopcard.background_generation(),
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
    # В InputMediaPhoto файл лежит в поле media (не photo): Telegram отвечает
    # "can't parse InputMedia: media not found", если назвать его иначе.
    if ref.get("file_id"):
        media = {"type": "photo", "media": ref["file_id"], "caption": caption, "parse_mode": "HTML"}
        try:
            _api("editMessageMedia", json={
                "chat_id": chat_id, "message_id": message_id,
                "media": media, "reply_markup": markup,
            })
            return True
        except RuntimeError as error:
            return _recover_edit(chat_id, message_id, caption, buttons, error)

    media = {"type": "photo", "media": "attach://photo", "caption": caption, "parse_mode": "HTML"}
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
        send(chat_id, "Выбери раздел 👇", keyboard=reply_keyboard())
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
    caption = shopemoji.header("catalog", WELCOME.format(minutes=minutes))
    show_screen(chat_id, caption, menu_buttons())


def show_catalog(chat_id):
    accounts = showcase(owner_ids())
    minutes = current_app.config["SHOP_RESERVE_MINUTES"]
    if not accounts:
        caption = shopemoji.header("catalog", "<b>Доступные аккаунты</b>") + f"\n\n{CATALOG_EMPTY}"
        show_screen(chat_id, caption, menu_buttons())
        return
    caption = (shopemoji.header("catalog", f"<b>Доступные аккаунты</b> ({len(accounts)})") + "\n\n"
               + CATALOG_HINT.format(minutes=minutes))
    show_screen(chat_id, caption, catalog_buttons(accounts))


def card_caption(account):
    """Подпись карточки аккаунта для покупателя."""
    name = mask_nick(account.nick or (account.email or "").split("@")[0] or f"#{account.id}")
    price = f"${account.sold_price:.0f}" if account.sold_price else "цена по запросу"
    note = (account.buyer_note or "").strip()
    note_block = ""
    if note:
        if len(note) > 400:
            note = note[:399] + "…"
        note_block = f"📝 {html.escape(note)}\n\n"
    return f"<b>{name}</b> · {price}\n\n{note_block}{rules_for(account)}"


def show_card(chat_id, account_id):
    account = db.session.get(Account, account_id)
    if account is None or not account.shop_ready:
        show_screen(chat_id, "🚫 Этот аккаунт уже продали или сняли с продажи.", menu_buttons())
        return
    show_screen(chat_id, card_caption(account), card_buttons(account),
                media="card", account=account)


def show_rules(chat_id):
    buttons = [
        [shopemoji.button("contact", url=shop_contact())],
        nav_back()[-1],
    ]
    show_screen(chat_id, shopemoji.header("rules", GENERAL_RULES), buttons)


def channel_url():
    return current_app.config.get("TELEGRAM_CHANNEL_URL", "").strip()


def _subscription_status(user_id):
    channel = current_app.config.get("TELEGRAM_SUBSCRIPTION_CHANNEL_ID") or ""
    if not channel:
        try:
            url = urlsplit(channel_url())
        except ValueError:
            return None
        name = url.path.strip("/")
        if url.hostname == "t.me" and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]+", name):
            channel = f"@{name}"
    if not channel or not user_id:
        return None
    try:
        member = _api("getChatMember", json={"chat_id": channel, "user_id": user_id})
    except (requests.RequestException, ValueError, RuntimeError):
        log.warning("Не удалось проверить подписку на канал витрины %s", channel)
        return None
    status = member.get("status")
    return status in ("creator", "administrator", "member") or (
        status == "restricted" and member.get("is_member") is True
    )


def _show_subscription_prompt(chat_id, status):
    text = "Чтобы пользоваться ботом, подпишись на наш канал и нажми «Проверить подписку»."
    if status is None:
        text += "\n\nСейчас не удалось проверить подписку. Попробуй чуть позже."
    url = channel_url()
    buttons = [[{"text": "Подписаться на канал", "url": url}]] if url else []
    buttons.append([{"text": "Проверить подписку", "callback_data": "check_subscription"}])
    send(chat_id, text, buttons=buttons)


def show_channel(chat_id):
    """Экран канала: зачем он нужен и кнопка подписки."""
    url = channel_url()
    if not url:
        show_screen(chat_id, "Канал пока не настроен.", menu_buttons())
        return
    buttons = [
        [shopemoji.button("subscribe", text="Подписаться", url=url)],
        nav_back()[-1],
    ]
    show_screen(chat_id, shopemoji.header("channel", CHANNEL_TEXT), buttons)


# ============================================================
# ПРОФИЛЬ И РЕФЕРАЛЬНАЯ ПРОГРАММА
# ============================================================

WITHDRAW_LABELS = {
    referrals.WITHDRAWAL_PENDING: "в обработке",
    referrals.WITHDRAWAL_MANUAL: "ручная выплата",
    referrals.WITHDRAWAL_CHEQUE: "чек выпущен",
    referrals.WITHDRAWAL_COMPLETED: "чек погашен",
    referrals.WITHDRAWAL_MANUAL_PAID: "выплачено вручную",
    referrals.WITHDRAWAL_REJECTED: "отклонено",
    referrals.WITHDRAWAL_CANCELLED: "чек отменён",
}


def _usd(value):
    return f"${float(value or 0):.2f}"


def _bot_username():
    configured = (current_app.config.get("TELEGRAM_BOT_USERNAME") or "").strip().lstrip("@")
    if configured:
        return configured
    if BOT_USERNAME["value"]:
        return BOT_USERNAME["value"]
    try:
        me = _api("getMe")
    except (requests.RequestException, ValueError, RuntimeError):
        return ""
    username = str((me or {}).get("username") or "").strip().lstrip("@")
    if username:
        BOT_USERNAME["value"] = username
    return username


def referral_link(profile):
    username = _bot_username()
    if not username or profile is None:
        return ""
    return f"https://t.me/{username}?start=ref_{profile.code}"


def _accrual_line(accrual, now):
    when = accrual.created_at.strftime("%d.%m %H:%M") if accrual.created_at else ""
    net = accrual.net_amount
    reversed_total = float(accrual.reversed_amount or 0)
    if accrual.status == "reversed" or net <= 0:
        money = f"<s>+{_usd(accrual.amount)}</s> (сторно)"
        state = "сторнировано"
    elif reversed_total > 0:
        money = f"+{_usd(net)} (сторно {_usd(reversed_total)})"
        state = "сторнировано частично"
    else:
        money = f"+{_usd(net)}"
        if accrual.hold_until and accrual.hold_until > now:
            state = "в холде до " + accrual.hold_until.strftime("%d.%m %H:%M")
        else:
            state = "доступно"
    return f"• {when} · заказ {_usd(accrual.order_amount)} → {money} · {state}"


def show_profile(chat_id, user_id=None, username=None):
    """Профиль покупателя: ссылка, приглашённые, баланс и история."""
    user_id = user_id or chat_id
    profile = referrals.get_or_create_profile(user_id, username)
    bal = referrals.balance(user_id)
    link = referral_link(profile)
    minimum = referrals.min_withdrawal()

    lines = ["👤 <b>Профиль и рефералы</b>", ""]
    if link:
        lines += [
            "🔗 <b>Твоя ссылка</b> — 5% с каждой оплаченной покупки приглашённых:",
            f"<code>{html.escape(link)}</code>",
            "",
        ]
    else:
        lines += ["🔗 Реферальная ссылка временно недоступна.", ""]
    lines += [
        f"👥 Приглашено: <b>{referrals.count_invited(user_id)}</b>",
        f"⏳ В холде (48 ч): <b>{_usd(bal['hold'])}</b>",
        f"💵 Доступно: <b>{_usd(bal['available'])}</b> · вывод от {_usd(minimum)}",
    ]

    accruals = referrals.accrual_history(user_id, limit=4)
    lines += ["", "📜 <b>История начислений</b>"]
    if accruals:
        now = datetime.utcnow()
        for accrual in accruals:
            lines.append(_accrual_line(accrual, now))
    else:
        lines.append("Пока нет начислений.")

    withdrawals = referrals.withdrawal_history(user_id, limit=3)
    if withdrawals:
        lines += ["", "💸 <b>Выводы</b>"]
        for item in withdrawals:
            when = item.created_at.strftime("%d.%m") if item.created_at else ""
            lines.append(
                f"• {when} · {_usd(item.amount)} · "
                f"{WITHDRAW_LABELS.get(item.status, item.status)}"
            )

    buttons = []
    if link:
        share = (
            "https://t.me/share/url?url="
            + quote(link, safe="")
            + "&text="
            + quote("Аккаунты Kleinanzeigen — 5% с покупок по моей ссылке", safe="")
        )
        buttons.append([{"text": "Поделиться ссылкой", "url": share}])
    buttons.append([{"text": "Вывести", "callback_data": "withdraw", "style": "success"}])
    buttons.append(nav_back()[-1])
    show_screen(chat_id, "\n".join(lines), buttons)


def _parse_cents(data):
    try:
        value = int(str(data).rsplit(":", 1)[1])
    except (IndexError, ValueError, TypeError):
        return None
    return value if value > 0 else None


def _withdraw_options(available, minimum):
    """Полная доступная сумма + удобные пресеты (не больше 5 кнопок)."""
    amounts = []
    if available + 0.001 < minimum:
        return amounts
    amounts.append(round(float(available), 2))
    for preset in (10.0, 20.0, 50.0, 100.0):
        if preset + 0.001 > available or preset + 0.001 < minimum:
            continue
        if any(abs(preset - existing) <= 0.004 for existing in amounts):
            continue
        amounts.append(preset)
    return amounts


def show_withdraw(chat_id, user_id=None):
    user_id = user_id or chat_id
    bal = referrals.balance(user_id)
    minimum = referrals.min_withdrawal()
    asset = (current_app.config.get("XROCKET_ASSET") or "USDT").upper()
    lines = ["💸 <b>Вывод средств</b>", ""]
    options = _withdraw_options(bal["available"], minimum)
    if not options:
        lines += [
            f"Доступно: <b>{_usd(bal['available'])}</b>",
            f"Минимум для вывода: <b>{_usd(minimum)} {asset}</b>.",
            "",
            "Начисления становятся доступны через 48 часов после оплаты заказа.",
        ]
        buttons = [
            [{"text": "Назад в профиль", "callback_data": "profile"}],
            nav_back()[-1],
        ]
        show_screen(chat_id, "\n".join(lines), buttons)
        return

    lines += [
        f"Доступно: <b>{_usd(bal['available'])}</b>",
        f"Минимум: <b>{_usd(minimum)} {asset}</b>.",
        "",
        "Выбери сумму — выпущу персональный чек xRocket на твой Telegram."
        " Если автовыпуск не пройдёт, заявка уйдёт администратору.",
    ]
    buttons = []
    for index, amount in enumerate(options):
        cents = int(round(amount * 100))
        label = f"Вывести всё ({_usd(amount)})" if index == 0 else _usd(amount)
        buttons.append([{
            "text": label,
            "callback_data": f"withdraw_sum:{cents}",
            "style": "success",
        }])
    buttons.append([{"text": "Назад в профиль", "callback_data": "profile"}])
    show_screen(chat_id, "\n".join(lines), buttons)


def _show_withdraw_confirm(chat_id, user_id, cents):
    if cents is None:
        show_screen(chat_id, "🚫 Некорректная сумма вывода.", [[
            {"text": "Назад в профиль", "callback_data": "profile"}
        ]])
        return
    amount = round(cents / 100.0, 2)
    bal = referrals.balance(user_id)
    minimum = referrals.min_withdrawal()
    if amount + 0.001 < minimum or amount > bal["available_raw"] + 0.001:
        show_withdraw(chat_id, user_id)
        return
    asset = (current_app.config.get("XROCKET_ASSET") or "USDT").upper()
    caption = (
        "💸 <b>Подтверждение вывода</b>\n\n"
        f"Сумма: <b>{_usd(amount)} {html.escape(asset)}</b>\n\n"
        "На твой Telegram придёт персональный чек xRocket — погасить его "
        "сможешь только ты. Если автоматический выпуск не пройдёт, заявка "
        "уйдёт администратору на ручную выплату."
    )
    buttons = [
        [{
            "text": f"Подтвердить вывод {_usd(amount)}",
            "callback_data": f"withdraw_do:{cents}",
            "style": "success",
        }],
        [{"text": "Назад", "callback_data": "withdraw"}],
    ]
    show_screen(chat_id, caption, buttons)


def _notify_manual_withdrawal(withdrawal, username=None):
    """Сообщает администратору о ручной заявке (если не выдан чек)."""
    owner = str(current_app.config.get("TELEGRAM_OWNER_ID") or "").strip()
    if not owner:
        return
    who = f"@{username} ({withdrawal.user_tg_id})" if username else str(withdrawal.user_tg_id)
    reason = (withdrawal.error or "автовыплата отключена")[:300]
    text = (
        "💸 <b>Ручная заявка на вывод</b>\n"
        f"Заявка: <b>#{withdrawal.id}</b>\n"
        f"Пользователь: {html.escape(who)}\n"
        f"Сумма: <b>{_usd(withdrawal.amount)} {html.escape(withdrawal.asset)}</b>\n"
        f"Причина: {html.escape(reason)}\n\n"
        f"Выплачено: <code>/withdraw_paid {withdrawal.id}</code>\n"
        f"Отклонить: <code>/withdraw_reject {withdrawal.id} причина</code>"
    )
    try:
        send(owner, text)
    except Exception as error:  # noqa: BLE001 — уведомление не должно ломать вывод
        log.warning("не удалось уведомить админа о выводе #%s: %s", withdrawal.id, error)


def _submit_withdraw(chat_id, user_id, username, cents, callback_id):
    if cents is None:
        _answer(callback_id, "Некорректная сумма", show_alert=True)
        return show_withdraw(chat_id, user_id)
    amount = round(cents / 100.0, 2)
    try:
        withdrawal = referrals.create_withdrawal(user_id, amount)
    except ValueError as error:
        _answer(callback_id, str(error), show_alert=True)
        return show_withdraw(chat_id, user_id)
    except Exception:  # noqa: BLE001 — заявка не должна ронять воркер
        current_app.logger.exception("вывод #%s: не удалось создать заявку", user_id)
        _answer(callback_id, "Не удалось создать заявку. Попробуй ещё раз.", show_alert=True)
        return show_profile(chat_id, user_id, username)

    if withdrawal.status in (referrals.WITHDRAWAL_CHEQUE, referrals.WITHDRAWAL_COMPLETED):
        _answer(callback_id, "Чек xRocket выпущен")
        buttons = []
        if withdrawal.cheque_link:
            buttons.append([{
                "text": f"Получить чек {_usd(withdrawal.amount)}",
                "url": withdrawal.cheque_link,
                "style": "success",
            }])
        buttons.append([{"text": "В профиль", "callback_data": "profile"}])
        caption = (
            "✅ <b>Чек xRocket выпущен</b>\n\n"
            f"Сумма: <b>{_usd(withdrawal.amount)} {html.escape(withdrawal.asset)}</b>\n"
            "Нажми «Получить чек» — он персональный и погасить его сможет только твой Telegram.\n\n"
            f"Заявка #{withdrawal.id}"
        )
        show_screen(chat_id, caption, buttons)
        return

    if withdrawal.status == referrals.WITHDRAWAL_CANCELLED:
        _answer(callback_id, "Чек отменён, сумма вернулась на баланс")
        return show_profile(chat_id, user_id, username)

    _answer(callback_id, "Заявка на вывод создана")
    _notify_manual_withdrawal(withdrawal, username)
    caption = (
        "📨 <b>Заявка на вывод создана</b>\n\n"
        f"Сумма: <b>{_usd(withdrawal.amount)} {html.escape(withdrawal.asset)}</b>\n"
        f"Заявка: <b>#{withdrawal.id}</b>\n\n"
        "Автоматический выпуск чека не подтверждён, поэтому заявка передана "
        "администратору на ручную выплату. Баланс зарезервирован."
    )
    buttons = [[{"text": "В профиль", "callback_data": "profile"}]]
    show_screen(chat_id, caption, buttons)


ORDER_LABELS = {
    ShopOrder.PENDING: "ждёт оплаты",
    ShopOrder.PAID: "оплачен",
    ShopOrder.DELIVERED: "выдан",
    ShopOrder.CANCELLED: "отменён",
    ShopOrder.EXPIRED: "бронь истекла",
    ShopOrder.FAILED: "ошибка выдачи",
}


def _order_name(order):
    account = db.session.get(Account, order.account_id)
    return mask_nick((account.nick or account.email.split("@")[0]) if account
                     else f"#{order.account_id}")


def _minutes_left(order):
    seconds = (order.expires_at - datetime.utcnow()).total_seconds()
    return max(1, int(seconds // 60))


def _print_order(order, name):
    """Одна строка списка: ник · цена · человеческий статус."""
    if order.is_active:
        return f"<b>{name}</b> · ${order.amount:.0f} · ждёт оплаты, ещё {_minutes_left(order)} мин"
    return f"<b>{name}</b> · ${order.amount:.0f} · {ORDER_LABELS.get(order.status, order.status)}"


def show_status(chat_id, user_id=None):
    user_id = user_id or chat_id
    orders = db.session.scalars(
        select(ShopOrder).where(ShopOrder.tg_user_id == str(user_id))
        .order_by(ShopOrder.id.desc()).limit(8)
    ).all()
    if not orders:
        show_screen(chat_id, "📋 <b>Ваши заказы</b>\n\nУ вас пока нет заказов.", menu_buttons())
        return

    lines = ["📋 <b>Ваши заказы</b>", ""]
    buttons = []
    for order in orders:
        name = _order_name(order)
        lines.append(_print_order(order, name))
        label = f"Счёт · {name} · ${order.amount:.0f}"
        if len(label) > 64:
            label = f"Счёт · {name}"
        buttons.append([{"text": label, "callback_data": f"order:{order.id}"}])
    lines += ["", "Нажми на заказ — покажу счёт и кнопку оплаты."]
    buttons.append(nav_back()[-1])
    show_screen(chat_id, "\n".join(lines), buttons)


def show_order(chat_id, order_id, user_id=None):
    """Счёт одного заказа: сумма, срок брони и рабочая кнопка оплаты."""
    user_id = user_id or chat_id
    order = db.session.get(ShopOrder, order_id)
    if order is None or str(order.tg_user_id or "") != str(user_id):
        show_screen(chat_id, "🚫 Заказ не найден.", menu_buttons())
        return

    name = _order_name(order)
    back = [[shopemoji.button("orders", text="Мои заказы", callback_data="status")]]
    price = f"${order.amount:.0f}"

    if order.is_active:
        link = order.pay_link
        caption = (f"🔒 <b>{name}</b> забронирован на {_minutes_left(order)} мин.\n"
                   f"К оплате: <b>{price}</b> ({order.currency})\n\n"
                   "Переведи USDT через @xRocket — файл с данными придёт сюда "
                   "автоматически.")
        if link:
            buttons = [[{"text": f"Оплатить {price}", "url": link, "style": "success"}],
                       [{"text": "Отменить бронь", "callback_data": f"cancel:{order.id}",
                         "style": "danger"}],
                       back[0]]
        else:
            buttons = [[{"text": "Получить счёт", "callback_data": f"pay:{order.id}",
                         "style": "success"}],
                       [{"text": "Отменить бронь", "callback_data": f"cancel:{order.id}",
                         "style": "danger"}],
                       back[0]]
        show_screen(chat_id, caption, buttons)
        return

    if order.status in (ShopOrder.PAID, ShopOrder.DELIVERED):
        caption = (f"✅ <b>{name}</b> · {price} — оплачен.\n\n"
                   "Файл с данными отправлен в этот чат. Если его нет — напиши "
                   "нам, выдадим повторно.")
    elif order.status == ShopOrder.EXPIRED:
        caption = (f"⌛ <b>{name}</b> · {price} — бронь истекла, "
                   "аккаунт вернулся в каталог.")
    elif order.status == ShopOrder.CANCELLED:
        caption = f"🚫 <b>{name}</b> · {price} — бронь отменена."
    else:
        caption = (f"⚠️ <b>{name}</b> · {price} — {ORDER_LABELS.get(order.status, order.status)}. "
                   "Напиши нам, разберёмся.")
    show_screen(chat_id, caption,
                [[shopemoji.button("contact", url=shop_contact())], back[0]])


# ============================================================
# ОБРАБОТКА АПДЕЙТОВ
# ============================================================

# Разделы клавиатуры ищем по слову, а не по точному совпадению: текст кнопки
# меняется, когда владелец привязывает свой кастомный эмодзи (эмодзи уезжает из
# текста в icon_custom_emoji_id), и точное сравнение тогда перестало бы работать.
SECTION_KEYWORDS = {
    "каталог": "catalog",
    "/shop": "catalog",
    "/catalog": "catalog",
    "скачать объявление": "download_ad",
    "/download": "download_ad",
    "/ad": "download_ad",
    "мои заказы": "status",
    "/status": "status",
    "прочее": "other",
    "/other": "other",
    "правила": "other",
    "/правила": "other",
    "меню": "menu",
    "/start": "menu",
    "канал": "channel",
    "/channel": "channel",
    "/канал": "channel",
    "профиль": "profile",
    "/profile": "profile",
    "реферал": "profile",
    "/help": "help",
    "помощь": "help",
    "/cancel": "cancel",
    "отменить": "cancel",
}

EMOJI_COMMANDS = {"/emoji": "list", "/эмодзи": "list", "/emojis": "list",
                  "/emojireset": "reset", "/emoji_reset": "reset"}

START_REF_RE = re.compile(r"^/start(?:@\w+)?\s+ref_([A-Za-z0-9_-]+)", re.IGNORECASE)


def _capture_referral(user_id, text, username=None):
    """Запоминает переход по /start ref_<код> ДО проверки подписки на канал.

    Иначе приглашение терялось бы у нового пользователя, который ещё не
    подписан: бот показывал бы только экран подписки.
    """
    match = START_REF_RE.match((text or "").strip())
    if not match:
        return None
    try:
        result = referrals.record_referral_click(user_id, match.group(1), username)
    except Exception:  # noqa: BLE001 — рефпереход не должен ломать /start
        current_app.logger.exception("не удалось сохранить реферальный переход")
        db.session.rollback()
        return None
    log.info("реферальный переход: user=%s code=%s result=%s",
             user_id, match.group(1), result)
    return result


def _owner_referral_command(chat_id, text, message=None):
    """Владельческие команды рефералки/выплат. True — команда обработана."""
    parts = (text or "").strip().split()
    if not parts:
        return False
    command = parts[0].split("@", 1)[0].lower()
    args = parts[1:]
    known = {"/referrals", "/withdrawals", "/withdraw_paid", "/withdraw_reject",
             "/reverse", "/refund"}
    if command not in known:
        return False
    if not _is_owner(chat_id, message):
        send(chat_id, "Команда доступна только владельцу.")
        return True

    if command == "/referrals":
        summary = referrals.admin_summary()
        totals = summary["totals"]
        lines = [
            "📊 <b>Реферальная программа</b>",
            f"Начислено: <b>{_usd(totals['gross'])}</b> (заказов: {totals['count']})",
            f"В холде: <b>{_usd(totals['hold'])}</b> · доступно: <b>{_usd(totals['available'])}</b>",
            f"Сторнировано: <b>{_usd(totals['reversed'])}</b> · чистыми: <b>{_usd(totals['net'])}</b>",
            "",
            "🏷 <b>По источникам (долг продавцов)</b>",
        ]
        if summary["sources"]:
            for key, item in sorted(summary["sources"].items()):
                lines.append(
                    f"• <b>{html.escape(key)}</b>: начислено {_usd(item['gross'])}, "
                    f"сторно {_usd(item['reversed'])}, чистыми {_usd(item['net'])}"
                )
        else:
            lines.append("Пока нет начислений.")
        withdrawals = summary["withdrawals"]
        counts = withdrawals["counts"]
        lines += [
            "",
            "💸 <b>Выплаты</b>",
            f"Ручных заявок: {counts['manual']} · активных чеков: {counts['cheque']} · "
            f"выплачено: {counts['paid']} на {_usd(withdrawals['paid'])}",
            f"Зарезервировано под вывод: {_usd(withdrawals['reserved'])}",
            "Ручные заявки: /withdrawals",
        ]
        send(chat_id, "\n".join(lines))
        return True

    if command == "/withdrawals":
        rows = referrals.manual_withdrawals(limit=10)
        if not rows:
            send(chat_id, "Ручных заявок на вывод нет.")
            return True
        lines = ["💸 <b>Ручные заявки на вывод</b>", ""]
        for item in rows:
            reason = (item.error or "")[:120]
            lines.append(
                f"#{item.id} · <b>{_usd(item.amount)} {html.escape(item.asset)}</b> · "
                f"tg <code>{html.escape(str(item.user_tg_id))}</code> · {item.status}"
                + (f"\n   <i>{html.escape(reason)}</i>" if reason else "")
            )
        lines += ["", "Выплачено: <code>/withdraw_paid ID</code>",
                  "Отклонить: <code>/withdraw_reject ID причина</code>"]
        send(chat_id, "\n".join(lines))
        return True

    if command in ("/withdraw_paid", "/withdraw_reject"):
        if not args or not args[0].isdigit():
            send(chat_id, f"Формат: <code>{command} ID [комментарий]</code>")
            return True
        withdrawal_id = int(args[0])
        note = " ".join(args[1:]).strip() or None
        try:
            if command == "/withdraw_paid":
                withdrawal = referrals.mark_manual_paid(withdrawal_id, note)
            else:
                withdrawal = referrals.reject_withdrawal(withdrawal_id, note)
        except (LookupError, ValueError) as error:
            send(chat_id, f"Не получилось: {html.escape(str(error))}")
            return True
        if command == "/withdraw_paid":
            send(chat_id, f"✅ Заявка #{withdrawal.id} на {_usd(withdrawal.amount)} "
                          "отмечена выплаченной вручную.")
            try:
                send(withdrawal.user_tg_id,
                     f"✅ Выплата {_usd(withdrawal.amount)} по заявке #{withdrawal.id} выполнена.")
            except Exception:  # noqa: BLE001
                pass
        else:
            send(chat_id, f"🚫 Заявка #{withdrawal.id} отклонена; "
                          f"{_usd(withdrawal.amount)} вернулись на доступный баланс.")
            try:
                send(withdrawal.user_tg_id,
                     f"🚫 Заявка на вывод #{withdrawal.id} отклонена. "
                     f"{_usd(withdrawal.amount)} возвращены на доступный баланс.")
            except Exception:  # noqa: BLE001
                pass
        return True

    # /reverse или /refund: сторно реферального бонуса по заказу (возврат/замена).
    if not args or not args[0].isdigit():
        send(chat_id, f"Формат: <code>{command} ID_ЗАКАЗА [сумма_бонуса] [причина]</code>")
        return True
    order_id = int(args[0])
    amount = None
    rest = args[1:]
    if rest:
        try:
            amount = float(rest[0].replace(",", "."))
        except ValueError:
            amount = None
        else:
            rest = rest[1:]
    reason = " ".join(rest).strip() or "возврат/замена (админ)"
    accrual = referrals.reverse_for_order(
        order_id, amount=amount, reason=reason, commit=True
    )
    if accrual is None:
        send(chat_id, f"По заказу #{order_id} реферального начисления нет.")
        return True
    net = accrual.net_amount
    send(chat_id,
         f"↩️ Бонус по заказу #{order_id} сторнирован. "
         f"Чистое начисление теперь <b>{_usd(net)}</b>, "
         f"статус: {html.escape(accrual.status)}.")
    return True


def _has_purchased_account(user_id):
    """Был ли у пользователя хотя бы один оплаченный/выданный заказ."""
    if not user_id:
        return False
    order_id = db.session.scalar(
        select(ShopOrder.id).where(
            ShopOrder.tg_user_id == str(user_id),
            ShopOrder.status.in_([ShopOrder.PAID, ShopOrder.DELIVERED]),
        ).limit(1)
    )
    return order_id is not None


def show_download_prompt(chat_id, user_id):
    """Экран «Скачать объявление» — ссылку присылают следующим сообщением."""
    bought = _has_purchased_account(user_id)
    log.info("download_ad: кнопка user_id=%s bought=%s", user_id, bought)
    if not bought:
        caption = ("📥 <b>Скачать объявление</b>\n\n"
                   "Функция доступна тем, кто купил хотя бы один аккаунт.")
    else:
        caption = ("📥 <b>Скачать объявление</b>\n\n"
                   "Пришли ссылку на объявление Kleinanzeigen или Vinted — "
                   "бот пришлёт фотографии, описание и цену.")
    show_screen(chat_id, caption, menu_buttons())


def _listing_caption(data, description=""):
    """Подпись к фото как в канале: название, цена, характеристики, город
    и описание цитатой, если всё умещается в лимит подписи Telegram."""
    lines = []
    title = (data.get("title") or "").strip()
    if title:
        lines.append(f"🪧 <b>{html.escape(title[:250], quote=False)}</b>")
    price = (data.get("price") or "").strip()
    if price:
        lines.append(f"💶 <b>{html.escape(price, quote=False)}</b>")
    details = []
    for key, label in (("brand", "Marke"), ("size", "Größe"), ("condition", "Zustand")):
        value = str(data.get(key) or "").strip()
        if value:
            details.append(f"{label}: {html.escape(value, quote=False)}")
    if details:
        lines.append("🏷️ " + " · ".join(details))
    location = (data.get("location") or "").strip()
    if location:
        lines.append(f"📍 {html.escape(location, quote=False)}")
    caption = "\n".join(lines) or "🪧 Объявление"
    if description:
        caption = caption + "\n" + ka_bot.build_quote(description)
    return caption[:CAPTION_LIMIT] if not description else caption


def _send_listing_to_chat(chat_id, data):
    """Шлёт объявление одним постом, как в канале: фото + подпись с ценой
    и описанием. Длинное описание уходит следом цитатой."""
    description = (data.get("description") or "").strip()
    caption = _listing_caption(data)
    rest_description = ""
    if description and ka_bot._plain_len(caption) + 2 + len(description) <= 1020:
        caption = _listing_caption(data, description)
    elif description:
        rest_description = description
    images = list(data.get("images") or [])[:30]
    caption_delivered = False
    sent_photos = False

    for start in range(0, len(images), ka_bot.PHOTOS_PER_GROUP):
        chunk = images[start:start + ka_bot.PHOTOS_PER_GROUP]
        media, files = [], {}
        for offset, url in enumerate(chunk):
            content = ka_bot.download_image(url)
            if not content:
                continue
            key = f"photo{start + offset}"
            files[key] = (f"{key}.jpg", content, "image/jpeg")
            item = {"type": "photo", "media": f"attach://{key}"}
            if not caption_delivered and not media:
                item["caption"] = caption
                item["parse_mode"] = "HTML"
            media.append(item)
        if not media:
            continue
        has_caption = any("caption" in item for item in media)
        try:
            _api(
                "sendMediaGroup",
                data={"chat_id": chat_id, "media": json.dumps(media, ensure_ascii=False)},
                files=files,
            )
            sent_photos = True
            if has_caption:
                caption_delivered = True
            continue
        except Exception as error:  # noqa: BLE001 — пробуем по одной картинке
            log.warning("sendMediaGroup не прошёл (%s), шлю фото по одному", error)
        for key, (filename, content, mime) in files.items():
            payload = {"chat_id": chat_id, "parse_mode": "HTML"}
            if not caption_delivered:
                payload["caption"] = caption
            try:
                _api("sendPhoto", data=payload,
                     files={"photo": (filename, content, mime)})
                sent_photos = True
                caption_delivered = True
            except Exception as error:  # noqa: BLE001
                log.warning("sendPhoto не прошёл: %s", error)

    if not sent_photos or not caption_delivered:
        send(chat_id, caption)
        caption_delivered = True

    if rest_description:
        for chunk in ka_bot.split_text(rest_description, 3500):
            send(chat_id, ka_bot.build_quote(chunk, expandable=True))


def _edit_or_delete_message(chat_id, message_id, text=None):
    """Служебное сообщение «Загружаю…»: заменить на ошибку или удалить."""
    if not message_id:
        return
    try:
        if text is None:
            _api("deleteMessage", json={"chat_id": chat_id, "message_id": message_id})
        else:
            _api("editMessageText", json={"chat_id": chat_id, "message_id": message_id,
                                          "text": text, "parse_mode": "HTML"})
    except Exception:  # noqa: BLE001 — служебное сообщение не должно ломать выдачу
        pass


def _handle_listing_link(chat_id, user_id, text, username=None):
    """Обрабатывает ссылку KA/Vinted от пользователя бота. True — обработали."""
    link_ka = ka_parser.extract_link(text)
    link_vinted = None if link_ka else vinted_parser.extract_link(text)
    if not link_ka and not link_vinted:
        return False
    link = link_vinted or link_ka
    bought = _has_purchased_account(user_id)
    log.info("download_ad: ссылка user_id=%s username=%s bought=%s link=%s",
             user_id, username or "", bought, link[:200])
    if not bought:
        send(chat_id,
             "📥 Скачать объявление доступно после покупки хотя бы одного аккаунта.",
             keyboard=reply_keyboard())
        return True
    status = send(chat_id, "⏳ Загружаю объявление…")
    status_id = (status or {}).get("message_id") if isinstance(status, dict) else None
    try:
        if link_vinted:
            data = vinted_parser.parse_url(link_vinted)
        else:
            data = ka_parser.parse_url(link_ka)
    except Exception as error:  # noqa: BLE001
        log.warning("download_ad: ошибка загрузки user_id=%s link=%s: %s",
                    user_id, link[:200], error)
        error_text = (f"❌ Не получилось загрузить объявление: "
                      f"{html.escape(str(error)[:300])}")
        if status_id:
            _edit_or_delete_message(chat_id, status_id, error_text)
        else:
            send(chat_id, error_text)
        return True
    try:
        _send_listing_to_chat(chat_id, data)
        _edit_or_delete_message(chat_id, status_id)
        log.info("download_ad: отправлено user_id=%s username=%s link=%s",
                 user_id, username or "", link[:200])
    except Exception as error:  # noqa: BLE001
        log.exception("не удалось отправить объявление в чат %s", chat_id)
        error_text = (f"❌ Не получилось отправить объявление: "
                      f"{html.escape(str(error)[:200])}")
        if status_id:
            _edit_or_delete_message(chat_id, status_id, error_text)
        else:
            send(chat_id, error_text)
    return True


def _resolve(text):
    lowered = text.lower().strip()
    if lowered.startswith("/emoji"):
        return "emoji", EMOJI_COMMANDS.get(lowered, "list")
    if lowered.startswith("/bg") or lowered.startswith("/фон"):
        return "bg", None
    if lowered.startswith("/banner") or lowered.startswith("/баннер"):
        return "banner", None
    for keyword, action in SECTION_KEYWORDS.items():
        if keyword in lowered:
            return "section", action
    return None, None


def handle_update(update):
    if "callback_query" in update:
        return _on_callback(update["callback_query"])
    message = update.get("message") or update.get("edited_message")
    if not message:
        return
    if message["chat"].get("type", "private") != "private":
        return
    chat_id = message["chat"]["id"]
    text = (message.get("text") or "").strip()
    sender = message.get("from") or {}
    user_id = sender.get("id") or chat_id
    username = sender.get("username")

    # Реферальный код сохраняем ДО проверки подписки на канал.
    _capture_referral(user_id, text, username)

    subscribed = _subscription_status(user_id)
    if subscribed is not True:
        return _show_subscription_prompt(chat_id, subscribed)

    # владелец прислал эмодзи — привязываем его id к ожидающему слоту
    if _try_bind_emoji(chat_id, message):
        return

    # владелец прислал картинку для фона — сохраняем на сервер
    if _try_save_background(chat_id, message):
        return

    if _owner_referral_command(chat_id, text, message):
        return

    # Ссылка на объявление KA/Vinted — скачиваем фото/описание/цену.
    if _handle_listing_link(chat_id, user_id, text, username):
        return

    kind, action = _resolve(text)
    if kind == "emoji":
        return _emoji_command(chat_id, message, action)
    if kind == "bg":
        return _bg_command(chat_id, message)
    if kind == "banner":
        return _banner_command(chat_id, message)

    if action == "catalog":
        show_catalog(chat_id)
    elif action == "status":
        show_status(chat_id, user_id)
    elif action == "other":
        show_rules(chat_id)
    elif action == "channel":
        show_channel(chat_id)
    elif action == "profile":
        show_profile(chat_id, user_id, username)
    elif action == "download_ad":
        show_download_prompt(chat_id, user_id)
    elif action == "cancel":
        _cancel(chat_id, user_id)
    elif action == "help":
        send(chat_id,
             "Кнопки: Каталог — аккаунты в продаже, Мои заказы — статус брони, "
             "Скачать объявление — фото/описание/цена по ссылке KA или Vinted, "
             "Прочее — правила замены и возврата, Канал — новости магазина, "
             "Профиль — реферальная ссылка и вывод, Меню — начало.\n"
             "Команды: /start, /shop, /download, /status, /other, /channel, /profile, "
             "/cancel, /emoji — свои эмодзи на кнопках.",
             keyboard=reply_keyboard())
    else:
        show_menu(chat_id)


def _try_bind_emoji(chat_id, message):
    """Привязывает id кастомного эмодзи из сообщения владельца к ожидающему слоту.

    Telegram присылает id сам — в сущности custom_emoji. Поэтому владельцу
    достаточно отправить нужный эмодзи боту в личку, ничего искать руками не
    надо.
    """
    slot = PENDING_SLOT.get(chat_id)
    if not slot:
        return False
    if not _is_owner(chat_id, message):
        return False
    ids = shopemoji.extract_emoji_ids(message)
    if not ids:
        return False
    shopemoji.bind(slot, ids[0])
    PENDING_SLOT.pop(chat_id, None)
    send(chat_id,
         f"✅ Привязано к кнопке «{shopemoji.SLOTS[slot]['label']}». "
         f"Обновлю экран — /start, чтобы увидеть.")
    show_menu(chat_id)
    return True


def _is_owner(chat_id, message=None):
    """Кто может привязывать эмодзи.

    TELEGRAM_OWNER_ID из окружения — основной способ. Если он не задан,
    пускаем того, чей Telegram id уже записан в заказах витрины: этот человек
    точно владелец (он покупал у самого себя при тесте) и повторять id руками
    не придётся.
    """
    owner = shopemoji.owner_id()
    if owner:
        return str(chat_id) == owner
    known = db.session.scalars(
        select(ShopOrder.tg_user_id).where(ShopOrder.tg_user_id.is_not(None)).limit(3)
    ).all()
    return str(chat_id) in {str(v) for v in known}


def _download_file(file_path):
    """Скачивает файл, который бот получил от пользователя.

    getFile отдаёт относительный путь; сами файлы тянутся GET-ом с
    api.telegram.org и живут час, поэтому сохраняем сразу.
    """
    token = current_app.config["TELEGRAM_BOT_TOKEN"]
    response = requests.get(f"https://api.telegram.org/file/bot{token}/{file_path}", timeout=60)
    response.raise_for_status()
    return response.content


def _largest_file_id(message):
    """(file_id, подпись) самой большой картинки в сообщении: фото или документ."""
    photo = message.get("photo") or []
    if photo:
        best = max(photo, key=lambda size: size.get("file_size", 0))
        return best["file_id"], (message.get("caption") or "").strip()
    document = message.get("document")
    if document:
        return document["file_id"], (document.get("file_name") or "").strip()
    return None, ""


def _try_save_background(chat_id, message):
    """Кладёт присланный владельцем фон в app/static/shop_bg/ или меняет баннер."""
    key = PENDING_BG.get(chat_id)
    if not key:
        return False
    if not _is_owner(chat_id, message):
        return False
    file_id, _ = _largest_file_id(message)
    if not file_id:
        send(chat_id, "Жду картинку — пришли её фото или файлом.")
        return True

    PENDING_BG.pop(chat_id, None)
    try:
        data = _download_file(_api("getFile", json={"file_id": file_id})["file_path"])
        if key == BANNER_KEY:
            path, size = shopcard.save_banner(data)
            # file_id баннера кэшируется — со старым картинку больше не отдаём
            BANNER_FILE_ID["value"] = None
            send(chat_id, f"✅ Главная картинка заменена ({size[0]}x{size[1]}). "
                          "Проверь /start.")
            return True
        path, size = shopcard.save_background(key, data)
    except (RuntimeError, ValueError, requests.RequestException, OSError) as error:
        send(chat_id, f"❌ Не вышло сохранить: {error}")
        return True

    send(chat_id,
         f"✅ Фон «{key}» сохранён ({size[0]}x{size[1]}).\n"
         f"Осталось без фона: {', '.join(shopcard.missing_backgrounds()) or 'ничего'}. "
         "Карточки начнут использовать его сразу, рестарт не нужен.")
    return True


def _owner_only(chat_id):
    """Владельческая команда от чужого чата.

    Свой chat_id сообщаем: он не секрет (его видит сам пишущий), а без него
    владельцу нечем объяснить боту, кто он, если TELEGRAM_OWNER_ID не задан.
    """
    send(chat_id,
         "Эта команда только для владельца бота.\n"
         f"Если это ты — добавь в .env строку <code>TELEGRAM_OWNER_ID={chat_id}</code> "
         "и выполни <code>systemctl restart account-manager-bot</code>.")


def _banner_command(chat_id, message):
    if not _is_owner(chat_id, message):
        return _owner_only(chat_id)
    PENDING_BG[chat_id] = BANNER_KEY
    send(chat_id, "Пришли новую главную картинку (фото или файлом) — поставлю её в меню.")


def _bg_command(chat_id, message):
    if not _is_owner(chat_id, message):
        return _owner_only(chat_id)

    parts = (message.get("text") or "").split()
    if len(parts) < 2:
        report = shopcard.background_sizes()
        lines = [f"<code>{key:<14}</code> " + (f"{size[0]}x{size[1]}" if size else "нет файла")
                 for key, size in report.items()]
        send(chat_id,
             "<b>Фоны карточек</b>\n\n" + "\n".join(lines) +
             "\n\nЗагрузка: <code>/bg top_sehr</code> — и пришли картинку.\n"
             "Ключи: " + ", ".join(shopcard.BACKGROUND_FILES))
        return

    key = parts[1].strip().lower().lstrip("/")
    if key not in shopcard.BACKGROUND_FILES:
        send(chat_id, "Неизвестный фон. Есть: " + ", ".join(shopcard.BACKGROUND_FILES))
        return
    PENDING_BG[chat_id] = key
    send(chat_id, f"Пришли картинку для фона «{key}» — сохраню её на сервер.")


def _emoji_command(chat_id, message, mode):
    if not _is_owner(chat_id, message):
        return _owner_only(chat_id)
    if mode == "reset":
        shopemoji.reset_icons()
        send(chat_id, "✅ Все свои эмодзи сняты, кнопки вернулись к обычным.")
        show_menu(chat_id)
        return

    # /emoji catalog — ждём эмодзи для слота; /emoji без аргумента — список
    parts = (message.get("text") or "").split()
    if len(parts) > 1:
        slot = parts[1].strip().lower().lstrip("/")
        if slot not in shopemoji.SLOTS:
            send(chat_id, "Неизвестный слот. Доступные:\n\n" + shopemoji.slots_help())
            return
        PENDING_SLOT[chat_id] = slot
        send(chat_id,
             f"Пришли теперь эмодзи для «{shopemoji.SLOTS[slot]['label']}» — "
             "я сам прочитаю его id из сообщения.")
        return

    if not shopemoji.load_icons():
        send(chat_id,
             "Свои эмодзи пока не привязаны.\n\n" + shopemoji.slots_help() +
             "\n\nНапример: <code>/emoji catalog</code>, затем пришли нужный эмодзи.")
        return
    send(chat_id, "Сейчас привязано:\n\n" + shopemoji.slots_help() +
                  "\n\nСброс: <code>/emojireset</code>")


def _on_callback(query):
    message = query.get("message") or {}
    chat = message.get("chat") or {}
    if not chat or chat.get("type", "private") != "private":
        return _answer(query["id"], "Открой бота в личном чате.")
    chat_id = chat["id"]
    from_user = query.get("from") or {}
    user_id = from_user.get("id")
    data = query.get("data") or ""

    subscribed = _subscription_status(user_id)
    if subscribed is not True:
        if data == "check_subscription":
            text = "Подписка пока не найдена." if subscribed is False else "Проверка временно недоступна."
            return _answer(query["id"], text, show_alert=True)
        _answer(query["id"], "Сначала подтверди подписку на канал.")
        return _show_subscription_prompt(chat_id, subscribed)
    SCREENS.setdefault(chat_id, message["message_id"])
    if data == "check_subscription":
        _answer(query["id"], "Подписка подтверждена!")
        return show_menu(chat_id)

    if data == "catalog":
        _answer(query["id"], "")
        return show_catalog(chat_id)
    if data == "status":
        _answer(query["id"], "")
        return show_status(chat_id, user_id)
    if data == "other":
        _answer(query["id"], "")
        return show_rules(chat_id)
    if data == "channel":
        _answer(query["id"], "")
        return show_channel(chat_id)
    if data == "profile":
        _answer(query["id"], "")
        return show_profile(chat_id, user_id, from_user.get("username"))
    if data == "download_ad":
        _answer(query["id"], "")
        return show_download_prompt(chat_id, user_id)
    if data == "withdraw":
        _answer(query["id"], "")
        return show_withdraw(chat_id, user_id)
    if data.startswith("withdraw_sum:"):
        _answer(query["id"], "")
        return _show_withdraw_confirm(chat_id, user_id, _parse_cents(data))
    if data.startswith("withdraw_do:"):
        return _submit_withdraw(
            chat_id, user_id, from_user.get("username"), _parse_cents(data), query["id"]
        )
    if data == "menu":
        _answer(query["id"], "")
        return show_menu(chat_id)
    if data.startswith("card:"):
        _answer(query["id"], "")
        return show_card(chat_id, int(data.split(":", 1)[1]))
    if data.startswith("order:"):
        _answer(query["id"], "")
        return show_order(chat_id, int(data.split(":", 1)[1]), user_id)
    if data.startswith("cancel:"):
        return _cancel_one(chat_id, int(data.split(":", 1)[1]), query["id"], user_id)
    if data.startswith("pay:"):
        return _pay_again(chat_id, int(data.split(":", 1)[1]), query["id"], user_id)
    if not data.startswith("buy:"):
        _answer(query["id"], "")
        return

    account_id = int(data.split(":", 1)[1])
    account = db.session.get(Account, account_id)
    try:
        order = create_order(account_id, tg_user_id=user_id, tg_username=from_user.get("username"))
    except LookupError as error:
        # аккаунт уже у него в брони — не ругаемся, а показываем его счёт
        mine = active_order(account_id)
        if mine is not None and str(mine.tg_user_id or "") == str(user_id):
            _answer(query["id"], "У тебя уже есть бронь этого аккаунта")
            return show_order(chat_id, mine.id, user_id)
        _answer(query["id"], str(error), show_alert=True)
        return show_catalog(chat_id)

    minutes = current_app.config["SHOP_RESERVE_MINUTES"]
    # ник маскируем и здесь: полностью он не светится нигде в боте
    name = mask_nick((account.nick or account.email.split("@")[0]) if account
                     else f"#{order.account_id}")
    _answer(query["id"], "Аккаунт забронирован")
    caption = (f"{shopemoji.inline('reserve', '🔒')} <b>{name}</b> · ${order.amount:.0f}\n\n"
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


def _cancel(chat_id, user_id=None):
    user_id = user_id or chat_id
    order = db.session.scalar(
        select(ShopOrder).where(
            ShopOrder.tg_user_id == str(user_id), ShopOrder.status == ShopOrder.PENDING
        ).order_by(ShopOrder.id.desc()).limit(1)
    )
    if order is None:
        send(chat_id, "Нет активной брони для отмены.", keyboard=reply_keyboard())
        return
    cancel_reservation(order)
    send(chat_id, "✅ Бронь отменена, аккаунт снова в каталоге.", keyboard=reply_keyboard())


def _cancel_one(chat_id, order_id, callback_id, user_id=None):
    """Отмена конкретной брони из списка «Мои заказы»."""
    user_id = user_id or chat_id
    order = db.session.get(ShopOrder, order_id)
    if order is None or str(order.tg_user_id or "") != str(user_id):
        _answer(callback_id, "Заказ не найден", show_alert=True)
        return show_status(chat_id, user_id)
    if not order.is_active:
        _answer(callback_id, "Эта бронь уже не активна", show_alert=True)
        return show_order(chat_id, order_id, user_id)
    cancel_reservation(order)
    _answer(callback_id, "Бронь отменена")
    show_status(chat_id, user_id)


def _pay_again(chat_id, order_id, callback_id, user_id=None):
    """Счёт не создался при брони — пробуем выпустить его ещё раз."""
    user_id = user_id or chat_id
    order = db.session.get(ShopOrder, order_id)
    if order is None or str(order.tg_user_id or "") != str(user_id):
        _answer(callback_id, "Заказ не найден", show_alert=True)
        return show_status(chat_id, user_id)
    link = ensure_invoice(order)
    if not link:
        _answer(callback_id,
                "Счёт сейчас не создался. Попробуй через минуту или напиши нам.",
                show_alert=True)
        return show_order(chat_id, order_id, user_id)
    _answer(callback_id, "Счёт готов")
    show_order(chat_id, order_id, user_id)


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
    {"command": "download", "description": "Скачать объявление по ссылке"},
    {"command": "status", "description": "Мои заказы"},
    {"command": "other", "description": "Правила и контакты"},
    {"command": "channel", "description": "Канал магазина"},
    {"command": "profile", "description": "Профиль, рефералы и вывод"},
    {"command": "cancel", "description": "Отменить бронь"},
    {"command": "help", "description": "Как пользоваться"},
]

# Владельческие команды. Покупателю они не нужны, поэтому в общем меню их нет:
# их показываем отдельным набором только в чате владельца (см. setup_bot).
OWNER_COMMANDS = [
    {"command": "emoji", "description": "Свои эмодзи на кнопках"},
    {"command": "bg", "description": "Загрузить фон карточки"},
    {"command": "banner", "description": "Заменить главную картинку"},
    {"command": "referrals", "description": "Сводка реферальной программы"},
    {"command": "withdrawals", "description": "Ручные заявки на вывод"},
    {"command": "reverse", "description": "Сторно бонуса по заказу"},
]


def setup_bot():
    """Меню команд: общее — всем, владельческие — только в чате владельца.

    Telegram умеет разные списки под разные scope. Благодаря этому покупатель
    не видит служебных команд, хотя выполнить их по-прежнему может — там своя
    проверка прав.
    """
    try:
        _api("setMyCommands", json={"commands": BOT_COMMANDS})
    except RuntimeError as error:
        log.warning("setMyCommands (общий) не прошёл: %s", error)

    owner = shopemoji.owner_id()
    if not owner:
        return
    try:
        _api("setMyCommands", json={
            "commands": BOT_COMMANDS + OWNER_COMMANDS,
            "scope": {"type": "chat", "chat_id": owner},
        })
    except RuntimeError as error:
        log.warning("setMyCommands (владелец) не прошёл: %s", error)


def poll_mail(now):
    """Опрос почты и уведомления владельцу — не чаще MAIL_CYCLE_SECONDS."""
    if not mailpoll.enabled():
        return
    interval = int(current_app.config.get("MAIL_CYCLE_SECONDS", 120))
    if now - poll_mail.last < interval:
        return
    poll_mail.last = now

    checked, fresh, errors = mailpoll.run_cycle()
    if errors:
        for email, reason in errors[:3]:
            log.warning("почта %s: %s", email, reason)
    if fresh:
        log.info("почта: проверено %s, новых писем %s", checked, fresh)

    try:
        pp_checked, pp_fresh, pp_errors = mailpoll.run_paypal_cycle()
        if pp_errors:
            for email, reason in pp_errors[:3]:
                log.warning("почта PayPal %s: %s", email, reason)
        if pp_fresh:
            log.info("почта PayPal: проверено %s, новых писем %s",
                     pp_checked, pp_fresh)
    except Exception:  # noqa: BLE001 — PayPal не должен ронять опрос Кляза
        current_app.logger.exception("PayPal mail poll failed")

    notify_mail()


poll_mail.last = 0.0

# Сколько раз не удалось отправить письмо: после трёх попыток не долбим
# Telegram, но письмо остаётся на сайте.
_mail_send_failures = {}


def _mail_time(message):
    """Дата и время письма для сообщения в Telegram."""
    if not message.received_at:
        return ""
    return message.received_at.strftime("%d.%m.%Y %H:%M")


def _post_listing_card(message, email, channel):
    """Объявление из письма как карточка бота KL: фото, описание, почта."""
    from app import ka_bot, ka_parser

    token = (current_app.config.get("KA_BOT_TOKEN") or "").strip()
    ad_id = (message.ad_id or "").strip()
    if not token or not channel or not ad_id:
        return False

    url = f"https://www.kleinanzeigen.de/s-anzeige/{ad_id}"
    links = []
    try:
        links = json.loads(message.links or "[]")
    except (TypeError, ValueError):
        links = []

    candidates = []
    direct = ka_parser.listing_url_from_links(links, ad_id)
    if direct:
        candidates.append(direct)
    candidates.append(url)

    data = None
    for candidate in dict.fromkeys(candidates):
        try:
            data = ka_parser.parse_url(candidate)
            break
        except ka_parser.KaParseError as error:
            current_app.logger.warning(
                "письмо %s: не разобрать объявление %s: %s",
                message.id, candidate, error,
            )
    if data is None:
        return False

    data["source_email"] = email

    def call(method, payload=None, timeout=40, files=None):
        return ka_bot.api_call(token, method, payload, timeout=timeout, files=files)

    first_id = ka_bot.post_listing(call, channel, data)
    return first_id is not None


def notify_mail():
    """Новые письма — владельцу аккаунта (или общий чат), через почтовый бот."""
    if not current_app.config.get("MAIL_NOTIFY_TELEGRAM", True):
        return
    if not mailbot.configured():
        return

    for message in mailpoll.pending_notifications():
        account = db.session.get(Account, message.account_id)
        email = account.email if account else "?"
        subject = html.escape(message.subject or "(без темы)")
        when = _mail_time(message)
        when_line = f"\n🕒 {when}" if when else ""

        chat, owner_name = mailpoll.owner_chat_for(message)
        if not chat:
            chat = mailbot.chat_id()

        # Проданный аккаунт: только «объявление выставлено», в отдельный канал.
        if not mailpoll.should_notify(message, account):
            mailpoll.mark_notified(message)
            continue

        # Объявление выставлено — это товарка: пост в канал объявлений
        # (фото + описание), и для проданных, и для рабочих аккаунтов.
        # В «Ответ ТП» такие письма попадать не должны.
        if message.kind == "listing":
            channel = (current_app.config.get("MAIL_LISTING_CHANNEL") or "").strip()
            # Сначала пробуем богатую карточку: фото + описание + почта.
            if channel and _post_listing_card(message, email, channel):
                _mail_send_failures.pop(message.id, None)
                current_app.logger.info(
                    "письмо %s (listing) опубликовано карточкой в канал %s",
                    message.id, channel,
                )
                mailpoll.mark_notified(message)
                continue
            if channel:
                chat = channel
            titles = message.listing_titles_list
            nick = message.listing_nick or ""

            text = "🆕 <b>Объявление выставлено</b>"
            for title in titles or ["(название не распознано)"]:
                text += f"\n<b>{html.escape(title)}</b>"
            if message.ad_price:
                text += f"\nЦена: <b>{html.escape(message.ad_price)}</b>"
            if nick:
                text += f"\nНик: {html.escape(nick)}"
            text += f"\nПочта: <code>{html.escape(email)}</code>"
            text += when_line
            if message.ad_id:
                text += f"\n№ <code>{html.escape(message.ad_id)}</code>"
                text += (
                    "\n<a href=\"https://www.kleinanzeigen.de/s-anzeige/"
                    f"{html.escape(message.ad_id)}\">Открыть объявление</a>"
                )

        elif message.kind == "registration":
            links = message.registration_links_list
            stage = "письмо пришло" if message.registration_stage == "first" else "⚠️ регистрируемся"
            text = (
                "📩 <b>Регистрация Kleinanzeigen</b>\n"
                f"<code>{html.escape(email)}</code>\n"
                f"{subject}\n"
                f"<i>{stage}</i>"
                f"{when_line}"
            )
            if len(links) > 1:
                text += f"\n\nСсылок: {len(links)}"
            for index, link in enumerate(links, 1):
                prefix = f"{index}. " if len(links) > 1 else ""
                text += f"\n{prefix}🔗 <a href=\"{html.escape(link)}\">Открыть ссылку</a>"

        elif message.kind == "receipt":
            text = (
                "📬 <b>ТП получил обращение</b>\n"
                f"<code>{html.escape(email)}</code>\n"
                f"{subject}"
                f"{when_line}\n"
                "<i>Галка «письмо отправлено» поставлена автоматически.</i>"
            )

        elif message.kind == "deletion":
            numbers = []
            try:
                numbers = json.loads(message.ad_numbers or "[]")
            except (TypeError, ValueError):
                numbers = []
            text = (
                "🗑 <b>Кляз удалил объявление</b>\n"
                f"<code>{html.escape(email)}</code>\n"
                f"{subject}"
                f"{when_line}"
            )
            if numbers:
                text += "\nНомера для обращения: " + ", ".join(
                    f"<code>{html.escape(str(n))}</code>" for n in numbers[:10]
                )

        elif message.kind == "blocked":
            text = (
                "🚫 <b>Кляз заблокировал аккаунт</b>\n"
                f"<code>{html.escape(email)}</code>\n"
                f"{subject}"
                f"{when_line}"
            )
        else:
            outcome = message.support_outcome or ""
            if outcome == "unlocked":
                head = "✅ <b>ТП разблокировал</b>"
            elif outcome == "all_gesperrt":
                head = "❌ <b>ТП отказал</b>"
            elif outcome == "pending":
                head = "⏳ <b>ТП: ждите ответа</b>"
            else:
                head = "📨 <b>Ответ ТП (разберите вручную)</b>"
            text = (
                f"{head}\n"
                f"<code>{html.escape(email)}</code>\n"
                f"Тема: {subject}"
                f"{when_line}\n"
                f"{html.escape((message.snippet or '')[:300])}"
            )

        # Что сделали с аккаунтом на сайте (кроме объявлений — там это лишнее).
        if message.kind != "listing" and message.account_action:
            text += f"\n\n<i>На сайте: {html.escape(message.account_action)}</i>"

        if not chat:
            continue

        if not mailbot.send(text, chat=chat):
            # Например, человек ещё не нажал /start у нового бота.
            # Не блокируем остальные письма и не зацикливаемся.
            attempts = _mail_send_failures.get(message.id, 0) + 1
            _mail_send_failures[message.id] = attempts
            current_app.logger.warning(
                "письмо %s (%s) не отправлено в чат %s (попытка %s)",
                message.id, message.kind, chat, attempts,
            )
            if attempts >= 3:
                mailpoll.mark_notified(message)
            continue

        _mail_send_failures.pop(message.id, None)
        current_app.logger.info(
            "письмо %s (%s) отправлено в чат %s", message.id, message.kind, chat
        )
        mailpoll.mark_notified(message)

    notify_paypal_mail()


def notify_paypal_mail():
    """Письма из PayPal-ящиков — владельцу PayPal-аккаунта."""
    for message in mailpoll.pending_paypal_notifications():
        account = db.session.get(PayPalAccount, message.paypal_account_id)
        email = account.email if account else "?"
        subject = html.escape(message.subject or "(без темы)")
        when = _mail_time(message)
        when_line = f"\n🕒 {when}" if when else ""

        chat, _owner = mailpoll.owner_chat_for_paypal(message)
        if not chat:
            chat = mailbot.chat_id()
        if not chat:
            continue

        text = (
            "💰 <b>Письмо PayPal</b>\n"
            f"<code>{html.escape(email)}</code>\n"
            f"{subject}"
            f"{when_line}\n"
            f"{html.escape((message.snippet or '')[:300])}"
        )

        key = f"paypal:{message.id}"
        if not mailbot.send(text, chat=chat):
            attempts = _mail_send_failures.get(key, 0) + 1
            _mail_send_failures[key] = attempts
            current_app.logger.warning(
                "письмо PayPal %s не отправлено в чат %s (попытка %s)",
                message.id, chat, attempts,
            )
            if attempts >= 3:
                mailpoll.mark_paypal_notified(message)
            continue

        _mail_send_failures.pop(key, None)
        current_app.logger.info(
            "письмо PayPal %s отправлено в чат %s", message.id, chat
        )
        mailpoll.mark_paypal_notified(message)


def run(poll_seconds=3, idle_sleep=15):
    path, glyphs_ok = font_report()
    if path is None:
        log.warning("шрифтов TTF не найдено — карточки могут терять ü/ß и кириллицу; "
                    "поставьте fonts-dejavu-core")
    elif not glyphs_ok:
        log.warning("шрифт %s не рисует нужные символы — проверьте набор глифов", path)
    else:
        log.info("карточки рендерятся шрифтом %s", path)

    shopemoji.load_icons()   # свои эмодзи на кнопках, привязанные через /emoji
    missing = shopcard.missing_backgrounds()
    if missing:
        log.warning("не хватает фонов карточки: %s — вместо них будет белая заглушка "
                    "(файлы кладутся в app/static/shop_bg/)", ", ".join(missing))
    setup_bot()

    offset = 0
    last_reconcile = 0.0
    last_referral_reconcile = 0.0
    while True:
        try:
            expire_stale_orders()
            now = time.monotonic()
            if now - last_reconcile >= RECONCILE_EVERY_SECONDS:
                last_reconcile = now
                # webhook мог не дойти — сверяемся с xRocket напрямую
                reconcile_orders()
            if now - last_referral_reconcile >= int(
                current_app.config.get("REFERRAL_RECONCILE_SECONDS", 60) or 60
            ):
                last_referral_reconcile = now
                try:
                    referrals.reconcile_withdrawals()
                except Exception:  # noqa: BLE001 — сверка чеков не должна ронять бота
                    current_app.logger.exception("Referral reconcile failed")
            deliver_pending()
            try:
                delete_sold_adspower_profiles()
            except Exception:  # noqa: BLE001 — уборка профилей не должна ронять бота
                current_app.logger.exception("AdsPower cleanup failed")
            try:
                wipe_sold_mailboxes()
            except Exception:  # noqa: BLE001 — стирание почты не должно ронять бота
                current_app.logger.exception("Mail wipe failed")
            try:
                poll_mail(now)
            except Exception:  # noqa: BLE001 — почта не должна ронять бота
                current_app.logger.exception("Mail poll failed")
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
