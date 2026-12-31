"""Автоматическая регистрация Kleinanzeigen через облачный телефон DuoPlus.

Один аккаунт = одна свободная прокси владельца (проверяем exit IP, PLZ и
доступность Kleinanzeigen), один телефон DuoPlus (прокси меняется через API),
регистрация в приложении Kleinanzeigen через ADB-команды DuoPlus, ожидание
письма «Aktiviere dein Konto…» по IMAP и сохранение аккаунта на сайте.

Если письмо пришло — аккаунт сразу сохраняется за владельцем с ником,
паролем, прокси регистрации (к ней же привязывается AdsPower-профиль),
PLZ и пометкой «ссылка создана автоматически».
"""
from __future__ import annotations

import imaplib
import json
import random
import re
import secrets
import string
import threading
import time
from datetime import datetime
from urllib.parse import quote

import requests
from flask import current_app
from sqlalchemy import func

from app import db, mailbox, proxies
from app.models import (
    Account,
    AccountEmailCharge,
    Log,
    MailMessage,
    Proxy,
    StatusHistory,
    User,
)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Команда для телефона: uiautomator dump + сжатый вывод только текстовых
# узлов (bounds|text|desc|class|resource-id|checked|clickable). Ответ
# помещается в лимит 10 000 символов одного вызова DuoPlus.
UI_SNAP_CMD = """rm -f /sdcard/ui.xml; uiautomator dump --compressed /sdcard/ui.xml >/dev/null 2>&1 && [ -f /sdcard/ui.xml ] && sed 's/></>\\n</g' /sdcard/ui.xml | awk -F'"' '{t="";d="";b="";c="";cl="";k="";r=""; for(i=1;i<NF;i++){ if($i==" text=") t=$(i+1); else if($i==" content-desc=") d=$(i+1); else if($i==" bounds=") b=$(i+1); else if($i==" class=") c=$(i+1); else if($i==" clickable=") cl=$(i+1); else if($i==" checked=") k=$(i+1); else if($i==" resource-id=") r=$(i+1); } if(t!="" || d!="") printf "%s|%s|%s|%s|%s|%s|%s\\n", b,t,d,c,r,k,cl }'"""


class KaRegisterError(RuntimeError):
    """Понятная ошибка регистрации."""


class NoProxyError(KaRegisterError):
    """В пуле регистрации нет подходящих свободных прокси."""


def _log_default(message):
    print(message, flush=True)


# ============================================================
# DuoPlus API
# ============================================================
def is_transient_duoplus_error(error):
    """Временный сбой DuoPlus (EdgeOne 522, таймаут, обрыв) — не ошибка аккаунта."""
    text = str(error or "")
    if "DuoPlus" not in text:
        return False
    if re.search(r"HTTP\s+(?:429|5\d\d)\b", text):
        return True
    low = text.lower()
    return any(marker in low for marker in (
        "timeout", "timed out", "connection", "temporarily unavailable",
        "expecting value",
    ))


def _duoplus(path, payload=None, *, timeout=45, ok_codes=(200,), retries=3):
    base = (current_app.config.get("DUOPLUS_API_URL") or "https://openapi.duoplus.cn").rstrip("/")
    key = (current_app.config.get("DUOPLUS_API_KEY") or "").strip()
    if not key:
        raise KaRegisterError("DUOPLUS_API_KEY не задан в окружении")
    url = base + path
    attempts = max(1, int(retries))
    last_error = None
    for attempt in range(attempts):
        try:
            response = requests.post(
                url,
                headers={"DuoPlus-API-Key": key, "Content-Type": "application/json"},
                json=payload or {},
                timeout=timeout,
            )
        except requests.RequestException as error:
            last_error = KaRegisterError(
                f"DuoPlus {path}: {type(error).__name__}: {error}"
            )
            if attempt < attempts - 1:
                time.sleep(2 * (attempt + 1))
                continue
            raise last_error from error
        try:
            data = response.json()
        except ValueError as error:
            last_error = KaRegisterError(f"DuoPlus {path}: HTTP {response.status_code}")
            if (response.status_code >= 500 or response.status_code == 429) and attempt < attempts - 1:
                time.sleep(2 * (attempt + 1))
                continue
            raise last_error from error
        if data.get("code") not in ok_codes:
            code = str(data.get("code") or "")
            last_error = KaRegisterError(
                f"DuoPlus {path}: {data.get('message') or data.get('code')}"
            )
            if code in ("429", "500", "502", "503", "504", "522") and attempt < attempts - 1:
                time.sleep(2 * (attempt + 1))
                continue
            raise last_error
        return data
    raise last_error or KaRegisterError(f"DuoPlus {path}: неизвестная ошибка")


def phone_status(phone_id):
    data = _duoplus("/api/v1/cloudPhone/status", {"image_ids": [phone_id]})
    items = (data.get("data") or {}).get("list") or []
    return items[0].get("status") if items else None


def ensure_phone_on(phone_id, log=_log_default, timeout=420):
    status = phone_status(phone_id)
    if status == 1:
        return 0.0
    log(f"DuoPlus {phone_id}: статус {status}, включаю…")
    started = time.time()
    _duoplus("/api/v1/cloudPhone/powerOn", {"image_ids": [phone_id]})
    last_power_on = started
    while time.time() - started < timeout:
        time.sleep(5)
        status = phone_status(phone_id)
        if status == 1:
            return time.time() - started
        # Бывает, что powerOn прилетает в момент выключения (статус 11) и
        # телефон остаётся выключенным (статус 2) — пробуем включить ещё раз.
        if status in (0, 2, 11) and time.time() - last_power_on >= 20:
            log(f"DuoPlus {phone_id}: статус {status}, пробую включить ещё раз…")
            _duoplus("/api/v1/cloudPhone/powerOn", {"image_ids": [phone_id]})
            last_power_on = time.time()
    raise KaRegisterError(f"DuoPlus {phone_id} не включился за {timeout} с")


def power_off_phone(phone_id, log=_log_default):
    try:
        _duoplus("/api/v1/cloudPhone/powerOff", {"image_ids": [phone_id]}, retries=1)
        log(f"DuoPlus {phone_id}: выключаю (экономия оплаты)")
    except Exception as error:  # noqa: BLE001
        log(f"DuoPlus {phone_id}: не выключился ({error})")


def adb(phone_id, command, timeout=45):
    data = _duoplus(
        "/api/v1/cloudPhone/command",
        {"image_id": phone_id, "command": command},
        timeout=timeout,
    )
    return ((data.get("data") or {}).get("content") or "")


def _snap(phone_id):
    content = adb(phone_id, UI_SNAP_CMD)
    items = []
    for line in content.splitlines():
        parts = line.split("|")
        if len(parts) < 7:
            continue
        b, t, d, c, r, k, cl = parts[:7]
        items.append({
            "bounds": b, "text": t, "desc": d, "cls": c,
            "rid": r, "checked": k, "clickable": cl,
        })
    return items


def _find(items, text=None, contains=None):
    out = []
    for item in items:
        if text is not None and item["text"] != text:
            continue
        if contains is not None and contains.lower() not in (item["text"] + " " + item["desc"]).lower():
            continue
        out.append(item)
    return out


def _blob(items):
    return "\n".join(item["text"] + "\n" + item["desc"] for item in items)


def _tap(phone_id, item, wait=1.5):
    match = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", item.get("bounds") or "")
    if not match:
        raise KaRegisterError(f"не разобрать координаты кнопки {item!r}")
    x1, y1, x2, y2 = (int(v) for v in match.groups())
    x, y = (x1 + x2) // 2, (y1 + y2) // 2
    adb(phone_id, f"input tap {x} {y}")
    time.sleep(wait)
    return x, y


def _wait_snap(phone_id, needles, tries=12, delay=1.5):
    if isinstance(needles, str):
        needles = [needles]
    items = []
    for _ in range(tries):
        items = _snap(phone_id)
        blob = _blob(items).lower()
        if any(needle.lower() in blob for needle in needles):
            return items
        time.sleep(delay)
    return items


