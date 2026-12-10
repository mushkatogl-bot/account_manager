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

from app import db
from app.models import Proxy

# http://user:pass@host:port[url]  |  socks5://host:port  |  ...
_LINE_RE = re.compile(
    r"^(?:(?P<scheme>[a-zA-Z0-9]+)://)?"
    r"(?:(?P<user>[^@\s/]+):(?P<password>[^@\s/]+)@)?"
    r"(?P<host>[A-Za-z0-9._-]+):(?P<port>\d{1,5})"
    r"(?:\[(?P<stats>[^\]]*)\])?$"
)

# host:port:user:pass (частый формат «в столбик»)
_COLON_RE = re.compile(
    r"^(?P<host>[A-Za-z0-9._-]+):(?P<port>\d{1,5}):"
    r"(?P<user>[^:\s]+):(?P<password>[^:\s]+)$"
)

ALLOWED_SCHEMES = {"http", "https", "socks4", "socks5"}


def parse_line(line):
    """Строка -> dict для Proxy или None, если строку не разобрать."""
    raw = (line or "").strip()
    if not raw or raw.startswith("#"):
        return None

    scheme = ""
    rest = raw
    if "://" in rest:
        scheme, rest = rest.split("://", 1)
        scheme = scheme.lower()
        if scheme not in ALLOWED_SCHEMES:
            return None
    else:
        scheme = "http"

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
        match = _COLON_RE.match(rest)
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


def _exists(engine_data):
    """Дубль — только если совпали хост, порт, логин И пароль.

    У bpproxy все сессии идут на один хост с одним логином и различаются
    паролем (в нём сессия), поэтому пароль обязателен в проверке.
    """
    query = Proxy.query.filter_by(
        host=engine_data["host"],
        port=engine_data["port"],
        username=engine_data["username"],
        password=engine_data["password"],
    )
    return db.session.query(query.exists()).scalar()


def import_text(text):
    """Разбирает пачку строк и добавляет новые прокси.

    Возвращает (added, skipped, errors): сколько добавили, сколько уже было,
    список строк, которые не разобрали.
    """
    added = 0
    skipped = 0
    errors = []

    for line in (text or "").splitlines():
        if not line.strip():
            continue
        data = parse_line(line)
        if data is None:
            if not line.strip().startswith("#"):
                errors.append(line.strip()[:120])
            continue
        if _exists(data):
            skipped += 1
            continue
        db.session.add(Proxy(**data))
        added += 1

    if added:
        db.session.commit()
    return added, skipped, errors


def free_count():
    return Proxy.query.filter_by(status="free").count()


def total_count():
    return Proxy.query.count()


def take_free(account):
    """Выдаёт аккаунту свободную прокси и помечает её занятой.

    Возвращает Proxy или None, если свободных нет.
    """
    proxy = (
        Proxy.query.filter_by(status="free")
        .order_by(Proxy.id.asc())
        .first()
    )
    if proxy is None:
        return None

    proxy.status = "busy"
    proxy.account_id = account.id
    proxy.assigned_at = datetime.utcnow()
    return proxy


def release_for_sale(account):
    """Аккаунт продан: прокси больше не нужна, списываем навсегда."""
    proxy = account.proxy_record
    if proxy is None:
        return None
    proxy.status = "used"
    proxy.account_id = None
    proxy.used_at = datetime.utcnow()
    return proxy


def stats():
    rows = db.session.query(Proxy.status, db.func.count(Proxy.id)).group_by(Proxy.status)
    return {status: count for status, count in rows}