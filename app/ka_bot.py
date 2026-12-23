"""Бот @KL_toVaro4ka_bot: ссылка Kleinanzeigen -> пост в канал.

Пользователь присылает ссылку на объявление, бот достаёт название, цену,
описание, фото, дату и ID продавца и публикует в канал: фото альбомом,
в подписи название и цена, описание — цитатой (blockquote).
"""
from __future__ import annotations

import html
import json
import logging
import re
import time

import requests

from app import ka_parser
from app import vinted_parser

log = logging.getLogger(__name__)

API_URL = "https://api.telegram.org/bot{token}/{method}"
CAPTION_LIMIT = 1024
TEXT_LIMIT = 4096
PHOTOS_PER_GROUP = 10


def api_call(token, method, payload=None, timeout=40, files=None):
    """Вызов Bot API. Возвращает result или None (ошибка пишется в лог)."""
    if not token:
        log.warning("KA_BOT_TOKEN не задан")
        return None
    url = API_URL.format(token=token, method=method)
    try:
        if files:
            # multipart: поля из payload передаём как обычные поля формы.
            data = {}
            for key, value in (payload or {}).items():
                if isinstance(value, (dict, list)):
                    data[key] = json.dumps(value, ensure_ascii=False)
                else:
                    data[key] = value
            response = requests.post(url, data=data, files=files, timeout=timeout)
        else:
            response = requests.post(url, json=payload or {}, timeout=timeout)
    except requests.RequestException as error:
        log.warning("Telegram %s: сеть недоступна: %s", method, error)
        return None
    try:
        data = response.json()
    except ValueError:
        log.warning("Telegram %s: не JSON (HTTP %s)", method, response.status_code)
        return None
    if not data.get("ok"):
        log.warning("Telegram %s: %s", method, data.get("description"))
        return None
    return data.get("result")


def esc(value):
    return html.escape(str(value or ""), quote=False)


def _cfg(key, default=""):
    """Настройка из current_app, а вне app context (тесты) — default."""
    try:
        from flask import current_app
        return current_app.config.get(key) or default
    except Exception:  # noqa: BLE001
        return default


def build_caption(data):
    """Название, цена, дата и ID продавца в HTML (с эмодзи)."""
    parts = []
    title = (data.get("title") or "").strip()
    if title:
        parts.append(f"🪧<b>{esc(title)}</b>")
    price = (data.get("price") or "").strip()
    if price:
        parts.append(f"💶<b>{esc(price)}</b>")
    date = (data.get("date") or "").strip()
    seller_id = str(data.get("seller_id") or "").strip()
    if date and seller_id:
        parts.append(f"📍 {esc(date)} · ID продавца: <code>{esc(seller_id)}</code>")
    elif date:
        parts.append(f"📍 {esc(date)}")
    elif seller_id:
        parts.append(f"📍 ID продавца: <code>{esc(seller_id)}</code>")
    source_email = (data.get("source_email") or "").strip()
    if source_email:
        parts.append(f"📧 <code>{esc(source_email)}</code>")
    details = []
    brand = (data.get("brand") or "").strip()
    size = (data.get("size") or "").strip()
    condition = (data.get("condition") or "").strip()
    if brand:
        details.append(f"Marke: {esc(brand)}")
    if size:
        details.append(f"Größe: {esc(size)}")
    if condition:
        details.append(f"Zustand: {esc(condition)}")
    if details:
        parts.append("🏷️ " + " · ".join(details))
    return "\n\n".join(parts)


def build_quote(text, *, expandable=False):
    open_tag = "<blockquote expandable>" if expandable else "<blockquote>"
    return f"{open_tag}{esc(text)}</blockquote>"


def split_text(text, limit=3500):
    """Режет длинный текст по абзацам/строкам на куски <= limit."""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    parts, current = [], ""
    for line in text.splitlines(keepends=True):
        if len(current) + len(line) > limit:
            if current.strip():
                parts.append(current.strip())
            current = ""
            while len(line) > limit:
                parts.append(line[:limit])
                line = line[limit:]
        current += line
    if current.strip():
        parts.append(current.strip())
    return parts


