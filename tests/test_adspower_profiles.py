"""Тесты профилей AdsPower: пул прокси, создание, снапшот, воссоздание.

Запуск отдельным процессом: временная БД задаётся через DATABASE_URL до
импорта приложения (как в остальных тестах проекта).
"""
from __future__ import annotations

import json
import json as jsonlib
import os
import sys
import tempfile
from datetime import date, datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"adspower_profiles_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from app import adspower, adspower_profiles, create_app, db, proxies  # noqa: E402
from app.models import Account, Proxy, SupportTicket, User  # noqa: E402

app = create_app()
app.testing = True
app.config["ADSPOWER_API_URL"] = "http://ads.test:50325"
app.config["ADSPOWER_API_KEY"] = ""
app.config["ADSPOWER_COOKIE_DOMAIN"] = "kleinanzeigen.de"
app.config["ADSPOWER_GROUP_NAME"] = "Online"
# Проверка прокси ходит в интернет — в тестах не нужна.
app.config["PROXY_VALIDATE"] = False

COOKIES = [
    {"name": "ka_session", "value": "1", "domain": ".kleinanzeigen.de", "path": "/"},
    {"name": "ka_user", "value": "2", "domain": "www.kleinanzeigen.de", "path": "/"},
    {"name": "ga", "value": "3", "domain": ".google.com", "path": "/"},
]

STATE = {
    "profiles": [],
    "created": [],
    "deleted": [],
    "updated": [],
    "created_groups": [],
    "stopped": [],
}


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


def fake_request(method, url, params=None, json=None, headers=None, timeout=None):
    path = url.split(":50325", 1)[-1]
    payload = json or {}

    if path == "/api/v1/group/list":
        return FakeResponse({
            "code": 0, "msg": "Success",
            "data": {"list": [
                {"group_id": "109", "group_name": "Online"},
                {"group_id": "110", "group_name": "Other"},
            ]},
        })

    if path == "/api/v1/group/create":
        STATE["created_groups"].append(payload.get("group_name"))
        return FakeResponse({
            "code": 0, "msg": "Success",
            "data": {"group_id": "222"},
        })

    if path == "/api/v2/browser-profile/list":
        wanted = payload.get("profile_id")
        items = STATE["profiles"]
        if wanted:
            items = [p for p in items if p["profile_id"] in wanted]
        return FakeResponse({
            "code": 0, "msg": "Success",
            "data": {"list": items, "page": 1, "limit": 100},
        })

    if path == "/api/v2/browser-profile/create":
        STATE["created"].append(payload)
        profile_id = f"new{len(STATE['created'])}"
        return FakeResponse({
            "code": 0, "msg": "Success",
            "data": {"profile_id": profile_id, "profile_no": "1"},
        })

    if path == "/api/v2/browser-profile/cookies":
        return FakeResponse({
            "code": 0, "msg": "success",
            "data": {"cookies": jsonlib.dumps(COOKIES)},
        })

    if path == "/api/v2/browser-profile/stop":
        STATE["stopped"].append(payload.get("profile_id"))
        return FakeResponse({"code": 0, "msg": "success", "data": {}})

    if path == "/api/v2/browser-profile/update":
        STATE["updated"].append(payload)
        return FakeResponse({"code": 0, "msg": "Success", "data": {}})

    if path in ("/api/v2/browser-profile/delete", "/api/v1/user/delete"):
        ids = payload.get("profile_id") or payload.get("user_ids") or []
        STATE["deleted"].extend(ids)
        return FakeResponse({"code": 0, "msg": "success", "data": {}})

    raise AssertionError(f"неожиданный запрос {method} {url}")


def reset_state(profiles=None):
    STATE["profiles"] = list(profiles or [])
    STATE["created"] = []
    STATE["deleted"] = []
    STATE["updated"] = []
    STATE["created_groups"] = []
    STATE["stopped"] = []


def _admin():
    return User.query.filter_by(username="admin").one()


def _add_account(email, **kwargs):
    account = Account(
        created_by=_admin().id,
        reg_date=date(2026, 1, 1),
        email=email,
        email_password="mail-pass",
        account_password="acc-pass",
        **kwargs,
    )
    db.session.add(account)
    db.session.flush()
    return account


def _add_proxy(host="1.2.3.4", port="1000", user="u", password="p"):
    proxy = Proxy(
        raw=f"http://{user}:{password}@{host}:{port}",
        proxy_type="http",
        host=host,
        port=port,
        username=user,
        password=password,
        status="free",
        owner_id=_admin().id,
    )
    db.session.add(proxy)
    db.session.flush()
    return proxy


