"""Активация телефона Kleinanzeigen по второй ссылке через облачный телефон.

Сценарий:
  1. телефон DuoPlus получает прокси аккаунта;
  2. в приложении Kleinanzeigen открывается вторая ссылка (Android intent);
  3. выбирается страна номера (DE/AT), вводится номер и код из SMS;
  4. после «Bereits aktiviert» сразу создаётся профиль AdsPower (без входа)
     на той же прокси, что была на телефоне.

Номера покупаются через Spanch SMS API (gateway=bob):
  * DE: 3-я, 5-я, 7-я, 9-я цена по порядку, не дороже лимита; до 4 номеров;
  * AT: самые дешёвые по порядку, не дороже лимита; до 4 номеров;
  * на номер ждём SMS 2 минуты, потом следующий;
  * после 4 неудач — пауза 1 ч 10 мин.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta

import requests
from flask import current_app

from app import db, second_link
from app import adspower_profiles, ka_register
from app.ka_register import (
    adb,
    ensure_phone_on,
    is_transient_duoplus_error,
    switch_phone_proxy,
    _find,
    _snap,
    _blob,
    _tap,
)
from app.models import Account, ActivationPhoneProxy, Log, Proxy

SPANCH_SERVICE = "kleinanzeigen"
SPANCH_GATEWAY = "bob"
KA_PACKAGE = "com.ebay.kleinanzeigen"


class ActivationError(RuntimeError):
    """Понятная ошибка активации."""


class SpanchError(RuntimeError):
    """Ошибка API Spanch SMS."""


# ============================================================
# Spanch SMS API
# ============================================================
def spanch_call(action, timeout=45, **params):
    """GET-запрос к Spanch API; возвращает JSON или бросает SpanchError."""
    base = (current_app.config.get("SPANCH_API_URL") or "").strip()
    key = (current_app.config.get("SPANCH_API_KEY") or "").strip()
    if not base or not key:
        raise SpanchError("SPANCH_API_URL / SPANCH_API_KEY не заданы")
    query = {"api_key": key, "action": action}
    query.update({k: v for k, v in params.items() if v is not None})
    try:
        response = requests.get(base, params=query, timeout=timeout)
        data = response.json()
    except Exception as error:  # noqa: BLE001
        raise SpanchError(f"Spanch {action}: {type(error).__name__}: {error}") from error
    if data.get("status") != "success":
        raise SpanchError(f"Spanch {action}: {data.get('message') or 'ошибка'}")
    return data


def get_prices(country, service=SPANCH_SERVICE, gateway=SPANCH_GATEWAY):
    """Возвращает отсортированный список цен (float) для страны."""
    data = spanch_call(
        "getPrices", service=service, country=(country or "DE").lower(),
        gateway=gateway, timeout=60,
    )
    prices_field = data.get("prices")
    rows = None
    if isinstance(prices_field, dict):
        rows = prices_field.get(gateway)
    elif isinstance(prices_field, list):
        rows = prices_field
    values = []
    for item in rows or []:
        try:
            values.append(float(item.get("price")))
        except (TypeError, ValueError, AttributeError):
            continue
    return sorted(values)


def selected_price_candidates(account, max_numbers=None):
    """Цены, выбранные вручную в модалке активации (JSON-список)."""
    raw = (getattr(account, "activation_price_candidates", "") or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        try:
            price = round(float(item), 2)
        except (TypeError, ValueError):
            continue
        if price > 0 and price not in out:
            out.append(price)
    limit = int(max_numbers or current_app.config.get("ACTIVATION_MAX_NUMBERS", 4))
    return out[:max(1, limit)]


def price_candidates(country, max_numbers=None):
    """Список maxPrice-кандидатов для номеров (запасной авто-режим).

    Германия: 3-я, 5-я, 7-я, 9-я цена по порядку из списка BOB (но не дороже
    лимита). Австрия: самые дешёвые по порядку в пределах лимита.
    """
    country = (country or "DE").upper()
    max_numbers = int(
        max_numbers or current_app.config.get("ACTIVATION_MAX_NUMBERS", 4)
    )
    prices = get_prices(country)
    if country == "DE":
        max_price = float(current_app.config.get("ACTIVATION_GERMANY_MAX_PRICE", 1.50))
        selected = []
        for position in (3, 5, 7, 9)[:max_numbers]:
            if position <= len(prices):
                price = prices[position - 1]
                if price <= max_price + 1e-9 and price not in selected:
                    selected.append(price)
    else:
        max_price = float(current_app.config.get("ACTIVATION_AUSTRIA_MAX_PRICE", 0.50))
        selected = []
        for price in prices:
            if price <= max_price + 1e-9 and price not in selected:
                selected.append(price)
                if len(selected) >= max_numbers:
                    break
    return selected[:max_numbers]


def _is_spanch_capacity_error(error):
    """Spanch временно не может выдать номер (нет номеров / нет средств)."""
    low = str(error or "").lower()
    return "no numbers" in low or "insufficient funds" in low


def attempt_price_queue(candidates, max_numbers=None):
    """Цены для попыток по номерам (всего до ACTIVATION_MAX_NUMBERS).

    Если цен выбрано меньше, чем номеров, повторяем их по кругу: при одной
    выбранной цене $1.22 аккаунт пробует до 4 номеров по $1.22, а не один.
    """
    max_numbers = int(
        max_numbers or current_app.config.get("ACTIVATION_MAX_NUMBERS", 4)
    )
    prices = []
    for item in candidates or []:
        try:
            price = round(float(item), 2)
        except (TypeError, ValueError):
            continue
        if price > 0:
            prices.append(price)
    if not prices or max_numbers <= 0:
        return []
    return [prices[index % len(prices)] for index in range(max_numbers)]


def buy_number(country, max_price):
    """Покупает номер в Spanch. Возвращает dict(id, phone, price)."""
    data = spanch_call(
        "getNumber", service=SPANCH_SERVICE, country=(country or "DE").lower(),
        gateway=SPANCH_GATEWAY, maxPrice=f"{float(max_price):.2f}", timeout=60,
    )
    if not data.get("phone"):
        raise SpanchError("Spanch getNumber: пустой номер")
    return {
        "id": str(data.get("id") or ""),
        "phone": re.sub(r"\D", "", str(data.get("phone") or "")),
        "price": float(data.get("price") or 0),
    }


def wait_for_code(order_id, timeout=None, log=None):
    """Опрашивает getCode до получения кода или таймаута."""
    timeout = int(
        timeout if timeout is not None
        else current_app.config.get("ACTIVATION_SMS_WAIT_SECONDS", 120)
    )
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            data = spanch_call("getCode", id=order_id, timeout=30)
            code = (data.get("code") or "").strip()
            if code:
                return code
        except SpanchError as error:
            if log:
                log(f"SMS {order_id}: {error}")
        time.sleep(3)
    return ""


def cancel_number(order_id):
    if not order_id:
        return
    try:
        spanch_call("getCancel", id=order_id, timeout=30)
    except Exception:  # noqa: BLE001
        pass


# ============================================================
# UI облачного телефона (ADB)
# ============================================================
def _contains(items, needle):
    return needle.lower() in _blob(items).lower()


def _tap_contains(phone_id, needle, wait=1.5):
    items = _snap(phone_id)
    found = _find(items, contains=needle)
    if not found:
        return False
    # «Weiter» может встречаться внутри обычного текста («... nicht weiter
    # ...»). Берём только точную надпись или кликабельный элемент; если их
    # нет — возвращаем False, чтобы вызывающий код пролистал экран.
    exact = [
        it for it in found
        if (it.get("text") or "").strip().lower() == needle.strip().lower()
    ]
    clickable = [
        it for it in found
        if str(it.get("clickable") or "").strip().lower() == "true"
    ]
    if exact:
        found = exact
    elif clickable:
        found = clickable
    else:
        return False
    _tap(phone_id, found[0], wait=wait)
    return True


def _pass_consent(phone_id, blob, wait=2.5):
    """Проходит экран согласия / выбора Kleinanzeigen Pur. True — нажали кнопку."""
    low = (blob or "").lower()
    if ("wie möchtest du kleinanzeigen nutzen" not in low
            and "alle akzeptieren" not in low
            and "kleinanzeigen pur" not in low
            and "1,99" not in low):
        return False
    labels = [
        "Alle akzeptieren",
        "Weiter mit Kleinanzeigen Pur",
        "Mit Werbung und Tracking",
        "Weiter",
    ]
    is_pur = "kleinanzeigen pur" in low or "1,99" in low or "pro monat" in low
    if is_pur:
        # Пейволл Pur: сначала пробуем явные кнопки отказа, затем «Назад».
        labels += [
            "Nein danke", "Weiter ohne Pur", "Ohne Pur", "Nicht jetzt",
            "Später", "Überspringen", "Schließen", "Abbrechen",
        ]
    for label in labels:
        if _tap_contains(phone_id, label, wait=wait):
            return True
    if is_pur:
        adb(phone_id, "input keyevent 4")
        time.sleep(1.2)
        return True
    return False


def _play_dialog_present(items):
    low = _blob(items).lower()
    return (
        "aktion durchführen mit" in low
        or ("google play-dienste" in low and ("nur diesmal" in low or "immer" in low))
    )


def _pass_play_dialog(phone_id, blob, wait=2.0):
    """Системный диалог «Aktion durchführen mit Google Play-Dienste».

    Появляется поверх Kleinanzeigen (например, при подтверждении номера)
    и блокирует экран. Жмём «Nur diesmal»; если диалог не исчез — «Назад».
    """
    low = (blob or "").lower()
    if ("aktion durchführen mit" not in low
            and not ("google play-dienste" in low
                     and ("nur diesmal" in low or "immer" in low))):
        return False
    if _tap_contains(phone_id, "Nur diesmal", wait=1.8):
        if not _play_dialog_present(_snap(phone_id)):
            return True
    adb(phone_id, "input keyevent 4")
    time.sleep(1.2)
    return True


def _swipe_up(phone_id):
    adb(phone_id, "input swipe 540 1900 540 800 350")
    time.sleep(1.3)


def _first_edit_bounds(phone_id):
    out = adb(
        phone_id,
        # Обязательно удаляем старый дамп: если uiautomator не успел снять
        # экран (анимация/загрузка), нельзя читать прошлый ui.xml — иначе
        # вернётся экран предыдущего аккаунта (например, «Bereits aktiviert»).
        "rm -f /sdcard/ui.xml; uiautomator dump /sdcard/ui.xml >/dev/null 2>&1"
        " && [ -f /sdcard/ui.xml ] && cat /sdcard/ui.xml",
        timeout=45,
    )
    for match in re.finditer(r'<node[^>]*class="android\.widget\.EditText"[^>]*>', out):
        bounds = re.search(r'bounds="(\[\d+,\d+\]\[\d+,\d+\])"', match.group(0))
        if bounds:
            return bounds.group(1)
    return ""


def _tap_bounds(phone_id, bounds, wait=1.2):
    match = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds or "")
    if not match:
        raise ActivationError(f"не разобрать координаты поля: {bounds!r}")
    x1, y1, x2, y2 = (int(v) for v in match.groups())
    adb(phone_id, f"input tap {(x1 + x2) // 2} {(y1 + y2) // 2}")
    time.sleep(wait)


def _open_link(phone_id, url):
    adb(phone_id, f"am force-stop {KA_PACKAGE}")
    time.sleep(1)
    adb(
        phone_id,
        f"am start -a android.intent.action.VIEW -d '{url}' -p {KA_PACKAGE}",
    )
    time.sleep(3)


def _reach_phone_screen(phone_id, url, log):
    """Открывает вторую ссылку и проходит согласие/интро до ввода номера."""
    adb(phone_id, f"am force-stop {KA_PACKAGE}")
    adb(phone_id, f"pm clear {KA_PACKAGE}")
    time.sleep(1)
    _open_link(phone_id, url)
    last_blob = ""
    for _ in range(14):
        items = _snap(phone_id)
        blob = _blob(items).lower()
        last_blob = blob
        if "bereits aktiviert" in blob:
            return "already"
        if "bitte gib deine telefonnummer ein" in blob or "telefonnummer bestätigen" in blob:
            return "phone"
        if "sms verifizierungscode" in blob or "code gesendet an" in blob:
            return "sms"
        if _pass_play_dialog(phone_id, blob, wait=2.0):
            continue
        if _pass_consent(phone_id, blob, wait=2.5):
            continue
        if "bist du" in blob:
            if not _tap_contains(phone_id, "Weiter", wait=2.0):
                _swipe_up(phone_id)
            continue
        time.sleep(2)
    tail = re.sub(r"\s+", " ", last_blob)[:180]
    raise ActivationError(f"не дошли до экрана ввода номера: {tail}")


def _select_country(phone_id, country):
    country = (country or "DE").upper()
    target_name = "Österreich" if country == "AT" else "Deutschland"
    target_code = "+43" if country == "AT" else "+49"

    def _find_country_field(items):
        for item in items:
            hay = (item.get("text") or "") + " " + (item.get("desc") or "")
            if "+49" in hay or "+43" in hay:
                return item
        return None

    # Экран ввода номера появляется с задержкой: заголовок уже виден, а
    # строка страны с флагом и кодом (+49) догружается через 1–3 секунды.
    items = []
    current = None
    for _ in range(10):
        items = _snap(phone_id)
        current = _find_country_field(items)
        if current is not None:
            break
        blob = _blob(items).lower()
        if _pass_play_dialog(phone_id, blob, wait=1.5):
            continue
        if _pass_consent(phone_id, blob, wait=1.8):
            continue
        time.sleep(1.5)
    if current is None:
        raise ActivationError("не нашёл поле выбора страны")
    if target_code in ((current.get("text") or "") + " " + (current.get("desc") or "")):
        return
    _tap(phone_id, current, wait=1.8)
    for _ in range(7):
        items = _snap(phone_id)
        found = _find(items, contains=target_name)
        if found:
            _tap(phone_id, found[0], wait=2.0)
            return
        found = _find(items, contains=target_code)
        if found:
            _tap(phone_id, found[0], wait=2.0)
            return
        _swipe_up(phone_id)
    raise ActivationError(f"не нашёл страну {target_name} в списке")


def _normalize_local_phone(phone, country):
    digits = re.sub(r"\D", "", str(phone or ""))
    prefix = "43" if (country or "DE").upper() == "AT" else "49"
    if digits.startswith(prefix):
        digits = digits[len(prefix):]
    if digits.startswith("0"):
        digits = digits[1:]
    return digits


def _drive_to_sms_screen(phone_id, url, country, local_phone, log, state=None):
    if state is None:
        state = _reach_phone_screen(phone_id, url, log)
    if state == "already":
        return "already"
    if state != "phone":
        raise ActivationError(f"ожидали экран телефона, получили {state}")
    _select_country(phone_id, country)
    time.sleep(0.7)
    bounds = _first_edit_bounds(phone_id)
    if not bounds:
        raise ActivationError("не нашёл поле ввода телефона")
    _tap_bounds(phone_id, bounds, wait=1.0)
    adb(phone_id, f"input text '{local_phone}'")
    adb(phone_id, "input keyevent 4")
    time.sleep(1.2)
    if local_phone not in _blob(_snap(phone_id)):
        # Поле не приняло номер (например, клавиатура ещё не поднялась) — чистим и вводим ещё раз.
        bounds = _first_edit_bounds(phone_id)
        if bounds:
            _tap_bounds(phone_id, bounds, wait=1.0)
            adb(phone_id, "input keyevent 123")
            for _ in range(len(local_phone) + 4):
                adb(phone_id, "input keyevent 67")
            adb(phone_id, f"input text '{local_phone}'")
            adb(phone_id, "input keyevent 4")
            time.sleep(1.5)
    if not _tap_contains(phone_id, "Telefonnummer bestätigen", wait=3.5):
        raise ActivationError("не нашёл кнопку «Telefonnummer bestätigen»")
    retried_confirm = False
    last_blob = ""
    for attempt in range(15):
        items = _snap(phone_id)
        blob = _blob(items)
        low = blob.lower()
        last_blob = blob
        if "sms verifizierungscode" in low or "code gesendet an" in low:
            return "sms"
        if _pass_play_dialog(phone_id, blob, wait=2.0):
            continue
        if "fehler" in low or "ungültig" in low or "gültige" in low:
            raise ActivationError("Kleinanzeigen не принял номер: " + blob[:120])
        if (not retried_confirm and attempt >= 4
                and ("bitte gib deine telefonnummer ein" in low
                     or "telefonnummer bestätigen" in low)):
            # Кнопка не сработала с первого раза — жмём ещё раз.
            _tap_contains(phone_id, "Telefonnummer bestätigen", wait=2.0)
            retried_confirm = True
        time.sleep(2)
    tail = re.sub(r"\s+", " ", last_blob)[:180]
    raise ActivationError(f"не дождались экрана SMS-кода: {tail}")


def _enter_code(phone_id, code):
    bounds = _first_edit_bounds(phone_id)
    if not bounds:
        raise ActivationError("не нашёл поле ввода кода")
    _tap_bounds(phone_id, bounds, wait=1.0)
    adb(phone_id, f"input text '{code}'")
    time.sleep(1.5)
    if code not in _blob(_snap(phone_id)):
        # Поле не приняло код — чистим и вводим ещё раз.
        bounds = _first_edit_bounds(phone_id)
        if bounds:
            _tap_bounds(phone_id, bounds, wait=1.0)
            adb(phone_id, "input keyevent 123")
            for _ in range(len(code) + 4):
                adb(phone_id, "input keyevent 67")
            adb(phone_id, f"input text '{code}'")
    # Ждём, пока приложение примет код: экран ввода SMS-кода должен смениться.
    deadline = time.time() + 12
    while time.time() < deadline:
        time.sleep(1.5)
        low = _blob(_snap(phone_id)).lower()
        if "sms verifizierungscode" not in low and "bitte gib den erhaltenen" not in low:
            return
    time.sleep(2)


def _verify_activated(phone_id, url):
    """Переоткрывает ссылку: приложение должно сказать «Bereits aktiviert».

    Экран грузится несколько секунд (сначала заголовок, потом «Bereits
    aktiviert»), поэтому после запуска опрашиваем его, а не перезапускаем
    приложение на каждом шаге.
    """
    for _ in range(3):
        adb(phone_id, f"am force-stop {KA_PACKAGE}")
        time.sleep(1)
        adb(
            phone_id,
            f"am start -a android.intent.action.VIEW -d '{url}' -p {KA_PACKAGE}",
        )
        time.sleep(3)
        for _ in range(8):
            items = _snap(phone_id)
            blob = _blob(items).lower()
            if "bereits aktiviert" in blob:
                return True
            if _pass_play_dialog(phone_id, blob, wait=2.0):
                time.sleep(1)
                continue
            _pass_consent(phone_id, blob, wait=2)
            time.sleep(2)
    return False


# ============================================================
# Основной сценарий
# ============================================================
def _account_proxy(account):
    proxy = (
        Proxy.query.filter_by(account_id=account.id, status="busy")
        .order_by(Proxy.id.desc()).first()
        or account.proxy_record
    )
    return proxy


def get_static_phone_proxy(phone_id):
    """Постоянный прокси, закреплённый за облачным телефоном."""
    return ActivationPhoneProxy.query.filter_by(phone_id=str(phone_id)).first()


def _phone_exit_ip(phone_id):
    """Фактический exit IP телефона через curl; пусто, если не ответил."""
    try:
        out = adb(phone_id, "curl -s --max-time 12 http://api.ipify.org").strip()
    except Exception:  # noqa: BLE001
        return ""
    match = re.search(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", out)
    return match.group(1) if match else ""


def _duoplus_proxy_for_static(row, log=None):
    """id статичного прокси в DuoPlus; добавляет его один раз и кэширует."""
    log = log or (lambda message: None)
    if row.duoplus_proxy_id:
        return row.duoplus_proxy_id
    protocol = (row.proxy_type or "http").lower()
    if protocol not in ("socks5", "http", "https"):
        protocol = "http"
    added = ka_register._duoplus("/api/v1/proxy/add", {
        "proxy_list": [{
            "protocol": protocol,
            "host": row.host,
            "port": int(row.port),
            "user": row.username or "",
            "password": row.password or "",
            "name": f"activation-{row.phone_id}",
        }],
        "ip_scan_channel": "ipapi",
    })
    success = (added.get("data") or {}).get("success") or []
    if success:
        duoplus_id = str(success[0].get("id") or "")
    else:
        fail = ((added.get("data") or {}).get("fail") or [{}])[0]
        # Прокси могла уже быть в панели DuoPlus (например, после ручной
        # настройки) — ищем её по host/port/user, чтобы не плодить дубли.
        try:
            listing = ka_register._duoplus(
                "/api/v1/proxy/list", {"page": 1, "page_size": 200}
            )
            rows = (listing.get("data") or {}).get("list") or []
            found = next(
                (
                    it for it in rows
                    if it.get("host") == row.host
                    and str(it.get("port")) == str(row.port)
                    and (it.get("user") or "") == (row.username or "")
                ),
                None,
            )
        except Exception:  # noqa: BLE001
            found = None
        if found:
            duoplus_id = str(found.get("id") or "")
        else:
            raise ActivationError(
                f"DuoPlus не принял статичный прокси {row.host}: "
                f"{fail.get('message', '')}"
            )
    if not duoplus_id:
        raise ActivationError("DuoPlus не вернул id статичного прокси")
    row.duoplus_proxy_id = duoplus_id
    db.session.commit()
    log(f"DuoPlus: статичный прокси {row.host} добавлен (запись {duoplus_id})")
    return duoplus_id


def ensure_static_phone_proxy(phone_id, log=None):
    """Ставит телефону его постоянный прокси, только если он ещё не на нём.

    Прокси не меняется между аккаунтами и попытками: телефон один раз
    привязывается к статичному прокси, дальше только проверяем exit IP.
    Возвращает ActivationPhoneProxy или None, если для телефона статичный
    прокси не задан (тогда работает старый сценарий с прокси аккаунта).
    """
    log = log or (lambda message: None)
    row = get_static_phone_proxy(phone_id)
    if row is None:
        return None
    current_ip = ""
    for _ in range(10):
        current_ip = _phone_exit_ip(phone_id)
        if current_ip:
            break
        time.sleep(3)
    if current_ip == row.host:
        log(f"DuoPlus: телефон {phone_id} уже на статичном прокси {row.host}")
        return row

    duoplus_id = _duoplus_proxy_for_static(row, log)
    log(
        f"DuoPlus: ставлю статичный прокси {row.host} → телефон {phone_id} "
        f"(запись {duoplus_id}; сейчас {current_ip or 'нет ответа'})"
    )
    for attempt in range(2):
        try:
            ka_register._duoplus(
                "/api/v1/cloudPhone/update",
                {"images": [{
                    "image_id": phone_id,
                    "proxy": {"id": duoplus_id, "dns": 1},
                }]},
            )
        except Exception as error:  # noqa: BLE001
            if attempt == 1:
                raise ActivationError(
                    f"DuoPlus: не удалось поставить статичный прокси "
                    f"{row.host} на {phone_id}: {error}"
                )
            log(f"DuoPlus: ошибка установки прокси на {phone_id}: {error}")
        deadline = time.time() + (70 if attempt == 0 else 60)
        while time.time() < deadline:
            ip = _phone_exit_ip(phone_id)
            if ip == row.host:
                log(f"DuoPlus: телефон {phone_id} реально выходит со статичного {ip}")
                return row
            time.sleep(4)
        log(
            f"DuoPlus: телефон {phone_id} пока не вышел через {row.host} "
            f"(попытка {attempt + 1})"
        )
    raise ActivationError(
        f"DuoPlus: телефон {phone_id} не вышел через статичный прокси {row.host}"
        + (f" (сейчас {current_ip})" if current_ip else "")
    )


def _apply_activated_to_card(account):
    """Подтверждённый номер — в «Телефон» карточки, стоимость — в бухгалтерию."""
    phone = (account.activation_phone or "").strip()
    if phone:
        account.phone = phone
    if account.activation_phone_cost is not None:
        account.cost_amount = account.activation_phone_cost


def _log(account, action, details, username="DuoPlus"):
    db.session.add(Log(
        user_id=account.created_by,
        username=username,
        action=action,
        target=account.email,
        details=(details or "")[:500],
    ))


def _set_state(account, state, error=None):
    account.activation_state = state
    account.activation_error = ((error or "")[:255]) or None
    account.activation_updated_at = datetime.utcnow()


def mark_activation_failed(account_id, message):
    db.session.rollback()
    account = db.session.get(Account, account_id)
    if account is None:
        return
    _set_state(account, "failed", message or "ошибка активации")
    _log(account, "activation_failed", message or "ошибка активации")
    db.session.commit()


def mark_activation_retry(account_id, message):
    """Временный сбой DuoPlus: вернуть аккаунт в очередь, не снимая его."""
    db.session.rollback()
    account = db.session.get(Account, account_id)
    if account is None:
        return
    if account.has_profile or account.has_cookies:
        _set_state(account, "done")
        account.activation_cooldown_until = None
        db.session.commit()
        return
    _set_state(account, "queued", message or "DuoPlus временно недоступен")
    account.activation_cooldown_until = None
    _log(
        account, "activation_retry",
        f"DuoPlus временно недоступен — повтор позже: {message or ''}",
    )
    db.session.commit()


def activate_account(account_id, phone_id, log=None):
    """Полный цикл активации одного аккаунта на одном облачном телефоне."""
    log = log or (lambda message: None)
    account = db.session.get(Account, account_id)
    if account is None:
        raise ActivationError(f"аккаунт #{account_id} не найден")
    if account.has_profile or account.has_cookies:
        # Пока аккаунт ждал очередь, у него появились куки или профиль —
        # телефон уже не нужен, снимаем с очереди без траты номеров.
        _set_state(account, "done")
        account.activation_cooldown_until = None
        account.activation_attempts = 0
        db.session.commit()
        log(f"Активация #{account.id}: уже есть профиль/куки — снимаю с очереди")
        return {"status": "ok", "account_id": account_id, "skipped": True}
    country = (account.activation_country or "DE").upper()
    account.activation_country = country
    _set_state(account, "running")
    account.activation_cooldown_until = None
    db.session.commit()

    url = second_link.second_link_for_account(account.id)
    if not url:
        raise ActivationError("у аккаунта нет второй ссылки регистрации")

    max_numbers = int(current_app.config.get("ACTIVATION_MAX_NUMBERS", 4))
    wait_seconds = int(current_app.config.get("ACTIVATION_SMS_WAIT_SECONDS", 120))
    cooldown_minutes = int(current_app.config.get("ACTIVATION_COOLDOWN_MINUTES", 70))

    ensure_phone_on(phone_id, log=log)
    static_proxy = ensure_static_phone_proxy(phone_id, log=log)
    if static_proxy is not None:
        # Статичный прокси телефона не меняем: между аккаунтами и попытками
        # только очищаем данные Kleinanzeigen (pm clear в _reach_phone_screen).
        log(
            f"Активация #{account.id}: телефон {phone_id}, "
            f"статичный прокси {static_proxy.host}, {country}"
        )
    else:
        proxy = _account_proxy(account)
        if proxy is None:
            raise ActivationError("у аккаунта нет прокси для телефона")
        switch_phone_proxy(phone_id, proxy, log=log)
        log(f"Активация #{account.id}: телефон {phone_id}, прокси #{proxy.id}, {country}")

    candidates = selected_price_candidates(account, max_numbers=max_numbers)
    if not candidates:
        candidates = price_candidates(country, max_numbers=max_numbers)
    if not candidates:
        raise ActivationError(f"Spanch не вернул цены для {country}")
    attempt_prices = attempt_price_queue(candidates, max_numbers=max_numbers)
    log(f"Активация #{account.id}: цены BOB {candidates}, попыток {len(attempt_prices)}")
    attempts = int(account.activation_attempts or 0)
    if attempts >= len(attempt_prices):
        attempts = 0

    while attempts < len(attempt_prices):
        target_price = attempt_prices[attempts]
        order = None
        code_received = False
        error_text = ""
        try:
            # Сначала доходим до экрана ввода номера и только потом покупаем
            # номер: иначе при ошибке на экране деньги за номер сгорали,
            # а «уже активированный» аккаунт покупал номер зря.
            screen_state = _reach_phone_screen(phone_id, url, log)
            if screen_state == "already":
                account = db.session.get(Account, account_id)
                account.activation_attempts = 0
                account.activation_verified_at = account.activation_verified_at or datetime.utcnow()
                account.activation_cooldown_until = None
                _set_state(account, "verified")
                _apply_activated_to_card(account)
                db.session.commit()
                code_received = True
                log(f"Активация #{account.id}: аккаунт уже активирован")
                _create_profile_after_activation(account_id, log)
                return {
                    "status": "ok", "account_id": account_id,
                    "phone": account.activation_phone or "+" + (account.phone or ""),
                    "price": account.activation_phone_cost, "already": True,
                }
            log(f"Активация #{account.id}: номер #{attempts + 1}, лимит ${target_price:.2f}")
            try:
                order = buy_number(country, target_price)
            except SpanchError as error:
                if _is_spanch_capacity_error(error):
                    # Нет свободных номеров или кончились средства Spanch —
                    # это не ошибка аккаунта: не тратим попытки и не ставим
                    # на 70 мин, а делаем короткую паузу до повторной проверки.
                    pause_minutes = int(current_app.config.get(
                        "ACTIVATION_CAPACITY_PAUSE_MINUTES", 10
                    ))
                    account = db.session.get(Account, account_id)
                    account.activation_state = "cooldown"
                    account.activation_attempts = attempts
                    account.activation_cooldown_until = (
                        datetime.utcnow() + timedelta(minutes=pause_minutes)
                    )
                    account.activation_error = str(error)[:255]
                    account.activation_updated_at = datetime.utcnow()
                    _log(
                        account, "activation_paused",
                        f"пауза {pause_minutes} мин (${target_price:.2f}): {error}",
                    )
                    db.session.commit()
                    log(f"Активация #{account.id}: пауза {pause_minutes} мин ({error})")
                    return {"status": "paused", "account_id": account_id, "error": str(error)}
                raise
            local_phone = _normalize_local_phone(order["phone"], country)
            account = db.session.get(Account, account_id)
            account.activation_country = country
            account.activation_phone = "+" + order["phone"]
            account.activation_phone_cost = order["price"]
            account.activation_attempts = attempts + 1
            account.activation_verified_at = None
            _set_state(account, "running")
            db.session.commit()
            log(
                f"Активация #{account.id}: куплен +{order['phone']} "
                f"за ${order['price']:.2f} (order {order['id']})"
            )

            state = _drive_to_sms_screen(phone_id, url, country, local_phone, log,
                                         state=screen_state)
            if state == "already":
                # Аккаунт уже был активирован ранее.
                account = db.session.get(Account, account_id)
                account.activation_attempts = 0
                account.activation_verified_at = account.activation_verified_at or datetime.utcnow()
                account.activation_cooldown_until = None
                _set_state(account, "verified")
                db.session.commit()
                code_received = True
            else:
                code = wait_for_code(order["id"], timeout=wait_seconds, log=log)
                if not code:
                    error_text = f"SMS не пришла за {wait_seconds} с (${order['price']:.2f})"
                else:
                    code_received = True
                    log(f"Активация #{account.id}: код {code}, ввожу")
                    _enter_code(phone_id, code)
                    if _verify_activated(phone_id, url):
                        account = db.session.get(Account, account_id)
                        account.activation_phone = "+" + order["phone"]
                        account.activation_phone_cost = order["price"]
                        account.activation_verified_at = datetime.utcnow()
                        account.activation_attempts = 0
                        account.activation_cooldown_until = None
                        _set_state(account, "verified")
                        _apply_activated_to_card(account)
                        _log(
                            account, "activation_verified",
                            f"номер +{order['phone']} (${order['price']:.2f}) подтверждён; "
                            f"телефон {phone_id}",
                        )
                        db.session.commit()
                        log(f"Активация #{account.id}: телефон подтверждён")
                        _create_profile_after_activation(account_id, log)
                        return {
                            "status": "ok", "account_id": account_id,
                            "phone": "+" + order["phone"],
                            "price": order["price"],
                        }
                    error_text = "код введён, но аккаунт не подтвердился"
        except Exception as error:  # noqa: BLE001 — пробуем следующий номер
            if is_transient_duoplus_error(error):
                # Сбой самого DuoPlus не тратит номер/попытку — пусть воркер
                # вернёт аккаунт в очередь и повторит после паузы.
                raise
            error_text = str(error)[:255]
            log(f"Активация #{account.id}: попытка {attempts + 1} не удалась: {error_text}")
        finally:
            if order is not None and not (code_received and not error_text):
                cancel_number(order["id"])

        attempts += 1
        account = db.session.get(Account, account_id)
        account.activation_attempts = attempts
        _set_state(account, "running", error_text)
        if error_text:
            _log(account, "activation_attempt_failed", error_text)
        if attempts >= len(attempt_prices):
            account.activation_state = "cooldown"
            account.activation_cooldown_until = (
                datetime.utcnow() + timedelta(minutes=cooldown_minutes)
            )
            account.activation_error = (error_text or "SMS не пришла")[:255]
            account.activation_updated_at = datetime.utcnow()
            _log(
                account, "activation_cooldown",
                f"после {attempts} номеров пауза {cooldown_minutes} мин: {error_text}",
            )
            db.session.commit()
            log(f"Активация #{account.id}: пауза {cooldown_minutes} мин")
            return {"status": "cooldown", "account_id": account_id, "error": error_text}
        db.session.commit()

    return {"status": "cooldown", "account_id": account_id}


def _create_profile_after_activation(account_id, log):
    """Создаёт профиль AdsPower без входа, на прокси аккаунта."""
    account = db.session.get(Account, account_id)
    if account is None:
        return
    if account.adspower_profile_id:
        _set_state(account, "done")
        db.session.commit()
        return
    try:
        profile_id = adspower_profiles.create_for_account(
            account, keep_current_proxy=True
        )
        log(f"Активация #{account.id}: профиль AdsPower {profile_id} создан")
        account = db.session.get(Account, account_id)
        _set_state(account, "done")
        _log(account, "activation_profile_created",
             f"профиль {profile_id} создан автоматически после активации")
        db.session.commit()
    except Exception as error:  # noqa: BLE001
        db.session.rollback()
        account = db.session.get(Account, account_id)
        _set_state(account, "profile_error", str(error))
        _log(account, "activation_profile_error", str(error))
        db.session.commit()
        log(f"Активация #{account_id}: профиль не создан: {error}")
