"""Тесты автоматической регистрации: состояния, задачи агенту, bob.

Живой API bob не вызывается — он подменяется.
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import date
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"reg_test_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from app import bob, create_app, db, registration  # noqa: E402
from app.models import Account, MailMessage, Proxy, User  # noqa: E402

app = create_app()
app.testing = True
app.config["BOB_SMS_API_KEY"] = "test-key"
app.config["BOB_ALLOWED_GATEWAYS"] = "bob"
app.config["BOB_MAX_PRICE"] = 0.6
app.config["AGENT_TOKEN"] = "agent-secret"
app.config["ADSPOWER_API_URL"] = ""


def _admin():
    return User.query.filter_by(username="admin").one()


def _account(email="reg@test.de", **kwargs):
    values = dict(
        created_by=_admin().id,
        reg_date=date(2026, 1, 1),
        email=email,
        email_password="mail-pass",
        account_password="acc-pass",
        nick="TestNick",
    )
    values.update(kwargs)
    account = Account(**values)
    db.session.add(account)
    db.session.flush()
    return account


def test_states_and_labels():
    assert "logged_in" in registration.STATES
    assert registration.LABELS["link2"] == "вторая ссылка есть"
    assert len(registration.STATES) == len(set(registration.STATES))
    print("OK: состояния регистрации описаны и не дублируются")


def test_start_requires_nick():
    with app.app_context():
        account = _account("nonick@test.de", nick=None)
        db.session.commit()
        try:
            registration.start_registration(account)
        except registration.RegError as error:
            assert "ник" in str(error).lower(), error
        else:
            raise AssertionError("ожидали требование ника")
    print("OK: без ника регистрация не начинается")


def test_link_states_advance():
    with app.app_context():
        account = _account("links@test.de")
        account.reg_state = "wait_link1"
        db.session.commit()

        registration.on_link_received(account, "first")
        assert account.reg_state == "link1", account.reg_state

        registration.on_link_received(account, "reminder")
        assert account.reg_state == "link2", account.reg_state
    print("OK: письма двигают состояние: первая ссылка → вторая")


def test_bob_buy_and_code():
    """bob подменяется: покупка, код, отмена."""
    calls = []

    def fake_call(**params):
        calls.append(params)
        action = params.get("action")
        if action == "getPrices":
            return {"status": "success", "prices": {
                "bob": [{"price": 0.43, "gateway": None}],
                "dolphin": [{"price": 0.21, "gateway": "KSK"}],
            }}
        if action == "getNumber":
            assert params.get("gateway") == "bob", params
            return {"status": "success", "id": "777", "phone": "4915112345678",
                    "price": "0.43"}
        if action == "getCode":
            return {"status": "success", "message": "received",
                    "code": "12345", "full": "Kleinanzeigen code: 12345"}
        if action == "getCancel":
            return {"status": "success", "message": "Order canceled"}
        return {"status": "error", "message": "неизвестное действие"}

    with app.app_context(), mock.patch.object(bob, "_call", side_effect=fake_call):
        number = bob.buy_number()
        assert number["id"] == "777"
        assert number["gateway"] == "bob", number

        status, code, full = bob.get_code("777")
        assert status == "received" and code == "12345"

        assert bob.cancel("777") is True

        # dolphin отключён в настройках — его цена не должна выбираться.
        assert all(c.get("gateway") != "dolphin" for c in calls if c.get("action") == "getNumber")
    print("OK: bob покупает номер разрешённого провайдера, код и отмена работают")


def test_login_needs_link2():
    with app.app_context():
        account = _account("nologin@test.de")
        account.reg_state = "wait_link2"
        account.adspower_profile_id = "p1"
        db.session.commit()

        try:
            registration.start_login(account)
        except registration.RegError as error:
            assert "второй ссылки" in str(error).lower(), error
        else:
            raise AssertionError("ожидали требование второй ссылки")
    print("OK: без второй ссылки вход не начинается")


def test_agent_task_and_report():
    """Задача выдаётся агенту, отчёт двигает состояние."""
    with app.app_context():
        account = _account("agent@test.de")
        account.reg_state = "form"
        account.agent_task = "register"
        account.adspower_profile_id = "p9"
        db.session.commit()
        account_id = account.id

        task = registration.take_task()
        assert task is not None
        assert task["account_id"] == account_id
        assert task["task"] == "register"
        assert task["nick"] == "TestNick"
        assert task["password"] == "acc-pass"

        registration.agent_report(account, "register", True, "форма отправлена")
        account = db.session.get(Account, account_id)
        assert account.reg_state == "wait_link1", account.reg_state
        assert account.agent_task is None

        registration.agent_report(account, "login", True, "вошли")
        account = db.session.get(Account, account_id)
        assert account.reg_state == "logged_in", account.reg_state
    print("OK: агент получает задачу и отчётом двигает состояние")


def test_agent_api_auth():
    client = app.test_client()

    # Без токена — отказ.
    response = client.post("/agent/task")
    assert response.status_code == 403, response.status_code

    # С токеном — работает.
    response = client.post("/agent/task", headers={"X-Agent-Token": "agent-secret"})
    assert response.status_code == 200, response.status_code
    assert response.get_json()["ok"] is True

    response = client.get("/agent/ping", headers={"X-Agent-Token": "agent-secret"})
    assert response.status_code == 200
    print("OK: API агента закрыто токеном")


def test_mail_advances_registration():
    """Письмо с ссылкой двигает регистрацию через почтовый опрос."""
    from app import mailpoll

    with app.app_context():
        account = _account("mailreg@test.de")
        account.reg_state = "wait_link1"
        db.session.commit()
        account_id = account.id

        message = MailMessage(
            account_id=account_id, uid=1, kind="registration",
            subject="Schließe deine Registrierung ab",
            registration_stage="reminder",
            registration_links='["https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=x"]',
        )
        db.session.add(message)
        db.session.commit()

        mailpoll.apply_to_account(message)
        account = db.session.get(Account, account_id)
        assert account.reg_state == "link2", account.reg_state
    print("OK: письмо из почты само переводит регистрацию на вторую ссылку")


if __name__ == "__main__":
    try:
        test_states_and_labels()
        test_start_requires_nick()
        test_link_states_advance()
        test_bob_buy_and_code()
        test_login_needs_link2()
        test_agent_task_and_report()
        test_agent_api_auth()
        test_mail_advances_registration()
        print("Все тесты регистрации прошли")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)