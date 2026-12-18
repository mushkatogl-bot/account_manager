"""Страница «Почта»: письма из ящиков аккаунтов и ручная проверка."""
from __future__ import annotations

import random
import time
from datetime import datetime
from email.utils import parseaddr

from flask import Blueprint, current_app, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import select

from app import db, mailbox, mailpoll
from app.models import Account, Log, MailMessage, User

bp = Blueprint("mail_views", __name__)

# Полный текст письма тянем из IMAP по требованию и держим 5 минут в памяти,
# чтобы открытие и ответ не логинились в ящик дважды.
_FULL_CACHE = {}
FULL_CACHE_SECONDS = 300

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


def _fetch_full(account, message):
    """Полное письмо из IMAP с коротким кэшем в памяти."""
    key = (account.id, message.uid)
    now = time.time()
    cached = _FULL_CACHE.get(key)
    if cached and now - cached[0] < FULL_CACHE_SECONDS:
        return cached[1]

    data = mailbox.fetch_message(account.email, account.email_password, message.uid)
    _FULL_CACHE[key] = (now, data)
    if len(_FULL_CACHE) > 200:
        cutoff = now - FULL_CACHE_SECONDS
        for item_key, (stamp, _value) in list(_FULL_CACHE.items()):
            if stamp < cutoff:
                _FULL_CACHE.pop(item_key, None)
    return data


def _probe_login(account):
    """Проверяет вход в ящик и обновляет поля аккаунта."""
    password = account.email_password or ""
    temporary = False
    short = False

    if not password:
        ok, message = False, "Нет пароля почты"
    elif len(password) < 6:
        ok, message = False, (
            f"Пароль слишком короткий ({len(password)} симв.) — похоже, обрезан"
        )
        short = True
    else:
        try:
            ok, message = mailbox.check_login(account.email, password)
        except Exception as error:  # noqa: BLE001
            ok, message = False, f"сбой: {error}"

        low = (message or "").lower()
        if not ok and ("timed out" in low or "недоступен" in low
                       or "ограничил" in low or "connection" in low):
            temporary = True
            message = "GMX временно не пускает (лимит входов) — повторите позже"

    account.mail_checked_at = datetime.utcnow()
    if ok:
        account.mail_error = None
        account.mail_error_at = None
        account.mail_error_count = 0
    elif not temporary:
        account.mail_error = message[:255]
        account.mail_error_at = datetime.utcnow()
        account.mail_error_count = int(account.mail_error_count or 0) + 1

    return {
        "id": account.id,
        "email": account.email,
        "ok": ok,
        "temporary": temporary,
        "message": message,
        "password_len": len(password),
        "short": short,
    }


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


@bp.route("/mail/boxes")
@login_required
def mail_boxes():
    """Список ящиков: поиск, фильтры, проверка и очистка."""
    q_text = (request.args.get("q") or "").strip()
    problem = (request.args.get("problem") or "").strip()
    sort = (request.args.get("sort") or "").strip()
    user_filter = (request.args.get("user_filter") or "mine").strip()
    is_admin = current_user.role == "admin"

    query = select(Account).where(
        Account.email.isnot(None), Account.email != ""
    )
    if is_admin:
        if user_filter == "all":
            pass
        elif user_filter in ("", "mine"):
            query = query.where(Account.created_by == current_user.id)
        else:
            try:
                query = query.where(Account.created_by == int(user_filter))
            except ValueError:
                query = query.where(Account.created_by == current_user.id)
    else:
        query = query.where(Account.created_by == current_user.id)

    if q_text:
        query = query.where(Account.email.ilike(f"%{q_text}%"))
    if problem == "error":
        query = query.where(Account.mail_error.isnot(None))
    elif problem == "nopass":
        query = query.where(db.or_(
            Account.email_password.is_(None), Account.email_password == ""
        ))
    elif problem == "never":
        query = query.where(Account.mail_checked_at.is_(None))

    if sort == "error":
        query = query.order_by(
            Account.mail_error_at.is_(None).asc(),
            Account.mail_error_at.desc(),
            Account.email.asc(),
        )
    elif sort == "email":
        query = query.order_by(Account.email.asc())
    elif sort == "old":
        query = query.order_by(Account.reg_date.asc())
    else:
        query = query.order_by(Account.reg_date.desc(), Account.email.asc())

    rows = db.session.scalars(query.limit(1000)).all()
    ids = [a.id for a in rows]
    unread = {}
    if ids:
        for account_id, count in db.session.execute(
            select(MailMessage.account_id, db.func.count(MailMessage.id))
            .where(
                MailMessage.account_id.in_(ids),
                MailMessage.is_read.is_(False),
            )
            .group_by(MailMessage.account_id)
        ).all():
            unread[account_id] = count

    users_for_filter = []
    if is_admin:
        users_for_filter = User.query.order_by(User.username.asc()).all()

    return render_template(
        "mail_boxes.html",
        rows=rows,
        unread=unread,
        q=q_text,
        problem=problem,
        sort=sort,
        user_filter=user_filter,
        is_admin=is_admin,
        users_for_filter=users_for_filter,
        error_count=sum(1 for a in rows if a.mail_error),
    )


