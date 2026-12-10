"""Клиент локального API AdsPower (Ads Browser).

Имена профилей в AdsPower совпадают с email аккаунтов. Сайту нужны две
операции:

* ``pull_cookies(email)`` — прочитать cookies профиля и вернуть готовый
  текст для поля ``Account.cookies_text``;
* ``delete_profiles_for_emails(emails)`` — удалить профили после продажи.

Настройки берутся только из окружения (см. config.py):
``ADSPOWER_API_URL``, ``ADSPOWER_API_KEY``, ``ADSPOWER_COOKIE_DOMAIN``.
Ключ никогда не попадает в логи и в ответы сайта.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field

import requests
from flask import current_app

log = logging.getLogger(__name__)

# AdsPower отдаёт профили страницами; 100 — максимум для v2.
PROFILE_PAGE_SIZE = 100
MAX_PROFILE_PAGES = 200          # предохранитель от бесконечного цикла
REQUEST_TIMEOUT = (5, 20)


class AdsPowerError(RuntimeError):
    """Любая ошибка AdsPower, пригодная для показа пользователю."""


class AdsPowerNotConfigured(AdsPowerError):
    """Не задан адрес API."""


class ProfileNotFound(AdsPowerError):
    """Профиль с именем-email не найден."""


@dataclass
class PulledCookies:
    profile_id: str
    profile_name: str
    text: str
    count: int
    total: int
    domains: list[str] = field(default_factory=list)


@dataclass
class DeleteResult:
    """Итог удаления по списку email (email'ы, а не id профилей)."""

    deleted: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    ambiguous: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)


def base_url():
    return (current_app.config.get("ADSPOWER_API_URL") or "").strip().rstrip("/")


def configured():
    """Включена ли интеграция (задан ли адрес API)."""
    return bool(base_url())


def _headers():
    key = (current_app.config.get("ADSPOWER_API_KEY") or "").strip()
    return {"Authorization": f"Bearer {key}"} if key else {}


def _request(method, path, *, params=None, payload=None):
    """Один запрос к AdsPower с понятной ошибкой вместо голого исключения."""
    url = base_url()
    if not url:
        raise AdsPowerNotConfigured(
            "Ads Browser не настроен: задайте ADSPOWER_API_URL в окружении сервера"
        )

    try:
        response = requests.request(
            method,
            url + path,
            params=params,
            json=payload,
            headers=_headers(),
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as error:
        raise AdsPowerError(
            f"Ads Browser недоступен по адресу {url}: {error}. "
            "Проверьте, что приложение запущено и API доступен с сервера."
        ) from error

    if response.status_code >= 400:
        raise AdsPowerError(f"Ads Browser вернул HTTP {response.status_code}")

    try:
        data = response.json()
    except ValueError as error:
        raise AdsPowerError(
            "Ads Browser вернул не JSON — проверьте адрес API в ADSPOWER_API_URL"
        ) from error

    if not isinstance(data, dict) or data.get("code") != 0:
        message = data.get("msg") if isinstance(data, dict) else None
        raise AdsPowerError(f"Ads Browser: {message or 'неизвестная ошибка'}")

    body = data.get("data")
    return body if isinstance(body, dict) else {}


def check_connection():
    """Проверка доступности API (GET /status)."""
    _request("GET", "/status")
    return True


def list_profiles():
    """Все профили AdsPower (постранично)."""
    profiles = []
    for page in range(1, MAX_PROFILE_PAGES + 1):
        data = _request(
            "POST",
            "/api/v2/browser-profile/list",
            payload={"page": page, "limit": PROFILE_PAGE_SIZE},
        )
        chunk = data.get("list") or []
        if not isinstance(chunk, list):
            raise AdsPowerError("Ads Browser вернул неожиданный список профилей")
        profiles.extend(item for item in chunk if isinstance(item, dict))
        if len(chunk) < PROFILE_PAGE_SIZE:
            break
    return profiles


def _profiles_by_name():
    """{имя в нижнем регистре: [профиль, ...]} — имена в AdsPower = email."""
    index = {}
    for profile in list_profiles():
        name = str(profile.get("name") or "").strip().casefold()
        if name:
            index.setdefault(name, []).append(profile)
    return index


def find_profile(email):
    """Профиль, имя которого совпадает с email (без учёта регистра)."""
    name = (email or "").strip()
    if not name:
        raise ProfileNotFound("У аккаунта не заполнен email")

    matches = _profiles_by_name().get(name.casefold(), [])
    if not matches:
        raise ProfileNotFound(f"В Ads Browser нет профиля с именем {name}")
    if len(matches) > 1:
        ids = ", ".join(str(item.get("profile_id") or "?") for item in matches)
        raise AdsPowerError(
            f"В Ads Browser несколько профилей с именем {name} ({ids}) — "
            "оставьте один, иначе непонятно, какой удалять"
        )
    return matches[0]


def pull_cookies(email):
    """Cookies профиля, имя которого равно email.

    Возвращает только cookies домена из ``ADSPOWER_COOKIE_DOMAIN`` (по
    умолчанию kleinanzeigen.de): в профиле могут лежать посторонние сайты,
    покупателю они не нужны.
    """
    profile = find_profile(email)
    profile_id = str(profile.get("profile_id") or "").strip()
    if not profile_id:
        raise AdsPowerError(f"У профиля {email} нет profile_id")

    data = _request(
        "GET",
        "/api/v2/browser-profile/cookies",
        params={"profile_id": profile_id},
    )
    raw = data.get("cookies")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as error:
            raise AdsPowerError(
                "Ads Browser вернул cookies в неизвестном формате"
            ) from error
    if not isinstance(raw, list) or not raw:
        raise AdsPowerError(f"Профиль {email} вернул пустые cookies")

    cookies = [item for item in raw if isinstance(item, dict)]
    domain = (current_app.config.get("ADSPOWER_COOKIE_DOMAIN") or "").strip().lower()
    selected = cookies
    if domain:
        selected = [
            item for item in cookies
            if domain in str(item.get("domain") or "").lower()
        ]
        if not selected:
            raise AdsPowerError(
                f"В профиле {email} нет cookies домена {domain} "
                f"(всего cookies: {len(cookies)}) — аккаунт не залогинен?"
            )

    text = json.dumps(selected, ensure_ascii=False, indent=2)
    domains = sorted({
        str(item.get("domain") or "") for item in selected if item.get("domain")
    })
    return PulledCookies(
        profile_id=profile_id,
        profile_name=str(profile.get("name") or email),
        text=text,
        count=len(selected),
        total=len(cookies),
        domains=domains,
    )


def delete_profiles_for_emails(emails):
    """Удаляет профили, имена которых совпадают с переданными email.

    Список профилей запрашивается один раз на всю пачку. Возвращает
    ``DeleteResult``: удалённые, отсутствующие, неоднозначные и ошибки.
    """
    wanted = []
    for email in emails:
        name = (email or "").strip()
        if name:
            wanted.append(name)

    result = DeleteResult()
    if not wanted:
        return result

    index = _profiles_by_name()
    for email in wanted:
        matches = index.get(email.casefold(), [])
        if not matches:
            result.missing.append(email)
            continue
        if len(matches) > 1:
            result.ambiguous.append(email)
            continue

        profile_id = str(matches[0].get("profile_id") or "").strip()
        if not profile_id:
            result.failed.append((email, "у профиля нет profile_id"))
            continue

        try:
            _request(
                "POST",
                "/api/v1/user/delete",
                payload={"user_ids": [profile_id]},
            )
        except AdsPowerError as error:
            result.failed.append((email, str(error)))
        else:
            result.deleted.append(email)

    return result
