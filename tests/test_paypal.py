"""Раздел PayPal: добавление, изменение, удаление, проверка почты."""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"paypal_test_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from unittest import mock  # noqa: E402

from app import create_app, db, mailbox, mailpoll  # noqa: E402
from app.models import PayPalAccount, PayPalMail, User  # noqa: E402

app = create_app()
app.testing = True
app.config["MAIL_POLL_ENABLED"] = True
app.config["MAIL_CHECK_DELAY"] = 0
app.config["PROXY_VALIDATE"] = False


def _admin():
    return User.query.filter_by(username="admin").one()


def _client(uid):
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(uid)
        session["_fresh"] = True
    return client


def test_add_edit_delete():
    with app.app_context():
        admin_id = _admin().id

    client = _client(admin_id)

    r = client.post("/paypal/add", data={
        "email": "paypal@test.de",
        "email_password": "mailpass1",
        "paypal_password": "pppass1",
        "phone": "+4915112345678",
        "comment": "основной",
        "tag": "VIP",
    })
    assert r.status_code == 200, r.data
    payload = r.get_json()
    assert payload["ok"] is True
    pp_id = payload["id"]

    with app.app_context():
        item = db.session.get(PayPalAccount, pp_id)
        assert item.email == "paypal@test.de"
        assert item.email_password == "mailpass1"
        assert item.paypal_password == "pppass1"
        assert item.phone == "+4915112345678"
        assert item.comment == "основной"
        assert item.tag == "VIP"
        assert item.created_by == admin_id

    # Дубль той же почты у того же пользователя отклоняется.
    r = client.post("/paypal/add", data={"email": "paypal@test.de"})
    assert r.status_code == 409, r.status_code

    # Пустая почта — ошибка.
    r = client.post("/paypal/add", data={"email": "  "})
    assert r.status_code == 400

    # Страница открывается и показывает аккаунт.
    page = client.get("/paypal")
    html = page.data.decode("utf-8", "replace")
    assert page.status_code == 200
    assert "paypal@test.de" in html
    assert "VIP" in html
    assert "+4915112345678" in html

    # Редактирование.
    r = client.post(f"/paypal/{pp_id}/edit", data={
        "email": "paypal2@test.de",
        "email_password": "mailpass2",
        "paypal_password": "pppass2",
        "phone": "+490000",
        "comment": "новый",
        "tag": "TEST",
    })
    assert r.status_code == 200
    with app.app_context():
        item = db.session.get(PayPalAccount, pp_id)
        assert item.email == "paypal2@test.de"
        assert item.paypal_password == "pppass2"
        assert item.tag == "TEST"

    # Удаление.
    r = client.post(f"/paypal/{pp_id}/delete")
    assert r.status_code == 200
    with app.app_context():
        assert db.session.get(PayPalAccount, pp_id) is None
    print("OK: PayPal-аккаунт добавляется, редактируется и удаляется")


def test_mail_check_and_notification():
    with app.app_context():
        admin = _admin()
        item = PayPalAccount(
            created_by=admin.id,
            email="ppmail@test.de",
            email_password="secret",
            paypal_password="pp",
        )
        db.session.add(item)
        db.session.commit()
        pp_id = item.id
        admin_id = admin.id

    client = _client(admin_id)

    fake = [{
        "uid": 10,
        "sender": "service@paypal.de",
        "subject": "Zahlung erhalten",
        "received_at": None,
        "snippet": "Вы получили платёж",
        "links": [],
        "kind": "other",
    }]

    with app.app_context(), mock.patch.object(
        mailbox, "fetch_new", return_value=fake
    ):
        item = db.session.get(PayPalAccount, pp_id)
        fresh = mailpoll.poll_paypal_one(item)
        assert len(fresh) == 1
        assert item.mail_uid_last == 10
        assert item.mail_error is None

    with mock.patch.object(mailbox, "fetch_new", return_value=fake):
        r = client.post(f"/paypal/{pp_id}/mail/check")
    assert r.status_code == 200, r.data
    payload = r.get_json()
    assert payload["ok"] is True

    with app.app_context():
        rows = db.session.scalars(
            db.select(PayPalMail).where(PayPalMail.paypal_account_id == pp_id)
        ).all()
        assert len(rows) == 1
        assert rows[0].subject == "Zahlung erhalten"
        assert rows[0].is_notified is False

    # Уведомление уходит владельцу (Telegram ID админа).
    with app.app_context():
        admin = db.session.get(User, admin_id)
        admin.telegram_id = "6668127953"
        db.session.commit()
        chat, owner = mailpoll.owner_chat_for_paypal(rows[0])
        assert chat == "6668127953"

        pending = mailpoll.pending_paypal_notifications()
        assert pending and pending[0].subject == "Zahlung erhalten"
        mailpoll.mark_paypal_notified(pending[0])
        assert mailpoll.pending_paypal_notifications() == []
    print("OK: письма PayPal забираются и ставятся в уведомления владельцу")


