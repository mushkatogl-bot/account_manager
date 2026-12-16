"""Ручная вставка cookies: вставил — сохранилось и аккаунт попал в витрину."""
from __future__ import annotations

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"cookies_paste_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import date  # noqa: E402

from werkzeug.security import generate_password_hash  # noqa: E402

from app import create_app, db, shop  # noqa: E402
from app.models import Account, ShopSetting, User  # noqa: E402

app = create_app()
app.testing = True
app.config["XROCKET_API_TOKEN"] = "owner-token"
app.config["TELEGRAM_BOT_TOKEN"] = "123:test"

JSON_COOKIES = [
    {"name": "ka.session", "value": "abc123", "domain": ".kleinanzeigen.de", "path": "/"},
    {"name": "consent", "value": "1", "domain": ".kleinanzeigen.de", "path": "/"},
]

NETSCAPE_COOKIES = (
    "# Netscape HTTP Cookie File\n"
    ".kleinanzeigen.de\tTRUE\t/\tFALSE\t1800000000\tka.session\tabc123\n"
    ".kleinanzeigen.de\tTRUE\t/\tFALSE\t1800000000\tconsent\t1\n"
)


def _user(name, role="user"):
    user = User(username=name, password_hash=generate_password_hash("pass"),
                role=role, ads_enabled=True)
    db.session.add(user)
    db.session.commit()
    return user.id


def _account(owner_id, email, *, price=25.0):
    account = Account(
        reg_date=date(2026, 1, 1), email=email, email_password="m",
        account_password="a", for_sale=True, sold=False, sold_price=price,
        created_by=owner_id,
    )
    db.session.add(account)
    db.session.commit()
    return account.id


def _login(client, user_id):
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True


def test_paste_json_and_shop_ready():
    with app.app_context():
        owner = _user("admin_cookies", role="admin")
        db.session.add(ShopSetting(user_id=owner, enabled=True))
        db.session.commit()
        acc_id = _account(owner, "paste@test.de")

        assert db.session.get(Account, acc_id).cookies_text is None
        assert shop.showcase() == [], "аккаунт без куки не должен быть в каталоге"

    client = app.test_client()
    _login(client, owner)

    r = client.post(f"/account/{acc_id}/cookies/save",
                    json={"cookies_text": json.dumps(JSON_COOKIES)})
    assert r.status_code == 200, r.data
    data = r.get_json()
    assert data["ok"] is True
    assert data["count"] == 2

    with app.app_context():
        account = db.session.get(Account, acc_id)
        assert account.cookies_text and "ka.session" in account.cookies_text
        assert account.shop_ready is True, "аккаунт так и не готов к продаже"
        assert [a.email for a in shop.showcase()] == ["paste@test.de"]

    # Второй раз — перезапись (правка вручную).
    r = client.post(f"/account/{acc_id}/cookies/save",
                    json={"cookies_text": json.dumps(JSON_COOKIES[:1])})
    assert r.get_json()["count"] == 1
    print("OK: JSON-cookies сохраняются, аккаунт сразу попадает в витрину")


def test_paste_netscape_and_export_dict():
    with app.app_context():
        owner = _user("admin_netscape", role="admin")
        acc_id = _account(owner, "netscape@test.de")

    client = app.test_client()
    _login(client, owner)

    r = client.post(f"/account/{acc_id}/cookies/save",
                    data={"cookies_text": NETSCAPE_COOKIES})
    assert r.status_code == 200, r.data
    assert r.get_json()["count"] == 2

    # Экспорт расширения в виде {"cookies": [...]}.
    r = client.post(f"/account/{acc_id}/cookies/save",
                    json={"cookies_text": json.dumps({"cookies": JSON_COOKIES})})
    assert r.status_code == 200, r.data
    assert r.get_json()["count"] == 2

    with app.app_context():
        stored = db.session.get(Account, acc_id).cookies_text
        assert stored.strip().startswith("["), "не привели экспорт к массиву cookies"
    print("OK: Netscape-текст и экспорт расширения тоже принимаются")


