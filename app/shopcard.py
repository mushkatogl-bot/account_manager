"""Плашка аккаунта для Telegram-бота: нарисованный фон + живые данные.

Владелец магазина рисует 4 фона, бот поверх дописывает только то, чего на фоне
нет: букву в кружке аватара, ник, дату после «Aktiv seit» и цену. Бейджи
надёжности уже нарисованы на фоне, поэтому в код они не попадают.

Фоны выбираются по двум признакам (TOP и уровень надёжности):

    plain          — аккаунт без ТОП-плашки
    top_base       — TOP + базовая «Zuverlässig» (ставится автоматически)
    top_sehr       — TOP + «Sehr zuverlässig» (выбирается руками)
    top_besonders  — TOP + «Besonders zuverlässig» (выбирается руками)

Ник и почта всегда маскируются: карточку видят все покупатели. Пароли и куки
на карточку не попадают ни в каком виде.

Если фона нет, используется нейтральная белая плашка — продажа не должна
зависеть от наличия картинки.
"""
from __future__ import annotations

import io
import os
from dataclasses import dataclass, field

from PIL import Image, ImageDraw, ImageFont

# Канвас под пропорции арта (~2.5:1). Фон подгоняется без искажений.
WIDTH = 1080
HEIGHT = 432

# Палитра для белой плашки-заглушки (стиль Kleinanzeigen)
PAGE = (255, 255, 255)
INK = (26, 26, 26)
MUTED = (112, 112, 112)
AVATAR_BG = (196, 196, 196)
AVATAR_INK = (74, 74, 74)
PURPLE_BG = (232, 226, 252)
PURPLE_INK = (106, 79, 224)
LINE = (230, 230, 230)

# Текст поверх арта: цвет + тёмная обводка, чтобы читалось на любом фоне.
# Пары «светлый/тёмный» — какой цвет взять в зависимости от яркости места на
# арте: на тёмном фоне рисуем светлый вариант, на светлом — тёмный.
INK_ON_ART = (255, 255, 255)
MUTED_ON_ART = (226, 232, 235)
PRICE_LIGHT = (255, 214, 96)        # яркое золото — на тёмном фоне
PRICE_DARK = (176, 128, 18)         # приглушённое — на белом, иначе не читается
PRICE_LIGHT_MINT = (132, 234, 192)  # то же для аккаунтов без ТОП
PRICE_DARK_MINT = (17, 104, 76)
LETTER_ON_ART = (74, 74, 74)

BACKGROUNDS_DIR = os.path.join(os.path.dirname(__file__), "static", "shop_bg")
BACKGROUND_FILES = {
    "plain": "plain.jpg",
    "top_base": "top_base.jpg",
    "top_sehr": "top_sehr.jpg",
    "top_besonders": "top_besonders.jpg",
}
# Потолок на загружаемый фон: картинка идёт в каждом сообщении витрины,
# Telegram отдаёт боту файлы до 20 МБ, а нам такие не нужны.
MAX_BACKGROUND_BYTES = 6 * 1024 * 1024

# Где писать текст на арте — доли от размера, поэтому фон можно перерисовать
# в другом масштабе: раскладка уедет вместе с картинкой.
#   nick    — ник (над бейджами, справа от кружка)
#   date    — дата регистрации, сразу после нарисованного «Aktiv seit»
#   price   — цена (правый верх)
#   letter  — буква в кружке аватара (запас, если кружок не нашёлся сам)
# Размеры шрифта — тоже доли от высоты.
_COMMON = {
    "nick": (0.30, 0.15), "date": (0.545, 0.855), "price": (0.97, 0.13),
    "letter": (0.162, 0.29), "nick_size": 0.185, "date_size": 0.074, "price_size": 0.19,
}
LAYOUTS = {key: dict(_COMMON) for key in BACKGROUND_FILES}

