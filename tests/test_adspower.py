"""Тесты интеграции с AdsPower: cookies по кнопке и удаление после продажи.

Запуск отдельным процессом (как и остальные тесты проекта): временная БД
создаётся через DATABASE_URL до импорта приложения.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import date, datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"adspower_test_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from app import adspower, create_app, db, shop  # noqa: E402
from app.models import Account, Log, ShopOrder, User  # noqa: E402

app = create_app()
app.testing = True
app.config["ADSPOWER_API_URL"] = "http://ads.test:50325"
app.config["ADSPOWER_API_KEY"] = "secret-key"
app.config["ADSPOWER_COOKIE_DOMAIN"] = "kleinanzeigen.de"
app.config["ADSPOWER_DELETE_AFTER_MINUTES"] = 60

PROFILES = [
    {"profile_id": "p_buyer", "profile_no": "1", "name": "Buyer@Mail.de"},
    {"profile_id": "p_other", "profile_no": "2", "name": "other@mail.de"},
    {"profile_id": "p_due", "profile_no": "3", "name": "due@test.de"},
    {"profile_id": "p_recent", "profile_no": "4", "name": "recent@test.de"},
    {"profile_id": "p_already", "profile_no": "5", "name": "already@test.de"},
    {"profile_id": "p_manual_due", "profile_no": "6", "name": "manualdue@test.de"},
    {"profile_id": "p_manual_nodate", "profile_no": "7", "name": "manualnodate@test.de"},
]
COOKIES = [
    {"name": "ka_session", "value": "1", "domain": ".kleinanzeigen.de", "path": "/"},
    {"name": "ka_user", "value": "2", "domain": "www.kleinanzeigen.de", "path": "/"},
    {"name": "ga", "value": "3", "domain": ".google.com", "path": "/"},
]
COOKIES_DELETE_CALLS = []


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


def fake_request(method, url, params=None, json=None, headers=None, timeout=None):
    assert headers == {"Authorization": "Bearer secret-key"}, headers
    path = url.split(":50325", 1)[-1]
    if path == "/api/v2/browser-profile/list":
        return FakeResponse({
            "code": 0,
            "msg": "Success",
            "data": {"list": PROFILES, "page": 1, "limit": 100},
        })
    if path == "/api/v2/browser-profile/cookies":
        pid = (params or {}).get("profile_id")
        if pid == "p_deleted":
            return FakeResponse({
                "code": -1,
                "msg": "profile not found",
                "data": None,
            })
        return FakeResponse({
            "code": 0,
            "msg": "success",
            "data": {"cookies": __import__("json").dumps(COOKIES)},
        })
    if path == "/api/v1/user/delete":
        COOKIES_DELETE_CALLS.append(list((json or {}).get("user_ids") or []))
        return FakeResponse({"code": 0, "msg": "success", "data": {}})
    raise AssertionError(f"неожиданный запрос {method} {url}")


def test_pull_cookies():
    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=fake_request
    ):
        pulled = adspower.pull_cookies("buyer@mail.de")
        assert pulled.profile_id == "p_buyer"
        assert pulled.count == 2
        assert pulled.total == 3
        assert pulled.domains == [".kleinanzeigen.de", "www.kleinanzeigen.de"]
        parsed = json.loads(pulled.text)
        assert {c["name"] for c in parsed} == {"ka_session", "ka_user"}

        try:
            adspower.pull_cookies("no-such@mail.de")
        except adspower.ProfileNotFound:
            pass
        else:
            raise AssertionError("ожидали ProfileNotFound")

    print("OK: cookies профиля фильтруются по домену Kleinanzeigen")


def test_empty_cookies_is_empty_list():
    with app.app_context(), mock.patch.object(
        adspower, "_request", return_value={"cookies": ""}
    ):
        assert adspower.cookies_of("p_new") == []
    with app.app_context(), mock.patch.object(
        adspower, "_request", return_value={"cookies": None}
    ):
        assert adspower.cookies_of("p_new") == []
    print("OK: пустые cookies нового профиля — это пустой список, а не ошибка")


def test_pull_by_current_profile_id_and_fallback():
    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=fake_request
    ):
        # Текущий профиль тянем сразу по id, без поиска по имени.
        same = adspower.pull_cookies("buyer@mail.de", profile_id="p_buyer")
        assert same.profile_id == "p_buyer"
        assert same.count == 2

        # Старый id удалён (профиль пересоздали вручную) — берём актуальный
        # профиль по имени, иначе свежие куки не доедут до сайта.
        fresh = adspower.pull_cookies("buyer@mail.de", profile_id="p_deleted")
        assert fresh.profile_id == "p_buyer", fresh.profile_id
        assert fresh.count == 2

        # Профиля нет вообще — ошибка по имени, а не пустые куки.
        try:
            adspower.pull_cookies("no-such@mail.de", profile_id="p_deleted")
        except adspower.ProfileNotFound:
            pass
        else:
            raise AssertionError("ожидали ProfileNotFound")
    print("OK: куки из текущего profile_id, при удалении — по имени")


def test_rate_limit_retried():
    calls = {"n": 0}

    def flaky(method, url, params=None, json=None, headers=None, timeout=None):
        calls["n"] += 1
        if calls["n"] < 3:
            return FakeResponse({
                "code": 1,
                "msg": "Too many request per second, please check",
                "data": None,
            })
        return FakeResponse({"code": 0, "msg": "Success", "data": {"ok": True}})

    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=flaky
    ), mock.patch.object(adspower.time, "sleep"):
        data = adspower._request("GET", "/status")

    assert calls["n"] == 3, calls["n"]
    assert data == {"ok": True}
    print("OK: лимит AdsPower «too many request» повторяется, а не падает")


def test_cookie_domain_missing():
    bad = [{"name": "ga", "value": "3", "domain": ".google.com", "path": "/"}]
    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=fake_request
    ), mock.patch.object(adspower, "list_profiles", return_value=PROFILES), mock.patch.object(
        adspower, "_request", return_value={"cookies": json.dumps(bad)}
    ):
        try:
            adspower.pull_cookies("buyer@mail.de")
        except adspower.AdsPowerError as error:
            assert "нет cookies домена kleinanzeigen.de" in str(error)
        else:
            raise AssertionError("ожидали ошибку про домен")

    print("OK: профиль без cookies Kleinanzeigen даёт понятную ошибку")


def _add_account(email, **kwargs):
    admin = User.query.filter_by(username="admin").one()
    account = Account(
        created_by=admin.id,
        reg_date=date(2026, 1, 1),
        email=email,
        email_password="email-pass",
        account_password="acc-pass",
        **kwargs,
    )
    db.session.add(account)
    db.session.flush()
    return account


def _add_delivered(account, delivered_at, suffix):
    order = ShopOrder(
        account_id=account.id,
        client_order_id=f"test-{suffix}-{account.id}",
        status=ShopOrder.DELIVERED,
        amount=10,
        expires_at=delivered_at,
        delivered_at=delivered_at,
    )
    db.session.add(order)
    return order


def test_cleanup_after_sale():
    now = datetime(2026, 12, 10, 12, 0, 0)
    with app.app_context():
        due = _add_account("due@test.de", sold=True, sold_price=10, for_sale=False)
        recent = _add_account("recent@test.de", sold=True, sold_price=10, for_sale=False)
        already = _add_account(
            "already@test.de", sold=True, sold_price=10, for_sale=False,
            adspower_deleted_at=now - timedelta(hours=5),
        )
        missing = _add_account("missing@test.de", sold=True, sold_price=10, for_sale=False)

        _add_delivered(due, now - timedelta(minutes=61), "due")
        _add_delivered(recent, now - timedelta(minutes=59), "recent")
        _add_delivered(already, now - timedelta(hours=2), "already")
        _add_delivered(missing, now - timedelta(minutes=90), "missing")
        db.session.commit()
        due_id, recent_id, already_id, missing_id = (
            due.id, recent.id, already.id, missing.id
        )
        already_before = already.adspower_deleted_at

    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=fake_request
    ):
        deleted = shop.delete_sold_adspower_profiles(now=now)
        assert deleted == 2, deleted  # due + missing

        due = db.session.get(Account, due_id)
        recent = db.session.get(Account, recent_id)
        already = db.session.get(Account, already_id)
        missing = db.session.get(Account, missing_id)

        assert due.adspower_deleted_at == now
        assert due.adspower_profile_id is None
        assert recent.adspower_deleted_at is None
        assert already.adspower_deleted_at == already_before
        assert missing.adspower_deleted_at == now
        assert COOKIES_DELETE_CALLS == [["p_due"]], COOKIES_DELETE_CALLS
        assert Log.query.filter_by(
            action="adspower_profile_deleted", target="due@test.de"
        ).count() == 1
        assert Log.query.filter_by(
            action="adspower_profile_missing", target="missing@test.de"
        ).count() == 1

        # Повторный вызов ничего не делает: все due-заказы уже обработаны.
        COOKIES_DELETE_CALLS.clear()
        assert shop.delete_sold_adspower_profiles(now=now) == 0
        assert COOKIES_DELETE_CALLS == []

    print("OK: профиль удаляется через час, свежие заказы не трогаются")


def test_cleanup_manually_sold():
    """Ручная продажа (галочка «Продан»): профиль тоже удаляется через час."""
    now = datetime(2026, 12, 10, 12, 0, 0)
    with app.app_context():
        due = _add_account(
            "manualdue@test.de", sold=True, sold_price=10, for_sale=False,
            sold_date=now - timedelta(minutes=61),
        )
        recent = _add_account(
            "manualrecent@test.de", sold=True, sold_price=10, for_sale=False,
            sold_date=now - timedelta(minutes=59),
        )
        nodate = _add_account(
            "manualnodate@test.de", sold=True, sold_price=10, for_sale=False,
        )
        paid = _add_account(
            "manualpaid@test.de", sold=True, sold_price=10, for_sale=False,
            sold_date=now - timedelta(hours=2),
        )
        db.session.add(ShopOrder(
            account_id=paid.id, client_order_id="test-manual-paid",
            status=ShopOrder.PAID, amount=10, expires_at=now,
        ))
        db.session.commit()
        due_id, recent_id, nodate_id, paid_id = due.id, recent.id, nodate.id, paid.id

    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=fake_request
    ):
        shop._ads_retry_after = 0.0
        shop._ads_warned.clear()
        COOKIES_DELETE_CALLS.clear()
        deleted = shop.delete_sold_adspower_profiles(now=now)
        assert deleted == 2, deleted  # manualdue + manualnodate
        due = db.session.get(Account, due_id)
        recent = db.session.get(Account, recent_id)
        nodate = db.session.get(Account, nodate_id)
        paid = db.session.get(Account, paid_id)
        assert due.adspower_deleted_at == now
        assert due.adspower_profile_id is None
        assert nodate.adspower_deleted_at == now
        assert recent.adspower_deleted_at is None
        assert paid.adspower_deleted_at is None
        assert log_count("adspower_profile_deleted", "manualdue@test.de") == 1

        # повторно не трогаем
        assert shop.delete_sold_adspower_profiles(now=now) == 0

    print("OK: профиль вручную проданного аккаунта удаляется через час")


def log_count(action, target):
    return Log.query.filter_by(action=action, target=target).count()


def test_cleanup_retries_when_ads_offline():
    now = datetime(2026, 12, 10, 13, 0, 0)
    with app.app_context():
        account = _add_account("offline@test.de", sold=True, sold_price=10, for_sale=False)
        _add_delivered(account, now - timedelta(minutes=61), "offline")
        db.session.commit()
        account_id = account.id

    def offline(*args, **kwargs):
        raise adspower.requests.ConnectionError("connection refused")

    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=offline
    ):
        shop._ads_retry_after = 0.0
        shop._ads_warned.clear()
        assert shop.delete_sold_adspower_profiles(now=now) == 0
        account = db.session.get(Account, account_id)
        assert account.adspower_deleted_at is None
        assert shop._ads_retry_after > 0

    print("OK: при недоступном AdsPower профиль не теряется, попытка повторится")


def test_cookie_route_saves_cookies():
    with app.app_context():
        account = _add_account("route@test.de", for_sale=False)
        db.session.commit()
        account_id = account.id

    pulled = adspower.PulledCookies(
        profile_id="p_route",
        profile_name="route@test.de",
        text='[{"name": "ka_session", "value": "1", "domain": ".kleinanzeigen.de"}]',
        count=1,
        total=2,
        domains=[".kleinanzeigen.de"],
    )

    client = app.test_client()
    response = client.post(
        "/login",
        data={"username": "admin", "password": "Pass79461355!"},
        follow_redirects=False,
    )
    assert response.status_code in (302, 303), response.status_code

    with mock.patch.object(adspower, "pull_cookies", return_value=pulled):
        response = client.post(f"/account/{account_id}/cookies/adspower")
    assert response.status_code == 200, response.data
    payload = response.get_json()
    assert payload["ok"] is True
    assert payload["profile_id"] == "p_route"
    assert payload["cookies"] == pulled.text

    with app.app_context():
        account = db.session.get(Account, account_id)
        assert account.cookies_text == pulled.text
        assert account.adspower_profile_id == "p_route"
        assert account.adspower_cookies_at is not None

        data = client.get(f"/account/{account_id}/json").get_json()
        assert data["adspower_profile_id"] == "p_route"
        assert data["adspower_cookies_at"]

    print("OK: кнопка сайта сохраняет cookies и id профиля")


def test_disabled_without_url():
    """Без ADSPOWER_API_URL ничего не дёргаем: кнопка говорит «не настроено»."""
    with app.app_context():
        account = _add_account(
            "off@test.de", sold=True, sold_price=10, for_sale=False
        )
        _add_delivered(account, datetime(2026, 1, 1, 12, 0), "off")
        db.session.commit()
        account_id = account.id

    client = app.test_client()
    client.post(
        "/login",
        data={"username": "admin", "password": "Pass79461355!"},
        follow_redirects=False,
    )

    previous = app.config["ADSPOWER_API_URL"]
    app.config["ADSPOWER_API_URL"] = ""
    try:
        with mock.patch.object(adspower.requests, "request") as request:
            response = client.post(f"/account/{account_id}/cookies/adspower")
        assert response.status_code == 503, response.data
        assert response.get_json()["ok"] is False
        request.assert_not_called()

        with app.app_context():
            assert shop.delete_sold_adspower_profiles(
                now=datetime(2026, 12, 10, 12, 0)
            ) == 0
    finally:
        app.config["ADSPOWER_API_URL"] = previous

    print("OK: без адреса API интеграция молчит и просит настройки")


if __name__ == "__main__":
    try:
        test_pull_cookies()
        test_empty_cookies_is_empty_list()
        test_pull_by_current_profile_id_and_fallback()
        test_rate_limit_retried()
        test_cookie_domain_missing()
        test_cleanup_after_sale()
        test_cleanup_manually_sold()
        test_cleanup_retries_when_ads_offline()
        test_cookie_route_saves_cookies()
        test_disabled_without_url()
        print("Все тесты AdsPower прошли")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
