"""Стирание почты проданного аккаунта: разово, через 2 минуты после оплаты.

Проверяем: задача ставится при оплате, выполняется один раз, стирает входящие
и отправленные, после чего опрос продолжается с чистого листа (UID сброшен),
чтобы новые письма «товар выставлен» и «блокировка» дошли как обычно.
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"mail_wipe_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import date, datetime, timedelta  # noqa: E402
from unittest import mock  # noqa: E402

from werkzeug.security import generate_password_hash  # noqa: E402

from app import create_app, db, mailbox, mailpoll, shop  # noqa: E402
from app.models import Account, Log, MailMessage, ShopOrder, User  # noqa: E402

app = create_app()
app.testing = True
app.config["MAIL_WIPE_DELAY_MINUTES"] = 2
app.config["MAIL_WIPE_RETRY_MINUTES"] = 30
app.config["TELEGRAM_BOT_TOKEN"] = "123:test"


def _user():
    user = User(username="wipe_admin", password_hash=generate_password_hash("pass"),
                role="admin", ads_enabled=True, must_change_password=False)
    db.session.add(user)
    db.session.commit()
    return user.id


def _account(owner_id, email):
    account = Account(
        created_by=owner_id, reg_date=date(2026, 1, 1), email=email,
        email_password="mailpass", account_password="accpass", nick="nick",
        status="TOP online", for_sale=True, sold=False, sold_price=25,
        cookies_text="[]",
    )
    db.session.add(account)
    db.session.commit()
    return account.id


def _paid_order(account_id, client_id):
    order = ShopOrder(
        account_id=account_id,
        client_order_id=client_id,
        amount=25,
        status=ShopOrder.PENDING,
        expires_at=datetime.utcnow() + timedelta(minutes=10),
    )
    db.session.add(order)
    db.session.commit()
    shop._mark_paid(order)
    db.session.commit()
    return order


class FakeIMAP:
    def __init__(self, *args, **kwargs):
        self.selected = []
        self.stored = []
        self.expunged = 0
        self.logged_out = False

    def login(self, user, password):
        self.user = user

    def list(self):
        return "OK", [
            b'(\\HasNoChildren \\Sent) "/" "Gesendet"',
            b'(\\HasNoChildren) "/" "INBOX"',
        ]

    def select(self, folder, readonly=False):
        self.selected.append(folder)
        return "OK", [b"1"]

    def search(self, charset, criteria):
        if self.selected[-1] == "INBOX":
            return "OK", [b"1 2 3"]
        return "OK", [b"7 8"]

    def store(self, ids, command, flags):
        self.stored.append((self.selected[-1], ids, flags))
        return "OK", []

    def expunge(self):
        self.expunged += 1
        return "OK", []

    def logout(self):
        self.logged_out = True


def test_schedule_two_minutes_after_payment():
    with app.app_context():
        owner = _user()
        acc_id = _account(owner, "wipe@test.de")
        order = _paid_order(acc_id, "ord_wipe_1")

        account = db.session.get(Account, acc_id)
        assert account.sold is True
        assert account.mail_wipe_due_at is not None, "задача стирания не поставлена"
        assert account.mail_wipe_done_at is None
        delay = (account.mail_wipe_due_at - order.paid_at).total_seconds()
        assert 110 <= delay <= 130, f"не 2 минуты после оплаты: {delay} с"
    print("OK: после оплаты стирание ставится разово через 2 минуты")


def test_payment_schedules_even_if_already_sold():
    """Оплата после ручной отметки «продан» тоже должна ставить стирание."""
    with app.app_context():
        owner = User.query.filter_by(username="wipe_admin").one().id
        acc_id = _account(owner, "manual-sold@test.de")
        account = db.session.get(Account, acc_id)
        account.sold = True
        account.for_sale = False
        db.session.commit()

        _paid_order(acc_id, "ord_wipe_manual")
        account = db.session.get(Account, acc_id)
        assert account.mail_wipe_due_at is not None, (
            "аккаунт уже был продан вручную — стирание не поставлено"
        )
    print("OK: стирание ставится и при оплате уже помеченного проданным")


def test_wipe_runs_once_and_resets_polling():
    with app.app_context():
        # Закрываем задачу из предыдущей проверки: в выборку должен попасть
        # только аккаунт этого теста.
        Account.query.filter(Account.mail_wipe_done_at.is_(None)).update(
            {"mail_wipe_done_at": datetime.utcnow(), "mail_wipe_due_at": None},
            synchronize_session=False,
        )
        db.session.commit()

        owner = User.query.filter_by(username="wipe_admin").one().id
        acc_id = _account(owner, "once@test.de")
        order = _paid_order(acc_id, "ord_wipe_2")
        account = db.session.get(Account, acc_id)
        due = account.mail_wipe_due_at

        db.session.add(MailMessage(
            account_id=acc_id, uid=5, sender="Kleinanzeigen <noreply@kleinanzeigen.de>",
            subject="старое письмо", snippet="...", kind="other", is_notified=True,
        ))
        account.mail_uid_last = 5
        account.mail_checked_at = datetime.utcnow()
        db.session.commit()

        with mock.patch.object(
            mailbox, "wipe_inbox_and_sent",
            return_value={"INBOX": 5, "Gesendet": 2},
        ) as wipe:
            assert shop.wipe_sold_mailboxes(now=due - timedelta(seconds=1)) == 0, (
                "стёрли раньше срока"
            )
            wipe.assert_not_called()

            done = shop.wipe_sold_mailboxes(now=due + timedelta(seconds=1))
        assert done == 1
        args, _kwargs = wipe.call_args
        assert args == ("once@test.de", "mailpass")

        account = db.session.get(Account, acc_id)
        assert account.mail_wipe_done_at is not None
        assert account.mail_wipe_due_at is None
        assert account.mail_uid_last == 0, "UID не сброшен — новые письма пропустятся"
        assert account.mail_checked_at is None
        assert db.session.query(MailMessage).filter_by(account_id=acc_id).count() == 0, (
            "локальная копия писем осталась"
        )
        log = db.session.scalars(
            db.select(Log).where(Log.action == "mail_wipe", Log.target == "once@test.de")
            .order_by(Log.id.desc())
        ).first()
        assert log and "INBOX: 5" in log.details and "Gesendet: 2" in log.details

        # Повторно не стирается.
        with mock.patch.object(mailbox, "wipe_inbox_and_sent") as again:
            assert shop.wipe_sold_mailboxes(now=due + timedelta(hours=1)) == 0
            again.assert_not_called()

        # Опрос продолжается: новый UID забирается с нуля и сохраняется.
        fresh_item = {
            "uid": 1, "sender": "Kleinanzeigen <noreply@kleinanzeigen.de>",
            "subject": "Deine Anzeige wurde erfolgreich veröffentlicht",
            "received_at": None, "snippet": "Anzeige ist online", "links": [],
            "kind": "listing", "registration_link": "", "registration_links": [],
            "registration_stage": "", "support_outcome": "", "ad_numbers": [],
            "ad_titles": [], "listing_nick": "wipe", "listing_titles": [],
            "ad_id": "123", "ad_price": "25",
        }
        with mock.patch.object(mailbox, "fetch_new", return_value=[fresh_item]) as fetch:
            fresh = mailpoll.poll_one(account)
        assert fetch.call_args.kwargs["last_uid"] == 0, (
            "после стирания опрос начался не с нуля"
        )
        assert len(fresh) == 1 and fresh[0].kind == "listing"
        assert account.mail_uid_last == 1
    print("OK: стирание разово, UID сброшен, новые письма снова проверяются")


def test_auth_failure_retries_then_stops():
    with app.app_context():
        # В выборке должен быть только аккаунт этого теста.
        Account.query.filter(Account.mail_wipe_done_at.is_(None)).update(
            {"mail_wipe_done_at": datetime.utcnow(), "mail_wipe_due_at": None},
            synchronize_session=False,
        )
        db.session.commit()

        owner = User.query.filter_by(username="wipe_admin").one().id
        acc_id = _account(owner, "retry@test.de")
        _paid_order(acc_id, "ord_wipe_3")
        account = db.session.get(Account, acc_id)
        due = account.mail_wipe_due_at

        error = mailbox.MailAuthError("Неверный пароль почты")
        with mock.patch.object(mailbox, "wipe_inbox_and_sent", side_effect=error):
            assert shop.wipe_sold_mailboxes(now=due + timedelta(seconds=1)) == 0
        account = db.session.get(Account, acc_id)
        assert account.mail_wipe_attempts == 1
        assert account.mail_wipe_done_at is None
        assert account.mail_wipe_due_at > due, "повтор не отложен"
        retry_at = account.mail_wipe_due_at

        with mock.patch.object(mailbox, "wipe_inbox_and_sent", side_effect=error):
            shop.wipe_sold_mailboxes(now=retry_at + timedelta(seconds=1))
        account = db.session.get(Account, acc_id)
        assert account.mail_wipe_attempts == 2
        retry_at = account.mail_wipe_due_at

        with mock.patch.object(mailbox, "wipe_inbox_and_sent", side_effect=error):
            shop.wipe_sold_mailboxes(now=retry_at + timedelta(seconds=1))
        account = db.session.get(Account, acc_id)
        assert account.mail_wipe_attempts == 3
        assert account.mail_wipe_done_at is not None, "после 3 попыток не сдались"
        assert account.mail_wipe_due_at is None
        assert "Неверный пароль" in (account.mail_wipe_error or "")
    print("OK: при неверном пароле 3 попытки с паузой, потом задача снимается")


def test_wipe_function_touches_inbox_and_sent_only():
    fake = FakeIMAP()
    with mock.patch.object(mailbox.imaplib, "IMAP4_SSL", return_value=fake):
        removed = mailbox.wipe_inbox_and_sent("user@web.de", "pass")

    assert removed == {"INBOX": 3, "Gesendet": 2}, removed
    assert fake.selected == ["INBOX", '"Gesendet"'], fake.selected
    assert fake.expunged == 2
    assert fake.stored[0][1] == b"1,2,3"
    assert fake.stored[1][1] == b"7,8"
    assert fake.logged_out is True
    print("OK: стираются только «Входящие» и «Отправленные», остальное не трогаем")


if __name__ == "__main__":
    try:
        test_schedule_two_minutes_after_payment()
        test_payment_schedules_even_if_already_sold()
        test_wipe_runs_once_and_resets_polling()
        test_auth_failure_retries_then_stops()
        test_wipe_function_touches_inbox_and_sent_only()
        print("Все тесты стирания почты прошли")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
