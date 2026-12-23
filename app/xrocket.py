"""Интеграция с xRocket Pay API (витрина Telegram-бота).

Все секреты берутся из окружения (config.Config), никогда из кода или БД.
Реальные сетевые вызовы не выполняются, пока не задан токен.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass

import requests
from flask import current_app
from sqlalchemy import select


DEFAULT_TIMEOUT = 15


class XRocketError(RuntimeError):
    """Ошибка xRocket Pay API. type/kind берутся из RFC 9457 Problem Details."""

    def __init__(self, message, *, status=None, problem_type=None, kind=None):
        super().__init__(message)
        self.status = status
        self.problem_type = problem_type
        self.kind = kind

    @property
    def duplicate(self):
        """Повтор с тем же clientInvoiceId — значит первая попытка прошла."""
        return self.problem_type == "client_id_already_taken" or self.kind == "conflict"


def _base_url():
    return current_app.config["XROCKET_BASE_URL"].rstrip("/")


def _token(owner_id=None):
    """Токен кошелька: свой у владельца аккаунта, иначе общий из окружения.

    Так счёт по аккаунту tkach уходит в его кошелёк xRocket, а по аккаунтам
    владельца — в общий. Общий токен — это кошелёк администратора, поэтому
    подставлять его другим пользователям нельзя.
    """
    token = ""
    user = None
    if owner_id is not None:
        from app import db

        from app.models import User

        user = db.session.get(User, owner_id) if owner_id else None
        token = (getattr(user, "xrocket_api_token", "") or "").strip()
    if not token and (user is None or getattr(user, "role", "") == "admin"):
        token = (current_app.config.get("XROCKET_API_TOKEN") or "").strip()
    if not token:
        raise XRocketError(
            "У продавца не задан свой токен xRocket — счёт выставить нечем"
        )
    return token


def create_invoice(*, client_invoice_id, amount, currency, description,
                   expires_in_ms, tg_user_id=None, tg_username=None, owner_id=None):
    """POST /api/v1/invoices. Возвращает InvoiceResult с telegramBotLink."""
    payload = {
        "clientInvoiceId": client_invoice_id,
        "priceAmount": f"{amount:.2f}",
        "priceCurrency": currency,
        "description": description,
        "expiresIn": int(expires_in_ms),
    }
    if tg_user_id:
        payload["customer"] = {"telegramId": str(tg_user_id)}
        if tg_username:
            payload["customer"]["telegramUsername"] = tg_username
    response = requests.post(
        f"{_base_url()}/api/v1/invoices",
        json=payload,
        headers={"Authorization": f"Bearer {_token(owner_id)}", "Accept": "application/json"},
        timeout=DEFAULT_TIMEOUT,
    )
    if response.status_code // 100 != 2:
        _raise_problem(response)
    data = response.json()
    return InvoiceResult(
        invoice_id=str(data.get("id", "")),
        client_invoice_id=data.get("clientInvoiceId", client_invoice_id),
        status=data.get("status", "active"),
        bot_link=(data.get("links") or {}).get("telegramBotLink", ""),
    )


def get_invoice(*, client_invoice_id, owner_id=None):
    """GET /api/v1/invoice?clientInvoiceId=... — для сверки пропущенных событий."""
    response = requests.get(
        f"{_base_url()}/api/v1/invoice",
        params={"clientInvoiceId": client_invoice_id},
        headers={"Authorization": f"Bearer {_token(owner_id)}", "Accept": "application/json"},
        timeout=DEFAULT_TIMEOUT,
    )
    if response.status_code == 404:
        return None
    if response.status_code // 100 != 2:
        _raise_problem(response)
    data = response.json()
    return InvoiceResult(
        invoice_id=str(data.get("id", "")),
        client_invoice_id=data.get("clientInvoiceId", client_invoice_id),
        status=data.get("status", ""),
        bot_link=(data.get("links") or {}).get("telegramBotLink", ""),
    )


def cancel_invoice(*, client_invoice_id, owner_id=None):
    """DELETE /api/v1/invoice — отмена счёта (active -> cancelled).

    404 считаем успехом: счёта уже нет, отменять нечего.
    """
    response = requests.delete(
        f"{_base_url()}/api/v1/invoice",
        params={"clientInvoiceId": client_invoice_id},
        headers={"Authorization": f"Bearer {_token(owner_id)}", "Accept": "application/json"},
        timeout=DEFAULT_TIMEOUT,
    )
    if response.status_code == 404:
        return True
    if response.status_code // 100 != 2:
        _raise_problem(response)
    return True


def create_personal_cheque(*, client_cheque_id, amount, asset, target_tg_user_id,
                           description=None):
    """POST /api/v1/personal-cheques — персональный чек на Telegram ID.

    Сумма резервируется на балансе приложения (общий кошелёк владельца).
    Повтор с тем же clientChequeId даёт client_id_already_taken — тогда
    сначала проверяем чек через get_personal_cheque, а не создаём второй.
    """
    payload = {
        "clientChequeId": client_cheque_id,
        "asset": asset,
        "amount": f"{float(amount):.2f}",
        "targetType": "telegram_user_id",
        "target": str(target_tg_user_id),
    }
    if description:
        payload["description"] = description[:1000]
    response = requests.post(
        f"{_base_url()}/api/v1/personal-cheques",
        json=payload,
        headers={"Authorization": f"Bearer {_token(None)}", "Accept": "application/json"},
        timeout=DEFAULT_TIMEOUT,
    )
    if response.status_code // 100 != 2:
        _raise_problem(response)
    return _personal_cheque_result(response.json(), client_cheque_id)


def get_personal_cheque(*, client_cheque_id=None, cheque_id=None):
    """GET /api/v1/personal-cheque — статус чека; 404 => None (чека нет)."""
    params = {}
    if cheque_id:
        params["chequeId"] = str(cheque_id)
    if client_cheque_id:
        params["clientChequeId"] = str(client_cheque_id)
    if not params:
        raise ValueError("Нужен cheque_id или client_cheque_id")
    response = requests.get(
        f"{_base_url()}/api/v1/personal-cheque",
        params=params,
        headers={"Authorization": f"Bearer {_token(None)}", "Accept": "application/json"},
        timeout=DEFAULT_TIMEOUT,
    )
    if response.status_code == 404:
        return None
    if response.status_code // 100 != 2:
        _raise_problem(response)
    return _personal_cheque_result(response.json(), client_cheque_id or "")


def cancel_personal_cheque(*, client_cheque_id=None, cheque_id=None):
    """DELETE /api/v1/personal-cheques — отмена неактивированного чека."""
    params = {}
    if cheque_id:
        params["chequeId"] = str(cheque_id)
    if client_cheque_id:
        params["clientChequeId"] = str(client_cheque_id)
    if not params:
        raise ValueError("Нужен cheque_id или client_cheque_id")
    response = requests.delete(
        f"{_base_url()}/api/v1/personal-cheques",
        params=params,
        headers={"Authorization": f"Bearer {_token(None)}", "Accept": "application/json"},
        timeout=DEFAULT_TIMEOUT,
    )
    if response.status_code == 404:
        return True
    if response.status_code // 100 != 2:
        _raise_problem(response)
    return True


def _personal_cheque_result(data, client_cheque_id=""):
    links = data.get("links") or {}
    return PersonalChequeResult(
        cheque_id=str(data.get("chequeId") or data.get("id") or ""),
        client_cheque_id=str(data.get("clientChequeId") or client_cheque_id or ""),
        asset=str(data.get("asset") or ""),
        amount=str(data.get("amount") or ""),
        state=str(data.get("state") or data.get("status") or ""),
        deleted=bool(data.get("deleted")),
        link=str(links.get("telegramBotLink") or links.get("telegramMiniAppLink") or ""),
    )


def webhook_secrets():
    """Все секреты вебхука: общий из окружения и личные секреты продавцов.

    Вебхук один на приложение, но токен у каждого свой, поэтому подпись
    проверяется по всем известным секретам.
    """
    secrets = []
    common = (current_app.config.get("XROCKET_WEBHOOK_SECRET") or "").strip()
    if common:
        secrets.append(common)

    from app import db

    from app.models import User

    rows = db.session.scalars(
        select(User.xrocket_webhook_secret).where(User.xrocket_webhook_secret.is_not(None))
    ).all()
    for raw in rows:
        secret = (raw or "").strip()
        if secret and secret not in secrets:
            secrets.append(secret)
    return secrets


def verify_signature(*, headers, raw_body):
    """Проверяет HMAC-SHA256 подпись xRocket (Signature-Version v1).

    raw_body — байты запроса как получены, до парсинга. Возвращает dict события
    только если подпись и свежесть корректны, иначе None.
    """
    secrets = webhook_secrets()
    if not secrets:
        return None
    signature = headers.get("Signature")
    version = headers.get("Signature-Version")
    timestamp = headers.get("Signature-Timestamp")
    if not signature or not version or not timestamp:
        return None
    if version != "v1":
        return None
    try:
        ts_ms = int(timestamp)
    except (TypeError, ValueError):
        return None
    if abs(int(time.time() * 1000) - ts_ms) > 5 * 60 * 1000:
        return None
    signed = f"{timestamp}.".encode() + raw_body
    for secret in secrets:
        expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected, signature):
            try:
                return json.loads(raw_body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return None
    return None


def _raise_problem(response):
    try:
        problem = response.json()
    except ValueError:
        problem = {}
    raise XRocketError(
        problem.get("detail") or f"xRocket HTTP {response.status_code}",
        status=response.status_code,
        problem_type=problem.get("type"),
        kind=problem.get("kind"),
    )


@dataclass(frozen=True)
class InvoiceResult:
    invoice_id: str
    client_invoice_id: str
    status: str
    bot_link: str

    @property
    def paid(self):
        return self.status == "paid"


@dataclass(frozen=True)
class PersonalChequeResult:
    cheque_id: str
    client_cheque_id: str
    asset: str
    amount: str
    state: str
    deleted: bool
    link: str

    @property
    def completed(self):
        return self.state == "completed" and not self.deleted

    @property
    def active(self):
        return self.state == "active" and not self.deleted