# ============================================================
# Прокси: проверка и привязка к телефону
# ============================================================
def _requests_proxy_url(proxy):
    scheme = (proxy.proxy_type or "http").lower()
    if scheme.startswith("socks"):
        scheme = "socks5h"
    auth = ""
    if proxy.username:
        auth = f"{quote(proxy.username, safe=',')}:{quote(proxy.password or '', safe=',')}@"
    return f"{scheme}://{auth}{proxy.host}:{proxy.port}"


def geo_ip(ip):
    """Страна/город/PLZ по IPv4 (ip-api.com, без прокси)."""
    try:
        response = requests.get(
            f"http://ip-api.com/json/{ip}",
            params={"fields": "status,countryCode,regionName,city,zip,query,isp"},
            timeout=20,
            headers={"User-Agent": UA},
        )
        data = response.json()
        if data.get("status") == "success":
            return data
    except Exception:  # noqa: BLE001
        pass
    return {}


def check_proxy_for_registration(proxy):
    """Проверяет прокси: страна DE, IP, PLZ, доступность Kleinanzeigen.

    Возвращает (geo, reason): geo — dict (ip, plz, city) или None.
    """
    mapping = {"http": _requests_proxy_url(proxy), "https": _requests_proxy_url(proxy)}
    try:
        response = requests.get(
            "http://ip-api.com/json/",
            params={"fields": "status,countryCode,regionName,city,zip,query,isp"},
            proxies=mapping, timeout=35, headers={"User-Agent": UA},
        )
        geo = response.json()
    except Exception as error:  # noqa: BLE001
        return None, f"прокси не отвечает ({type(error).__name__})"
    if geo.get("status") != "success":
        return None, "гео-сервис не ответил через прокси"
    if (geo.get("countryCode") or "").upper() != "DE":
        return None, f"страна {geo.get('countryCode') or '?'} (нужна DE)"
    try:
        page = requests.get(
            "https://www.kleinanzeigen.de/",
            proxies=mapping, timeout=45,
            headers={"User-Agent": UA, "Accept-Language": "de-DE,de;q=0.9"},
        )
    except Exception as error:  # noqa: BLE001
        return None, f"Kleinanzeigen не открылся ({type(error).__name__})"
    if page.status_code != 200 or len(page.text) < 5000:
        return None, f"Kleinanzeigen HTTP {page.status_code}"
    if "IP-Bereich" in page.text:
        return None, "IP заблокирован Kleinanzeigen"
    return {
        "ip": geo.get("query") or "",
        "plz": geo.get("zip") or "",
        "city": geo.get("city") or "",
        "region": geo.get("regionName") or "",
        "isp": geo.get("isp") or "",
    }, ""


def choose_free_proxy(owner_id, log=_log_default, purpose="reg"):
    """Берёт первую свободную прокси владельца из пула регистрации."""
    candidates = (
        Proxy.query.filter_by(owner_id=owner_id, status="free", purpose=purpose or "reg")
        .order_by(Proxy.id.asc())
        .all()
    )
    for proxy in candidates:
        geo, reason = check_proxy_for_registration(proxy)
        if geo is None:
            proxy.status = "dead"
            proxy.note = (reason or "не прошла проверку для KA")[:255]
            db.session.commit()
            log(f"прокси #{proxy.id} {proxy.address} отбракована: {reason}")
            continue
        log(
            f"прокси #{proxy.id} {proxy.address} ок: {geo['ip']} "
            f"{geo['city']} PLZ {geo['plz'] or '—'}"
        )
        return proxy, geo
    return None, None


def get_static_phone_proxy(phone_id):
    """Постоянный прокси телефона (ActivationPhoneProxy) или None."""
    from app import activation  # локальный импорт: activation импортирует ka_register

    return activation.get_static_phone_proxy(phone_id)


def ensure_static_phone_proxy(phone_id, log=_log_default):
    """Ставит телефону его постоянный прокси (если он ещё не на нём)."""
    from app import activation

    return activation.ensure_static_phone_proxy(phone_id, log=log)


def _static_proxy_geo(row, log=_log_default):
    """Гео (IP, PLZ, город) постоянного прокси телефона для сохранения в аккаунт."""
    data = geo_ip(row.host)
    country = (data.get("countryCode") or "").upper()
    if country != "DE":
        raise KaRegisterError(
            f"статичный прокси {row.address}: страна {country or '?'} (нужна DE)"
        )
    geo = {
        "ip": row.host,
        "plz": data.get("zip") or "",
        "city": data.get("city") or "",
        "region": data.get("regionName") or "",
        "isp": data.get("isp") or "",
    }
    log(f"статичный прокси {row.address}: {geo['ip']} {geo['city']} PLZ {geo['plz'] or '—'}")
    return geo


def _proxy_row_from_static(static_row, owner_id):
    """Отдельная строка Proxy аккаунта для статичного прокси телефона.

    Сам статичный прокси закреплён за телефоном (ActivationPhoneProxy) и
    переиспользуется разными аккаунтами. Аккаунту нужна своя запись Proxy,
    чтобы карточка аккаунта и AdsPower видели прокси регистрации.
    """
    return Proxy(
        owner_id=owner_id,
        raw=None,
        proxy_type=(static_row.proxy_type or "http").lower(),
        host=static_row.host,
        port=str(static_row.port),
        username=static_row.username or None,
        password=static_row.password or None,
        country="DE",
        purpose="reg",
        status="free",
    )


def switch_phone_proxy(phone_id, proxy, log=_log_default):
    """Добавляет прокси в DuoPlus и ставит её облачному телефону."""
    protocol = (proxy.proxy_type or "socks5").lower()
    if protocol not in ("socks5", "http", "https"):
        protocol = "socks5"
    added = _duoplus("/api/v1/proxy/add", {
        "proxy_list": [{
            "protocol": protocol,
            "host": proxy.host,
            "port": int(proxy.port),
            "user": proxy.username or "",
            "password": proxy.password or "",
            "name": f"ka-{proxy.id}",
        }],
        "ip_scan_channel": "ipapi",
    })
    success = ((added.get("data") or {}).get("success") or [])
    if not success:
        fail = ((added.get("data") or {}).get("fail") or [{}])
        raise KaRegisterError(f"DuoPlus не принял прокси: {fail[0].get('message', '')}")
    duoplus_proxy_id = success[0].get("id")
    _duoplus("/api/v1/cloudPhone/update", {
        "images": [{
            "image_id": phone_id,
            "proxy": {"id": duoplus_proxy_id, "dns": 1},
        }],
    })
    log(f"DuoPlus: прокси #{proxy.id} → телефон {phone_id} (запись {duoplus_proxy_id})")

    # Переподключение сети на телефоне обычно занимает 10–30 секунд.
    time.sleep(1.5)
    deadline = time.time() + 90
    while time.time() < deadline:
        if phone_status(phone_id) == 1:
            break
        time.sleep(2)
    else:
        raise KaRegisterError("DuoPlus: телефон не вернулся в статус 1 после смены прокси")

    # После загрузки телефону нужно время, чтобы поднять сеть и подхватить прокси.
    time.sleep(5)
    for attempt in range(2):
        deadline = time.time() + (55 if attempt == 0 else 45)
        while time.time() < deadline:
            ip = adb(phone_id, "curl -s --max-time 12 http://api.ipify.org").strip()
            if re.match(r"^\d+\.\d+\.\d+\.\d+$", ip):
                log(f"DuoPlus: телефон реально выходит с {ip}")
                return ip, duoplus_proxy_id
            time.sleep(3)
        if attempt == 0:
            # Сеть могла не подхватить прокси с первого раза — применяем ещё раз.
            _duoplus("/api/v1/cloudPhone/update", {
                "images": [{
                    "image_id": phone_id,
                    "proxy": {"id": duoplus_proxy_id, "dns": 1},
                }],
            })
            time.sleep(8)
    raise KaRegisterError("DuoPlus: телефон не ответил curl после смены прокси")


# ============================================================
# Регистрация в приложении Kleinanzeigen
# ============================================================
def generate_password(length=14):
    """Пароль KA: заглавные, строчные, цифры и спецсимволы."""
    specials = "!@#$*?+="
    pools = [string.ascii_uppercase, string.ascii_lowercase, string.digits, specials]
    chars = [secrets.choice(pool) for pool in pools]
    alphabet = string.ascii_letters + string.digits + specials
    chars += [secrets.choice(alphabet) for _ in range(max(0, length - len(chars)))]
    random.SystemRandom().shuffle(chars)
    return "".join(chars)


