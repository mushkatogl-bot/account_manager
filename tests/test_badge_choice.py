"""Тесты плашек: TOP — отдельная галка, надёжность — один из трёх уровней.

Как на Kleinanzeigen и как на нарисованных владельцем фонах:
  * «TOP Zufriedenheit» живёт своей жизнью (Account.is_top);
  * надёжность — одиночный выбор: базовая «Zuverlässig» (в базе — оба флага
    сняты, ставится автоматически) / «Sehr» / «Besonders»;
  * sehr и besonders mutually exclusive, выбор одного снимает другой;
  * статус «TOP online» всегда даёт включённую галку TOP;
  * старый POST с чекбоксами very/especially (закэшированные страницы)
    схлопывается в один уровень — берётся сильнейший;
  * фон карточки выбирается по (is_top, надёжность).
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Своя база: иначе повторный запуск видит аккаунты предыдущего прогона.
DB_PATH = os.path.join(tempfile.gettempdir(), f"badge_choice_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import date  # noqa: E402

from app import create_app, db  # noqa: E402
from app.models import Account, ReliabilityBadge, User  # noqa: E402
from app.routes import (RELIABILITY_BASE, RELIABILITY_BESONDERS, RELIABILITY_SEHR,  # noqa: E402
                        _reliability_choice)
from app.shopcard import background_for, data_from_account  # noqa: E402

app = create_app()
app.testing = True

base = {"reg_date": "2026-10-01", "email": "t@x.test", "email_password": "p",
        "account_password": "p", "status": "TOP online"}

with app.app_context():
    uid = User.query.filter_by(username="admin").one().id

    def make(email, status, **extra):
        a = Account(created_by=uid, reg_date=date(2026, 10, 1), email=email, email_password="p",
                    account_password="p", nick=email.split("@")[0], status=status, **extra)
        db.session.add(a)
        db.session.commit()
        return a.id

    c = app.test_client()
    with c.session_transaction() as s:
        s["_user_id"] = str(uid)

    def edit(acc_id, **form):
        data = dict(base)
        data.update(form)
        return c.post(f"/account/{acc_id}/edit", data=data, follow_redirects=True)

    def choice(acc_id):
        with app.app_context():
            return _reliability_choice(db.session.get(Account, acc_id))

    def fields(acc_id):
        with app.app_context():
            a = db.session.get(Account, acc_id)
            b = a.reliability_badge
            return (bool(a.is_top), bool(b and b.very_reliable), bool(b and b.especially_reliable))

    # ---------- 1. TOP и надёжность сосуществуют ----------
    acc = make("a1@x.test", "TOP online", is_top=True)
    assert fields(acc) == (True, False, False)
    assert choice(acc) == RELIABILITY_BASE
    edit(acc, status="TOP online", is_top="on", reliability=RELIABILITY_SEHR)
    assert fields(acc) == (True, True, False), fields(acc)
    print("OK: TOP остаётся включённым при выборе sehr")

    # ---------- 2. besonders снимает sehr, TOP не трогает ----------
    edit(acc, status="TOP online", is_top="on", reliability=RELIABILITY_BESONDERS)
    assert fields(acc) == (True, False, True), fields(acc)
    assert choice(acc) == RELIABILITY_BESONDERS
    print("OK: besonders вытесняет sehr, TOP не при чём")

    # ---------- 3. базовый уровень = оба флага сняты ----------
    edit(acc, status="TOP online", is_top="on", reliability=RELIABILITY_BASE)
    assert fields(acc) == (True, False, False), fields(acc)
    assert choice(acc) == RELIABILITY_BASE
    print("OK: базовая «Zuverlässig» — без флагов надёжности в базе")

    # ---------- 4. TOP online без галки TOP -> галка ставится сама ----------
    edit(acc, status="TOP online", reliability=RELIABILITY_BASE)   # is_top не передан
    assert fields(acc)[0] is True, fields(acc)
    print("OK: статус TOP online автоматически включает TOP-плашку")

    # ---------- 5. не-TOP статус галку не навязывает и не снимает сам ----------
    edit(acc, status="online", is_top="on", reliability=RELIABILITY_SEHR)
    assert fields(acc) == (True, True, False), fields(acc)
    edit(acc, status="online", reliability=RELIABILITY_SEHR)       # is_top не передан
    assert fields(acc)[0] is False, fields(acc)
    print("OK: вне TOP online галка TOP зависит только от формы")

    # ---------- 6. legacy POST с двумя чекбоксами -> сильнейший ----------
    acc2 = make("a2@x.test", "TOP online")
    edit(acc2, status="TOP online", is_top="on", very_reliable="on", especially_reliable="on")
    assert fields(acc2) == (True, False, True), fields(acc2)
    print("OK: старый POST с обоими чекбоксами -> besonders, а не оба")

    edit(acc2, status="TOP online", is_top="on", very_reliable="on")
    assert fields(acc2) == (True, True, False), fields(acc2)
    print("OK: старый POST с very -> sehr")

    # ---------- 7. добавление аккаунта ----------
    c.post("/account/add", data={"reg_date": "2026-10-02", "email": "a3@x.test",
                                 "email_password": "p", "account_password": "p",
                                 "status": "online", "is_top": "on",
                                 "reliability": RELIABILITY_SEHR, "cost_amount": "1"},
           follow_redirects=True)
    with app.app_context():
        a3 = Account.query.filter_by(email="a3@x.test").one()
        assert a3.is_top and a3.reliability_badge.very_reliable
    print("OK: добавление с TOP + sehr")

    c.post("/account/add", data={"reg_date": "2026-10-02", "email": "a4@x.test",
                                 "email_password": "p", "account_password": "p",
                                 "status": "TOP online", "cost_amount": "1"},
           follow_redirects=True)
    with app.app_context():
        a4 = Account.query.filter_by(email="a4@x.test").one()
        assert a4.is_top is True, "TOP online без галки всё равно ТОП"
    print("OK: добавление TOP online без галки -> TOP ставится")

    # ---------- 8. JSON модалки ----------
    r = c.get(f"/account/{acc2}/json")
    payload = r.get_json()
    assert payload["reliability"] == RELIABILITY_SEHR, payload.get("reliability")
    assert payload["is_top"] is True
    assert "very_reliable" in payload and "especially_reliable" in payload  # обратная совместимость
    print("OK: /json отдаёт reliability + is_top")

    # ---------- 9. quick-status держит инвариант TOP ----------
    acc3 = make("a5@x.test", "online")
    c.get("/?tab=working")
    with c.session_transaction() as s:
        tok = {"X-Status-CSRF": s["account_status_csrf"]}
    assert c.post(f"/account/{acc3}/status", data={"status": "TOP online"}, headers=tok).status_code == 204
    assert fields(acc3)[0] is True
    print("OK: quick-status в TOP online включает TOP-плашку")

    # надёжность quick-status не меняет
    before = fields(acc3)
    assert c.post(f"/account/{acc3}/status", data={"status": "Gesperrt"}, headers=tok).status_code == 204
    assert fields(acc3) == before
    print("OK: смена статуса не трогает плашки")

    # ---------- 10. фон карточки ----------
    cases = {
        "plain": (False, False, False),
        "top_base": (True, False, False),
        "top_sehr": (True, True, False),
        "top_besonders": (True, False, True),
    }
    for expected_key, (is_top, very, esp) in cases.items():
        with app.app_context():
            a = Account(created_by=uid, reg_date=date(2026, 10, 1), email=f"{expected_key}@x.test",
                        email_password="p", account_password="p", nick=expected_key,
                        status="TOP online" if is_top else "online", sold_price=20,
                        cookies_text="ck", for_sale=True, is_top=is_top)
            db.session.add(a)
            db.session.flush()
            if very or esp:
                db.session.add(ReliabilityBadge(account_id=a.id, very_reliable=very,
                                                especially_reliable=esp))
            db.session.commit()
            assert background_for(a) == expected_key, (expected_key, background_for(a))
            data = data_from_account(a)
            assert data.background == expected_key
            # маска ника: первые 3 буквы + звёздочки
            assert data.name.startswith(expected_key[:3]) and data.name.endswith("***"), data.name
    print("OK: фон выбирается по (TOP, надёжность), ник замаскирован")

    # ---------- 11. без TOP бейджей на карточке нет ----------
    with app.app_context():
        a = db.session.query(Account).filter_by(email="plain@x.test").one()
        assert data_from_account(a).badges == []
        t = db.session.query(Account).filter_by(email="top_sehr@x.test").one()
        assert data_from_account(t).badges == ["TOP Zufriedenheit", "Sehr zuverlässig"]
    print("OK: бейджи заглушки соответствуют фону")

print("\nPASS: TOP — отдельная галка, надёжность — один из трёх, инвариант TOP online")
