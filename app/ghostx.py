"""GhostX Proxy API (Mobile Premium DE) — генерация прокси по API.

Ключ хранится только в окружении сервера (``GHOSTX_API_KEY``). Модуль
ничего не пишет в базу: он только генерирует прокси и возвращает данные.
Сохраняет и проверяет их ``app.ka_register.refill_pool_from_api``.
"""
from __future__ import annotations

import time

import requests
from flask import current_app


class GhostXError(RuntimeError):
    """Понятная ошибка GhostX API для показа в интерфейсе."""


def _base():
    return (
        (current_app.config.get("GHOSTX_API_URL") or "https://api.ghostxproxy.com/v1")
        .strip().rstrip("/")
    )


def _key():
    key = (current_app.config.get("GHOSTX_API_KEY") or "").strip()
    if not key:
        raise GhostXError("GHOSTX_API_KEY не задан в окружении сервера")
    return key


def _request(method, path, *, payload=None, timeout=90, retries=2):
    url = _base() + path
    headers = {"Authorization": "Bearer " + _key()}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    last = None
    for attempt in range(max(1, retries + 1)):
        try:
            response = requests.request(
                method, url, headers=headers, json=payload, timeout=timeout
            )
        except requests.RequestException as error:
            last = GhostXError(f"GhostX недоступен: {type(error).__name__}")
            time.sleep(1.5 * (attempt + 1))
            continue
        try:
            data = response.json()
        except ValueError:
            raise GhostXError(f"GhostX вернул не JSON (HTTP {response.status_code})")
        if data.get("ok"):
            return data
        error = data.get("error") or f"HTTP {response.status_code}"
        message = data.get("message") or error
        if error in ("generation_cooldown", "rate_limited", "busy", "purchase_in_progress") and attempt < retries:
            time.sleep(int(data.get("retry_after") or 6) + 1)
            continue
        raise GhostXError(f"GhostX: {message}")
    raise last or GhostXError("GhostX: не удалось выполнить запрос")


def account():
    return _request("GET", "/me", timeout=30)


def traffic():
    return _request("GET", "/traffic", timeout=30)


def generate_mobile_premium_de(quantity=20, *, session="keep", protocol="socks5",
                               os_name=None, country="DE", change_ip=True):
    """Генерирует мобильные премиум-прокси DE без Windows-отпечатка.

    Возвращает список строк в формате
    ``socks5://user:pass@host:port[https://api.ghostxproxy.com/ip/...]``.
    """
    quantity = max(1, min(int(quantity or 20), 100))
    payload = {
        "pool": "mobile_premium",
        "countries": [country or "DE"],
        "session": session or "keep",
        "protocol": protocol or "socks5",
        "format": "url",
        "quantity": quantity,
        "change_ip_in_line": bool(change_ip),
    }
    if os_name:
        payload["os"] = os_name
    data = _request("POST", "/proxies/generate", payload=payload)
    return list(data.get("proxies") or []), data