def nick_for(email):
    """Ник (Profilname): без цифр; как в тестах — часть до точки, иначе логин.

    Например: ``vanessakunze570@gmx.de`` → ``vanessakunze``,
    ``leonie.kraft37@web.de`` → ``leonie``.
    """
    local = (email or "").split("@", 1)[0]
    local = re.sub(r"\d+", "", local).strip(" ._-")
    nick = local.split(".", 1)[0].strip(" ._-") if "." in local else local
    return nick or "nutzer"


def _open_register_form(phone_id, log):
    for _ in range(8):
        items = _snap(phone_id)
        accept = _find(items, text="Alle akzeptieren") or _find(
            items, text="Weiter mit Kleinanzeigen Pur")
        if accept:
            _tap(phone_id, accept[0], wait=4.0)
            log("приложение: приняли согласие на трекинг")
            continue
        if _find(items, text="Meins") or _find(items, text="Registrieren"):
            break
        time.sleep(2)
    items = _snap(phone_id)
    if _find(items, text="Meins"):
        _tap(phone_id, _find(items, text="Meins")[0], wait=2.5)
        items = _wait_snap(phone_id, ["Registrieren", "Einloggen"], tries=8)
    reg = _find(items, text="Registrieren")
    if not reg:
        show = "; ".join(i["text"] for i in items if i["text"])[:300]
        raise KaRegisterError(f"в приложении нет кнопки «Registrieren» ({show})")
    _tap(phone_id, reg[0], wait=3.0)
    items = _wait_snap(phone_id, ["Privat"], tries=10)
    if not _find(items, text="Privat"):
        raise KaRegisterError("не открылась форма регистрации Kleinanzeigen")
    return items


def _fill_form(phone_id, email, nick, password, log):
    items = _snap(phone_id)
    privat = _find(items, text="Privat")
    if privat and privat[0]["checked"] != "true":
        _tap(phone_id, privat[0], wait=2.0)
        items = _snap(phone_id)

    edits = [n for n in items if n["cls"].endswith("EditText")]
    if len(edits) < 3:
        raise KaRegisterError("в форме регистрации не нашлись поля")
    # 1. Профиль (ник)
    _tap(phone_id, edits[0], wait=1.2)
    adb(phone_id, f"input text '{nick}'")
    time.sleep(0.6)
    adb(phone_id, "input keyevent 4")
    time.sleep(1.0)
    items = _snap(phone_id)
    close = _find(items, contains="Abbrechen")
    if close:
        _tap(phone_id, close[0], wait=0.8)
        items = _snap(phone_id)

    # 2. Почта (чистим возможный предзаполненный адрес)
    edits = [n for n in items if n["cls"].endswith("EditText")]
    email_item = None
    for item in edits:
        if "@" in item["text"] or "mail" in item["text"].lower():
            email_item = item
            break
    if email_item is None:
        email_item = edits[1]
    _tap(phone_id, email_item, wait=1.2)
    adb(phone_id, "input keycombination 113 29")
    time.sleep(0.4)
    adb(phone_id, "input keyevent 67")
    time.sleep(0.5)
    adb(phone_id, f"input text '{email}'")
    time.sleep(0.6)
    adb(phone_id, "input keyevent 4")
    time.sleep(1.0)
    items = _snap(phone_id)

    # 3. Пароль
    edits = [n for n in items if n["cls"].endswith("EditText")]
    password_item = None
    for item in edits:
        if "Passwort" in item["text"] or item is edits[-1]:
            password_item = item
    if password_item is None:
        password_item = edits[-1]
    _tap(phone_id, password_item, wait=1.2)
    adb(phone_id, f"input text '{password}'")
    time.sleep(0.6)
    adb(phone_id, "input keyevent 4")
    time.sleep(1.2)
    items = _snap(phone_id)
    edits = [n for n in items if n["cls"].endswith("EditText")]
    values = [n["text"] for n in edits]
    log(f"форма заполнена: {values}")
    if len(edits) < 3 or edits[1]["text"] != email or edits[0]["text"] != nick:
        raise KaRegisterError(f"форма заполнилась неверно: {values}")
    return items


def register_in_app(phone_id, email, nick, password, log=_log_default):
    """Чистит приложение, заполняет форму и отправляет регистрацию."""
    log(f"приложение: чистим данные и запускаем для {email}")
    adb(phone_id, "am force-stop com.ebay.kleinanzeigen")
    adb(phone_id, "pm clear com.ebay.kleinanzeigen")
    time.sleep(1.0)
    adb(phone_id, "monkey -p com.ebay.kleinanzeigen -c android.intent.category.LAUNCHER 1")
    time.sleep(5.0)
    _open_register_form(phone_id, log)
    items = _fill_form(phone_id, email, nick, password, log)
    button = _find(items, text="Registrieren")
    if not button:
        raise KaRegisterError("не нашлась кнопка «Registrieren» для отправки")
    _tap(phone_id, button[0], wait=1.0)
    log("приложение: нажали «Registrieren», ждём подтверждения…")
    items = _wait_snap(
        phone_id,
        ["Schön, dass du da bist", "Bestätige", "gesendet", "Fehler", "ungültig",
         "bereits", "vergeben", "existiert"],
        tries=14, delay=1.5,
    )
    blob = _blob(items)
    low = blob.lower()
    ok = any(k.lower() in low for k in ("schön, dass du da bist", "bestätige", "gesendet"))
    bad = any(k.lower() in low for k in ("fehler", "ungültig", "bereits", "vergeben", "existiert"))
    if not ok or bad and "schön, dass du da bist" not in low:
        snippet = " | ".join(i["text"] for i in items if i["text"])[:300]
        raise KaRegisterError(f"приложение не подтвердило регистрацию: {snippet}")
    log("приложение: регистрация отправлена, экран подтверждения получен")
    return True


# ============================================================
# Почта: ждём письмо со ссылкой подтверждения
# ============================================================
def _imap_connect(address, password):
    host = mailbox.host_for(address)
    if not host:
        raise KaRegisterError(f"неизвестный почтовый сервер для {address}")
    imap = imaplib.IMAP4_SSL(host, 993, timeout=35)
    imap.login(address, password)
    return imap


def mailbox_max_uid(address, password):
    imap = _imap_connect(address, password)
    try:
        status, _ = imap.select("INBOX", readonly=True)
        if status != "OK":
            raise KaRegisterError(f"не удалось открыть INBOX {address}")
        status, data = imap.uid("SEARCH", None, "ALL")
        uids = []
        for chunk in data or []:
            for part in (chunk or b"").split():
                if part.isdigit():
                    uids.append(int(part))
        return max(uids) if uids else 0
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass


def _fetch_and_parse(imap, uid):
    status, data = imap.uid("FETCH", str(uid), "(BODY.PEEK[])")
    if status != "OK" or not data:
        return None
    raw = None
    for part in data:
        if isinstance(part, tuple) and len(part) >= 2:
            raw = part[1]
            break
    if not raw:
        return None
    try:
        return mailbox.parse_message(raw, uid)
    except Exception:  # noqa: BLE001
        return None


def _search_folder_uids(imap, folder, last_uid=0):
    try:
        status, _ = imap.select(folder, readonly=True)
        if status != "OK":
            return []
        query = f"UID {last_uid + 1}:*" if last_uid else "ALL"
        status, data = imap.uid("SEARCH", None, query)
        uids = []
        for chunk in data or []:
            for part in (chunk or b"").split():
                if part.isdigit():
                    uid = int(part)
                    if not last_uid or uid > last_uid:
                        uids.append(uid)
        return sorted(uids)
    except Exception:  # noqa: BLE001
        return []


