"""Страница «Ящики»: доступ, поиск, проверка, очистка, полное письмо, ответ."""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"mail_boxes_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import date, datetime, timedelta  # noqa: E402
from unittest import mock  # noqa: E402

from werkzeug.security import generate_password_hash  # noqa: E402

from app import create_app, db, mailbox  # noqa: E402
from app.models import Account, Log, MailMessage, User  # noqa: E402

app = create_app()
app.testing = True
app.config["MAIL_CHECK_DELAY"] = 0
app.config["MAIL_CHECK_CHUNK"] = 2
app.config["MAIL_REPLY_MAX_PER_DAY"] = 2


def _user(name, role="user"):
    user = User(username=name, password_hash=generate_password_hash("pass"),
                role=role, ads_enabled=True, must_change_password=False)
    db.session.add(user)
    db.session.commit()
    return user.id


def _account(owner_id, email, *, password="mailpass", error=None):
    account = Account(
        created_by=owner_id, reg_date=date(2026, 1, 1), email=email,
        email_password=password, account_password="accpass", nick="nick",
        status="TOP online", for_sale=True, sold=False, sold_price=25,
        cookies_text="[]",
    )
    if error:
        account.mail_error = error
        account.mail_error_at = datetime.utcnow()
        account.mail_error_count = 1
    db.session.add(account)
    db.session.commit()
    return account.id


def _login(client, user_id):
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True


def _message(account_id, uid, subject, *, sender="Support - Kleinanzeigen <support@kleinanzeigen.de>",
             snippet="кусочек", is_read=False):
    message = MailMessage(
        account_id=account_id, uid=uid, sender=sender, subject=subject,
        received_at=datetime.utcnow(), snippet=snippet, kind="support",
        is_read=is_read,
    )
    db.session.add(message)
    db.session.commit()
    return message.id


with app.app_context():
    ADMIN = _user("boxes_admin", "admin")
    ALICE = _user("boxes_alice")
    BOB = _user("boxes_bob")
    A1 = _account(ALICE, "alice-one@test.de")
    A2 = _account(ALICE, "alice-two@test.de", error="Неверный пароль почты")
    B1 = _account(BOB, "bob-one@test.de")
    ADMIN_ACC = _account(ADMIN, "admin-one@test.de")
    A1_MAIL = _message(A1, 11, "Antwort vom Support")
    B1_MAIL = _message(B1, 21, "Чужое письмо")


def test_boxes_scoped_and_search():
    client = app.test_client()
    _login(client, ALICE)

    html = client.get("/mail/boxes").data.decode("utf-8", "replace")
    assert "alice-one@test.de" in html and "alice-two@test.de" in html
    assert "bob-one@test.de" not in html, "чужой ящик виден"
    assert "admin-one@test.de" not in html

    # Поиск по части почты.
    html = client.get("/mail/boxes?q=two").data.decode("utf-8", "replace")
    assert "alice-two@test.de" in html
    assert "alice-one@test.de" not in html

    # Фильтр проблемных.
    html = client.get("/mail/boxes?problem=error").data.decode("utf-8", "replace")
    assert "alice-two@test.de" in html
    assert "alice-one@test.de" not in html

    # Админ: по умолчанию свои, с all — все.
    admin_client = app.test_client()
    _login(admin_client, ADMIN)
    own = admin_client.get("/mail/boxes").data.decode("utf-8", "replace")
    assert "admin-one@test.de" in own
    assert "alice-one@test.de" not in own, "админ по умолчанию видит чужие"
    everyone = admin_client.get("/mail/boxes?user_filter=all").data.decode("utf-8", "replace")
    for email in ("admin-one@test.de", "alice-one@test.de", "bob-one@test.de"):
        assert email in everyone
    print("OK: ящики только свои, админ переключает «мои/все»")


def test_bulk_check_updates_errors():
    client = app.test_client()
    _login(client, ALICE)

    def fake_login(address, password):
        if address == "alice-one@test.de":
            return True, "OK"
        return False, "authentication failed"

    with mock.patch.object(mailbox, "check_login", side_effect=fake_login):
        r = client.post("/mail/boxes/check", json={"ids": [A1, A2]})
    assert r.status_code == 200
    data = r.get_json()
    assert [item["ok"] for item in data["checked"]] == [True, False]

    with app.app_context():
        one = db.session.get(Account, A1)
        two = db.session.get(Account, A2)
        assert one.mail_error is None
        assert one.mail_checked_at is not None
        assert two.mail_error and "authentication" in two.mail_error

    # Чужой ящик не проверяется.
    with mock.patch.object(mailbox, "check_login") as login:
        r = client.post("/mail/boxes/check", json={"ids": [B1]})
    assert r.get_json()["checked"][0]["ok"] is False
    assert r.get_json()["checked"][0]["message"] == "Нет доступа"
    login.assert_not_called()
    print("OK: массовая проверка обновляет ошибки и не трогает чужие")


