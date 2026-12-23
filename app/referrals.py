"""Реферальная программа витрины.

Правила:
  * 5% с каждого оплаченного заказа приглашённого покупателя;
  * холд 48 часов, затем сумма доступна к выводу;
  * только новые покупатели, первая ссылка закрепляется на 90 дней;
  * самоприглашения и старые заказы не считаются;
  * вывод от 10 USDT персональным чеком xRocket из кошелька владельца;
  * если API не подтвердил чек — ручная заявка администратору;
  * источник комиссии (admin/tkach) хранится отдельно от суммы заказа.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

import requests
from flask import current_app
from sqlalchemy import select

from app import db, xrocket
from app.models import (
    Account,
    Log,
    ReferralAccrual,
    ReferralProfile,
    ReferralWithdrawal,
    ShopOrder,
    User,
)

# Статусы заявки на вывод.
WITHDRAWAL_PENDING = "pending"          # только что создана, чек ещё не запрошен/в процессе
WITHDRAWAL_CHEQUE = "cheque_active"     # чек выпущен, ждёт активации получателем
WITHDRAWAL_COMPLETED = "completed"      # чек погашен
WITHDRAWAL_MANUAL = "manual"            # ручная заявка администратору
WITHDRAWAL_MANUAL_PAID = "manual_paid"  # админ отметил ручную выплату
WITHDRAWAL_REJECTED = "rejected"        # ручная заявка отклонена
WITHDRAWAL_CANCELLED = "cancelled"      # чек отменён xRocket, деньги вернулись

RELEASED_STATUSES = (WITHDRAWAL_CANCELLED, WITHDRAWAL_REJECTED)
PAID_STATUSES = (WITHDRAWAL_CHEQUE, WITHDRAWAL_COMPLETED, WITHDRAWAL_MANUAL_PAID)
MANUAL_STATUSES = (WITHDRAWAL_PENDING, WITHDRAWAL_MANUAL)


def _now():
    return datetime.utcnow()


def _money(value):
    """Деньги в USDT с точностью до цента (без float-хвостов)."""
    return float(
        Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    )


def _config_float(name, default):
    try:
        return float(current_app.config.get(name, default))
    except (TypeError, ValueError):
        return float(default)


def rate():
    return _config_float("REFERRAL_RATE", 0.05)


def hold_hours():
    return _config_float("REFERRAL_HOLD_HOURS", 48)


def attribution_days():
    return _config_float("REFERRAL_ATTRIBUTION_DAYS", 90)


def min_withdrawal():
    return _money(_config_float("REFERRAL_MIN_WITHDRAWAL", 10.0))


# ============================================================
# ПРОФИЛИ И АТРИБУЦИЯ
# ============================================================

def _new_code():
    for _ in range(30):
        code = secrets.token_hex(4)
        exists = db.session.scalar(
            select(ReferralProfile.tg_user_id).where(ReferralProfile.code == code).limit(1)
        )
        if exists is None:
            return code
    raise RuntimeError("Не удалось подобрать уникальный реферальный код")


def _ensure_profile(tg_user_id, username=None):
    tg = str(tg_user_id).strip()
    profile = db.session.get(ReferralProfile, tg)
    if profile is None:
        profile = ReferralProfile(
            tg_user_id=tg,
            code=_new_code(),
            username=(username or "")[:64] or None,
        )
        db.session.add(profile)
        db.session.flush()
    elif username and profile.username != username:
        profile.username = username[:64]
    return profile


def get_or_create_profile(tg_user_id, username=None):
    profile = _ensure_profile(tg_user_id, username)
    db.session.commit()
    return profile


def get_profile(tg_user_id):
    if tg_user_id is None:
        return None
    return db.session.get(ReferralProfile, str(tg_user_id))


def has_paid_order(tg_user_id, *, exclude_order_id=None):
    conditions = [
        ShopOrder.tg_user_id == str(tg_user_id),
        ShopOrder.paid_at.is_not(None),
    ]
    if exclude_order_id is not None:
        conditions.append(ShopOrder.id != exclude_order_id)
    return db.session.scalar(select(ShopOrder.id).where(*conditions).limit(1)) is not None


def record_referral_click(tg_user_id, code, username=None):
    """Фиксирует переход по /start ref_<code>.

    Возвращает: invalid / self / existing_buyer / attributed / already /
    locked (первая ссылка ещё действует) / qualified (уже покупал по другой).
    """
    tg = str(tg_user_id or "").strip()
    code = (code or "").strip().lower()
    if not tg or not code:
        return "invalid"
    referrer = db.session.scalar(
        select(ReferralProfile).where(ReferralProfile.code == code)
    )
    if referrer is None:
        return "invalid"
    if str(referrer.tg_user_id) == tg:
        return "self"
    # Взаимные приглашения A <-> B не даём: иначе оба получали бы 5%.
    if referrer.referred_by and str(referrer.referred_by) == tg:
        return "cycle"

    now = _now()
    buyer = _ensure_profile(tg, username)
    if has_paid_order(tg):
        db.session.commit()
        return "existing_buyer"
    if buyer.referred_by:
        if buyer.referred_by == str(referrer.tg_user_id):
            db.session.commit()
            return "already"
        if buyer.qualified_at is not None:
            db.session.commit()
            return "qualified"
        if buyer.attribution_expires_at and buyer.attribution_expires_at > now:
            db.session.commit()
            return "locked"
        # Первая ссылка истекла, а покупатель так и не купил — можно привязать новую.

    buyer.referred_by = str(referrer.tg_user_id)
    buyer.attributed_at = now
    buyer.attribution_expires_at = now + timedelta(days=attribution_days())
    buyer.qualified_at = None
    db.session.add(Log(
        user_id=None, username="system", action="referral_attribution",
        target=tg, details=f"ref={referrer.code} referrer={referrer.tg_user_id}",
    ))
    db.session.commit()
    return "attributed"


def count_invited(tg_user_id):
    if tg_user_id is None:
        return 0
    from sqlalchemy import func

    return int(db.session.scalar(
        select(func.count()).select_from(ReferralProfile).where(
            ReferralProfile.referred_by == str(tg_user_id)
        )
    ) or 0)


# ============================================================
# НАЧИСЛЕНИЯ И БАЛАНС
# ============================================================

def mature_accruals(now=None, *, commit=True):
    """Переводит `hold` -> `available` после 48 часов. Возвращает число строк."""
    current = now or _now()
    rows = db.session.scalars(
        select(ReferralAccrual).where(
            ReferralAccrual.status == "hold",
            ReferralAccrual.hold_until <= current,
        )
    ).all()
    for accrual in rows:
        accrual.status = "available"
        accrual.updated_at = current
    if rows and commit:
        db.session.commit()
    return len(rows)


def balance(tg_user_id, now=None):
    """Баланс реферера: в холде, доступно (сырое и неотрицательное)."""
    tg = str(tg_user_id)
    current = now or _now()
    rows = db.session.scalars(
        select(ReferralAccrual).where(
            ReferralAccrual.referrer_tg_id == tg,
            ReferralAccrual.status != "reversed",
        )
    ).all()
    hold = 0.0
    matured = 0.0
    for accrual in rows:
        net = accrual.net_amount
        if accrual.hold_until > current:
            hold += net
        else:
            matured += net
    withdrawals = db.session.scalars(
        select(ReferralWithdrawal).where(
            ReferralWithdrawal.user_tg_id == tg,
            ReferralWithdrawal.status.notin_(RELEASED_STATUSES),
        )
    ).all()
    reserved = sum(float(w.amount or 0) for w in withdrawals)
    hold = _money(max(0.0, hold))
    matured = _money(max(0.0, matured))
    reserved = _money(max(0.0, reserved))
    raw = _money(matured - reserved)
    return {
        "hold": hold,
        "available": max(0.0, raw),
        "available_raw": raw,
        "reserved": reserved,
        "matured": matured,
    }


def accrual_history(tg_user_id, limit=10):
    return db.session.scalars(
        select(ReferralAccrual)
        .where(ReferralAccrual.referrer_tg_id == str(tg_user_id))
        .order_by(ReferralAccrual.id.desc())
        .limit(limit)
    ).all()


def withdrawal_history(tg_user_id, limit=10):
    return db.session.scalars(
        select(ReferralWithdrawal)
        .where(ReferralWithdrawal.user_tg_id == str(tg_user_id))
        .order_by(ReferralWithdrawal.id.desc())
        .limit(limit)
    ).all()


def active_withdrawals(tg_user_id):
    return db.session.scalars(
        select(ReferralWithdrawal)
        .where(
            ReferralWithdrawal.user_tg_id == str(tg_user_id),
            ReferralWithdrawal.status.in_(
                (WITHDRAWAL_PENDING, WITHDRAWAL_MANUAL, WITHDRAWAL_CHEQUE)
            ),
        )
        .order_by(ReferralWithdrawal.id.desc())
    ).all()


def accrual_source(account):
    """(source, source_owner_id) для расхода комиссии по продаже аккаунта."""
    owner_id = getattr(account, "created_by", None) if account is not None else None
    owner = db.session.get(User, owner_id) if owner_id else None
    if owner is not None:
        source = "admin" if owner.role == "admin" else (owner.username or f"user{owner.id}")
        return source, owner.id
    return "unknown", owner_id


def accrue_for_order(order, now=None):
    """Создаёт начисление 5% за оплаченный заказ (ровно один раз на заказ)."""
    if order is None or not order.tg_user_id:
        return None
    existing = db.session.scalar(
        select(ReferralAccrual).where(ReferralAccrual.order_id == order.id)
    )
    if existing is not None:
        return existing

    buyer_tg = str(order.tg_user_id)
    buyer = db.session.get(ReferralProfile, buyer_tg)
    if buyer is None or not buyer.referred_by or str(buyer.referred_by) == buyer_tg:
        return None

    paid_at = order.paid_at or _now()
    if buyer.qualified_at is None:
        # Первая покупка должна уложиться в 90-дневное окно после перехода по ссылке.
        if not buyer.attribution_expires_at or paid_at > buyer.attribution_expires_at:
            return None
        # Заказ, созданный до перехода по ссылке, старым покупателям не засчитываем.
        if (
            buyer.attributed_at is not None
            and order.created_at is not None
            and order.created_at < buyer.attributed_at
        ):
            return None
        # Только новый покупатель: до этой оплаты у него не должно быть других оплат.
        if has_paid_order(buyer_tg, exclude_order_id=order.id):
            return None
        buyer.qualified_at = paid_at

    amount = _money(float(order.amount or 0) * rate())
    if amount <= 0:
        return None

    account = db.session.get(Account, order.account_id) if order.account_id else None
    source, source_owner_id = accrual_source(account)
    hold_until = paid_at + timedelta(hours=hold_hours())
    accrual = ReferralAccrual(
        order_id=order.id,
        referrer_tg_id=str(buyer.referred_by),
        buyer_tg_id=buyer_tg,
        order_amount=float(order.amount or 0),
        rate=rate(),
        amount=amount,
        source=source,
        source_owner_id=source_owner_id,
        status="hold",
        hold_until=hold_until,
    )
    db.session.add(accrual)
    db.session.add(Log(
        user_id=None, username="system", action="referral_accrual",
        target=str(order.id),
        details=f"referrer={accrual.referrer_tg_id} amount={amount:.2f} source={source}",
    ))
    return accrual


def reverse_for_order(order_id, *, amount=None, reason="", commit=True, now=None):
    """Сторно начисления при возврате/замене (полное или частичное)."""
    accrual = db.session.scalar(
        select(ReferralAccrual).where(ReferralAccrual.order_id == int(order_id))
    )
    if accrual is None:
        return None
    net = accrual.net_amount
    if net <= 0:
        return accrual
    current = now or _now()
    to_reverse = net if amount is None else min(net, _money(amount))
    if to_reverse <= 0:
        return accrual
    accrual.reversed_amount = _money(float(accrual.reversed_amount or 0) + to_reverse)
    accrual.updated_at = current
    if accrual.reversed_amount >= float(accrual.amount) - 0.001:
        accrual.status = "reversed"
        accrual.reversed_at = current
    accrual.reverse_reason = (reason or "возврат/замена")[:255]
    db.session.add(Log(
        user_id=None, username="system", action="referral_reversal",
        target=str(order_id),
        details=f"reversed={to_reverse:.2f} reason={accrual.reverse_reason}",
    ))
    if commit:
        db.session.commit()
    return accrual


# ============================================================
# ВЫВОД СРЕДСТВ
# ============================================================

def _safe_get(client_cheque_id):
    """GET чека по clientChequeId. Возвращает (result|None, error|None)."""
    try:
        return xrocket.get_personal_cheque(client_cheque_id=client_cheque_id), None
    except Exception as error:  # noqa: BLE001 — сеть/токен/лимиты не должны ронять бота
        current_app.logger.warning(
            "проверка чека %s не удалась: %s", client_cheque_id, error
        )
        return None, str(error)


def _apply_cheque(withdrawal, result, now=None):
    current = now or _now()
    if result.cheque_id:
        withdrawal.cheque_id = str(result.cheque_id)[:64]
    if result.link:
        withdrawal.cheque_link = str(result.link)[:255]
    if result.deleted or result.state in ("cancelled", "canceled"):
        withdrawal.status = WITHDRAWAL_CANCELLED
        withdrawal.note = "чек отменён xRocket"
        return
    if result.state == "completed":
        withdrawal.status = WITHDRAWAL_COMPLETED
        withdrawal.completed_at = withdrawal.completed_at or current
        withdrawal.error = None
        return
    # state == active или неизвестен, но чек существует
    if withdrawal.status not in (WITHDRAWAL_COMPLETED, WITHDRAWAL_MANUAL_PAID):
        withdrawal.status = WITHDRAWAL_CHEQUE
        withdrawal.error = None


def create_withdrawal(user_tg_id, amount, *, auto=None, now=None):
    """Создаёт заявку на вывод и пытается выпустить персональный чек xRocket.

    Если API не подтвердил выпуск — заявка остаётся ручной (`manual`),
    сумма зарезервирована, повторный чек автоматически не создаётся.
    """
    tg = str(user_tg_id or "").strip()
    if not tg:
        raise ValueError("Не указан Telegram ID")
    current = now or _now()
    try:
        value = _money(amount)
    except Exception as error:  # noqa: BLE001 — Decimal/float могут не распарсить
        raise ValueError("Некорректная сумма вывода") from error
    asset = (current_app.config.get("XROCKET_ASSET") or "USDT").upper()
    minimum = min_withdrawal()
    if value <= 0:
        raise ValueError("Сумма вывода должна быть больше нуля")
    if value + 0.001 < minimum:
        raise ValueError(
            f"Минимальная сумма вывода — {minimum:.2f} {asset}"
        )

    bal = balance(tg, now=current)
    if value > bal["available_raw"] + 0.001:
        raise ValueError(
            f"Недостаточно доступных средств. Доступно: {bal['available']:.2f} {asset}"
        )

    withdrawal = ReferralWithdrawal(
        user_tg_id=tg,
        amount=value,
        asset=asset,
        client_cheque_id=f"refw_{secrets.token_hex(12)}",
        status=WITHDRAWAL_PENDING,
    )
    db.session.add(withdrawal)
    db.session.flush()

    if auto is None:
        auto = bool(current_app.config.get("REFERRAL_AUTO_PAYOUTS", False)) and bool(
            (current_app.config.get("XROCKET_API_TOKEN") or "").strip()
        )
    if not auto:
        withdrawal.status = WITHDRAWAL_MANUAL
        withdrawal.error = "Автовыплата отключена или не настроен токен xRocket"
        db.session.add(Log(
            user_id=None, username="system", action="referral_withdrawal_manual",
            target=str(withdrawal.id), details=withdrawal.error,
        ))
        db.session.commit()
        return withdrawal

    # Резервируем сумму и сохраняем clientChequeId ДО обращения к xRocket:
    # если процесс упадёт во время запроса, заявка и ключ идемпотентности
    # останутся в БД, а balance() уже не даст потратить эти деньги дважды.
    db.session.commit()

    result = None
    error_text = None
    try:
        result = xrocket.create_personal_cheque(
            client_cheque_id=withdrawal.client_cheque_id,
            amount=value,
            asset=asset,
            target_tg_user_id=tg,
            description=f"Реферальные начисления, вывод #{withdrawal.id}",
        )
    except xrocket.XRocketError as error:
        error_text = str(error)
        # При любом отказе сначала сверяемся по clientChequeId: чек мог успеть создаться.
        found, check_error = _safe_get(withdrawal.client_cheque_id)
        if found is not None:
            result = found
        elif check_error:
            error_text = f"{error_text}; проверка статуса: {check_error}"
    except requests.RequestException as error:
        error_text = str(error)
        found, check_error = _safe_get(withdrawal.client_cheque_id)
        if found is not None:
            result = found
        elif check_error:
            error_text = f"{error_text}; проверка статуса: {check_error}"
    except Exception as error:  # noqa: BLE001 — неожиданный сбой API не должен терять заявку
        error_text = str(error)
        found, check_error = _safe_get(withdrawal.client_cheque_id)
        if found is not None:
            result = found
        elif check_error:
            error_text = f"{error_text}; проверка статуса: {check_error}"

    if result is not None:
        _apply_cheque(withdrawal, result, now=current)
        withdrawal.error = None
        db.session.add(Log(
            user_id=None, username="system", action="referral_withdrawal_cheque",
            target=str(withdrawal.id),
            details=f"cheque={withdrawal.cheque_id} state={result.state} amount={value:.2f}",
        ))
    else:
        withdrawal.status = WITHDRAWAL_MANUAL
        withdrawal.error = (error_text or "xRocket не подтвердил выпуск чека")[:1000]
        db.session.add(Log(
            user_id=None, username="system", action="referral_withdrawal_manual",
            target=str(withdrawal.id), details=withdrawal.error,
        ))
    db.session.commit()
    return withdrawal


def check_withdrawal(withdrawal, now=None):
    """Сверяет заявку с xRocket по clientChequeId.

    Возвращает (withdrawal, error|None). Ничего не создаёт повторно.
    """
    if withdrawal is None:
        return None, "Заявка не найдена"
    if isinstance(withdrawal, int):
        withdrawal = db.session.get(ReferralWithdrawal, withdrawal)
        if withdrawal is None:
            return None, "Заявка не найдена"
    if withdrawal.status in (
        WITHDRAWAL_MANUAL_PAID, WITHDRAWAL_REJECTED, WITHDRAWAL_COMPLETED,
        WITHDRAWAL_CANCELLED,
    ):
        return withdrawal, None

    result, error = _safe_get(withdrawal.client_cheque_id)
    if error:
        return withdrawal, error
    if result is None:
        return withdrawal, None

    current = now or _now()
    old_status = withdrawal.status
    _apply_cheque(withdrawal, result, now=current)
    if old_status == WITHDRAWAL_MANUAL and withdrawal.status == WITHDRAWAL_CHEQUE:
        withdrawal.error = None
    if withdrawal.status != old_status:
        db.session.add(Log(
            user_id=None, username="system", action="referral_withdrawal_check",
            target=str(withdrawal.id),
            details=f"{old_status} -> {withdrawal.status} state={result.state}",
        ))
    db.session.commit()
    return withdrawal, None


def reconcile_withdrawals(limit=20):
    """Периодическая сверка: обновляет статусы чеков и ручных заявок."""
    changed = mature_accruals(commit=True)
    if not (current_app.config.get("XROCKET_API_TOKEN") or "").strip():
        return changed
    rows = db.session.scalars(
        select(ReferralWithdrawal)
        .where(ReferralWithdrawal.status.in_(
            (WITHDRAWAL_PENDING, WITHDRAWAL_MANUAL, WITHDRAWAL_CHEQUE)
        ))
        .order_by(ReferralWithdrawal.id.asc())
        .limit(limit)
    ).all()
    for withdrawal in rows:
        old = withdrawal.status
        try:
            check_withdrawal(withdrawal)
        except Exception as error:  # noqa: BLE001 — сверка не должна ронять воркер
            current_app.logger.warning(
                "сверка вывода #%s не удалась: %s", withdrawal.id, error
            )
            continue
        if withdrawal.status != old:
            changed += 1
    return changed


def manual_withdrawals(limit=10):
    return db.session.scalars(
        select(ReferralWithdrawal)
        .where(ReferralWithdrawal.status.in_(
            (WITHDRAWAL_PENDING, WITHDRAWAL_MANUAL)
        ))
        .order_by(ReferralWithdrawal.id.desc())
        .limit(limit)
    ).all()


def mark_manual_paid(withdrawal_id, note=None, now=None):
    withdrawal = db.session.get(ReferralWithdrawal, int(withdrawal_id))
    if withdrawal is None:
        raise LookupError("Заявка не найдена")
    if withdrawal.status not in (WITHDRAWAL_MANUAL, WITHDRAWAL_PENDING):
        raise ValueError("Заявка уже обработана или чек уже выпущен")
    current = now or _now()
    withdrawal.status = WITHDRAWAL_MANUAL_PAID
    withdrawal.completed_at = current
    withdrawal.note = (note or "выплачено вручную администратором")[:1000]
    db.session.add(Log(
        user_id=None, username="system", action="referral_withdrawal_manual_paid",
        target=str(withdrawal.id), details=f"amount={withdrawal.amount:.2f}",
    ))
    db.session.commit()
    return withdrawal


def reject_withdrawal(withdrawal_id, note=None, now=None):
    withdrawal = db.session.get(ReferralWithdrawal, int(withdrawal_id))
    if withdrawal is None:
        raise LookupError("Заявка не найдена")
    if withdrawal.status not in (WITHDRAWAL_MANUAL, WITHDRAWAL_PENDING):
        raise ValueError("Заявка уже обработана или чек уже выпущен")
    current = now or _now()
    withdrawal.status = WITHDRAWAL_REJECTED
    withdrawal.note = (note or "отклонено администратором")[:1000]
    withdrawal.updated_at = current
    db.session.add(Log(
        user_id=None, username="system", action="referral_withdrawal_rejected",
        target=str(withdrawal.id), details=f"amount={withdrawal.amount:.2f}",
    ))
    db.session.commit()
    return withdrawal


def handle_cheque_event(data, now=None):
    """Обновляет заявку по webhook xRocket о персональном чеке."""
    if not isinstance(data, dict):
        return "ignored"
    client_id = str(data.get("clientChequeId") or "").strip()
    cheque_id = str(data.get("chequeId") or data.get("id") or "").strip()
    withdrawal = None
    if client_id:
        withdrawal = db.session.scalar(
            select(ReferralWithdrawal).where(
                ReferralWithdrawal.client_cheque_id == client_id
            )
        )
    if withdrawal is None and cheque_id:
        withdrawal = db.session.scalar(
            select(ReferralWithdrawal).where(ReferralWithdrawal.cheque_id == cheque_id)
        )
    if withdrawal is None:
        return "ignored"
    if withdrawal.status in (
        WITHDRAWAL_MANUAL_PAID, WITHDRAWAL_REJECTED, WITHDRAWAL_CANCELLED
    ):
        return "ignored"

    state = str(data.get("state") or data.get("status") or "").lower()
    deleted = bool(data.get("deleted"))
    links = data.get("links") or {}
    link = str(links.get("telegramBotLink") or links.get("telegramMiniAppLink") or "")
    if cheque_id:
        withdrawal.cheque_id = cheque_id[:64]
    if link:
        withdrawal.cheque_link = link[:255]

    current = now or _now()
    old_status = withdrawal.status
    if deleted or state in ("cancelled", "canceled"):
        withdrawal.status = WITHDRAWAL_CANCELLED
        withdrawal.note = "чек отменён xRocket"
    elif state == "completed":
        withdrawal.status = WITHDRAWAL_COMPLETED
        withdrawal.completed_at = withdrawal.completed_at or current
        withdrawal.error = None
    elif state == "active":
        if withdrawal.status != WITHDRAWAL_COMPLETED:
            withdrawal.status = WITHDRAWAL_CHEQUE
            withdrawal.error = None
    else:
        return "ignored"

    if withdrawal.status != old_status:
        db.session.add(Log(
            user_id=None, username="system", action="referral_cheque_webhook",
            target=str(withdrawal.id),
            details=f"{old_status} -> {withdrawal.status} state={state} deleted={deleted}",
        ))
    db.session.commit()
    return withdrawal.status


# ============================================================
# СВОДКА ДЛЯ АДМИНА
# ============================================================

def admin_summary(now=None):
    """Итоги по источникам комиссии (admin/tkach) и выплатам."""
    current = now or _now()
    rows = db.session.scalars(select(ReferralAccrual)).all()
    sources = {}
    totals = {"gross": 0.0, "reversed": 0.0, "net": 0.0, "hold": 0.0, "available": 0.0,
              "count": 0}
    for accrual in rows:
        key = accrual.source or "unknown"
        item = sources.setdefault(key, {
            "source": key, "gross": 0.0, "reversed": 0.0, "net": 0.0,
            "hold": 0.0, "available": 0.0, "count": 0,
        })
        gross = float(accrual.amount or 0)
        reversed_amount = float(accrual.reversed_amount or 0)
        net = accrual.net_amount
        item["gross"] += gross
        item["reversed"] += reversed_amount
        item["net"] += net
        item["count"] += 1
        totals["gross"] += gross
        totals["reversed"] += reversed_amount
        totals["net"] += net
        totals["count"] += 1
        if accrual.hold_until > current:
            item["hold"] += net
            totals["hold"] += net
        else:
            item["available"] += net
            totals["available"] += net
    for item in sources.values():
        for field in ("gross", "reversed", "net", "hold", "available"):
            item[field] = _money(item[field])
    for field in ("gross", "reversed", "net", "hold", "available"):
        totals[field] = _money(totals[field])

    withdrawals = db.session.scalars(select(ReferralWithdrawal)).all()
    counts = {"manual": 0, "cheque": 0, "paid": 0, "released": 0}
    paid_total = 0.0
    reserved_total = 0.0
    for withdrawal in withdrawals:
        amount = float(withdrawal.amount or 0)
        if withdrawal.status in (WITHDRAWAL_PENDING, WITHDRAWAL_MANUAL):
            counts["manual"] += 1
            reserved_total += amount
        elif withdrawal.status == WITHDRAWAL_CHEQUE:
            counts["cheque"] += 1
            reserved_total += amount
        elif withdrawal.status in (WITHDRAWAL_COMPLETED, WITHDRAWAL_MANUAL_PAID):
            counts["paid"] += 1
            paid_total += amount
        else:
            counts["released"] += 1
    return {
        "sources": sources,
        "totals": totals,
        "withdrawals": {
            "counts": counts,
            "paid": _money(paid_total),
            "reserved": _money(reserved_total),
        },
    }