# ============================================================
# ПАРСИНГ ПРОКСИ
# ============================================================
def test_proxy_parsing():
    line = (
        "http://bpuser-fLe1N1Tg:4Febk4MY58nYYr80FkYC_country-DE_session-QRUsVsbm_lifetime-1440"
        "@residential-x.bpproxy.at:1000[https://ip.bpproxy.at/r/D1PYdZOYaf68]"
    )
    data = proxies.parse_line(line)
    assert data is not None
    assert data["proxy_type"] == "http"
    assert data["host"] == "residential-x.bpproxy.at"
    assert data["port"] == "1000"
    assert data["username"] == "bpuser-fLe1N1Tg"
    assert data["password"].endswith("_lifetime-1440")
    assert data["stats_url"].startswith("https://ip.bpproxy.at/r/")

    colon = proxies.parse_line("5.6.7.8:8000:user:pass")
    assert colon["host"] == "5.6.7.8" and colon["username"] == "user"

    plain = proxies.parse_line("5.6.7.8:8000")
    assert plain["username"] is None and plain["port"] == "8000"

    socks = proxies.parse_line("socks5://user:pass@1.1.1.1:1080")
    assert socks["proxy_type"] == "socks5"

    # SOCKS5 без схемы: тип выбирается при загрузке; логин бывает с запятыми.
    comma_user = (
        "user_0047ae6d09,type_residential,country_de,asn_3320,"
        "sesstime_10080,session_t5h61ln9rj100"
    )
    socks_default = proxies.parse_line(
        f"5.6.7.8:1080:{comma_user}:secretpass", default_type="socks5"
    )
    assert socks_default["proxy_type"] == "socks5"
    assert socks_default["username"] == comma_user
    assert socks_default["password"] == "secretpass"

    # Явная схема в строке важнее выбранного типа.
    explicit = proxies.parse_line("http://u:p@1.1.1.1:8080", default_type="socks5")
    assert explicit["proxy_type"] == "http"

    no_scheme = proxies.parse_line("u:p@1.1.1.2:1080", default_type="socks5")
    assert no_scheme["proxy_type"] == "socks5"

    nopass = proxies.parse_line(f"{comma_user}@1.1.1.3:1080", default_type="socks5")
    assert nopass["username"] == comma_user and nopass["password"] is None

    assert proxies.parse_line("ерунда") is None
    assert proxies.parse_line("1.2.3.4:99999") is None
    print("OK: прокси разбираются из всех форматов, мусор отбрасывается")


def test_proxy_import_dedup():
    with app.app_context():
        Proxy.query.delete()
        db.session.commit()

        added, skipped, errors = proxies.import_text(
            "http://u:p@1.1.1.1:1000\n"
            "http://u:p@1.1.1.1:1000\n"
            "2.2.2.2:2000:user:pass\n"
            "мусор\n"
        )
        assert added == 2, added
        assert skipped == 1, skipped
        assert errors == ["мусор"], errors
        assert proxies.free_count() == 2

        # Один хост, один логин, разные сессии в пароле — это разные прокси.
        added, skipped, errors = proxies.import_text(
            "http://u:session-AAA@residential.bpproxy.at:1000[url-a]\n"
            "http://u:session-BBB@residential.bpproxy.at:1000[url-b]\n"
            "http://u:session-CCC@residential.bpproxy.at:1000[url-c]\n"
        )
        assert added == 3, added
        assert skipped == 0, skipped
        assert proxies.free_count() == 5

        # Повторная вставка тех же сессий — уже дубли.
        added, skipped, errors = proxies.import_text(
            "http://u:session-AAA@residential.bpproxy.at:1000[url-a]\n"
        )
        assert added == 0 and skipped == 1
    print("OK: импорт пула пропускает дубликаты и показывает мусор")


# ============================================================
# СОЗДАНИЕ ПРОФИЛЯ
# ============================================================
def test_create_profile():
    with app.app_context():
        Proxy.query.delete()
        db.session.commit()
        account = _add_account("create@test.de")
        _add_proxy()
        db.session.commit()
        account_id = account.id

    reset_state()
    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=fake_request
    ):
        account = db.session.get(Account, account_id)
        profile_id = adspower_profiles.create_for_account(account)
        assert profile_id == "new1"

        payload = STATE["created"][0]
        assert payload["name"] == "create@test.de"
        assert payload["username"] == "create@test.de"
        assert payload["password"] == "acc-pass"
        assert payload["group_id"] == "109"
        assert payload["platform"] == "kleinanzeigen.de"

        fp = payload["fingerprint_config"]
        assert fp["webrtc"] == "disabled"
        assert fp["timezone"] == "Europe/Berlin"
        assert fp["automatic_timezone"] == "0"
        assert fp["language"] == ["de-DE", "de"]
        assert fp["language_switch"] == "0"
        assert fp["webgl"] == "3"
        assert fp["screen_resolution"] == "random"

        assert payload["user_proxy_config"]["proxy_host"] == "1.2.3.4"
        assert payload["user_proxy_config"]["proxy_password"] == "p"

        account = db.session.get(Account, account_id)
        assert account.adspower_profile_id == "new1"
        assert account.is_on_pc is True
        assert account.adspower_fingerprint

        proxy = account.proxy_record
        assert proxy is not None and proxy.status == "busy"
        assert proxies.free_count() == 0
    print("OK: профиль создаётся с берлинской таймзоной, немецким языком и WebRTC off")


def test_create_requires_proxy():
    with app.app_context():
        Proxy.query.delete()
        db.session.commit()
        account = _add_account("noproxy@test.de")
        db.session.commit()

        try:
            with mock.patch.object(adspower.requests, "request", side_effect=fake_request):
                adspower_profiles.create_for_account(account)
        except adspower_profiles.ProfileError as error:
            assert "прокси" in str(error).lower()
        else:
            raise AssertionError("ожидали ошибку про пул прокси")
    print("OK: без свободной прокси профиль не создаётся")


