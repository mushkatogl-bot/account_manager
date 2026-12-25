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
    switch_phone_proxy,
    _find,
    _snap,
    _blob,
    _tap,
)
from app.models import Account, Log, Proxy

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
            and "kleinanzeigen pur" not in low):
        return False
    for label in ("Alle akzeptieren", "Weiter mit Kleinanzeigen Pur",
                  "Mit Werbung und Tracking", "Weiter"):
        if _tap_contains(phone_id, label, wait=wait):
            return True
    return False


def _pass_play_dialog(phone_id, blob, wait=2.0):
    """Системный диалог «Aktion durchführen mit Google Play-Dienste».

    Появляется поверх Kleinanzeigen (например, при подтверждении номера)
    и блокирует экран. Жмём «Nur diesmal», иначе закрываем «Назад».
    """
    low = (blob or "").lower()
    if ("aktion durchführen mit" not in low
            and not ("google play-dienste" in low
                     and ("nur diesmal" in low or "immer" in low))):
        return False
    if _tap_contains(phone_id, "Nur diesmal", wait=wait):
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
        "uiautomator dump /sdcard/ui.xml >/dev/null 2>&1; cat /sdcard/ui.xml",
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
    items = _snap(phone_id)
    current = next(
        (it for it in items if "+49" in (it.get("text") or "") or "+43" in (it.get("text") or "")),
        None,
    )
    if current and target_code in (current.get("text") or ""):
        return
    if current is None:
        # Иногда код страны лежит в content-desc.
        current = next(
            (it for it in items if "+49" in (it.get("desc") or "") or "+43" in (it.get("desc") or "")),
            None,
        )
    if current is None:
        raise ActivationError("не нашёл поле выбора страны")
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


def activate_account(account_id, phone_id, log=None):
    """Полный цикл активации одного аккаунта на одном облачном телефоне."""
    log = log or (lambda message: None)
    account = db.session.get(Account, account_id)
    if account is None:
        raise ActivationError(f"аккаунт #{account_id} не найден")
    country = (account.activation_country or "DE").upper()
    account.activation_country = country
    _set_state(account, "running")
    account.activation_cooldown_until = None
    db.session.commit()

    proxy = _account_proxy(account)
    if proxy is None:
        raise ActivationError("у аккаунта нет прокси для телефона")
    url = second_link.second_link_for_account(account.id)
    if not url:
        raise ActivationError("у аккаунта нет второй ссылки регистрации")

    max_numbers = int(current_app.config.get("ACTIVATION_MAX_NUMBERS", 4))
    wait_seconds = int(current_app.config.get("ACTIVATION_SMS_WAIT_SECONDS", 120))
    cooldown_minutes = int(current_app.config.get("ACTIVATION_COOLDOWN_MINUTES", 70))

    ensure_phone_on(phone_id, log=log)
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
