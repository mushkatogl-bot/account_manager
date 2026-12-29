"""Вторая ссылка регистрации Kleinanzeigen (письмо-напоминание).

После регистрации первое письмо «Aktiviere dein Konto…» приходит сразу, а
второе («Schließe deine Registrierung ab», stage=reminder) даёт ссылку, по
которой можно завершить создание аккаунта в течение 48 часов. Здесь:
выборка последней такой ссылки, расчёт оставшегося времени, подписанный
URL для стартовой вкладки AdsPower с задержкой.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from flask import current_app
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import or_

from app import db
from app.models import MailMessage

LINK_TTL_HOURS = 48
TOKEN_SALT = "ka-second-link"


def reminder_for(account_id, *, now=None, limit=1):
    """Последние письма-напоминания со ссылкой (свежие первыми)."""
    query = (
        MailMessage.query
        .filter(
            MailMessage.account_id == account_id,
            MailMessage.kind == "registration",
            MailMessage.registration_stage == "reminder",
            MailMessage.registration_link.isnot(None),
            MailMessage.registration_link != "",
        )
        .order_by(
            db.func.coalesce(MailMessage.received_at, MailMessage.created_at).desc(),
            MailMessage.id.desc(),
        )
        .limit(limit)
    )
    rows = query.all()
    if limit == 1:
        return rows[0] if rows else None
    return rows


def first_link_for(account_id, *, limit=1):
    """Письма с первой ссылкой регистрации («Aktiviere dein Konto…»).

    Старые письма могли сохраниться без ``registration_stage`` — считаем их
    первыми, если этап не равен ``reminder``.
    """
    query = (
        MailMessage.query
        .filter(
            MailMessage.account_id == account_id,
            MailMessage.kind == "registration",
            or_(
                MailMessage.registration_stage == "first",
                MailMessage.registration_stage.is_(None),
                MailMessage.registration_stage == "",
            ),
            MailMessage.registration_link.isnot(None),
            MailMessage.registration_link != "",
        )
        .order_by(
            db.func.coalesce(MailMessage.received_at, MailMessage.created_at).desc(),
            MailMessage.id.desc(),
        )
        .limit(limit)
    )
    rows = query.all()
    if limit == 1:
        return rows[0] if rows else None
    return rows


def first_link_for_account(account_id):
    message = first_link_for(account_id)
    return message.registration_link.strip() if message and message.registration_link else ""


def reminder_info(message, *, now=None):
    """Сведения о второй ссылке: срок 48 ч с момента прихода письма."""
    if message is None or not (message.registration_link or "").strip():
        return {
            "url": "", "at": None, "deadline": None, "left_seconds": 0,
            "active": False, "expired": False,
        }
    now = now or datetime.utcnow()
    arrived = message.received_at or message.created_at or now
    deadline = arrived + timedelta(hours=LINK_TTL_HOURS)
    left = max(0, int((deadline - now).total_seconds()))
    return {
        "url": message.registration_link.strip(),
        "at": arrived,
        "deadline": deadline,
        "left_seconds": left,
        "active": left > 0,
        "expired": left <= 0,
    }


def second_link_for_account(account_id, *, now=None):
    """Активная ссылка для активации: свежее напоминание или новая первая ссылка.

    Если последнее письмо-напоминание истекло (например, регистрацию
    отправили заново и пришло новое первое письмо), берём самую свежую
    действующую ссылку регистрации, а не старую просроченную.
    """
    now = now or datetime.utcnow()
    message = reminder_for(account_id)
    info = reminder_info(message, now=now)
    if info["active"]:
        return info["url"]
    messages = (
        MailMessage.query
        .filter(
            MailMessage.account_id == account_id,
            MailMessage.kind == "registration",
            MailMessage.registration_link.isnot(None),
            MailMessage.registration_link != "",
        )
        .order_by(
            db.func.coalesce(MailMessage.received_at, MailMessage.created_at).desc(),
            MailMessage.id.desc(),
        )
        .limit(10)
        .all()
    )
    for candidate in messages:
        candidate_info = reminder_info(candidate, now=now)
        if candidate_info["active"]:
            return candidate_info["url"]
    return ""


def _serializer():
    return URLSafeTimedSerializer(current_app.config.get("SECRET_KEY") or "secret", salt=TOKEN_SALT)


def make_token(account_id):
    return _serializer().dumps({"id": int(account_id)})


def parse_token(token, max_age=14 * 24 * 3600):
    try:
        data = _serializer().loads(token, max_age=max_age)
    except BadSignature:
        return None
    if not isinstance(data, dict) or not data.get("id"):
        return None
    return data


def delay_url(account_id):
    """Публичный URL страницы-задержки для стартовой вкладки AdsPower.

    Если PUBLIC_BASE_URL не задан — возвращает пустую строку (тогда вкладку
    не добавляем или открываем ссылку напрямую).
    """
    base = (current_app.config.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if not base:
        return ""
    return f"{base}/go/second-link/{make_token(account_id)}"


def startup_tab_url(account_id):
    """Что открыть в стартовой вкладке профиля AdsPower.

    Если есть вторая ссылка и настроен PUBLIC_BASE_URL — страница с
    задержкой (ADS_LINK_DELAY_SECONDS, по умолчанию 60 с), иначе сама ссылка.
    """
    url = second_link_for_account(account_id)
    if not url:
        return ""
    delayed = delay_url(account_id)
    return delayed or url
