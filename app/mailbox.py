"""Чтение почты GMX/WEB.DE по IMAP.

Пароль берётся из аккаунта (``Account.email_password``) — он уже в базе.
IMAP-серверы GMX и WEB.DE пускают с сервера напрямую, без VPN и прокси
(проверено: логин проходит, блокировок нет).

Модуль ничего не пишет в базу: он только читает ящик и возвращает
разобранные письма. Сохранение — в ``app.mailpoll``.
"""
from __future__ import annotations

import email
import html as html_lib
import imaplib
import json
import re
import smtplib
import ssl
from datetime import datetime
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import formatdate, parsedate_to_datetime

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

# SMTP для ответов с сайта. Порт 587 + STARTTLS поддерживают оба сервиса.
SMTP_HOSTS = {
    "gmx.de": "smtp.gmx.net",
    "gmx.net": "smtp.gmx.net",
    "gmx.at": "smtp.gmx.net",
    "gmx.ch": "smtp.gmx.net",
    "web.de": "smtp.web.de",
}
SMTP_PORT = 587

_LINK_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)
_HREF_RE = re.compile(r"""href=["']([^"']+)["']""", re.IGNORECASE)

# Что считаем ссылкой подтверждения регистрации.
_REGISTRATION_HINTS = (
    "bestaetigen", "bestätigen", "confirm", "registrier", "aktivier",
    "verify", "willkommen", "anmeldung", "konto-aktivier", "verification",
)

# Темы писем поддержки Kleinanzeigen.
_SUPPORT_HINTS = (
    "anfrage", "ihre nachricht", "antwort auf", "ticket", "fall",
    "sperrung", "entsperr", "nutzerkonto", "konto", "meldung",
)

# Это НЕ ответ ТП: переписка с покупателями, уведомления о ценах, наши же
# письма, которые сайт присылает копией.
# ВАЖНО: «[Kleinanzeigen] Betreff: …» сюда НЕ входит — так оформлены ответы
# поддержки. Их отличаем по отправителю «Support - Kleinanzeigen».
_NOISE_HINTS = (
    "nutzer-anfrage", "antwort zur anzeige", "anfrage zu deiner anzeige",
    "wurde im preis reduziert", "warnung zum kontakt",
    "neue nachricht", "deine anzeige wurde", "merkzettel",
    "bewertung", "rezension", "gutschein", "newsletter",
    # предложения, акции, «подарки» — не регистрация и не ТП
    "du hast ein angebot", "angebot für", "warten auf dich",
    "offene angebot", "jetzt sichern", "nur für dich", "rabatt",
    "deine anzeigenübersicht", "anzeigenübersicht", "noch online",
)

_REGISTRATION_SUBJECTS = (
    "bestätigen", "bestaetigen", "willkommen", "registrier",
    "e-mail-adresse", "konto aktivieren", "aktiviere dein konto",
    "anmeldung abschließen", "anmeldung abschliessen",
    "schließe deine registrierung", "schliesse deine registrierung",
)

# Фразы, которые в теле письма точно означают регистрацию. Проверять тело
# «на любое слово» нельзя: «Angebot» и «registriert» встречаются в письмах о
# предложениях и рассылках, из-за этого они попадали в регистрации.
_REGISTRATION_BODY = (
    "bestätige jetzt deine e-mail-adresse",
    "bestaetige jetzt deine e-mail-adresse",
    "bestätige deine e-mail-adresse",
    "bestaetige deine e-mail-adresse",
    "um die aktivierung abzuschließen",
    "um die aktivierung abzuschliessen",
    "schließe deine registrierung ab",
    "schliesse deine registrierung ab",
)

# «Wir haben deine Anfrage erhalten» — обращение в ТП точно отправлено.
_RECEIPT_SUBJECTS = (
    "wir haben deine anfrage erhalten",
    "anfrage erhalten",
    "deine anfrage ist bei uns eingegangen",
)

# «Löschung Deiner Anzeige» — из него берём номера удалённых объявлений.
_DELETION_SUBJECTS = (
    "löschung deiner anzeige",
    "loeschung deiner anzeige",
    "löschung ihrer anzeige",
)

