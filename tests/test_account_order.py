"""Порядок на главной: дата регистрации, а при равной — кто добавлен позже."""
from __future__ import annotations

import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"account_order_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import date, datetime  # noqa: E402

from werkzeug.security import generate_password_hash  # noqa: E402

from app import create_app, db  # noqa: E402
from app.models import Account, User  # noqa: E402

app = create_app()
app.testing = True

with app.app_context():
    admin = User(username="order_admin", password_hash=generate_password_hash("p"),
                 role="admin", ads_enabled=True, must_change_password=False)
    db.session.add(admin)
    db.session.commit()
    ADMIN_ID = admin.id

    def add(email, reg, created):
        account = Account(
            created_by=ADMIN_ID, reg_date=reg, email=email,
            email_password="m", account_password="a", status="TOP online",
            created_at=created,
        )
        db.session.add(account)
        db.session.commit()
        return account.id

    FIRST = add("first@test.de", date(2026, 1, 1), datetime(2026, 1, 1, 10, 0))
    SECOND = add("second@test.de", date(2026, 1, 1), datetime(2026, 1, 1, 12, 0))
    NEWER_REG = add("newer@test.de", date(2026, 1, 5), datetime(2026, 1, 1, 9, 0))

client = app.test_client()
with client.session_transaction() as session:
    session["_user_id"] = str(ADMIN_ID)
    session["_fresh"] = True

html = client.get("/?tab=working").data.decode("utf-8", "replace")
ids = list(dict.fromkeys(
    int(value) for value in re.findall(r'data-acc-id="(\d+)"', html)
))

assert ids == [NEWER_REG, SECOND, FIRST], ids
print("OK: при равной дате реги сверху тот, кого добавили последним")