@bp.route("/mail/boxes/check", methods=["POST"])
@login_required
def check_boxes():
    """Проверка входа в выбранные ящики маленькими порциями."""
    data = request.get_json(silent=True) or {}
    raw_ids = data.get("ids") or []
    chunk = min(6, max(1, int(current_app.config.get("MAIL_CHECK_CHUNK", 3))))

    ids = []
    for value in raw_ids:
        try:
            ids.append(int(value))
        except (TypeError, ValueError):
            continue
    ids = ids[:chunk]
    if not ids:
        return jsonify(ok=False, error="Не выбраны ящики"), 400

    delay = float(current_app.config.get("MAIL_CHECK_DELAY", 2.5))
    checked, suspect = [], []
    stopped = ""

    for index, account_id in enumerate(ids):
        account = db.session.get(Account, account_id)
        if account is None or not _can_manage(account):
            checked.append({
                "id": account_id, "email": "", "ok": False,
                "temporary": False, "message": "Нет доступа", "password_len": 0,
            })
            continue

        if index and delay > 0:
            time.sleep(random.uniform(delay * 0.8, delay * 1.4))

        item = _probe_login(account)
        checked.append(item)

        if item["temporary"]:
            stopped = "limit"
            break

        if not item["ok"] and not item["short"]:
            suspect.append(account)
            if len(suspect) >= 3:
                for failed in suspect:
                    failed.mail_error = None
                    failed.mail_error_at = None
                    failed.mail_error_count = 0
                stopped = "limit"
                break

    db.session.commit()
    return jsonify(
        ok=True,
        checked=checked,
        stopped=stopped,
        message=("GMX отбивает входы подряд — похоже на лимит. "
                 "Подождите 15–20 минут и продолжите." if stopped else ""),
    )


@bp.route("/account/<int:acc_id>/mail/wipe", methods=["POST"])
@login_required
def wipe_mailbox(acc_id):
    """Ручная очистка ящика: входящие и отправленные."""
    account = db.session.get(Account, acc_id)
    if account is None:
        return jsonify(ok=False, error="Аккаунт не найден"), 404
    if not _can_manage(account):
        return jsonify(ok=False, error="Нет прав"), 403
    if not (account.email and account.email_password):
        return jsonify(ok=False, error="У аккаунта нет пароля почты"), 400

    try:
        removed = mailbox.wipe_inbox_and_sent(
            account.email, account.email_password
        )
    except mailbox.MailAuthError as error:
        return jsonify(ok=False, error=str(error), auth_failed=True), 200
    except mailbox.MailError as error:
        return jsonify(ok=False, error=str(error)), 502

    local = MailMessage.query.filter_by(account_id=account.id).delete(
        synchronize_session=False
    )
    account.mail_uid_last = 0
    account.mail_checked_at = None
    account.mail_error = None
    account.mail_error_at = None
    account.mail_error_count = 0
    account.mail_wipe_due_at = None
    removed_text = ", ".join(f"{folder}: {count}" for folder, count in removed.items())
    db.session.add(Log(
        user_id=current_user.id, username=current_user.username,
        action="mail_wipe_manual", target=account.email,
        details=f"удалено ({removed_text}); локальных писем: {local}",
    ))
    db.session.commit()
    return jsonify(
        ok=True, removed=removed, deleted_local=local,
        message="Почта очищена: входящие и отправленные",
    )


