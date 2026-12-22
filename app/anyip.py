"""AnyIP — residential-прокси DE (Telekom AS3320), как в пуле у Макса.

Работает в двух режимах:

* **локальная генерация** — берём существующего proxy-пользователя AnyIP
  (логин/пароль) и подставляем уникальный ``session_*``. Ни API, ни
  дашборд не нужны: сессии выдаются на стороне провайдера;
* **REST API** — тариф, расход трафика, список и создание профилей
  (``ANYIP_API_KEY`` + ``ANYIP_TEAM_ID`` из https://dashboard.anyip.io/account/).

Ключи и пароли хранятся только в окружении сервера, в базу не пишутся.
"""
from __future__ import annotations

import secrets
import string

import requests
from flask import current_app


class AnyIPError(RuntimeError):
    """Понятная ошибка AnyIP для показа в интерфейсе."""


def _cfg(key, default=""):
    value = current_app.config.get(key)
    return (value if value is not None else default)


def _alphabet():
    return string.ascii_lowercase + string.digits


def new_session_tag(length=12):
    """Уникальная метка sticky-сессии (то, что делает IP разным)."""
    return "".join(secrets.choice(_alphabet()) for _ in range(max(6, int(length))))


def credentials():
    """Логин/пароль proxy-пользователя AnyIP и адрес порта."""
    user = str(_cfg("ANYIP_USER")).strip()
    password = str(_cfg("ANYIP_PASSWORD")).strip()
    if not user or not password:
        raise AnyIPError(
            "ANYIP_USER / ANYIP_PASSWORD не заданы в окружении сервера"
        )
    host = str(_cfg("ANYIP_HOST", "portal-ru.anyip.io")).strip() or "portal-ru.anyip.io"
    port = int(str(_cfg("ANYIP_PORT", "1080")).strip() or 1080)
    return user, password, host, port


def build_username(session_tag, *, country="DE", asn=None,
                   session_minutes=None):
    """Собирает «умный» логин AnyIP с нужными флагами.

    ``type_residential`` + ``country_de`` + ``asn_3320`` — только домашние
    сети Deutsche Telekom; ``sessipcollision_strict`` не даёт двум сессиям
    один IP; ``sessasn_strict`` держит оператора при смене IP.
    """
    user, _password, _host, _port = credentials()
    country = (country or "DE").upper()
    asn = str(asn or _cfg("ANYIP_ASN", "3320")).strip()
    minutes = int(
        str(session_minutes or _cfg("ANYIP_SESSION_MINUTES", "10080")).strip()
        or 10080
    )
    minutes = max(1, min(minutes, 10080))
    flags = [
        user,
        "type_residential",
        f"country_{country.lower()}",
    ]
    if asn:
        flags.append(f"asn_{asn}")
    flags += [
        f"sesstime_{minutes}",
        f"session_{session_tag}",
        "sessipcollision_strict",
        "sessasn_strict",
    ]
    return ",".join(flags)


def generate_residential_de(quantity=100, *, protocol="http", country="DE",
                            asn=None, session_minutes=None, port=None):
    """Генерирует локальные sticky-сессии и возвращает строки-URL прокси."""
    quantity = max(1, min(int(quantity or 20), 500))
    _user, password, host, default_port = credentials()
    port = int(port or default_port)
    protocol = (protocol or "http").lower()
    if protocol not in ("http", "https", "socks5"):
        protocol = "http"
    lines = []
    for _ in range(quantity):
        username = build_username(
            new_session_tag(), country=country, asn=asn,
            session_minutes=session_minutes,
        )
        lines.append(f"{protocol}://{username}:{password}@{host}:{port}")
    return lines


# --- REST API dashboard.anyip.io -------------------------------------------

def _api_base():
    return str(
        _cfg("ANYIP_API_URL", "https://dashboard.anyip.io")
    ).strip().rstrip("/")


def _api_key():
    key = str(_cfg("ANYIP_API_KEY")).strip()
    if not key:
        raise AnyIPError(
            "ANYIP_API_KEY не задан — скопируйте ключ из https://dashboard.anyip.io/account/"
        )
    return key


def _team_id():
    team = str(_cfg("ANYIP_TEAM_ID")).strip()
    if not team:
        raise AnyIPError("ANYIP_TEAM_ID не задан (виден в dashboard.anyip.io)")
    return team


def api(method, path, *, payload=None, timeout=60, params=None):
    """Запрос к AnyIP REST API с заголовком ``Api-Key``."""
    url = _api_base() + path
    headers = {"Api-Key": _api_key(), "Accept": "application/json"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    try:
        response = requests.request(
            method, url, headers=headers, json=payload, params=params,
            timeout=timeout,
        )
    except requests.RequestException as error:
        raise AnyIPError(f"AnyIP недоступен: {type(error).__name__}") from error
    if response.status_code >= 400:
        detail = ""
        try:
            data = response.json()
            detail = data.get("detail") or data.get("title") or ""
            violations = data.get("violations") or []
            if violations:
                detail = "; ".join(
                    f"{v.get('propertyPath')}: {v.get('message')}" for v in violations
                )
        except ValueError:
            detail = (response.text or "")[:200]
        raise AnyIPError(f"AnyIP HTTP {response.status_code}: {detail or 'ошибка'}")
    if not (response.text or "").strip():
        return {}
    try:
        return response.json()
    except ValueError:
        raise AnyIPError("AnyIP вернул не JSON")


def me():
    """Профиль владельца ключа (команда, лимиты)."""
    return api("GET", "/api/users/me", timeout=30)


def subscription():
    return api("GET", f"/api/v1/teams/{_team_id()}/subscription", timeout=30)


def usage():
    return api("GET", f"/api/v1/teams/{_team_id()}/usage", timeout=30)


def traffic(after, before):
    return api(
        "GET", f"/api/v1/teams/{_team_id()}/traffic",
        params={"date[after]": after, "date[before]": before}, timeout=60,
    )


def list_proxy_accounts(limit=50):
    return api(
        "GET", f"/api/v1/teams/{_team_id()}/proxy_accounts",
        params={"limit": limit}, timeout=30,
    )


def create_proxy_account(description="account-manager", password=None):
    payload = {"description": description, "enabled": True}
    if password:
        payload["password"] = password
    return api(
        "POST", f"/api/v1/teams/{_team_id()}/proxy_accounts", payload=payload,
    )


def list_proxy_profiles(limit=50):
    return api(
        "GET", f"/api/v1/teams/{_team_id()}/proxy_profiles",
        params={"limit": limit}, timeout=30,
    )


def create_proxy_profile(name, proxy_account_id, *, country="DE", asn=3320,
                         session_minutes=10080, protocol="http",
                         description=""):
    """Создаёт профиль в AnyIP: residential, DE, sticky, strict collision."""
    payload = {
        "name": name,
        "notes": description or name,
        "proxy_type": "residential",
        "auth_method": "usernamePassword",
        "proxy_protocol": protocol,
        "location": {"country_code": (country or "DE").upper(), "asn": int(asn or 0) or None},
        "session": {"type": "sticky", "duration": int(session_minutes or 10080)},
        "advanced_settings": {
            "sess_ip_collision": "strict",
            "sess_asn": "strict",
            "sess_replace": False,
        },
        "proxy_account_id": proxy_account_id,
    }
    return api(
        "POST", f"/api/v1/teams/{_team_id()}/proxy_profiles", payload=payload,
    )