def test_manual_wipe_clears_local_copies():
    client = app.test_client()
    _login(client, ALICE)

    with app.app_context():
        assert MailMessage.query.filter_by(account_id=A1).count() == 1

    with mock.patch.object(
        mailbox, "wipe_inbox_and_sent", return_value={"INBOX": 4, "Gesendet": 1}
    ) as wipe:
        r = client.post(f"/account/{A1}/mail/wipe")

    assert r.status_code == 200
    data = r.get_json()
    assert data["ok"] is True and data["removed"] == {"INBOX": 4, "Gesendet": 1}
    wipe.assert_called_once_with("alice-one@test.de", "mailpass")

    with app.app_context():
        account = db.session.get(Account, A1)
        assert account.mail_uid_last == 0
        assert account.mail_checked_at is None
        assert MailMessage.query.filter_by(account_id=A1).count() == 0
        log = db.session.scalars(
            db.select(Log).where(Log.action == "mail_wipe_manual")
            .order_by(Log.id.desc())
        ).first()
        assert log and "INBOX: 4" in log.details

    # Чужой ящик — 403.
    r = client.post(f"/account/{B1}/mail/wipe")
    assert r.status_code == 403
    print("OK: очистка удаляет входящие/отправленные и локальные копии")


def test_full_message_and_reply():
    client = app.test_client()
    _login(client, ALICE)

    # Очистка в предыдущем тесте удалила локальные копии — заводим свежее письмо.
    with app.app_context():
        mail_id = _message(A1, 12, "Antwort vom Support")

    full = {
        "uid": 12, "sender": "Support - Kleinanzeigen <support@kleinanzeigen.de>",
        "reply_to": "Support - Kleinanzeigen <support@kleinanzeigen.de>",
        "message_id": "<mid-11@example>", "references": "",
        "subject": "Antwort vom Support", "received_at": datetime.utcnow(),
        "text": "Полный текст ответа поддержки.\nВторая строка.",
        "html": "", "links": ["https://kleinanzeigen.de/x"],
    }
    with mock.patch.object(mailbox, "fetch_message", return_value=full):
        r = client.get(f"/mail/{mail_id}/full")
    assert r.status_code == 200
    data = r.get_json()
    assert "Полный текст" in data["text"]
    with app.app_context():
        assert db.session.get(MailMessage, mail_id).is_read is True

    # Чужое письмо не открыть.
    r = client.get(f"/mail/{B1_MAIL}/full")
    assert r.status_code == 403

    sent = []

    def fake_send(address, password, **kwargs):
        sent.append((address, password, kwargs))

    with mock.patch.object(mailbox, "fetch_message", return_value=full), \
            mock.patch.object(mailbox, "send_reply", side_effect=fake_send):
        first = client.post(f"/mail/{mail_id}/reply", json={"text": "Спасибо, жду."})
        second = client.post(f"/mail/{mail_id}/reply", json={"text": "Есть новости?"})
        third = client.post(f"/mail/{mail_id}/reply", json={"text": "Третье"})

    assert first.status_code == 200 and first.get_json()["ok"] is True
    assert second.status_code == 200
    assert third.status_code == 429, "дневной лимит не сработал"

    address, password, kwargs = sent[0]
    assert address == "alice-one@test.de" and password == "mailpass"
    assert kwargs["to"] == "support@kleinanzeigen.de"
    assert kwargs["subject"].startswith("Re: ")
    assert kwargs["in_reply_to"] == "<mid-11@example>"

    with app.app_context():
        assert Log.query.filter_by(action="mail_reply").count() == 2
    print("OK: полное письмо открывается, ответ уходит и лимит 2 в день работает")


if __name__ == "__main__":
    try:
        test_boxes_scoped_and_search()
        test_bulk_check_updates_errors()
        test_manual_wipe_clears_local_copies()
        test_full_message_and_reply()
        print("Все тесты ящиков прошли")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
