"""Плашка аккаунта для Telegram-бота: нарисованный фон + живые данные.

Владелец магазина рисует 4 фона (обычный аккаунт, ТОП, Sehr zuverlässig,
Besonders zuverlässig), а бот поверх пишет только то, что меняется: ник и дату
регистрации. Надёжность и «топ» на картинке уже нарисованы, поэтому бейджи в
код не попадают.

Ник и почта на карточке всегда маскируются: карточку видят все покупатели.
Пароли и куки на неё не попадают ни в каком виде.

Если нужного фона нет, используется нейтральная белая плашка — продажа не
должна зависеть от наличия картинки.
"""
from __future__ import annotations

import io
import os
from dataclasses import dataclass, field

from PIL import Image, ImageDraw, ImageFont

WIDTH = 1080
HEIGHT = 600

# Палитра для белой плашки-заглушки (стиль Kleinanzeigen)
PAGE = (255, 255, 255)
INK = (26, 26, 26)
MUTED = (112, 112, 112)
AVATAR_BG = (196, 196, 196)
PURPLE_BG = (232, 226, 252)
PURPLE_INK = (106, 79, 224)
LINE = (230, 230, 230)

# Текст поверх произвольного арта читаем только при затемнённой полосе снизу.
SCRIM_TOP = 300          # от какой высоты начинается затемнение
INK_ON_ART = (255, 255, 255)
MUTED_ON_ART = (214, 222, 226)
PRICE_GOLD = (255, 206, 86)
PRICE_MINT = (126, 231, 188)

BACKGROUNDS_DIR = os.path.join(os.path.dirname(__file__), "static", "shop_bg")

# Слот фона -> имя файла. Приоритет выбора — в background_for().
BACKGROUND_FILES = {
    "plain": "plain.jpg",
    "top": "top.jpg",
    "sehr": "sehr.jpg",
    "besonders": "besonders.jpg",
}

# Где лежит текст на каждом фоне: доли от размера канваса, поэтому фон можно
# перерисовать в другом масштабе — раскладка уедет вместе с ним.
LAYOUTS = {
    "plain": {"nick": (0.055, 0.62), "since": (0.055, 0.78), "price": (0.945, 0.66)},
    "top": {"nick": (0.055, 0.62), "since": (0.055, 0.78), "price": (0.945, 0.66)},
    "sehr": {"nick": (0.055, 0.62), "since": (0.055, 0.78), "price": (0.945, 0.66)},
    "besonders": {"nick": (0.055, 0.62), "since": (0.055, 0.78), "price": (0.945, 0.66)},
    "fallback": {"nick": (0.055, 0.62), "since": (0.055, 0.78), "price": (0.945, 0.66)},
}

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
_background_cache = {}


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


def mask_nick(nick):
    """Первые 3 буквы и звёздочки: vincent -> vin***."""
    value = (nick or "").strip()
    if not value:
        return ""
    return value[:3] + "***"


def mask_email(email):
    """l***@gmx.de — домен виден, полный адрес покупателям не светится."""
    if not email or "@" not in email:
        return ""
    local, domain = email.split("@", 1)
    return f"{local[:2]}***@{domain}"


def background_for(account):
    """Какой фон взять. Sehr и Besonders взаимоисключающие, как галки на сайте."""
    badge = account.reliability_badge
    if badge and badge.especially_reliable:
        return "besonders"
    if badge and badge.very_reliable:
        return "sehr"
    if account.is_top:
        return "top"
    return "plain"


def background_path(key):
    return os.path.join(BACKGROUNDS_DIR, BACKGROUND_FILES.get(key, BACKGROUND_FILES["plain"]))


def _load_background(key):
    """Фон в размере канваса; None — файла нет."""
    if key in _background_cache:
        return _background_cache[key]
    path = background_path(key)
    image = None
    if os.path.exists(path):
        try:
            source = Image.open(path).convert("RGB")
            image = _cover_resize(source, WIDTH, HEIGHT)
        except OSError:
            image = None
    _background_cache[key] = image
    return image


def _cover_resize(image, width, height):
    """Заполняет канвас без искажений: масштаб по большей стороне + кроп по центру."""
    scale = max(width / image.width, height / image.height)
    sized = image.resize((round(image.width * scale), round(image.height * scale)), Image.LANCZOS)
    left = (sized.width - width) // 2
    top = (sized.height - height) // 2
    return sized.crop((left, top, left + width, top + height))


@dataclass
class CardData:
    """Витринные поля. Только ник (маской) и дата — остальное нарисовано на фоне."""

    name: str
    since: str
    price: str
    background: str = "plain"
    badges: list = field(default_factory=list)
    email_masked: str = ""