def _plain_len(html_text):
    return len(html.unescape(re.sub(r"<[^>]+>", "", html_text)))


MAX_PHOTO_BYTES = 10 * 1024 * 1024


def _webp_to_jpeg(content):
    """Vinted отдаёт webp. Telegram надёжнее принимает jpeg — конвертируем."""
    if not content or content[:4] != b"RIFF" or content[8:12] != b"WEBP":
        return content
    try:
        from io import BytesIO

        from PIL import Image

        with Image.open(BytesIO(content)) as image:
            converted = image.convert("RGB")
            output = BytesIO()
            converted.save(output, "JPEG", quality=90)
            return output.getvalue()
    except Exception:  # noqa: BLE001 — лучше попробовать как есть
        return content


def download_image(url, timeout=25):
    """Скачивает фото объявления к себе (Telegram сам картинки не берёт)."""
    headers = dict(ka_parser.HEADERS)
    if "vinted" in (url or ""):
        headers = dict(vinted_parser.CFFI_HEADERS)
    if vinted_parser._cffi is not None and "vinted" in (url or ""):
        try:
            response = vinted_parser._cffi.get(
                url, impersonate=vinted_parser.IMPERSONATE, headers=headers,
                timeout=timeout,
            )
        except Exception:  # noqa: BLE001 — пробуем обычный запрос
            response = None
    else:
        response = None
    if response is None:
        try:
            response = requests.get(url, headers=headers, timeout=timeout)
        except requests.RequestException as error:
            log.warning("фото не скачалось %s: %s", (url or "")[:120], error)
            return None
    if response.status_code != 200 or not response.content:
        log.warning("фото %s: HTTP %s", (url or "")[:120], response.status_code)
        return None
    content = _webp_to_jpeg(response.content)
    if len(content) > MAX_PHOTO_BYTES:
        log.warning("фото %s слишком большое: %s байт",
                    (url or "")[:120], len(content))
        return None
    return content


def _send_text(call, channel_id, text, disable_preview=True):
    return call("sendMessage", {
        "chat_id": channel_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": disable_preview,
    })


def post_listing(call, channel_id, data):
    """Публикует объявление в канал. Возвращает id первого сообщения или None."""
    caption = build_caption(data)
    description = (data.get("description") or "").strip()
    images = list(data.get("images") or [])

    quote = build_quote(description) if description else ""
    desc_in_caption = bool(description) and (
        _plain_len(caption) + 2 + len(description) <= 1020
    )
    first_caption = caption + ("\n" + quote if desc_in_caption else "")
    caption_used = False

    first_id = None

    for start in range(0, len(images), PHOTOS_PER_GROUP):
        chunk = images[start:start + PHOTOS_PER_GROUP]
        media, files = [], {}
        for index, url in enumerate(chunk):
            content = download_image(url)
            if not content:
                continue
            key = f"photo{start + index}"
            files[key] = (f"{key}.jpg", content, "image/jpeg")
            item = {"type": "photo", "media": f"attach://{key}"}
            if not caption_used:
                item["caption"] = first_caption
                item["parse_mode"] = "HTML"
                caption_used = True
            media.append(item)
        if not media:
            continue
        result = call("sendMediaGroup", {"chat_id": channel_id, "media": media},
                      files=files)
        if not result:
            continue
        if first_id is None and isinstance(result, list) and result:
            first_id = result[0].get("message_id")

    if first_id is None:
        # Фото не ушли (или их нет) — публикуем хотя бы текст, не теряем объявление.
        text = caption + ("\n" + quote if desc_in_caption else "")
        result = _send_text(call, channel_id, text)
        if not result:
            return None
        first_id = result.get("message_id")

    if description and not desc_in_caption:
        for part in split_text(description, limit=3500):
            sent = _send_text(call, channel_id, build_quote(part, expandable=True))
            if sent and first_id is None:
                first_id = sent.get("message_id")

    return first_id


