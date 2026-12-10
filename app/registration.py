"""Автоматическая регистрация аккаунта на Kleinanzeigen.

Схема работы
------------
1. ``start_registration`` — создаёт профиль AdsPower, занимает прокси,
   ставит задачу агенту «зарегистрировать».
2. Агент на ПК открывает профиль, заполняет форму Кляза, закрывает браузер
   и отчитывается на сайт.
3. Письмо с первой ссылкой приходит в ящик — почтовый опрос ловит его
   и ставит ``link1``.
4. Когда приходит второе письмо — ``link2``.
5. ``start_login`` — покупает номер в bob, ставит задачу «войти».
6. Агент открывает профиль, идёт по второй ссылке, вводит номер,
   получает СМС (код приходит в Telegram), вводит код, ждёт паузу,
   входит, отчитывается.
7. Снимаем cookies, ставим ``logged_in``.

Сайт ничего не делает в браузере сам — только хранит состояние и выдаёт
задачи агенту. Браузер живёт на ПК владельца.
"""
from __future__ import annotations

import json
from datetime import datetime

from flask import current_app

from app import adspower, adspower_profiles, bob, db
from app.models import Account, Log

# Состояния регистрации по порядку.
STATES = (
    "profile",       # создаём профиль
    "form",          # агент заполняет форму
    "wait_link1",    # ждём первое письмо
    "link1",         # первая ссылка есть
    "wait_link2",    # ждём второе письмо (сутки)
    "link2",         # вторая ссылка есть, можно входить
    "sms",           # покупаем номер и ждём СМС
    "code",          # код получен
    "login_wait",    # пауза перед входом
    "logged_in",     # вошли, куки сняты
    "failed",
)

LABELS = {
    "profile": "создаём профиль",
    "form": "заполняем форму",
    "wait_link1": "ждём первое письмо",
    "link1": "первая ссылка есть",
    "link2": "вторая ссылка есть",
    "wait_link2": "ждём второе письмо",
    "sms": "ждём СМС",
    "code": "код получен",
    "login_wait": "пауза перед входом",
    "logged_in": "залогинен",
    "failed": "ошибка",
}


class RegError(RuntimeError):
    """Понятная ошибка регистрации."""


def _log(account, action, details):
    db.session.add(Log(
        user_id=None,
        username="system",
        action=action,
        target=account.email,
        details=(details or "")[:500],
    ))


def set_state(account, state, error=None):
    """Меняет состояние регистрации и пишет историю."""
    old = account.reg_state
    account.reg_state = state
    account.reg_state_at = datetime.utcnow()
    account.reg_error = (error or None) and str(error)[:500]
    if old != state:
        _log(account, "reg_state", f"{old or '—'} -> {state}"
             + (f" ({error})" if error else ""))
    return state


def fail(account, error):
    set_state(account, "failed", error)
    account.agent_task = None
    db.session.commit()
    return account


def _bump(account):
    account.reg_attempts = (account.reg_attempts or 0) + 1
    return account.reg_attempts


def start_registration(account):
    """Создаёт профиль и ставит агенту задачу зарегистрировать.

    Возвращает profile_id. Бросает RegError с текстом для человека.
    """
    if not (account.email or "").strip():
        raise RegError("У аккаунта не заполнен email")
    if not (account.account_password or "").strip():
        raise RegError("У аккаунта не заполнен пароль от аккаунта")
    if not (account.nick or "").strip():
        raise RegError(
            "У аккаунта не заполнен ник — Кляз спрашивает его при регистрации"
        )

    if account.reg_state == "logged_in":
        raise RegError("Аккаунт уже зарегистрирован")

    # Профиль: если его нет — создаём (прокси из пула).
    if not account.adspower_profile_id:
        set_state(account, "profile")
        db.session.commit()
        try:
            adspower_profiles.create_for_account(account)
        except Exception as error:  # noqa: BLE001
            fail(account, error)
            raise RegError(str(error)) from error

    set_state(account, "form")
    account.agent_task = "register"
    account.agent_task_at = datetime.utcnow()
    account.agent_result = None
    _bump(account)
    db.session.commit()
    _log(account, "reg_started", f"профиль {account.adspower_profile_id}")
    return account.adspower_profile_id


def on_form_done(account, result=""):
    """Агент отчитался, что форма отправлена. Ждём письмо."""
    set_state(account, "wait_link1")
    account.agent_task = None
    account.agent_result = (result or "")[:500]
    db.session.commit()


def on_link_received(account, stage):
    """Пришло письмо с ссылкой. stage: first / reminder."""
    if stage == "reminder":
        # Вторая ссылка: можно входить.
        if account.reg_state in ("wait_link2", "link1", "wait_link1", "form", None):
            set_state(account, "link2")
    else:
        if account.reg_state in ("wait_link1", "form", "profile", None):
            set_state(account, "link1")
    db.session.commit()


