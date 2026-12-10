"""Чтение почты GMX/WEB.DE по IMAP.

Пароль берётся из аккаунта (``Account.email_password``) — он уже в базе.
IMAP-серверы GMX и WEB.DE пускают с сервера напрямую, без VPN и прокси
(проверено: логин проходит, блокировок нет).

Модуль ничего не пишет в базу: он только читает ящик и возвращает
разобранные письма. Сохранение — в ``app.mailpoll``.
"""
from __future__ import annotations

import email
import imaplib
import json
import re
from datetime import datetime
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime

# Сколько писем забирать при первом знакомстве с ящиком (чтобы не тянуть
# всю историю, но понять контекст).
INITIAL_LIMIT = 15

HOSTS = {
    "gmx.de": "imap.gmx.net",
    "gmx.net": "imap.gmx.net",
    "gmx.at": "imap.gmx.net",
    "gmx.ch": "imap.gmx.net",
    "web.de": "imap.web.de",
}

_LINK_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)

# Что считаем ссылкой подтверждения регистрации.
_REGISTRATION_HINTS = (
    "bestaetigen", "bestätigen", "confirm", "registrier", "aktivier",
    "verify", "willkommen", "anmeldung", "konto-aktivier",
)

# Темы писем поддержки Kleinanzeigen.
_SUPPORT_HINTS = (
    "anfrage", "nutzer-anfrage", "ihre nachricht", "antwort auf",
    "ticket", "fall", "meldung", "sperrung", "entsperr",
)

_REGISTRATION_SUBJECTS = (
    "bestätigen", "bestaetigen", "willkommen", "registrier", "e-mail-adresse",
    "konto aktivieren", "anmeldung abschließen", "anmeldung abschliessen",
)


class MailError(RuntimeError):
    """Ошибка доступа к ящику, пригодная для показа человеку."""


class MailAuthError(MailError):
    """Пароль не подошёл или ящик заблокирован."""


def host_for(address):
    domain = (address or "").split("@")[-1].strip().lower()
    if domain in HOSTS:
        return HOSTS[domain]
    # Неизвестный домен: пробуем стандартное имя.
    return f"imap.{domain}" if domain else ""


def _decode(value):
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:  # noqa: BLE001 — битые заголовки не должны ронять опрос
        return str(value)


def _text_of(message):
    """Текст письма: сначала text/plain, иначе вычищенный HTML."""
    plain, html = "", ""
    if message.is_multipart():
        for part in message.walk():
            ctype = part.get_content_type()
            if part.get_content_maintype() == "multipart":
                continue
            if ctype not in ("text/plain", "text/html"):
                continue
            try:
                payload = part.get_payload(decode=True) or b""
                charset = part.get_content_charset() or "utf-8"
                body = payload.decode(charset, "replace")
            except Exception:  # noqa: BLE001
                continue
            if ctype == "text/plain" and not plain:
                plain = body
            elif ctype == "text/html" and not html:
                html = body
    else:
        try:
            payload = message.get_payload(decode=True) or b""
            charset = message.get_content_charset() or "utf-8"
            body = payload.decode(charset, "replace")
        except Exception:  # noqa: BLE001
            body = ""
        if message.get_content_type() == "text/html":
            html = body
        else:
            plain = body

    if plain.strip():
        return plain
    if html:
        stripped = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
        stripped = re.sub(r"<[^>]+>", " ", stripped)
        stripped = re.sub(r"&nbsp;?", " ", stripped)
        stripped = re.sub(r"\s+", " ", stripped)
        return stripped
    return ""


def _links_in(text):
    seen, links = set(), []
    for match in _LINK_RE.findall(text or ""):
        url = match.rstrip(".,;)»\"'")
        if url.lower() in seen:
            continue
        seen.add(url.lower())
        links.append(url)
    return links


