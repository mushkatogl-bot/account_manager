"""Клиент API bob-sms: покупка номеров и получение кодов.

Все запросы — обычные GET на https://bob-sms.com/api с параметром action.
Ключ берётся из ``BOB_SMS_API_KEY`` (только env, в код не попадает).

Проверено на живом API:
* провайдер ``bob`` покупает номера для kleinanzeigen/DE за 0.43–0.54 $;
* отмена (``getCancel``) проходит сразу, деньги возвращаются за ~15 сек;
* часть провайдеров (dolphin) через API отключена — не используем.
"""
from __future__ import annotations

import logging

import requests
from flask import current_app

log = logging.getLogger(__name__)

BASE = "https://bob-sms.com/api"
TIMEOUT = 40

# Сколько секунд ждать СМС, прежде чем сменить номер.
SMS_WAIT_SECONDS = 90
# Пауза между опросами getCode.
POLL_SECONDS = 4
# Сколько номеров пробуем подряд, прежде чем сдаться.
MAX_ATTEMPTS = 3


class BobError(RuntimeError):
    """Ошибка bob-sms с понятным текстом."""


class BobNotConfigured(BobError):
    """Не задан ключ API."""


def api_key():
    return (current_app.config.get("BOB_SMS_API_KEY") or "").strip()


def configured():
    return bool(api_key())


def _call(**params):
    """Один запрос к bob. Возвращает dict или бросает BobError."""
    key = api_key()
    if not key:
        raise BobNotConfigured(
            "bob-sms не настроен: добавьте BOB_SMS_API_KEY в окружение сервера"
        )

    params["api_key"] = key
    try:
        response = requests.get(BASE, params=params, timeout=TIMEOUT)
    except requests.RequestException as error:
        raise BobError(f"bob-sms недоступен: {error}") from error

    try:
        data = response.json()
    except ValueError as error:
        raise BobError(
            f"bob-sms вернул не JSON (HTTP {response.status_code})"
        ) from error

    if not isinstance(data, dict):
        raise BobError("bob-sms вернул неожиданный ответ")
    return data


def balance():
    """Баланс в долларах (float)."""
    data = _call(action="getBalance")
    if data.get("status") != "success":
        raise BobError(data.get("message") or "не удалось узнать баланс")
    try:
        return float(data.get("message") or 0)
    except (TypeError, ValueError):
        raise BobError("bob-sms вернул странный баланс") from None


def prices(service="kleinanzeigen", country="DE"):
    """Цены по провайдерам: {gateway: [{price, gateway}, ...]}."""
    data = _call(action="getPrices", service=service, country=country)
    if data.get("status") != "success":
        raise BobError(data.get("message") or "не удалось получить цены")
    result = data.get("prices")
    return result if isinstance(result, dict) else {}


def cheapest_offer(service="kleinanzeigen", country="DE", max_price=None):
    """Самое дешёвое предложение среди разрешённых провайдеров.

    Возвращает {"gateway", "route", "price"} или None.
    """
    allowed = current_app.config.get("BOB_ALLOWED_GATEWAYS") or "bob"
    allowed = {g.strip() for g in str(allowed).split(",") if g.strip()}
    limit = max_price if max_price is not None else float(
        current_app.config.get("BOB_MAX_PRICE", 0.6) or 0.6
    )

    offers = []
    for gateway, items in (prices(service, country) or {}).items():
        if allowed and gateway not in allowed:
            continue
        for item in items or []:
            try:
                price = float(item.get("price"))
            except (TypeError, ValueError):
                continue
            if price > limit:
                continue
            offers.append({
                "gateway": gateway,
                "route": item.get("gateway"),
                "price": price,
            })

    if not offers:
        return None
    return min(offers, key=lambda o: o["price"])


def buy_number(service="kleinanzeigen", country="DE", max_price=None):
    """Покупает номер. Возвращает dict: id, phone, price, gateway.

    Пробует самое дешёвое предложение; если провайдер отказал — следующее.
    """
    limit = max_price if max_price is not None else float(
        current_app.config.get("BOB_MAX_PRICE", 0.6) or 0.6
    )

    # Собираем все подходящие предложения от дешёвых к дорогим.
    allowed = current_app.config.get("BOB_ALLOWED_GATEWAYS") or "bob"
    allowed = {g.strip() for g in str(allowed).split(",") if g.strip()}

    offers = []
    for gateway, items in (prices(service, country) or {}).items():
        if allowed and gateway not in allowed:
            continue
        for item in items or []:
            try:
                price = float(item.get("price"))
            except (TypeError, ValueError):
                continue
            if price <= limit:
                offers.append({
                    "gateway": gateway,
                    "route": item.get("gateway"),
                    "price": price,
                })
    offers.sort(key=lambda o: o["price"])

    if not offers:
        raise BobError(
            f"у bob-sms нет номеров {service}/{country} дешевле ${limit:.2f}"
        )

    last_error = ""
    for offer in offers:
        params = {
            "action": "getNumber",
            "service": service,
            "country": country,
            "gateway": offer["gateway"],
            "maxPrice": offer["price"],
        }
        if offer.get("route"):
            params["route"] = offer["route"]

        data = _call(**params)
        if data.get("status") == "success":
            return {
                "id": str(data.get("id") or ""),
                "phone": str(data.get("phone") or ""),
                "price": str(data.get("price") or ""),
                "gateway": offer["gateway"],
            }
        last_error = data.get("message") or "неизвестная ошибка"
        log.warning("bob: %s/%s не продал номер: %s",
                    offer["gateway"], offer.get("route"), last_error)

    raise BobError(f"не удалось купить номер: {last_error}")


def get_code(order_id):
    """Текущее состояние заказа: (статус, код, полный текст).

    статус: received / wait / error
    """
    data = _call(action="getCode", id=order_id)
    if data.get("status") != "success":
        return "error", "", data.get("message") or ""

    message = str(data.get("message") or "")
    if message == "received":
        return "received", str(data.get("code") or ""), str(data.get("full") or "")
    return "wait", "", message


def request_new_code(order_id):
    """Просит прислать ещё одно СМС на тот же номер."""
    data = _call(action="getNewCode", id=order_id)
    return data.get("status") == "success"


def cancel(order_id):
    """Отменяет номер. Деньги возвращаются, если код не пришёл."""
    data = _call(action="getCancel", id=order_id)
    if data.get("status") == "success":
        return True
    log.warning("bob: отмена %s не прошла: %s", order_id, data.get("message"))
    return False


def active_orders():
    data = _call(action="getActiveOrders")
    if data.get("status") != "success":
        return {"sms": [], "rent": [], "email": []}
    return {
        "sms": data.get("sms") or [],
        "rent": data.get("rent") or [],
        "email": data.get("email") or [],
    }