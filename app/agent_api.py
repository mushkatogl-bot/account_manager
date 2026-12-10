"""API для агента на ПК.

Агент — маленькая программа, которая живёт на компьютере владельца рядом
с AdsPower. Она забирает задачи (зарегистрировать / войти), открывает
профиль через Playwright и отчитывается.

Авторизация: заголовок ``X-Agent-Token`` со значением ``AGENT_TOKEN``
из окружения. Без токена эндпоинты закрыты.
"""
from __future__ import annotations

import time
from datetime import datetime

from flask import Blueprint, current_app, jsonify, request

from app import bob, db, registration
from app.models import Account, Log

bp = Blueprint("agent_api", __name__, url_prefix="/agent")


def _authorized():
    expected = (current_app.config.get("AGENT_TOKEN") or "").strip()
    if not expected:
        return False
    given = (request.headers.get("X-Agent-Token") or "").strip()
    return bool(given) and given == expected


def _deny():
    return jsonify(ok=False, error="нет доступа: проверьте AGENT_TOKEN"), 403


@bp.route("/ping", methods=["GET", "POST"])
def ping():
    """Проверка связи: агент жив, сервер отвечает."""
    if not _authorized():
        return _deny()
    return jsonify(ok=True, time=datetime.utcnow().isoformat(timespec="seconds"))


@bp.route("/task", methods=["GET", "POST"])
def task():
    """Агент спрашивает: есть работа?"""
    if not _authorized():
        return _deny()

    payload = registration.take_task()
    if payload is None:
        return jsonify(ok=True, task=None)

    # Отмечаем, что задача взята — чтобы не выдать её дважды.
    account = db.session.get(Account, payload["account_id"])
    if account is not None:
        account.agent_task_at = datetime.utcnow()
        db.session.commit()

    return jsonify(ok=True, task=payload)


@bp.route("/report", methods=["POST"])
def report():
    """Агент отчитался: получилось или нет."""
    if not _authorized():
        return _deny()

    data = request.get_json(silent=True) or {}
    try:
        account_id = int(data.get("account_id") or 0)
    except (TypeError, ValueError):
        return jsonify(ok=False, error="плохой account_id"), 400

    account = db.session.get(Account, account_id)
    if account is None:
        return jsonify(ok=False, error="аккаунт не найден"), 404

    task = str(data.get("task") or "").strip()
    ok = bool(data.get("ok"))
    message = str(data.get("message") or "")[:500]
    code = str(data.get("code") or "")

    try:
        registration.agent_report(account, task, ok, message, code)
    except Exception as error:  # noqa: BLE001
        current_app.logger.exception("agent report failed")
        return jsonify(ok=False, error=str(error)), 500

    return jsonify(ok=True, state=account.reg_state)


@bp.route("/code", methods=["POST"])
def code():
    """Агент спрашивает код из СМС (сервер сам опрашивает bob)."""
    if not _authorized():
        return _deny()

    data = request.get_json(silent=True) or {}
    try:
        account_id = int(data.get("account_id") or 0)
    except (TypeError, ValueError):
        return jsonify(ok=False, error="плохой account_id"), 400

    account = db.session.get(Account, account_id)
    if account is None:
        return jsonify(ok=False, error="аккаунт не найден"), 404
    if not account.sms_order_id:
        return jsonify(ok=False, error="номер не куплен"), 400

    status, sms_code, full = bob.get_code(account.sms_order_id)
    if status == "received":
        account.sms_code = sms_code
        db.session.commit()
        return jsonify(ok=True, status="received", code=sms_code, full=full)
    if status == "error":
        return jsonify(ok=False, error=full or "ошибка bob"), 502
    return jsonify(ok=True, status="wait")


@bp.route("/new-code", methods=["POST"])
def new_code():
    """Просит bob прислать ещё одно СМС (для 2FA)."""
    if not _authorized():
        return _deny()

    data = request.get_json(silent=True) or {}
    try:
        account_id = int(data.get("account_id") or 0)
    except (TypeError, ValueError):
        return jsonify(ok=False, error="плохой account_id"), 400

    account = db.session.get(Account, account_id)
    if account is None:
        return jsonify(ok=False, error="аккаунт не найден"), 404
    if not account.sms_order_id:
        return jsonify(ok=False, error="номер не куплен"), 400

    if not bob.request_new_code(account.sms_order_id):
        return jsonify(ok=False, error="bob не дал новый код"), 502
    account.sms_code = None
    db.session.commit()
    return jsonify(ok=True)


@bp.route("/cancel", methods=["POST"])
def cancel():
    """Отменяет номер (деньги вернутся)."""
    if not _authorized():
        return _deny()

    data = request.get_json(silent=True) or {}
    try:
        account_id = int(data.get("account_id") or 0)
    except (TypeError, ValueError):
        return jsonify(ok=False, error="плохой account_id"), 400

    account = db.session.get(Account, account_id)
    if account is None:
        return jsonify(ok=False, error="аккаунт не найден"), 404

    ok = registration.cancel_number(account)
    return jsonify(ok=ok)


@bp.route("/state/<int:account_id>", methods=["GET"])
def state(account_id):
    """Текущее состояние аккаунта — агенту для отладки."""
    if not _authorized():
        return _deny()

    account = db.session.get(Account, account_id)
    if account is None:
        return jsonify(ok=False, error="аккаунт не найден"), 404

    return jsonify(
        ok=True,
        email=account.email,
        state=account.reg_state,
        task=account.agent_task,
        error=account.reg_error,
        phone=account.sms_phone,
        code=account.sms_code,
        profile_id=account.adspower_profile_id,
    )