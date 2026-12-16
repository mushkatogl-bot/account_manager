"""Страница «Почта»: письма из ящиков аккаунтов и ручная проверка."""
from __future__ import annotations

import random
import time
from datetime import datetime

from flask import Blueprint, current_app, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import select

from app import db, mailbox, mailpoll
from app.models import Account, Log, MailMessage

bp = Blueprint("mail_views", __name__)

KIND_LABELS = {
    "registration": "Регистрация",
    "support": "ТП",
    "receipt": "ТП получил",
    "deletion": "Удаление",
    "listing": "Объявление",
    "blocked": "Блокировка",
    "other": "Прочее",
}


def _can_manage(account):
    if account.created_by == current_user.id:
        return True
    return current_user.role == "admin" or bool(current_user.can_edit_others)


@bp.route("/mail")
@login_required
def mail_list():
    kind = (request.args.get("kind") or "").strip()
    only_new = request.args.get("new") == "1"

    # Чужие ящики — чужие данные. Право видеть чужие письма есть только у
    # администратора и у того, кому владелец выдал право редактировать чужие.
    see_all = current_user.role == "admin" or bool(current_user.can_edit_others)

    acc_query = select(Account)
    if not see_all:
        acc_query = acc_query.where(Account.created_by == current_user.id)
    accounts = {a.id: a for a in db.session.scalars(acc_query).all()}

    # Фильтр по владельцу — в SQL, иначе при общем лимите 300 чужие свежие
    # письма вытеснят свои старые из выборки.
    stmt = select(MailMessage).order_by(MailMessage.id.desc())
    if not see_all:
        stmt = stmt.where(MailMessage.account_id.in_(list(accounts)))
    if kind:
        stmt = stmt.where(MailMessage.kind == kind)
    if only_new:
        stmt = stmt.where(MailMessage.is_read.is_(False))
    stmt = stmt.limit(300)
    rows = db.session.scalars(stmt).all()
    visible = [m for m in rows if m.account_id in accounts]

    unread = (
        mailpoll.unread_count()
        if see_all else mailpoll.unread_count(owner_id=current_user.id)
    )

    return render_template(
        "mail.html",
        rows=visible,
        accounts=accounts,
        kind=kind,
        only_new=only_new,
        unread=unread,
        labels=KIND_LABELS,
        test_email=current_app.config.get("MAIL_POLL_TEST_EMAIL") or "",
        enabled=mailpoll.enabled(),
    )


@bp.route("/account/<int:acc_id>/mail/check", methods=["POST"])
@login_required
def check_one(acc_id):
    """Ручная проверка одного ящика — для теста и когда нужно сейчас."""
    account = db.session.get(Account, acc_id)
    if account is None:
        return jsonify(ok=False, error="Аккаунт не найден"), 404
    if not _can_manage(account):
        return jsonify(ok=False, error="Нет прав"), 403
    if not account.email_password:
        return jsonify(ok=False, error="У аккаунта нет пароля почты"), 400

    try:
        fresh = mailpoll.poll_one(account, force=True)
    except mailbox.MailAuthError as error:
        return jsonify(ok=False, error=str(error), auth_failed=True), 200
    except mailbox.MailError as error:
        return jsonify(ok=False, error=str(error)), 502

    # Проверили вручную — сразу отправляем уведомления, не ждём воркера.
    if fresh:
        try:
            from app.shopbot import notify_mail
            notify_mail()
        except Exception:  # noqa: BLE001 — почта важнее уведомления
            current_app.logger.exception("не удалось отправить уведомления")

    return jsonify(
        ok=True,
        new=len(fresh),
        checked_at=account.mail_checked_at.strftime("%d.%m.%Y %H:%M")
        if account.mail_checked_at else "",
        messages=[
            {
                "subject": item.subject,
                "sender": item.sender,
                "kind": item.kind,
                "link": item.registration_link or "",
                "links": item.registration_links_list,
                "outcome": item.support_outcome or "",
            }
            for item in fresh[:10]
        ],
    )


@bp.route("/mail/test-notify", methods=["POST"])
@login_required
def test_notify():
    """Проверка почтового бота: одно тестовое сообщение владельцу или в канал."""
    if current_user.role != "admin":
        return jsonify(ok=False, error="Только для админа"), 403

    from app import mailbot

    target = (request.form.get("target") or request.args.get("target") or "").strip()

    if not mailbot.configured():
        return jsonify(
            ok=False,
            error="Почтовый бот не настроен: нужен MAIL_BOT_TOKEN "
                  "(и MAIL_BOT_CHAT_ID либо TELEGRAM_OWNER_ID)",
        ), 400

    if target == "channel":
        channel = (current_app.config.get("MAIL_LISTING_CHANNEL") or "").strip()
        if not channel:
            return jsonify(
                ok=False,
                error="Канал не задан: добавьте MAIL_LISTING_CHANNEL в .env "
                      "(например -1001234567890) и перезапустите сервис",
            ), 400
        ok = mailbot.send(
            "🧪 Проверка канала: сюда будут приходить новые объявления.",
            chat=channel,
        )
        if not ok:
            return jsonify(
                ok=False,
                error="Не удалось написать в канал. Добавьте бота в канал "
                      "администратором и проверьте id (начинается с -100).",
            ), 502
        return jsonify(ok=True, bot=mailbot.whoami(), channel=channel)

    if not mailbot.send("🧪 Проверка почтового бота: связь работает."):
        return jsonify(
            ok=False,
            error="Telegram не принял сообщение. Нажмите /start у нового бота "
                  "и проверьте, что его id совпадает с владельцем.",
        ), 502

    return jsonify(ok=True, bot=mailbot.whoami(), separate=mailbot.separate_bot())