def test_create_refuses_duplicate():
    with app.app_context():
        Proxy.query.delete()
        db.session.commit()
        account = _add_account("dup@test.de")
        _add_proxy()
        db.session.commit()

    reset_state([{"profile_id": "old1", "name": "dup@test.de"}])
    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=fake_request
    ):
        account = Account.query.filter_by(email="dup@test.de").one()
        try:
            adspower_profiles.create_for_account(account)
        except adspower_profiles.ProfileError as error:
            assert "уже есть профиль" in str(error)
        else:
            raise AssertionError("ожидали отказ из-за дубля")
        assert STATE["created"] == []
    print("OK: если профиль с таким email уже есть — создание отклоняется")


# ============================================================
# СНАПШОТ И УДАЛЕНИЕ
# ============================================================
def test_proxy_type_import_and_change():
    """При загрузке выбирается HTTP/SOCKS5, тип можно сменить у прокси."""
    with app.app_context():
        Proxy.query.delete()
        db.session.commit()
        admin_id = _admin().id

    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(admin_id)
        session["_fresh"] = True

    comma_user = "user_0047ae6d09,type_residential,country_de,session_abc"
    r = client.post("/proxies", data={
        "lines": f"1.2.3.4:1080:{comma_user}:pass\nhttp://u:p@5.5.5.5:8080",
        "proxy_type": "socks5",
    })
    assert r.status_code == 200
    with app.app_context():
        rows = Proxy.query.order_by(Proxy.id).all()
        assert len(rows) == 2, len(rows)
        by_host = {p.host: p for p in rows}
        assert by_host["1.2.3.4"].proxy_type == "socks5"
        assert by_host["1.2.3.4"].username == comma_user
        assert by_host["5.5.5.5"].proxy_type == "http"
        socks_id = by_host["1.2.3.4"].id

    # Меняем тип готовой прокси.
    r = client.post(f"/proxies/{socks_id}/type", data={"type": "http"})
    assert r.status_code == 200 and r.get_json()["type"] == "http"
    with app.app_context():
        p = db.session.get(Proxy, socks_id)
        assert p.proxy_type == "http"
        p.status = "busy"
        db.session.commit()
    r = client.post(f"/proxies/{socks_id}/type", data={"type": "socks5"})
    assert r.status_code == 400, "занятой прокси тип менять нельзя"
    print("OK: при загрузке выбирается SOCKS5/HTTP, тип можно сменить")


def test_snapshot_and_delete():
    with app.app_context():
        account = Account.query.filter_by(email="create@test.de").one()
        account_id = account.id
        profile_id = account.adspower_profile_id

    reset_state([{
        "profile_id": profile_id,
        "name": "create@test.de",
        "group_id": "109",
        "group_name": "Online",
        "platform": "kleinanzeigen.de",
        "username": "create@test.de",
        "password": "acc-pass",
        "user_proxy_config": {
            "proxy_soft": "other", "proxy_type": "http",
            "proxy_host": "1.2.3.4", "proxy_port": "1000",
            "proxy_user": "u", "proxy_password": "p",
        },
    }])

    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=fake_request
    ):
        account = db.session.get(Account, account_id)
        snapshot = adspower_profiles.snapshot_and_delete(account)

        assert STATE["deleted"] == [profile_id]
        assert STATE["stopped"] == [profile_id], "профиль закрывают перед снятием кук"
        assert len(snapshot["cookies"]) == 2
        assert snapshot["proxy"]["proxy_host"] == "1.2.3.4"
        assert snapshot["username"] == "create@test.de"
        assert snapshot["fingerprint"]["webrtc"] == "disabled"

        account = db.session.get(Account, account_id)
        assert account.adspower_profile_id is None
        assert account.is_on_pc is False
        assert account.adspower_deleted_at is not None
        assert account.can_recreate_profile is True
        assert account.cookies_text
        assert json.loads(account.cookies_text)[0]["name"] == "ka_session"
    print("OK: снапшот сохраняет прокси, логин и куки, профиль удаляется")


# ============================================================
# ВОССОЗДАНИЕ
# ============================================================
def test_recreate():
    with app.app_context():
        account = Account.query.filter_by(email="create@test.de").one()
        account_id = account.id

    reset_state()
    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=fake_request
    ):
        account = db.session.get(Account, account_id)
        profile_id = adspower_profiles.recreate_for_account(account)
        assert profile_id == "new1"

        payload = STATE["created"][0]
        assert payload["name"] == "create@test.de"
        assert payload["user_proxy_config"]["proxy_host"] == "1.2.3.4"
        # Куки вернулись в профиль (только домен KA).
        cookies = json.loads(payload["cookie"])
        assert {c["name"] for c in cookies} == {"ka_session", "ka_user"}
        assert payload["fingerprint_config"]["webrtc"] == "disabled"

        account = db.session.get(Account, account_id)
        assert account.adspower_profile_id == "new1"
        assert account.is_on_pc is True
        assert account.adspower_deleted_at is None
    print("OK: воссоздание подставляет прокси, логин и cookies из снапшота")