# Серый кружок аватара на арте: по нему находим центр, чтобы буква легла ровно.
AVATAR_GREY = (196, 196, 196)
AVATAR_TOLERANCE = 26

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
# Меняется при загрузке нового фона: карточки, загруженные в Telegram раньше,
# должны перерисоваться, а не отдаваться из кэша по старому file_id.
_GENERATION = {"value": 1}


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
    probe = Image.new("L", (1400, 60), 0)
    ImageDraw.Draw(probe).text((10, 5), _GLYPH_PROBE, font=_font("regular", 32), fill=255)
    return path, probe.getbbox() is not None


def mask_nick(nick):
    """Первые 3 буквы и звёздочки: vincent -> vin***."""
    value = (nick or "").strip()
    return value[:3] + "***" if value else ""


def mask_email(email):
    """l***@gmx.de — домен виден, полный адрес покупателям не светится."""
    if not email or "@" not in email:
        return ""
    local, domain = email.split("@", 1)
    return f"{local[:2]}***@{domain}"


def background_for(account):
    """Какой фон взять: TOP обязателен для топовых, надёжность уточняет его."""
    if not account.is_top:
        return "plain"
    badge = account.reliability_badge
    if badge and badge.especially_reliable:
        return "top_besonders"
    if badge and badge.very_reliable:
        return "top_sehr"
    return "top_base"


def background_path(key):
    return os.path.join(BACKGROUNDS_DIR, BACKGROUND_FILES.get(key, BACKGROUND_FILES["plain"]))


def save_background(key, data):
    """Кладёт нарисованный фон в папку витрины.

    Имя файла всегда берётся из BACKGROUND_FILES, а не из того, что пришло с
    картинкой: иначе присланный путь мог бы записать файл куда угодно.
    """
    if key not in BACKGROUND_FILES:
        raise ValueError(f"неизвестный фон: {key}")
    if not data:
        raise ValueError("пустой файл")
    if len(data) > MAX_BACKGROUND_BYTES:
        raise ValueError(f"файл больше {MAX_BACKGROUND_BYTES // (1024 * 1024)} МБ")

    # принимаем только настоящую картинку нужных пропорций
    try:
        with Image.open(io.BytesIO(data)) as source:
            source.load()
            width, height = source.size
            converted = source.convert("RGB")
    except (OSError, ValueError) as error:
        raise ValueError(f"это не читается как картинка: {error}") from error
    if width < 400 or height < 120:
        raise ValueError(f"слишком маленькое разрешение: {width}x{height}")

    path = background_path(key)
    os.makedirs(BACKGROUNDS_DIR, exist_ok=True)
    temp = path + ".tmp"
    # JPEG — то, что просит владелец; quality держим высоким, карточка мелкая
    converted.save(temp, format="JPEG", quality=90, optimize=True)
    os.replace(temp, path)
    _background_cache.pop(key, None)
    # карточки уже загружены в Telegram по file_id — с новым фоном они должны
    # перерисоваться, а не отдаваться из кэша со старым артом
    bump_generation()
    return path, (width, height)


def background_generation():
    """Меняется при каждом сохранении фона — входит в сигнатуру карточки."""
    return _GENERATION["value"]


def bump_generation():
    _GENERATION["value"] += 1
    return _GENERATION["value"]


def missing_backgrounds():
    """Какие фоны ещё не положены в app/static/shop_bg — для лога и подсказки."""
    return [key for key in BACKGROUND_FILES if not os.path.exists(background_path(key))]


def background_sizes():
    """Что лежит сейчас: key -> (ширина, высота) или None."""
    report = {}
    for key in BACKGROUND_FILES:
        path = background_path(key)
        if not os.path.exists(path):
            report[key] = None
            continue
        try:
            with Image.open(path) as image:
                report[key] = image.size
        except OSError:
            report[key] = None
    return report


def _load_background(key):
    if key in _background_cache:
        return _background_cache[key]
    path = background_path(key)
    image = None
    if os.path.exists(path):
        try:
            with Image.open(path) as source:
                image = _cover_resize(source.convert("RGB"), WIDTH, HEIGHT)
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


def _is_avatar_grey(rgb):
    r, g, b = rgb
    return (abs(r - AVATAR_GREY[0]) <= AVATAR_TOLERANCE
            and abs(g - AVATAR_GREY[1]) <= AVATAR_TOLERANCE
            and abs(b - AVATAR_GREY[2]) <= AVATAR_TOLERANCE
            and max(r, g, b) - min(r, g, b) <= 12)


