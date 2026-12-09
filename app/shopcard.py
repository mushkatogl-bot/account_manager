"""Плашка аккаунта для Telegram-бота в стиле Kleinanzeigen.

Карточка рисуется из текстовых полей аккаунта: аватар-кружок с буквой, ник,
«Privater Nutzer», «Aktiv seit <дата>», фиолетовые плашки надёжности и цена.
Пароли, куки и полный адрес почты на карточку не попадают — её видят все.

Что сознательно НЕ рисуем (по сравнению с оригиналом Kleinanzeigen):
  * блок «Verkaufsübersicht» справа;
  * ссылку «Folge ich»;
  * кружок «i» в углу;
  * упоминание блокировок, разблокировок и переписки с поддержкой.
"""
from __future__ import annotations

import io
import os
from dataclasses import dataclass, field

from PIL import Image, ImageDraw, ImageFont

WIDTH = 1080
HEIGHT = 420

# Палитра Kleinanzeigen
PAGE = (255, 255, 255)
INK = (26, 26, 26)
MUTED = (112, 112, 112)
FAINT = (160, 160, 160)
AVATAR_BG = (196, 196, 196)
AVATAR_INK = (74, 74, 74)
PURPLE_BG = (232, 226, 252)
PURPLE_INK = (106, 79, 224)
LINE = (230, 230, 230)
PRICE = (26, 26, 26)

_FONT_CANDIDATES = {
    "regular": [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/arial.ttf",
    ],
    "bold": [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "C:/Windows/Fonts/segoeuib.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
    ],
}
_cache = {}


def _font(weight, size):
    key = (weight, size)
    if key not in _cache:
        path = next((p for p in _FONT_CANDIDATES[weight] if os.path.exists(p)), None)
        _cache[key] = ImageFont.truetype(path, size) if path else ImageFont.load_default(size)
    return _cache[key]


# Умлауты и русские буквы: если шрифта нет, Pillow возьмёт встроенный, и они
# превратятся в пустые квадратики — это надо заметить до запуска бота.
_GLYPH_PROBE = "äöüßЗуверласинг 01234567890$"


def font_report():
    """(путь к шрифту, все ли нужные глифы рисуются) — для лога при старте."""
    path = next((p for p in _FONT_CANDIDATES["regular"] if os.path.exists(p)), None)
    if path is None:
        return None, False
    font = _font("regular", 32)
    probe = Image.new("L", (1400, 60), 0)
    ImageDraw.Draw(probe).text((10, 5), _GLYPH_PROBE, font=font, fill=255)
    return path, probe.getbbox() is not None


def _fit(draw, value, font, max_width):
    if draw.textlength(value, font=font) <= max_width:
        return value
    while value and draw.textlength(value + "…", font=font) > max_width:
        value = value[:-1]
    return value.rstrip() + "…"


@dataclass
class CardData:
    """Витринные поля. Секретов здесь нет намеренно."""

    name: str
    price: str
    since: str
    badges: list = field(default_factory=list)
    private_label: str = "Privater Nutzer"


def data_from_account(account):
    """CardData из аккаунта: то же, что видит покупатель на Kleinanzeigen."""
    name = account.nick or (account.email or "").split("@")[0] or f"#{account.id}"
    badges = []
    if account.is_top:
        badges.append("TOP-Zufriedenheit")
    badge = account.reliability_badge
    if badge and badge.especially_reliable:
        badges.append("Besonders zuverlässig")
    elif badge and badge.very_reliable:
        badges.append("Sehr zuverlässig")
    since = account.reg_date.strftime("%d.%m.%Y") if account.reg_date else "—"
    price = f"${account.sold_price:.0f}" if account.sold_price else "цена по запросу"
    return CardData(name=name, price=price, since=since, badges=badges[:2])


def render_card(data: CardData) -> bytes:
    """PNG 1080x420 — плашка товара."""
    image = Image.new("RGB", (WIDTH, HEIGHT), PAGE)
    draw = ImageDraw.Draw(image, "RGBA")

    left = 56
    right = WIDTH - 56
    top = 52

    # --- аватар: серый круг с первой буквой ---
    avatar = 176
    draw.ellipse((left, top, left + avatar, top + avatar), fill=AVATAR_BG)
    letter = (data.name[:1] or "?").upper()
    draw.text((left + avatar / 2, top + avatar / 2), letter, font=_font("bold", 66),
              fill=AVATAR_INK, anchor="mm")

    text_x = left + avatar + 40

    # --- ник ---
    draw.text((text_x, top + 6), _fit(draw, data.name, _font("bold", 60), right - text_x - 220),
              font=_font("bold", 60), fill=INK)

    # --- фиолетовые плашки ---
    y = top + 88
    x = text_x
    for label in data.badges:
        font = _font("bold", 29)
        w = draw.textlength(label, font=font) + 40
        if x + w > right:
            break
        draw.rounded_rectangle((x, y, x + w, y + 50), radius=12, fill=PURPLE_BG)
        draw.text((x + w / 2, y + 25), label, font=font, fill=PURPLE_INK, anchor="mm")
        x += w + 14

    # --- цена справа вверху ---
    price_font = _font("bold", 62)
    draw.text((right, top + 4), data.price, font=price_font, fill=PRICE, anchor="ra")

    # --- разделитель ---
    sep_y = top + avatar + 44
    draw.line((left, sep_y, right, sep_y), fill=LINE, width=2)

    # --- нижняя строка: Privater Nutzer + Aktiv seit ---
    bottom_y = sep_y + 52
    x = left
    x = _icon_person(draw, x, bottom_y + 20) + 16
    draw.text((x, bottom_y), data.private_label, font=_font("regular", 34), fill=MUTED)
    x += draw.textlength(data.private_label, font=_font("regular", 34)) + 56

    x = _icon_bookmark(draw, x, bottom_y + 4) + 16
    since_text = f"Aktiv seit {data.since}"
    draw.text((x, bottom_y), since_text, font=_font("regular", 34), fill=MUTED)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def _icon_person(draw, x, cy):
    """Серый контурный значок пользователя. Возвращает правый край."""
    r = 13
    draw.ellipse((x + 9, cy - 22, x + 9 + 2 * r, cy - 22 + 2 * r), outline=FAINT, width=3)
    draw.arc((x, cy + 2, x + 28, cy + 30), start=180, end=360, fill=FAINT, width=3)
    return x + 32


def _icon_bookmark(draw, x, cy):
    """Серый значок закладки."""
    pts = [(x, cy), (x + 24, cy), (x + 24, cy + 30), (x + 12, cy + 20), (x, cy + 30)]
    draw.line(pts + [pts[0]], fill=FAINT, width=3, joint="curve")
    return x + 32