def data_from_account(account):
    """CardData из аккаунта. Никаких паролей, куки и полных адресов."""
    raw_name = account.nick or (account.email or "").split("@")[0] or f"#{account.id}"
    since = account.reg_date.strftime("%d.%m.%Y") if account.reg_date else "—"
    price = f"${account.sold_price:.0f}" if account.sold_price else "цена по запросу"
    badge = account.reliability_badge
    badges = []
    if account.is_top:
        badges.append("TOP-Zufriedenheit")
    if badge and badge.especially_reliable:
        badges.append("Besonders zuverlässig")
    elif badge and badge.very_reliable:
        badges.append("Sehr zuverlässig")
    return CardData(
        name=mask_nick(raw_name),
        since=since,
        price=price,
        background=background_for(account),
        badges=badges,
        email_masked=mask_email(account.email),
    )


def render_card(data: CardData) -> bytes:
    """PNG плашки: фон владельца (или белая заглушка) + ник, дата, цена."""
    background = _load_background(data.background)
    if background is None:
        return _render_fallback(data)
    return _render_on_art(data, background)


def _render_on_art(data: CardData, background: Image.Image) -> bytes:
    image = background.convert("RGBA")
    _darken_bottom(image)
    draw = ImageDraw.Draw(image, "RGBA")

    layout = LAYOUTS.get(data.background, LAYOUTS["fallback"])
    f_nick = _font("bold", 76)
    f_since = _font("regular", 40)
    f_price = _font("bold", 96)

    accent = PRICE_GOLD if data.background in ("top", "besonders") else PRICE_MINT
    max_nick = WIDTH * 0.62

    x, y = layout["nick"][0] * WIDTH, layout["nick"][1] * HEIGHT
    _draw_stroked(draw, (x, y), _fit(draw, data.name, f_nick, max_nick), f_nick, INK_ON_ART)

    x, y = layout["since"][0] * WIDTH, layout["since"][1] * HEIGHT
    _draw_stroked(draw, (x, y), f"Aktiv seit {data.since}", f_since, MUTED_ON_ART)

    x, y = layout["price"][0] * WIDTH, layout["price"][1] * HEIGHT
    _draw_stroked(draw, (x, y), data.price, f_price, accent, anchor="ra")

    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def _darken_bottom(image):
    """Вертикальный градиент: сверху чисто, снизу плотная тень под текст."""
    scrim = Image.new("L", (1, HEIGHT), 0)
    top = SCRIM_TOP
    for y in range(HEIGHT):
        if y <= top:
            scrim.putpixel((0, y), 0)
        else:
            ratio = (y - top) / (HEIGHT - top)
            scrim.putpixel((0, y), int(200 * ratio ** 0.8) + 40)
    overlay = Image.new("RGBA", image.size, (8, 12, 14, 0))
    black = Image.new("RGBA", image.size, (8, 12, 14, 255))
    mask = scrim.resize(image.size)
    overlay = Image.composite(black, overlay, mask)
    image.alpha_composite(overlay)


def _draw_stroked(draw, xy, text, font, fill, anchor=None):
    """Текс с тёмной обводкой — читается и на светлых участках арта."""
    draw.text(xy, text, font=font, fill=fill, anchor=anchor,
              stroke_width=3, stroke_fill=(10, 14, 16, 220))


def _fit(draw, value, font, max_width):
    if draw.textlength(value, font=font) <= max_width:
        return value
    while value and draw.textlength(value + "…", font=font) > max_width:
        value = value[:-1]
    return value.rstrip() + "…"


def _render_fallback(data: CardData) -> bytes:
    """Белая плашка в стиле Kleinanzeigen — когда фон не загружен."""
    image = Image.new("RGB", (WIDTH, HEIGHT), PAGE)
    draw = ImageDraw.Draw(image, "RGBA")

    left, top = 56, 44
    avatar = 168
    draw.ellipse((left, top, left + avatar, top + avatar), fill=AVATAR_BG)
    letter = (data.name[:1] or "?").upper()
    draw.text((left + avatar / 2, top + avatar / 2), letter, font=_font("bold", 62),
              fill=(74, 74, 74), anchor="mm")

    text_x = left + avatar + 40
    draw.text((text_x, top + 8), _fit(draw, data.name, _font("bold", 58), WIDTH - text_x - 240),
              font=_font("bold", 58), fill=INK)

    y = top + 84
    x = text_x
    for label in data.badges:
        font = _font("bold", 28)
        w = draw.textlength(label, font=font) + 38
        if x + w > WIDTH - 56:
            break
        draw.rounded_rectangle((x, y, x + w, y + 48), radius=12, fill=PURPLE_BG)
        draw.text((x + w / 2, y + 24), label, font=font, fill=PURPLE_INK, anchor="mm")
        x += w + 14

    price_font = _font("bold", 58)
    draw.text((WIDTH - 56, top + 6), data.price, font=price_font, fill=INK, anchor="ra")

    sep_y = top + avatar + 40
    draw.line((left, sep_y, WIDTH - left, sep_y), fill=LINE, width=2)

    bottom_y = sep_y + 46
    draw.text((left, bottom_y), "Privater Nutzer", font=_font("regular", 33), fill=MUTED)
    draw.text((left + 330, bottom_y), f"Aktiv seit {data.since}",
              font=_font("regular", 33), fill=MUTED)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()