def _message_link(channel_id, message_id):
    if not message_id:
        return ""
    raw = str(channel_id or "").strip()
    internal = raw[4:] if raw.startswith("-100") else raw.lstrip("-")
    return f"https://t.me/c/{internal}/{message_id}"


def _channel_list(channel_id):
    if isinstance(channel_id, (list, tuple, set)):
        raw = list(channel_id)
    else:
        raw = str(channel_id or "").split(",")
    return [str(item).strip() for item in raw if str(item).strip()]


def handle_update(update, call, channel_id, owner_ids=None, on_channel_forward=None,
                  extra_channels_provider=None, admin_id=None, vinted_channel_id=None):
    """Обрабатывает одно обновление. Возвращает распарсенное объявление или None."""
    message = (update or {}).get("message")
    if not message:
        return None
    chat_id = (message.get("chat") or {}).get("id")
    user_id = (message.get("from") or {}).get("id")
    text = message.get("text") or message.get("caption") or ""
    if not chat_id:
        return None

    def reply(html_text, disable_preview=True):
        call("sendMessage", {
            "chat_id": chat_id,
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": disable_preview,
        })

    if owner_ids is not None and user_id not in owner_ids:
        reply("Этот бот не подключён к твоему аккаунту. "
              "Попроси админа указать твой Telegram ID в карточке пользователя.")
        return None

    is_admin = admin_id is None or user_id == admin_id

    def personal_channels():
        if not extra_channels_provider:
            return []
        try:
            return [str(item).strip() for item in
                    (extra_channels_provider(user_id) or []) if str(item).strip()]
        except Exception:  # noqa: BLE001
            log.exception("не удалось получить личные каналы")
            return []

    def need_channel_help():
        reply(
            "Сначала подключи свой канал: добавь бота админом в канал и "
            "перешли сюда любой пост из него — я запомню канал. После этого "
            "твои объявления будут публиковаться только в твой канал."
        )

    forwarded = message.get("forward_from_chat") or {}
    if forwarded.get("type") == "channel":
        channel_title = forwarded.get("title") or ""
        channel_chat_id = forwarded.get("id")
        # Подключаем только канал, которым человек реально управляет:
        # иначе любой мог бы «подключить» чужой канал, куда бот уже добавлен.
        member = call("getChatMember", {
            "chat_id": channel_chat_id, "user_id": user_id,
        }) or {}
        member_status = str(member.get("status") or "").lower()
        if member_status not in ("creator", "administrator"):
            reply(
                "Не могу подключить этот канал.\n\n"
                "Сначала добавь бота админом в свой канал (права: публикация "
                "сообщений), потом перешли сюда любой пост из него."
            )
            return None
        suffix = ""
        if on_channel_forward:
            added = on_channel_forward(channel_title, channel_chat_id, user_id)
            suffix = ("\nДобавлен в твои публикации." if added
                      else "\nУже в списке публикаций.")
        reply(
            f"Канал: {esc(channel_title or '—')}\n"
            f"ID: <code>{esc(channel_chat_id)}</code>{suffix}"
        )
        return None

    if text.strip().startswith("/start") or text.strip().startswith("/help"):
        reply(
            "Пришли ссылку на объявление Kleinanzeigen или Vinted — соберу "
            "название, цену, описание и все фото и опубликую в канал.\n\n"
            "Свой канал подключается один раз: добавь бота админом в канал "
            "и перешли сюда любой пост из него."
        )
        return None

    link = ka_parser.extract_link(text)
    vinted_link = None if link else vinted_parser.extract_link(text)
    if not link and not vinted_link:
        if text.strip().startswith("/") or (message.get("chat") or {}).get("type") == "private":
            reply("Пришли ссылку на объявление Kleinanzeigen или Vinted.")
        return None

    if vinted_link:
        # Vinted: админ публикует в общий Vinted-канал, остальные — только
        # в свой личный канал. Чужие каналы не трогаем.
        if is_admin:
            target = (vinted_channel_id or "").strip() or str(
                _cfg("VINTED_CHANNEL_ID") or ""
            ).strip()
            channels = [target] if target else []
        else:
            channels = personal_channels()
        if not channels:
            if is_admin:
                reply("Канал для Vinted не настроен (VINTED_CHANNEL_ID).")
            else:
                need_channel_help()
            return None
        reply("Разбираю объявление Vinted…")
        try:
            data = vinted_parser.parse_url(vinted_link)
        except vinted_parser.VintedParseError as error:
            reply(f"Не получилось: {esc(str(error))}")
            return None
        extras = channels
    else:
        reply("Разбираю объявление…")
        try:
            data = ka_parser.parse_url(link)
        except ka_parser.KaParseError as error:
            reply(f"Не получилось: {esc(str(error))}")
            return None

        extras = personal_channels()
        # Общий канал — только для админа. Подключённый пользователь
        # публикует строго в свои каналы, чтобы его товар не падал владельцу.
        channels = _channel_list(channel_id) if is_admin else []
        for extra in extras:
            if extra not in channels:
                channels.append(extra)
        if not channels:
            need_channel_help()
            return None

    posted = []
    for channel in channels:
        first_id = post_listing(call, channel, data)
        if first_id is not None:
            posted.append((channel, first_id))
    if not posted:
        reply("Не удалось опубликовать в канал. Проверь, что бот админ в канале.")
        return data

    # Админ видит все публикации, подключённый пользователь — только свои
    # личные каналы (в общий канал он и не публикует).
    visible = posted if is_admin else [
        (channel, msg_id) for channel, msg_id in posted if channel in extras
    ]

    photos = len(data.get("images") or [])
    msg = f"✅ Опубликовано: <b>{esc(data.get('title') or '')}</b>"
    if photos:
        msg += f"\nФото: {photos}"
    for index, (channel, first_id) in enumerate(visible, 1):
        link_post = _message_link(channel, first_id)
        if not link_post:
            continue
        label = "Открыть пост" if len(visible) == 1 else f"Канал {index}"
        msg += f'\n<a href="{link_post}">{label}</a>'
    reply(msg, disable_preview=False)
    return data


