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
import random
import time
from dataclasses import dataclass, field

import requests
from flask import current_app

from app import db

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


def base_url(owner_id=None):
    """Адрес AdsPower. У пользователя может быть свой (другой ПК).

    Приоритет: личный адрес пользователя → общий из env.
    Если пользователю Ads выключен — адреса нет вообще, интеграция молчит.
    """
    if owner_id is not None:
        from app.models import User

        user = db.session.get(User, owner_id) if owner_id else None
        if user is not None and not user.ads_available:
            return ""
        personal = (getattr(user, "adspower_api_url", "") or "").strip()
        if personal:
            return personal.rstrip("/")

    return (current_app.config.get("ADSPOWER_API_URL") or "").strip().rstrip("/")


def configured(owner_id=None):
    """Включена ли интеграция для этого владельца."""
    return bool(base_url(owner_id))


def _headers(owner_id=None):
    key = ""
    if owner_id is not None:
        from app.models import User

        user = db.session.get(User, owner_id) if owner_id else None
        key = (getattr(user, "adspower_api_key", "") or "").strip()
    if not key:
        key = (current_app.config.get("ADSPOWER_API_KEY") or "").strip()
    return {"Authorization": f"Bearer {key}"} if key else {}


def _request(method, path, *, params=None, payload=None, owner_id=None, attempts=3):
    """Запрос к AdsPower с понятной ошибкой вместо голого исключения.

    AdsPower отвечает «Too many request per second», если два запроса
    пришли подряд (например, карточка только что тянула список профилей).
    Это не поломка: делаем паузу и повторяем.
    """
    url = base_url(owner_id)
    if not url:
        raise AdsPowerNotConfigured(
            "Ads Browser не настроен: задайте ADSPOWER_API_URL в окружении сервера"
        )

    attempt = 0
    while True:
        try:
            response = requests.request(
                method,
                url + path,
                params=params,
                json=payload,
                headers=_headers(owner_id),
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
            text = str(message or "неизвестная ошибка")
            low = text.lower()
            if ("too many request" in low or "too many requests" in low) \
                    and attempt + 1 < attempts:
                attempt += 1
                time.sleep(1.2 * attempt)
                continue
            raise AdsPowerError(f"Ads Browser: {text}")

        body = data.get("data")
        return body if isinstance(body, dict) else {}


def check_connection(owner_id=None):
    """Проверка доступности API (GET /status)."""
    _request("GET", "/status", owner_id=owner_id)
    return True


def list_profiles(owner_id=None):
    """Все профили AdsPower (постранично)."""
    profiles = []
    for page in range(1, MAX_PROFILE_PAGES + 1):
        data = _request(
            "POST",
            "/api/v2/browser-profile/list",
            payload={"page": page, "limit": PROFILE_PAGE_SIZE},
            owner_id=owner_id,
        )
        chunk = data.get("list") or []
        if not isinstance(chunk, list):
            raise AdsPowerError("Ads Browser вернул неожиданный список профилей")
        profiles.extend(item for item in chunk if isinstance(item, dict))
        if len(chunk) < PROFILE_PAGE_SIZE:
            break
    return profiles


def _profiles_by_name(owner_id=None):
    """{имя в нижнем регистре: [профиль, ...]} — имена в AdsPower = email."""
    index = {}
    for profile in list_profiles(owner_id):
        name = str(profile.get("name") or "").strip().casefold()
        if name:
            index.setdefault(name, []).append(profile)
    return index


def find_profile(email, owner_id=None):
    """Профиль, имя которого совпадает с email (без учёта регистра)."""
    name = (email or "").strip()
    if not name:
        raise ProfileNotFound("У аккаунта не заполнен email")

    matches = _profiles_by_name(owner_id).get(name.casefold(), [])
    if not matches:
        raise ProfileNotFound(f"В Ads Browser нет профиля с именем {name}")
    if len(matches) > 1:
        ids = ", ".join(str(item.get("profile_id") or "?") for item in matches)
        raise AdsPowerError(
            f"В Ads Browser несколько профилей с именем {name} ({ids}) — "
            "оставьте один, иначе непонятно, какой удалять"
        )
    return matches[0]


def pull_cookies(email, owner_id=None, profile_id=None):
    """Cookies профиля: по текущему profile_id, иначе по имени-email.

    Возвращает только cookies домена из ``ADSPOWER_COOKIE_DOMAIN`` (по
    умолчанию kleinanzeigen.de): в профиле могут лежать посторонние сайты,
    покупателю они не нужны.

    Если сохранённый profile_id уже удалён (профиль пересоздали вручную),
    ищем актуальный профиль по имени — так на сайт попадают куки из того
    профиля, который сейчас в AdsPower.
    """
    pid = str(profile_id or "").strip()
    profile = None

    if pid:
        try:
            cookies = cookies_of(pid, owner_id)
        except AdsPowerError:
            cookies = []
        if not cookies:
            profile = find_profile(email, owner_id)
            found = str(profile.get("profile_id") or "").strip()
            if found and found != pid:
                pid = found
                cookies = cookies_of(pid, owner_id)
    else:
        profile = find_profile(email, owner_id)
        pid = str(profile.get("profile_id") or "").strip()
        if not pid:
            raise AdsPowerError(f"У профиля {email} нет profile_id")
        cookies = cookies_of(pid, owner_id)

    if not pid:
        raise AdsPowerError(f"У профиля {email} нет profile_id")
    if not cookies:
        raise AdsPowerError(f"Профиль {email} вернул пустые cookies")

    selected = filter_by_domain(cookies)
    domain = (current_app.config.get("ADSPOWER_COOKIE_DOMAIN") or "").strip().lower()
    if domain and not selected:
        raise AdsPowerError(
            f"В профиле {email} нет cookies домена {domain} "
            f"(всего cookies: {len(cookies)}) — аккаунт не залогинен?"
        )

    text = json.dumps(selected, ensure_ascii=False, indent=2)
    domains = sorted({
        str(item.get("domain") or "") for item in selected if item.get("domain")
    })
    return PulledCookies(
        profile_id=pid,
        profile_name=str((profile or {}).get("name") or email),
        text=text,
        count=len(selected),
        total=len(cookies),
        domains=domains,
    )


def delete_profiles_for_emails(emails, owner_id=None):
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

    index = _profiles_by_name(owner_id)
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
                owner_id=owner_id,
            )
        except AdsPowerError as error:
            result.failed.append((email, str(error)))
        else:
            result.deleted.append(email)

    return result


