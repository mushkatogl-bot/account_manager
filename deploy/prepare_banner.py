"""Сжимает баннер магазина до размера, который бот дёшево отдаёт каждому.

    venv/bin/python deploy/prepare_banner.py <вход.png> <выход.jpg>

Telegram принимает фото до 10 МБ, но баннер летит в каждом /start, поэтому
держим его в районе 100–200 КБ: ширина 1280, JPEG с прогрессивной кодировкой.
"""
from __future__ import annotations

import os
import sys

from PIL import Image

MAX_WIDTH = 1280
QUALITY_STEPS = (88, 80, 72, 64, 56)


def main(argv):
    if len(argv) < 2:
        print("usage: prepare_banner.py <in> [out]")
        return 2
    src = argv[0]
    dst = argv[1] if len(argv) > 1 else os.path.splitext(src)[0] + ".jpg"

    image = Image.open(src)
    image.info.pop("icc_profile", None)
    image = image.convert("RGB")
    if image.width > MAX_WIDTH:
        ratio = MAX_WIDTH / image.width
        image = image.resize((MAX_WIDTH, round(image.height * ratio)), Image.LANCZOS)

    target = 200 * 1024
    for quality in QUALITY_STEPS:
        image.save(dst, format="JPEG", quality=quality, optimize=True, progressive=True)
        size = os.path.getsize(dst)
        if size <= target:
            print(f"{dst}: {image.width}x{image.height}, quality={quality}, {size // 1024} KB")
            return 0
    print(f"{dst}: {os.path.getsize(dst) // 1024} KB (цель {target // 1024} КБ не достигнута)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
