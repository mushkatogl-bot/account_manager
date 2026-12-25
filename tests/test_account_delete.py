"""Удаление аккаунта из модалки не падает из-за прокси и дочерних таблиц."""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"account_delete_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import date, datetime, timedelta  # noqa: E402

from werkzeug.security import generate_password_hash  # noqa: E402

from app import create_app, db  # noqa: E402
from app.models import (Account, AccountEmailCharge, MailMessage, Proxy,  # noqa: E402
                        StatusHistory, User)

app = create_app()
app.testing = True


def run():
    with app.app_context():
        admin = User(
            username="admin_del", password_hash=generate_password_hash("pass"),
            role="admin", ads_enabled=True, paypal_enabled=False,
            must_change_password=False, can_view_others=True, can_edit_others=True,
        )
        db.session.add(admin)
        db.session.flush()
        account = Account(
            created_by=admin.id, reg_date=date(2026, 12, 25),
            email="delete-me@test.de", email_password="p", account_password="p",
            nick="del", status="online",
            email_charge=AccountEmailCharge(amount=0.50),
        )
        db.session.add(account)
        db.session.flush()
        busy = Proxy(host="h1", port="1080", account_id=account.id,
                     status="busy", purpose="reg", owner_id=admin.id,
                     assigned_at=datetime.utcnow())
        dead = Proxy(host="h2", port="1080", account_id=account.id,
                     status="dead", purpose="reg", owner_id=admin.id)
        db.session.add_all([busy, dead])
        db.session.add(StatusHistory(account_id=account.id, old_status="online",
                                     new_status="online", changed_by=admin.id))
        db.session.add(MailMessage(account_id=account.id, uid=42,
                                   subject="test", kind="other"))
        db.session.commit()
        account_id, busy_id, dead_id, admin_id = account.id, busy.id, dead.id, admin.id

    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(admin_id)
        session["_fresh"] = True
    response = client.post(f"/account/{account_id}/delete")
    assert response.status_code in (302, 303), response.status_code

    with app.app_context():
        assert db.session.get(Account, account_id) is None
        busy = db.session.get(Proxy, busy_id)
        dead = db.session.get(Proxy, dead_id)
        assert busy is not None and busy.account_id is None and busy.status == "free", (
            busy.account_id, busy.status)
        assert dead is not None and dead.account_id is None and dead.status == "dead", (
            dead.account_id, dead.status)
        assert StatusHistory.query.filter_by(account_id=account_id).count() == 0
        assert MailMessage.query.filter_by(account_id=account_id).count() == 0
        assert AccountEmailCharge.query.filter_by(account_id=account_id).count() == 0

    print("OK: аккаунт с прокси и дочерними записями удаляется без 500")


if __name__ == "__main__":
    try:
        run()
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