# ============================================================
# СОЗДАНИЕ, СНАПШОТ И УДАЛЕНИЕ ОДНОГО ПРОФИЛЯ
# ============================================================
DEFAULT_PLATFORM = "kleinanzeigen.de"


def group_id_by_name(name, owner_id=None):
    """id группы по имени. None — если такой группы нет."""
    wanted = (name or "").strip()
    if not wanted:
        return None
    try:
        data = _request(
            "GET",
            "/api/v1/group/list",
            params={"group_name": wanted, "page": 1, "page_size": 200},
            owner_id=owner_id,
        )
    except AdsPowerError:
        return None
    for item in data.get("list") or []:
        if str(item.get("group_name") or "").strip().casefold() == wanted.casefold():
            return str(item.get("group_id") or "")
    return None


def create_group(name, owner_id=None):
    """Создаёт группу в AdsPower. Возвращает её id или None."""
    wanted = (name or "").strip()
    if not wanted:
        return None
    try:
        data = _request(
            "POST",
            "/api/v1/group/create",
            payload={"group_name": wanted},
            owner_id=owner_id,
        )
    except AdsPowerError:
        return None
    gid = str(data.get("group_id") or "").strip()
    if gid:
        return gid
    # Некоторые версии не возвращают id сразу — перечитываем список.
    return group_id_by_name(wanted, owner_id)


def group_exists(group_id, owner_id=None):
    """Есть ли группа с таким id в AdsPower (её могли удалить)."""
    gid = str(group_id or "").strip()
    if not gid:
        return False
    try:
        data = _request(
            "GET",
            "/api/v1/group/list",
            params={"page": 1, "page_size": 200},
            owner_id=owner_id,
        )
    except AdsPowerError:
        return False
    return any(
        str(item.get("group_id") or "").strip() == gid
        for item in data.get("list") or []
    )


def build_fingerprint():
    """Новый отпечаток: Берлин, немецкий язык, WebRTC выключен.

    Крупные параметры случайны, чтобы профили не были похожи друг на друга,
    а «шумные» поля (canvas, WebGL, аудио, ClientRects) AdsPower солит
    заново для каждого профиля.
    """
    return {
        "automatic_timezone": "0",
        "timezone": "Europe/Berlin",
        "language_switch": "0",
        "language": ["de-DE", "de"],
        "page_language_switch": "0",
        "page_language": "de-DE",
        # WebRTC выключен всегда: иначе сайт видит домашний IP.
        "webrtc": "disabled",
        "location": "ask",
        "location_switch": "1",
        "random_ua": {
            "ua_browser": ["chrome"],
            "ua_system_version": ["Windows 10", "Windows 11"],
        },
        "screen_resolution": "random",
        "fonts": ["all"],
        "canvas": "1",
        "webgl_image": "1",
        "webgl": "3",
        "audio": "1",
        "do_not_track": "default",
        "flash": "block",
        "scan_port_type": "1",
        "media_devices": "1",
        "client_rects": "1",
        "device_name_switch": "1",
        "speech_switch": "1",
        "hardware_concurrency": random.choice(["4", "6", "8", "16"]),
        "device_memory": random.choice(["4", "8"]),
        "mac_address_config": {"model": "1", "address": ""},
        "browser_kernel_config": {"version": "ua_auto", "type": "chrome"},
    }