# ============================================================
# ПИСЬМО В ТП УДАЛЯЕТ ПРОФИЛЬ
# ============================================================
def test_ticket_removes_profile():
    with app.app_context():
        account = Account.query.filter_by(email="create@test.de").one()
        account_id = account.id
        profile_id = account.adspower_profile_id

    reset_state([{
        "profile_id": profile_id,
        "name": "create@test.de",
        "username": "create@test.de",
        "password": "acc-pass",
        "user_proxy_config": {"proxy_host": "1.2.3.4", "proxy_port": "1000"},
    }])

    client = app.test_client()
    client.post("/login", data={"username": "admin", "password": "Pass79461355!"})

    with mock.patch.object(adspower.requests, "request", side_effect=fake_request):
        response = client.post(
            f"/account/{account_id}/ticket/add",
            data={
                "sent_date": "2026-12-10",
                "text": "Прошу разблокировать",
                "outcome": "pending",
                "remove_profile": "on",
            },
        )
    assert response.status_code == 200, response.data
    payload = response.get_json()
    assert payload["ok"] is True
    assert payload.get("profile_removed") is True, payload

    with app.app_context():
        account = db.session.get(Account, account_id)
        assert account.adspower_profile_id is None
        assert account.is_on_pc is False
        assert SupportTicket.query.filter_by(account_id=account_id).count() >= 1
    print("OK: письмо в ТП собирает снапшот и удаляет профиль")


def test_ticket_keeps_profile_without_flag():
    with app.app_context():
        account = _add_account("keep@test.de", adspower_profile_id="keep1")
        db.session.commit()
        account_id = account.id

    reset_state([{"profile_id": "keep1", "name": "keep@test.de"}])

    client = app.test_client()
    client.post("/login", data={"username": "admin", "password": "Pass79461355!"})

    with mock.patch.object(adspower.requests, "request", side_effect=fake_request):
        response = client.post(
            f"/account/{account_id}/ticket/add",
            data={"sent_date": "2026-12-10", "outcome": "pending"},
        )
    assert response.status_code == 200
    assert response.get_json().get("profile_removed") is None

    with app.app_context():
        assert db.session.get(Account, account_id).adspower_profile_id == "keep1"
    print("OK: без галки профиль не трогается")


# ============================================================
# ПРОКСИ ПОСЛЕ ПРОДАЖИ
# ============================================================
def test_proxy_released_on_sale():
    with app.app_context():
        account = _add_account("sold@test.de")
        proxy = _add_proxy(host="9.9.9.9", port="9999")
        proxy.status = "busy"
        proxy.account_id = account.id
        db.session.commit()

        proxies.release_for_sale(account)
        db.session.commit()

        proxy = db.session.get(Proxy, proxy.id)
        assert proxy.status == "used"
        assert proxy.account_id is None
        assert proxy.used_at is not None
        assert account.proxy_record is None
    print("OK: после продажи прокси списывается навсегда")


def test_sync_links_and_proxies():
    with app.app_context():
        Proxy.query.delete()
        db.session.commit()
        account = _add_account("sync@test.de")
        db.session.commit()
        account_id = account.id

    reset_state([{
        "profile_id": "sync1",
        "name": "sync@test.de",
        "group_id": "109",
        "created_time": "1796735998",
        "user_proxy_config": {
            "proxy_host": "7.7.7.7", "proxy_port": "7000",
            "proxy_user": "u", "proxy_password": "p",
        },
    }])

    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=fake_request
    ):
        linked, ambiguous, total = adspower_profiles.sync_links()
        assert "sync@test.de" in linked, linked
        assert total == 1
        assert ambiguous == []

        account = db.session.get(Account, account_id)
        assert account.adspower_profile_id == "sync1"
        assert account.is_on_pc is True
        assert account.adspower_created_at is not None

        proxy = account.proxy_record
        assert proxy is not None, "прокси ручного профиля должна попасть в пул"
        assert proxy.status == "busy"
        assert proxy.host == "7.7.7.7"
        assert proxy.port == "7000"
    print("OK: синхронизация связывает профили по email и забирает их прокси в пул")


def test_edit_does_not_wipe_cookies():
    with app.app_context():
        account = Account.query.filter_by(email="create@test.de").one()
        account.cookies_text = '[{"name": "ka_session", "value": "1"}]'
        db.session.commit()
        account_id = account.id

    client = app.test_client()
    client.post("/login", data={"username": "admin", "password": "Pass79461355!"})

    base = {
        "reg_date": "2026-01-01",
        "email": "create@test.de",
        "email_password": "mail-pass",
        "account_password": "acc-pass",
        "status": "online",
    }

    # Пустое скрытое поле (как в карточке) не должно стирать куки.
    response = client.post(f"/account/{account_id}/edit", data=dict(base, cookies_text=""))
    assert response.status_code in (200, 302), response.status_code
    with app.app_context():
        account = db.session.get(Account, account_id)
        assert account.cookies_text, "пустое поле стёрло куки"

    # Совсем без поля — тоже.
    response = client.post(f"/account/{account_id}/edit", data=base)
    assert response.status_code in (200, 302)
    with app.app_context():
        account = db.session.get(Account, account_id)
        assert account.cookies_text

    # Непустое значение по-прежнему сохраняется (ручная вставка).
    response = client.post(
        f"/account/{account_id}/edit",
        data=dict(base, cookies_text='[{"name": "manual"}]'),
    )
    assert response.status_code in (200, 302)
    with app.app_context():
        account = db.session.get(Account, account_id)
        assert "manual" in account.cookies_text
    print("OK: сохранение карточки не стирает куки, ручная вставка работает")