def _owner_ids(config):
    raw = (config.get("KA_BOT_ALLOWED_IDS") or "").strip()
    if not raw:
        raw = str(config.get("TELEGRAM_OWNER_ID") or "").strip()
    ids = set()
    for part in raw.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.add(int(part))
    return ids


def _db_allowed_ids():
    """Telegram-id пользователей, подключённых к боту.

    Достаточно указать ID в карточке пользователя (``users.telegram_id`` в
    админке) — человек сможет присылать ссылки и публиковать в свой канал.
    Владельцы уже сохранённых личных каналов тоже допускаются.
    """
    try:
        from app import db
        from app.models import KaUserChannel, User

        ids = set()
        values = db.session.scalars(
            db.select(User.telegram_id).where(User.telegram_id.isnot(None))
        ).all()
        values += db.session.scalars(db.select(KaUserChannel.owner_telegram_id)).all()
        for value in values:
            value = str(value or "").strip()
            if value.lstrip("-").isdigit():
                ids.add(int(value))
        return ids
    except Exception:  # noqa: BLE001
        log.exception("не удалось прочитать список пользователей бота")
        return set()


def _extra_channels(user_id):
    """Личные каналы пользователя (добавленные пересылкой поста)."""
    if not user_id:
        return []
    try:
        from app import db
        from app.models import KaUserChannel
        rows = db.session.scalars(
            db.select(KaUserChannel).where(
                KaUserChannel.owner_telegram_id == str(user_id)
            ).order_by(KaUserChannel.chat_id)
        ).all()
        return [str(row.chat_id).strip() for row in rows
                if str(row.chat_id or "").strip()]
    except Exception:  # noqa: BLE001
        log.exception("не удалось прочитать личные каналы")
        return []


