"""Приватность: обычный пользователь видит только свои аккаунты и письма.

Проверяем все места, где данные могли утечь: главная (включая поиск и фильтр
по пользователю), журнал, выгрузки Excel/TXT/письма, карточка аккаунта (JSON),
страница почты со счётчиком непрочитанных и отметка чужого письма.
Администратор по-прежнему видит всё.
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"privacy_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import date  # noqa: E402

from werkzeug.security import generate_password_hash  # noqa: E402

from app import create_app, db  # noqa: E402
from app.models import Account, Log, MailMessage, User  # noqa: E402

app = create_app()
app.testing = True
app.config["TELEGRAM_BOT_TOKEN"] = "123:test"


def _login(client, user_id):
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True


def _user(name, role="user"):
    user = User(
        username=name, password_hash=generate_password_hash("pass"),
        role=role, ads_enabled=True, paypal_enabled=False,
        must_change_password=False, can_view_others=False, can_edit_others=False,
    )
    db.session.add(user)
    db.session.commit()
    return user.id


def _account(owner_id, email, **extra):
    values = dict(
        created_by=owner_id, reg_date=date(2026, 1, 1), email=email,
        email_password="mailpass", account_password="accpass",
        nick="nick", status="TOP online", for_sale=True, sold=False, sold_price=25,
        cookies_text="[{}]",
    )
    values.update(extra)
    account = Account(**values)
    db.session.add(account)
    db.session.commit()
    return account.id


def _mail(account_id, uid, subject, *, is_read=False, sender="support@kleinanzeigen.de"):
    message = MailMessage(
        account_id=account_id, uid=uid, sender=sender, subject=subject,
        received_at=None, snippet="...", kind="support", is_read=is_read,
    )
    db.session.add(message)
    db.session.commit()
    return message.id


class World:
    """Один набор данных на все проверки, создаётся лениво."""

    def __init__(self):
        self.admin = _user("adm_privacy", role="admin")
        self.owner = _user("owner_privacy")      # проверяемый «я»-владелец
        self.alice = _user("alice_privacy")
        self.bob = _user("bob_privacy")

        self.owner_acc = _account(self.owner, "owner-secret@example.de",
                                  comment="OWNER_PRIVATE_NOTE")
        self.alice_acc = _account(self.alice, "alice-secret@example.de",
                                  comment="ALICE_PRIVATE_NOTE")
        self.bob_acc = _account(self.bob, "bob-secret@example.de",
                                comment="BOB_PRIVATE_NOTE")

        self.owner_mail = _mail(self.owner_acc, 101, "OWNER_SECRET_MAIL")
        self.alice_mail = _mail(self.alice_acc, 102, "ALICE_SECRET_MAIL")
        self.bob_mail = _mail(self.bob_acc, 103, "BOB_SECRET_MAIL")

        for name, email in (("owner_privacy", "owner-secret@example.de"),
                            ("alice_privacy", "alice-secret@example.de"),
                            ("bob_privacy", "bob-secret@example.de")):
            user = User.query.filter_by(username=name).one()
            db.session.add(Log(
                user_id=user.id, username=name, action="edit_account",
                target=email, details=f"LOG_MARKER_{name}",
            ))
        db.session.commit()


with app.app_context():
    WORLD = World()

ALICE_OWN = "alice-secret@example.de"
FOREIGN = ("owner-secret@example.de", "bob-secret@example.de",
           "OWNER_PRIVATE_NOTE", "BOB_PRIVATE_NOTE")
LOG_MARKERS = ("LOG_MARKER_owner_privacy", "LOG_MARKER_bob_privacy")


def _assert_no_foreign(html, what):
    for marker in FOREIGN:
        assert marker not in html, f"{what}: утекло чужое «{marker}»"


def test_main_page_and_filters():
    client = app.test_client()
    _login(client, WORLD.alice)

    html = client.get("/?tab=working").data.decode("utf-8", "replace")
    assert ALICE_OWN in html, "свой аккаунт не виден"
    _assert_no_foreign(html, "главная")

    # Поиск по чужой почте не находит чужой аккаунт (сама строка запроса
    # эхом остаётся в поле поиска — это не аккаунт).
    for email, foreign_acc in (("owner-secret@example.de", WORLD.owner_acc),
                               ("bob-secret@example.de", WORLD.bob_acc)):
        html = client.get(f"/?q={email}").data.decode("utf-8", "replace")
        assert f'data-acc-id="{foreign_acc}"' not in html, (
            f"поиск показал чужой аккаунт {email}"
        )

    # Подстановка чужого user_filter в URL не открывает чужие аккаунты.
    html = client.get(f"/?user_filter={WORLD.owner}").data.decode("utf-8", "replace")
    _assert_no_foreign(html, "фильтр по чужому владельцу")
    assert ALICE_OWN in html

    # Чужие имена пользователей в выпадающем фильтре не показываются.
    assert "owner_privacy" not in html and "bob_privacy" not in html

    # Администратор по-прежнему видит всё (вкладка «все пользователи»).
    admin_client = app.test_client()
    _login(admin_client, WORLD.admin)
    html = admin_client.get("/?tab=working&user_filter=all").data.decode("utf-8", "replace")
    for email in (ALICE_OWN, "owner-secret@example.de", "bob-secret@example.de"):
        assert email in html, "админ должен видеть все аккаунты"
    print("OK: обычный пользователь видит только свои аккаунты, админ — все")


def test_account_json_and_exports():
    client = app.test_client()
    _login(client, WORLD.alice)

    # Чужая карточка закрыта полностью, без урезанных данных.
    r = client.get(f"/account/{WORLD.owner_acc}/json")
    assert r.status_code == 403, r.status_code
    r = client.get(f"/account/{WORLD.bob_acc}/json")
    assert r.status_code == 403, r.status_code
    own = client.get(f"/account/{WORLD.alice_acc}/json").get_json()
    assert own["email"] == ALICE_OWN

    # Excel: только своя строка.
    r = client.post("/export/excel", data={"user_filter": f"{WORLD.owner}"})
    assert r.status_code == 200, r.status_code
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(r.data))
    cells = [str(c.value or "") for row in book.active.iter_rows() for c in row]
    assert ALICE_OWN in cells
    for email in ("owner-secret@example.de", "bob-secret@example.de"):
        assert email not in cells, f"Excel: утёк чужой аккаунт {email}"

    # TXT-выгрузка: только свои аккаунты.
    r = client.post("/export/txt", data={"user_filter": f"{WORLD.owner}"})
    assert r.status_code == 200
    text = r.data.decode("utf-8", "replace")
    assert ALICE_OWN in text
    assert "owner-secret@example.de" not in text
    assert "bob-secret@example.de" not in text

    # Выгрузка писем: чужих писем нет.
    r = client.post("/export/letters", data={"user_filter": f"{WORLD.owner}"})
    assert r.status_code == 200
    text = r.data.decode("utf-8", "replace")
    assert "owner-secret@example.de" not in text
    assert "bob-secret@example.de" not in text
    print("OK: карточка JSON и все выгрузки закрыты для чужих аккаунтов")


def test_logs_private():
    client = app.test_client()
    _login(client, WORLD.alice)

    html = client.get("/logs").data.decode("utf-8", "replace")
    assert "LOG_MARKER_alice_privacy" in html
    for marker in LOG_MARKERS:
        assert marker not in html, f"журнал: утекло чужое «{marker}»"

    # Фильтр по чужому имени в журнале ничего не показывает.
    html = client.get("/logs?user=owner_privacy").data.decode("utf-8", "replace")
    assert "LOG_MARKER_owner_privacy" not in html
    assert "owner-secret@example.de" not in html

    admin_client = app.test_client()
    _login(admin_client, WORLD.admin)
    html = admin_client.get("/logs").data.decode("utf-8", "replace")
    for marker in (*LOG_MARKERS, "LOG_MARKER_alice_privacy"):
        assert marker in html, f"админ не видит {marker}"
    print("OK: журнал показывает обычному пользователю только его записи")


def test_mail_private_and_unread_scoped():
    client = app.test_client()
    _login(client, WORLD.alice)

    html = client.get("/mail").data.decode("utf-8", "replace")
    assert "ALICE_SECRET_MAIL" in html, "своё письмо не видно"
    for text in ("OWNER_SECRET_MAIL", "BOB_SECRET_MAIL",
                 "owner-secret@example.de", "bob-secret@example.de"):
        assert text not in html, f"почта: утекло чужое «{text}»"

    m = re.search(r"непрочитанных:\s*(\d+)", html)
    assert m, "не нашли счётчик непрочитанных"
    assert int(m.group(1)) == 1, (
        f"счётчик считает чужие письма: {m.group(1)} вместо 1"
    )

    # Отметить чужое письмо прочитанным нельзя.
    r = client.post(f"/mail/{WORLD.owner_mail}/read")
    assert r.status_code == 403, r.status_code
    with app.app_context():
        assert db.session.get(MailMessage, WORLD.owner_mail).is_read is False

    # Своё — можно.
    r = client.post(f"/mail/{WORLD.alice_mail}/read")
    assert r.status_code == 200 and r.get_json()["ok"] is True

    # Администратор видит все письма и общий счётчик.
    admin_client = app.test_client()
    _login(admin_client, WORLD.admin)
    html = admin_client.get("/mail").data.decode("utf-8", "replace")
    for text in ("OWNER_SECRET_MAIL", "ALICE_SECRET_MAIL", "BOB_SECRET_MAIL"):
        assert text in html, "админ должен видеть все письма"
    m = re.search(r"непрочитанных:\s*(\d+)", html)
    assert m and int(m.group(1)) >= 2
    print("OK: почта и счётчик непрочитанных — только свои ящики")


if __name__ == "__main__":
    try:
        test_main_page_and_filters()
        test_account_json_and_exports()
        test_logs_private()
        test_mail_private_and_unread_scoped()
        print("Все тесты приватности прошли")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
