"""Профиль удалили руками в AdsPower: «забыть» и сверка записей."""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"ads_forget_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import date  # noqa: E402
from unittest import mock  # noqa: E402

from werkzeug.security import generate_password_hash  # noqa: E402

from app import adspower, adspower_profiles, create_app, db  # noqa: E402
from app.models import Account, Log, User  # noqa: E402

app = create_app()
app.testing = True
app.config["ADSPOWER_API_URL"] = "http://ads.test:50325"
app.config["ADSPOWER_API_KEY"] = "key"
app.config["ADSPOWER_COOKIE_DOMAIN"] = "kleinanzeigen.de"

PROFILES = [
    {"profile_id": "alive", "name": "still@test.de"},
    {"profile_id": "brandnew", "name": "relink@test.de"},
]

with app.app_context():
    admin = User(username="forget_admin", password_hash=generate_password_hash("p"),
                 role="admin", ads_enabled=True, must_change_password=False)
    db.session.add(admin)
    db.session.commit()
    ADMIN_ID = admin.id

    def add(email, profile_id):
        account = Account(
            created_by=ADMIN_ID, reg_date=date(2026, 1, 1), email=email,
            email_password="m", account_password="a", status="TOP online",
            cookies_text="[]", adspower_profile_id=profile_id, is_on_pc=True,
            adspower_created_at=None,
        )
        db.session.add(account)
        db.session.commit()
        return account.id

    DEAD = add("gone@test.de", "deadid")
    RELINK = add("relink@test.de", "oldid")
    ALIVE = add("still@test.de", "alive")


def _login(client):
    with client.session_transaction() as session:
        session["_user_id"] = str(ADMIN_ID)
        session["_fresh"] = True


def test_forget_clears_record():
    with app.app_context():
        account = db.session.get(Account, DEAD)
        old = adspower_profiles.forget_profile(account)
        assert old == "deadid"
        account = db.session.get(Account, DEAD)
        assert account.adspower_profile_id is None
        assert account.is_on_pc is False
        assert account.adspower_deleted_at is not None
        assert account.can_recreate_profile is True
        assert account.cookies_text == "[]", "куки не должны теряться"
        log = db.session.scalars(
            db.select(Log).where(Log.action == "adspower_profile_forgotten")
        ).first()
        assert log and "deadid" in (log.details or "")
    print("OK: «забыть» снимает запись, куки остаются, можно создавать заново")


def test_reconcile_relinks_and_forgets():
    with app.app_context():
        # «Забыть» в предыдущем тесте сняло запись — возвращаем мёртвый id.
        db.session.get(Account, DEAD).adspower_profile_id = "deadid"
        db.session.commit()

    with app.app_context(), mock.patch.object(
        adspower, "list_profiles", return_value=PROFILES
    ):
        relinked, forgotten, checked = adspower_profiles.reconcile_profiles(ADMIN_ID)

    assert checked == 3
    assert forgotten == 1
    assert relinked == 1

    with app.app_context():
        assert db.session.get(Account, DEAD).adspower_profile_id is None
        assert db.session.get(Account, RELINK).adspower_profile_id == "brandnew"
        assert db.session.get(Account, ALIVE).adspower_profile_id == "alive"
        assert db.session.get(Account, RELINK).is_on_pc is True
    print("OK: сверка отвязывает удалённые и привязывает новые id")


def test_reconcile_keeps_records_when_ads_offline():
    with app.app_context():
        db.session.get(Account, DEAD).adspower_profile_id = "deadid"
        db.session.commit()

    with app.app_context(), mock.patch.object(
        adspower, "list_profiles", side_effect=adspower.AdsPowerError("offline")
    ):
        relinked, forgotten, checked = adspower_profiles.reconcile_profiles(ADMIN_ID)

    assert (relinked, forgotten, checked) == (0, 0, 0)
    with app.app_context():
        assert db.session.get(Account, DEAD).adspower_profile_id == "deadid", (
            "без AdsPower записи не должны теряться"
        )
    print("OK: при недоступном AdsPower свёрка ничего не ломает")


def test_routes_and_ui():
    client = app.test_client()
    _login(client)

    r = client.post(f"/account/{DEAD}/adspower/forget")
    assert r.status_code == 200 and r.get_json()["ok"] is True
    with app.app_context():
        assert db.session.get(Account, DEAD).adspower_profile_id is None

    r = client.post("/adspower/reconcile")
    assert r.status_code == 200 and r.get_json()["ok"] is True

    # Карточка сообщает, что профиля в Ads нет.
    with app.app_context():
        db.session.get(Account, RELINK).adspower_profile_id = "oldid"
        db.session.commit()
    with mock.patch.object(adspower, "profile_by_id", return_value=None):
        info = client.get(f"/account/{RELINK}/adspower/info").get_json()
    assert info["profile_missing"] is True

    with mock.patch.object(
        adspower, "profile_by_id",
        return_value={"profile_id": "alive", "name": "still@test.de"},
    ):
        info = client.get(f"/account/{ALIVE}/adspower/info").get_json()
    assert info["profile_missing"] is False

    page = client.get("/adspower/migrate").data.decode("utf-8", "replace")
    assert "reconcileAds()" in page and "forgetProfile(" in page
    print("OK: кнопки и маршруты на месте")


if __name__ == "__main__":
    try:
        test_forget_clears_record()
        test_reconcile_relinks_and_forgets()
        test_reconcile_keeps_records_when_ads_offline()
        test_routes_and_ui()
        print("Все тесты forget/reconcile прошли")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
