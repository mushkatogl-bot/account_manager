"""Кастомные эмодзи Telegram на кнопках и в заголовках витрины.

Telegram разрешает боту использовать кастомные эмодзи в личных чатах, но для
этого нужен не сам эмодзи, а его числовой id. id приходит в самом сообщении:
сущность custom_emoji содержит поле emoji_id.

Список id ниже — те, что владелец магазина прислал из своих сообщений, они
подставлены как DEFAULT_ICON и работают сразу, без настройки. Свой вариант
можно привязать командой /emoji <слот> в боте: он перекрывает значение по
умолчанию и хранится в ShopSetting.emoji_icons (JSON), поэтому переживает
рестарты и не требует править .env.
"""
from __future__ import annotations

import json

from flask import current_app
from sqlalchemy import select

from app import db
from app.models import ShopSetting

# Слот = место, куда встанет эмодзи. Fallback — обычный emoji: он показывается,
# если кастомный недоступен, и служит «альтернативным текстом» внутри <tg-emoji>.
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
    "profile": {"emoji": "👤", "label": "Профиль"},
    "subscribe": {"emoji": "⭐️", "label": "Подписаться"},
    "reserve": {"emoji": "🔒", "label": "Бронь"},
    "top": {"emoji": "👑", "label": "Плашка ТОП"},
    "paid": {"emoji": "✅", "label": "Оплачено"},
    "warn": {"emoji": "⚠️", "label": "Внимание"},
    "download": {"emoji": "📥", "label": "Скачать объявление"},
}

# id из сообщений владельца (type: custom_emoji). Значения по умолчанию:
# работают сразу, /emoji <слот> перекрывает любой из них.
DEFAULT_ICON = {
    "catalog": "5821435970494406904",      # доступные аккаунты / каталог
    "orders": "5821038398256718318",       # мои заказы
    "refresh": "5821041795575851844",      # обновить
    "back": "5821167582283047523",         # стрелочка назад / вернуться
    "home": "5821055290363093252",         # меню
    "rules": "5823375367271882578",        # прочее
    "contact": "5823398169253258175",      # саппорт
    "buy": "5823242145976297355",          # оплата
    "reserve": "5820954736588759428",      # замочек, бронь
    "channel": "5823429251931578330",      # рупор, канал
    "top": "5821433505183178854",          # плашка ТОП
}

# id кастомных эмодзи: slot -> emoji_id (после load_icons — с учётом дефолтов)
ICONS: dict[str, str] = {}


def owner_setting():
    """Настройка витрины владельца: первая включённая."""
    for setting in db.session.scalars(select(ShopSetting).where(ShopSetting.enabled.is_(True))).all():
        return setting
    return None


def _stored_map(setting):
    raw = (setting.emoji_icons if setting else None) or "{}"
    try:
        stored = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(stored, dict):
        return {}
    return {k: str(v) for k, v in stored.items() if k in SLOTS and v}


def load_icons():
    """Дефолты + то, что привязал владелец через /emoji."""
    setting = owner_setting()
    ICONS.clear()
    ICONS.update({k: v for k, v in DEFAULT_ICON.items() if k in SLOTS})
    if setting is not None:
        ICONS.update(_stored_map(setting))
    return dict(ICONS)


def save_icons(mapping):
    """Пишет только отклонения от дефолтов, чтобы дефолты оставались дефолтами."""
    setting = owner_setting()
    if setting is None:
        return False
    overrides = {k: v for k, v in mapping.items() if k in SLOTS and v != DEFAULT_ICON.get(k)}
    setting.emoji_icons = json.dumps(overrides, ensure_ascii=False)
    db.session.commit()
    load_icons()
    return True


def bind(slot, emoji_id):
    if slot not in SLOTS:
        return False
    mapping = dict(ICONS) or dict(DEFAULT_ICON)
    mapping[slot] = str(emoji_id)
    return save_icons(mapping)


def reset_icons():
    """Снимает привязанное владельцем — возвращает дефолтные id."""
    return save_icons({})


def icon_id(slot):
    return ICONS.get(slot) or DEFAULT_ICON.get(slot)


def has_icons():
    return bool(ICONS)


def button(slot, text=None, **extra):
    """Кнопка с кастомным эмодзи; обычный emoji в тексте — только если id нет."""
    meta = SLOTS[slot]
    label = meta["label"] if text is None else text
    emoji_id = icon_id(slot)
    if emoji_id:
        return {"text": label, "icon_custom_emoji_id": emoji_id, **extra}
    return {"text": f"{meta['emoji']} {label}", **extra}


def header(slot, text):
    """Заголовок экрана: кастомный эмодзи вместо обычного, если привязан."""
    emoji_id = icon_id(slot)
    if not emoji_id:
        return text
    fallback = SLOTS[slot]["emoji"]
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji> {text}'


def inline(slot, fallback_text=""):
    """Эмодзи внутри HTML-подписи (Telegram требует обычный emoji как fallback)."""
    emoji_id = icon_id(slot)
    if not emoji_id:
        return fallback_text or SLOTS[slot]["emoji"]
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback_text or SLOTS[slot]["emoji"]}</tg-emoji>'


def extract_emoji_ids(message):
    """Все custom_emoji id из текста и из подписи вложенного медиа.

    В сырых апдейтах поле иногда называют emoji_id, иногда custom_emoji_id —
    принимаем оба, чтобы не молчать на неожиданном формате.
    """
    found = []
    for key in ("entities", "caption_entities"):
        for entity in message.get(key) or []:
            if entity.get("type") != "custom_emoji":
                continue
            value = entity.get("emoji_id") or entity.get("custom_emoji_id")
            if value:
                found.append(str(value))
    return found


def slots_help():
    lines = []
    for slot, meta in SLOTS.items():
        bound = icon_id(slot)
        if not bound:
            state = "не задан"
        elif DEFAULT_ICON.get(slot) == bound:
            state = f"<code>{bound}</code> (по умолчанию)"
        else:
            state = f"<code>{bound}</code> (твой)"
        lines.append(f"<code>{slot:<10}</code> {meta['emoji']} {meta['label']} — {state}")
    return "\n".join(lines)


def owner_id():
    """Telegram id владельца витрины из окружения (пусто — привязка запрещена)."""
    return str(current_app.config.get("TELEGRAM_OWNER_ID", "") or "").strip()