def test_pages_render():
    client = app.test_client()
    response = client.post(
        "/login", data={"username": "admin", "password": "Pass79461355!"}
    )
    assert response.status_code in (302, 303)

    for url in ("/", "/proxies", "/adspower/migrate"):
        response = client.get(url)
        assert response.status_code == 200, (url, response.status_code)
        assert b"<!doctype html>" in response.data[:200].lower(), url

    with app.app_context():
        account = Account.query.filter_by(email="keep@test.de").one()
        account_id = account.id

    response = client.get(f"/account/{account_id}/adspower/info")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["ok"] is True
    assert payload["profile_id"] == "keep1"
    assert payload["is_on_pc"] in (True, False)
    print("OK: главная, пул прокси, страница миграции и карточка профиля открываются")


def test_recreate_without_snapshot():
    """Профиль удалили до снапшотов — восстанавливаем из карточки аккаунта."""
    with app.app_context():
        admin = User.query.filter_by(username="admin").one()
        account = Account(
            created_by=admin.id, reg_date=date(2026, 1, 1),
            email="nosnap@example.com", email_password="p",
            account_password="acc-pass", status="online",
            cookies_text='[{"name": "ka_session", "value": "1", '
                         '"domain": ".kleinanzeigen.de"}]',
        )
        db.session.add(account)
        db.session.flush()
        proxy = _add_proxy(host="8.8.8.8", port="8888")
        proxy.status = "busy"
        proxy.account_id = account.id
        db.session.commit()
        account_id = account.id

    reset_state()
    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=fake_request
    ):
        account = db.session.get(Account, account_id)
        assert account.can_recreate_profile is True
        profile_id = adspower_profiles.recreate_for_account(account)
        assert profile_id == "new1"

        payload = STATE["created"][0]
        assert payload["username"] == "nosnap@example.com"
        assert payload["password"] == "acc-pass"
        cookies = json.loads(payload["cookie"])
        assert cookies[0]["name"] == "ka_session"
    print("OK: воссоздание работает даже без снапшота — из карточки аккаунта")


def test_snapshot_not_wiped_by_repeat():
    """Повторное «Собрать и удалить» не должно отнимать куки."""
    with app.app_context():
        account = Account.query.filter_by(email="create@test.de").one()
        account_id = account.id
        # Профиль уже удалён, снапшот с куками есть.
        account.adspower_profile_id = None
        account.adspower_snapshot = json.dumps({
            "profile_id": "old1",
            "username": "create@test.de",
            "password": "acc-pass",
            "cookies": [{"name": "ka_session", "value": "1",
                         "domain": ".kleinanzeigen.de"}],
            "proxy": {"proxy_host": "1.2.3.4", "proxy_port": "1000"},
            "fingerprint": {"webrtc": "disabled"},
        })
        db.session.commit()

    with app.app_context():
        account = db.session.get(Account, account_id)
        snapshot = adspower_profiles.snapshot_and_delete(account)
        assert len(snapshot["cookies"]) == 1, snapshot["cookies"]
        assert snapshot["proxy"]["proxy_host"] == "1.2.3.4"
        assert snapshot["fingerprint"]["webrtc"] == "disabled"
        assert account.can_recreate_profile is True
    print("OK: повторное удаление сохраняет куки, прокси и отпечаток")


def test_replace_proxy():
    """Замена прокси: старая уходит из аккаунта, профиль обновляется на месте."""
    with app.app_context():
        Proxy.query.delete()
        db.session.commit()
        account = _add_account("swap@test.de")
        old = _add_proxy(host="9.9.9.9", user="old", password="oldpass")
        old.status = "busy"
        old.account_id = account.id
        account.adspower_profile_id = "keep1"
        account.adspower_snapshot = jsonlib.dumps(
            {"proxy": {"proxy_host": "9.9.9.9", "proxy_port": "1000"}},
            ensure_ascii=False,
        )
        new = _add_proxy(host="8.8.8.8", user="new", password="newpass")
        db.session.commit()
        account_id, old_id, new_id = account.id, old.id, new.id

    reset_state()
    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=fake_request
    ):
        account = db.session.get(Account, account_id)
        fresh, previous = adspower_profiles.replace_proxy(account)

        assert fresh.id == new_id, fresh.id
        assert fresh.status == "busy"
        assert fresh.account_id == account_id

        previous = db.session.get(Proxy, old_id)
        assert previous.account_id is None, "старая осталась привязана к аккаунту"
        assert previous.status == "dead", (
            f"заменённая прокси не должна возвращаться в пул: {previous.status}"
        )
        assert previous.status != "free"
        assert "заменена" in (previous.note or "")

        # Профиль обновлён на месте, а не пересоздан.
        assert len(STATE["updated"]) == 1, STATE["updated"]
        update = STATE["updated"][0]
        assert update["profile_id"] == "keep1"
        assert update["user_proxy_config"]["proxy_host"] == "8.8.8.8"
        assert not STATE["created"], "профиль не должен пересоздаваться"
        assert not STATE["deleted"]

        # Снапшот знает новую прокси, иначе «Воссоздать» вернёт старую.
        snapshot = account.adspower_snapshot_data or {}
        assert (snapshot.get("proxy") or {}).get("proxy_host") == "8.8.8.8"
    print("OK: прокси меняется, профиль обновляется на месте, снапшот не врёт")


