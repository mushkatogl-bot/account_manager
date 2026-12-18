"""Галочка «в бота» сначала тянет свежие куки из AdsPower."""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"shop_listing_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import date  # noqa: E402
from unittest import mock  # noqa: E402

from werkzeug.security import generate_password_hash  # noqa: E402

from app import adspower, adspower_profiles, create_app, db  # noqa: E402
from app.models import Account, User  # noqa: E402

app = create_app()
app.testing = True
app.config["ADSPOWER_API_URL"] = "http://ads.test:50325"
app.config["ADSPOWER_API_KEY"] = "key"
app.config["ADSPOWER_COOKIE_DOMAIN"] = "kleinanzeigen.de"

with app.app_context():
    owner = User(username="listing_admin", password_hash=generate_password_hash("p"),
                 role="admin", ads_enabled=True, must_change_password=False)
    db.session.add(owner)
    db.session.commit()
    OWNER_ID = owner.id

    def add(email):
        account = Account(
            created_by=OWNER_ID, reg_date=date(2026, 1, 1), email=email,
            email_password="mailpass", account_password="accpass",
            status="TOP online", sold_price=25, cookies_text='[{"name":"x"}]',
        )
        db.session.add(account)
        db.session.commit()
        return account.id

    OK_ACC = add("listing-ok@test.de")
    FAIL_ACC = add("listing-fail@test.de")
    OFF_ACC = add("listing-off@test.de")
    DISABLE_ACC = add("listing-disable@test.de")


def _client():
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(OWNER_ID)
        session["_fresh"] = True
        session["account_status_csrf"] = "csrf-token"
    return client


def test_enable_pulls_cookies_first():
    client = _client()
    with mock.patch.object(adspower_profiles, "pull_cookies") as pull:
        r = client.post(f"/account/{OK_ACC}/shop-listing",
                        data={"enabled": "1"},
                        headers={"X-Status-CSRF": "csrf-token"})
    assert r.status_code == 204, r.data
    pull.assert_called_once()
    with app.app_context():
        assert db.session.get(Account, OK_ACC).for_sale is True
    print("OK: при включении «в бота» сначала выгружаются свежие куки")


def test_enable_blocked_when_profile_missing():
    client = _client()
    with mock.patch.object(
        adspower_profiles, "pull_cookies",
        side_effect=adspower.ProfileNotFound("нет профиля"),
    ):
        r = client.post(f"/account/{FAIL_ACC}/shop-listing",
                        data={"enabled": "1"},
                        headers={"X-Status-CSRF": "csrf-token"})
    assert r.status_code == 404, r.status_code
    assert "нет профиля" in (r.get_json() or {}).get("error", "")
    with app.app_context():
        assert db.session.get(Account, FAIL_ACC).for_sale is False, (
            "аккаунт включили в каталог без свежих куки"
        )
    print("OK: профиля нет — в каталог не включается, ошибка показывается")


def test_enable_blocked_when_ads_fails():
    client = _client()
    with mock.patch.object(
        adspower_profiles, "pull_cookies",
        side_effect=adspower.AdsPowerError("Ads Browser недоступен"),
    ):
        r = client.post(f"/account/{FAIL_ACC}/shop-listing",
                        data={"enabled": "1"},
                        headers={"X-Status-CSRF": "csrf-token"})
    assert r.status_code == 502
    assert "не удалось выгрузить" in (r.get_json() or {}).get("error", "").lower()
    with app.app_context():
        assert db.session.get(Account, FAIL_ACC).for_sale is False
    print("OK: Ads недоступен — в каталог не включается")


def test_without_ads_keeps_old_behaviour():
    client = _client()
    with mock.patch.object(adspower, "configured", return_value=False), \
            mock.patch.object(adspower_profiles, "pull_cookies") as pull:
        r = client.post(f"/account/{OFF_ACC}/shop-listing",
                        data={"enabled": "1"},
                        headers={"X-Status-CSRF": "csrf-token"})
    assert r.status_code == 204
    pull.assert_not_called()
    with app.app_context():
        assert db.session.get(Account, OFF_ACC).for_sale is True
    print("OK: без AdsPower витрина работает как раньше, без выгрузки")


def test_disable_does_not_pull():
    with app.app_context():
        account = db.session.get(Account, DISABLE_ACC)
        account.for_sale = True
        db.session.commit()

    client = _client()
    with mock.patch.object(adspower_profiles, "pull_cookies") as pull:
        r = client.post(f"/account/{DISABLE_ACC}/shop-listing",
                        data={"enabled": "0"},
                        headers={"X-Status-CSRF": "csrf-token"})
    assert r.status_code == 204
    pull.assert_not_called()
    with app.app_context():
        assert db.session.get(Account, DISABLE_ACC).for_sale is False
    print("OK: снятие с витрины куки не трогает")


if __name__ == "__main__":
    try:
        test_enable_pulls_cookies_first()
        test_enable_blocked_when_profile_missing()
        test_enable_blocked_when_ads_fails()
        test_without_ads_keeps_old_behaviour()
        test_disable_does_not_pull()
        print("Все тесты галочки «в бота» прошли")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