@bp.route("/mail/<int:message_id>/full")
@login_required
def mail_full(message_id):
    """Полный текст письма из ящика (в базе только сниппет)."""
    message = db.session.get(MailMessage, message_id)
    if message is None:
        return jsonify(ok=False, error="Письмо не найдено"), 404
    account = db.session.get(Account, message.account_id)
    if account is None or not _can_manage(account):
        return jsonify(ok=False, error="Нет прав"), 403
    if not account.email_password:
        return jsonify(ok=False, error="У аккаунта нет пароля почты"), 400

    try:
        full = _fetch_full(account, message)
    except mailbox.MailAuthError as error:
        return jsonify(ok=False, error=str(error), auth_failed=True), 200
    except mailbox.MailError as error:
        return jsonify(ok=False, error=str(error)), 502

    if not message.is_read:
        message.is_read = True
        db.session.commit()

    received = full.get("received_at")
    return jsonify(
        ok=True,
        subject=full.get("subject") or message.subject or "",
        sender=full.get("sender") or message.sender or "",
        reply_to=full.get("reply_to") or "",
        text=full.get("text") or message.snippet or "",
        links=full.get("links") or [],
        received_at=received.strftime("%d.%m.%Y %H:%M") if received else "",
    )


@bp.route("/mail/<int:message_id>/reply", methods=["POST"])
@login_required
def mail_reply(message_id):
    """Ответ на письмо прямо с сайта (SMTP ящика)."""
    message = db.session.get(MailMessage, message_id)
    if message is None:
        return jsonify(ok=False, error="Письмо не найдено"), 404
    account = db.session.get(Account, message.account_id)
    if account is None or not _can_manage(account):
        return jsonify(ok=False, error="Нет прав"), 403
    if not account.email_password:
        return jsonify(ok=False, error="У аккаунта нет пароля почты"), 400

    payload = request.get_json(silent=True) or request.form
    body = (payload.get("text") or "").strip()
    if not body:
        return jsonify(ok=False, error="Пустой ответ"), 400
    if len(body) > 20000:
        return jsonify(ok=False, error="Слишком длинный текст"), 400

    limit = int(current_app.config.get("MAIL_REPLY_MAX_PER_DAY", 2))
    today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    sent_today = db.session.scalar(
        select(db.func.count(Log.id)).where(
            Log.user_id == current_user.id,
            Log.action == "mail_reply",
            Log.created_at >= today,
        )
    ) or 0
    if sent_today >= limit:
        return jsonify(
            ok=False,
            error=f"Лимит ответов: {limit} в день. Попробуйте завтра.",
        ), 429

    try:
        full = _fetch_full(account, message)
    except mailbox.MailAuthError as error:
        return jsonify(ok=False, error=str(error), auth_failed=True), 200
    except mailbox.MailError as error:
        return jsonify(ok=False, error=str(error)), 502

    to_addr = parseaddr(full.get("reply_to") or full.get("sender") or "")[1]
    if not to_addr:
        return jsonify(ok=False, error="Не нашёл адрес получателя"), 400

    subject = full.get("subject") or message.subject or ""
    if not subject.lower().startswith("re:"):
        subject = "Re: " + subject

    try:
        mailbox.send_reply(
            account.email, account.email_password,
            to=to_addr, subject=subject, body=body,
            in_reply_to=full.get("message_id") or "",
            references=full.get("references") or full.get("message_id") or "",
        )
    except mailbox.MailAuthError as error:
        return jsonify(ok=False, error=str(error), auth_failed=True), 200
    except mailbox.MailError as error:
        return jsonify(ok=False, error=str(error)), 502

    db.session.add(Log(
        user_id=current_user.id, username=current_user.username,
        action="mail_reply", target=account.email,
        details=f"to {to_addr}: {body[:120]}",
    ))
    db.session.commit()
    return jsonify(
        ok=True, to=to_addr, subject=subject,
        left=max(0, limit - sent_today - 1),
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