def wait_registration_email(address, password, inbox_uid_before, *, timeout=210, log=_log_default):
    """Ждёт письмо KA со ссылкой подтверждения. Возвращает (parsed, folder)."""
    imap = _imap_connect(address, password)
    started = time.time()
    spam_checked = False
    try:
        imap.select("INBOX", readonly=True)
        while time.time() - started < timeout:
            try:
                imap.noop()
            except Exception:  # noqa: BLE001
                pass
            for uid in _search_folder_uids(imap, "INBOX", inbox_uid_before):
                item = _fetch_and_parse(imap, uid)
                if item and item.get("registration_links"):
                    log(f"письмо KA пришло в INBOX (UID {uid}) за {time.time() - started:.1f} с")
                    return item, "INBOX"
            # Если в INBOX пусто — заглядываем в папки спама.
            if not spam_checked and time.time() - started > 35:
                spam_checked = True
                try:
                    status, folders = imap.list()
                    names = []
                    for raw_name in folders or []:
                        text = raw_name.decode("utf-8", "replace") if isinstance(raw_name, bytes) else str(raw_name)
                        low = text.lower()
                        if "spam" in low or "junk" in low:
                            match = re.search(r'"([^"]+)"\s*$', text)
                            name = (match.group(1) if match else text.split()[-1]).strip('"')
                            if name:
                                names.append(name)
                    for folder in names:
                        for uid in _search_folder_uids(imap, folder, 0)[-8:]:
                            item = _fetch_and_parse(imap, uid)
                            if item and item.get("registration_links"):
                                log(f"письмо KA пришло в «{folder}» (UID {uid}) за {time.time() - started:.1f} с")
                                return item, folder
                except Exception:  # noqa: BLE001
                    pass
                try:
                    imap.select("INBOX", readonly=True)
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(4)
        return None, ""
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass


# ============================================================
# Сохранение аккаунта на сайте
# ============================================================
def save_account(*, owner_id, email, email_password, nick, account_password,
                 proxy, geo, phone_id, mail, folder, inbox_uid_before, log=_log_default):
    now = datetime.utcnow()
    existing = Account.query.filter(func.lower(Account.email) == email.lower()).first()
    if existing is not None:
        log(f"аккаунт {email} уже есть на сайте (id {existing.id}) — не дублируем")
        return existing

    links = mail.get("registration_links") or []
    link = mail.get("registration_link") or (links[0] if links else "")
    uid = int(mail.get("uid") or 0)
    mail_uid_last = uid if folder == "INBOX" else inbox_uid_before
    plz = (geo or {}).get("plz") or ""
    exit_ip = (geo or {}).get("ip") or ""
    comment = (
        f"Ссылка создана автоматически {now:%d.%m.%Y %H:%M} (DuoPlus {phone_id}). "
        f"Прокси регистрации: {proxy.one_line}; exit IP {exit_ip}; PLZ {plz or '—'}."
    )
    account = Account(
        reg_date=now.date(),
        reg_time=now.strftime("%H:%M"),
        email=email,
        email_password=email_password,
        nick=nick,
        account_password=account_password,
        status="Anmelden",
        cost_amount=1.0,
        email_charge=AccountEmailCharge(amount=0.50),
        created_by=owner_id,
        comment=comment,
        auto_link=True,
        auto_link_at=now,
        reg_plz=plz or None,
        reg_proxy=proxy.one_line,
        mail_uid_last=mail_uid_last,
        mail_checked_at=now,
    )
    db.session.add(account)
    db.session.flush()

    # Та же прокси, с которой отправлялась ссылка, закрепляется за аккаунтом:
    # профиль AdsPower потом создаётся именно с ней.
    proxy.status = "busy"
    proxy.account_id = account.id
    proxy.assigned_at = now
    proxy.note = (
        f"рег. KA {now:%d.%m.%Y}; exit {exit_ip}; PLZ {plz or '—'}"
    )[:255]

    db.session.add(MailMessage(
        account_id=account.id,
        uid=uid,
        sender=(mail.get("sender") or "")[:255],
        subject=(mail.get("subject") or "")[:255],
        received_at=mail.get("received_at"),
        snippet=mail.get("snippet"),
        links=json.dumps(mail.get("links") or [], ensure_ascii=False),
        kind=mail.get("kind") or "registration",
        registration_link=link or None,
        registration_links=json.dumps(links, ensure_ascii=False),
        registration_stage=mail.get("registration_stage") or None,
        is_read=False,
        is_notified=True,
    ))
    db.session.add(StatusHistory(
        account_id=account.id,
        old_status=None,
        new_status=account.status,
        changed_by=owner_id,
        changed_by_username="DuoPlus",
    ))

    owner = db.session.get(User, owner_id)
    db.session.add(Log(
        user_id=owner_id,
        username=(owner.username if owner else "system"),
        action="ka_auto_register",
        target=email,
        details=(
            f"Ссылка создана автоматически (DuoPlus {phone_id}); "
            f"ник {nick}; прокси {proxy.one_line}; exit {exit_ip}; "
            f"PLZ {plz or '—'}; ссылка {link}"
        )[:500],
    ))
    db.session.commit()
    log(f"СОХРАНЁН аккаунт #{account.id} {email}: ник {nick}, PLZ {plz or '—'}, прокси #{proxy.id}")
    return account


# ============================================================
# Полный цикл по одной почте
# ============================================================
_EXIT_IP_RE = re.compile(r"exit\s+(\d{1,3}(?:\.\d{1,3}){3})")


def used_registration_ips(owner_id, purpose="reg"):
    """Exit IP, уже занятые/проваленные прокси пула регистрации.

    У proxyany разные сессии иногда выходят через один и тот же IP — такой
    IP повторно не берём: иначе смена прокси ничего не меняет.
    """
    rows = (
        Proxy.query
        .filter(
            Proxy.owner_id == owner_id,
            Proxy.purpose == (purpose or "reg"),
            Proxy.status.in_(["busy", "dead"]),
        )
        .all()
    )
    ips = set()
    for row in rows:
        match = _EXIT_IP_RE.search(row.note or "")
        if match:
            ips.add(match.group(1))
    return ips


def _exit_ip_fast(proxy, timeout=22):
    """Быстро узнать exit IPv4 прокси (без гео и KA)."""
    mapping = {"http": _requests_proxy_url(proxy), "https": _requests_proxy_url(proxy)}
    for url in ("https://ipinfo.io/ip", "https://api.ipify.org"):
        try:
            response = requests.get(url, proxies=mapping, timeout=timeout, headers={"User-Agent": UA})
            text = (response.text or "").strip()
            match = re.match(r"^(\d{1,3}(?:\.\d{1,3}){3})$", text)
            if response.status_code == 200 and match:
                return match.group(1)
        except Exception:  # noqa: BLE001
            continue
    return ""


def refresh_proxy_ip(proxy, log=_log_default, wait=8):
    """Меняет exit IP прокси по ссылке из квадратных скобок (stats_url).

    Провайдер отвечает «IP changed: new connections use a new IP», но новый
    IP появляется не мгновенно — ждём wait секунд и перечитываем exit IP.
    Возвращает новый IP или пустую строку.
    """
    url = (proxy.stats_url or "").strip()
    if not url:
        return ""
    try:
        response = requests.get(url, timeout=35, headers={"User-Agent": UA})
        log(f"прокси #{proxy.id}: смена IP → HTTP {response.status_code} {response.text[:100]}")
    except Exception as error:  # noqa: BLE001
        log(f"прокси #{proxy.id}: смена IP не удалась ({type(error).__name__})")
        return ""
    time.sleep(max(1, int(wait)))
    return _exit_ip_fast(proxy)