def test_replace_proxy_without_free():
    """Нет свободных прокси — понятная ошибка, старая остаётся у аккаунта."""
    with app.app_context():
        Proxy.query.delete()
        db.session.commit()
        account = _add_account("nofree@test.de")
        old = _add_proxy(host="7.7.7.7")
        old.status = "busy"
        old.account_id = account.id
        db.session.commit()
        account_id, old_id = account.id, old.id

    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=fake_request
    ):
        account = db.session.get(Account, account_id)
        try:
            adspower_profiles.replace_proxy(account)
        except adspower_profiles.ProfileError as error:
            assert "Свободных прокси" in str(error), str(error)
        else:
            raise AssertionError("ожидали ошибку про пустой пул")

        assert account.proxy_record is not None
        assert account.proxy_record.id == old_id
    print("OK: пустой пул — понятная ошибка, аккаунт не остаётся без прокси")


def test_proxy_search_finds_by_account():
    """Поиск в пуле находит прокси по почте аккаунта.

    Все bpproxy делят один host:port, поэтому искать можно только так.
    """
    with app.app_context():
        Proxy.query.delete()
        db.session.commit()
        account = _add_account("ferdinandblum693@web.de")
        proxy = _add_proxy(host="residential-x.bpproxy.at", user="u",
                           password="p_session-AbCdEf_lifetime-30")
        proxy.status = "busy"
        proxy.account_id = account.id
        db.session.commit()
        admin_id = _admin().id

    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(admin_id)
        session["_fresh"] = True

    page = client.get("/proxies?q=ferdinandblum693")
    html = page.data.decode("utf-8", "replace")
    assert page.status_code == 200
    assert "ferdinandblum693@web.de" in html, "прокси не нашлась по почте"
    assert "AbCdEf" in html, "метка сессии не показана — строки неотличимы"
    print("OK: поиск по почте находит прокси, видна метка сессии")


def test_proxy_bulk_delete():
    """Галочками и весь пул: занятые не удаляются, чужие не трогаются."""
    from werkzeug.security import generate_password_hash

    with app.app_context():
        Proxy.query.delete()
        stranger = User(
            username="proxy_stranger", password_hash=generate_password_hash("p"),
            role="user", ads_enabled=True,
        )
        db.session.add(stranger)
        db.session.commit()

        account = _add_account("busy-owner@test.de")
        free1 = _add_proxy(host="1.1.1.1", port="1", user="f1", password="p1")
        free2 = _add_proxy(host="1.1.1.2", port="1", user="f2", password="p2")
        dead = _add_proxy(host="1.1.1.3", port="1", user="f3", password="p3")
        dead.status = "dead"
        busy = _add_proxy(host="1.1.1.4", port="1", user="f4", password="p4")
        busy.status = "busy"
        busy.account_id = account.id
        foreign = _add_proxy(host="1.1.1.5", port="1", user="f5", password="p5")
        foreign.owner_id = stranger.id
        db.session.commit()
        admin_id = _admin().id
        free1_id, free2_id, dead_id, busy_id, foreign_id = (
            free1.id, free2.id, dead.id, busy.id, foreign.id
        )

    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(admin_id)
        session["_fresh"] = True

    # Выбранные галочками.
    r = client.post("/proxies/delete", json={"ids": [free1_id]})
    assert r.status_code == 200 and r.get_json()["removed"] == 1

    # Занятая пропускается, чужая не удаляется даже если подставить id.
    r = client.post("/proxies/delete", json={"ids": [busy_id, foreign_id]})
    assert r.get_json()["removed"] == 0, r.get_json()

    # Весь пул: уходит всё, кроме занятой; чужая остаётся.
    r = client.post("/proxies/delete", json={"all": "1"})
    data = r.get_json()
    assert data["removed"] == 2, data          # free2 + dead
    assert data["skipped"] == 1, data          # busy
    with app.app_context():
        assert db.session.get(Proxy, free2_id) is None
        assert db.session.get(Proxy, dead_id) is None
        assert db.session.get(Proxy, busy_id) is not None
        assert db.session.get(Proxy, foreign_id) is not None

    # Пустой выбор — ошибка, а не «удалить всё».
    r = client.post("/proxies/delete", json={"ids": []})
    assert r.status_code == 400

    page = client.get("/proxies").data.decode("utf-8", "replace")
    assert 'id="proxy-all"' in page and 'onclick="deleteAll()"' in page
    print("OK: прокси удаляются галочками и целиком, занятые и чужие в безопасности")


def test_group_per_user_and_missing():
    """Группа у пользователя своя; если её нет — пытаемся создать."""
    with app.app_context():
        admin = _admin()
        admin_id = admin.id
        old_group = admin.adspower_group_name
        admin.adspower_group_name = "кляз"
        db.session.commit()
        try:
            with mock.patch.object(
                adspower, "group_id_by_name", return_value=None
            ) as lookup, mock.patch.object(
                adspower, "create_group", return_value=None
            ):
                assert adspower_profiles._group(admin_id) is None
                lookup.assert_called_once_with("кляз", admin_id)

            with mock.patch.object(
                adspower, "group_id_by_name", return_value="777"
            ) as lookup:
                assert adspower_profiles._group(admin_id) == "777"
                lookup.assert_called_once_with("кляз", admin_id)
        finally:
            admin = db.session.get(User, admin_id)
            admin.adspower_group_name = old_group
            db.session.commit()
    print("OK: группа берётся из настроек пользователя")


