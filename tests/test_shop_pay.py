"""Кошелёк xRocket у каждого продавца: счета и подпись вебхука.

Проверяем главное: счёт по аккаунту уходит в кошелёк его владельца, а не в
общий; продавец без своего токена в каталог не попадает.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"shop_pay_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH
os.environ.setdefault("SECRET_KEY", "test-secret")

from unittest import mock  # noqa: E402

from werkzeug.security import generate_password_hash  # noqa: E402

from app import create_app, db, shop  # noqa: E402
from app import xrocket  # noqa: E402
from app.models import Account, ShopOrder, ShopSetting, User  # noqa: E402

app = create_app()
app.testing = True
app.config["TELEGRAM_BOT_TOKEN"] = "123:test"
app.config["XROCKET_API_TOKEN"] = "owner-token"
app.config["XROCKET_WEBHOOK_SECRET"] = "owner-secret"

OWNER_TOKEN = "owner-token"
TKACH_TOKEN = "tkach-token"
TKACH_SECRET = "tkach-secret"


class FakeResponse:
    def __init__(self, data, status_code=200):
        self.status_code = status_code
        self._data = data

    def json(self):
        return self._data


def _user(name, *, token=None, secret=None, enabled=True, role="user"):
    user = User(
        username=name, password_hash=generate_password_hash("pass"),
        role=role, ads_enabled=True,
    )
    user.xrocket_api_token = token
    user.xrocket_webhook_secret = secret
    db.session.add(user)
    db.session.flush()
    if enabled:
        db.session.add(ShopSetting(user_id=user.id, enabled=True))
    db.session.commit()
    return user.id


def _account(owner_id, email, price=50.0):
    from datetime import date

    account = Account(
        reg_date=date(2026, 1, 1),
        email=email,
        email_password="mailpass",
        account_password="accpass",
        cookies_text="[]",
        for_sale=True,
        sold=False,
        sold_price=price,
        created_by=owner_id,
    )
    db.session.add(account)
    db.session.commit()
    return account.id


def _login(client, user_id):
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True


def test_catalog_skips_seller_without_token():
    with app.app_context():
        owner = _user("owner_test", role="admin")        # общий токен из env
        no_token = _user("seller_no_token")              # витрина есть, токена нет
        with_token = _user("seller_with_token", token=TKACH_TOKEN)

        _account(owner, "owner@test.de")
        _account(no_token, "no-token@test.de")
        _account(with_token, "with-token@test.de")

        assert shop.pay_token(None) == OWNER_TOKEN
        assert shop.pay_token(owner) == OWNER_TOKEN
        assert shop.pay_token(no_token) == "", "обычному продавцу достался чужой кошелёк"
        assert shop.pay_token(with_token) == TKACH_TOKEN

        assert shop.is_enabled(no_token) is False, "без своего токена продавать нельзя"
        assert shop.is_enabled(with_token) is True

        emails = [a.email for a in shop.showcase()]
        assert "with-token@test.de" in emails
        assert "owner@test.de" in emails
        assert "no-token@test.de" not in emails, "аккаунты без кошелька попали в каталог"
    print("OK: продавец без своего токена в каталог не попадает")


def test_invoice_goes_to_seller_wallet():
    with app.app_context():
        seller = _user("seller_pay", token=TKACH_TOKEN)
        account_id = _account(seller, "pay@test.de", price=42.0)
        seen = {}

        def fake_post(url, json=None, headers=None, timeout=None):
            seen["headers"] = headers
            seen["payload"] = json
            return FakeResponse({
                "id": "inv-1",
                "clientInvoiceId": json["clientInvoiceId"],
                "status": "active",
                "links": {"telegramBotLink": "https://t.me/xRocket?start=inv-1"},
            })

        with mock.patch.object(xrocket.requests, "post", side_effect=fake_post):
            order = shop.create_order(account_id, tg_user_id="777", tg_username="buyer")

        assert seen["headers"]["Authorization"] == f"Bearer {TKACH_TOKEN}", (
            f"счёт ушёл не в кошелёк продавца: {seen['headers']}"
        )
        assert order.pay_link.startswith("https://t.me/xRocket")
        assert order.amount == 42.0

        # Сверка статуса тоже идёт его токеном.
        def fake_get(url, params=None, headers=None, timeout=None):
            seen["get_headers"] = headers
            return FakeResponse({"clientInvoiceId": "x", "status": "paid", "links": {}})

        with mock.patch.object(xrocket.requests, "get", side_effect=fake_get):
            shop._remote_status(order)
        assert seen["get_headers"]["Authorization"] == f"Bearer {TKACH_TOKEN}"

        # И отмена счёта — тоже.
        def fake_delete(url, params=None, headers=None, timeout=None):
            seen["del_headers"] = headers
            return FakeResponse({})

        with mock.patch.object(xrocket.requests, "delete", side_effect=fake_delete):
            shop._cancel_remote(order)
        assert seen["del_headers"]["Authorization"] == f"Bearer {TKACH_TOKEN}"
    print("OK: счёт, сверка и отмена идут токеном владельца аккаунта")


def test_owner_account_uses_common_token():
    with app.app_context():
        owner = _user("owner_pay", role="admin")
        account_id = _account(owner, "own@test.de", price=10.0)
        seen = {}

        def fake_post(url, json=None, headers=None, timeout=None):
            seen["headers"] = headers
            return FakeResponse({"id": "inv-2", "clientInvoiceId": json["clientInvoiceId"],
                                 "status": "active", "links": {"telegramBotLink": "l"}})

        with mock.patch.object(xrocket.requests, "post", side_effect=fake_post):
            shop.create_order(account_id, tg_user_id="1", tg_username="b")

        assert seen["headers"]["Authorization"] == f"Bearer {OWNER_TOKEN}"
    print("OK: аккаунт владельца по-прежнему считается общим токеном")


def test_signature_accepts_seller_secret():
    with app.app_context():
        seller = _user("seller_webhook", token=TKACH_TOKEN, secret=TKACH_SECRET)
        assert seller  # токен нужен только для продажи

        body = json.dumps({
            "id": "evt-1", "type": "invoice",
            "data": {"event": "invoice_status_changed",
                     "invoice": {"clientInvoiceId": "ord_1", "status": "paid"}},
        }).encode()
        ts = str(int(time.time() * 1000))

        def signed(secret):
            return hmac.new(secret.encode(), f"{ts}.".encode() + body,
                            hashlib.sha256).hexdigest()

        headers = {
            "Signature": signed(TKACH_SECRET),
            "Signature-Version": "v1",
            "Signature-Timestamp": ts,
        }
        event = xrocket.verify_signature(headers=headers, raw_body=body)
        assert event and event["id"] == "evt-1", "событие с секретом продавца не принято"

        headers["Signature"] = signed("wrong-secret")
        assert xrocket.verify_signature(headers=headers, raw_body=body) is None

        headers["Signature"] = signed("owner-secret")
        assert xrocket.verify_signature(headers=headers, raw_body=body)
    print("OK: вебхук принимается по секрету продавца, чужой секрет отклоняется")


def test_shop_tab_saves_wallet():
    with app.app_context():
        seller = _user("seller_ui")
        _account(seller, "ui@test.de")

    client = app.test_client()
    _login(client, seller)

    page = client.get("/?tab=shop")
    assert page.status_code == 200
    html = page.data.decode("utf-8", "replace")
    assert "Мой кошелёк xRocket" in html
    assert "Токен не задан" in html, "не предупредили, что аккаунты не пойдут в каталог"

    r = client.post("/shop/pay", data={
        "xrocket_api_token": TKACH_TOKEN,
        "xrocket_webhook_secret": TKACH_SECRET,
    })
    assert r.status_code in (302, 303), r.status_code

    with app.app_context():
        user = db.session.get(User, seller)
        assert user.xrocket_api_token == TKACH_TOKEN
        assert user.xrocket_webhook_secret == TKACH_SECRET
        assert shop.is_enabled(seller) is True
        emails = [a.email for a in shop.showcase()]
        assert "ui@test.de" in emails, "после токена аккаунт не попал в каталог"

    html = client.get("/?tab=shop").data.decode("utf-8", "replace")
    assert TKACH_TOKEN not in html, "токен показан на странице открытым текстом"
    assert TKACH_TOKEN[-4:] in html, "не показали хвост токена для проверки"

    # Кнопка «убрать» возвращает общий кошелёк.
    client.post("/shop/pay", data={"clear": "1"})
    with app.app_context():
        assert db.session.get(User, seller).xrocket_api_token is None
    print("OK: продавец сам сохраняет свой кошелёк, токен не показывается")


if __name__ == "__main__":
    try:
        test_catalog_skips_seller_without_token()
        test_invoice_goes_to_seller_wallet()
        test_owner_account_uses_common_token()
        test_signature_accepts_seller_secret()
        test_shop_tab_saves_wallet()
        print("Все тесты кошелька прошли")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