def classify(sender, subject, text):
    """Тип письма: registration / support / other."""
    sender_l = (sender or "").lower()
    subject_l = (subject or "").lower()

    if "kleinanzeigen" not in sender_l and "kleinanzeigen" not in subject_l:
        return "other"

    if any(word in subject_l for word in _REGISTRATION_SUBJECTS):
        return "registration"
    if any(word in subject_l for word in _SUPPORT_HINTS):
        return "support"

    body_l = (text or "").lower()[:3000]
    if "kleinanzeigen" in body_l:
        if any(word in body_l for word in _REGISTRATION_SUBJECTS):
            return "registration"
        if any(word in body_l for word in _SUPPORT_HINTS):
            return "support"
    return "other"


def registration_link(links):
    """Ссылка подтверждения регистрации (или первая ссылка на KA)."""
    for url in links:
        low = url.lower()
        if "kleinanzeigen" in low and any(hint in low for hint in _REGISTRATION_HINTS):
            return url
    for url in links:
        if "kleinanzeigen" in url.lower():
            return url
    return links[0] if links else ""


def parse_message(raw, uid):
    """bytes письма -> dict для сохранения."""
    message = email.message_from_bytes(raw)
    sender = _decode(message.get("From"))
    subject = _decode(message.get("Subject"))
    date_header = message.get("Date")

    received = None
    if date_header:
        try:
            received = parsedate_to_datetime(date_header)
            if received.tzinfo is not None:
                received = received.astimezone().replace(tzinfo=None)
        except (TypeError, ValueError):
            received = None

    text = _text_of(message)
    links = _links_in(text)
    kind = classify(sender, subject, text)

    snippet = re.sub(r"\s+", " ", text).strip()[:600]
    return {
        "uid": int(uid),
        "sender": sender[:255],
        "subject": subject[:255],
        "received_at": received,
        "snippet": snippet,
        "links": links[:20],
        "kind": kind,
        "registration_link": registration_link(links) if kind == "registration" else "",
    }


def _uid_list(data):
    ids = []
    for chunk in data or []:
        if isinstance(chunk, bytes):
            for part in chunk.split():
                if part.isdigit():
                    ids.append(int(part))
    return sorted(set(ids))


def fetch_new(address, password, last_uid=0, limit=None):
    """Новые письма ящика.

    ``last_uid`` — UID последнего уже обработанного письма. При 0 забираем
    только хвост ящика (``INITIAL_LIMIT``), чтобы не тянуть историю.
    """
    host = host_for(address)
    if not host:
        raise MailError("Не удалось определить почтовый сервер для этого адреса")

    try:
        imap = imaplib.IMAP4_SSL(host, 993, timeout=25)
    except Exception as error:  # noqa: BLE001
        raise MailError(f"{host} недоступен: {error}") from error

    try:
        try:
            imap.login(address, password)
        except imaplib.IMAP4.error as error:
            text = str(error)
            low = text.lower()
            if "too many" in low or "limit" in low or "block" in low:
                raise MailAuthError(
                    f"GMX ограничил вход в {address}: {text}"
                ) from error
            raise MailAuthError(f"Неверный пароль почты для {address}") from error

        status, _ = imap.select("INBOX", readonly=True)
        if status != "OK":
            raise MailError(f"Не удалось открыть INBOX у {address}")

        if last_uid:
            status, data = imap.uid("SEARCH", None, f"UID {last_uid + 1}:*")
            uids = _uid_list(data)
            # Сервер может вернуть последний UID, даже если новых нет.
            uids = [uid for uid in uids if uid > last_uid]
        else:
            status, data = imap.uid("SEARCH", None, "ALL")
            uids = _uid_list(data)[-INITIAL_LIMIT:]

        if not uids:
            return []

        if limit:
            uids = uids[-limit:]

        messages = []
        for uid in uids:
            status, data = imap.uid("FETCH", str(uid), "(BODY.PEEK[])")
            if status != "OK" or not data:
                continue
            raw = None
            for item in data:
                if isinstance(item, tuple) and len(item) > 1:
                    raw = item[1]
                    break
            if not raw:
                continue
            try:
                messages.append(parse_message(raw, uid))
            except Exception:  # noqa: BLE001 — одно битое письмо не должно ломать опрос
                continue
        return messages
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass


def dump_links(links):
    return json.dumps(list(links or []), ensure_ascii=False)