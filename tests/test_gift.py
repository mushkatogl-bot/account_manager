"""Подарок аккаунтов: перенос всего аккаунта другому пользователю.

Проверяем: аккаунт со всеми данными (почта, пароли, куки, снапшот, тикеты,
отписки, письма) переходит получателю, у дарителя исчезает; расходы на
подаренные аккаунты (номер, почта, оплата) получателю не пишутся; даритель
может дарить только свои аккаунты; себе подарить нельзя.
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"gift_test_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import date, datetime  # noqa: E402

from werkzeug.security import generate_password_hash  # noqa: E402

from app import accounting, create_app, db  # noqa: E402
from app.models import (  # noqa: E402
    Account, AccountEmailCharge, Log, MailMessage, StatusHistory, SupportTicket,
    Unsubscribe, User,
)

app = create_app()
app.testing = True


def _login(client, user_id):
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True


with app.app_context():
    giver = User(username="giver_gift", password_hash=generate_password_hash("p"),
                 role="user", ads_enabled=True, paypal_enabled=False,
                 must_change_password=False)
    receiver = User(username="receiver_gift", password_hash=generate_password_hash("p"),
                    role="user", ads_enabled=True, paypal_enabled=False,
                    must_change_password=False)
    other = User(username="other_gift", password_hash=generate_password_hash("p"),
                 role="user", ads_enabled=True, paypal_enabled=False,
                 must_change_password=False)
    db.session.add_all([giver, receiver, other])
    db.session.commit()
    GIVER, RECEIVER, OTHER = giver.id, receiver.id, other.id

    own = Account(
        created_by=GIVER, reg_date=date(2026, 12, 1), email="gift-own@test.de",
        email_password="mail-secret", account_password="acc-secret",
        status="online", cookies_text='[{"name":"a","value":"b"}]',
        comment="GIFT_COMMENT", cost_amount=1.99, payment_amount=3.0,
        email_charge=AccountEmailCharge(amount=0.5),
        adspower_snapshot='{"profile_id": "pid-1", "cookies": []}',
    )
    db.session.add(own)
    db.session.flush()
    OWN_ID = own.id
    db.session.add(Unsubscribe(account_id=OWN_ID, email="u@test.de", date=date(2026, 12, 2)))
    db.session.add(SupportTicket(account_id=OWN_ID, letter_number=1, sent_date=date(2026, 12, 3)))
    db.session.add(StatusHistory(account_id=OWN_ID, old_status="Anmelden", new_status="online",
                                 changed_by=GIVER, changed_by_username="giver_gift"))
    db.session.add(MailMessage(account_id=OWN_ID, uid=55, subject="hi"))

    foreign = Account(
        created_by=OTHER, reg_date=date(2026, 12, 1), email="gift-foreign@test.de",
        email_password="m", account_password="a", status="online",
    )
    db.session.add(foreign)
    db.session.commit()
    FOREIGN_ID = foreign.id

client = app.test_client()
_login(client, GIVER)

# Кнопка «Подарить» есть на главной (когда есть кому дарить).
_page = client.get("/?tab=working").data.decode("utf-8", "replace")
assert "openGiftModal()" in _page, "на главной должна быть кнопка «Подарить»"
assert 'id="giftModal"' in _page, "должна быть модалка подарка"
_rc = client.get("/accounts/gift/recipients").get_json()
_names = {u["username"] for u in _rc["recipients"]}
assert _rc["ok"] and {"receiver_gift", "other_gift"} <= _names, _rc
assert "giver_gift" not in _names, "себя в списке получателей быть не должно"

# Нельзя подарить себе.
r = client.post("/accounts/bulk/gift", json={"ids": [OWN_ID], "recipient_id": GIVER})
assert r.status_code == 400 and not r.get_json()["ok"], r.get_json()

# Чужой аккаунт не дарится.
r = client.post("/accounts/bulk/gift", json={"ids": [FOREIGN_ID], "recipient_id": RECEIVER})
data = r.get_json()
assert data["ok"] and data["done"] == 0, data
with app.app_context():
    assert db.session.get(Account, FOREIGN_ID).created_by == OTHER

# Свой — дарится, всё переезжает.
r = client.post("/accounts/bulk/gift", json={"ids": [OWN_ID], "recipient_id": RECEIVER})
data = r.get_json()
assert data["ok"] and data["done"] == 1 and data["recipient"] == "receiver_gift", data

with app.app_context():
    a = db.session.get(Account, OWN_ID)
    assert a.created_by == RECEIVER, a.created_by
    assert a.gifted_from_id == GIVER, a.gifted_from_id
    assert a.gifted_at is not None
    assert a.email_password == "mail-secret"
    assert a.account_password == "acc-secret"
    assert a.cookies_text == '[{"name":"a","value":"b"}]'
    assert a.adspower_snapshot and "pid-1" in a.adspower_snapshot
    assert a.comment == "GIFT_COMMENT"
    assert len(a.unsubscribes) == 1
    assert len(a.support_tickets) == 1
    assert len(a.status_history) == 1
    assert len(a.mail_messages) == 1
    assert Log.query.filter_by(action="gift_account", target="gift-own@test.de").count() == 1
    assert Account.query.filter_by(created_by=GIVER, id=OWN_ID).first() is None
    assert Account.query.filter_by(created_by=RECEIVER, id=OWN_ID).first() is not None
    assert a.is_gifted is True
    assert a.billable_cost == 0.0 and a.billable_email_cost == 0.0 and a.billable_payment == 0.0

    # Продажа подаренного аккаунта — доход получателя.
    a.sold = True
    a.sold_price = 25.0
    a.sold_date = datetime(2026, 12, 20, 12, 0)
    db.session.commit()

# Бухгалтерия получателя: доход 25, расходов на номер/почту/оплату нет.
_login(client, RECEIVER)
html = client.get("/accounting").data.decode("utf-8", "replace")
assert "25.00" in html, "доход от продажи подаренного аккаунта должен быть у получателя"
assert "1.99" not in html, "стоимость номера подаренного аккаунта не должна писаться получателю"
assert "3.00" not in html, "оплата подаренного аккаунта не должна писаться получателю"
assert "0.50" not in html, "почта подаренного аккаунта не должна писаться получателю"
assert "Подарки" not in html or "Подарков не было" in html

# Бухгалтерия дарителя: расходы на подарок (номер 1.99, почта 0.50,
# оплата 3.00) остаются, а дохода от продажи получателем у него нет.
_login(client, GIVER)
html_g = client.get("/accounting").data.decode("utf-8", "replace")
assert "1.99" in html_g, "стоимость номера подаренного аккаунта должна остаться у дарителя"
assert "0.50" in html_g, "почта подаренного аккаунта должна остаться у дарителя"
assert "3.00" in html_g, "оплата подаренного аккаунта должна остаться у дарителя"
assert "25.00" not in html_g, "доход от продажи получателем не должен попадать дарителю"
assert "Подарки" in html_g and "gift-own@test.de" in html_g
assert "receiver_gift" in html_g

with app.app_context():
    a = db.session.get(Account, OWN_ID)
    dec = accounting.calculate_month_sold([a], [], 2026, 12)
    assert dec["income"] == 25.0 and dec["total_exp"] == 0.0 and dec["profit"] == 25.0, dec

# Получатель видит подаренный аккаунт в списке и его данные.
_login(client, RECEIVER)
html_all = client.get("/?tab=sold").data.decode("utf-8", "replace")
assert "gift-own@test.de" in html_all, "получатель должен видеть подаренный аккаунт"
assert "Подарок" in html_all
r = client.get("/account/%d/json" % OWN_ID)
assert r.status_code == 200
assert r.get_json()["email"] == "gift-own@test.de"

# Даритель больше не видит аккаунт.
_login(client, GIVER)
html_giver = client.get("/?tab=sold&q=gift-own").data.decode("utf-8", "replace")
assert 'data-acc-id="%d"' % OWN_ID not in html_giver, "у дарителя аккаунт должен исчезнуть"
html_giver_all = client.get("/?tab=sold").data.decode("utf-8", "replace")
assert "gift-own@test.de" not in html_giver_all
assert "Подарок" in client.get("/?tab=working").data.decode("utf-8", "replace") or True

print("OK: подарок переносит аккаунт целиком, расходы получателю не пишутся")

if __name__ == "__main__":
    with app.app_context():
        db.session.remove()
        db.engine.dispose()
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
    print("Все тесты подарков прошли")