def dedupe_registration_pool(owner_id, purpose="reg", log=_log_default, workers=10):
    """Проверяет exit IP свободных прокси пула регистрации и оставляет
    свободными только уникальные: один exit IP = одна прокси. Дубли и IP,
    уже занятые busy/dead-прокси, помечаются dead.

    Возвращает dict: checked, kept (id, ip), killed (id, ip), unique_ips.
    """
    from concurrent.futures import ThreadPoolExecutor

    pool = purpose or "reg"
    free = (
        Proxy.query.filter_by(owner_id=owner_id, status="free", purpose=pool)
        .order_by(Proxy.id.asc())
        .all()
    )
    occupied = used_registration_ips(owner_id, pool)
    results = {}
    if free:
        with ThreadPoolExecutor(max_workers=max(1, int(workers))) as executor:
            futures = {executor.submit(_exit_ip_fast, proxy): proxy.id for proxy in free}
            for future, proxy_id in futures.items():
                try:
                    results[proxy_id] = future.result() or ""
                except Exception:  # noqa: BLE001
                    results[proxy_id] = ""

    kept, killed = [], []
    for proxy in free:
        ip = results.get(proxy.id) or ""
        if not ip:
            # Не смогли определить IP (таймаут) — оставляем свободной,
            # окончательно проверится при выдаче.
            kept.append((proxy.id, ""))
            continue
        if ip in occupied:
            proxy.status = "dead"
            proxy.note = f"exit {ip} дубль/уже занят — не уникальный IP"[:255]
            killed.append((proxy.id, ip))
            continue
        occupied.add(ip)
        proxy.note = f"exit {ip} (уникальный)"[:255]
        kept.append((proxy.id, ip))
    db.session.commit()
    unique_ips = sorted({ip for _, ip in kept if ip})
    log(
        f"Пул регистрации: проверено {len(free)}, оставлено уникальных {len(kept)} "
        f"(IP: {len(unique_ips)}), дублей помечено dead: {len(killed)}"
    )
    return {"checked": len(free), "kept": kept, "killed": killed, "unique_ips": unique_ips}


def revive_pool_with_refresh(owner_id, purpose="reg", limit=40, workers=4,
                             log=_log_default, wait=8):
    """Оживляет dead-прокси, у которых есть refresh-ссылка.

    Меняет IP пачкой (параллельно), оставляет free только те, у кого после
    смены получился уникальный exit IP. Возвращает (revived, still_dead).
    """
    from concurrent.futures import ThreadPoolExecutor

    pool = purpose or "reg"
    rows = (
        Proxy.query.filter(
            Proxy.owner_id == owner_id,
            Proxy.purpose == pool,
            Proxy.status == "dead",
            Proxy.stats_url.isnot(None),
            Proxy.stats_url != "",
        )
        .order_by(Proxy.id.asc())
        .limit(max(1, int(limit)))
        .all()
    )
    if not rows:
        return 0, 0
    occupied = used_registration_ips(owner_id, pool)
    # Уже свободные уникальные IP тоже занимаем, чтобы оживлённые не дублировали их.
    for free_proxy in Proxy.query.filter_by(owner_id=owner_id, status="free", purpose=pool).all():
        match = _EXIT_IP_RE.search(free_proxy.note or "")
        if match:
            occupied.add(match.group(1))
    new_ips = {}

    def work(proxy):
        url = (proxy.stats_url or "").strip()
        try:
            response = requests.get(url, timeout=35, headers={"User-Agent": UA})
            ok = response.status_code < 400 and '"ok": true' in (response.text or "").lower()
        except Exception:  # noqa: BLE001
            ok = False
        if not ok:
            return proxy.id, ""
        time.sleep(max(1, int(wait)))
        return proxy.id, _exit_ip_fast(proxy)

    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as executor:
        futures = {executor.submit(work, proxy): proxy.id for proxy in rows}
        for future, proxy_id in futures.items():
            try:
                pid, ip = future.result()
            except Exception:  # noqa: BLE001
                pid, ip = proxy_id, ""
            new_ips[pid] = ip or ""

    revived, still = 0, 0
    for proxy in rows:
        ip = new_ips.get(proxy.id) or ""
        if ip and ip not in occupied:
            occupied.add(ip)
            proxy.status = "free"
            proxy.note = f"exit {ip} (после смены IP)"[:255]
            revived += 1
        else:
            proxy.note = f"exit {ip or '?'} дубль после смены IP — не уникальный"[:255]
            still += 1
    db.session.commit()
    log(f"Оживление пула: обработано {len(rows)}, оживлено {revived}, остались dead {still}")
    return revived, still


def _probe_and_store(owner_id, lines, label, log=_log_default, workers=6,
                     default_type="socks5", note_prefix="", purpose="reg"):
    """Проверяет строки прокси (DE + Kleinanzeigen) и кладёт в нужный пул.

    В пул попадают только рабочие прокси с уникальным exit IP; дубли и
    ошибки пропускаются.
    """
    from types import SimpleNamespace
    from app import proxies as proxy_utils

    pool = purpose or "reg"

    parsed = []
    for line in lines:
        item = proxy_utils.parse_line(line, default_type=default_type)
        if item:
            parsed.append(item)
    log(f"{label}: сгенерировано {len(lines)} строк, разобрано {len(parsed)}")
    if not parsed:
        return {"generated": len(lines), "added": 0, "skipped": 0, "unique_ips": []}

    def probe(item):
        obj = SimpleNamespace(
            proxy_type=item.get("proxy_type") or default_type,
            host=item["host"], port=item["port"],
            username=item.get("username"), password=item.get("password"),
        )
        geo, reason = check_proxy_for_registration(obj)
        return item.get("username"), geo, reason

    results = {}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as executor:
        futures = {executor.submit(probe, item): item.get("username") for item in parsed}
        for future, username in futures.items():
            try:
                _, geo, reason = future.result()
            except Exception as error:  # noqa: BLE001
                geo, reason = None, f"{type(error).__name__}"
            results[username] = (geo, reason)

    occupied = used_registration_ips(owner_id, pool)
    for free_proxy in Proxy.query.filter_by(owner_id=owner_id, status="free", purpose=pool).all():
        match = _EXIT_IP_RE.search(free_proxy.note or "")
        if match:
            occupied.add(match.group(1))

    added, skipped = [], []
    for item in parsed:
        geo, reason = results.get(item.get("username"), (None, "нет результата"))
        if geo is None:
            skipped.append(f"{item.get('username')}: {reason}")
            continue
        ip = (geo.get("ip") or "").strip()
        if not ip or ip in occupied:
            skipped.append(f"{item.get('username')}: дубль {ip or '?'}")
            continue
        occupied.add(ip)
        proxy = Proxy(
            owner_id=owner_id, purpose=pool, status="free",
            note=(f"{note_prefix}exit {ip}; {geo.get('city') or ''} "
                  f"PLZ {geo.get('plz') or ''}")[:255],
            **item,
        )
        db.session.add(proxy)
        added.append({
            "username": item.get("username"), "ip": ip,
            "plz": geo.get("plz") or "", "city": geo.get("city") or "",
        })
    db.session.commit()
    log(
        f"{label}: добавлено рабочих уникальных {len(added)}, пропущено "
        f"{len(skipped)} (из {len(parsed)})"
    )
    return {
        "generated": len(lines), "added": len(added), "skipped": len(skipped),
        "unique_ips": [item["ip"] for item in added],
        "proxies": added,
    }


def refill_pool_from_anyip(owner_id, quantity=None, log=_log_default, workers=8,
                           purpose="reg"):
    """Генерирует Residential DE AnyIP (Telekom AS3320) и добавляет уникальные.

    Сессии создаются локально: один proxy-пользователь AnyIP + уникальный
    ``session_*`` на каждый аккаунт. API-ключ для этого не нужен.
    """
    from app import anyip

    quantity = int(quantity or current_app.config.get("ANYIP_REFILL_BATCH", 100))
    lines = anyip.generate_residential_de(quantity)
    return _probe_and_store(
        owner_id, lines, "AnyIP", log=log, workers=workers,
        default_type="http", note_prefix="anyip DE ", purpose=purpose,
    )


def refill_pool(owner_id, quantity=None, log=_log_default, workers=None, provider=None,
                purpose="reg"):
    """Пополняет пул выбранным провайдером (reg — регистрация, ads — обычный)."""
    provider = (
        provider or current_app.config.get("REGISTER_PROXY_PROVIDER") or "anyip"
    ).strip().lower()
    if provider in ("anyip", "residential", "res"):
        return refill_pool_from_anyip(
            owner_id, quantity=quantity, log=log, workers=workers or 8,
            purpose=purpose,
        )
    return refill_pool_from_api(
        owner_id, quantity=quantity, log=log, workers=workers or 6
    )