def _find_avatar_circle(image):
    """Центр и радиус серого кружка аватара: буква встанет ровно по месту.

    Просто собрать все пиксели «в цвет» нельзя: антиалиасинг тёмного текста
    даёт промежуточные серые, и рамка разъезжается на всю картинку. Поэтому
    берём только строки с длинным непрерывным прогоном нужного цвета — такой
    прогон есть у залитого круга и нет у букв.
    """
    scale = 2
    small = image.convert("RGB").resize((WIDTH // scale, HEIGHT // scale))
    px = small.load()
    min_run = max(8, small.width // 12)

    rows = []
    for y in range(small.height):
        run_start, best = None, (0, 0)
        for x in range(small.width):
            if _is_avatar_grey(px[x, y]):
                if run_start is None:
                    run_start = x
            elif run_start is not None:
                if x - run_start > best[1] - best[0]:
                    best = (run_start, x)
                run_start = None
            if run_start is not None and x == small.width - 1 and x + 1 - run_start > best[1] - best[0]:
                best = (run_start, x + 1)
        if best[1] - best[0] >= min_run:
            rows.append((y, best[0], best[1]))

    if not rows:
        return None

    # Экватор круга — строки с самым длинным прогоном: они дают и центр, и
    # радиус. Строк обычно несколько подряд (окрашенный круг даёт «плато»),
    # поэтому берём среднее по ним: иначе центр уехал бы на верх плато.
    longest = max(row[2] - row[1] for row in rows)
    plateau = [row for row in rows if row[2] - row[1] == longest]
    start = min(row[1] for row in plateau)
    end = max(row[2] for row in plateau)
    y = sum(row[0] for row in plateau) / len(plateau)
    return (int((start + end) / 2) * scale, int(y) * scale, max(1, (end - start) // 2 * scale))


@dataclass
class CardData:
    """Витринные поля. С секретов здесь нет намеренно."""

    name: str
    since: str
    price: str
    background: str = "plain"
    badges: list = field(default_factory=list)
    email_masked: str = ""


def data_from_account(account):
    """CardData из аккаунта. Бейджи — только для белой заглушки."""
    raw_name = account.nick or (account.email or "").split("@")[0] or f"#{account.id}"
    since = account.reg_date.strftime("%d.%m.%Y") if account.reg_date else "—"
    price = f"${account.sold_price:.0f}" if account.sold_price else "цена по запросу"
    badge = account.reliability_badge
    badges = []
    if account.is_top:
        badges.append("TOP Zufriedenheit")
        if badge and badge.especially_reliable:
            badges.append("Besonders zuverlässig")
        elif badge and badge.very_reliable:
            badges.append("Sehr zuverlässig")
        else:
            badges.append("Zuverlässig")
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
    image = background.convert("RGB")
    draw = ImageDraw.Draw(image, "RGBA")
    layout = LAYOUTS.get(data.background, LAYOUTS["plain"])

    # --- буква в кружке аватара ---
    cx, cy, radius = _find_avatar_circle(image) or (
        layout["letter"][0] * WIDTH, layout["letter"][1] * HEIGHT, HEIGHT * 0.28
    )
    radius = max(1, min(radius, HEIGHT // 2 - 4))
    _place(image, draw, (cx, cy), (data.name[:1] or "?").upper(),
           _font("bold", int(radius * 0.85)), anchor="mm",
           light=LETTER_ON_ART, dark=LETTER_ON_ART)

    # --- ник ---
    f_nick = _font("bold", int(HEIGHT * layout["nick_size"]))
    x, y = layout["nick"][0] * WIDTH, layout["nick"][1] * HEIGHT
    _place(image, draw, (x, y), _fit(draw, data.name, f_nick, WIDTH * 0.66), f_nick)

    # --- дата регистрации (после нарисованного «Aktiv seit») ---
    f_date = _font("bold", int(HEIGHT * layout["date_size"]))
    x, y = layout["date"][0] * WIDTH, layout["date"][1] * HEIGHT
    _place(image, draw, (x, y), data.since, f_date)

    # --- цена: золото у топовых, мятная у обычных; тон подстраиваем под фон ---
    f_price = _font("bold", int(HEIGHT * layout["price_size"]))
    x, y = layout["price"][0] * WIDTH, layout["price"][1] * HEIGHT
    if data.background == "plain":
        light, dark = PRICE_LIGHT_MINT, PRICE_DARK_MINT
    else:
        light, dark = PRICE_LIGHT, PRICE_DARK
    _place(image, draw, (x, y), data.price, f_price, anchor="ra", light=light, dark=dark)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def _region_is_dark(image, box):
    """Тёмный ли участок арта (по медианной яркости) — туда нужен светлый текст."""
    left, top, right, bottom = (int(v) for v in box)
    left, top = max(0, left), max(0, top)
    right, bottom = min(image.width, right), min(image.height, bottom)
    if right <= left or bottom <= top:
        return False
    region = image.convert("L").crop((left, top, right, bottom)).resize((24, 24))
    values = sorted(region.getdata())
    return values[len(values) // 2] < 140


def _text_box(xy, text, font, anchor):
    """Прямоугольник, который займёт текст — по нему судим о фоне под ним.

    Якорь PIL — две буквы: горизонталь (l/m/r) и вертикаль (a/m/s/b).
    """
    probe = ImageDraw.Draw(Image.new("L", (8, 8)))
    w = probe.textlength(text, font=font)
    ascent, descent = font.getmetrics()
    h = ascent + descent
    left, top = xy
    horizontal = (anchor or "la")[0]
    vertical = (anchor or "la")[1]
    if horizontal == "m":
        left -= w / 2
    elif horizontal == "r":
        left -= w
    if vertical == "m":
        top -= h / 2
    elif vertical == "b":
        top -= h
    return (left - 6, top - 6, left + w + 6, top + h + 6)


def _place(image, draw, xy, text, font, anchor=None, light=INK_ON_ART, dark=INK):
    """Пишет текст цветом, читаемым на этом месте арта.

    На светлом фоне — тёмный текст без обводки (белая буква с чёрной каймой на
    белом выглядит грязно). На тёмном/пёстром — светлый с тёмной обводкой.
    """
    box = _text_box(xy, text, font, anchor)
    if _region_is_dark(image, box):
        draw.text(xy, text, font=font, fill=light, anchor=anchor,
                  stroke_width=3, stroke_fill=(12, 16, 18, 210))
    else:
        draw.text(xy, text, font=font, fill=dark, anchor=anchor)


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

    left, top = 48, 36
    avatar = min(150, HEIGHT - 90)
    draw.ellipse((left, top, left + avatar, top + avatar), fill=AVATAR_BG)
    letter = (data.name[:1] or "?").upper()
    draw.text((left + avatar / 2, top + avatar / 2), letter,
              font=_font("bold", int(avatar * 0.38)), fill=AVATAR_INK, anchor="mm")

    text_x = left + avatar + 36
    draw.text((text_x, top + 4), _fit(draw, data.name, _font("bold", 54), WIDTH - text_x - 230),
              font=_font("bold", 54), fill=INK)

    y = top + 74
    x = text_x
    for label in data.badges:
        font = _font("bold", 26)
        w = draw.textlength(label, font=font) + 34
        if x + w > WIDTH - 48:
            break
        draw.rounded_rectangle((x, y, x + w, y + 44), radius=12, fill=PURPLE_BG)
        draw.text((x + w / 2, y + 22), label, font=font, fill=PURPLE_INK, anchor="mm")
        x += w + 12

    draw.text((WIDTH - 48, top + 4), data.price, font=_font("bold", 54), fill=INK, anchor="ra")

    sep_y = top + avatar + 30
    draw.line((left, sep_y, WIDTH - left, sep_y), fill=LINE, width=2)
    bottom_y = sep_y + 34
    draw.text((left, bottom_y), "Privater Nutzer", font=_font("regular", 30), fill=MUTED)
    draw.text((left + 300, bottom_y), f"Aktiv seit {data.since}",
              font=_font("regular", 30), fill=MUTED)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()
