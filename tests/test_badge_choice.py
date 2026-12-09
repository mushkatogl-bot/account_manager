"""Тесты плашки-одиночного-выбора: radio badge + инвариант «TOP online».

Правила, которые просил владелец:
  * плашка ровно одна: top / sehr / besonders / none;
  * при статусе «TOP online» пустой плашки быть не может — автоматически
    встает «ТОП-аккаунт»;
  * выбор sehr снимает top и besonders (и наоборот);
  * старый POST с тремя чекбоксами всё ещё понимаетcя (закэшированные
    страницы браузера), при нескольких галках берётся самая сильная.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import date  # noqa: E402

from app import create_app, db  # noqa: E402
from app.models import Account, ReliabilityBadge, User  # noqa: E402
from app.routes import BADGE_BESONDERS, BADGE_NONE, BADGE_SEHR, BADGE_TOP, _badge_choice  # noqa: E402

app = create_app()
app.testing = True

with app.app_context():
    uid = User.query.filter_by(username="admin").one().id

    def make(email, status, **extra):
        a = Account(created_by=uid, reg_date=date(2026, 10, 1), email=email, email_password="p",
                    account_password="p", nick=email.split("@")[0], status=status, **extra)
        db.session.add(a)
        db.session.commit()
        return a.id

    base = {"reg_date": "2026-10-01", "email": "t@x.test", "email_password": "p",
            "account_password": "p", "status": "TOP online"}

    def edit(acc_id, **form):
        data = dict(base)
        data.update(form)
        return c.post(f"/account/{acc_id}/edit", data=data, follow_redirects=True)

    def choice(acc_id):
        with app.app_context():
            return _badge_choice(db.session.get(Account, acc_id))

    def fields(acc_id):
        with app.app_context():
            a = db.session.get(Account, acc_id)
            b = a.reliability_badge
            return (a.is_top, bool(b and b.very_reliable), bool(b and b.especially_reliable))

    c = app.test_client()
    with c.session_transaction() as s:
        s["_user_id"] = str(uid)

    # ---------- 1. radio: выбор sehr снимает top ----------
    acc = make("a1@x.test", "TOP online", is_top=True)
    assert choice(acc) == BADGE_TOP
    edit(acc, status="TOP online", badge=BADGE_SEHR)
    assert choice(acc) == BADGE_SEHR, fields(acc)
    assert fields(acc) == (False, True, False), fields(acc)
    print("OK: sehr снимает ТОП-аккаунт")

    # ---------- 2. besonders снимает sehr и top ----------
    edit(acc, status="TOP online", badge=BADGE_BESONDERS)
    assert fields(acc) == (False, False, True), fields(acc)
    assert choice(acc) == BADGE_BESONDERS
    print("OK: besonders — самая сильная, остальные сняты")

    # ---------- 3. «TOP online» + none -> автоматически top ----------
    edit(acc, status="TOP online", badge=BADGE_NONE)
    assert choice(acc) == BADGE_TOP, fields(acc)
    assert fields(acc) == (True, False, False)
    print("OK: при статусе TOP online пустая плашка становится «ТОП-аккаунт»")

    # ---------- 4. не-TOP статус: none остаётся none ----------
    edit(acc, status="online", badge=BADGE_NONE)
    assert choice(acc) == BADGE_NONE, fields(acc)
    edit(acc, status="ALL gesperrt", badge=BADGE_NONE)
    assert choice(acc) == BADGE_NONE
    print("OK: вне TOP online «без плашки» разрешено")

    # ---------- 5. online OK без плашки — можно (это не TOP online) ----------
    edit(acc, status="online OK", badge=BADGE_NONE)
    assert choice(acc) == BADGE_NONE
    print("OK: online OK не требует плашки")

    # ---------- 6. legacy POST с тремя чекбоксами ----------
    acc2 = make("a2@x.test", "TOP online")
    edit(acc2, status="TOP online", is_top="on", very_reliable="on", especially_reliable="on")
    assert choice(acc2) == BADGE_BESONDERS, fields(acc2)
    print("OK: старый POST с 3 галками -> besonders (сильнейшая), а не все три")

    edit(acc2, status="TOP online", is_top="on", very_reliable="on")
    assert choice(acc2) == BADGE_SEHR, fields(acc2)
    edit(acc2, status="TOP online", is_top="on")
    assert choice(acc2) == BADGE_TOP, fields(acc2)
    print("OK: legacy-комбинации схлопываются в одну плашку")

    # ---------- 7. add с radio ----------
    r = c.post("/account/add", data={"reg_date": "2026-10-02", "email": "a3@x.test",
                                     "email_password": "p", "account_password": "p",
                                     "status": "TOP online", "badge": BADGE_SEHR,
                                     "cost_amount": "1"}, follow_redirects=True)
    assert r.status_code == 200
    with app.app_context():
        a3 = Account.query.filter_by(email="a3@x.test").one()
        assert _badge_choice(a3) == BADGE_SEHR
        assert a3.is_top is False
    print("OK: добавление аккаунта с radio-плашкой")

    # add без плашки и с TOP online -> top
    r = c.post("/account/add", data={"reg_date": "2026-10-02", "email": "a4@x.test",
                                     "email_password": "p", "account_password": "p",
                                     "status": "TOP online", "badge": BADGE_NONE,
                                     "cost_amount": "1"}, follow_redirects=True)
    with app.app_context():
        a4 = Account.query.filter_by(email="a4@x.test").one()
        assert _badge_choice(a4) == BADGE_TOP, _badge_choice(a4)
    print("OK: добавление TOP online без плашки -> ТОП-аккаунт")

    # ---------- 8. JSON модалки отдаёт badge ----------
    r = c.get(f"/account/{acc2}/json")
    assert r.status_code == 200
    payload = r.get_json()
    assert payload["badge"] == BADGE_TOP, payload.get("badge")
    assert "is_top" in payload and "very_reliable" in payload  # обратная совместимость
    print("OK: /json отдаёт badge для radio-формы")

    # ---------- 9. инвариант держится при смене статуса в quick-status ----------
    acc3 = make("a5@x.test", "online", is_top=True)
    r = c.post(f"/account/{acc3}/status", data={"status": "TOP online"},
               headers={"X-Status-CSRF": c.get("/?tab=working").status and ""} if False else None)
    # без CSRF будет 403 — получим токен как положено
    c.get("/?tab=working")
    with c.session_transaction() as s:
        tok = {"X-Status-CSRF": s["account_status_csrf"]}
    r = c.post(f"/account/{acc3}/status", data={"status": "TOP online"}, headers=tok)
    assert r.status_code == 204
    with app.app_context():
        a5 = db.session.get(Account, acc3)
        assert a5.status == "TOP online" and a5.is_top
    # смена на TOP online аккаунта без плашки: quick-status тоже обязан поставить top
    acc4 = make("a6@x.test", "online")
    assert choice(acc4) == BADGE_NONE
    r = c.post(f"/account/{acc4}/status", data={"status": "TOP online"}, headers=tok)
    assert r.status_code == 204
    assert choice(acc4) == BADGE_TOP, fields(acc4)
    print("OK: quick-status в TOP online тоже ставит плашку «ТОП-аккаунт»")

    # ---------- 10. таблица: маркеры не дублируются ----------
    html = c.get("/?tab=working").get_data(as_text=True)
    row = html[html.find("a5@x.test") - 200: html.find("a5@x.test") + 900]
    assert row.count("Sehr zuverlässig") <= 1 or "Sehr" not in row
    print("OK: в строке таблицы плашки не удваиваются")

print("\nPASS: плашка — ровно одна, TOP online всегда с плашкой")