def profile_by_id(profile_id, owner_id=None):
    """Карточка профиля из AdsPower (или None)."""
    pid = str(profile_id or "").strip()
    if not pid:
        return None
    data = _request(
        "POST",
        "/api/v2/browser-profile/list",
        payload={"profile_id": [pid], "page": 1, "limit": 100},
        owner_id=owner_id,
    )
    for item in data.get("list") or []:
        if str(item.get("profile_id") or "") == pid:
            return item
    return None


def stop_profile(profile_id, owner_id=None):
    """Останавливает запущенный профиль, чтобы куки и удаление применились."""
    pid = str(profile_id or "").strip()
    if not pid:
        return True
    try:
        _request(
            "POST", "/api/v2/browser-profile/stop",
            payload={"profile_id": pid}, owner_id=owner_id,
        )
    except AdsPowerError:
        # Профиль мог быть уже закрыт — это не ошибка для вызывающего.
        return False
    return True


def cookies_of(profile_id, owner_id=None):
    """Все cookies профиля (список dict)."""
    data = _request(
        "GET",
        "/api/v2/browser-profile/cookies",
        params={"profile_id": profile_id},
        owner_id=owner_id,
    )
    raw = data.get("cookies")
    if raw in (None, ""):
        # У нового/ни разу не открытого профиля AdsPower отдаёт пустую строку.
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as error:
            raise AdsPowerError(
                "Ads Browser вернул cookies в неизвестном формате"
            ) from error
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def filter_by_domain(cookies):
    """Оставляет cookies домена из ADSPOWER_COOKIE_DOMAIN (по умолчанию KA)."""
    domain = (current_app.config.get("ADSPOWER_COOKIE_DOMAIN") or "").strip().lower()
    if not domain:
        return list(cookies)
    return [
        item for item in cookies
        if domain in str(item.get("domain") or "").lower()
    ]


def create_profile(
    *,
    name,
    proxy_config,
    username,
    password,
    fingerprint=None,
    cookies=None,
    group_id=None,
    platform=DEFAULT_PLATFORM,
    fakey="",
    remark="",
    tabs=None,
    owner_id=None,
):
    """Создаёт профиль. Возвращает profile_id.

    ``tabs`` — стартовые вкладки браузера (в AdsPower это ``openfb_urls``):
    например, вторая ссылка регистрации Kleinanzeigen.
    """
    profile_name = (name or "").strip()
    if not profile_name:
        raise AdsPowerError("У аккаунта не заполнен email")
    if not proxy_config:
        raise AdsPowerError("Не выбрана прокси — пул пуст?")

    payload = {
        "name": profile_name,
        "platform": platform,
        "username": username or "",
        "password": password or "",
        "fakey": fakey or "",
        "remark": (remark or "")[:500],
        "user_proxy_config": proxy_config,
        "fingerprint_config": fingerprint or build_fingerprint(),
        "ignore_cookie_error": "1",
    }
    # Без группы профиль создаётся в общей; «0» AdsPower принимает за
    # удалённую группу и отвечает «группа удалена».
    if group_id:
        payload["group_id"] = str(group_id)
    if cookies:
        payload["cookie"] = (
            cookies if isinstance(cookies, str)
            else json.dumps(cookies, ensure_ascii=False)
        )
    startup_tabs = [str(url).strip() for url in (tabs or []) if str(url or "").strip()]
    if startup_tabs:
        payload["tabs"] = startup_tabs[:5]

    data = _request(
        "POST", "/api/v2/browser-profile/create",
        payload=payload, owner_id=owner_id,
    )
    profile_id = str(data.get("profile_id") or "").strip()
    if not profile_id:
        raise AdsPowerError("Ads Browser не вернул id созданного профиля")
    return profile_id


def update_profile_proxy(profile_id, proxy_config, owner_id=None):
    """Меняет прокси у существующего профиля.

    AdsPower умеет обновлять профиль на месте, без пересоздания:
    ``POST /api/v2/browser-profile/update``. Куки и отпечаток при этом
    остаются прежними — меняется только прокси.
    """
    pid = str(profile_id or "").strip()
    if not pid:
        raise AdsPowerError("У аккаунта нет профиля Ads Browser")
    if not proxy_config:
        raise AdsPowerError("Не передана прокси")

    _request(
        "POST", "/api/v2/browser-profile/update",
        payload={
            "profile_id": pid,
            "user_proxy_config": proxy_config,
        },
        owner_id=owner_id,
    )
    return True


def delete_profile(profile_id, owner_id=None):
    """Удаляет один профиль. v2, при отказе — старый v1."""
    pid = str(profile_id or "").strip()
    if not pid:
        return True
    try:
        _request(
            "POST", "/api/v2/browser-profile/delete",
            payload={"profile_id": [pid]}, owner_id=owner_id,
        )
        return True
    except AdsPowerError:
        _request(
            "POST", "/api/v1/user/delete",
            payload={"user_ids": [pid]}, owner_id=owner_id,
        )
        return True
