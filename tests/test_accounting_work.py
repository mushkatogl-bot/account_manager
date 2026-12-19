"""Бухгалтерия WORK: доход считается по внесённым платежам и их датам."""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"accounting_work_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import date, datetime  # noqa: E402

from werkzeug.security import generate_password_hash  # noqa: E402

from app import accounting, create_app, db  # noqa: E402
from app.models import Account, User, WorkIncome  # noqa: E402

app = create_app()
app.testing = True

with app.app_context():
    user = User(username="acc_worker", password_hash=generate_password_hash("p"),
                role="admin", ads_enabled=True, must_change_password=False)
    db.session.add(user)
    db.session.commit()
    UID = user.id

    account = Account(
        created_by=UID, reg_date=date(2026, 10, 1), email="work@test.de",
        email_password="m", account_password="a", status="TOP online",
        is_work=True, work_started_at=datetime(2026, 11, 13, 10, 0),
        earned_amount=100,          # устаревшее поле — не должно влиять
        cost_amount=0,
    )
    db.session.add(account)
    db.session.commit()
    ACC_ID = account.id
    db.session.add_all([
        WorkIncome(account_id=ACC_ID, amount=50, date=date(2026, 10, 10)),
        WorkIncome(account_id=ACC_ID, amount=30, date=date(2026, 11, 15)),
        WorkIncome(account_id=ACC_ID, amount=75, date=date(2026, 12, 19)),
        WorkIncome(account_id=ACC_ID, amount=25, date=date(2026, 12, 20)),
    ])
    db.session.commit()


def test_income_by_payment_date():
    with app.app_context():
        account = db.session.get(Account, ACC_ID)
        oct_ = accounting.calculate_month_work([account], 2026, 10)
        nov = accounting.calculate_month_work([account], 2026, 11)
        dec = accounting.calculate_month_work([account], 2026, 12)

    assert oct_["income"] == 50, oct_
    assert nov["income"] == 30, nov
    assert dec["income"] == 100, dec
    # Декабрь: платёж есть → аккаунт считается работавшим, хоть WORK начат в ноябре.
    assert dec["count"] == 1, dec
    print("OK: доход WORK попадает в месяц даты платежа")


def test_work_months_include_payment_months():
    with app.app_context():
        account = db.session.get(Account, ACC_ID)
        months = accounting.calculate_work_months([account], accounting.now_msk())
    by_key = {(m["year"], m["month"]): m for m in months}
    assert (2026, 12) in by_key, by_key.keys()
    assert by_key[(2026, 12)]["income"] == 100
    print("OK: месяцы с платежами попадают в разбивку")


def test_accounting_page_totals():
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(UID)
        session["_fresh"] = True
    response = client.get("/accounting?month=2026-12")
    assert response.status_code == 200
    html = response.data.decode("utf-8", "replace")
    assert "180.00" in html, "общий доход WORK должен быть 180 (50+30+75+25)"
    assert "100.00" in html, "доход за декабрь должен быть 100"
    print("OK: на странице бухгалтерии верные суммы")


if __name__ == "__main__":
    try:
        test_income_by_payment_date()
        test_work_months_include_payment_months()
        test_accounting_page_totals()
        print("Все тесты бухгалтерии WORK прошли")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
