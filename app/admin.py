from functools import wraps
from flask import Blueprint, render_template, request, redirect, url_for, flash, abort
from flask_login import login_required, current_user
from werkzeug.security import generate_password_hash

from app import db
from app.models import User, Log

bp = Blueprint("admin", __name__, url_prefix="/admin")


# ============================================================
# ДЕКОРАТОР: только админ
# ============================================================
def admin_required(f):
    @wraps(f)
    @login_required
    def wrapper(*args, **kwargs):
        if current_user.role != "admin":
            abort(403)  # Forbidden
        return f(*args, **kwargs)
    return wrapper


# ============================================================
# СПИСОК ПОЛЬЗОВАТЕЛЕЙ
# ============================================================
@bp.route("/")
@admin_required
def index():
    users = User.query.order_by(User.id.asc()).all()
    return render_template("admin.html", users=users)


# ============================================================
# СОЗДАНИЕ ПОЛЬЗОВАТЕЛЯ
# ============================================================
@bp.route("/users/add", methods=["POST"])
@admin_required
def user_add():
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "").strip()
    role = request.form.get("role", "user")
    ads_enabled = request.form.get("ads_enabled", "on") == "on"
    paypal_enabled = request.form.get("paypal_enabled", "on") == "on"
    must_change = request.form.get("must_change_password") == "on"

    if not username or not password:
        flash("Логин и пароль обязательны", "danger")
        return redirect(url_for("admin.index"))

    if User.query.filter_by(username=username).first():
        flash(f"Пользователь {username} уже существует", "warning")
        return redirect(url_for("admin.index"))

    u = User(
        username=username,
        password_hash=generate_password_hash(password),
        role=role,
        telegram_id=(request.form.get("telegram_id") or "").strip() or None,
        ads_enabled=ads_enabled,
        paypal_enabled=paypal_enabled,
        must_change_password=must_change,
    )
    db.session.add(u)
    db.session.commit()

    log = Log(
        user_id=current_user.id,
        username=current_user.username,
        action="admin_create_user",
        target=username,
        details=f"Роль: {role}; Ads: {'да' if ads_enabled else 'нет'}; "
                f"PayPal: {'да' if paypal_enabled else 'нет'}; "
                f"смена пароля при входе: {'да' if must_change else 'нет'}",
    )
    db.session.add(log)
    db.session.commit()

    flash(f"Пользователь {username} создан", "success")
    return redirect(url_for("admin.index"))


@bp.route("/users/<int:user_id>/ads", methods=["POST"])
@admin_required
def user_ads_toggle(user_id):
    """Включить/выключить раздел Ads у пользователя."""
    u = User.query.get_or_404(user_id)

    if u.role == "admin":
        flash("У админа Ads всегда включён", "warning")
        return redirect(url_for("admin.index"))

    u.ads_enabled = request.form.get("ads_enabled") == "on"
    db.session.commit()

    db.session.add(Log(
        user_id=current_user.id,
        username=current_user.username,
        action="admin_set_ads",
        target=u.username,
        details=f"ads_enabled={u.ads_enabled}",
    ))
    db.session.commit()

    flash(f"Ads для {u.username}: {'включён' if u.ads_enabled else 'выключен'}", "success")
    return redirect(url_for("admin.index"))


@bp.route("/users/<int:user_id>/paypal", methods=["POST"])
@admin_required
def user_paypal_toggle(user_id):
    """Включить/выключить раздел PayPal у пользователя."""
    u = User.query.get_or_404(user_id)

    if u.role == "admin":
        flash("У админа PayPal всегда включён", "warning")
        return redirect(url_for("admin.index"))

    u.paypal_enabled = request.form.get("paypal_enabled") == "on"
    db.session.commit()

    db.session.add(Log(
        user_id=current_user.id,
        username=current_user.username,
        action="admin_set_paypal",
        target=u.username,
        details=f"paypal_enabled={u.paypal_enabled}",
    ))
    db.session.commit()

    flash(
        f"PayPal для {u.username}: "
        f"{'включён' if u.paypal_enabled else 'выключен'}",
        "success",
    )
    return redirect(url_for("admin.index"))


@bp.route("/users/<int:user_id>/reset-password", methods=["POST"])
@admin_required
def user_reset_password(user_id):
    """Ставит временный пароль и заставляет пользователя задать свой."""
    u = User.query.get_or_404(user_id)

    temp = (request.form.get("password") or "").strip()
    if not temp:
        flash("Введите временный пароль", "danger")
        return redirect(url_for("admin.index"))

    u.password_hash = generate_password_hash(temp)
    u.must_change_password = True
    db.session.commit()

    db.session.add(Log(
        user_id=current_user.id,
        username=current_user.username,
        action="admin_reset_password",
        target=u.username,
        details="временный пароль, смена при входе",
    ))
    db.session.commit()

    flash(
        f"Временный пароль для {u.username} задан. "
        f"При входе он обязан будет придумать свой.",
        "success",
    )
    return redirect(url_for("admin.index"))