def test_group_created_when_missing():
    """Группы нет — создаём её, иначе AdsPower требует group_id."""
    with app.app_context():
        admin = _admin()
        admin_id = admin.id
        old_group = admin.adspower_group_name
        admin.adspower_group_name = "Общая"
        db.session.commit()

    reset_state()
    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=fake_request
    ), mock.patch.object(adspower, "group_id_by_name", return_value=None):
        assert adspower_profiles._group(admin_id) == "222"
        assert STATE["created_groups"] == ["Общая"]

    with app.app_context():
        admin = db.session.get(User, admin_id)
        admin.adspower_group_name = old_group
        db.session.commit()
    print("OK: удалённая группа автоматически создаётся в AdsPower")


def test_create_without_group_when_group_deleted():
    """Группу создать не удалось — профиль уходит без group_id."""
    with app.app_context():
        Proxy.query.delete()
        db.session.commit()
        admin = _admin()
        admin_id = admin.id
        admin.adspower_group_name = "кляз"
        account = _add_account("deletedgroup@test.de")
        _add_proxy(host="5.5.5.5", port="5555")
        db.session.commit()
        account_id = account.id

    reset_state()
    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=fake_request
    ), mock.patch.object(adspower, "group_id_by_name", return_value=None), \
            mock.patch.object(adspower, "create_group", return_value=None):
        profile_id = adspower_profiles.create_for_account(
            db.session.get(Account, account_id)
        )
        assert profile_id == "new1"
        payload = STATE["created"][0]
        assert "group_id" not in payload, (
            f"профиль уйдёт в удалённую группу: {payload.get('group_id')}"
        )

    with app.app_context():
        admin = db.session.get(User, admin_id)
        admin.adspower_group_name = None
        db.session.commit()
    print("OK: если группу не удалось создать — профиль без group_id")


def test_recreate_ignores_deleted_group():
    """Снапшот помнит удалённую группу — не передаём её в AdsPower."""
    with app.app_context():
        admin = _admin()
        account = Account(
            created_by=admin.id, reg_date=date(2026, 1, 1),
            email="oldgroup@example.com", email_password="p",
            account_password="acc-pass", status="online",
            adspower_snapshot=json.dumps({
                "username": "oldgroup@example.com",
                "password": "acc-pass",
                "group_id": "999",
                "cookies": [{"name": "ka_session", "value": "1",
                             "domain": ".kleinanzeigen.de"}],
                "proxy": {"proxy_host": "6.6.6.6", "proxy_port": "6666"},
                "fingerprint": {"webrtc": "disabled"},
            }),
        )
        db.session.add(account)
        db.session.flush()
        proxy = _add_proxy(host="6.6.6.6", port="6666")
        proxy.status = "busy"
        proxy.account_id = account.id
        db.session.commit()
        account_id = account.id

    old_group_name = app.config["ADSPOWER_GROUP_NAME"]
    app.config["ADSPOWER_GROUP_NAME"] = ""
    try:
        reset_state()
        with app.app_context(), mock.patch.object(
            adspower.requests, "request", side_effect=fake_request
        ):
            profile_id = adspower_profiles.recreate_for_account(
                db.session.get(Account, account_id)
            )
            assert profile_id == "new1"
            payload = STATE["created"][0]
            assert "group_id" not in payload, (
                f"воссоздание ушло в удалённую группу: {payload.get('group_id')}"
            )
    finally:
        app.config["ADSPOWER_GROUP_NAME"] = old_group_name
    print("OK: воссоздание не использует id удалённой группы")


def test_proxy_claim_is_atomic_and_http_only():
    """Одна прокси не может достаться двум аккаунтам, а рег-пул только HTTP."""
    with app.app_context():
        acc1 = _add_account("claim1@example.com")
        acc2 = _add_account("claim2@example.com")
        db.session.commit()

        socks = Proxy(
            owner_id=_admin().id, purpose="reg", proxy_type="socks5",
            host="socks.example", port="1080", status="free",
        )
        http = Proxy(
            owner_id=_admin().id, purpose="reg", proxy_type="http",
            host="http.example", port="1080", status="free",
        )
        db.session.add_all([socks, http])
        db.session.commit()

        chosen = proxies.take_free(
            acc1, validate=False, purpose="reg", http_only=True
        )
        assert chosen is not None and chosen.id == http.id
        assert chosen.status == "busy" and chosen.account_id == acc1.id

        # Повторно занять ту же строку нельзя — так ловится гонка
        # параллельных запросов на создание профиля.
        assert proxies.claim(chosen, acc2.id) is False

        # Второму аккаунту HTTP-прокси уже не осталось: SOCKS5 не берём.
        assert proxies.take_free(
            acc2, validate=False, purpose="reg", http_only=True
        ) is None

        second = Proxy(
            owner_id=_admin().id, purpose="reg", proxy_type="http",
            host="http2.example", port="1080", status="free",
        )
        db.session.add(second)
        db.session.commit()
        picked = proxies.take_free(
            acc2, validate=False, purpose="reg", http_only=True
        )
        assert picked is not None and picked.id == second.id
        assert picked.account_id == acc2.id
    print("OK: прокси занимается атомарно, SOCKS5 в регистрацию не берётся")


