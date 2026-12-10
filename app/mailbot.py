"""Отдельный Telegram-бот для почтовых оповещений.

Токен задаётся ``MAIL_BOT_TOKEN``. Если он пуст, уведомления уходят через
основного бота витрины — почта работает и без второго бота.

Важно: в приватной переписке chat_id совпадает с id пользователя, поэтому
``TELEGRAM_OWNER_ID`` подходит для любого бота. Достаточно один раз нажать
/start у нового бота, иначе Telegram не даст ему написать первым.
"""
from __future__ import annotations

import logging

import requests
from flask import current_app

log = logging.getLogger(__name__)

API = "https://api.telegram.org/bot{token}/{method}"


def token():
    """Токен почтового бота, иначе — основного."""
    return (
        (current_app.config.get("MAIL_BOT_TOKEN") or "").strip()
        or (current_app.config.get("TELEGRAM_BOT_TOKEN") or "").strip()
    )


def chat_id():
    return (
        str(current_app.config.get("MAIL_BOT_CHAT_ID") or "").strip()
        or str(current_app.config.get("TELEGRAM_OWNER_ID") or "").strip()
    )


def separate_bot():
    """True, если настроен отдельный бот (а не общий с витриной)."""
    return bool((current_app.config.get("MAIL_BOT_TOKEN") or "").strip())


def configured():
    return bool(token() and chat_id())


def send(text, buttons=None, chat=None):
    """Отправляет сообщение. chat — кому (по умолчанию владелец)."""
    bot_token = token()
    target = str(chat or chat_id() or "").strip()
    if not bot_token or not target:
        log.warning("почтовый бот не настроен: нет токена или chat_id")
        return False

    payload = {
        "chat_id": target,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}

    try:
        response = requests.post(
            API.format(token=bot_token, method="sendMessage"),
            json=payload,
            timeout=30,
        )
    except requests.RequestException as error:
        log.warning("почтовый бот: сеть недоступна: %s", error)
        return False

    try:
        data = response.json()
    except ValueError:
        log.warning("почтовый бот: ответ не JSON (HTTP %s)", response.status_code)
        return False

    if not data.get("ok"):
        description = data.get("description") or "неизвестная ошибка"
        log.warning("почтовый бот: %s", description)
        return False
    return True


def whoami():
    """Кто мы: @username бота (для проверки настроек)."""
    bot_token = token()
    if not bot_token:
        return ""
    try:
        response = requests.get(
            API.format(token=bot_token, method="getMe"), timeout=15
        )
        data = response.json()
    except (requests.RequestException, ValueError):
        return ""
    if not data.get("ok"):
        return ""
    return data.get("result", {}).get("username") or ""