# ============================================================
# СМЕНА ПАРОЛЯ
# ============================================================
@bp.route("/users/<int:user_id>/password", methods=["POST"])
@admin_required
def user_change_password(user_id):
    u = User.query.get_or_404(user_id)
    new_password = request.form.get("password", "").strip()

    if not new_password:
        flash("Пароль не может быть пустым", "danger")
        return redirect(url_for("admin.index"))

    u.password_hash = generate_password_hash(new_password)
    db.session.commit()

    log = Log(
        user_id=current_user.id,
        username=current_user.username,
        action="admin_change_password",
        target=u.username,
        details="",
    )
    db.session.add(log)
    db.session.commit()

    flash(f"Пароль пользователя {u.username} изменён", "success")
    return redirect(url_for("admin.index"))


# ============================================================
# TELEGRAM ID ДЛЯ ПОЧТОВЫХ ОПОВЕЩЕНИЙ
# ============================================================
@bp.route("/users/<int:user_id>/telegram", methods=["POST"])
@admin_required
def user_telegram(user_id):
    u = User.query.get_or_404(user_id)
    value = (request.form.get("telegram_id") or "").strip()

    if value and not value.lstrip("-").isdigit():
        flash("Telegram ID — это число, например 6668127953", "danger")
        return redirect(url_for("admin.index"))

    u.telegram_id = value or None
    db.session.commit()

    db.session.add(Log(
        user_id=current_user.id,
        username=current_user.username,
        action="admin_set_telegram",
        target=u.username,
        details=f"telegram_id={u.telegram_id or '—'}",
    ))
    db.session.commit()

    flash(f"Telegram ID для {u.username} сохранён", "success")
    return redirect(url_for("admin.index"))


# ============================================================
# ADSPOWER АДРЕС ПОЛЬЗОВАТЕЛЯ (свой ПК)
# ============================================================
@bp.route("/users/<int:user_id>/adspower", methods=["POST"])
@admin_required
def user_adspower(user_id):
    u = User.query.get_or_404(user_id)
    value = (request.form.get("adspower_api_url") or "").strip()
    api_key = (request.form.get("adspower_api_key") or "").strip()

    if value and not value.startswith(("http://", "https://")):
        flash("Адрес должен начинаться с http:// или https://", "danger")
        return redirect(url_for("admin.index"))

    u.adspower_api_url = value.rstrip("/") or None
    # Пустое поле ключа не затирает сохранённый: иначе случайно сотрём.
    if api_key:
        u.adspower_api_key = api_key
    db.session.commit()

    db.session.add(Log(
        user_id=current_user.id,
        username=current_user.username,
        action="admin_set_adspower",
        target=u.username,
        details=f"adspower={u.adspower_api_url or 'общий'}; "
                f"key={'свой' if u.adspower_api_key else 'общий'}",
    ))
    db.session.commit()

    flash(f"Адрес AdsPower для {u.username} сохранён", "success")
    return redirect(url_for("admin.index"))


# ============================================================
# УДАЛЕНИЕ ПОЛЬЗОВАТЕЛЯ
# ============================================================
@bp.route("/users/<int:user_id>/delete", methods=["POST"])
@admin_required
def user_delete(user_id):
    u = User.query.get_or_404(user_id)

    if u.id == current_user.id:
        flash("Нельзя удалить самого себя", "danger")
        return redirect(url_for("admin.index"))

    if u.username == "admin":
        flash("Нельзя удалить главного админа", "danger")
        return redirect(url_for("admin.index"))

    username = u.username
    db.session.delete(u)
    db.session.commit()

    log = Log(
        user_id=current_user.id,
        username=current_user.username,
        action="admin_delete_user",
        target=username,
        details="",
    )
    db.session.add(log)
    db.session.commit()

    flash(f"Пользователь {username} удалён", "warning")
    return redirect(url_for("admin.index"))
# ============================================================
# СМЕНА ПРАВ ПОЛЬЗОВАТЕЛЯ
# ============================================================
@bp.route("/users/<int:user_id>/permissions", methods=["POST"])
@admin_required
def user_permissions(user_id):
    u = User.query.get_or_404(user_id)

    if u.role == "admin":
        flash("У админа всегда полные права", "warning")
        return redirect(url_for("admin.index"))

    u.can_view_others = request.form.get("can_view_others") == "on"
    u.can_edit_others = request.form.get("can_edit_others") == "on"
    u.adspower_group_name = (
        (request.form.get("adspower_group_name") or "").strip() or None
    )
    db.session.commit()

    log = Log(
        user_id=current_user.id,
        username=current_user.username,
        action="admin_change_permissions",
        target=u.username,
        details=(f"view={u.can_view_others}, edit={u.can_edit_others}, "
                 f"группа Ads={u.adspower_group_name or '—'}"),
    )
    db.session.add(log)
    db.session.commit()

    flash(f"Права {u.username} обновлены", "success")
    return redirect(url_for("admin.index"))
