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


def build_caption(data):
    """Название, цена, дата и ID продавца в HTML."""
    parts = []
    title = (data.get("title") or "").strip()
    if title:
        parts.append(f"<b>{esc(title)}</b>")
    price = (data.get("price") or "").strip()
    if price:
        parts.append(f"<b>{esc(price)}</b>")
    meta = []
    if data.get("date"):
        meta.append(f"📅 {esc(data['date'])}")
    if data.get("seller_id"):
        meta.append(f"ID продавца: <code>{esc(data['seller_id'])}</code>")
    if meta:
        parts.append(" · ".join(meta))
    return "\n".join(parts)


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


def download_image(url, timeout=25):
    """Скачивает фото объявления к себе (Telegram сам картинки не берёт)."""
    try:
        response = requests.get(url, headers=ka_parser.HEADERS, timeout=timeout)
    except requests.RequestException as error:
        log.warning("фото не скачалось %s: %s", (url or "")[:120], error)
        return None
    if response.status_code != 200 or not response.content:
        log.warning("фото %s: HTTP %s", (url or "")[:120], response.status_code)
        return None
    if len(response.content) > MAX_PHOTO_BYTES:
        log.warning("фото %s слишком большое: %s байт",
                    (url or "")[:120], len(response.content))
        return None
    return response.content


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
        _plain_len(caption) + 2 + len(description) + 40 <= 1000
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


def handle_update(update, call, channel_id, owner_ids=None):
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

    forwarded = message.get("forward_from_chat") or {}
    if forwarded.get("type") == "channel":
        reply(
            f"Канал: {esc(forwarded.get('title') or '—')}\n"
            f"ID: <code>{esc(forwarded.get('id'))}</code>"
        )
        return None

    if text.strip().startswith("/start") or text.strip().startswith("/help"):
        reply(
            "Пришли ссылку на объявление Kleinanzeigen — соберу название, цену, "
            "описание и все фото и опубликую в канал."
        )
        return None

    if owner_ids and user_id not in owner_ids:
        reply("Этот бот только для владельца канала.")
        return None

    link = ka_parser.extract_link(text)
    if not link:
        if text.strip().startswith("/") or (message.get("chat") or {}).get("type") == "private":
            reply("Пришли ссылку на объявление Kleinanzeigen.")
        return None

    reply("Разбираю объявление…")
    try:
        data = ka_parser.parse_url(link)
    except ka_parser.KaParseError as error:
        reply(f"Не получилось: {esc(str(error))}")
        return None

    first_id = post_listing(call, channel_id, data)
    if first_id is None:
        reply("Не удалось опубликовать в канал. Проверь, что бот админ в канале.")
        return data

    link_post = _message_link(channel_id, first_id)
    photos = len(data.get("images") or [])
    msg = f"✅ Опубликовано: <b>{esc(data.get('title') or '')}</b>"
    if photos:
        msg += f"\nФото: {photos}"
    if link_post:
        msg += f'\n<a href="{link_post}">Открыть пост</a>'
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


def run():
    """Цикл long polling. Вызывается из ka_worker.py внутри app_context."""
    from flask import current_app

    token = (current_app.config.get("KA_BOT_TOKEN") or "").strip()
    channel_id = (current_app.config.get("KA_CHANNEL_ID") or "").strip()
    owner_ids = _owner_ids(current_app.config)

    if not token:
        log.error("KA_BOT_TOKEN не задан — бот Kleinanzeigen не запущен")
        return
    if not channel_id:
        log.error("KA_CHANNEL_ID не задан — бот Kleinanzeigen не запущен")
        return

    def call(method, payload=None, timeout=40, files=None):
        return api_call(token, method, payload, timeout=timeout, files=files)

    me = call("getMe")
    if me:
        log.info("Kleinanzeigen-бот запущен: @%s", me.get("username"))
    else:
        log.warning("Kleinanzeigen-бот: getMe не ответил, проверь токен")

    chat = call("getChat", {"chat_id": channel_id})
    if chat:
        log.info("Канал для публикаций: %s (%s)", chat.get("title"), channel_id)
    else:
        log.warning("Канал %s недоступен: добавь бота админом", channel_id)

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
        for update in updates:
            offset = max(offset, int(update.get("update_id") or 0) + 1)
            try:
                handle_update(update, call, channel_id, owner_ids)
            except Exception:  # noqa: BLE001 — одно сообщение не должно ронять бота
                log.exception("Ошибка обработки сообщения")