# Объявление ВЫСТАВЛЕНО (только своё!). «Neue Anzeige von X» — это спам
# Кляза про чужие объявления, его игнорируем.
_LISTING_SUBJECTS = (
    "erfolgreich veröffentlicht",
    "erfolgreich veroeffentlicht",
    "wurde erfolgreich veröffentlicht",
    "wurde erfolgreich veroeffentlicht",
)

# Мусорные ссылки в письмах KA: логотип, соцсети, помощь, условия.
_NOISE_LINK_PARTS = (
    "hilfe.kleinanzeigen.de", "themen.kleinanzeigen.de", "impressum",
    "datenschutz", "nutzungsbedingungen", "abmelden", "unsubscribe",
    "facebook.com", "instagram.com", "youtube.com", "tiktok.com",
    "threads.net", "pinterest.", "apps.apple.com", "play.google.com",
)

# Признаки ссылки подтверждения регистрации.
_CONFIRM_HINTS = (
    "verifizier", "confirm", "uuid=", "bestaetigen", "bestätigen",
    "aktivier", "registrier", "token=", "verification",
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


def _text_and_html(message):
    """(текст, html) письма."""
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
    return plain, html


def _strip_html(html):
    stripped = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    stripped = re.sub(r"<[^>]+>", " ", stripped)
    stripped = html_lib.unescape(stripped)
    stripped = re.sub(r"&zwnj;?", "", stripped)
    stripped = re.sub(r"\s+", " ", stripped)
    return stripped.strip()


def _text_of(message):
    """Текст письма: сначала text/plain, иначе вычищенный HTML."""
    plain, html = _text_and_html(message)
    if plain.strip():
        return plain
    return _strip_html(html) if html else ""


def _links_in(text):
    seen, links = set(), []
    for match in _LINK_RE.findall(text or ""):
        url = match.rstrip(".,;)»\"'")
        if url.lower() in seen:
            continue
        seen.add(url.lower())
        links.append(url)
    return links


def is_paypal(sender, subject=""):
    """Настоящее письмо PayPal, а не просто письмо из его ящика.

    В ящике PayPal-аккаунта лежит вся почта — Kleinanzeigen, рассылки, — и
    уведомлять о ней как о PayPal нельзя. Смотрим отправителя: у писем PayPal
    в нём всегда есть «paypal». Тему — только если отправитель пустой.
    """
    sender_l = (sender or "").lower()
    if sender_l:
        return "paypal" in sender_l
    return "paypal" in (subject or "").lower()


def classify(sender, subject, text):
    """Тип письма.

    registration — подтверждение регистрации;
    receipt      — «Wir haben deine Anfrage erhalten» (письмо дошло до ТП);
    deletion     — «Löschung Deiner Anzeige» (номера удалённых объявлений);
    support      — ответ живого человека из поддержки;
    blocked      — автоуведомление о блокировке;
    other        — всё остальное.
    """
    sender_l = (sender or "").lower()
    subject_l = (subject or "").lower()

    if "kleinanzeigen" not in sender_l and "kleinanzeigen" not in subject_l:
        return "other"

    if any(word in subject_l for word in _RECEIPT_SUBJECTS):
        return "receipt"

    if any(word in subject_l for word in _DELETION_SUBJECTS):
        return "deletion"

    # Объявление выставлено (в том числе «Neue Anzeige von <ник>»).
    if any(word in subject_l for word in _LISTING_SUBJECTS):
        return "listing"

    # Ответ поддержки: отправитель «Support - Kleinanzeigen».
    if "support" in sender_l:
        return "support"

    # Автоматическое уведомление о блокировке (не ответ человека).
    if "sperrung deines nutzerkontos" in subject_l:
        return "blocked"

    # Переписка с покупателями и прочая мишура — не наше.
    if any(word in subject_l for word in _NOISE_HINTS):
        return "other"

    if any(word in subject_l for word in _REGISTRATION_SUBJECTS):
        return "registration"

    body_l = (text or "").lower()[:3000]
    # Регистрация по телу — только по точным фразам, иначе в неё попадают
    # письма о предложениях и рассылки.
    if any(phrase in body_l for phrase in _REGISTRATION_BODY):
        return "registration"
    return "other"


def _norm(text):
    """Приводит umlauts к ASCII: «endgültig» и «endgueltig» станут одним.

    В письмах встречаются оба написания (зависит от кодировки и от того,
    кто писал), поэтому сравниваем в нормализованном виде.
    """
    value = (text or "").lower()
    for source, target in (
        ("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss"),
        ("&auml;", "ae"), ("&ouml;", "oe"), ("&uuml;", "ue"),
    ):
        value = value.replace(source, target)
    return value


def support_outcome(subject, text):
    """Что решил ТП: unlocked / all_gesperrt / pending / (пусто).

    Формулировки взяты из реальных писем «Support - Kleinanzeigen».
    Если ни один образец не совпал — возвращаем пустую строку: пусть
    владелец посмотрит сам, а мы не поставим неверную метку.
    """
    body = _norm((subject or "") + " " + (text or ""))

    # 1. Отказ. Именно эти фразы встречаются в письмах из «ALL gesperrt».
    refused = (
        "entscheidung ist endgültig",
        "vom handel auf unserer plattform auszuschließen",
        "vom handel auf unserer plattform auszuschliessen",
        "anmeldung über ihr nutzerkonto ist nicht mehr möglich",
        "abstand von unserem marktplatz zu nehmen",
        "nicht für eine neue verifizierung freigeben",
        "dauerhaften ausschluss",
        "dauerhaft gesperrt",
        "bleibt gesperrt",
        "sperrung bleibt bestehen",
    )
    if any(_norm(marker) in body for marker in refused):
        return "all_gesperrt"

    # 2. Разблокировка. Пример: «Somit können wir dein Nutzerkonto
    # verifizieren… du kannst dich wieder wie gewohnt einloggen».
    unlocked = (
        "konto wurde entsperrt",
        "nutzerkonto wurde entsperrt",
        "wieder freigeschaltet",
        "konto ist wieder aktiv",
        "können wir dein nutzerkonto verifizieren",
        "können wir ihr nutzerkonto verifizieren",
        "koennen wir dein nutzerkonto verifizieren",
        "koennen wir ihr nutzerkonto verifizieren",
        "du kannst dich wieder wie gewohnt",
        "sie können sich wieder wie gewohnt",
        "sie koennen sich wieder wie gewohnt",
        "wieder wie gewohnt in dein nutzerkonto einloggen",
        "wieder wie gewohnt in ihr nutzerkonto einloggen",
        "konto wiederhergestellt",
        "wieder freigegeben",
        # «Anzeige» вместо «Konto»: ТП восстановил объявление, а не аккаунт.
        # Пример: «Deine Anzeige wurde wiederhergestellt».
        "anzeige wurde wiederhergestellt",
        "anzeigen wurden wiederhergestellt",
        "anzeige wiederhergestellt",
        "anzeigen wiederhergestellt",
        "anzeige ist wieder online",
        "anzeigen sind wieder online",
        "anzeige wurde wieder freigeschaltet",
        "anzeige wieder freigeschaltet",
        "anzeige wurde wieder aktiviert",
        "anzeige ist wieder aktiv",
        # «…dass die Anzeige unseren Grundsätzen entspricht» — решение в
        # пользу продавца, объявление вернули.
        "anzeige entspricht unseren grundsaetzen",
        "anzeigen entsprechen unseren grundsaetzen",
        "entspricht unseren grundsaetzen",
        "kein verstoss gegen unsere grundsaetze",
        "keinen verstoss gegen unsere grundsaetze",
        # «…dass dir dein Nutzerkonto wieder uneingeschränkt zur Verfügung
        # steht» — стандартная формулировка снятия блокировки.
        "nutzerkonto wieder uneingeschraenkt zur verfuegung",
        "konto wieder uneingeschraenkt zur verfuegung",
        "wieder uneingeschraenkt zur verfuegung",
        "uneingeschraenkt zur verfuegung steht",
        "nutzerkonto wieder zur verfuegung steht",
        "sperrung wurde aufgehoben",
        "sperrung aufgehoben",
        "konto wurde wieder freigegeben",
        "einschraenkung wurde aufgehoben",
    )
    if any(_norm(marker) in body for marker in unlocked):
        return "unlocked"

    # 3. «Ждите»: автоответ и письмо о задержке.
    pending_markers = (
        "weiterhin bei uns im system",
        "anfrage ist bei uns eingegangen",
        "wir haben deine anfrage erhalten",
        "deine anfrage (",
        "etwas geduld",
        "dauert leider etwas laenger",
        "in bearbeitung",
        "schnellstmoeglich darum",
    )
    if any(_norm(marker) in body for marker in pending_markers):
        return "pending"

    return ""


def registration_links(links):
    """Все ссылки подтверждения регистрации, в порядке появления.

    В письмах KA есть ещё логотип, соцсети, помощь, условия — их отбрасываем.
    Остаются ссылки вида ``m-benutzer-verifizieren.html?uuid=…``.
    """
    picked, seen = [], set()
    for url in links or []:
        low = url.lower()
        if "kleinanzeigen" not in low:
            continue
        if any(part in low for part in _NOISE_LINK_PARTS):
            continue

        # Главная страница без пути — это логотип, а не подтверждение.
        tail = low.split("kleinanzeigen.de", 1)[-1]
        path = tail.split("?", 1)[0]
        if path in ("", "/"):
            continue

        if not any(hint in low for hint in _CONFIRM_HINTS):
            continue
        if low in seen:
            continue
        seen.add(low)
        picked.append(url)
    return picked


def registration_link(links):
    """Первая ссылка подтверждения (для совместимости)."""
    found = registration_links(links)
    return found[0] if found else ""


def registration_stage(subject):
    """Какая это ссылка: первая (письмо пришло) или напоминание.

    «Aktiviere dein Konto…» приходит сразу после регистрации — это сигнал,
    что письмо от Кляза дошло. «Schließe deine Registrierung ab» — то
    письмо, по ссылке из которого регистрируемся (даётся ещё сутки).
    """
    low = (subject or "").lower()
    if "schließe deine registrierung" in low or "schliesse deine registrierung" in low:
        return "reminder"
    if "registrierung" in low and "ab" in low:
        return "reminder"
    return "first"


# Номера объявлений в письмах «Löschung»: `deine Anzeige "…" (3559372032)`.
_AD_NUMBER_RE = re.compile(r"\((\d{8,12})\)")
_AD_TITLE_RE = re.compile(r'Anzeige\s+"([^"]{1,200})"')


def deleted_ads(text):
    """(номера, заголовки) удалённых объявлений из письма «Löschung»."""
    body = text or ""
    numbers, titles = [], []

    for match in _AD_NUMBER_RE.findall(body):
        if match not in numbers:
            numbers.append(match)
    for match in _AD_TITLE_RE.findall(body):
        title = re.sub(r"\s+", " ", html_lib.unescape(match)).strip()
        if title and title not in titles:
            titles.append(title)

    return numbers, titles


# Ник в теме «Neue Anzeige von <ник>».
_LISTING_NICK_RE = re.compile(r"neue\s+anzeigen?\s+von\s+(.+)$", re.IGNORECASE)

# Ник из письма о публикации: «Vielen Dank, inesmadav! Deine Anzeige…».
_PUBLISHED_NICK_RE = re.compile(r"Vielen\s+Dank,\s*(.+?)!", re.IGNORECASE)

# Название товара в теме: Anzeige „Bowers Wilkins DM601 S3 paar‟ erfolgreich…
_PUBLISHED_TITLE_RE = re.compile(
    r"Anzeige\s+[„\"'](.+?)[“\"'‟]\s+(?:wurde\s+)?erfolgreich",
    re.IGNORECASE | re.DOTALL,
)

# Название после «erfolgreich veröffentlicht. 🎉 <название>» — запасной путь.
_PUBLISHED_BODY_RE = re.compile(
    r"erfolgreich\s+ver(?:ö|oe)ffentlicht\.?\s*[^\w]*\s*(.{3,150}?)\s+"
    r"(?:Anzeige verwalten|Anzeige\s+verwalten)",
    re.IGNORECASE | re.DOTALL,
)

# Номер объявления: articles=3537609914:65 или adId=3537609914.
_AD_ID_RE = re.compile(r"(?:articles=|adId=)(\d{6,})", re.IGNORECASE)

# Цена в письме о публикации: «200 € VB», «1.250 €», «15,50 €».
_PRICE_RE = re.compile(r"(\d{1,3}(?:[.\s]\d{3})*|\d+)(?:,(\d{2}))?\s*€\s*(VB)?")


def listing_price(text):
    """Цена объявления из письма («200 € VB» -> «200 € VB»)."""
    match = _PRICE_RE.search(text or "")
    if not match:
        return ""
    whole, cents, vb = match.group(1), match.group(2), match.group(3)
    value = whole.replace(".", "").replace(" ", "")
    price = f"{value},{cents} €" if cents else f"{value} €"
    if vb:
        price += " VB"
    return price


def listing_info(subject, text, links=None):
    """(ник, [названия], номер объявления, цена) из письма о публикации."""
    nick = ""
    match = _PUBLISHED_NICK_RE.search(text or "")
    if match:
        nick = match.group(1).strip()[:120]

    titles = []
    match = _PUBLISHED_TITLE_RE.search(subject or "")
    if match:
        title = re.sub(r"\s+", " ", html_lib.unescape(match.group(1))).strip()
        if len(title) >= 3:
            titles.append(title[:200])

    if not titles:
        match = _PUBLISHED_BODY_RE.search(text or "")
        if match:
            title = re.sub(r"\s+", " ", html_lib.unescape(match.group(1))).strip(" -–—")
            if len(title) >= 3:
                titles.append(title[:200])

    ad_id = ""
    for url in links or []:
        found = _AD_ID_RE.search(url or "")
        if found:
            ad_id = found.group(1)
            break
    if not ad_id:
        found = _AD_ID_RE.search(text or "")
        if found:
            ad_id = found.group(1)

    return nick, titles[:10], ad_id, listing_price(text)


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

    plain, html = _text_and_html(message)
    text = plain.strip() or _strip_html(html)

    links = _links_in(text)
    # В HTML ссылки живут в href, а не в тексте — забираем и оттуда.
    if html:
        for href in _HREF_RE.findall(html):
            href = href.strip()
            if not href.lower().startswith(("http://", "https://")):
                continue
            if href.lower() not in {item.lower() for item in links}:
                links.append(href)

    kind = classify(sender, subject, text)
    # Итог ТП считаем только для ответов поддержки. Автоуведомление о
    # блокировке — не «ALL gesperrt»: статус ставит mailpoll.
    outcome = support_outcome(subject, text) if kind == "support" else ""

    confirm_links = registration_links(links) if kind == "registration" else []
    stage = registration_stage(subject) if kind == "registration" else ""

    ad_numbers, ad_titles = ([], [])
    if kind == "deletion":
        ad_numbers, ad_titles = deleted_ads(text)

    listing_nick, listing_titles, ad_id, ad_price = ("", [], "", "")
    if kind == "listing":
        listing_nick, listing_titles, ad_id, ad_price = listing_info(
            subject, text, links
        )

    snippet = re.sub(r"\s+", " ", text).strip()[:600]
    return {
        "uid": int(uid),
        "sender": sender[:255],
        "subject": subject[:255],
        "received_at": received,
        "snippet": snippet,
        "links": links[:30],
        "kind": kind,
        "registration_link": confirm_links[0] if confirm_links else "",
        "registration_links": confirm_links,
        "registration_stage": stage,
        "support_outcome": outcome,
        "ad_numbers": ad_numbers,
        "ad_titles": ad_titles,
        "listing_nick": listing_nick,
        "listing_titles": listing_titles,
        "ad_id": ad_id,
        "ad_price": ad_price,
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


# Папка «Отправленные» помечается флагом \Sent или называется по-разному.
_SENT_NAMES = (
    "sent", "sent items", "sent messages", "gesendet", "gesendete objekte",
    "отправленные",
)
_LIST_LINE_RE = re.compile(
    rb'^\((?P<flags>[^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$'
)


def _folder_name(raw):
    name = (raw or b"").strip()
    if name.startswith(b'"') and name.endswith(b'"'):
        name = name[1:-1].replace(b'\\"', b'"').replace(b"\\\\", b"\\")
    return name.decode("utf-8", "replace")


def _sent_folder(imap):
    """Имя папки «Отправленные» или None."""
    try:
        status, data = imap.list()
    except imaplib.IMAP4.error:
        return None
    if status != "OK":
        return None
    for line in data or []:
        if not isinstance(line, bytes):
            continue
        match = _LIST_LINE_RE.match(line)
        if not match:
            continue
        flags = match.group("flags")
        name = _folder_name(match.group("name"))
        if b"\\Sent" in flags or name.lower() in _SENT_NAMES:
            return name
    return None


def _expunge_all(imap):
    """Удаляет все письма в открытой папке. Возвращает их количество."""
    status, data = imap.search(None, "ALL")
    ids = data[0].split() if status == "OK" and data and data[0] else []
    for start in range(0, len(ids), 400):
        imap.store(b",".join(ids[start:start + 400]), "+FLAGS", "\\Deleted")
    if ids:
        imap.expunge()
    return len(ids)


def wipe_inbox_and_sent(address, password):
    """Стирает все письма из «Входящих» и «Отправленных».

    Возвращает {папка: сколько писем удалено}. Спам, корзину и прочие папки
    не трогаем — только входящие и отправленные.
    """
    host = host_for(address)
    if not host:
        raise MailError("Не удалось определить почтовый сервер для этого адреса")

    try:
        imap = imaplib.IMAP4_SSL(host, 993, timeout=30)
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

        # Входящие обязательны: если не открылись — это ошибка, а не «0 писем».
        status, _ = imap.select("INBOX", readonly=False)
        if status != "OK":
            raise MailError(f"Не удалось открыть INBOX у {address}")
        removed = {"INBOX": _expunge_all(imap)}

        sent = _sent_folder(imap)
        if sent and sent.upper() != "INBOX":
            try:
                status, _ = imap.select(f'"{sent}"', readonly=False)
                if status == "OK":
                    removed[sent] = _expunge_all(imap)
            except imaplib.IMAP4.error:
                # Папка «Отправленные» недоступна — входящие уже стёрты.
                pass
        return removed
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass


def fetch_message(address, password, uid):
    """Полное письмо по UID: заголовки, текст и ссылки.

    В базе хранится только сниппет, а полный текст тянем из ящика по
    требованию — так не держим в базе все письма.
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

        status, data = imap.uid("FETCH", str(int(uid)), "(BODY.PEEK[])")
        raw = None
        for item in data or []:
            if isinstance(item, tuple) and len(item) > 1:
                raw = item[1]
                break
        if not raw:
            raise MailError("Письмо уже удалено из ящика или недоступно")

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

        plain, html = _text_and_html(message)
        text = plain.strip() or _strip_html(html)
        links = _links_in(text)
        if html:
            for href in _HREF_RE.findall(html):
                href = href.strip()
                if not href.lower().startswith(("http://", "https://")):
                    continue
                if href.lower() not in {item.lower() for item in links}:
                    links.append(href)

        return {
            "uid": int(uid),
            "sender": sender,
            "reply_to": _decode(message.get("Reply-To")) or sender,
            "message_id": (message.get("Message-ID") or "").strip(),
            "references": (message.get("References") or "").strip(),
            "subject": subject,
            "received_at": received,
            "text": text,
            "html": html,
            "links": links,
        }
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass


def send_reply(address, password, *, to, subject, body,
               in_reply_to="", references=""):
    """Отправляет ответ через SMTP ящика (GMX/WEB.DE)."""
    host = SMTP_HOSTS.get((address or "").rsplit("@", 1)[-1].lower())
    if not host:
        raise MailError(f"Не знаю SMTP для {address}")

    message = EmailMessage()
    message["From"] = address
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
    if references:
        message["References"] = references
    message.set_content(body)

    try:
        with smtplib.SMTP(host, SMTP_PORT, timeout=25) as smtp:
            smtp.ehlo()
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
            smtp.login(address, password)
            smtp.send_message(message)
    except smtplib.SMTPAuthenticationError as error:
        raise MailAuthError(
            f"SMTP не принял пароль почты для {address}"
        ) from error
    except (smtplib.SMTPException, OSError) as error:
        raise MailError(f"Не удалось отправить через {host}: {error}") from error


def check_login(address, password):
    """Быстрая проверка: пускает ли ящик по IMAP.

    Возвращает (ok, message). Письма не читает — только вход и выход.
    """
    host = host_for(address)
    if not host:
        return False, "не удалось определить почтовый сервер"

    try:
        imap = imaplib.IMAP4_SSL(host, 993, timeout=20)
    except Exception as error:  # noqa: BLE001
        return False, f"{host} недоступен: {error}"

    try:
        try:
            imap.login(address, password)
        except imaplib.IMAP4.error as error:
            text = str(error)
            low = text.lower()
            if "too many" in low or "limit" in low or "block" in low:
                return False, f"GMX ограничил вход: {text}"
            return False, "Вход отклонён: неверный пароль или IMAP закрыт"
        return True, "Вход работает"
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass


def dump_links(links):
    return json.dumps(list(links or []), ensure_ascii=False)