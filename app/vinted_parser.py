"""Разбор объявления Vinted по ссылке для бота @KL_toVaro4ka_bot.

Vinted (Datadome) режет обычные запросы: `requests` получает 403 даже с
немецкой резидентной прокси. Поэтому страницу тянем через ``curl_cffi`` с
TLS-отпечатком Chrome — тогда отдаётся обычная HTML-страница с JSON-LD
``schema.org/Product`` (название, описание, цена, состояние) и картинками
на CDN. Если ``curl_cffi`` нет — пробуем обычный requests.
"""
from __future__ import annotations

import html as html_lib
import json
import re

import requests

try:  # необязательная зависимость: без неё Vinted часто отдаёт 403
    from curl_cffi import requests as _cffi  # type: ignore
except Exception:  # noqa: BLE001
    _cffi = None

LINK_RE = re.compile(
    r"https?://(?:www\.|m\.)?vinted\."
    r"(?:de|at|ch|fr|it|es|nl|be|pl|pt|lt|cz|sk|hu|ro|se|dk|fi|com|co\.uk)"
    r"/items/\d+[^\s<>\"']*",
    re.IGNORECASE,
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "de-DE,de;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# curl_cffi подставляет UA своего отпечатка сам. Если задать свой User-Agent,
# Datadome видит несовпадение заголовка и TLS и отдаёт 403 — поэтому здесь
# только язык.
CFFI_HEADERS = {"Accept-Language": "de-DE,de;q=0.9"}

# Chrome-отпечаток: chrome131 у Vinted уже палится, chrome124 проходит.
IMPERSONATE = "chrome124"
# Datadome иногда отвечает 403 «на всякий случай» — повторяем с другим
# отпечатком, обычно второй-третий запрос отдаёт страницу.
IMPERSONATES = ("chrome124", "safari17_0", "chrome120")
FETCH_ATTEMPTS = 3

_LD_RE = re.compile(
    r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S | re.I
)
_IMG_RE = re.compile(
    r"https://images\d*\.vinted\.net/t/[A-Za-z0-9_]+/(?:f800|\d+x\d+)/"
    r"[A-Za-z0-9]+\.(?:webp|jpg|jpeg|png)\?[^\"'\s\\]+"
)
_META_RE = r'<meta[^>]+(?:property|name)="%s"[^>]+content="([^"]*)"'

_KNOWN_LABELS = {
    "zustand": "condition",
    "artikelzustand": "condition",
    "farbe": "color",
    "marke": "brand",
    "größe": "size",
    "grosse": "size",
    "größe (de)": "size",
    "kategorie": "category",
    "material": "material",
    "stil": "style",
    "muster": "pattern",
    "hochgeladen": "uploaded",
    "versand": "shipping",
}


class VintedParseError(RuntimeError):
    """Не удалось разобрать объявление Vinted (текст — для человека)."""


def _cfg(key, default=""):
    try:
        from flask import current_app
        return current_app.config.get(key) or default
    except Exception:  # noqa: BLE001 — вне app context (тесты)
        return default


def extract_link(text):
    """Первая ссылка на объявление Vinted из текста или None."""
    match = LINK_RE.search(text or "")
    if not match:
        return None
    return match.group(0).rstrip(").,;!?»\"")


def _fetch(url, proxy=None, timeout=35, attempts=FETCH_ATTEMPTS):
    """Скачивает страницу Vinted с повторами и сменой TLS-отпечатка."""
    import time

    proxy = proxy or (_cfg("VINTED_PROXY") or "").strip() or None
    proxies = {"http": proxy, "https": proxy} if proxy else None
    last = None
    last_error = None
    for attempt in range(max(1, int(attempts))):
        impersonate = IMPERSONATES[attempt % len(IMPERSONATES)]
        if _cffi is not None:
            try:
                last = _cffi.get(
                    url, impersonate=impersonate, headers=CFFI_HEADERS,
                    proxies=proxies, timeout=timeout, allow_redirects=True,
                )
                last_error = None
            except Exception as error:  # noqa: BLE001 — пробуем ещё раз
                last, last_error = None, error
        else:
            try:
                last = requests.get(
                    url, headers=HEADERS, proxies=proxies, timeout=timeout,
                    allow_redirects=True,
                )
                last_error = None
            except requests.RequestException as error:
                last, last_error = None, error
        if last is not None and int(getattr(last, "status_code", 0) or 0) in (200, 404):
            return last
        if attempt + 1 < attempts:
            time.sleep(1.2 * (attempt + 1))
    if last is not None:
        return last
    raise VintedParseError(
        f"Vinted недоступен ({type(last_error).__name__ if last_error else 'сеть'})"
    )


def _json_ld(html):
    """Первый JSON-LD Product из страницы (dict) или {}."""
    for raw in _LD_RE.findall(html or ""):
        try:
            data = json.loads(raw.strip())
        except ValueError:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("@type") or "")
            if kind in ("Product", "ProductGroup") or "offers" in item:
                return item
    return {}


