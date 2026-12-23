"""Пул прокси для профилей AdsPower.

Формат строки, как его присылает поставщик (bpproxy):

    http://user:pass@host:port[https://ip.bpproxy.at/r/...]

Дополнительно принимаем:

    host:port:user:pass
    host:port
    socks5://user:pass@host:port

Ссылка в квадратных скобках — статистика сессии у поставщика, храним как
справочную. Одна прокси = один аккаунт: выдаём свободную, после продажи
списываем навсегда (два аккаунта с одного IP — связка).
"""
from __future__ import annotations

import re
from datetime import datetime

from flask import current_app
from sqlalchemy import update

from app import db
from app.models import Proxy

# http://user:pass@host:port[url]  |  socks5://user@host:port  |  ...
# Пароль и логин необязательны (бывает вход по логину без пароля).
_LINE_RE = re.compile(
    r"^(?:(?P<scheme>[a-zA-Z0-9]+)://)?"
    r"(?:(?P<user>[^@\s/:]+)(?::(?P<password>[^@\s/]+))?@)?"
    r"(?P<host>[A-Za-z0-9._-]+):(?P<port>\d{1,5})"
    r"(?:\[(?P<stats>[^\]]*)\])?$"
)

# host:port:user:pass (частый формат «в столбик») и host:port:user.
_COLON_RE = re.compile(
    r"^(?P<host>[A-Za-z0-9._-]+):(?P<port>\d{1,5}):"
    r"(?P<user>[^:\s]+):(?P<password>[^:\s]+)$"
)
_COLON_NOPASS_RE = re.compile(
    r"^(?P<host>[A-Za-z0-9._-]+):(?P<port>\d{1,5}):(?P<user>[^:\s]+)$"
)

ALLOWED_SCHEMES = {"http", "https", "socks4", "socks5"}


def parse_line(line, default_type="http"):
    """Строка -> dict для Proxy или None, если строку не разобрать.

    ``default_type`` — тип для строк без схемы (http или socks5): у SOCKS5-
    прокси в строке часто нет префикса, и без выбора она станет HTTP.
    """
    raw = (line or "").strip()
    if not raw or raw.startswith("#"):
        return None

    fallback = (default_type or "http").strip().lower()
    if fallback not in ALLOWED_SCHEMES:
        fallback = "http"

    scheme = ""
    rest = raw
    if "://" in rest:
        scheme, rest = rest.split("://", 1)
        scheme = scheme.lower()
        if scheme not in ALLOWED_SCHEMES:
            return None
    else:
        scheme = fallback

    stats = ""
    if rest.endswith("]") and "[" in rest:
        rest, stats = rest.rsplit("[", 1)
        stats = stats[:-1].strip()

    match = _LINE_RE.match(scheme + "://" + rest)
    if match:
        data = match.groupdict()
        if data.get("stats"):
            stats = data["stats"].strip()
    else:
        match = _COLON_RE.match(rest) or _COLON_NOPASS_RE.match(rest)
        if not match:
            return None
        data = match.groupdict()

    port = int(data["port"])
    if not 1 <= port <= 65535:
        return None

    return {
        "raw": raw,
        "proxy_type": scheme,
        "host": data["host"],
        "port": str(port),
        "username": data.get("user") or None,
        "password": data.get("password") or None,
        "stats_url": stats or None,
    }


def _exists(engine_data, owner_id=None, purpose="ads"):
    """Дубль — только если совпали хост, порт, логин, пароль и пул.

    У bpproxy все сессии идут на один хост с одним логином и различаются
    паролем (в нём сессия), поэтому пароль обязателен в проверке. Пулы
    AdsPower и регистрации независимы: одна и та же прокси может лежать
    в обоих.
    """
    query = Proxy.query.filter_by(
        host=engine_data["host"],
        port=engine_data["port"],
        username=engine_data["username"],
        password=engine_data["password"],
        purpose=purpose or "ads",
    )
    if owner_id is not None:
        query = query.filter(Proxy.owner_id == owner_id)
    return db.session.query(query.exists()).scalar()


def import_text(text, owner_id=None, default_type="http", purpose="ads"):
    """Разбирает пачку строк и добавляет новые прокси владельцу.

    Возвращает (added, skipped, errors): сколько добавили, сколько уже было,
    список строк, которые не разобрали. ``default_type`` — HTTP или SOCKS5
    для строк без схемы. ``purpose`` — пул: ads (AdsPower) или reg
    (регистрация KA через облачный телефон).
    """
    added = 0
    skipped = 0
    errors = []
    pool = purpose or "ads"

    for line in (text or "").splitlines():
        if not line.strip():
            continue
        data = parse_line(line, default_type=default_type)
        if data is None:
            if not line.strip().startswith("#"):
                errors.append(line.strip()[:120])
            continue
        if _exists(data, owner_id, pool):
            skipped += 1
            continue
        db.session.add(Proxy(owner_id=owner_id, purpose=pool, **data))
        added += 1

    if added:
        db.session.commit()
    return added, skipped, errors


def free_count(owner_id=None, purpose="ads"):
    query = Proxy.query.filter_by(status="free", purpose=purpose or "ads")
    if owner_id is not None:
        query = query.filter(Proxy.owner_id == owner_id)
    return query.count()


def total_count(owner_id=None, purpose="ads"):
    query = Proxy.query.filter_by(purpose=purpose or "ads")
    if owner_id is not None:
        query = query.filter(Proxy.owner_id == owner_id)
    return query.count()


def _proxy_url(proxy):
    auth = ""
    if proxy.username:
        auth = f"{proxy.username}:{proxy.password}@"
    return f"{proxy.proxy_type or 'http'}://{auth}{proxy.host}:{proxy.port}"


