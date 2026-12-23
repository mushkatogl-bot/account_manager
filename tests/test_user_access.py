"""Доступ пользователя без Ads и смена своего пароля."""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"user_access_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

import re  # noqa: E402
from datetime import date  # noqa: E402

from werkzeug.security import generate_password_hash  # noqa: E402

from app import create_app, db  # noqa: E402
from app.models import Account, ActiveFromRegistration, User  # noqa: E402

app = create_app()
app.testing = True


def _login(client, user_id):
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True


def test_ads_disabled_blocks_ads_routes():
    with app.app_context():
        user = User(
            username="krik_test", password_hash=generate_password_hash("temp"),
            role="user", ads_enabled=0, must_change_password=False,
        )
        db.session.add(user)
        db.session.commit()
        uid = user.id

    client = app.test_client()
    _login(client, uid)

    # Важно: 0 из базы не должен считаться «включено».
    assert client.get("/proxies").status_code == 403, "прокси должны быть закрыты"

    with app.app_context():
        from app import adspower
        user = db.session.get(User, uid)
        assert user.ads_available is False, "0 из базы приняли за «включено»"
        assert adspower.configured(uid) is False, "Ads всё ещё настроен"

    r = client.get("/account/1/adspower/info")
    assert r.status_code == 403, r.status_code
    assert (r.get_json() or {}).get("ads_disabled") is True

    r = client.post("/account/1/adspower/create")
    assert r.status_code == 403, r.status_code

    # Обычные разделы работают.
    assert client.get("/").status_code == 200
    assert client.get("/mail").status_code == 200
    print("OK: без Ads закрыты прокси и все кнопки Ads, сайт и почта работают")


def test_ads_enabled_allows_routes():
    with app.app_context():
        user = User(
            username="with_ads", password_hash=generate_password_hash("temp"),
            role="user", ads_enabled=True, must_change_password=False,
        )
        db.session.add(user)
        db.session.commit()
        uid = user.id

    client = app.test_client()
    _login(client, uid)
    assert client.get("/proxies").status_code == 200, "прокси должны открываться"
    print("OK: с Ads прокси открываются")


def test_stats_exclude_active_from_registration():
    """«Разблокированы» не считает аккаунты с галкой «Льёт с реги».

    Такие аккаунты выводятся отдельным списком под статистикой.
    """
    with app.app_context():
        admin = User(
            username="stats_admin", password_hash=generate_password_hash("temp"),
            role="admin", ads_enabled=True, must_change_password=False,
        )
        db.session.add(admin)
        db.session.commit()
        uid = admin.id

        def acc(email, **kw):
            row = Account(
                created_by=uid, reg_date=date(2026, 12, 21), email=email,
                email_password="mail", account_password="acc", **kw,
            )
            db.session.add(row)
            return row

        acc("rescued@test", status="online OK")
        acc("afr-working@test", status="online OK",
            active_from_registration=ActiveFromRegistration())
        acc("afr-sold@test", status="Gesperrt", sold=True,
            active_from_registration=ActiveFromRegistration())
        acc("blocked@test", status="ALL gesperrt")
        db.session.commit()

    client = app.test_client()
    _login(client, uid)
    html = client.get("/").data.decode("utf-8", "replace")

    rescued = re.search(r"Разблокированы</small><strong>(\d+)</strong>", html)
    afr = re.search(r"Льёт с реги</small><strong>(\d+)</strong>", html)
    assert rescued and rescued.group(1) == "1", rescued.group(1) if rescued else None
    assert afr and afr.group(1) == "2", afr.group(1) if afr else None
    panel = html.split("am-afr-panel", 1)[1].split("</section>", 1)[0]
    assert "afr-working@test" in panel and "afr-sold@test" in panel
    assert "rescued@test" not in panel and "blocked@test" not in panel
    print("OK: «Льёт с реги» убран из «Разблокированы» и показан отдельным списком")


def test_forced_password_change():
    with app.app_context():
        user = User(
            username="newbie", password_hash=generate_password_hash("temp"),
            role="user", ads_enabled=False, must_change_password=True,
        )
        db.session.add(user)
        db.session.commit()
        uid = user.id

    client = app.test_client()
    _login(client, uid)

    # Любая страница уводит на смену пароля.
    r = client.get("/", follow_redirects=False)
    assert r.status_code in (301, 302), r.status_code
    assert "/profile/password" in r.headers["Location"], r.headers["Location"]

    # Страница смены пароля доступна.
    page = client.get("/profile/password")
    assert page.status_code == 200
    assert "Задайте свой пароль" in page.data.decode("utf-8", "replace")

    # Короткий пароль не принимается.
    bad = client.post("/profile/password", data={
        "new_password": "123", "repeat_password": "123",
    }, follow_redirects=True)
    with app.app_context():
        assert db.session.get(User, uid).must_change_password is True

    # Нормальный пароль принимается и снимает принудиловку.
    ok = client.post("/profile/password", data={
        "new_password": "MoyParol123", "repeat_password": "MoyParol123",
    }, follow_redirects=False)
    assert ok.status_code in (301, 302)
    with app.app_context():
        user = db.session.get(User, uid)
        assert user.must_change_password is False

    # Теперь пускает на главную.
    assert client.get("/").status_code == 200
    print("OK: принудительная смена пароля работает и снимается")


def test_self_password_change_checks_current():
    with app.app_context():
        user = User(
            username="regular", password_hash=generate_password_hash("oldpass1"),
            role="user", ads_enabled=True, must_change_password=False,
        )
        db.session.add(user)
        db.session.commit()
        uid = user.id

    client = app.test_client()
    _login(client, uid)

    client.post("/profile/password", data={
        "current_password": "wrong", "new_password": "newpass1",
        "repeat_password": "newpass1",
    }, follow_redirects=True)
    with app.app_context():
        user = db.session.get(User, uid)
        from werkzeug.security import check_password_hash
        assert check_password_hash(user.password_hash, "oldpass1"), "пароль сменился без проверки"

    client.post("/profile/password", data={
        "current_password": "oldpass1", "new_password": "newpass1",
        "repeat_password": "newpass1",
    }, follow_redirects=False)
    with app.app_context():
        user = db.session.get(User, uid)
        from werkzeug.security import check_password_hash
        assert check_password_hash(user.password_hash, "newpass1")
    print("OK: обычная смена пароля требует верный текущий")


if __name__ == "__main__":
    try:
        test_ads_disabled_blocks_ads_routes()
        test_ads_enabled_allows_routes()
        test_stats_exclude_active_from_registration()
        test_forced_password_change()
        test_self_password_change_checks_current()
        print("Все тесты доступа прошли")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