def test_all_routes_exist():
    """Все кнопки карточки должны иметь живой маршрут.

    Отсутствие декоратора у функции не ловится ни компилятором, ни тестами
    логики — кнопка просто отвечает 404.
    """
    rules = {rule.rule for rule in app.url_map.iter_rules()}
    expected = [
        "/account/<int:acc_id>/adspower/info",
        "/account/<int:acc_id>/adspower/create",
        "/account/<int:acc_id>/adspower/recreate",
        "/account/<int:acc_id>/adspower/pull",
        "/account/<int:acc_id>/adspower/snapshot-delete",
        "/account/<int:acc_id>/adspower/cookies-from-snapshot",
        "/account/<int:acc_id>/adspower/proxy-replace",
        "/accounts/bulk/adspower",
        "/proxies",
        "/adspower/sync",
        "/adspower/migrate",
        "/mail",
        "/account/<int:acc_id>/mail/check",
        "/mail/test-notify",
    ]
    missing = [path for path in expected if path not in rules]
    assert not missing, f"нет маршрутов: {missing}"
    print("OK: все маршруты кнопок на месте (404 не будет)")


def test_new_profile_takes_updated_ads_pool_over_old_reg_proxy():
    """Old attached reg proxy must be replaced by fresh HTTP proxy from ads pool."""
    with app.app_context():
        Proxy.query.delete()
        db.session.commit()
        account = _add_account("poolfresh@test.de")
        old = Proxy(
            owner_id=_admin().id, purpose="reg", proxy_type="http",
            host="portal-ru.anyip.io", port="1080",
            username="old-user", password="old-pass",
            status="busy", account_id=account.id,
        )
        fresh = Proxy(
            owner_id=_admin().id, purpose="ads", proxy_type="http",
            host="residential-x.bpproxy.at", port="1000",
            username="new-user", password="new-pass", status="free",
        )
        db.session.add_all([old, fresh])
        db.session.commit()
        account_id, old_id, fresh_id = account.id, old.id, fresh.id

    reset_state()
    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=fake_request
    ):
        account = db.session.get(Account, account_id)
        profile_id = adspower_profiles.create_for_account(
            account, keep_current_proxy=True
        )
        assert profile_id == "new1"
        payload = STATE["created"][0]
        assert payload["user_proxy_config"]["proxy_host"] == "residential-x.bpproxy.at"
        assert payload["user_proxy_config"]["proxy_user"] == "new-user"
        account = db.session.get(Account, account_id)
        assert account.proxy_record.id == fresh_id
        assert account.proxy_record.status == "busy"
        old = db.session.get(Proxy, old_id)
        assert old.status == "dead" and old.account_id is None
        assert "заменена" in (old.note or "")
    print("OK: fresh HTTP proxy from updated ads pool wins over old attached reg proxy")


def test_new_profile_keeps_old_proxy_when_pools_empty():
    """If no free pool proxies exist, attached HTTP reg proxy is kept as fallback."""
    with app.app_context():
        Proxy.query.delete()
        db.session.commit()
        account = _add_account("poolfallback@test.de")
        old = Proxy(
            owner_id=_admin().id, purpose="reg", proxy_type="http",
            host="portal-ru.anyip.io", port="1080",
            username="old-user", password="old-pass",
            status="busy", account_id=account.id,
        )
        db.session.add(old)
        db.session.commit()
        account_id, old_id = account.id, old.id

    reset_state()
    with app.app_context(), mock.patch.object(
        adspower.requests, "request", side_effect=fake_request
    ):
        account = db.session.get(Account, account_id)
        profile_id = adspower_profiles.create_for_account(account)
        assert profile_id == "new1"
        payload = STATE["created"][0]
        assert payload["user_proxy_config"]["proxy_host"] == "portal-ru.anyip.io"
        account = db.session.get(Account, account_id)
        assert account.proxy_record.id == old_id
        assert account.proxy_record.status == "busy"
    print("OK: old attached proxy is kept when the pool has no free proxies")


if __name__ == "__main__":
    try:
        test_proxy_parsing()
        test_proxy_import_dedup()
        test_proxy_type_import_and_change()
        test_proxy_claim_is_atomic_and_http_only()
        test_create_profile()
        test_new_profile_takes_updated_ads_pool_over_old_reg_proxy()
        test_new_profile_keeps_old_proxy_when_pools_empty()
        test_create_requires_proxy()
        test_create_refuses_duplicate()
        test_snapshot_and_delete()
        test_recreate()
        test_ticket_removes_profile()
        test_ticket_keeps_profile_without_flag()
        test_proxy_released_on_sale()
        test_sync_links_and_proxies()
        test_edit_does_not_wipe_cookies()
        test_recreate_without_snapshot()
        test_snapshot_not_wiped_by_repeat()
        test_replace_proxy()
        test_replace_proxy_without_free()
        test_proxy_search_finds_by_account()
        test_proxy_bulk_delete()
        test_group_per_user_and_missing()
        test_group_created_when_missing()
        test_create_without_group_when_group_deleted()
        test_recreate_ignores_deleted_group()
        test_all_routes_exist()
        test_pages_render()
        print("Все тесты профилей AdsPower прошли")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)