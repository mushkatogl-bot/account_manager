"""Раздел «PayPal»: аккаунты PayPal со своей почтой и уведомлениями.

Устроен как аккаунты Kleinanzeigen, но проще: email, пароль от почты,
пароль от PayPal, телефон, тег и комментарий. Почта опрашивается тем же
IMAP-опросчиком, письма уходят владельцу в Telegram.
"""
from __future__ import annotations

from datetime import datetime

from flask import (
    Blueprint, current_app, jsonify, redirect, render_template, request, url_for,
)
from flask_login import current_user, login_required

from app import db, mailbox, mailpoll
from app.models import Log, PayPalAccount, PayPalMail

bp = Blueprint("paypal_views", __name__)


@bp.before_request
def _paypal_enabled_guard():
    """Пользователю без PayPal раздел закрыт (как Ads у КРИКа)."""
    if not current_user.is_authenticated:
        return None
    if current_user.paypal_available or current_user.role == "admin":
        return None
    if request.path == "/paypal" and request.method == "GET":
        return "Раздел PayPal отключён для вашей учётной записи.", 403
    return jsonify(
        ok=False,
        error="PayPal отключён для вашей учётной записи.",
        paypal_disabled=True,
    ), 403


def _can_manage(item):
    if item.created_by == current_user.id:
        return True
    return current_user.role == "admin" or bool(current_user.can_edit_others)


def _visible_query():
    query = PayPalAccount.query
    if current_user.role != "admin" and not current_user.can_view_others:
        query = query.filter(PayPalAccount.created_by == current_user.id)
    return query


def _form_data():
    return {
        "email": (request.form.get("email") or "").strip(),
        "email_password": (request.form.get("email_password") or "").strip() or None,
        "paypal_password": (request.form.get("paypal_password") or "").strip() or None,
        "phone": (request.form.get("phone") or "").strip() or None,
        "comment": (request.form.get("comment") or "").strip() or None,
        "tag": (request.form.get("tag") or "").strip() or None,
    }


@bp.route("/paypal")
@login_required
def paypal_list():
    q = (request.args.get("q") or "").strip()
    tag = (request.args.get("tag") or "").strip()

    query = _visible_query()
    if q:
        like = f"%{q}%"
        query = query.filter(db.or_(
            PayPalAccount.email.ilike(like),
            PayPalAccount.phone.ilike(like),
            PayPalAccount.tag.ilike(like),
            PayPalAccount.comment.ilike(like),
        ))
    if tag:
        query = query.filter(PayPalAccount.tag == tag)

    rows = query.order_by(PayPalAccount.id.desc()).all()

    # Список тегов для фильтра (только по видимым пользователю аккаунтам).
    visible = _visible_query().all()
    tags = sorted({(a.tag or "").strip() for a in visible if (a.tag or "").strip()})
    total = len(visible)

    return render_template(
        "paypal.html",
        rows=rows,
        tags=tags,
        tag=tag,
        q=q,
        total=total,
        can_edit=current_user.role == "admin" or bool(current_user.can_edit_others),
    )


@bp.route("/paypal/add", methods=["POST"])
@login_required
def paypal_add():
    data = _form_data()
    if not data["email"]:
        return jsonify(ok=False, error="Укажите почту"), 400

    existing = PayPalAccount.query.filter_by(
        email=data["email"], created_by=current_user.id
    ).first()
    if existing is not None:
        return jsonify(
            ok=False,
            error=f"У вас уже есть PayPal-аккаунт с почтой {data['email']}",
        ), 409

    item = PayPalAccount(created_by=current_user.id, **data)
    db.session.add(item)
    db.session.commit()

    db.session.add(Log(
        user_id=current_user.id,
        username=current_user.username,
        action="paypal_add",
        target=item.email,
        details=f"тег={item.tag or '—'}",
    ))
    db.session.commit()

    return jsonify(ok=True, id=item.id)


@bp.route("/paypal/<int:pp_id>/edit", methods=["POST"])
@login_required
def paypal_edit(pp_id):
    item = db.session.get(PayPalAccount, pp_id)
    if item is None:
        return jsonify(ok=False, error="PayPal-аккаунт не найден"), 404
    if not _can_manage(item):
        return jsonify(ok=False, error="Нет прав"), 403

    data = _form_data()
    if not data["email"]:
        return jsonify(ok=False, error="Укажите почту"), 400

    old_mail_password = item.email_password
    for key, value in data.items():
        setattr(item, key, value)

    # Сменили пароль почты — снимаем старую ошибку и пробуем снова.
    if data["email_password"] and data["email_password"] != old_mail_password:
        item.mail_error = None
        item.mail_error_at = None
        item.mail_error_count = 0
        item.mail_checked_at = None

    db.session.commit()
    return jsonify(ok=True, id=item.id)


@bp.route("/paypal/<int:pp_id>/delete", methods=["POST"])
@login_required
def paypal_delete(pp_id):
    item = db.session.get(PayPalAccount, pp_id)
    if item is None:
        return jsonify(ok=False, error="PayPal-аккаунт не найден"), 404
    if not _can_manage(item):
        return jsonify(ok=False, error="Нет прав"), 403

    email = item.email
    db.session.delete(item)
    db.session.commit()

    db.session.add(Log(
        user_id=current_user.id,
        username=current_user.username,
        action="paypal_delete",
        target=email,
        details="",
    ))
    db.session.commit()
    return jsonify(ok=True)


@bp.route("/paypal/<int:pp_id>/mail/check", methods=["POST"])
@login_required
def paypal_mail_check(pp_id):
    """Ручная проверка почты PayPal-аккаунта."""
    item = db.session.get(PayPalAccount, pp_id)
    if item is None:
        return jsonify(ok=False, error="PayPal-аккаунт не найден"), 404
    if not _can_manage(item):
        return jsonify(ok=False, error="Нет прав"), 403
    if not item.email_password:
        return jsonify(ok=False, error="У аккаунта нет пароля почты"), 400

    try:
        fresh = mailpoll.poll_paypal_one(item, force=True)
    except mailbox.MailAuthError as error:
        return jsonify(ok=False, error=str(error), auth_failed=True), 200
    except mailbox.MailError as error:
        return jsonify(ok=False, error=str(error)), 502

    if fresh:
        try:
            from app.shopbot import notify_mail
            notify_mail()
        except Exception:  # noqa: BLE001 — письмо важнее уведомления
            current_app.logger.exception("не удалось отправить уведомления")

    return jsonify(
        ok=True,
        new=len(fresh),
        checked_at=(item.mail_checked_at.strftime("%d.%m.%Y %H:%M")
                    if item.mail_checked_at else ""),
        messages=[
            {
                "subject": m.subject,
                "sender": m.sender,
                "kind": m.kind,
                "received_at": (m.received_at.strftime("%d.%m.%Y %H:%M")
                                if m.received_at else ""),
            }
            for m in fresh[:10]
        ],
    )
