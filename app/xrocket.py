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


def _token():
    token = current_app.config.get("XROCKET_API_TOKEN", "")
    if not token:
        raise XRocketError("XROCKET_API_TOKEN не настроен")
    return token


def create_invoice(*, client_invoice_id, amount, currency, description,
                   expires_in_ms, tg_user_id=None, tg_username=None):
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
        headers={"Authorization": f"Bearer {_token()}", "Accept": "application/json"},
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


def get_invoice(*, client_invoice_id):
    """GET /api/v1/invoice?clientInvoiceId=... — для сверки пропущенных событий."""
    response = requests.get(
        f"{_base_url()}/api/v1/invoice",
        params={"clientInvoiceId": client_invoice_id},
        headers={"Authorization": f"Bearer {_token()}", "Accept": "application/json"},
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


def cancel_invoice(*, client_invoice_id):
    """DELETE /api/v1/invoice — отмена счёта (active -> cancelled).

    404 считаем успехом: счёта уже нет, отменять нечего.
    """
    response = requests.delete(
        f"{_base_url()}/api/v1/invoice",
        params={"clientInvoiceId": client_invoice_id},
        headers={"Authorization": f"Bearer {_token()}", "Accept": "application/json"},
        timeout=DEFAULT_TIMEOUT,
    )
    if response.status_code == 404:
        return True
    if response.status_code // 100 != 2:
        _raise_problem(response)
    return True


def verify_signature(*, headers, raw_body):
    """Проверяет HMAC-SHA256 подпись xRocket (Signature-Version v1).

    raw_body — байты запроса как получены, до парсинга. Возвращает dict события
    только если подпись и свежесть корректны, иначе None.
    """
    secret = current_app.config.get("XROCKET_WEBHOOK_SECRET", "")
    if not secret:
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
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return None
    try:
        return json.loads(raw_body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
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
