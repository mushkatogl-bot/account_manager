"""Тесты чтения почты: разбор писем, классификация, опрос одного ящика."""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import date, datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"mailbox_test_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from app import create_app, db, mailbox, mailpoll  # noqa: E402
from app.models import Account, MailMessage, User  # noqa: E402

app = create_app()
app.testing = True
app.config["MAIL_POLL_ENABLED"] = True
app.config["MAIL_POLL_TABS"] = "pending"
app.config["MAIL_POLL_EVERY_MINUTES"] = 10
app.config["MAIL_POLL_TEST_EMAIL"] = ""

REGISTRATION_MAIL = b"""From: Kleinanzeigen <noreply@mail.kleinanzeigen.de>
To: test@example.com
Subject: =?UTF-8?B?Qml0dGUgYmVzdMOkdGlnZW4gU2llIElocmUgRS1NYWlsLUFkcmVzc2U=?=
Date: Mon, 07 Dec 2026 10:00:00 +0100
Content-Type: text/plain; charset=utf-8

Willkommen bei Kleinanzeigen!

Bitte bestaetigen Sie Ihre E-Mail-Adresse:
https://www.kleinanzeigen.de/m-best-aendern.html?token=abc123
"""

SUPPORT_MAIL = b"""From: Kleinanzeigen <noreply@mail.kleinanzeigen.de>
To: test@example.com
Subject: =?UTF-8?B?QW50d29ydCBhdWYgSWhyZSBOdXR6ZXItQW5mcmFnZQ==?=
Date: Tue, 08 Dec 2026 12:30:00 +0100
Content-Type: text/plain; charset=utf-8

Guten Tag, wir haben Ihre Anfrage geprueft.
Ihr Konto wurde entsperrt.
"""

OTHER_MAIL = b"""From: Shop <news@example.com>
Subject: Weekend sale
Date: Wed, 09 Dec 2026 09:00:00 +0100
Content-Type: text/plain; charset=utf-8

Buy now!
"""


def test_parse_registration():
    parsed = mailbox.parse_message(REGISTRATION_MAIL, 101)
    assert parsed["uid"] == 101
    assert "kleinanzeigen" in parsed["sender"].lower()
    assert "best" in parsed["subject"].lower()
    assert parsed["kind"] == "registration"
    assert "token=abc123" in parsed["registration_link"]
    assert parsed["received_at"].year == 2026
    print("OK: письмо регистрации распознано, ссылка вытащена")


def test_parse_support_and_other():
    support = mailbox.parse_message(SUPPORT_MAIL, 102)
    assert support["kind"] == "support", support["kind"]

    other = mailbox.parse_message(OTHER_MAIL, 103)
    assert other["kind"] == "other"
    assert other["registration_link"] == ""
    print("OK: ответ ТП и постороннее письмо различаются")


def test_poll_one_saves_messages():
    with app.app_context():
        admin = User.query.filter_by(username="admin").one()
        account = Account(
            created_by=admin.id,
            reg_date=date(2026, 1, 1),
            email="poll@example.com",
            email_password="mail-pass",
            account_password="acc-pass",
            status="online",
        )
        db.session.add(account)
        db.session.commit()
        account_id = account.id

    fake = [
        mailbox.parse_message(REGISTRATION_MAIL, 201),
        mailbox.parse_message(SUPPORT_MAIL, 202),
    ]

    with app.app_context(), mock.patch.object(
        mailbox, "fetch_new", return_value=fake
    ) as fetch:
        account = db.session.get(Account, account_id)
        fresh = mailpoll.poll_one(account)
        assert len(fresh) == 2
        assert account.mail_uid_last == 202
        assert account.mail_checked_at is not None
        assert account.mail_error is None
        fetch.assert_called_once()

        # Повторный опрос: fetch_new вернёт те же UID — дублей быть не должно.
        again = mailpoll.poll_one(account)
        assert again == []
        assert MailMessage.query.filter_by(account_id=account_id).count() == 2
    print("OK: письма сохраняются, повторный опрос не создаёт дублей")


def test_auth_error_backoff():
    with app.app_context():
        account = Account.query.filter_by(email="poll@example.com").one()
        account_id = account.id
        account.mail_error_at = None
        account.mail_checked_at = None
        db.session.commit()

    with app.app_context(), mock.patch.object(
        mailbox, "fetch_new", side_effect=mailbox.MailAuthError("Неверный пароль почты")
    ):
        account = db.session.get(Account, account_id)
        try:
            mailpoll.poll_one(account)
        except mailbox.MailAuthError:
            pass
        else:
            raise AssertionError("ожидали ошибку входа")
        assert "Неверный пароль" in (account.mail_error or "")
        assert account.mail_error_at is not None

        # После ошибки ящик не попадает в опрос, пока не истечёт пауза.
        assert account not in mailpoll.poll_accounts()

        account.mail_error_at = datetime.utcnow() - timedelta(hours=10)
        account.mail_checked_at = datetime.utcnow() - timedelta(hours=10)
        db.session.commit()
        assert account in mailpoll.poll_accounts()
    print("OK: неверный пароль ставит паузу и не долбит сервер")


def test_only_pending_tab_and_test_email():
    with app.app_context():
        admin = User.query.filter_by(username="admin").one()
        # «В работе» — не должна опрашиваться.
        working = Account(
            created_by=admin.id, reg_date=date(2026, 1, 1),
            email="working@example.com", email_password="p",
            account_password="a", status="TOP online",
        )
        # «Ожидание» — должна.
        pending = Account(
            created_by=admin.id, reg_date=date(2026, 1, 1),
            email="pending@example.com", email_password="p",
            account_password="a", status="online",
        )
        db.session.add_all([working, pending])
        db.session.commit()

        ready = [a.email for a in mailpoll.poll_accounts()]
        assert "pending@example.com" in ready
        assert "working@example.com" not in ready

        # Тестовый режим: только один адрес.
        app.config["MAIL_POLL_TEST_EMAIL"] = "pending@example.com"
        try:
            ready = [a.email for a in mailpoll.poll_accounts()]
            assert ready == ["pending@example.com"], ready
        finally:
            app.config["MAIL_POLL_TEST_EMAIL"] = ""
    print("OK: опрашивается только вкладка «Ожидание», тестовый адрес ограничивает")


def test_host_detection():
    assert mailbox.host_for("a@gmx.de") == "imap.gmx.net"
    assert mailbox.host_for("a@web.de") == "imap.web.de"
    assert mailbox.host_for("a@gmx.net") == "imap.gmx.net"
    assert mailbox.host_for("a@example.com") == "imap.example.com"
    print("OK: почтовый сервер определяется по домену")


if __name__ == "__main__":
    try:
        test_host_detection()
        test_parse_registration()
        test_parse_support_and_other()
        test_poll_one_saves_messages()
        test_auth_error_backoff()
        test_only_pending_tab_and_test_email()
        print("Все тесты почты прошли")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)