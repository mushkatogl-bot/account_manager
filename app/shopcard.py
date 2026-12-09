"""Рисунок товарной карточки аккаунта для Telegram-бота (PNG).

В базе картинок нет — карточка собирается из текстовых полей аккаунта:
ник, статус, надёжность, цена. Пароли, куки и полные адреса почты на
карточку не попадают: её видят все покупатели.

Высота подстраивается под содержимое, поэтому пустых блоков нет.
"""
from __future__ import annotations

import io
import os
from dataclasses import dataclass, field

from PIL import Image, ImageDraw, ImageFont

CARD_WIDTH = 1080
MARGIN = 56
PAD = 56
RADIUS = 40

INK = (24, 34, 40)
MUTED = (110, 126, 134)
LINE = (226, 233, 235)
MINT = (54, 174, 133)
MINT_DARK = (17, 104, 76)
GOLD = (176, 128, 18)
CARD_BG = (255, 255, 255)
PAGE_BG = (238, 243, 245)

# Подписи для покупателя: витрина работает в Telegram, язык выбирается магазином.
LABELS = {
    "ru": {
        "reg": "Дата регистрации",
        "device": "Регистрировался",
        "phone": "Телефон",
        "phone_yes": "привязан",
        "unsub": "Отписок",
        "cookies": "Куки сразу",
        "top": "ТОП",
        "active": "Льёт с реги",
        "price_note": "оплата в USDT через @xRocket",
        "on_request": "цена по запросу",
    },
    "de": {
        "reg": "Registriert am",
        "device": "Registrierung mit",
        "phone": "Telefon",
        "phone_yes": "verifiziert",
        "unsub": "Abmeldungen",
        "cookies": "Sofort Cookies",
        "top": "TOP",
        "active": "Aktiv ab Registrierung",
        "price_note": "Zahlung in USDT über @xRocket",
        "on_request": "Preis auf Anfrage",
    },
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


def _font(weight, size):
    key = (weight, size)
    if key not in _cache:
        path = next((p for p in _FONT_CANDIDATES[weight] if os.path.exists(p)), None)
        _cache[key] = ImageFont.truetype(path, size) if path else ImageFont.load_default(size)
    return _cache[key]


def mask_email(email):
    """l***@gmx.de — домен виден, полный адрес покупателям не светится."""
    if not email or "@" not in email:
        return ""
    local, domain = email.split("@", 1)
    head = local[:2] if len(local) > 4 else local[:1]
    return f"{head}***@{domain}"


@dataclass
class CardData:
    """Витринные поля аккаунта. Секретов (пароли, куки) здесь нет намеренно."""

    title: str
    subtitle: str = ""
    price: str = ""
    note: str = ""
    chips: list = field(default_factory=list)
    facts: list = field(default_factory=list)
    shop_name: str = ""
    accent: tuple = MINT


def data_from_account(account, *, shop_name="", lang="ru", hide_email=False):
    """CardData из аккаунта."""
    t = LABELS.get(lang, LABELS["ru"])
    title = account.nick or (account.email or "").split("@")[0] or f"#{account.id}"

    chips = [account.status] if account.status else []
    if account.is_top and (account.status or "").upper() != "TOP ONLINE":
        chips.insert(0, t["top"])
    badge = account.reliability_badge
    if badge and badge.especially_reliable:
        chips.append("Besonders zuverlässig")
    elif badge and badge.very_reliable:
        chips.append("Sehr zuverlässig")
    if account.active_from_registration:
        chips.append(t["active"])
    if account.cookies_text:
        chips.append(t["cookies"])

    facts = []
    if account.reg_date:
        facts.append((t["reg"], account.reg_date.strftime("%d.%m.%Y")))
    devices = [
        label
        for flag, label in (
            (account.device_android, "Android"),
            (account.device_iphone11, "iPhone 11"),
            (account.device_iphone15, "iPhone 15"),
            (account.is_on_pc, "PC"),
        )
        if flag
    ]
    if devices:
        facts.append((t["device"], ", ".join(devices)))
    if account.phone:
        facts.append((t["phone"], t["phone_yes"]))
    if account.unsubscribes:
        facts.append((t["unsub"], str(len(account.unsubscribes))))

    price = f"${account.sold_price:.0f}" if account.sold_price else t["on_request"]
    return CardData(
        title=title,
        subtitle="" if hide_email else mask_email(account.email),
        price=price,
        note=t["price_note"],
        chips=chips[:4],
        facts=facts[:4],
        shop_name=shop_name,
        accent=GOLD if account.is_top else MINT,
    )


def render_card(data: CardData) -> bytes:
    """PNG карточки: сначала замер, потом отрисовка — без пустых зон."""
    ops, height = _layout(data)
    image = Image.new("RGBA", (CARD_WIDTH, height), PAGE_BG + (255,))
    draw = ImageDraw.Draw(image, "RGBA")
    for call in ops:
        call(draw)
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def _layout(data: CardData):
    """Возвращает список рисующих замыканий и итоговую высоту."""
    probe = ImageDraw.Draw(Image.new("RGBA", (8, 8)))
    left = MARGIN + PAD
    right = CARD_WIDTH - MARGIN - PAD
    width = right - left

    f_shop = _font("bold", 30)
    f_title = _font("bold", 88)
    f_sub = _font("regular", 40)
    f_chip = _font("bold", 31)
    f_label = _font("regular", 37)
    f_value = _font("bold", 37)
    f_price = _font("bold", 128)
    f_note = _font("regular", 33)

    title = _fit(probe, data.title, f_title, width)
    rows = [(label, _fit(probe, value, f_value, width * 0.6)) for label, value in data.facts]

    # вертикальные отступы
    band_h = PAD + (44 if data.shop_name else 0) + 108 + (58 if data.subtitle else 0)
    chips_h = _chips_height(probe, data.chips, f_chip, width) if data.chips else 0
    facts_h = 60 * len(rows) if rows else 0
    price_h = 150 + (44 if data.note else 0)

    inner = band_h + (chips_h + 40 if chips_h else 0) + (facts_h + 44 if facts_h else 0) + price_h
    card_h = inner + PAD * 2
    height = card_h + MARGIN * 2
    top = MARGIN
    bottom = MARGIN + card_h
    box = (MARGIN, top, CARD_WIDTH - MARGIN, bottom)

    ops = []

    # карточка с тенью
    for offset, alpha in ((14, 12), (8, 16), (3, 20)):
        ops.append(_rect(
            (MARGIN + offset // 2, top + offset, CARD_WIDTH - MARGIN - offset // 2, bottom + offset),
            RADIUS, INK + (alpha,),
        ))
    ops.append(_rect(box, RADIUS, CARD_BG + (255,), outline=LINE + (255,), width=2))

    # цветная полоса сверху: скруглённые верхние углы, ровный низ
    ops.append(_rect((MARGIN, top, CARD_WIDTH - MARGIN, top + band_h), RADIUS,
                     data.accent + (22,)))
    ops.append(_rect((MARGIN + 2, top + band_h - RADIUS, CARD_WIDTH - MARGIN - 2, top + band_h),
                     0, CARD_BG + (255,)))
    ops.append(_line((left, top + band_h, right, top + band_h), LINE + (255,), 2))

    y = top + PAD
    if data.shop_name:
        ops.append(_text((left, y), data.shop_name.upper(), f_shop, data.accent))
        y += 44
    ops.append(_text((left, y), title, f_title, INK))
    y += 108
    if data.subtitle:
        ops.append(_text((left, y), data.subtitle, f_sub, MUTED))
    y = top + band_h + 34

    if data.chips:
        ops.extend(_chips_ops(data.chips, f_chip, left, y, right))
        y += chips_h + 40

    if rows:
        for label, value in rows:
            ops.append(_text((left, y), label, f_label, MUTED))
            ops.append(_text((right, y + 6), value, f_value, INK, "ra"))
            y += 60
        ops.append(_line((left, y + 8, right, y + 8), LINE + (255,), 2))

    price_y = bottom - PAD - 150
    ops.append(_text((left, price_y), data.price, f_price, data.accent))
    if data.note:
        ops.append(_text((right, price_y + 92), data.note, f_note, MUTED, "ra"))

    return ops, height


def _chips_height(probe, chips, font, width):
    x, rows = 0.0, 1
    for chip in chips:
        w = probe.textlength(chip, font=font) + 44
        if x + w > width and x > 0:
            rows += 1
            x = w
        else:
            x += w + 14
    return rows * 52 + (rows - 1) * 12


def _chips_ops(chips, font, left, y, right):
    ops, x, row_y = [], left, y
    for chip in chips:
        w = _probe_length(chip, font) + 44
        if x + w > right and x > left:
            x, row_y = left, row_y + 64
        ops.append(_rect((x, row_y, x + w, row_y + 52), 26,
                         MINT + (26,), outline=MINT + (120,), width=2))
        ops.append(_text((x + w / 2, row_y + 26), chip, font, MINT_DARK, "mm"))
        x += w + 14
    return ops


def _probe_length(value, font):
    probe = ImageDraw.Draw(Image.new("RGBA", (8, 8)))
    return probe.textlength(value, font=font)


def _fit(draw, value, font, max_width):
    if draw.textlength(value, font=font) <= max_width:
        return value
    while value and draw.textlength(value + "…", font=font) > max_width:
        value = value[:-1]
    return value.rstrip() + "…"


def _rect(box, radius, fill, *, outline=None, width=0):
    def call(draw):
        draw.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=width)
    return call


def _line(points, fill, width):
    def call(draw):
        draw.line(points, fill=fill, width=width)
    return call


def _text(xy, value, font, fill, anchor=None):
    def call(draw):
        draw.text(xy, value, font=font, fill=fill, anchor=anchor)
    return call