def test_only_paypal_letters_notified():
    """В ящике PayPal лежит вся почта, но уведомляем только письма PayPal."""
    with app.app_context():
        admin = _admin()
        item = PayPalAccount(
            created_by=admin.id,
            email="mix@test.de",
            email_password="secret",
            paypal_password="pp",
        )
        db.session.add(item)
        db.session.commit()
        pp_id = item.id

        assert mailbox.is_paypal("service@paypal.de", "")
        assert mailbox.is_paypal("PayPal <noreply@paypal.com>", "")
        assert not mailbox.is_paypal(
            "Kleinanzeigen <noreply@kleinanzeigen.de>",
            "Neue Anzeigen von Patrick",
        )

        fake = [
            {
                "uid": 101,
                "sender": "Kleinanzeigen <noreply@kleinanzeigen.de>",
                "subject": "Neue Anzeigen von Patrick",
                "received_at": None,
                "snippet": "Patrick hat 6 neue Anzeigen aufgegeben.",
                "links": [],
                "kind": "listing",
            },
            {
                "uid": 102,
                "sender": "service@paypal.de",
                "subject": "Zahlung erhalten",
                "received_at": None,
                "snippet": "Вы получили платёж",
                "links": [],
                "kind": "other",
            },
        ]

        with mock.patch.object(mailbox, "fetch_new", return_value=fake):
            fresh = mailpoll.poll_paypal_one(db.session.get(PayPalAccount, pp_id))

        assert [m.subject for m in fresh] == ["Zahlung erhalten"], (
            f"в новые письма PayPal попало чужое: {[m.subject for m in fresh]}"
        )
        assert db.session.get(PayPalAccount, pp_id).mail_uid_last == 102, (
            "водяной знак UID не сдвинулся — письма будут приходить снова"
        )

        stored = db.session.scalars(
            db.select(PayPalMail).where(PayPalMail.paypal_account_id == pp_id)
        ).all()
        assert [m.subject for m in stored] == ["Zahlung erhalten"]

        # Старое письмо от Кляза (появилось до фильтра) не должно попасть в уведомления.
        db.session.add(PayPalMail(
            paypal_account_id=pp_id, uid=99,
            sender="Kleinanzeigen <noreply@kleinanzeigen.de>",
            subject="Neue Anzeigen von Patrick", kind="other",
            is_notified=False,
        ))
        db.session.commit()

        pending = mailpoll.pending_paypal_notifications()
        assert [m.subject for m in pending] == ["Zahlung erhalten"], (
            f"в уведомления пролезло чужое: {[m.subject for m in pending]}"
        )
        old = db.session.scalar(
            db.select(PayPalMail).where(PayPalMail.uid == 99)
        )
        assert old.is_notified is True, "старое чужое письмо осталось в очереди"
    print("OK: из ящика PayPal уведомляются только письма самого PayPal")


def test_auth_error_recorded():
    with app.app_context():
        admin = _admin()
        item = PayPalAccount(
            created_by=admin.id, email="bad@test.de",
            email_password="wrong", paypal_password="pp",
        )
        db.session.add(item)
        db.session.commit()
        pp_id = item.id

    with app.app_context(), mock.patch.object(
        mailbox, "fetch_new",
        side_effect=mailbox.MailAuthError("Неверный пароль почты"),
    ):
        item = db.session.get(PayPalAccount, pp_id)
        try:
            mailpoll.poll_paypal_one(item)
        except mailbox.MailAuthError:
            pass
        else:
            raise AssertionError("ожидали ошибку входа")
        assert "Неверный пароль" in (item.mail_error or "")
        assert item.mail_error_count == 1
    print("OK: ошибка входа PayPal-ящика записывается")


def test_paypal_disabled_user():
    """Пользователю с выключенным PayPal раздел закрыт и скрыт из меню."""
    from werkzeug.security import generate_password_hash
    with app.app_context():
        user = User(
            username="no_paypal", password_hash=generate_password_hash("pass"),
            role="user", ads_enabled=True, paypal_enabled=False,
        )
        db.session.add(user)
        db.session.commit()
        uid = user.id

    client = _client(uid)
    r = client.get("/paypal")
    assert r.status_code == 403, r.status_code
    r = client.post("/paypal/add", data={"email": "x@test.de"})
    assert r.status_code == 403
    assert (r.get_json() or {}).get("paypal_disabled") is True

    home = client.get("/").data.decode("utf-8", "replace")
    assert ">PayPal<" not in home, "PayPal виден в меню выключенному пользователю"
    print("OK: выключенный PayPal закрыт и скрыт из меню")


def test_other_user_isolated():
    with app.app_context():
        user = User(
            username="ppuser", password_hash="x", role="user",
            ads_enabled=True,
        )
        # пароль-хэш не важен для сессии, но поле обязательное
        from werkzeug.security import generate_password_hash
        user.password_hash = generate_password_hash("pass")
        db.session.add(user)
        db.session.commit()
        uid = user.id
        admin = _admin()
        db.session.add(PayPalAccount(
            created_by=admin.id, email="admin-only@test.de",
            email_password="x", paypal_password="y",
        ))
        db.session.add(PayPalAccount(
            created_by=uid, email="user-own@test.de",
            email_password="x", paypal_password="y",
        ))
        db.session.commit()

    client = _client(uid)
    html = client.get("/paypal").data.decode("utf-8", "replace")
    assert "user-own@test.de" in html
    assert "admin-only@test.de" not in html, "чужой PayPal виден"
    print("OK: обычный пользователь видит только свои PayPal-аккаунты")


if __name__ == "__main__":
    try:
        test_add_edit_delete()
        test_mail_check_and_notification()
        test_only_paypal_letters_notified()
        test_auth_error_recorded()
        test_paypal_disabled_user()
        test_other_user_isolated()
        print("Все тесты PayPal прошли")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