def refill_pool_from_api(owner_id, quantity=None, country=None, log=_log_default, workers=6):
    """Генерирует Mobile Premium DE через GhostX API и добавляет уникальные.

    Каждая сгенерированная строка проверяется (DE + Kleinanzeigen). В пул
    попадают только рабочие прокси с уникальным exit IP; дубли и ошибки
    пропускаются. Ключ API берётся из окружения, в базу не пишется.
    """
    from app import ghostx

    quantity = int(quantity or current_app.config.get("GHOSTX_REFILL_BATCH", 20))
    country = (country or current_app.config.get("GHOSTX_COUNTRY", "DE") or "DE").upper()
    lines, data = ghostx.generate_mobile_premium_de(quantity, country=country)
    result = _probe_and_store(
        owner_id, lines, "GhostX", log=log, workers=workers,
        default_type="socks5", note_prefix="ghostx ",
    )
    result["note"] = data.get("note") or ""
    return result


_PROXY_RESERVE_LOCK = threading.Lock()


def _reserve_registration_proxy(owner_id, purpose, tried, log, account_id=None):
    """Выбирает свободную прокси и сразу бронирует её.

    Телефонов может быть несколько, и регистрации идут параллельно: без
    блокировки два потока взяли бы одну и ту же прокси (и один IP на два
    аккаунта). Держим локальный замок и дополнительно занимаем строку
    атомарно в базе — это защищает и от гонки между процессами/воркерами.
    """
    with _PROXY_RESERVE_LOCK:
        for _ in range(5):
            proxy, geo = _pick_registration_proxy(owner_id, purpose, tried, log)
            if proxy is None:
                return None, None
            if proxies.claim(proxy, account_id, commit=True):
                return proxy, geo
            tried.add(proxy.id)
            log(f"прокси #{proxy.id} заняла параллельная регистрация — беру следующую")
        return None, None


def registration_proxy_sources(owner_id, purpose="reg"):
    """Откуда можно брать прокси для регистрации KA.

    Для пула регистрации (``purpose='reg'``) — не только пул владельца
    аккаунта, но и общий пул регистрации админов (у админа телефоны и
    AnyIP-аккаунт общие), а если свободных там нет — обычные пулы (``ads``)
    владельца и админов: это те же самые AnyIP-прокси. Для остальных пулов
    источники не смешиваются.
    """
    pool = (purpose or "reg").strip() or "reg"
    if pool != "reg":
        return [(owner_id, pool)] if owner_id else []
    admin_ids = [
        row[0] for row in
        db.session.query(User.id)
        .filter(User.role == "admin")
        .order_by(User.id.asc())
        .all()
    ]
    sources = []

    def add(source_owner, source_pool):
        if source_owner and (source_owner, source_pool) not in sources:
            sources.append((source_owner, source_pool))

    # 1) родные пулы владельца: сначала регистрация, потом обычный (там те
    # же AnyIP; у MAX, например, свободные прокси лежат в ads-socks5).
    add(owner_id, "reg")
    add(owner_id, "ads")
    # 2) общий пул регистрации админов
    for admin_id in admin_ids:
        add(admin_id, "reg")
    # 3) запасной вариант — обычные пулы админов
    for admin_id in admin_ids:
        add(admin_id, "ads")
    return sources


def registration_source_groups(owner_id, purpose="reg"):
    """(свои источники владельца, чужие/общие источники)."""
    sources = registration_proxy_sources(owner_id, purpose)
    own = [s for s in sources if s[0] == owner_id]
    others = [s for s in sources if s[0] != owner_id]
    return own, others


def registration_refill_owner(owner_id):
    """В чей пул регистрации доливать прокси: в общий пул админа."""
    admin_id = (
        db.session.query(User.id)
        .filter(User.role == "admin")
        .order_by(User.id.asc())
        .limit(1)
        .scalar()
    )
    return admin_id or owner_id


def free_registration_proxy_count(owner_id, purpose="reg", *, reg_only=False):
    """Сколько свободных прокси доступно для регистрации из всех источников."""
    sources = registration_proxy_sources(owner_id, purpose)
    if reg_only and (purpose or "reg") == "reg":
        sources = [(oid, pool) for oid, pool in sources if pool == "reg"]
    total = 0
    for source_owner, source_pool in sources:
        total += (
            Proxy.query.filter_by(
                owner_id=source_owner, status="free", purpose=source_pool
            )
            .filter(Proxy.proxy_type == "http")
            .count()
        )
    return total


def has_free_registration_proxy(owner_id, purpose="reg"):
    for source_owner, source_pool in registration_proxy_sources(owner_id, purpose):
        if (
            Proxy.query.filter_by(
                owner_id=source_owner, status="free", purpose=source_pool
            )
            .filter(Proxy.proxy_type == "http")
            .first()
        ):
            return True
    # Для своего владельца допускаем и socks5-прокси из его пулов
    # (например, у MAX свободные anyip лежат в ads-socks5).
    own_sources, _others = registration_source_groups(owner_id, purpose)
    for source_owner, source_pool in own_sources:
        if (
            Proxy.query.filter_by(
                owner_id=source_owner, status="free", purpose=source_pool
            )
            .filter(Proxy.proxy_type == "socks5")
            .first()
        ):
            return True
    return False


def _pick_registration_proxy(owner_id, purpose, tried, log):
    """Свободная прокси из пула регистрации, прошедшая проверку DE/KA.

    Для регистрации смотрим пул владельца, общий пул админов и (запасным
    вариантом) обычные пулы — прокси там те же AnyIP.
    Exit IP не должен повторять уже использованные/проваленные IP этих
    пулов. Если IP дублируется, но у прокси есть refresh-ссылка — сначала
    пробуем сменить IP, чтобы не выбрасывать прокси.
    """
    pool = purpose or "reg"
    sources = registration_proxy_sources(owner_id, pool)
    source_keys = {(owner, source_pool) for owner, source_pool in sources}
    candidates = []
    seen = set()

    # Прокси, отложенные под следующие регистрации (например, повторно
    # используем сессии, которые уже дали «online OK»), берём первыми.
    priority_rows = (
        Proxy.query.filter(
            Proxy.status == "free",
            Proxy.proxy_type == "http",
            Proxy.reg_priority > 0,
        )
        .order_by(Proxy.reg_priority.desc(), Proxy.id.asc())
        .all()
    )
    for row in priority_rows:
        if (row.owner_id, row.purpose) not in source_keys:
            continue
        if row.id not in seen:
            seen.add(row.id)
            candidates.append(row)

    # Сначала HTTP-прокси своих пулов владельца, затем socks5 своих пулов
    # (у MAX свободные — AnyIP socks5), и только потом общие пулы админа.
    own_sources, other_sources = registration_source_groups(owner_id, pool)
    for group, allow_socks5 in ((own_sources, True), (other_sources, False)):
        for source_owner, source_pool in group:
            rows = (
                Proxy.query.filter_by(
                    owner_id=source_owner, status="free", purpose=source_pool
                )
                # Регистрация — только HTTP: SOCKS5 (proxyany и старый AnyIP)
                # на практике приводит к блокировке нового аккаунта.
                .filter(Proxy.proxy_type == "http")
                .filter(Proxy.reg_priority == 0)
                .order_by(Proxy.id.asc())
                .all()
            )
            for row in rows:
                if row.id not in seen:
                    seen.add(row.id)
                    candidates.append(row)
        if allow_socks5:
            for source_owner, source_pool in group:
                rows = (
                    Proxy.query.filter_by(
                        owner_id=source_owner, status="free",
                        purpose=source_pool,
                    )
                    .filter(Proxy.proxy_type == "socks5")
                    .filter(Proxy.reg_priority == 0)
                    .order_by(Proxy.id.asc())
                    .all()
                )
                for row in rows:
                    if row.id not in seen:
                        seen.add(row.id)
                        candidates.append(row)
    used_ips = set()
    for source_owner, source_pool in sources:
        used_ips |= used_registration_ips(source_owner, source_pool)
    for cand in candidates:
        if cand.id in tried:
            continue
        checked, reason = check_proxy_for_registration(cand)
        if checked is None:
            cand.status = "dead"
            cand.note = (reason or "не прошла проверку для KA")[:255]
            db.session.commit()
            log(f"прокси #{cand.id} {cand.address} отбракована: {reason}")
            continue
        ip = (checked.get("ip") or "").strip()
        # Отложенную прокси можно повторно использовать с тем же exit IP:
        # именно её сессия уже дала «online OK».
        is_priority = (cand.reg_priority or 0) > 0
        if ip and ip in used_ips and not is_priority:
            if (cand.stats_url or "").strip():
                new_ip = ""
                for _ in range(2):
                    new_ip = refresh_proxy_ip(cand, log=log)
                    if not new_ip:
                        break
                    checked, reason = check_proxy_for_registration(cand)
                    if checked is None:
                        break
                    ip = (checked.get("ip") or "").strip()
                    if ip and ip not in used_ips:
                        break
                if not ip or ip in used_ips:
                    cand.status = "dead"
                    cand.note = f"exit {ip or '?'} дубль даже после смены IP"[:255]
                    db.session.commit()
                    log(f"прокси #{cand.id} {cand.address}: дубль остался после смены IP, пропускаем")
                    continue
                log(f"прокси #{cand.id}: IP сменён на {ip}, используем")
            else:
                cand.status = "dead"
                cand.note = f"exit {ip} уже использован — берём прокси с другим IP"[:255]
                db.session.commit()
                log(f"прокси #{cand.id} {cand.address}: exit {ip} уже использован, пропускаем")
                continue
        return cand, checked
    return None, None