@bp.route("/mail/<int:message_id>/read", methods=["POST"])
@login_required
def mark_read(message_id):
    message = db.session.get(MailMessage, message_id)
    if message is None:
        return jsonify(ok=False, error="Письмо не найдено"), 404
    account = db.session.get(Account, message.account_id)
    if account is None or not _can_manage(account):
        return jsonify(ok=False, error="Нет прав"), 403
    message.is_read = True
    db.session.commit()
    return jsonify(ok=True)


@bp.route("/mail/check-batch", methods=["POST"])
@login_required
def check_batch():
    """Проверяет вход в ящики маленькими порциями.

    GMX не любит частые логины: при пачке запросов подряд он начинает
    отвечать таймаутом. Поэтому между ящиками делаем паузу, а порция
    маленькая — страница вызывает метод несколько раз подряд.
    """
    data = request.get_json(silent=True) or {}
    offset = max(0, int(data.get("offset") or 0))
    limit = min(6, max(1, int(data.get("limit") or 4)))

    query = select(Account).where(
        Account.email_password.isnot(None),
        Account.email_password != "",
    )
    if current_user.role != "admin":
        query = query.where(Account.created_by == current_user.id)

    accounts = db.session.scalars(
        query.order_by(Account.id.asc()).offset(offset).limit(limit)
    ).all()

    total = db.session.scalar(
        select(db.func.count(Account.id)).where(
            Account.email_password.isnot(None),
            Account.email_password != "",
            *([] if current_user.role == "admin"
              else [Account.created_by == current_user.id]),
        )
    ) or 0

    checked = []
    delay = float(current_app.config.get("MAIL_CHECK_DELAY", 2.5))
    suspect = []

    for index, account in enumerate(accounts):
        # Пауза между ящиками — иначе GMX включает защиту от частых входов.
        if index and delay > 0:
            time.sleep(random.uniform(delay * 0.8, delay * 1.4))

        password = account.email_password or ""
        temporary = False
        short_password = False

        if len(password) < 6:
            ok, message = False, (
                f"Пароль слишком короткий ({len(password)} симв.) — похоже, обрезан"
            )
            short_password = True
        else:
            try:
                ok, message = mailbox.check_login(account.email, password)
            except Exception as error:  # noqa: BLE001
                ok, message = False, f"сбой: {error}"

            # Таймаут/недоступность — это не неверный пароль, а лимит GMX.
            low = (message or "").lower()
            if not ok and ("timed out" in low or "недоступен" in low
                           or "ограничил" in low or "connection" in low):
                temporary = True
                message = "GMX временно не пускает (лимит входов) — повторите позже"

        account.mail_checked_at = datetime.utcnow()
        if ok:
            account.mail_error = None
            account.mail_error_at = None
        elif temporary:
            # Лимит GMX — это НЕ ошибка пароля. Ничего не записываем,
            # иначе весь пул покроется ложными «неверный пароль».
            pass
        else:
            account.mail_error = message[:255]
            account.mail_error_at = datetime.utcnow()
            if not short_password:
                suspect.append(account)

        checked.append({
            "id": account.id,
            "email": account.email,
            "ok": ok,
            "temporary": temporary,
            "message": message,
            "password_len": len(password),
            "sold": bool(account.sold),
            "tab": account.tab_category,
        })

        # Три отказа входа подряд — это лимит сервера, а не три неверных
        # пароля. Снимаем только что поставленные ошибки и останавливаемся.
        if len(suspect) >= 3:
            for failed in suspect:
                failed.mail_error = None
                failed.mail_error_at = None
            db.session.commit()
            next_offset = offset + index + 1
            return jsonify(
                ok=True,
                total=total,
                checked=checked,
                next_offset=next_offset,
                done=True,
                stopped="limit",
                processed=next_offset,
                message="GMX отбивает входы подряд — похоже на лимит. "
                        "Подождите 15–20 минут и продолжите.",
            )

        # GMX начал отбивать по лимиту — дальше проверять бессмысленно
        # и вредно: остановимся и скажем об этом.
        if temporary:
            db.session.commit()
            next_offset = offset + index + 1
            return jsonify(
                ok=True,
                total=total,
                checked=checked,
                next_offset=next_offset,
                done=True,
                stopped="limit",
                processed=next_offset,
                message="GMX включил защиту от частых входов. "
                        "Подождите 15–20 минут и продолжите.",
            )

    db.session.commit()

    next_offset = offset + len(accounts)
    done = len(accounts) < limit
    return jsonify(
        ok=True,
        total=total,
        checked=checked,
        next_offset=next_offset,
        done=done,
        processed=next_offset,
    )


@bp.route("/mail/read-all", methods=["POST"])
@login_required
def mark_all_read():
    if current_user.role != "admin":
        return jsonify(ok=False, error="Только для админа"), 403
    for message in db.session.scalars(
        select(MailMessage).where(MailMessage.is_read.is_(False))
    ).all():
        message.is_read = True
    db.session.add(Log(
        user_id=current_user.id,
        username=current_user.username,
        action="mail_read_all",
        target="mail",
        details="все письма отмечены прочитанными",
    ))
    db.session.commit()
    return redirect(url_for("mail_views.mail_list"))