def check_proxy(proxy, attempts=2):
    """Проверяет, открывает ли прокси Kleinanzeigen.

    Возвращает (ok, ip, причина). Блокировка IP у Кляза временная, поэтому
    пробуем несколько раз — иногда достаточно «обновить страницу».
    """
    import requests

    mapping = {"http": _proxy_url(proxy), "https": _proxy_url(proxy)}
    headers = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/131.0.0.0 Safari/537.36"),
        "Accept-Language": "de-DE,de;q=0.9",
    }

    ip = ""
    try:
        ip = requests.get(
            "https://api.ipify.org", proxies=mapping, timeout=20
        ).text.strip()[:20]
    except Exception as error:  # noqa: BLE001
        return False, "", f"прокси не отвечает ({type(error).__name__})"

    reason = "неизвестно"
    for _ in range(max(1, attempts)):
        try:
            response = requests.get(
                "https://www.kleinanzeigen.de/",
                proxies=mapping, timeout=35, headers=headers,
            )
            body = response.text
            if "IP-Bereich" in body:
                reason = "IP заблокирован Клязом"
                continue
            if response.status_code == 200 and len(body) > 5000:
                return True, ip, ""
            reason = f"HTTP {response.status_code}"
            break
        except Exception as error:  # noqa: BLE001
            reason = f"ошибка {type(error).__name__}"

    return False, ip, reason


def claim(proxy, account_id, *, commit=False):
    """Атомарно закрепляет прокси за аккаунтом.

    Статус проверяет сама база (``UPDATE ... WHERE status='free'``), а не
    Python-код. Поэтому два параллельных запроса (например, быстрое создание
    нескольких профилей AdsPower) не могут получить одну и ту же прокси:
    второй увидит, что строка уже не ``free``, и возьмёт следующую.

    Возвращает True, если прокси удалось занять именно этому вызову.
    """
    now = datetime.utcnow()
    result = db.session.execute(
        update(Proxy)
        .where(Proxy.id == proxy.id, Proxy.status == "free")
        .values(status="busy", account_id=account_id, assigned_at=now,
                reg_priority=0)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        return False
    # Синхронизируем объект в текущей сессии с тем, что записали в базу.
    # Отложенная прокси одноразовая: заняли — приоритет снимаем.
    proxy.status = "busy"
    proxy.account_id = account_id
    proxy.assigned_at = now
    proxy.reg_priority = 0
    if commit:
        db.session.commit()
    return True


def take_free(account, validate=True, max_tries=None, owner_id=None,
              purpose="ads", http_only=False, allow_reserved=False):
    """Выдаёт аккаунту свободную прокси и помечает её занятой.

    Берёт только из пула владельца аккаунта: у каждого свой. ``purpose`` —
    ``ads`` (обычный пул) или ``reg`` (мобильные прокси регистрации KA).
    Если ``validate`` — берём не первую попавшуюся, а первую, которая
    реально открывает Kleinanzeigen. Неподходящие помечаем ``dead``,
    чтобы больше не выдавались.

    ``http_only`` — брать только HTTP-прокси (для регистрации KA: SOCKS5
    любой точки входа уже приводил к блокировке аккаунта).
    ``allow_reserved`` — разрешить взять прокси из отложенных под следующие
    регистрации (``reg_priority``); по умолчанию они не выдаются.

    Занятие атомарное: параллельный запрос на ту же строку получит отказ и
    возьмёт следующую свободную.

    Возвращает Proxy или None, если подходящих нет.
    """
    limit = max_tries or int(
        current_app.config.get("PROXY_CHECK_TRIES", 8)
    )

    if not current_app.config.get("PROXY_VALIDATE", True):
        validate = False

    if owner_id is None:
        owner_id = account.created_by

    query = Proxy.query.filter_by(
        status="free", owner_id=owner_id, purpose=purpose or "ads"
    )
    if not allow_reserved:
        query = query.filter(Proxy.reg_priority == 0)
    if http_only:
        query = query.filter(Proxy.proxy_type == "http")
    candidates = (
        query.order_by(Proxy.reg_priority.desc(), Proxy.id.asc())
        .limit(limit).all()
    )
    if not candidates:
        return None

    if validate:
        for candidate in candidates:
            ok, ip, reason = check_proxy(candidate)
            if not ok:
                candidate.status = "dead"
                candidate.note = (reason or "не прошла проверку")[:255]
                db.session.commit()
                current_app.logger.warning(
                    "прокси %s (%s) отбракована: %s",
                    candidate.address, ip or "?", reason,
                )
                continue
            candidate.note = (candidate.note or "")[:200]
            if claim(candidate, account.id):
                return candidate
            # Прокси успел забрать параллельный запрос — пробуем следующую.
            current_app.logger.info(
                "прокси %s уже занята параллельным запросом", candidate.address,
            )
        return None

    for candidate in candidates:
        if claim(candidate, account.id):
            return candidate
    return None


def release_for_sale(account):
    """Аккаунт продан: прокси больше не нужна, списываем навсегда."""
    proxy = account.proxy_record
    if proxy is None:
        return None
    proxy.status = "used"
    proxy.account_id = None
    proxy.used_at = datetime.utcnow()
    return proxy


def stats(owner_id=None, purpose="ads"):
    query = db.session.query(Proxy.status, db.func.count(Proxy.id)).filter(
        Proxy.purpose == (purpose or "ads")
    )
    if owner_id is not None:
        query = query.filter(Proxy.owner_id == owner_id)
    rows = query.group_by(Proxy.status)
    return {status: count for status, count in rows}