def _verify_phone_geo(proxy, geo, actual_ip, log):
    """Сверяет фактический exit IP телефона с проверенным; уточняет PLZ."""
    if actual_ip == geo["ip"]:
        return geo
    log(f"прокси #{proxy.id}: телефон вышел с {actual_ip}, ожидали {geo['ip']} — уточняю PLZ")
    actual_geo = geo_ip(actual_ip)
    if (actual_geo.get("countryCode") or "").upper() != "DE":
        raise KaRegisterError(
            f"телефон вышел не в Германию: {actual_ip} ({actual_geo.get('countryCode')})"
        )
    return {
        "ip": actual_ip,
        "plz": actual_geo.get("zip") or "",
        "city": actual_geo.get("city") or geo.get("city") or "",
        "region": actual_geo.get("regionName") or "",
        "isp": actual_geo.get("isp") or "",
    }


def _save_existing_account(account, *, nick, account_password, proxy, geo, phone_id,
                           mail, folder, inbox_uid_before, log=_log_default):
    """Записывает результат авторегистрации в уже существующий аккаунт
    (созданный массовым добавлением с галкой «через облачный телефон»)."""
    now = datetime.utcnow()
    links = mail.get("registration_links") or []
    link = mail.get("registration_link") or (links[0] if links else "")
    uid = int(mail.get("uid") or 0)
    mail_uid_last = uid if folder == "INBOX" else inbox_uid_before
    plz = (geo or {}).get("plz") or ""
    exit_ip = (geo or {}).get("ip") or ""
    auto_line = (
        f"Ссылка создана автоматически {now:%d.%m.%Y %H:%M} (DuoPlus {phone_id}). "
        f"Прокси регистрации: {proxy.one_line}; exit IP {exit_ip}; PLZ {plz or '—'}."
    )
    old_status = account.status or "online"
    # Дата и время регистрации — фактические (момент прихода письма KA).
    account.reg_date = now.date()
    account.reg_time = now.strftime("%H:%M")
    account.nick = nick
    account.account_password = account_password
    account.status = "Anmelden"
    account.auto_link = True
    account.auto_link_at = now
    account.reg_plz = plz or None
    account.reg_proxy = proxy.one_line
    account.mail_uid_last = mail_uid_last
    account.mail_checked_at = now
    account.auto_send = False
    account.auto_send_at = now
    account.auto_send_error = None
    existing_comment = (account.comment or "").strip()
    account.comment = f"{existing_comment}\n{auto_line}".strip() if existing_comment else auto_line

    proxy.status = "busy"
    proxy.account_id = account.id
    proxy.assigned_at = now
    proxy.note = f"рег. KA {now:%d.%m.%Y}; exit {exit_ip}; PLZ {plz or '—'}"[:255]

    db.session.add(MailMessage(
        account_id=account.id,
        uid=uid,
        sender=(mail.get("sender") or "")[:255],
        subject=(mail.get("subject") or "")[:255],
        received_at=mail.get("received_at"),
        snippet=mail.get("snippet"),
        links=json.dumps(mail.get("links") or [], ensure_ascii=False),
        kind=mail.get("kind") or "registration",
        registration_link=link or None,
        registration_links=json.dumps(links, ensure_ascii=False),
        registration_stage=mail.get("registration_stage") or None,
        is_read=False,
        is_notified=True,
    ))
    if old_status != account.status:
        db.session.add(StatusHistory(
            account_id=account.id,
            old_status=old_status,
            new_status=account.status,
            changed_by=account.created_by,
            changed_by_username="DuoPlus",
        ))
    owner = db.session.get(User, account.created_by)
    db.session.add(Log(
        user_id=account.created_by,
        username=(owner.username if owner else "system"),
        action="ka_auto_register",
        target=account.email,
        details=(
            f"Ссылка создана автоматически (DuoPlus {phone_id}); "
            f"ник {nick}; прокси {proxy.one_line}; exit {exit_ip}; "
            f"PLZ {plz or '—'}; ссылка {link}"
        )[:500],
    ))
    db.session.commit()
    log(f"СОХРАНЁН аккаунт #{account.id} {account.email}: ник {nick}, PLZ {plz or '—'}, прокси #{proxy.id}")
    return account


def register_email(email, email_password, owner_id=1, phone_id=None,
                   log=_log_default, max_proxy_tries=3, mail_timeout=210, purpose="reg"):
    phone_id = phone_id or (current_app.config.get("DUOPLUS_PHONE_ID") or "").strip()
    if not phone_id:
        raise KaRegisterError("DUOPLUS_PHONE_ID не задан в окружении")

    existing = Account.query.filter(func.lower(Account.email) == email.lower()).first()
    if existing is not None:
        log(f"{email}: уже есть на сайте (id {existing.id}), пропускаем")
        return {"status": "skipped", "account_id": existing.id, "email": email}

    ensure_phone_on(phone_id, log=log)
    try:
        inbox_uid_before = mailbox_max_uid(email, email_password)
    except Exception as error:  # noqa: BLE001
        raise KaRegisterError(f"почта {email}: не удалось войти по IMAP ({error})") from error
    log(f"{email}: почта доступна, последний UID {inbox_uid_before}")

    tried = set()
    for attempt in range(1, max_proxy_tries + 1):
        proxy, geo = _reserve_registration_proxy(owner_id, purpose, tried, log)
        if proxy is None:
            raise NoProxyError("в пуле регистрации нет свободных подходящих прокси")
        tried.add(proxy.id)
        log(
            f"{email}: попытка {attempt}, прокси #{proxy.id} {proxy.address} "
            f"→ {geo['ip']}, {geo['city']} PLZ {geo['plz'] or '—'}"
        )

        try:
            actual_ip, duoplus_proxy_id = switch_phone_proxy(phone_id, proxy, log=log)
            geo = _verify_phone_geo(proxy, geo, actual_ip, log)

            nick = nick_for(email)
            ka_password = generate_password()
            started = time.time()
            register_in_app(phone_id, email, nick, ka_password, log=log)
            log(f"{email}: ждём письмо KA (до {mail_timeout} с)…")
            mail, folder = wait_registration_email(
                email, email_password, inbox_uid_before,
                timeout=mail_timeout, log=log,
            )
            if mail is None:
                raise KaRegisterError(f"письмо KA не пришло за {mail_timeout} с")
            elapsed = time.time() - started
            account = save_account(
                owner_id=owner_id, email=email, email_password=email_password,
                nick=nick, account_password=ka_password, proxy=proxy, geo=geo,
                phone_id=phone_id, mail=mail, folder=folder,
                inbox_uid_before=inbox_uid_before, log=log,
            )
            link = mail.get("registration_link") or ""
            log(f"{email}: ГОТОВО за {elapsed:.1f} с; ссылка: {link[:120]}")
            return {
                "status": "created", "account_id": account.id, "email": email,
                "nick": nick, "password": ka_password, "plz": geo.get("plz") or "",
                "exit_ip": geo.get("ip") or "", "proxy_id": proxy.id,
                "proxy": proxy.one_line, "link": link,
                "mail_seconds": round(elapsed, 1),
                "duoplus_proxy_id": duoplus_proxy_id,
            }
        except Exception as error:  # noqa: BLE001
            log(f"{email}: попытка {attempt} не удалась: {error}")
            proxy.status = "dead"
            proxy.note = (
                f"exit {geo.get('ip') or '?'}; рег. KA не удалась: {str(error)[:160]}"
            )[:255]
            db.session.commit()
            if "письмо KA не пришло" in str(error):
                return {"status": "no_mail", "email": email, "error": str(error),
                        "proxy_id": proxy.id, "password": ka_password, "nick": nick}
            if attempt >= max_proxy_tries:
                return {"status": "failed", "email": email, "error": str(error)}
            continue
    return {"status": "failed", "email": email, "error": "попытки закончились"}


