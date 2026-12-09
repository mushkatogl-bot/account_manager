"""Проверка наложения текста на арт: рисует синтетическую копию фонов
владельца (те же пропорции и расположение элементов) и поверх — живые данные.

Нужно, чтобы увидеть коллизии текста ДО появления настоящих файлов.
Вывод — во временную папку, чтобы синтетика не попала в репозиторий.
Запуск: venv/Scripts/python.exe tests/preview_card_art.py
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import date  # noqa: E402

from PIL import Image, ImageDraw, ImageFont  # noqa: E402

from app import create_app  # noqa: E402
from app import shopcard  # noqa: E402

OUT = os.environ.get("CARD_OUT") or tempfile.mkdtemp(prefix="shopcard_preview_")
app = create_app()

# Пропорции и раскладка, снятые с присланных картинок (~2.5:1)
W, H = 1080, 432
CIRCLE = (65, 15, 285, 235)          # кружок аватара
GREY = (196, 196, 196)
PURPLE_BG = (232, 226, 252)
PURPLE_INK = (106, 79, 224)
DARK = (26, 26, 26)


def font(size, bold=False):
    path = ("C:/Windows/Fonts/segoeuib.ttf" if bold else "C:/Windows/Fonts/segoeui.ttf")
    return ImageFont.truetype(path, size) if os.path.exists(path) else ImageFont.load_default(size)


def make_art(badges):
    """Синтетический фон: пустой кружок + нарисованные бейджи + нижние подписи."""
    img = Image.new("RGB", (W, H), (255, 255, 255))
    d = ImageDraw.Draw(img)
    d.ellipse(CIRCLE, fill=GREY)

    x = int(W * 0.315)
    y = int(H * 0.50)
    for label in badges:
        f = font(30, bold=True)
        w = d.textlength(label, font=f) + 44
        d.rounded_rectangle((x, y, x + w, y + 54), radius=14, fill=PURPLE_BG)
        d.text((x + w / 2, y + 27), label, font=f, fill=PURPLE_INK, anchor="mm")
        x += w + 22

    d.text((int(W * 0.075), int(H * 0.855)), "Privater Nutzer", font=font(32), fill=DARK)
    d.text((int(W * 0.375), int(H * 0.855)), "Aktiv seit", font=font(32), fill=DARK)
    return img


ARTS = {
    "plain": [],
    "top_base": ["TOP Zufriedenheit", "Zuverlässig"],
    "top_sehr": ["TOP Zufriedenheit", "Sehr zuverlässig"],
    "top_besonders": ["TOP Zufriedenheit", "Besonders zuverlässig"],
}

CASES = {
    "plain": ("vincent", date(2026, 12, 8), 15),
    "top_base": ("schreiber", date(2026, 12, 1), 25),
    "top_sehr": ("max.mustermann", date(2026, 11, 14), 30),
    "top_besonders": ("leonie.thieljc", date(2026, 10, 2), 37),
}

with app.app_context():
    tmp_bg = os.path.join(OUT, "_art_preview")
    os.makedirs(tmp_bg, exist_ok=True)
    original_dir = shopcard.BACKGROUNDS_DIR
    shopcard.BACKGROUNDS_DIR = tmp_bg
    shopcard._background_cache.clear()

    for key, badges in ARTS.items():
        art = make_art(badges)
        art.save(os.path.join(tmp_bg, shopcard.BACKGROUND_FILES[key]))

    for key, (nick, since, price) in CASES.items():
        data = shopcard.CardData(
            name=shopcard.mask_nick(nick),
            since=since.strftime("%d.%m.%Y"),
            price=f"${price}",
            background=key,
        )
        png = shopcard.render_card(data)
        path = os.path.join(OUT, f"art_{key}.png")
        with open(path, "wb") as fh:
            fh.write(png)
        circle = shopcard._find_avatar_circle(Image.open(path).convert("RGB"))
        print(f"{path}  {len(png)//1024} KB  ник={data.name}  кружок={circle}")

    shopcard.BACKGROUNDS_DIR = original_dir
