"""Кнопки автоматической регистрации в карточке аккаунта."""
from __future__ import annotations

from flask import Blueprint, current_app, jsonify
from flask_login import current_user, login_required

from app import bob, db, registration
from app.models import Account

bp = Blueprint("reg_views", __name__)


def _can_manage(account):
    if account.created_by == current_user.id:
        return True
    return current_user.role == "admin" or bool(current_user.can_edit_others)


def _get(acc_id):
    account = db.session.get(Account, acc_id)
    if account is None:
        return None, (jsonify(ok=False, error="Аккаунт не найден"), 404)
    if not _can_manage(account):
        return None, (jsonify(ok=False, error="Нет прав"), 403)
    return account, None


def _state_payload(account):
    return {
        "state": account.reg_state or "",
        "label": registration.LABELS.get(account.reg_state or "", ""),
        "error": account.reg_error or "",
        "task": account.agent_task or "",
        "profile_id": account.adspower_profile_id or "",
        "phone": account.sms_phone or "",
        "code": account.sms_code or "",
        "price": account.sms_price or "",
        "nick": account.nick or "",
        "has_link2": bool(registration.latest_login_link(account)),
        "attempts": account.reg_attempts or 0,
    }


@bp.route("/account/<int:acc_id>/reg/state")
@login_required
def state(acc_id):
    account, error = _get(acc_id)
    if error:
        return error
    return jsonify(ok=True, **_state_payload(account))


@bp.route("/account/<int:acc_id>/reg/start", methods=["POST"])
@login_required
def start(acc_id):
    """Создать профиль и начать регистрацию."""
    account, error = _get(acc_id)
    if error:
        return error

    try:
        profile_id = registration.start_registration(account)
    except registration.RegError as problem:
        return jsonify(ok=False, error=str(problem)), 400
    except Exception as problem:  # noqa: BLE001
        current_app.logger.exception("reg start failed")
        return jsonify(ok=False, error=str(problem)), 500

    return jsonify(ok=True, profile_id=profile_id, **_state_payload(account))


@bp.route("/account/<int:acc_id>/reg/login", methods=["POST"])
@login_required
def login(acc_id):
    """Купить номер и поручить агенту вход."""
    account, error = _get(acc_id)
    if error:
        return error

    try:
        number = registration.start_login(account)
    except registration.RegError as problem:
        return jsonify(ok=False, error=str(problem)), 400
    except Exception as problem:  # noqa: BLE001
        current_app.logger.exception("reg login failed")
        return jsonify(ok=False, error=str(problem)), 500

    return jsonify(ok=True, number=number, **_state_payload(account))


@bp.route("/account/<int:acc_id>/reg/cancel-number", methods=["POST"])
@login_required
def cancel_number(acc_id):
    account, error = _get(acc_id)
    if error:
        return error
    ok = registration.cancel_number(account)
    return jsonify(ok=ok, **_state_payload(account))


@bp.route("/account/<int:acc_id>/reg/reset", methods=["POST"])
@login_required
def reset(acc_id):
    """Сбросить состояние регистрации (начать заново)."""
    account, error = _get(acc_id)
    if error:
        return error

    account.reg_state = None
    account.reg_error = None
    account.agent_task = None
    account.agent_result = None
    db.session.commit()
    return jsonify(ok=True, **_state_payload(account))


@bp.route("/reg/balance")
@login_required
def balance():
    """Баланс bob-sms для карточки."""
    if not bob.configured():
        return jsonify(ok=False, error="bob-sms не настроен")
    try:
        value = bob.balance()
    except bob.BobError as error:
        return jsonify(ok=False, error=str(error)), 502
    return jsonify(ok=True, balance=value)