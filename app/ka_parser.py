"""Разбор объявления Kleinanzeigen по ссылке для бота @KL_toVaro4ka_bot."""
from __future__ import annotations

import html as html_lib
import re
from urllib.parse import unquote

import requests

LINK_RE = re.compile(
    r"https?://(?:www\.|m\.)?kleinanzeigen\.de/s-anzeige/[^\s<>\"']+",
    re.IGNORECASE,
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Accept-Language": "de-DE,de;q=0.9",
}

_TITLE_RE = re.compile(r'<h1[^>]*id="viewad-title"[^>]*>(.*?)</h1>', re.S | re.I)
_PRICE_RE = re.compile(r'<h2[^>]*id="viewad-price"[^>]*>(.*?)</h2>', re.S | re.I)
_PRICE_ALT_RE = re.compile(
    r'<[^>]*class="[^"]*boxedarticle--price[^"]*"[^>]*>(.*?)</', re.S | re.I
)
_DESC_RE = re.compile(
    r'<p[^>]*id="viewad-description-text"[^>]*>(.*?)</p>', re.S | re.I
)
_DATE_BLOCK_RE = re.compile(r'id="viewad-extra-info".*?</div>\s*</div>', re.S | re.I)
_DATE_RE = re.compile(r"\b(\d{2}\.\d{2}\.\d{4})\b")
_IMG_RE = re.compile(r'data-imgsrc="([^"]+)"', re.I)
_SELLER_RE = re.compile(r'"posterid"\s*:\s*"(\d+)"')
_ADID_RE = re.compile(r'"adid"\s*:\s*"(\d+)"')
_URL_ID_RE = re.compile(r"/(\d{7,})-\d+-\d+")
_LOCALITY_RE = re.compile(
    r'id="viewad-locality"[^>]*>(.*?)</span>', re.S | re.I
)


class KaParseError(RuntimeError):
    """Не удалось разобрать объявление (с текстом для человека)."""


_AD_URL_RE = re.compile(
    r"https?://(?:www\.|m\.)?kleinanzeigen\.de/s-anzeige/[^\s&\"'<>]+",
    re.IGNORECASE,
)
_AD_FULL_URL_RE = re.compile(r"/s-anzeige/[^/]+/\d{6,}-\d+-\d+$")


def listing_url_from_links(links, ad_id=""):
    """Прямая ссылка на объявление из ссылок письма.

    В письме о публикации ссылка часто спрятана в share-ссылке
    (WhatsApp/Facebook) и закодирована процентами — раскодируем и достаём.
    """
    wanted = str(ad_id or "").strip()
    for raw in links or []:
        text = str(raw or "")
        for _ in range(3):
            decoded = unquote(text)
            if decoded == text:
                break
            text = decoded
        for match in _AD_URL_RE.finditer(text):
            url = match.group(0).split("?", 1)[0].rstrip(".,;)")
            if wanted and wanted not in url:
                continue
            if _AD_FULL_URL_RE.search(url):
                return url
    return ""


def extract_link(text):
    """Первая ссылка на объявление Kleinanzeigen из текста или None."""
    match = LINK_RE.search(text or "")
    if not match:
        return None
    return match.group(0).rstrip(").,;!?»\"")


def html_to_text(fragment, *, keep_lines=True):
    """HTML-фрагмент -> чистый текст."""
    if not fragment:
        return ""
    raw = re.sub(r"<br\s*/?>", "\n", fragment, flags=re.I)
    raw = re.sub(r"</p\s*>", "\n\n", raw, flags=re.I)
    raw = re.sub(r"<[^>]+>", "", raw)
    text = html_lib.unescape(raw).replace("\xa0", " ")
    if not keep_lines:
        return re.sub(r"\s+", " ", text).strip()
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _images_from_html(html):
    """Все фото объявления по порядку (data-imgsrc, без превью-дублей)."""
    seen, images = set(), []
    for raw in _IMG_RE.findall(html or ""):
        url = html_lib.unescape(raw).strip()
        base = re.sub(r"\?rule=.*$", "", url)
        if not base or base in seen:
            continue
        seen.add(base)
        images.append(base + "?rule=$_59.JPG")
    return images


def parse_listing_html(html, url=""):
    """HTML страницы объявления -> словарь с полями."""
    html = html or ""

    title_match = _TITLE_RE.search(html)
    title = html_to_text(title_match.group(1), keep_lines=False) if title_match else ""

    price_match = _PRICE_RE.search(html) or _PRICE_ALT_RE.search(html)
    price = html_to_text(price_match.group(1), keep_lines=False) if price_match else ""

    desc_match = _DESC_RE.search(html)
    description = html_to_text(desc_match.group(1)) if desc_match else ""

    date = ""
    block = _DATE_BLOCK_RE.search(html)
    if block:
        date_match = _DATE_RE.search(block.group(0))
        if date_match:
            date = date_match.group(1)
    if not date:
        date_match = _DATE_RE.search(html)
        if date_match:
            date = date_match.group(1)

    seller = _SELLER_RE.search(html)
    seller_id = seller.group(1) if seller else ""

    ad_id = ""
    ad_match = _ADID_RE.search(html)
    if ad_match:
        ad_id = ad_match.group(1)
    if not ad_id and url:
        url_match = _URL_ID_RE.search(url)
        if url_match:
            ad_id = url_match.group(1)

    locality_match = _LOCALITY_RE.search(html)
    location = (
        html_to_text(locality_match.group(1), keep_lines=False)
        if locality_match else ""
    )

    return {
        "title": title,
        "price": price,
        "description": description,
        "images": _images_from_html(html),
        "date": date,
        "seller_id": seller_id,
        "ad_id": ad_id,
        "location": location,
        "url": url,
    }


def parse_url(url, timeout=25):
    """Скачивает страницу объявления и разбирает её."""
    link = extract_link(url) or (url or "").strip()
    if not link:
        raise KaParseError("Нет ссылки на объявление")
    try:
        response = requests.get(link, headers=HEADERS, timeout=timeout)
    except requests.RequestException as error:
        raise KaParseError(f"Kleinanzeigen недоступен: {error}") from error
    if response.status_code != 200:
        raise KaParseError(f"Kleinanzeigen ответил {response.status_code}")
    data = parse_listing_html(response.text, link)
    if not data["title"]:
        raise KaParseError("Объявление не найдено или удалено")
    return data