def test_rejects_garbage_and_empty():
    with app.app_context():
        owner = _user("admin_garbage", role="admin")
        acc_id = _account(owner, "garbage@test.de")

    client = app.test_client()
    _login(client, owner)

    r = client.post(f"/account/{acc_id}/cookies/save", json={"cookies_text": "  "})
    assert r.status_code == 400
    assert "Вставьте" in r.get_json()["error"]

    r = client.post(f"/account/{acc_id}/cookies/save",
                    json={"cookies_text": "просто текст без куки"})
    assert r.status_code == 400, "мусор приняли за cookies"
    assert "cookies" in r.get_json()["error"].lower()

    with app.app_context():
        assert db.session.get(Account, acc_id).cookies_text is None
    print("OK: пустая строка и мусор отклоняются, куки не портятся")


def test_foreign_account_forbidden():
    with app.app_context():
        owner = _user("admin_owner")
        stranger = _user("stranger")
        acc_id = _account(owner, "foreign@test.de")

    client = app.test_client()
    _login(client, stranger)

    r = client.post(f"/account/{acc_id}/cookies/save",
                    json={"cookies_text": json.dumps(JSON_COOKIES)})
    assert r.status_code == 403, r.status_code

    with app.app_context():
        assert db.session.get(Account, acc_id).cookies_text is None
    print("OK: чужой аккаунт закрыт")


def test_edit_form_also_saves_cookies():
    """Поле в карточке теперь отправляется и обычной кнопкой «Сохранить»."""
    html = app.test_client()
    with app.app_context():
        owner = _user("admin_form", role="admin")
        acc_id = _account(owner, "form@test.de")

    _login(html, owner)
    page = html.get("/").data.decode("utf-8", "replace")
    assert 'name="cookies_text"' in page, "поле не отправляется с формой"
    assert "saveCookies()" in page, "нет кнопки «Сохранить куки»"
    print("OK: поле cookies отправляется с формой, кнопка на месте")


def test_download_file_contains_only_cookies():
    with app.app_context():
        owner = _user("admin_dl", role="admin")
        acc_id = _account(owner, "dl@test.de")
        account = db.session.get(Account, acc_id)
        account.email_password = "MAIL_SECRET"
        account.account_password = "ACC_SECRET"
        account.cookies_text = json.dumps(JSON_COOKIES)
        db.session.commit()

    client = app.test_client()
    _login(client, owner)

    r = client.get(f"/account/{acc_id}/cookies/download")
    assert r.status_code == 200, r.status_code
    text = r.data.decode("utf-8")
    assert text == json.dumps(JSON_COOKIES), "в файле не только куки"
    for leak in ("log:pass", "MAIL_SECRET", "ACC_SECRET", "dl@test.de"):
        assert leak not in text, f"в файле лишнее: {leak}"
    disposition = r.headers.get("Content-Disposition", "")
    for leak in ("MAIL_SECRET", "ACC_SECRET"):
        assert leak not in disposition, "пароль утёк в имя файла"
    assert 'filename="dl@test.de_2026-01-01.txt"' in disposition, disposition
    print("OK: скачивание отдаёт только куки, имя файла — email и дата реги")


def test_order_file_contains_only_cookies():
    from types import SimpleNamespace

    with app.app_context():
        owner = _user("admin_order_file", role="admin")
        acc_id = _account(owner, "buy@test.de")
        account = db.session.get(Account, acc_id)
        account.email_password = "MAIL_SECRET"
        account.account_password = "ACC_SECRET"
        account.cookies_text = json.dumps(JSON_COOKIES)
        db.session.commit()

        result = shop.file_for_order(SimpleNamespace(account_id=acc_id))
        assert result is not None
        filename, text = result
        assert text == json.dumps(JSON_COOKIES), "покупателю ушло не только куки"
        for leak in ("log:pass", "MAIL_SECRET", "ACC_SECRET", "buy@test.de"):
            assert leak not in text
        for leak in ("MAIL_SECRET", "ACC_SECRET"):
            assert leak not in filename
        assert filename == "buy@test.de_2026-01-01.txt", filename
    print("OK: файл покупателю — только куки, имя email_дата")


if __name__ == "__main__":
    try:
        test_paste_json_and_shop_ready()
        test_paste_netscape_and_export_dict()
        test_rejects_garbage_and_empty()
        test_foreign_account_forbidden()
        test_edit_form_also_saves_cookies()
        test_download_file_contains_only_cookies()
        test_order_file_contains_only_cookies()
        print("Все тесты ручной вставки cookies прошли")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