def register_existing_account(account_id, *, owner_id=None, phone_id=None,
                              log=_log_default, max_proxy_tries=3,
                              mail_timeout=90, purpose="reg"):
    """Авторегистрация для аккаунта, уже созданного на сайте (массовое добавление).

    Если за облачным телефоном закреплён постоянный прокси
    (``ActivationPhoneProxy``), ссылка отправляется через него: прокси не
    меняется между аккаунтами и попытками. Иначе работает прежний сценарий
    с прокси из пула регистрации.
    """
    account = db.session.get(Account, account_id)
    if account is None:
        raise KaRegisterError(f"аккаунт #{account_id} не найден")
    email = (account.email or "").strip()
    email_password = account.email_password or ""
    if not email or not email_password:
        raise KaRegisterError("у аккаунта не заполнены почта или пароль почты")
    if owner_id is None:
        owner_id = account.created_by or (account.creator.id if account.creator else None)
    if not owner_id:
        raise KaRegisterError("у аккаунта не указан владелец")
    phone_id = phone_id or (current_app.config.get("DUOPLUS_PHONE_ID") or "").strip()
    if not phone_id:
        raise KaRegisterError("DUOPLUS_PHONE_ID не задан в окружении")

    static_row = get_static_phone_proxy(phone_id)
    static_mode = static_row is not None

    # Если у телефона есть постоянный прокси, пул регистрации не нужен.
    # Для остальных телефонов, как и раньше: пустой пул — не включаем телефон.
    if not static_mode and not has_free_registration_proxy(owner_id, purpose):
        raise NoProxyError("в пуле регистрации нет свободных прокси")

    # Почту проверяем ДО включения облачного телефона (он платный).
    try:
        inbox_uid_before = mailbox_max_uid(email, email_password)
    except Exception as error:  # noqa: BLE001
        raise KaRegisterError(f"почта {email}: не удалось войти по IMAP ({error})") from error
    log(f"{email}: почта доступна, последний UID {inbox_uid_before}")

    nick = nick_for(email)
    ka_password = generate_password()
    tried = set()
    phone_ready = False
    static_ready = False
    static_geo = None
    for attempt in range(1, max_proxy_tries + 1):
        geo = None
        if static_mode:
            proxy = None
            try:
                if not phone_ready:
                    ensure_phone_on(phone_id, log=log)
                    phone_ready = True
                if not static_ready:
                    static_row = ensure_static_phone_proxy(phone_id, log=log)
                    static_geo = _static_proxy_geo(static_row, log=log)
                    static_ready = True
            except Exception as error:  # noqa: BLE001
                log(f"{email}: статичный прокси телефона {phone_id}: {error}")
                if attempt >= max_proxy_tries:
                    return {
                        "status": "failed", "email": email, "error": str(error),
                        "proxy_id": getattr(static_row, "id", None),
                        "password": ka_password, "nick": nick, "static_proxy": True,
                    }
                continue
            geo = dict(static_geo)
            log(
                f"{email}: попытка {attempt}, статичный прокси "
                f"{static_row.address} → {geo['ip']}, PLZ {geo['plz'] or '—'}"
            )
        else:
            proxy, geo = _reserve_registration_proxy(owner_id, purpose, tried, log, account.id)
            if proxy is None:
                raise NoProxyError("в пуле регистрации нет свободных подходящих прокси")
            tried.add(proxy.id)
            log(
                f"{email}: попытка {attempt}, прокси #{proxy.id} {proxy.address} "
                f"→ {geo['ip']}, {geo['city']} PLZ {geo['plz'] or '—'}"
            )
            try:
                if not phone_ready:
                    ensure_phone_on(phone_id, log=log)
                    phone_ready = True
                actual_ip, duoplus_proxy_id = switch_phone_proxy(phone_id, proxy, log=log)
                geo = _verify_phone_geo(proxy, geo, actual_ip, log)
            except Exception as error:  # noqa: BLE001
                log(f"{email}: попытка {attempt} (прокси #{proxy.id}) не удалась: {error}")
                try:
                    proxy.status = "dead"
                    proxy.note = (
                        f"exit {geo.get('ip') or '?'}; рег. KA не удалась: {str(error)[:160]}"
                    )[:255]
                    db.session.commit()
                except Exception:  # noqa: BLE001
                    db.session.rollback()
                if attempt >= max_proxy_tries:
                    return {
                        "status": "failed", "email": email, "error": str(error),
                        "proxy_id": proxy.id, "password": ka_password, "nick": nick,
                    }
                log(f"{email}: меняю прокси и пробуем ещё раз…")
                continue

        try:
            started = time.time()
            register_in_app(phone_id, email, nick, ka_password, log=log)
            log(f"{email}: ждём письмо KA (до {mail_timeout} с)…")
            mail, folder = wait_registration_email(
                email, email_password, inbox_uid_before,
                timeout=mail_timeout, log=log,
            )
            if mail is None:
                raise KaRegisterError(f"письмо KA не пришло за {mail_timeout} с")
            elapsed = time.time() - started
            if static_mode:
                proxy = _proxy_row_from_static(static_row, owner_id)
                db.session.add(proxy)
                db.session.flush()
                duoplus_proxy_id = static_row.duoplus_proxy_id
            _save_existing_account(
                account, nick=nick, account_password=ka_password, proxy=proxy,
                geo=geo, phone_id=phone_id, mail=mail, folder=folder,
                inbox_uid_before=inbox_uid_before, log=log,
            )
            link = mail.get("registration_link") or ""
            log(f"{email}: ГОТОВО за {elapsed:.1f} с; ссылка: {link[:120]}")
            return {
                "status": "created", "account_id": account.id, "email": email,
                "nick": nick, "password": ka_password, "plz": geo.get("plz") or "",
                "exit_ip": geo.get("ip") or "", "proxy_id": proxy.id,
                "proxy": proxy.one_line, "link": link,
                "mail_seconds": round(elapsed, 1),
                "duoplus_proxy_id": duoplus_proxy_id,
                "static_proxy": static_mode,
            }
        except Exception as error:  # noqa: BLE001
            if static_mode:
                log(
                    f"{email}: попытка {attempt} "
                    f"(статичный прокси {static_row.address}) не удалась: {error}"
                )
                try:
                    db.session.rollback()
                except Exception:  # noqa: BLE001
                    pass
                proxy_id = getattr(static_row, "id", None)
                if attempt < max_proxy_tries:
                    log(f"{email}: повторяем на том же статичном прокси {static_row.address}…")
            else:
                log(f"{email}: попытка {attempt} (прокси #{proxy.id}) не удалась: {error}")
                try:
                    proxy.status = "dead"
                    proxy.note = (
                        f"exit {geo.get('ip') or '?'}; рег. KA не удалась: {str(error)[:160]}"
                    )[:255]
                    db.session.commit()
                except Exception:  # noqa: BLE001
                    db.session.rollback()
                proxy_id = proxy.id
                if attempt < max_proxy_tries:
                    log(f"{email}: меняю прокси и пробуем ещё раз…")
            if attempt >= max_proxy_tries:
                result = {
                    "status": "no_mail" if "письмо KA не пришло" in str(error) else "failed",
                    "email": email, "error": str(error), "proxy_id": proxy_id,
                    "password": ka_password, "nick": nick,
                }
                if static_mode:
                    result["static_proxy"] = True
                return result
            continue
    result = {"status": "failed", "email": email, "error": "попытки закончились"}
    if static_mode:
        result["static_proxy"] = True
    return result
