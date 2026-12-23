"""Опрос почты аккаунтов и раскладка писем по базе.

Кого опрашиваем: вкладки «Ожидание», «В работе» и проданные
(настраивается ``MAIL_POLL_TABS``), чтобы не дёргать GMX сотнями логинов
и видеть блокировки даже у нормальных рабочих аккаунтов. Каждый ящик
опрашивается не чаще ``MAIL_POLL_EVERY_MINUTES``; после ошибки входа
ящик отдыхает ``MAIL_AUTH_BACKOFF_HOURS``.

Опрос идёт по UID: ``Account.mail_uid_last`` — последнее уже обработанное
письмо, поэтому повторно историю не тянем.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy import or_, select

from app import db, mailbox
from app.models import (
    Account, MailMessage, Log, PayPalAccount, PayPalMail,
)

# Сколько новых писем отдавать боту за один цикл (чтобы не залить чат).
NOTIFY_LIMIT = 15

# Сколько отказов входа подряд считать лимитом сервера, а не паролями.
AUTH_FAILURE_LIMIT = 3


def enabled():
    return bool(current_app.config.get("MAIL_POLL_ENABLED", True))


# Предохранитель: если GMX начал отвечать «слишком много запросов»,
# Предохранитель: если почтовый сервер начал отбивать входы, останавливаем
# весь опрос на время, чтобы не получить блокировку ящиков.
_pause_until = None


def _pause_polling(minutes=None):
    """Ставит опрос на паузу: почтовый сервер не любит частые входы."""
    global _pause_until
    if minutes is None:
        minutes = int(current_app.config.get("MAIL_PAUSE_MINUTES", 60))
    _pause_until = datetime.utcnow() + timedelta(minutes=minutes)
    current_app.logger.warning(
        "почта: опрос остановлен на %s мин (лимит входов)", minutes
    )


def paused():
    """Опрос на паузе после лимита со стороны почтового сервера."""
    global _pause_until

    # Пауза, заданная вручную через настройку (например, после блокировки).
    manual = (current_app.config.get("MAIL_PAUSE_UNTIL") or "").strip()
    if manual:
        try:
            until = datetime.fromisoformat(manual)
        except ValueError:
            until = None
        if until is not None and datetime.utcnow() < until:
            return True

    if _pause_until is None:
        return False
    if datetime.utcnow() >= _pause_until:
        _pause_until = None
        return False
    return True


def poll_tabs():
    raw = (current_app.config.get("MAIL_POLL_TABS") or "pending,working,sold").strip()
    return {part.strip() for part in raw.split(",") if part.strip()}


def _blocked_status(account):
    """Аккаунт закрыт Клязом (Gesperrt / ALL gesperrt / «заблокирован»)."""
    status = (account.status or "").strip().lower()
    if not status:
        return False
    return "gesperrt" in status or "blocked" in status or "заблок" in status


def poll_accounts():
    """Аккаунты, которые надо опросить прямо сейчас."""
    tabs = poll_tabs()
    every = max(1, int(current_app.config.get("MAIL_POLL_EVERY_MINUTES", 20)))
    # Пауза после ошибки входа растёт с числом неудач подряд. Первая
    # неудача — короткая: чаще всего это лимит сервера или только что
    # исправленный пароль, ждать шесть часов незачем.
    backoff_steps = [
        timedelta(minutes=float(current_app.config.get("MAIL_AUTH_BACKOFF_1_MIN", 30))),
        timedelta(hours=float(current_app.config.get("MAIL_AUTH_BACKOFF_2_HOURS", 2))),
        timedelta(hours=float(current_app.config.get("MAIL_AUTH_BACKOFF_HOURS", 6))),
    ]
    now = datetime.utcnow()

    # Тестовый режим: пока не убедились, что всё хорошо, трогаем один ящик.
    test_email = (current_app.config.get("MAIL_POLL_TEST_EMAIL") or "").strip().lower()

    # Ящики, куда уже пришло уведомление о блокировке: у проданных они
    # больше не нужны — аккаунт мёртв, опрос прекращаем.
    blocked_accounts = set(db.session.scalars(
        select(MailMessage.account_id).where(MailMessage.kind == "blocked").distinct()
    ))

    rows = db.session.scalars(
        select(Account).where(
            Account.email_password.is_not(None),
            Account.email_password != "",
        ).order_by(Account.mail_checked_at.asc().nullsfirst(), Account.id.asc())
    ).all()

    # Проданные опрашиваем реже: от них нужны только письма о новых
    # объявлениях, остальное неважно.
    sold_every = max(1, int(current_app.config.get("MAIL_SOLD_EVERY_MINUTES", 180)))

    ready = []
    for account in rows:
        if test_email and (account.email or "").strip().lower() != test_email:
            continue

        # «Anmelden» — аккаунт ещё не вошёл, почту в этом статусе не проверяем.
        if (account.status or "").strip().lower() == "anmelden":
            continue

        # «ALL gesperrt» не опрашиваем вообще: аккаунт закрыт навсегда.
        if account.tab_category == "invalid":
            continue

        is_sold = bool(account.sold)
        if is_sold:
            if "sold" not in tabs:
                continue
            # Проданный аккаунт опрашиваем, пока он жив: нужно ловить новые
            # объявления (товар). Как только Кляз закрыл аккаунт — письма
            # больше не нужны, ящик не трогаем.
            if account.id in blocked_accounts or _blocked_status(account):
                continue
            interval = timedelta(minutes=sold_every)
        else:
            if account.tab_category not in tabs:
                continue
            interval = timedelta(minutes=every)

        if account.mail_checked_at and now - account.mail_checked_at < interval:
            continue
        if account.mail_error_at:
            step = min(
                max(int(account.mail_error_count or 1) - 1, 0),
                len(backoff_steps) - 1,
            )
            if now - account.mail_error_at < backoff_steps[step]:
                continue
        ready.append(account)
    return ready


def poll_one(account, *, force=False):
    """Опрашивает один ящик. Возвращает список новых писем."""
    if not (account.email and account.email_password):
        return []

    try:
        messages = mailbox.fetch_new(
            account.email,
            account.email_password,
            last_uid=account.mail_uid_last or 0,
        )
    except mailbox.MailAuthError as error:
        account.mail_error = str(error)[:255]
        account.mail_error_at = datetime.utcnow()
        account.mail_checked_at = datetime.utcnow()
        account.mail_error_count = int(account.mail_error_count or 0) + 1
        db.session.commit()
        raise
    except mailbox.MailError as error:
        account.mail_error = str(error)[:255]
        account.mail_error_at = datetime.utcnow()
        account.mail_checked_at = datetime.utcnow()
        account.mail_error_count = int(account.mail_error_count or 0) + 1
        db.session.commit()
        raise

    fresh = []
    highest = account.mail_uid_last or 0
    for item in messages:
        highest = max(highest, item["uid"])
        exists = db.session.scalar(
            select(MailMessage.id).where(
                MailMessage.account_id == account.id,
                MailMessage.uid == item["uid"],
            ).limit(1)
        )
        if exists:
            continue

        record = MailMessage(
            account_id=account.id,
            uid=item["uid"],
            sender=item["sender"],
            subject=item["subject"],
            received_at=item["received_at"],
            snippet=item["snippet"],
            links=json.dumps(item["links"], ensure_ascii=False),
            kind=item["kind"],
            registration_link=item.get("registration_link") or None,
            registration_links=json.dumps(
                item.get("registration_links") or [], ensure_ascii=False
            ),
            registration_stage=item.get("registration_stage") or None,
            support_outcome=item.get("support_outcome") or None,
            ad_numbers=json.dumps(item.get("ad_numbers") or [], ensure_ascii=False),
            ad_titles=json.dumps(item.get("ad_titles") or [], ensure_ascii=False),
            listing_nick=(item.get("listing_nick") or None),
            listing_titles=json.dumps(
                item.get("listing_titles") or [], ensure_ascii=False
            ),
            ad_id=(item.get("ad_id") or None),
            ad_price=(item.get("ad_price") or None),
        )
        db.session.add(record)
        fresh.append(record)

    account.mail_uid_last = highest or None
    account.mail_checked_at = datetime.utcnow()
    account.mail_error = None
    account.mail_error_at = None
    account.mail_error_count = 0
    db.session.commit()

    # Письма сразу влияют на аккаунт: галка тикета, статус, вкладка.
    for record in fresh:
        try:
            apply_to_account(record)
        except Exception:  # noqa: BLE001 — одно письмо не должно ломать опрос
            current_app.logger.exception("не удалось применить письмо %s", record.uid)

    return fresh


def _backoff_steps():
    return [
        timedelta(minutes=float(current_app.config.get("MAIL_AUTH_BACKOFF_1_MIN", 30))),
        timedelta(hours=float(current_app.config.get("MAIL_AUTH_BACKOFF_2_HOURS", 2))),
        timedelta(hours=float(current_app.config.get("MAIL_AUTH_BACKOFF_HOURS", 6))),
    ]


def _backoff_left(account, now):
    """True, если ящик ещё отдыхает после ошибки входа."""
    if not account.mail_error_at:
        return False
    steps = _backoff_steps()
    step = min(max(int(account.mail_error_count or 1) - 1, 0), len(steps) - 1)
    return now - account.mail_error_at < steps[step]


# ============================================================
# PAYPAL-ЯЩИКИ
# ============================================================
def poll_paypal_accounts():
    """PayPal-ящики, которые пора опросить."""
    every = max(1, int(current_app.config.get("MAIL_POLL_EVERY_MINUTES", 20)))
    now = datetime.utcnow()
    test_email = (current_app.config.get("MAIL_POLL_TEST_EMAIL") or "").strip().lower()
    interval = timedelta(minutes=every)

    rows = db.session.scalars(
        select(PayPalAccount).where(
            PayPalAccount.email_password.is_not(None),
            PayPalAccount.email_password != "",
        ).order_by(PayPalAccount.mail_checked_at.asc().nullsfirst(),
                   PayPalAccount.id.asc())
    ).all()

    ready = []
    for account in rows:
        if test_email and (account.email or "").strip().lower() != test_email:
            continue
        if account.mail_checked_at and now - account.mail_checked_at < interval:
            continue
        if _backoff_left(account, now):
            continue
        ready.append(account)
    return ready


def poll_paypal_one(account, *, force=False):
    """Опрашивает один PayPal-ящик. Возвращает список новых писем."""
    if not (account.email and account.email_password):
        return []

    try:
        messages = mailbox.fetch_new(
            account.email,
            account.email_password,
            last_uid=account.mail_uid_last or 0,
        )
    except mailbox.MailAuthError as error:
        account.mail_error = str(error)[:255]
        account.mail_error_at = datetime.utcnow()
        account.mail_checked_at = datetime.utcnow()
        account.mail_error_count = int(account.mail_error_count or 0) + 1
        db.session.commit()
        raise
    except mailbox.MailError as error:
        account.mail_error = str(error)[:255]
        account.mail_error_at = datetime.utcnow()
        account.mail_checked_at = datetime.utcnow()
        account.mail_error_count = int(account.mail_error_count or 0) + 1
        db.session.commit()
        raise

    fresh = []
    skipped = 0
    highest = account.mail_uid_last or 0
    for item in messages:
        highest = max(highest, item["uid"])
        exists = db.session.scalar(
            select(PayPalMail.id).where(
                PayPalMail.paypal_account_id == account.id,
                PayPalMail.uid == item["uid"],
            ).limit(1)
        )
        if exists:
            continue

        # В ящике лежит вся почта: PayPal-письмами считаем только письма
        # самого PayPal. Остальные не сохраняем и не уведомляем.
        if not mailbox.is_paypal(item["sender"], item["subject"]):
            skipped += 1
            continue

        record = PayPalMail(
            paypal_account_id=account.id,
            uid=item["uid"],
            sender=item["sender"],
            subject=item["subject"],
            received_at=item["received_at"],
            snippet=item["snippet"],
            links=json.dumps(item["links"], ensure_ascii=False),
            kind=item["kind"],
        )
        db.session.add(record)
        fresh.append(record)

    account.mail_uid_last = highest or None
    account.mail_checked_at = datetime.utcnow()
    account.mail_error = None
    account.mail_error_at = None
    account.mail_error_count = 0
    db.session.commit()
    if skipped:
        current_app.logger.info(
            "PayPal-ящик %s: пропущено писем не от PayPal — %s",
            account.email, skipped,
        )
    return fresh


def run_paypal_cycle(limit=None):
    """Один проход по PayPal-ящикам (тот же предохранитель от лимитов)."""
    if not enabled() or paused():
        return 0, 0, []

    max_per_cycle = limit or int(current_app.config.get("PAYPAL_MAX_PER_CYCLE", 4))
    checked = 0
    fresh_count = 0
    errors = []
    auth_failed = []

    for account in poll_paypal_accounts()[:max_per_cycle]:
        checked += 1
        try:
            fresh = poll_paypal_one(account)
        except mailbox.MailAuthError as error:
            errors.append((account.email, str(error)))
            auth_failed.append(account)
            if len(auth_failed) >= AUTH_FAILURE_LIMIT:
                break
            continue
        except mailbox.MailError as error:
            errors.append((account.email, str(error)))
            continue
        fresh_count += len(fresh)

    if len(auth_failed) >= AUTH_FAILURE_LIMIT:
        for account in auth_failed:
            account.mail_error = None
            account.mail_error_at = None
        db.session.commit()
        _pause_polling()
        errors = []

    if fresh_count:
        db.session.add(Log(
            user_id=None,
            username="system",
            action="mail_polled",
            target="paypal",
            details=f"проверено {checked}, новых писем {fresh_count}",
        ))
        db.session.commit()

    return checked, fresh_count, errors


def pending_paypal_notifications():
    """Письма PayPal к отправке (только письма самого PayPal).

    В ящике PayPal-аккаунта лежит вся почта. Всё, что не от PayPal, сразу
    помечаем обработанным — иначе такие письма копятся и приходят как
    «Письмо PayPal».
    """
    junk = db.session.scalars(
        select(PayPalMail).where(
            PayPalMail.is_notified.is_(False),
            or_(
                PayPalMail.sender.is_(None),
                ~PayPalMail.sender.ilike("%paypal%"),
            ),
        )
    ).all()
    if junk:
        for message in junk:
            message.is_notified = True
        db.session.commit()

    rows = db.session.scalars(
        select(PayPalMail)
        .where(
            PayPalMail.is_notified.is_(False),
            PayPalMail.sender.ilike("%paypal%"),
        )
        .order_by(PayPalMail.id.desc())
        .limit(NOTIFY_LIMIT)
    ).all()
    return list(reversed(rows))


def owner_chat_for_paypal(message):
    account = db.session.get(PayPalAccount, message.paypal_account_id)
    if account is not None and account.created_by:
        from app.models import User
        owner = db.session.get(User, account.created_by)
        if owner is not None and (owner.telegram_id or "").strip():
            return owner.telegram_id.strip(), owner.username
    return None, None


def mark_paypal_notified(message):
    message.is_notified = True
    db.session.commit()


def run_cycle(limit=None):
    """Один проход по ящикам. Возвращает (проверено, новых писем, ошибок)."""
    if not enabled():
        return 0, 0, []
    if paused():
        return 0, 0, []

    max_per_cycle = limit or int(current_app.config.get("MAIL_MAX_PER_CYCLE", 8))
    checked = 0
    fresh_count = 0
    errors = []
    auth_failed = []
    network_failed = 0

    for account in poll_accounts()[:max_per_cycle]:
        checked += 1
        try:
            fresh = poll_one(account)
        except mailbox.MailAuthError as error:
            errors.append((account.email, str(error)))
            auth_failed.append(account)
            # Много отказов входа подряд — это лимит сервера, а не пароли.
            if len(auth_failed) >= AUTH_FAILURE_LIMIT:
                break
            continue
        except mailbox.MailError as error:
            errors.append((account.email, str(error)))
            network_failed += 1
            if network_failed >= AUTH_FAILURE_LIMIT:
                _pause_polling()
                break
            continue
        fresh_count += len(fresh)

    if len(auth_failed) >= AUTH_FAILURE_LIMIT:
        # Снимаем ошибки, поставленные в этом проходе: пароли тут ни при чём,
        # GMX просто отбивает частые входы.
        for account in auth_failed:
            account.mail_error = None
            account.mail_error_at = None
        db.session.commit()
        _pause_polling()
        errors = []

    if fresh_count:
        db.session.add(Log(
            user_id=None,
            username="system",
            action="mail_polled",
            target="accounts",
            details=f"проверено {checked}, новых писем {fresh_count}",
        ))
        db.session.commit()

    return checked, fresh_count, errors


def pending_notifications():
    """Новые письма, о которых стоит сказать владельцу в Telegram."""
    rows = db.session.scalars(
        select(MailMessage)
        .where(
            MailMessage.is_notified.is_(False),
            MailMessage.kind.in_(
                ["registration", "support", "receipt", "blocked", "deletion", "listing"]
            ),
        )
        .order_by(MailMessage.id.desc())
        .limit(NOTIFY_LIMIT)
    ).all()
    return list(reversed(rows))


def should_notify(message, account):
    """Кому и о чём сообщать.

    Проданный аккаунт: только «объявление выставлено» — остальное неважно.
    """
    if message.kind == "listing":
        return True
    if account is not None and account.sold:
        return False
    return True


def owner_chat_for(message):
    """Кому слать письмо: владельцу аккаунта, иначе — общий чат из настроек."""
    account = db.session.get(Account, message.account_id)
    if account is not None and account.created_by:
        from app.models import User
        owner = db.session.get(User, account.created_by)
        if owner is not None and (owner.telegram_id or "").strip():
            return owner.telegram_id.strip(), owner.username
    return None, None


def mark_notified(message):
    """Помечает, что уведомление отправлено (не трогая «прочитано»)."""
    message.is_notified = True
    db.session.commit()


def mark_all_notified():
    """Помечает все письма отправленными — чтобы старые не улетели в чат."""
    count = 0
    for message in db.session.scalars(
        select(MailMessage).where(MailMessage.is_notified.is_(False))
    ).all():
        message.is_notified = True
        count += 1
    db.session.commit()
    return count


def _log(account, action, details):
    db.session.add(Log(
        user_id=None,
        username="system",
        action=action,
        target=account.email,
        details=(details or "")[:500],
    ))


def _apply_receipt(account, message):
    """Письмо «Wir haben deine Anfrage erhalten» -> обращение подтверждено.

    Ставит галку в последнем тикете (если человек её не поставил) и
    отмечает конвертик на аккаунте.
    """
    ticket = None
    if account.support_tickets:
        ticket = max(account.support_tickets, key=lambda t: (t.sent_date, t.letter_number))
    if ticket is not None and not ticket.confirmed:
        ticket.confirmed = True
        _log(account, "ticket_confirmed_by_mail",
             f"письмо ТП получено: тикет #{ticket.letter_number}")

    if not account.support_action_date:
        # Дата письма = когда обратились (если человек не заполнил руками).
        if message.received_at:
            account.support_action_date = message.received_at.date()
    return ticket


def _apply_support_outcome(account, message):
    """Ответ ТП -> статус аккаунта, вкладка и запись в тикете."""
    outcome = message.support_outcome or ""
    if not outcome:
        # Непонятный ответ: только помечаем, что письмо есть.
        return ""

    resolved = message.received_at.date() if message.received_at else datetime.utcnow().date()

    ticket = None
    if account.support_tickets:
        pending = [t for t in account.support_tickets if t.outcome == "pending"]
        pool = pending or list(account.support_tickets)
        ticket = max(pool, key=lambda t: (t.sent_date, t.letter_number))

    if ticket is not None and outcome in ("unlocked", "all_gesperrt"):
        ticket.outcome = outcome
        ticket.resolved_date = resolved
        ticket.confirmed = True

    if outcome == "all_gesperrt":
        if account.status != "ALL gesperrt":
            account.status = "ALL gesperrt"
        account.is_all_gesperrt = True
        account.is_unlocked = False
    elif outcome == "unlocked":
        if account.status != "unloc online":
            account.status = "unloc online"
        account.is_unlocked = True
        account.is_all_gesperrt = False
        account.support_action_date = resolved

    _log(account, "ticket_outcome_by_mail",
         f"ТП ответил: {outcome}; письмо от {message.received_at}")
    return outcome


def apply_to_account(message):
    """Применяет письмо к аккаунту. Возвращает строку-описание изменения."""
    account = db.session.get(Account, message.account_id)
    if account is None:
        return ""

    change = ""
    if message.kind == "receipt":
        _apply_receipt(account, message)
        change = "обращение в ТП подтверждено письмом"
    elif message.kind == "support":
        outcome = _apply_support_outcome(account, message)
        if outcome == "unlocked":
            change = "ТП разблокировал → статус «unloc online», вкладка «В работе»"
        elif outcome == "all_gesperrt":
            change = "ТП отказал → статус «ALL gesperrt», вкладка «Заблокированные»"
        elif outcome == "pending":
            change = "ТП ответил «ждите» — статус не менял"
        else:
            change = "ответ ТП не распознан — проверьте вручную"
    elif message.kind == "blocked":
        # Автоуведомление «Sperrung deines Nutzerkontos»: аккаунт закрыли.
        # Ставим «Gesperrt» (не «ALL gesperrt»!) — это ещё не отказ ТП,
        # работа продолжается: пишем обращение и ждём ответа. Вкладка
        # «Ожидание» при этом сохраняется.
        if account.status != "ALL gesperrt" and account.status != "Gesperrt":
            account.status = "Gesperrt"
            change = "статус → «Gesperrt» (Кляз прислал уведомление о блокировке)"
        else:
            change = "письмо о блокировке (статус уже был Gesperrt)"
    elif message.kind == "deletion":
        numbers = []
        try:
            numbers = json.loads(message.ad_numbers or "[]")
        except (TypeError, ValueError):
            numbers = []
        change = "Кляз удалил объявление"
        if numbers:
            change += f" № {', '.join(str(n) for n in numbers[:5])}"

    if change:
        message.account_action = change[:255]
    db.session.commit()
    return change


def clean_cookie_text(text, domain="kleinanzeigen.de"):
    """Оставляет в JSON-массиве cookies только домены площадки.

    В старых выгрузках лежало «всё подряд»: taboola, google, рекламные сети.
    На вход они не влияют, но раздувают файл в разы.
    """
    try:
        data = json.loads(text or "")
    except (TypeError, ValueError):
        return None
    if not isinstance(data, list):
        return None

    wanted = (domain or "").strip().lower()
    if not wanted:
        return data

    kept = [
        item for item in data
        if isinstance(item, dict) and wanted in str(item.get("domain") or "").lower()
    ]
    return kept or data


def unread_count(owner_id=None):
    """Непрочитанные письма. ``owner_id`` — считать только по его аккаунтам."""
    query = select(db.func.count(MailMessage.id)).where(MailMessage.is_read.is_(False))
    if owner_id is not None:
        query = query.where(
            MailMessage.account_id.in_(
                select(Account.id).where(Account.created_by == owner_id)
            )
        )
    return db.session.scalar(query) or 0