def _remember_channel(title, chat_id, user_id):
    """Запоминает личный канал отправителя. True — новый."""
    cid = str(chat_id or "").strip()
    uid = str(user_id or "").strip()
    if not cid or not uid:
        return False
    try:
        from app import db
        from app.models import KaUserChannel
        row = db.session.get(KaUserChannel, (uid, cid))
        if row is None:
            db.session.add(KaUserChannel(
                owner_telegram_id=uid, chat_id=cid, title=(title or "")[:255]
            ))
            db.session.commit()
            return True
        if title and row.title != title:
            row.title = title[:255]
            db.session.commit()
        return False
    except Exception:  # noqa: BLE001
        try:
            from app import db
            db.session.rollback()
        except Exception:  # noqa: BLE001
            pass
        log.exception("не удалось запомнить канал %s для %s", cid, uid)
        return False


def run():
    """Цикл long polling. Вызывается из ka_worker.py внутри app_context."""
    from flask import current_app

    token = (current_app.config.get("KA_BOT_TOKEN") or "").strip()
    base_channels = _channel_list(current_app.config.get("KA_CHANNEL_ID"))
    owner_ids = _owner_ids(current_app.config)
    owner_raw = str(current_app.config.get("TELEGRAM_OWNER_ID") or "").strip()
    admin_id = int(owner_raw) if owner_raw.lstrip("-").isdigit() else None

    if not token:
        log.error("KA_BOT_TOKEN не задан — бот Kleinanzeigen не запущен")
        return
    if not base_channels:
        log.error("KA_CHANNEL_ID не задан — бот Kleinanzeigen не запущен")
        return

    def call(method, payload=None, timeout=40, files=None):
        return api_call(token, method, payload, timeout=timeout, files=files)

    me = call("getMe")
    if me:
        log.info("Kleinanzeigen-бот запущен: @%s", me.get("username"))
    else:
        log.warning("Kleinanzeigen-бот: getMe не ответил, проверь токен")

    for channel in base_channels:
        chat = call("getChat", {"chat_id": channel})
        if chat:
            log.info("Общий канал для публикаций: %s (%s)", chat.get("title"), channel)
        else:
            log.warning("Канал %s недоступен: добавь бота админом", channel)

    vinted_channel = (current_app.config.get("VINTED_CHANNEL_ID") or "").strip()
    if vinted_channel:
        chat = call("getChat", {"chat_id": vinted_channel})
        if chat:
            log.info("Канал Vinted: %s (%s)", chat.get("title"), vinted_channel)
        else:
            log.warning("Канал Vinted %s недоступен: добавь бота админом", vinted_channel)
    else:
        log.warning("VINTED_CHANNEL_ID не задан — ссылки Vinted публиковать некуда")

    offset = 0
    while True:
        updates = call("getUpdates", {
            "offset": offset,
            "timeout": 25,
            "allowed_updates": ["message"],
        }, timeout=45)
        if not updates:
            time.sleep(3)
            continue
        allowed_ids = owner_ids | _db_allowed_ids()
        if admin_id:
            allowed_ids.add(admin_id)
        for update in updates:
            offset = max(offset, int(update.get("update_id") or 0) + 1)
            try:
                handle_update(
                    update, call, base_channels, allowed_ids,
                    on_channel_forward=_remember_channel,
                    extra_channels_provider=_extra_channels,
                    admin_id=admin_id,
                    vinted_channel_id=vinted_channel,
                )
            except Exception:  # noqa: BLE001 — одно сообщение не должно ронять бота
                log.exception("Ошибка обработки сообщения")