def _strip_tags(fragment):
    text = re.sub(r"<[^>]+>", "\x00", fragment or "")
    text = html_lib.unescape(text).replace("\xa0", " ")
    return [part.strip() for part in text.split("\x00") if part.strip()]


def _attributes(html):
    """Пары «подпись → значение» из блока характеристик объявления."""
    index = html.find('data-testid="item-attributes-')
    if index < 0:
        return {}
    segment = html[max(0, index - 200):index + 4000]
    tokens = _strip_tags(segment)
    result = {}
    for pos, token in enumerate(tokens):
        key = _KNOWN_LABELS.get(token.lower())
        if not key or pos + 1 >= len(tokens):
            continue
        value = tokens[pos + 1]
        if value.lower() in _KNOWN_LABELS or value in ("·", "|"):
            continue
        result.setdefault(key, value)
    return result


def _photos(html):
    """Все фото объявления в полном размере (f800), без дублей по токену."""
    best = {}
    order = []
    for raw in _IMG_RE.findall(html or ""):
        url = raw.replace("\\/", "/")
        match = re.match(r"(https://images\d*\.vinted\.net/t/[^/]+)/([^/]+)/[^?]+", url)
        if not match:
            continue
        token, size = match.group(1), match.group(2)
        if token not in best:
            best[token] = url
            order.append(token)
        elif size == "f800" and "/f800/" not in best[token]:
            best[token] = url
    return [best[token] for token in order]


def _price_text(value, currency="EUR"):
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return str(value or "").strip()
    text = f"{amount:,.2f}".replace(",", "\x00").replace(".", ",").replace("\x00", ".")
    symbol = "€" if (currency or "EUR").upper() == "EUR" else (currency or "")
    return f"{text} {symbol}".strip()


def parse_listing_html(html, url=""):
    """Разбирает HTML страницы объявления Vinted в общий формат бота."""
    product = _json_ld(html)
    attrs = _attributes(html)

    title = html_lib.unescape(str(product.get("name") or "")).strip()
    if not title:
        match = re.search(_META_RE % "og:title", html or "")
        if match:
            title = html_lib.unescape(match.group(1)).split(" | Vinted")[0].strip()
    if not title:
        raise VintedParseError(
            "Vinted не отдал страницу объявления (скорее всего блокировка). "
            "Пришли ссылку ещё раз через минуту."
        )

    description = html_lib.unescape(str(product.get("description") or "")).strip()
    if not description:
        match = re.search(_META_RE % "og:description", html or "")
        if match:
            description = html_lib.unescape(match.group(1)).strip()

    offers = product.get("offers") or {}
    if isinstance(offers, list):
        offers = offers[0] if offers else {}
    price = _price_text(offers.get("price"), offers.get("priceCurrency") or "EUR")

    images = _photos(html)
    if not images:
        fallback = str(product.get("image") or "").strip()
        if fallback:
            images = [fallback]

    brand = str((product.get("brand") or {}).get("name") or "").strip() or attrs.get("brand", "")
    condition = attrs.get("condition", "")
    uploaded = attrs.get("uploaded", "")
    date = f"Hochgeladen {uploaded}" if uploaded else ""

    seller = ""
    match = re.search(r'"login"\s*:\s*"([^"]+)"', html or "")
    if match:
        seller = match.group(1)

    return {
        "platform": "vinted",
        "title": title,
        "price": price,
        "description": description,
        "images": images,
        "date": date,
        "seller_id": seller,
        "source_email": "",
        "brand": brand,
        "size": attrs.get("size", ""),
        "condition": condition,
        "url": url or str(offers.get("url") or ""),
    }


def parse_url(url, proxy=None):
    """Скачивает и разбирает объявление Vinted по ссылке."""
    response = _fetch(url, proxy=proxy)
    status = int(getattr(response, "status_code", 0) or 0)
    if status == 404:
        raise VintedParseError("Объявление не найдено (удалено или ссылка неверная)")
    if status != 200:
        raise VintedParseError(
            f"Vinted не отдал страницу (HTTP {status}). Попробуй ещё раз через минуту."
        )
    return parse_listing_html(response.text or "", url=url)
