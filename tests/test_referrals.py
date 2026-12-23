"""Реферальная программа витрины: 5%, холд 48 ч, новые покупатели, вывод.

Проверяем ядро (app/referrals.py), хук оплаты в shop.handle_event, webhook
персонального чека и сценарий профиля/вывода в боте без реальной сети.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"shop_referrals_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH
os.environ.setdefault("SECRET_KEY", "test-secret")

from datetime import date, datetime, timedelta  # noqa: E402
from itertools import count  # noqa: E402
from unittest import mock  # noqa: E402

from werkzeug.security import generate_password_hash  # noqa: E402

from app import create_app, db, referrals, shop, shopbot, xrocket  # noqa: E402
from app.models import (  # noqa: E402
    Account,
    Log,
    ReferralAccrual,
    ReferralProfile,
    ReferralWithdrawal,
    ShopOrder,
    ShopWebhookEvent,
    User,
)

app = create_app()
app.testing = True
app.config.update(
    TELEGRAM_BOT_TOKEN="123:test",
    XROCKET_API_TOKEN="owner-token",
    XROCKET_WEBHOOK_SECRET="owner-secret",
    XROCKET_ASSET="USDT",
    TELEGRAM_BOT_USERNAME="TestShopBot",
    TELEGRAM_CHANNEL_URL="https://t.me/test_channel",
    TELEGRAM_SUBSCRIPTION_CHANNEL_ID="",
    TELEGRAM_OWNER_ID="9000",
    REFERRAL_AUTO_PAYOUTS=False,
)

SEQ = count(1)


def _user(name, role="admin"):
    user = User(
        username=name,
        password_hash=generate_password_hash("pass"),
        role=role,
        ads_enabled=True,
    )
    db.session.add(user)
    db.session.flush()
    return user.id


def _account(owner_id, price=28.0, **kw):
    account = Account(
        reg_date=date(2026, 1, 1),
        email=f"ref_acc_{next(SEQ)}@test.de",
        email_password="mailpass",
        account_password="accpass",
        cookies_text="cookies",
        for_sale=True,
        sold=False,
        sold_price=price,
        created_by=owner_id,
        **kw,
    )
    db.session.add(account)
    db.session.flush()
    return account


def _order(account, buyer_tg, amount, *, created_at=None, paid_at=None,
           status=ShopOrder.PENDING):
    created_at = created_at or datetime.utcnow()
    order = ShopOrder(
        account_id=account.id,
        client_order_id=f"ref_ord_{next(SEQ)}",
        status=status,
        amount=amount,
        currency="USDT",
        tg_user_id=str(buyer_tg),
        created_at=created_at,
        expires_at=created_at + timedelta(minutes=15),
        paid_at=paid_at,
    )
    db.session.add(order)
    db.session.flush()
    return order


def _paid_order(account, buyer_tg, amount, *, created_at, paid_at, **kw):
    return _order(
        account, buyer_tg, amount, created_at=created_at, paid_at=paid_at,
        status=ShopOrder.PAID, **kw
    )


def _link_buyer(referrer_tg, buyer_tg, *, at=None):
    """Реферер с профилем + новый покупатель, перешедший по его ссылке."""
    ref = referrals.get_or_create_profile(referrer_tg, f"ref{referrer_tg}")
    buyer = referrals.get_or_create_profile(buyer_tg, f"buyer{buyer_tg}")
    result = referrals.record_referral_click(buyer_tg, ref.code)
    assert result == "attributed", (buyer_tg, result)
    if at is not None:
        buyer = referrals.get_profile(buyer_tg)
        buyer.attributed_at = at - timedelta(hours=1)
        buyer.attribution_expires_at = buyer.attributed_at + timedelta(days=90)
        db.session.commit()
    return ref, buyer


def _fund_referrer(owner_id, referrer_tg, buyer_tg, order_amount=300.0, *,
                   days_ago=3):
    """Начисляет рефереру 5% с оплаченного 3 дня назад заказа и созревает холд."""
    paid_at = datetime.utcnow() - timedelta(days=days_ago)
    ref, _buyer = _link_buyer(referrer_tg, buyer_tg, at=paid_at)
    account = _account(owner_id, price=order_amount)
    order = _paid_order(
        account, buyer_tg, order_amount,
        created_at=paid_at - timedelta(minutes=10), paid_at=paid_at,
    )
    accrual = referrals.accrue_for_order(order)
    assert accrual is not None, "начисление за первый оплаченный заказ не создалось"
    db.session.commit()
    now = datetime.utcnow()
    if accrual.hold_until <= now:
        referrals.mature_accruals(now=now)
    return ref, order, accrual


# ============================================================
# 1. АТРИБУЦИЯ, ССЫЛКА, 90 ДНЕЙ
# ============================================================

def test_attribution_and_link():
    with app.app_context():
        owner = _user("ref_owner")
        alice = referrals.get_or_create_profile(5001, "alice")
        assert alice.code and len(alice.code) == 8
        link = shopbot.referral_link(alice)
        assert link == f"https://t.me/TestShopBot?start=ref_{alice.code}", link

        assert referrals.record_referral_click(5001, alice.code) == "self"

        referrals.get_or_create_profile(5002, "bob")
        assert referrals.record_referral_click(5002, alice.code, "bob") == "attributed"
        bob = referrals.get_profile(5002)
        assert bob.referred_by == "5001"
        assert bob.attribution_expires_at - bob.attributed_at == timedelta(days=90)
        assert referrals.record_referral_click(5002, alice.code) == "already"

        carol = referrals.get_or_create_profile(5003, "carol")
        assert referrals.record_referral_click(5002, carol.code) == "locked"
        assert referrals.get_profile(5002).referred_by == "5001", "первая ссылка должна держаться 90 дней"

        # Взаимное приглашение A <-> B запрещено.
        assert referrals.record_referral_click(5001, bob.code) == "cycle"

        # Через 90 дней без покупки ссылка освобождается.
        bob = referrals.get_profile(5002)
        bob.attribution_expires_at = datetime.utcnow() - timedelta(days=1)
        db.session.commit()
        assert referrals.record_referral_click(5002, carol.code) == "attributed"
        assert referrals.get_profile(5002).referred_by == str(carol.tg_user_id)

        # Старый покупатель (уже была оплата) по ссылке не привязывается.
        dave = referrals.get_or_create_profile(5004, "dave")
        account = _account(owner)
        old_paid = datetime.utcnow() - timedelta(days=5)
        _paid_order(account, 5004, 25, created_at=old_paid, paid_at=old_paid)
        db.session.commit()
        assert referrals.record_referral_click(5004, alice.code) == "existing_buyer"
        assert referrals.get_profile(5004).referred_by is None
        assert referrals.record_referral_click(5005, "nope") == "invalid"
        assert dave  # профиль создан
    print("OK: ссылка, самоприглашение, взаимный цикл, лок 90 дней, только новые покупатели")


# ============================================================
# 2. НАЧИСЛЕНИЕ 5%, ХОЛД, ИСТОЧНИКИ, ПОВТОРНЫЕ ЗАКАЗЫ
# ============================================================

def test_accrual_hold_sources_and_window():
    with app.app_context():
        admin_id = _user("ref_admin_src", role="admin")
        tkach_id = _user("tkach", role="user")
        admin_acc = _account(admin_id, price=28.0)
        tkach_acc = _account(tkach_id, price=30.0)

        t0 = datetime(2026, 12, 1, 10, 0, 0)
        ref = referrals.get_or_create_profile(6001, "ref6001")
        referrals.get_or_create_profile(6002, "buyer6002")
        assert referrals.record_referral_click(6002, ref.code) == "attributed"
        buyer = referrals.get_profile(6002)
        buyer.attributed_at = t0
        buyer.attribution_expires_at = t0 + timedelta(days=90)
        db.session.commit()

        # Первый заказ $28 -> $1.40, источник admin, холд 48 ч.
        order1 = _paid_order(
            admin_acc, 6002, 28.0,
            created_at=t0 + timedelta(hours=1), paid_at=t0 + timedelta(hours=2),
        )
        db.session.commit()
        accrual1 = referrals.accrue_for_order(order1)
        db.session.commit()
        assert accrual1 is not None
        assert accrual1.amount == 1.40, accrual1.amount
        assert accrual1.source == "admin", accrual1.source
        assert accrual1.status == "hold"
        assert accrual1.hold_until == t0 + timedelta(hours=2) + timedelta(hours=48)
        assert referrals.get_profile(6002).qualified_at == t0 + timedelta(hours=2)

        assert referrals.accrue_for_order(order1) is accrual1, "повторный вызов не должен плодить начисления"
        assert db.session.query(ReferralAccrual).filter_by(order_id=order1.id).count() == 1

        before = referrals.balance(6001, now=t0 + timedelta(hours=49))
        assert before["hold"] == 1.40 and before["available"] == 0.0, before
        after = referrals.balance(6001, now=t0 + timedelta(hours=51))
        assert after["hold"] == 0.0 and after["available"] == 1.40, after

        matured = referrals.mature_accruals(now=t0 + timedelta(hours=51))
        assert matured >= 1
        assert db.session.get(ReferralAccrual, accrual1.id).status == "available"
        assert referrals.mature_accruals(now=t0 + timedelta(hours=51)) == 0

        # Повторный заказ спустя 100 дней: покупатель уже квалифицирован,
        # 5% начисляются и с заказа продавца tkach, источник учитывается отдельно.
        order2 = _paid_order(
            tkach_acc, 6002, 30.0,
            created_at=t0 + timedelta(days=100), paid_at=t0 + timedelta(days=100),
        )
        accrual2 = referrals.accrue_for_order(order2)
        db.session.commit()
        assert accrual2 is not None and accrual2.amount == 1.50, accrual2
        assert accrual2.source == "tkach", accrual2.source
        assert accrual2.source_owner_id == tkach_id
        later = referrals.balance(6001, now=t0 + timedelta(days=103))
        assert later["available"] == 2.90, later

        # Заказ, созданный ДО перехода по ссылке, старому покупателю не засчитывается.
        ref3 = referrals.get_or_create_profile(6101, "ref6101")
        referrals.get_or_create_profile(6102, "buyer6102")
        assert referrals.record_referral_click(6102, ref3.code) == "attributed"
        b3 = referrals.get_profile(6102)
        b3.attributed_at = t0
        b3.attribution_expires_at = t0 + timedelta(days=90)
        db.session.commit()
        old_created = _paid_order(
            admin_acc, 6102, 50.0,
            created_at=t0 - timedelta(hours=1), paid_at=t0 + timedelta(hours=1),
        )
        assert referrals.accrue_for_order(old_created) is None
        assert referrals.get_profile(6102).qualified_at is None
        assert referrals.balance(6101)["available"] == 0.0

        # Оплата за пределами 90-дневного окна не даёт бонус.
        ref4 = referrals.get_or_create_profile(6201, "ref6201")
        referrals.get_or_create_profile(6202, "buyer6202")
        assert referrals.record_referral_click(6202, ref4.code) == "attributed"
        b4 = referrals.get_profile(6202)
        b4.attributed_at = t0
        b4.attribution_expires_at = t0 + timedelta(days=90)
        db.session.commit()
        late = _paid_order(
            admin_acc, 6202, 50.0,
            created_at=t0 + timedelta(days=90, hours=1),
            paid_at=t0 + timedelta(days=90, hours=2),
        )
        assert referrals.accrue_for_order(late) is None
        assert referrals.balance(6201)["available"] == 0.0

        # Старый покупатель с уже имевшейся оплатой бонус не приносит, даже если
        # привязку выставить вручную.
        ref5 = referrals.get_or_create_profile(6301, "ref6301")
        old_buyer = referrals.get_or_create_profile(6302, "buyer6302")
        old_paid = datetime.utcnow() - timedelta(days=2)
        _paid_order(admin_acc, 6302, 20.0, created_at=old_paid, paid_at=old_paid)
        old_buyer.referred_by = "6301"
        old_buyer.attributed_at = old_paid
        old_buyer.attribution_expires_at = old_paid + timedelta(days=90)
        db.session.commit()
        another = _paid_order(
            admin_acc, 6302, 40.0,
            created_at=datetime.utcnow(), paid_at=datetime.utcnow(),
        )
        assert referrals.accrue_for_order(another) is None
        assert referrals.balance(6301)["available"] == 0.0

        # Самоприглашение не начисляется, даже если поле испорчено в БД.
        ref6 = referrals.get_or_create_profile(6401, "selfref")
        ref6.referred_by = "6401"
        db.session.commit()
        self_order = _paid_order(
            admin_acc, 6401, 40.0,
            created_at=datetime.utcnow(), paid_at=datetime.utcnow(),
        )
        assert referrals.accrue_for_order(self_order) is None

        # Счётчик приглашённых: 6002, 6102, 6202, 6302 у ref? Проверим на 6001.
        referrals.get_or_create_profile(6501, "ref6501")
        referrals.get_or_create_profile(6502, "buyer6502")
        r6 = referrals.get_profile(6501)
        assert referrals.count_invited(6501) == 0
        assert referrals.record_referral_click(6502, r6.code) == "attributed"
        assert referrals.count_invited(6501) == 1

        summary = referrals.admin_summary()
        assert summary["totals"]["gross"] >= 2.90
        assert summary["sources"]["admin"]["gross"] >= 1.40
        assert summary["sources"]["tkach"]["gross"] >= 1.50
    print("OK: 5% (1.40/1.50), холд 48 ч, источники admin/tkach, окно 90 дней, только новые и не self")


# ============================================================
# 3. СТОРНО ПРИ ВОЗВРАТЕ/ЗАМЕНЕ
# ============================================================

def test_reversal():
    with app.app_context():
        owner = _user("rev_owner")
        _ref, order, accrual = _fund_referrer(owner, 6601, 6602, order_amount=30.0)
        assert accrual.amount == 1.50 and accrual.status == "available"
        assert referrals.balance(6601)["available"] == 1.50

        before = referrals.admin_summary()["totals"]

        partial = referrals.reverse_for_order(order.id, amount=0.50, reason="частичный возврат")
        assert partial.reversed_amount == 0.50
        assert partial.net_amount == 1.00
        assert partial.status != "reversed"
        assert referrals.balance(6601)["available"] == 1.00

        rest = referrals.reverse_for_order(order.id, reason="замена аккаунта")
        assert rest.reversed_amount == 1.50
        assert rest.net_amount == 0.0
        assert rest.status == "reversed"
        assert rest.reversed_at is not None
        assert referrals.balance(6601)["available"] == 0.0
        assert referrals.accrual_history(6601)[0].status == "reversed"

        # Повторное сторно уже сторнированного ничего не ломает.
        again = referrals.reverse_for_order(order.id)
        assert again.reversed_amount == 1.50

        # В админской сводке сторнированное видно и в обороте, и в сторно.
        after = referrals.admin_summary()
        assert round(after["totals"]["gross"] - before["gross"], 2) == 0.0, (before, after["totals"])
        assert round(after["totals"]["reversed"] - before["reversed"], 2) == 1.50, (before, after["totals"])
        assert round(after["totals"]["net"] - before["net"], 2) == -1.50, (before, after["totals"])
        assert after["sources"]["admin"]["reversed"] >= 1.50

        # Сторно не отменяет квалификацию покупателя: следующий его заказ снова 5%.
        acc2 = _account(owner, price=20.0)
        now = datetime.utcnow()
        order2 = _paid_order(acc2, 6602, 20.0, created_at=now, paid_at=now)
        accrual2 = referrals.accrue_for_order(order2)
        db.session.commit()
        assert accrual2 is not None and accrual2.amount == 1.00

        assert referrals.reverse_for_order(999999) is None
        assert db.session.query(Log).filter_by(action="referral_reversal").count() >= 2
    print("OK: сторно полное и частичное, сводка, повторный заказ после сторно")


# ============================================================
# 4. ВЫВОД: МИНИМУМ, РЕЗЕРВ, РУЧНОЙ FELLBACK, ЧЕК, WEBHOOK
# ============================================================

class FakeResp:
    def __init__(self, data, status_code=200):
        self._data = data
        self.status_code = status_code

    def json(self):
        return self._data


def test_withdrawals_minimum_manual_and_cheques():
    with app.app_context():
        owner = _user("wd_owner")

        # --- минимум и ручная заявка (auto=False) ---
        _fund_referrer(owner, 7001, 7002, order_amount=500.0)
        assert referrals.balance(7001)["available"] == 25.00
        try:
            referrals.create_withdrawal(7001, 9.99, auto=False)
            raise AssertionError("вывод ниже $10 должен отклоняться")
        except ValueError as error:
            assert "Минимальная" in str(error), error
        try:
            referrals.create_withdrawal(7001, 25.01, auto=False)
            raise AssertionError("вывод больше доступного должен отклоняться")
        except ValueError as error:
            assert "Недостаточно" in str(error), error

        manual = referrals.create_withdrawal(7001, 10.0, auto=False)
        assert manual.status == referrals.WITHDRAWAL_MANUAL
        assert manual.asset == "USDT"
        assert manual.client_cheque_id.startswith("refw_")
        assert "отключена" in manual.error
        assert manual in referrals.manual_withdrawals()
        bal = referrals.balance(7001)
        assert bal["available"] == 15.00 and bal["reserved"] == 10.00, bal
        assert referrals.reject_withdrawal(manual.id, "тест") == manual
        assert manual.status == referrals.WITHDRAWAL_REJECTED
        assert referrals.balance(7001)["available"] == 25.00
        try:
            referrals.reject_withdrawal(manual.id)
            raise AssertionError("повторное отклонение должно падать")
        except ValueError:
            pass

        # Ручная выплата: деньги остаются списанными.
        manual2 = referrals.create_withdrawal(7001, 10.0, auto=False)
        referrals.mark_manual_paid(manual2.id, "перевод вручную")
        assert manual2.status == referrals.WITHDRAWAL_MANUAL_PAID
        assert manual2.completed_at is not None
        assert referrals.balance(7001)["available"] == 15.00
        assert manual2 not in referrals.manual_withdrawals()
        try:
            referrals.mark_manual_paid(manual2.id)
            raise AssertionError("повторная отметка выплаты должна падать")
        except ValueError:
            pass

        # --- авто-выпуск чека xRocket ---
        _fund_referrer(owner, 7101, 7102, order_amount=200.0)  # $10
        seen = {}

        def fake_create(**kwargs):
            seen.update(kwargs)
            return xrocket.PersonalChequeResult(
                cheque_id="chq-100",
                client_cheque_id=kwargs["client_cheque_id"],
                asset=kwargs["asset"],
                amount=f"{kwargs['amount']:.2f}",
                state="active",
                deleted=False,
                link="https://t.me/xRocket?start=chq-100",
            )

        with mock.patch.object(xrocket, "create_personal_cheque", side_effect=fake_create):
            cheque = referrals.create_withdrawal(7101, 10.0, auto=True)
        assert cheque.status == referrals.WITHDRAWAL_CHEQUE, cheque.status
        assert cheque.cheque_id == "chq-100"
        assert cheque.cheque_link == "https://t.me/xRocket?start=chq-100"
        assert seen["client_cheque_id"] == cheque.client_cheque_id
        assert seen["amount"] == 10.0 and seen["asset"] == "USDT"
        assert str(seen["target_tg_user_id"]) == "7101"
        assert referrals.balance(7101)["available"] == 0.0
        assert referrals.balance(7101)["reserved"] == 10.00

        active = xrocket.PersonalChequeResult(
            cheque_id="chq-100", client_cheque_id=cheque.client_cheque_id,
            asset="USDT", amount="10.00", state="active", deleted=False,
            link="https://t.me/xRocket?start=chq-100",
        )
        done = xrocket.PersonalChequeResult(
            cheque_id="chq-100", client_cheque_id=cheque.client_cheque_id,
            asset="USDT", amount="10.00", state="completed", deleted=False,
            link="https://t.me/xRocket?start=chq-100",
        )
        with mock.patch.object(xrocket, "get_personal_cheque", return_value=active):
            checked, error = referrals.check_withdrawal(cheque)
        assert error is None and checked.status == referrals.WITHDRAWAL_CHEQUE
        with mock.patch.object(xrocket, "get_personal_cheque", return_value=done):
            checked, error = referrals.check_withdrawal(cheque)
        assert error is None and checked.status == referrals.WITHDRAWAL_COMPLETED
        assert checked.completed_at is not None
        assert referrals.balance(7101)["available"] == 0.0
        assert referrals.active_withdrawals(7101) == []

        # --- API упал и GET не находит чек -> ручная заявка, деньги зарезервированы ---
        _fund_referrer(owner, 7201, 7202, order_amount=200.0)  # $10

        def raise_create(**kwargs):
            raise xrocket.XRocketError("ХРокет недоступен")

        with mock.patch.object(xrocket, "create_personal_cheque", side_effect=raise_create), \
                mock.patch.object(xrocket, "get_personal_cheque", return_value=None):
            fallback = referrals.create_withdrawal(7201, 10.0, auto=True)
        assert fallback.status == referrals.WITHDRAWAL_MANUAL
        assert "недоступен" in (fallback.error or "")
        assert referrals.balance(7201)["available"] == 0.0
        assert referrals.balance(7201)["reserved"] == 10.00
        # Ручная заявка не создаёт второй чек при сверке.
        with mock.patch.object(xrocket, "get_personal_cheque", return_value=None):
            for _ in range(2):
                checked, error = referrals.check_withdrawal(fallback)
                assert error is None and checked.status == referrals.WITHDRAWAL_MANUAL
        referrals.reject_withdrawal(fallback.id, "не подтверждено")
        assert referrals.balance(7201)["available"] == 10.00

        # --- создание упало, но чек всё же существует -> подхватываем по clientChequeId ---
        _fund_referrer(owner, 7301, 7302, order_amount=200.0)  # $10
        late = xrocket.PersonalChequeResult(
            cheque_id="chq-late", client_cheque_id="", asset="USDT",
            amount="10.00", state="active", deleted=False,
            link="https://t.me/xRocket?start=chq-late",
        )
        with mock.patch.object(xrocket, "create_personal_cheque", side_effect=raise_create), \
                mock.patch.object(xrocket, "get_personal_cheque", return_value=late):
            recovered = referrals.create_withdrawal(7301, 10.0, auto=True)
        assert recovered.status == referrals.WITHDRAWAL_CHEQUE
        assert recovered.cheque_id == "chq-late" and recovered.error is None

        # --- webhook персонального чека: completed + идемпотентность ---
        event = {
            "id": "evt_chq_done_1",
            "type": "personal_cheque",
            "data": {
                "chequeId": "chq-late",
                "clientChequeId": recovered.client_cheque_id,
                "asset": "USDT", "amount": "10.00", "state": "completed",
                "deleted": False,
                "links": {"telegramBotLink": "https://t.me/xRocket?start=chq-late"},
            },
        }
        result, _ = shop.handle_event(event)
        assert result == "completed", result
        assert recovered.status == referrals.WITHDRAWAL_COMPLETED
        dup, _ = shop.handle_event(event)
        assert dup == "duplicate"
        unknown, _ = shop.handle_event({
            "id": "evt_chq_unknown", "type": "personal_cheque",
            "data": {"chequeId": "nope", "clientChequeId": "nope", "state": "completed"},
        })
        assert unknown == "ignored"
        assert db.session.get(ShopWebhookEvent, "evt_chq_done_1") is not None

        # --- отмена (deleted) возвращает резерв на баланс ---
        _fund_referrer(owner, 7401, 7402, order_amount=200.0)  # $10

        def fake_create2(**kwargs):
            return xrocket.PersonalChequeResult(
                cheque_id="chq-200", client_cheque_id=kwargs["client_cheque_id"],
                asset="USDT", amount="10.00", state="active", deleted=False,
                link="https://t.me/xRocket?start=chq-200",
            )

        with mock.patch.object(xrocket, "create_personal_cheque", side_effect=fake_create2):
            cancelled = referrals.create_withdrawal(7401, 10.0, auto=True)
        assert referrals.balance(7401)["available"] == 0.0
        status = referrals.handle_cheque_event({
            "chequeId": "chq-200", "clientChequeId": cancelled.client_cheque_id,
            "state": "active", "deleted": True,
        })
        assert status == referrals.WITHDRAWAL_CANCELLED
        assert referrals.balance(7401)["available"] == 10.00
        # Вебхук completed после отмены не должен «оживлять» списанные деньги.
        assert referrals.handle_cheque_event({
            "chequeId": "chq-200", "clientChequeId": cancelled.client_cheque_id,
            "state": "completed", "deleted": False,
        }) == "ignored"
        assert db.session.get(ReferralWithdrawal, cancelled.id).status == referrals.WITHDRAWAL_CANCELLED
        assert referrals.balance(7401)["available"] == 10.00
    print("OK: минимум $10, ручной fallback, чек xRocket, сверка, webhook completed/deleted")


# ============================================================
# 5. ХУК ОПЛАТЫ В SHOP.HANDLE_EVENT
# ============================================================

def test_paid_event_creates_accrual():
    with app.app_context():
        owner = _user("hook_owner")
        now = datetime.utcnow()
        ref, _buyer = _link_buyer(8101, 8102, at=now - timedelta(minutes=10))
        account = _account(owner, price=28.0)
        order = _order(
            account, 8102, 28.0,
            created_at=now - timedelta(minutes=5),
        )
        db.session.commit()
        event = {
            "id": "evt_invoice_ref_1",
            "type": "invoice",
            "data": {
                "event": "invoice_status_changed",
                "invoice": {"clientInvoiceId": order.client_order_id, "status": "paid"},
            },
        }
        result, paid_order = shop.handle_event(event)
        assert result == "paid" and paid_order.id == order.id
        order = db.session.get(ShopOrder, order.id)
        assert order.status == ShopOrder.PAID and order.paid_at is not None
        accrual = db.session.scalar(
            db.select(ReferralAccrual).where(ReferralAccrual.order_id == order.id)
        )
        assert accrual is not None, "оплата через webhook не начислила 5%"
        assert accrual.amount == 1.40 and accrual.referrer_tg_id == "8101"
        assert accrual.source == "admin"
        # Повторный вебхук не создаёт второе начисление.
        dup, _ = shop.handle_event(event)
        assert dup == "duplicate"
        order = db.session.get(ShopOrder, order.id)
        shop._mark_paid(order)
        db.session.commit()
        assert db.session.query(ReferralAccrual).filter_by(order_id=order.id).count() == 1
        assert ref.tg_user_id == "8101"
    print("OK: оплаченный заказ через webhook начисляет 5% один раз")


# ============================================================
# 6. БОТ: /start ref_ ДО ПОДПИСКИ, ПРОФИЛЬ, ВЫВОД, КОМАНДЫ ВЛАДЕЛЬЦА
# ============================================================

TG_CALLS = []
TG_MSG = count(5000)


class FakeTGResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def json(self):
        return self._payload


def fake_tg_post(url, timeout=None, json=None, data=None, files=None, **kw):
    method = url.rsplit("/", 1)[-1]
    TG_CALLS.append({"method": method, "json": json, "data": data, "files": files})
    if method == "getMe":
        return FakeTGResponse({"ok": True, "result": {"username": "TestShopBot"}})
    if method == "getChatMember":
        return FakeTGResponse({"ok": True, "result": {"status": "member"}})
    if method == "editMessageCaption":
        return FakeTGResponse({"ok": True, "result": True})
    if method in ("answerCallbackQuery", "deleteMessage", "setMyCommands"):
        return FakeTGResponse({"ok": True, "result": True})
    return FakeTGResponse({
        "ok": True,
        "result": {"message_id": next(TG_MSG), "chat": {"id": 1}},
    })


def tg_last(method):
    for call in reversed(TG_CALLS):
        if call["method"] == method:
            return call
    return None


def tg_markup(call):
    raw = (call.get("json") or {}).get("reply_markup")
    if raw is not None:
        return raw
    data = call.get("data") or {}
    if data.get("reply_markup"):
        return json.loads(data["reply_markup"])
    return None


def tg_buttons(call):
    markup = tg_markup(call) or {}
    return [btn for row in markup.get("inline_keyboard", []) for btn in row]


def bot_text(call):
    payload = call.get("json") or {}
    return payload.get("text") or payload.get("caption") or ""


def tg_screens():
    """Экраны витрины без служебного сообщения постоянной клавиатуры."""
    out = []
    for call in TG_CALLS:
        if call["method"] not in ("sendMessage", "editMessageCaption"):
            continue
        if bot_text(call) == "Выбери раздел 👇":
            continue
        out.append(call)
    return out


def tg_last_screen():
    screens = tg_screens()
    return screens[-1] if screens else None


def test_bot_profile_withdraw_and_owner_commands():
    calls = TG_CALLS
    with app.app_context(), \
            mock.patch.object(shopbot.requests, "post", side_effect=fake_tg_post), \
            mock.patch.object(shopbot, "_photo_ref", return_value=None), \
            mock.patch.object(shopbot, "_subscription_status", return_value=False):
        owner_id = _user("bot_owner")
        # Реферер, чей код вводит новый покупатель.
        ref = referrals.get_or_create_profile(71000, "inviter")
        uid = 70010

        # 1) /start ref_<code> от неподписанного: привязка сохраняется ДО гейта.
        shopbot.handle_update({
            "message": {
                "chat": {"id": uid, "type": "private"},
                "from": {"id": uid, "username": "newbuyer"},
                "text": f"/start ref_{ref.code}",
            }
        })
        profile = referrals.get_profile(uid)
        assert profile is not None and profile.referred_by == "71000", profile
        prompt = tg_last("sendMessage")
        assert "подпишись" in bot_text(prompt).lower(), bot_text(prompt)
        assert any(b.get("callback_data") == "check_subscription" for b in tg_buttons(prompt))

    # 2) После подписки: /profile показывает ссылку, приглашённых, баланс, кнопки.
    with app.app_context(), \
            mock.patch.object(shopbot.requests, "post", side_effect=fake_tg_post), \
            mock.patch.object(shopbot, "_photo_ref", return_value=None), \
            mock.patch.object(shopbot, "_subscription_status", return_value=True):
        uid = 70010
        buyer_profile = referrals.get_profile(uid)
        assert buyer_profile is not None
        calls.clear()
        shopbot.handle_update({
            "message": {
                "chat": {"id": uid, "type": "private"},
                "from": {"id": uid, "username": "newbuyer"},
                "text": "/profile",
            }
        })
        screen = tg_last_screen()
        text = bot_text(screen)
        assert "Профиль и рефералы" in text, text
        assert f"https://t.me/TestShopBot?start=ref_{buyer_profile.code}" in text, text
        assert "Приглашено:" in text and "В холде (48 ч)" in text and "Доступно:" in text
        assert any(b.get("callback_data") == "withdraw" for b in tg_buttons(screen))
        # В постоянной клавиатуре есть «Профиль».
        assert any(
            btn.get("text", "").startswith("👤") or "Профиль" in btn.get("text", "")
            for row in shopbot.reply_keyboard()["keyboard"] for btn in row
        )

        # 3) Приглашаем второго покупателя и приносим рефереру $15 (5% от $300).
        _, _order_row, accrual = _fund_referrer(owner_id, uid, 70011, order_amount=300.0)
        assert accrual.amount == 15.00
        assert referrals.balance(uid)["available"] == 15.00

        calls.clear()
        shopbot.show_profile(uid, uid, "newbuyer")
        text = bot_text(tg_last_screen())
        assert "Приглашено: <b>1</b>" in text, text
        assert "$15.00" in text, text

        # 4) Кнопка «Вывести» -> выбор суммы -> подтверждение.
        def callback(data, message_id=777):
            return {
                "callback_query": {
                    "id": f"q_{data}",
                    "message": {"chat": {"id": uid, "type": "private"},
                                "message_id": message_id},
                    "from": {"id": uid, "username": "newbuyer"},
                    "data": data,
                }
            }

        calls.clear()
        shopbot.handle_update(callback("withdraw"))
        edit = tg_last_screen()
        assert edit is not None, [c["method"] for c in calls]
        text = bot_text(edit)
        assert "Вывод средств" in text and "$15.00" in text, text
        data_buttons = [b.get("callback_data") for b in tg_buttons(edit)]
        assert "withdraw_sum:1500" in data_buttons and "withdraw_sum:1000" in data_buttons, data_buttons

        shopbot.handle_update(callback("withdraw_sum:1000"))
        edit = tg_last_screen()
        text = bot_text(edit)
        assert "Подтверждение вывода" in text and "$10.00" in text, text
        assert any(b.get("callback_data") == "withdraw_do:1000" for b in tg_buttons(edit))

        # 5) Подтверждение: автовыплата выключена -> ручная заявка + уведомление владельцу.
        calls.clear()
        shopbot.handle_update(callback("withdraw_do:1000"))
        withdrawal = db.session.scalar(
            db.select(ReferralWithdrawal).where(ReferralWithdrawal.user_tg_id == str(uid))
        )
        assert withdrawal is not None
        assert withdrawal.amount == 10.00
        assert withdrawal.status == referrals.WITHDRAWAL_MANUAL
        assert "отключена" in (withdrawal.error or "")
        assert referrals.balance(uid)["available"] == 5.00

        owner_msg = None
        for call in calls:
            payload = call.get("json") or {}
            if call["method"] == "sendMessage" and str(payload.get("chat_id")) == "9000":
                owner_msg = payload.get("text", "")
        assert owner_msg and "Ручная заявка на вывод" in owner_msg, owner_msg
        assert f"/withdraw_paid {withdrawal.id}" in owner_msg
        assert f"/withdraw_reject {withdrawal.id}" in owner_msg

        # 6) Владелец отмечает выплату: заявка закрыта, пользователю ушло уведомление.
        calls.clear()
        shopbot.handle_update({
            "message": {
                "chat": {"id": 9000, "type": "private"},
                "from": {"id": 9000, "username": "owner"},
                "text": f"/withdraw_paid {withdrawal.id} ручной перевод",
            }
        })
        assert db.session.get(ReferralWithdrawal, withdrawal.id).status == referrals.WITHDRAWAL_MANUAL_PAID
        assert any("выполнена" in bot_text(c) for c in calls if c["method"] == "sendMessage")
        assert any(
            (c.get("json") or {}).get("chat_id") == str(uid)
            for c in calls if c["method"] == "sendMessage"
        )

        # 7) Чужая команда не работает.
        calls.clear()
        shopbot.handle_update({
            "message": {
                "chat": {"id": uid, "type": "private"},
                "from": {"id": uid, "username": "newbuyer"},
                "text": "/referrals",
            }
        })
        assert any("только владельцу" in bot_text(c) for c in calls if c["method"] == "sendMessage")

        # 8) Владелец сторнирует часть бонуса по заказу: /reverse <order> 5 причина.
        calls.clear()
        shopbot.handle_update({
            "message": {
                "chat": {"id": 9000, "type": "private"},
                "from": {"id": 9000, "username": "owner"},
                "text": f"/reverse {_order_row.id} 5 возврат части",
            }
        })
        refreshed = db.session.scalar(
            db.select(ReferralAccrual).where(ReferralAccrual.order_id == _order_row.id)
        )
        assert refreshed.reversed_amount == 5.00 and refreshed.net_amount == 10.00, refreshed
        assert any("сторнирован" in bot_text(c) for c in calls if c["method"] == "sendMessage")
        # Доступно = 10.00 - 10.00 (выплачено) = 0; в минус не уходит.
        assert referrals.balance(uid)["available"] == 0.0
    print("OK: бот — ref до подписки, профиль, вывод, ручная заявка, команды владельца")


if __name__ == "__main__":
    test_attribution_and_link()
    test_accrual_hold_sources_and_window()
    test_reversal()
    test_withdrawals_minimum_manual_and_cheques()
    test_paid_event_creates_accrual()
    test_bot_profile_withdraw_and_owner_commands()
    print("\nPASS: реферальная программа — все проверки прошли")
