"""Опрос почты аккаунтов и раскладка писем по базе.

Кого опрашиваем: только вкладку «Ожидание» (настраивается
``MAIL_POLL_TABS``), чтобы не дёргать GMX сотнями логинов. Каждый ящик
опрашивается не чаще ``MAIL_POLL_EVERY_MINUTES``; после ошибки входа
ящик отдыхает ``MAIL_AUTH_BACKOFF_HOURS``.

Опрос идёт по UID: ``Account.mail_uid_last`` — последнее уже обработанное
письмо, поэтому повторно историю не тянем.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy import select

from app import db, mailbox
from app.models import Account, MailMessage, Log

# Сколько новых писем отдавать боту за один цикл (чтобы не залить чат).
NOTIFY_LIMIT = 15


def enabled():
    return bool(current_app.config.get("MAIL_POLL_ENABLED", True))


def poll_tabs():
    raw = (current_app.config.get("MAIL_POLL_TABS") or "pending").strip()
    return {part.strip() for part in raw.split(",") if part.strip()}


def poll_accounts():
    """Аккаунты, которые надо опросить прямо сейчас."""
    tabs = poll_tabs()
    every = max(1, int(current_app.config.get("MAIL_POLL_EVERY_MINUTES", 10)))
    backoff = timedelta(hours=float(current_app.config.get("MAIL_AUTH_BACKOFF_HOURS", 6)))
    now = datetime.utcnow()

    # Тестовый режим: пока не убедились, что всё хорошо, трогаем один ящик.
    test_email = (current_app.config.get("MAIL_POLL_TEST_EMAIL") or "").strip().lower()

    rows = db.session.scalars(
        select(Account).where(
            Account.email_password.is_not(None),
            Account.email_password != "",
            Account.sold.is_(False),
        ).order_by(Account.mail_checked_at.asc().nullsfirst(), Account.id.asc())
    ).all()

    ready = []
    for account in rows:
        if test_email and (account.email or "").strip().lower() != test_email:
            continue
        if account.tab_category not in tabs:
            continue
        if account.mail_checked_at and now - account.mail_checked_at < timedelta(minutes=every):
            continue
        if account.mail_error_at and now - account.mail_error_at < backoff:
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
        db.session.commit()
        raise
    except mailbox.MailError as error:
        account.mail_error = str(error)[:255]
        account.mail_error_at = datetime.utcnow()
        account.mail_checked_at = datetime.utcnow()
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
            registration_link=item["registration_link"] or None,
        )
        db.session.add(record)
        fresh.append(record)

    account.mail_uid_last = highest or None
    account.mail_checked_at = datetime.utcnow()
    account.mail_error = None
    account.mail_error_at = None
    db.session.commit()
    return fresh


def run_cycle(limit=None):
    """Один проход по ящикам. Возвращает (проверено, новых писем, ошибок)."""
    if not enabled():
        return 0, 0, []

    max_per_cycle = limit or int(current_app.config.get("MAIL_MAX_PER_CYCLE", 25))
    checked = 0
    fresh_count = 0
    errors = []

    for account in poll_accounts()[:max_per_cycle]:
        checked += 1
        try:
            fresh = poll_one(account)
        except mailbox.MailError as error:
            errors.append((account.email, str(error)))
            continue
        fresh_count += len(fresh)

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
            MailMessage.is_read.is_(False),
            MailMessage.kind.in_(["registration", "support"]),
        )
        .order_by(MailMessage.id.desc())
        .limit(NOTIFY_LIMIT)
    ).all()
    return list(reversed(rows))


def mark_notified(message):
    message.is_read = True
    db.session.commit()


def unread_count():
    return db.session.scalar(
        select(db.func.count(MailMessage.id)).where(MailMessage.is_read.is_(False))
    ) or 0