def start_login(account):
    """Покупает номер и ставит задачу агенту войти.

    Возвращает dict с номером. Бросает RegError.
    """
    if not account.adspower_profile_id:
        raise RegError("Сначала нужен профиль AdsPower")
    if account.reg_state == "logged_in":
        raise RegError("Аккаунт уже залогинен")

    # Ссылку на вход берём из второго письма.
    link = latest_login_link(account)
    if not link:
        raise RegError(
            "Нет второй ссылки: дождитесь письма «Schließe deine Registrierung ab»"
        )

    set_state(account, "sms")
    db.session.commit()

    if not bob.configured():
        fail(account, "bob-sms не настроен")
        raise RegError("bob-sms не настроен: нужен BOB_SMS_API_KEY")

    try:
        number = bob.buy_number(
            service=current_app.config.get("BOB_SERVICE", "kleinanzeigen"),
            country=current_app.config.get("BOB_COUNTRY", "DE"),
        )
    except bob.BobError as error:
        fail(account, error)
        raise RegError(str(error)) from error

    account.sms_order_id = number["id"]
    account.sms_phone = number["phone"]
    account.sms_price = number["price"]
    account.sms_code = None
    account.agent_task = "login"
    account.agent_task_at = datetime.utcnow()
    account.agent_result = None
    _bump(account)
    db.session.commit()
    _log(account, "sms_bought",
         f"+{number['phone']} за ${number['price']} ({number['gateway']})")

    return {
        "order_id": number["id"],
        "phone": number["phone"],
        "price": number["price"],
        "link": link,
    }


def latest_login_link(account):
    """Ссылка из второго письма (напоминание о регистрации)."""
    from app.models import MailMessage

    rows = db.session.scalars(
        db.select(MailMessage)
        .where(
            MailMessage.account_id == account.id,
            MailMessage.kind == "registration",
        )
        .order_by(MailMessage.id.desc())
    ).all()

    for message in rows:
        links = message.registration_links_list
        if not links:
            continue
        if message.registration_stage == "reminder":
            return links[0]
    # Если напоминания нет — берём последнюю доступную.
    for message in rows:
        links = message.registration_links_list
        if links:
            return links[0]
    return ""


def on_code_received(account, code):
    """Код пришёл — сохраняем и ставим паузу перед входом."""
    account.sms_code = str(code)[:16]
    set_state(account, "code")
    db.session.commit()
    _log(account, "sms_code", f"код получен: {code}")


def on_login_done(account, result=""):
    """Агент вошёл в аккаунт."""
    set_state(account, "logged_in")
    account.agent_task = None
    account.agent_result = (result or "")[:500]
    db.session.commit()
    _log(account, "login_done", result or "вход выполнен")


def cancel_number(account):
    """Отменяет купленный номер (деньги вернутся)."""
    if not account.sms_order_id:
        return False
    ok = bob.cancel(account.sms_order_id)
    if ok:
        account.sms_order_id = None
        account.sms_phone = None
        account.sms_code = None
    db.session.commit()
    return ok


# ============================================================
# ЗАДАЧИ ДЛЯ АГЕНТА НА ПК
# ============================================================
def take_task():
    """Забирает одну задачу для агента (самую старую).

    Возвращает dict с данными или None.
    """
    account = db.session.scalars(
        db.select(Account)
        .where(Account.agent_task.is_not(None))
        .order_by(Account.agent_task_at.asc())
        .limit(1)
    ).first()
    if account is None:
        return None

    task = {
        "account_id": account.id,
        "email": account.email,
        "nick": account.nick or "",
        "password": account.account_password or "",
        "task": account.agent_task,
        "profile_id": account.adspower_profile_id or "",
    }

    if account.agent_task == "login":
        task["phone"] = account.sms_phone or ""
        task["link"] = latest_login_link(account)
        task["order_id"] = account.sms_order_id or ""
    elif account.agent_task == "register":
        task["link"] = latest_registration_link(account)

    return task


def latest_registration_link(account):
    """Первая ссылка подтверждения (для регистрации)."""
    from app.models import MailMessage

    rows = db.session.scalars(
        db.select(MailMessage)
        .where(
            MailMessage.account_id == account.id,
            MailMessage.kind == "registration",
        )
        .order_by(MailMessage.id.asc())
    ).all()
    for message in rows:
        links = message.registration_links_list
        if links:
            return links[0]
    return ""


def agent_report(account, task, ok, message="", code=""):
    """Агент отчитался о выполнении задачи."""
    if task == "register":
        if ok:
            on_form_done(account, message)
        else:
            fail(account, message or "форма не отправлена")
    elif task == "login":
        if ok:
            on_login_done(account, message)
        else:
            fail(account, message or "вход не выполнен")
    else:
        account.agent_task = None
        db.session.commit()

    if code:
        account.sms_code = str(code)[:16]
        db.session.commit()