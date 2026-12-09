"""Кастомные эмодзи Telegram на кнопках и в заголовках витрины.

Telegram разрешает боту использовать кастомные эмодзи в личных чатах, но для
этого нужен не сам эмодзи, а его числовой id. id приходит в самом сообщении:
сущность типа custom_emoji содержит поле emoji_id. Поэтому владелец просто
отправляет нужный эмодзи боту, а бот запоминает id за «слот» (кнопку).

Хранение — JSON в ShopSetting.emoji_icons: переживает рестарты и не требует
редактировать .env при каждой смене картинки.
"""
from __future__ import annotations

import json

from flask import current_app
from sqlalchemy import select

from app import db
from app.models import ShopSetting

# Слот = место, куда встанет эмодзи. Fallback — обычный emoji: он показывается,
# пока слот не привязан, и служит «альтернативным текстом» внутри <tg-emoji>.
SLOTS = {
    "catalog": {"emoji": "🛒", "label": "Каталог"},
    "orders": {"emoji": "📦", "label": "Мои заказы"},
    "rules": {"emoji": "ℹ️", "label": "Прочее"},
    "home": {"emoji": "🏠", "label": "Меню"},
    "buy": {"emoji": "💳", "label": "Купить"},
    "refresh": {"emoji": "🔄", "label": "Обновить"},
    "back": {"emoji": "↩️", "label": "← Каталог"},
    "contact": {"emoji": "📩", "label": "Связаться с продавцом"},
    "channel": {"emoji": "📣", "label": "Канал"},
    "subscribe": {"emoji": "⭐️", "label": "Подписаться"},
    "paid": {"emoji": "✅", "label": "Оплачено"},
    "warn": {"emoji": "⚠️", "label": "Внимание"},
}

# id кастомных эмодзи: slot -> emoji_id
ICONS: dict[str, str] = {}


def owner_setting():
    """Настройка витрины владельца: первая включённая."""
    for setting in db.session.scalars(select(ShopSetting).where(ShopSetting.enabled.is_(True))).all():
        return setting
    return None


def load_icons():
    setting = owner_setting()
    raw = (setting.emoji_icons if setting else None) or "{}"
    try:
        stored = json.loads(raw)
    except ValueError:
        stored = {}
    ICONS.clear()
    ICONS.update({k: str(v) for k, v in stored.items() if k in SLOTS and v})
    return dict(ICONS)


def save_icons(mapping):
    setting = owner_setting()
    if setting is None:
        return False
    setting.emoji_icons = json.dumps({k: v for k, v in mapping.items() if k in SLOTS}, ensure_ascii=False)
    db.session.commit()
    ICONS.clear()
    ICONS.update({k: str(v) for k, v in mapping.items() if k in SLOTS and v})
    return True


def bind(slot, emoji_id):
    if slot not in SLOTS:
        return False
    mapping = dict(load_icons())
    mapping[slot] = str(emoji_id)
    return save_icons(mapping)


def reset_icons():
    return save_icons({})


def icon_id(slot):
    return ICONS.get(slot)


def has_icons():
    return bool(ICONS)


def button(slot, text=None, **extra):
    """Кнопка с кастомным эмодзи, если слот привязан; иначе обычный emoji в тексте."""
    meta = SLOTS[slot]
    label = meta["label"] if text is None else text
    emoji_id = ICONS.get(slot)
    if emoji_id:
        return {"text": label, "icon_custom_emoji_id": emoji_id, **extra}
    return {"text": f"{meta['emoji']} {label}", **extra}


def header(slot, text):
    """Заголовок экрана: кастомный эмодзи вместо обычного, если привязан."""
    emoji_id = ICONS.get(slot)
    if not emoji_id:
        return text
    fallback = SLOTS[slot]["emoji"]
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji> {text}'


def inline(slot, fallback_text=""):
    """Эмодзи внутри HTML-подписи (Telegram требует обычный emoji как fallback)."""
    emoji_id = ICONS.get(slot)
    if not emoji_id:
        return fallback_text or SLOTS[slot]["emoji"]
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback_text or SLOTS[slot]["emoji"]}</tg-emoji>'


def extract_emoji_ids(message):
    """Все custom_emoji id из текста и из подписи вложенного медиа."""
    found = []
    for key in ("entities", "caption_entities"):
        for entity in message.get(key) or []:
            if entity.get("type") == "custom_emoji" and entity.get("emoji_id"):
                found.append(str(entity["emoji_id"]))
    return found


def slots_help():
    lines = []
    for slot, meta in SLOTS.items():
        bound = ICONS.get(slot)
        state = f"привязан `{bound}`" if bound else "не задан"
        lines.append(f"<code>{slot:<8}</code> {meta['emoji']} {meta['label']} — {state}")
    return "\n".join(lines)


def owner_id():
    """Telegram id владельца витрины из окружения (пусто — привязка запрещена)."""
    return str(current_app.config.get("TELEGRAM_OWNER_ID", "") or "").strip()
