"""Массовое добавление аккаунтов: пачка «почта:пароль», общий пароль и дата.

Проверяем разбор строк (пароли со спецсимволами и двоеточиями, мусор,
повторы), создание аккаунтов с пустым ником, общие поля и порядок:
последняя строка списка оказывается сверху — как при добавлении по одной.
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"bulk_add_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import date  # noqa: E402

from werkzeug.security import generate_password_hash  # noqa: E402

from app import create_app, db  # noqa: E402
from app.models import Account, Log, User  # noqa: E402
from app.routes import parse_bulk_accounts  # noqa: E402

app = create_app()
app.testing = True

SAMPLE = """dominik.jansen57@gmx.de:o%?G%Fc4N?
gertrudvogt947@gmx.de:P1v9*Bg8#l
claus.baumann1@gmx.de:1ZvX?dPI8?
folkert.horn@gmx.de:#VPS1e!7ho
maritablum949@gmx.de:bOP$T35xiP
annettezimmermann421@gmx.de:q0ond$VQ0s
steffi.moeller5@gmx.de:kjt1dk67Y$
ida.ullmann@gmx.de:H%392CBn$u
clausfischer715@gmx.de:d5kMmbST#e
elmar.kirchneruw@gmx.de:F2%Ss%BHPW"""

SAMPLE_EMAILS = [
    "dominik.jansen57@gmx.de", "gertrudvogt947@gmx.de", "claus.baumann1@gmx.de",
    "folkert.horn@gmx.de", "maritablum949@gmx.de", "annettezimmermann421@gmx.de",
    "steffi.moeller5@gmx.de", "ida.ullmann@gmx.de", "clausfischer715@gmx.de",
    "elmar.kirchneruw@gmx.de",
]


def _login(client, user_id):
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True


def _user(name):
    user = User(
        username=name, password_hash=generate_password_hash("pass"),
        role="admin", ads_enabled=True, paypal_enabled=False,
        must_change_password=False,
    )
    db.session.add(user)
    db.session.commit()
    return user.id


with app.app_context():
    USER_ID = _user("bulk_admin")


def test_parse_sample():
    items, errors = parse_bulk_accounts(SAMPLE)
    assert errors == [], errors
    assert [email for email, _ in items] == SAMPLE_EMAILS
    assert dict(items)["folkert.horn@gmx.de"] == "#VPS1e!7ho"
    assert dict(items)["annettezimmermann421@gmx.de"] == "q0ond$VQ0s"
    assert dict(items)["elmar.kirchneruw@gmx.de"] == "F2%Ss%BHPW"
    print("OK: пачка почта:пароль разбирается, пароли со спецсимволами целы")


def test_parse_edge_cases():
    text = "\n".join([
        "",
        "a@test.de:pa:ss:word",      # двоеточия в пароле — часть пароля
        "b@test.de loginpass",       # пробел вместо двоеточия
        "c@test.de\tTABpass",        # табуляция
        "a@test.de:dup",             # повтор в пачке — пропуск
        "не-почта:123",              # неверная почта
        "d@test.de:",                # пустой пароль
        "e@test.de",                 # нет пароля
    ])
    items, errors = parse_bulk_accounts(text)
    by_email = dict(items)
    assert list(by_email) == ["a@test.de", "b@test.de", "c@test.de"], by_email
    assert by_email["a@test.de"] == "pa:ss:word"
    assert by_email["b@test.de"] == "loginpass"
    assert by_email["c@test.de"] == "TABpass"
    assert len(errors) == 4, errors

    # Пробел после двоеточия — просто отступ, пароль без него.
    spaced, spaced_errors = parse_bulk_accounts(
        "andreas.becker99@web.de: 6C##wKZaDV\n"
        "franziska.meier22@web.de: 8y2C$9PTbM"
    )
    assert spaced_errors == []
    assert dict(spaced) == {
        "andreas.becker99@web.de": "6C##wKZaDV",
        "franziska.meier22@web.de": "8y2C$9PTbM",
    }, spaced
    print("OK: крайние случаи разбора и ошибки строк")


def test_bulk_add_creates_accounts_in_order():
    client = app.test_client()
    _login(client, USER_ID)

    resp = client.post("/account/add-bulk", data={
        "reg_date": "2026-12-19",
        "reg_time": "14:30",
        "account_password": "SharedPass1!",
        "accounts_text": SAMPLE,
        "status": "TOP online",
        "cost_amount": "1.5",
        "device_android": "on",
        "current_tab": "working",
    }, follow_redirects=False)
    assert resp.status_code == 302, resp.status_code

    with app.app_context():
        accounts = Account.query.filter_by(created_by=USER_ID).all()
        assert len(accounts) == 10, len(accounts)
        by_email = {a.email: a for a in accounts}
        assert set(by_email) == set(SAMPLE_EMAILS)
        for email, acc in by_email.items():
            assert acc.nick is None, (email, acc.nick)
            assert acc.account_password == "SharedPass1!"
            assert acc.reg_date == date(2026, 12, 19)
            assert acc.reg_time == "14:30"
            assert acc.status == "TOP online"
            assert acc.is_top is True, "для TOP online плашка должна встать сама"
            assert acc.cost_amount == 1.5
            assert acc.email_charge is not None and acc.email_charge.amount == 0.5
            assert acc.device_android is True
            assert acc.created_by == USER_ID
        # Пароли почты не перепутаны между строками.
        assert by_email["folkert.horn@gmx.de"].email_password == "#VPS1e!7ho"
        assert by_email["maritablum949@gmx.de"].email_password == "bOP$T35xiP"
        assert Log.query.filter_by(action="create_accounts_bulk").count() == 1

        # Тот же порядок, что на главной: reg_date desc, created_at desc, id desc.
        ordered = (
            Account.query.filter_by(created_by=USER_ID)
            .order_by(
                Account.reg_date.desc(),
                Account.created_at.is_(None).asc(),
                Account.created_at.desc(),
                Account.id.desc(),
            )
            .all()
        )
        expected_top_down = list(reversed(SAMPLE_EMAILS))
        assert [a.email for a in ordered] == expected_top_down, [a.email for a in ordered]

    page = client.get("/?tab=working").data.decode("utf-8", "replace")
    positions = [page.find(email) for email in expected_top_down]
    assert all(p >= 0 for p in positions), positions
    assert positions == sorted(positions), "порядок на странице не как при добавлении по одной"
    print("OK: 10 аккаунтов созданы с общим паролем, пустым ником; последняя строка списка сверху")


def test_bulk_add_skips_existing_and_reports_garbage():
    client = app.test_client()
    _login(client, USER_ID)

    text = "\n".join([
        SAMPLE_EMAILS[0] + ":otherpass",   # уже есть — пропустить
        "new.one@test.de:NewPass1$",
        "new.two@test.de:NewPass2$",
        "new.two@test.de:dup",             # повтор в списке
        "мусорная строка",
        "bad-email:secret",
        "new.three@test.de:",              # пустой пароль
    ])
    resp = client.post("/account/add-bulk", data={
        "reg_date": "2026-12-20",
        "account_password": "SharedPass2!",
        "accounts_text": text,
        "status": "online",
        "current_tab": "pending",
    }, follow_redirects=True)
    html = resp.data.decode("utf-8", "replace")
    assert "Добавлено аккаунтов: 2" in html, "должно добавиться 2 новых"
    assert "пропущено (уже есть): 1" in html
    assert "не разобрано строк: 4" in html, "повтор, мусор, плохая почта, пустой пароль"

    with app.app_context():
        assert Account.query.filter_by(created_by=USER_ID).count() == 12
        new = {a.email: a for a in Account.query.filter_by(created_by=USER_ID)
               if a.email.startswith("new.")}
        assert set(new) == {"new.one@test.de", "new.two@test.de", "new.three@test.de"} - {"new.three@test.de"}
        assert new["new.one@test.de"].email_password == "NewPass1$"
        assert new["new.two@test.de"].email_password == "NewPass2$"
        assert new["new.one@test.de"].nick is None
        old = Account.query.filter_by(email=SAMPLE_EMAILS[0]).one()
        assert old.email_password == "o%?G%Fc4N?", "существующий аккаунт не перезаписан"
    print("OK: дубли и мусор пропускаются, существующие аккаунты не трогаются")


def test_bulk_add_requires_shared_fields():
    client = app.test_client()
    _login(client, USER_ID)
    for payload in (
        {"reg_date": "2026-12-20", "account_password": "", "accounts_text": SAMPLE},
        {"reg_date": "", "account_password": "P", "accounts_text": SAMPLE},
        {"reg_date": "2026-12-20", "account_password": "P", "accounts_text": "  \n "},
        {"reg_date": "2026-12-20", "account_password": "P", "accounts_text": "no-at-sign:pass"},
    ):
        resp = client.post("/account/add-bulk", data=payload, follow_redirects=True)
        assert resp.status_code == 200

    with app.app_context():
        assert Account.query.filter_by(created_by=USER_ID).count() == 0, (
            "битые запросы не должны создавать аккаунты"
        )
    print("OK: без обязательных общих полей и валидных строк ничего не создаётся")


def test_page_has_bulk_button_and_modal():
    client = app.test_client()
    _login(client, USER_ID)
    html = client.get("/?tab=working").data.decode("utf-8", "replace")
    assert 'data-bs-target="#bulkAddModal"' in html
    assert 'action="/account/add-bulk"' in html
    assert 'name="accounts_text"' in html
    print("OK: кнопка и модалка массового добавления на месте")


if __name__ == "__main__":
    try:
        test_parse_sample()
        test_parse_edge_cases()
        test_bulk_add_requires_shared_fields()
        test_bulk_add_creates_accounts_in_order()
        test_bulk_add_skips_existing_and_reports_garbage()
        test_page_has_bulk_button_and_modal()
        print("Все тесты массового добавления прошли")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
