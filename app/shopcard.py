"""Плашка аккаунта для Telegram-бота: нарисованный фон + живые данные.

Владелец магазина рисует 4 фона, бот поверх дописывает только то, чего на фоне
нет: букву в кружке аватара, ник и дату после «Aktiv seit». Бейджи надёжности
уже нарисованы на фоне, поэтому в код они не попадают. Цену на картинку не
пишем — она в подписи.

Фон берётся в своём размере, без центр-кропа: раньше бот обрезал арт под
1080×432 и срезал кружок с иконками у краёв. Текст масштабируется от высоты
фона, поэтому подходит и 1080×432, и увеличенная копия.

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

# Канвас под пропорции арта (~2.5:1). Фон рисуется в своём размере, без
# обрезки: арт владельца может быть шире, и раньше центр-кроп срезал кружок
# аватара и иконки по краям.
WIDTH = 1080
HEIGHT = 432
# Огромный арт в каждом сообщении не нужен: 2000 px хватает с запасом.
MAX_BACKGROUND_WIDTH = 2000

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
LETTER_ON_ART = (74, 74, 74)

FONTS_DIR = os.path.join(os.path.dirname(__file__), "static", "fonts")
INTER_FONT = os.path.join(FONTS_DIR, "Inter-Variable.ttf")
# Inter — открытый шрифт (OFL), близкий к тому, которым нарисован арт: DejaVu
# Sans слишком широкий и жирный, из-за него ник и дата выглядели «растянутыми».
_WEIGHTS = {"regular": 400, "medium": 500, "semibold": 600, "bold": 700}

BACKGROUNDS_DIR = os.path.join(os.path.dirname(__file__), "static", "shop_bg")
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
BANNER_FILENAME = "shop_banner.jpg"
BACKGROUND_FILES = {
    "plain": "plain.jpg",
    "top_base": "top_base.jpg",
    "top_sehr": "top_sehr.jpg",
    "top_besonders": "top_besonders.jpg",
}
# Потолок на загружаемый фон: картинка идёт в каждом сообщении витрины,
# Telegram отдаёт боту файлы до 20 МБ, а нам такие не нужны.
MAX_IMAGE_BYTES = 6 * 1024 * 1024

# Где писать текст на арте — доли от размера, поэтому фон можно перерисовать
# в другом масштабе: раскладка уедет вместе с картинкой.
#   nick    — ник (над бейджами, справа от кружка)
#   date    — дата регистрации, сразу после нарисованного «Aktiv seit»
#   letter  — буква в кружке аватара (запас, если кружок не нашёлся сам)
# Размеры шрифта — тоже доли от высоты. Цену не рисуем: она в подписи.
# Ник — полужирный и заметно мельче, чем раньше (0.185H давал «плакат»);
# дата — обычной жирности, по базовой линии, как подпись на арте.
_COMMON = {
    "nick": (0.3426, 0.271), "date": (0.522, 0.914),
    "letter": (0.162, 0.29), "nick_size": 0.115, "date_size": 0.070,
    "letter_size": 0.82,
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
    """Шрифт нужной жирности. Inter — вариативный, вес выставляем по оси."""
    key = (weight, size)
    if key in _cache:
        return _cache[key]
    font = None
    if os.path.exists(INTER_FONT):
        try:
            font = ImageFont.truetype(INTER_FONT, size)
            values = []
            for axis in font.get_variation_axes():
                name = axis.get("name", b"")
                if isinstance(name, bytes):
                    name = name.decode("utf-8", "ignore")
                if "weight" in name.lower():
                    values.append(_WEIGHTS.get(weight, 400))
                else:
                    values.append(axis.get("default", axis["minimum"]))
            if values:
                font.set_variation_by_axes(values)
        except (OSError, ValueError):
            font = None
    if font is None:
        candidates = _FONT_CANDIDATES["regular" if weight in ("regular", "medium") else "bold"]
        path = next((p for p in candidates if os.path.exists(p)), None)
        font = ImageFont.truetype(path, size) if path else ImageFont.load_default(size)
    _cache[key] = font
    return font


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


def save_image(data, path, min_width=400, min_height=120):
    """Проверяет картинку и пишет её по указанному пути.

    Путь всегда задаёт код, а не пришедшее с файлом имя: иначе присланный
    путь записал бы файл куда угодно. Пишем во временный файл и заменяем —
    битая загрузка не может уничтожить хороший файл.
    """
    if not data:
        raise ValueError("пустой файл")
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError(f"файл больше {MAX_IMAGE_BYTES // (1024 * 1024)} МБ")

    try:
        with Image.open(io.BytesIO(data)) as source:
            source.load()
            width, height = source.size
            converted = source.convert("RGB")
    except (OSError, ValueError) as error:
        raise ValueError(f"это не читается как картинка: {error}") from error
    if width < min_width or height < min_height:
        raise ValueError(f"слишком маленькое разрешение: {width}x{height}")

    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = path + ".tmp"
    converted.save(temp, format="JPEG", quality=90, optimize=True)
    os.replace(temp, path)
    return path, (width, height)


def background_path(key):
    return os.path.join(BACKGROUNDS_DIR, BACKGROUND_FILES.get(key, BACKGROUND_FILES["plain"]))


def save_background(key, data):
    """Кладёт нарисованный фон в папку витрины и сбрасывает кэш карточек."""
    if key not in BACKGROUND_FILES:
        raise ValueError(f"неизвестный фон: {key}")
    path, size = save_image(data, background_path(key))
    _background_cache.pop(key, None)
    # карточки уже загружены в Telegram по file_id — с новым фоном они должны
    # перерисоваться, а не отдаваться из кэша со старым артом
    bump_generation()
    return path, size


def banner_path():
    return os.path.join(STATIC_DIR, BANNER_FILENAME)


def save_banner(data):
    """Заменяет главную картинку меню. Баннер не влияет на карточки."""
    return save_image(data, banner_path(), min_width=600, min_height=300)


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
    """Арт как есть: без центр-кропа, иначе срезаются кружок и иконки у краёв."""
    if key in _background_cache:
        return _background_cache[key]
    path = background_path(key)
    image = None
    if os.path.exists(path):
        try:
            with Image.open(path) as source:
                image = source.convert("RGB")
        except OSError:
            image = None
    if image is not None and image.width > MAX_BACKGROUND_WIDTH:
        scale = MAX_BACKGROUND_WIDTH / image.width
        image = image.resize(
            (MAX_BACKGROUND_WIDTH, max(1, round(image.height * scale))), Image.LANCZOS
        )
    _background_cache[key] = image
    return image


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
    small = image.convert("RGB").resize((max(1, image.width // scale), max(1, image.height // scale)))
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
    width, height = image.size
    layout = LAYOUTS.get(data.background, LAYOUTS["plain"])

    # --- буква в кружке аватара ---
    cx, cy, radius = _find_avatar_circle(image) or (
        layout["letter"][0] * width, layout["letter"][1] * height, height * 0.28
    )
    radius = max(1, min(radius, height // 2 - 4))
    _place(image, draw, (cx, cy), (data.name[:1] or "?").upper(),
           _font("medium", int(radius * layout["letter_size"])), anchor="mm",
           light=LETTER_ON_ART, dark=LETTER_ON_ART)

    # --- ник: полужирный, но не «плакатный» ---
    f_nick = _font("semibold", int(height * layout["nick_size"]))
    x, y = layout["nick"][0] * width, layout["nick"][1] * height
    _place(image, draw, (x, y), _fit(draw, data.name, f_nick, width - x - 40), f_nick, anchor="ls")

    # --- дата регистрации (по базовой линии нарисованного «Aktiv seit») ---
    f_date = _font("regular", int(height * layout["date_size"]))
    x, y = layout["date"][0] * width, layout["date"][1] * height
    _place(image, draw, (x, y), data.since, f_date, anchor="ls")

    # Цену на арт не пишем: она есть в подписи к картинке и в списке каталога,
    # а правый верх владелец может занять своей графикой.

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
    elif vertical == "s":
        # базовая линия: над ней ascent, под ней только выносные элементы
        top -= ascent
        h = ascent + 4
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
    """Белая плашка в стиле Kleinanzeigen — когда фон не загружен.

    Пропорции и шрифты те же, что на арте: ник полужирный и не огромный,
    дата — обычная, по одной базовой линии с «Aktiv seit».
    """
    image = Image.new("RGB", (WIDTH, HEIGHT), PAGE)
    draw = ImageDraw.Draw(image, "RGBA")

    left, top = 48, 36
    avatar = min(150, HEIGHT - 90)
    draw.ellipse((left, top, left + avatar, top + avatar), fill=AVATAR_BG)
    letter = (data.name[:1] or "?").upper()
    draw.text((left + avatar / 2, top + avatar / 2), letter,
              font=_font("medium", int(avatar * 0.36)), fill=AVATAR_INK, anchor="mm")

    text_x = left + avatar + 36
    f_name = _font("semibold", int(HEIGHT * 0.115))
    draw.text((text_x, top + 4), _fit(draw, data.name, f_name, WIDTH - text_x - 230),
              font=f_name, fill=INK)

    y = top + 74
    x = text_x
    for label in data.badges:
        font = _font("semibold", 26)
        w = draw.textlength(label, font=font) + 34
        if x + w > WIDTH - 48:
            break
        draw.rounded_rectangle((x, y, x + w, y + 44), radius=12, fill=PURPLE_BG)
        draw.text((x + w / 2, y + 22), label, font=font, fill=PURPLE_INK, anchor="mm")
        x += w + 12

    sep_y = top + avatar + 30
    draw.line((left, sep_y, WIDTH - left, sep_y), fill=LINE, width=2)
    f_small = _font("regular", int(HEIGHT * 0.066))
    baseline = sep_y + 46
    draw.text((left, baseline), "Privater Nutzer", font=f_small, fill=MUTED, anchor="ls")
    draw.text((left + 300, baseline), f"Aktiv seit {data.since}",
              font=f_small, fill=MUTED, anchor="ls")

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()
