"""Кнопки AdsPower: пул прокси, создание/снапшот/воссоздание профилей."""
from __future__ import annotations

from datetime import datetime

import time

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from app import adspower, adspower_profiles, db, proxies
from app.models import Account, Log, Proxy

bp = Blueprint("adspower_views", __name__)

# Пауза между аккаунтами в массовой операции: AdsPower ограничивает частоту
# запросов (cookies — примерно 1 запрос в секунду).
BULK_DELAY_SECONDS = 0.4


# ============================================================
# ПРАВА
# ============================================================
def _can_manage(account):
    if account.created_by == current_user.id:
        return True
    return current_user.role == "admin" or bool(current_user.can_edit_others)


def _ads_allowed(user=None):
    """Есть ли у пользователя Ads вообще (у КРИКа — нет)."""
    user = user or current_user
    return user.ads_available


@bp.before_request
def _block_ads_routes():
    """Пользователю без Ads все маршруты этого раздела закрыты."""
    if not current_user.is_authenticated:
        return None
    if not _ads_allowed():
        if request.path.startswith("/proxies"):
            return "Раздел «Прокси» отключён для вашей учётной записи.", 403
        return jsonify(
            ok=False,
            error="Ads отключён для вашей учётной записи.",
            ads_disabled=True,
        ), 403
    return None


def _get_account(acc_id):
    account = db.session.get(Account, acc_id)
    if account is None:
        return None, (jsonify(ok=False, error="Аккаунт не найден"), 404)
    if not _can_manage(account):
        return None, (jsonify(ok=False, error="Нет прав на этот аккаунт"), 403)
    return account, None


def _error(message, status=400):
    return jsonify(ok=False, error=message), status


# Предохранитель: если AdsPower недоступен, не ждём таймаут при каждом
# открытии карточки — минуту просто не пробуем связать профиль.
_link_state = {"ok": True, "until": 0.0}


def _try_link(account):
    import time

    if account.adspower_profile_id or not adspower.configured(account.created_by):
        return
    if not _link_state["ok"] and time.monotonic() < _link_state["until"]:
        return
    try:
        adspower_profiles.link_account(account)
    except adspower.ProfileNotFound:
        _link_state.update(ok=True)
    except adspower.AdsPowerError:
        _link_state.update(ok=False, until=time.monotonic() + 60)


def _profile_error(error, status=502):
    """AdsPowerError/ProfileError -> ответ с понятным текстом."""
    return jsonify(ok=False, error=str(error)), status


# ============================================================
# СОСТОЯНИЕ ПРОФИЛЯ ДЛЯ МОДАЛКИ
# ============================================================
@bp.route("/account/<int:acc_id>/adspower/info")
@login_required
def info(acc_id):
    account, error = _get_account(acc_id)
    if error:
        return error

    _try_link(account)

    snapshot = account.adspower_snapshot_data or {}
    proxy = account.proxy_record

    # Профиль могли удалить руками в AdsPower: проверяем, жив ли сохранённый id.
    profile_missing = False
    if account.adspower_profile_id and adspower.configured(account.created_by):
        try:
            profile_missing = adspower.profile_by_id(
                account.adspower_profile_id, account.created_by
            ) is None
        except adspower.AdsPowerError:
            profile_missing = False  # Ads недоступен — не пугаем зря

    return jsonify(
        ok=True,
        configured=adspower.configured(account.created_by),
        profile_id=account.adspower_profile_id,
        profile_missing=profile_missing,
        is_on_pc=bool(account.is_on_pc),
        created_at=_fmt(account.adspower_created_at),
        deleted_at=_fmt(account.adspower_deleted_at),
        cookies_at=_fmt(account.adspower_cookies_at),
        can_recreate=account.can_recreate_profile,
        snapshot_at=snapshot.get("snapshot_at") and _iso(snapshot.get("snapshot_at")),
        proxy={
            "address": proxy.address if proxy else "",
            "status": proxy.status if proxy else "",
            "username": proxy.username if proxy else "",
            "one_line": proxy.one_line if proxy else "",
            "stats_url": (proxy.stats_url if proxy else "") or "",
        },
        snapshot_proxy=(snapshot.get("proxy") or {}).get("proxy_host") or "",
        snapshot_proxy_line=_proxy_line(snapshot.get("proxy") or {}),
        snapshot_username=snapshot.get("username") or "",
        snapshot_group=snapshot.get("group_name") or "",
        snapshot_fakey=snapshot.get("fakey") or "",
        snapshot_cookies=len(snapshot.get("cookies") or []),
        has_cookies=bool(account.cookies_text),
        free_proxies=proxies.free_count(account.created_by),
    )


def _proxy_line(proxy):
    """Одна строка прокси с логином и паролем — для копирования."""
    if not proxy.get("proxy_host"):
        return ""
    auth = ""
    if proxy.get("proxy_user"):
        auth = f"{proxy['proxy_user']}:{proxy.get('proxy_password') or ''}@"
    return f"{proxy.get('proxy_type') or 'http'}://{auth}{proxy['proxy_host']}:{proxy.get('proxy_port') or ''}"


def _fmt(value):
    return value.strftime("%d.%m.%Y %H:%M") if value else ""


def _iso(value):
    try:
        return datetime.fromisoformat(str(value)).strftime("%d.%m.%Y %H:%M")
    except (TypeError, ValueError):
        return str(value or "")


# ============================================================
# СОЗДАТЬ ПРОФИЛЬ
# ============================================================
@bp.route("/account/<int:acc_id>/adspower/create", methods=["POST"])
@login_required
def create(acc_id):
    account, error = _get_account(acc_id)
    if error:
        return error

    try:
        profile_id = adspower_profiles.create_for_account(account)
    except adspower.AdsPowerNotConfigured as problem:
        return _error(str(problem), 503)
    except adspower_profiles.ProfileError as problem:
        return _error(str(problem), 400)
    except adspower.ProfileNotFound as problem:
        return _error(str(problem), 404)
    except adspower.AdsPowerError as problem:
        current_app.logger.warning("AdsPower create %s: %s", account.email, problem)
        return _profile_error(problem)

    return jsonify(ok=True, profile_id=profile_id, is_on_pc=True)


# ============================================================
# СНЯТЬ СНАПШОТ И УДАЛИТЬ ПРОФИЛЬ
# ============================================================
@bp.route("/account/<int:acc_id>/adspower/snapshot-delete", methods=["POST"])
@login_required
def snapshot_delete(acc_id):
    account, error = _get_account(acc_id)
    if error:
        return error

    try:
        snapshot = adspower_profiles.snapshot_and_delete(account)
    except adspower_profiles.ProfileError as problem:
        return _error(str(problem), 502)
    except adspower.AdsPowerError as problem:
        return _profile_error(problem)

    return jsonify(
        ok=True,
        cookies=len(snapshot.get("cookies") or []),
        cookies_text=account.cookies_text or "",
        proxy=(snapshot.get("proxy") or {}).get("proxy_host") or "",
        can_recreate=account.can_recreate_profile,
    )


# ============================================================
# ЗАБЫТЬ ПРОФИЛЬ (его удалили руками в AdsPower)
# ============================================================
@bp.route("/account/<int:acc_id>/adspower/forget", methods=["POST"])
@login_required
def forget(acc_id):
    account, error = _get_account(acc_id)
    if error:
        return error

    old_id = adspower_profiles.forget_profile(account)
    return jsonify(
        ok=True,
        forgotten=old_id or "",
        profile_id=None,
        is_on_pc=False,
        can_recreate=account.can_recreate_profile,
    )


# ============================================================
# ВОССОЗДАТЬ ПРОФИЛЬ
# ============================================================
@bp.route("/account/<int:acc_id>/adspower/recreate", methods=["POST"])
@login_required
def recreate(acc_id):
    account, error = _get_account(acc_id)
    if error:
        return error

    try:
        profile_id = adspower_profiles.recreate_for_account(account)
    except adspower.AdsPowerNotConfigured as problem:
        return _error(str(problem), 503)
    except adspower_profiles.ProfileError as problem:
        return _error(str(problem), 400)
    except adspower.AdsPowerError as problem:
        return _profile_error(problem)

    return jsonify(ok=True, profile_id=profile_id, is_on_pc=True)


# ============================================================
# ОБНОВИТЬ КУКИ
# ============================================================
@bp.route("/account/<int:acc_id>/adspower/proxy-replace", methods=["POST"])
@login_required
def proxy_replace(acc_id):
    """Меняет прокси аккаунта на новую из пула (старая уходит в мусор)."""
    account, error = _get_account(acc_id)
    if error:
        return error

    try:
        new, old = adspower_profiles.replace_proxy(account)
    except adspower_profiles.ProfileError as problem:
        return _error(str(problem), 400)
    except adspower.AdsPowerNotConfigured as problem:
        return _error(str(problem), 503)
    except adspower.AdsPowerError as problem:
        return _profile_error(problem)

    return jsonify(
        ok=True,
        proxy=new.one_line,
        address=new.address,
        old=(old.address if old else ""),
        old_status=(old.status if old else ""),
        profile_updated=bool(account.adspower_profile_id),
    )


@bp.route("/account/<int:acc_id>/adspower/pull", methods=["POST"])
@login_required
def pull(acc_id):
    account, error = _get_account(acc_id)
    if error:
        return error

    try:
        pulled = adspower_profiles.pull_cookies(account)
    except adspower_profiles.ProfileError as problem:
        return _error(str(problem), 400)
    except adspower.ProfileNotFound as problem:
        return _error(str(problem), 404)
    except adspower.AdsPowerError as problem:
        return _profile_error(problem)

    return jsonify(
        ok=True,
        cookies=pulled.text,
        count=pulled.count,
        total=pulled.total,
        profile_id=pulled.profile_id,
        synced_at=account.adspower_cookies_at.strftime("%d.%m.%Y %H:%M"),
    )


# ============================================================
# КУКИ ИЗ СНАПШОТА
# ============================================================
@bp.route("/account/<int:acc_id>/adspower/cookies-from-snapshot", methods=["POST"])
@login_required
def cookies_from_snapshot(acc_id):
    """Возвращает в аккаунт cookies, сохранённые в снапшоте профиля."""
    account, error = _get_account(acc_id)
    if error:
        return error

    snapshot = account.adspower_snapshot_data or {}
    cookies = snapshot.get("cookies") or []
    if not cookies:
        return _error("В снапшоте нет cookies", 400)

    text = json.dumps(cookies, ensure_ascii=False, indent=2)
    account.cookies_text = text
    account.adspower_cookies_at = datetime.utcnow()
    adspower_profiles.mark_logged_in(account, reason="куки возвращены из снапшота")
    db.session.add(Log(
        user_id=current_user.id,
        username=current_user.username,
        action="adspower_cookies_from_snapshot",
        target=account.email,
        details=f"cookies из снапшота: {len(cookies)}",
    ))
    db.session.commit()

    return jsonify(
        ok=True,
        cookies=text,
        count=len(cookies),
        synced_at=account.adspower_cookies_at.strftime("%d.%m.%Y %H:%M"),
    )


# ============================================================
# МАССОВЫЕ ДЕЙСТВИЯ
# ============================================================
@bp.route("/accounts/bulk/adspower", methods=["POST"])
@login_required
def bulk():
    action = ""
    ids = []
    if request.is_json:
        data = request.get_json(silent=True) or {}
        action = str(data.get("action") or "").strip()
        ids = data.get("ids") or []
    else:
        action = (request.form.get("action") or "").strip()
        ids = request.form.getlist("ids")

    results = []
    for raw_id in ids:
        try:
            acc_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        account = db.session.get(Account, acc_id)
        if account is None or not _can_manage(account):
            results.append({"id": acc_id, "ok": False, "error": "нет доступа"})
            continue
        result = _bulk_one(action, account)
        result["id"] = acc_id
        result["email"] = account.email
        results.append(result)
        # AdsPower не любит частые запросы (лимит ~1 запрос в секунду
        # на cookies) — между аккаунтами делаем паузу.
        time.sleep(BULK_DELAY_SECONDS)

    done = sum(1 for item in results if item.get("ok"))
    skipped = sum(1 for item in results if item.get("skipped"))
    return jsonify(
        ok=True, done=done, total=len(results), skipped=skipped, results=results
    )


def _bulk_one(action, account):
    try:
        if action == "create":
            if account.adspower_profile_id:
                return {"ok": True, "skipped": True, "note": "профиль уже есть"}
            adspower_profiles.create_for_account(account)
            return {"ok": True}
        if action == "pull":
            if not account.adspower_profile_id:
                return {"ok": True, "skipped": True, "note": "профиля нет"}
            adspower_profiles.pull_cookies(account)
            return {"ok": True}
        if action == "snapshot-delete":
            if not account.adspower_profile_id:
                # Профиля уже нет: повторять нечего, снапшот не трогаем.
                return {"ok": True, "skipped": True, "note": "профиля уже нет"}
            adspower_profiles.snapshot_and_delete(account)
            return {"ok": True}
    except (adspower_profiles.ProfileError, adspower.AdsPowerError) as problem:
        db.session.rollback()
        return {"ok": False, "error": str(problem)[:200]}
    return {"ok": False, "error": "неизвестное действие"}


# ============================================================
# ПУЛ ПРОКСИ
# ============================================================
def _admin_only():
    return current_user.role == "admin"


def _proxy_pool_page(pool):
    # У каждого свой пул: каждый видит и пополняет только свои прокси.
    # pool="ads" — обычный пул для AdsPower, pool="reg" — пул для
    # автоматической регистрации KA (только админ).
    owner_id = current_user.id
    endpoint = (
        "adspower_views.proxy_pool_registration" if pool == "reg"
        else "adspower_views.proxy_pool"
    )

    message = None
    errors = []
    if request.method == "POST":
        text = request.form.get("lines", "")
        proxy_type = (request.form.get("proxy_type") or "http").strip().lower()
        if proxy_type not in ("http", "socks5"):
            proxy_type = "http"
        added, skipped, bad = proxies.import_text(
            text, owner_id, default_type=proxy_type, purpose=pool
        )
        message = f"Добавлено: {added}"
        if skipped:
            message += f", уже были: {skipped}"
        if bad:
            errors = bad[:10]
        db.session.add(Log(
            user_id=current_user.id,
            username=current_user.username,
            action="proxies_import",
            target=("pool_reg" if pool == "reg" else "pool"),
            details=f"добавлено {added}, дублей {skipped}, ошибок {len(bad)}",
        ))
        db.session.commit()

    page = max(1, request.args.get("page", 1, type=int))
    query_text = (request.args.get("q") or "").strip()
    per_page = 100

    base = Proxy.query.filter(Proxy.owner_id == owner_id, Proxy.purpose == pool)
    if query_text:
        # Ищем по адресу, логину и почте привязанного аккаунта: все прокси
        # bpproxy выглядят одинаково (один host:port), различить их можно
        # только по аккаунту или логину.
        like = f"%{query_text}%"
        base = base.outerjoin(Account, Account.id == Proxy.account_id).filter(
            db.or_(
                Proxy.host.ilike(like),
                Proxy.username.ilike(like),
                Proxy.password.ilike(like),
                Proxy.note.ilike(like),
                Account.email.ilike(like),
            )
        )

    total = base.count()
    rows = (
        base.order_by(Proxy.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )
    counts = proxies.stats(owner_id, purpose=pool)

    return render_template(
        "proxies.html",
        rows=rows,
        counts=counts,
        total=total,
        page=page,
        q=query_text,
        pages=max(1, (total + per_page - 1) // per_page),
        message=message,
        errors=errors,
        pool=pool,
        pool_endpoint=endpoint,
        anyip_api_ready=bool(
            (current_app.config.get("ANYIP_API_KEY") or "").strip()
            and (current_app.config.get("ANYIP_TEAM_ID") or "").strip()
        ),
        anyip=_anyip_status_data() if pool == "reg" else None,
    )


@bp.route("/proxies", methods=["GET", "POST"])
@login_required
def proxy_pool():
    return _proxy_pool_page("ads")


@bp.route("/proxies/registration", methods=["GET", "POST"])
@login_required
def proxy_pool_registration():
    """Отдельный пул прокси для авторегистрации KA через облачный телефон."""
    if not _admin_only():
        abort(403)
    return _proxy_pool_page("reg")


@bp.route("/proxies/registration/generate", methods=["POST"])
@login_required
def proxy_pool_generate():
    """Пополняет пул регистрации: AnyIP residential DE или GhostX mobile."""
    if not _admin_only():
        abort(403)
    from app import ka_register

    quantity = request.form.get("quantity", 100, type=int) or 100
    quantity = max(1, min(quantity, 500))
    provider = (request.form.get("provider") or "").strip().lower()
    if not provider:
        provider = (current_app.config.get("REGISTER_PROXY_PROVIDER") or "anyip").lower()
    label = "AnyIP" if provider in ("anyip", "residential", "res") else "GhostX"
    try:
        result = ka_register.refill_pool(
            current_user.id, quantity=quantity, provider=provider,
            log=lambda message: current_app.logger.info("%s", message),
        )
    except Exception as error:  # noqa: BLE001 — показываем текст в интерфейсе
        current_app.logger.warning("%s refill failed: %s", label, error)
        flash(f"{label}: не удалось сгенерировать прокси: {error}", "danger")
        return redirect(url_for("adspower_views.proxy_pool_registration"))

    flash(
        f"{label}: сгенерировано {result.get('generated', 0)}, "
        f"добавлено уникальных {result.get('added', 0)}, "
        f"пропущено {result.get('skipped', 0)}.",
        "success" if result.get("added") else "warning",
    )
    db.session.add(Log(
        user_id=current_user.id, username=current_user.username,
        action="proxies_generate", target=f"pool_reg:{label}",
        details=f"сгенерировано {result.get('generated', 0)}, добавлено {result.get('added', 0)}",
    ))
    db.session.commit()
    return redirect(url_for("adspower_views.proxy_pool_registration"))


@bp.route("/proxies/anyip", methods=["GET"])
@login_required
def anyip_status():
    """Тариф, расход трафика и профили AnyIP через REST API."""
    if not _admin_only():
        abort(403)
    return jsonify(_anyip_status_data())


_ANYIP_CACHE = {"at": None, "data": None}


def _anyip_status_data(force=False):
    """Тариф/расход AnyIP. Кэш на 2 минуты, чтобы не дёргать API на каждый рендер."""
    from datetime import datetime, timedelta
    from app import anyip

    now = datetime.utcnow()
    cached = _ANYIP_CACHE.get("data")
    if (
        not force
        and cached is not None
        and _ANYIP_CACHE.get("at")
        and now - _ANYIP_CACHE["at"] < timedelta(minutes=2)
    ):
        return cached

    data = {
        "configured": bool((current_app.config.get("ANYIP_USER") or "").strip()),
        "api_key": bool((current_app.config.get("ANYIP_API_KEY") or "").strip()),
        "team_id": bool((current_app.config.get("ANYIP_TEAM_ID") or "").strip()),
        "provider": (current_app.config.get("REGISTER_PROXY_PROVIDER") or "anyip"),
        "errors": {},
    }
    if data["api_key"] and data["team_id"]:
        try:
            sub = anyip.subscription()
            use = anyip.usage()
            gb = lambda value: round((value or 0) / 1024 ** 3, 2)  # noqa: E731
            data.update({
                "plan": (sub.get("plan") or {}).get("name") or "",
                "valid_until": sub.get("valid_until") or "",
                "used_gb": gb(use.get("consumption_bytes")),
                "quota_gb": gb(use.get("quota_bytes")),
                "remaining_gb": gb(use.get("remaining_bytes")),
                "accounts": (
                    f"{use.get('proxy_accounts_used') or 0}/"
                    f"{use.get('proxy_account_quota') or 0}"
                ),
            })
        except Exception as error:  # noqa: BLE001
            data["errors"]["usage"] = str(error)[:200]
    _ANYIP_CACHE["at"] = now
    _ANYIP_CACHE["data"] = data
    return data


@bp.route("/proxies/registration/export", methods=["GET"])
@login_required
def proxy_export():
    """Список прокси текстом в формате host:port:user:pass (как у Макса)."""
    if not _admin_only():
        abort(403)
    pool = "reg" if request.args.get("pool") == "reg" else "ads"
    status = (request.args.get("status") or "").strip().lower()
    query = Proxy.query.filter_by(owner_id=current_user.id, purpose=pool)
    if status in ("free", "busy", "dead", "used"):
        query = query.filter_by(status=status)
    rows = query.order_by(Proxy.id.asc()).all()
    lines = [
        f"{proxy.host}:{proxy.port}:{proxy.username or ''}:{proxy.password or ''}"
        for proxy in rows
    ]
    return (
        "\n".join(lines) + ("\n" if lines else ""),
        200,
        {
            "Content-Type": "text/plain; charset=utf-8",
            "Content-Disposition": (
                f"inline; filename=proxies_{pool}_{status or 'all'}.txt"
            ),
        },
    )


@bp.route("/proxies/<int:proxy_id>/status", methods=["POST"])
@login_required
def proxy_status(proxy_id):
    proxy = db.session.get(Proxy, proxy_id)
    if proxy is None:
        return jsonify(ok=False, error="прокси не найдена"), 404
    if proxy.owner_id != current_user.id and current_user.role != "admin":
        return jsonify(ok=False, error="нет доступа"), 403
    status = (request.form.get("status") or "").strip()
    if status not in {"free", "dead"}:
        return jsonify(ok=False, error="недопустимый статус"), 400
    if proxy.status == "busy":
        return jsonify(ok=False, error="прокси занята аккаунтом"), 400
    proxy.status = status
    db.session.commit()
    return jsonify(ok=True, status=proxy.status)


@bp.route("/proxies/check", methods=["POST"])
@login_required
def proxy_check():
    """Проверяет прокси и помечает нерабочие как мёртвые."""
    limit = request.form.get("limit", 20, type=int) or 20
    pool = (request.form.get("purpose") or "").strip().lower()
    if pool == "reg" and current_user.role != "admin":
        return jsonify(ok=False, error="Пул регистрации доступен только админу"), 403
    query = Proxy.query.filter(Proxy.status.in_(["free", "busy"]))
    if pool in ("ads", "reg"):
        query = query.filter(Proxy.purpose == pool)
    if current_user.role != "admin":
        query = query.filter(Proxy.owner_id == current_user.id)
    rows = query.order_by(Proxy.id.asc()).limit(limit).all()

    good, bad = [], []
    for proxy in rows:
        ok, ip, reason = proxies.check_proxy(proxy)
        if ok:
            good.append({"id": proxy.id, "ip": ip})
        else:
            bad.append({"id": proxy.id, "ip": ip, "reason": reason})
            # Занятую не помечаем мёртвой — она уже у аккаунта.
            if proxy.status == "free":
                proxy.status = "dead"
                proxy.note = (reason or "")[:255]

    db.session.add(Log(
        user_id=current_user.id,
        username=current_user.username,
        action="proxies_checked",
        target="pool",
        details=f"проверено {len(rows)}, рабочих {len(good)}, отбраковано {len(bad)}",
    ))
    db.session.commit()

    return jsonify(ok=True, checked=len(rows), good=good, bad=bad)


@bp.route("/proxies/<int:proxy_id>/delete", methods=["POST"])
@login_required
def proxy_delete(proxy_id):
    proxy = db.session.get(Proxy, proxy_id)
    if proxy is None:
        return jsonify(ok=False, error="прокси не найдена"), 404
    if proxy.owner_id != current_user.id and current_user.role != "admin":
        return jsonify(ok=False, error="нет доступа"), 403
    if proxy.status == "busy":
        return jsonify(ok=False, error="прокси занята аккаунтом"), 400
    db.session.delete(proxy)
    db.session.commit()
    return jsonify(ok=True)


@bp.route("/proxies/<int:proxy_id>/type", methods=["POST"])
@login_required
def proxy_type(proxy_id):
    """Сменить тип прокси (http / socks5) у уже загруженной."""
    proxy = db.session.get(Proxy, proxy_id)
    if proxy is None:
        return jsonify(ok=False, error="прокси не найдена"), 404
    if proxy.owner_id != current_user.id and current_user.role != "admin":
        return jsonify(ok=False, error="нет доступа"), 403
    if proxy.status == "busy":
        return jsonify(
            ok=False, error="прокси занята аккаунтом — тип менять нельзя"
        ), 400
    new_type = (request.form.get("type") or "").strip().lower()
    if new_type not in ("http", "socks5"):
        return jsonify(ok=False, error="недопустимый тип"), 400
    proxy.proxy_type = new_type
    if proxy.status == "dead":
        # Мёртвой она могла стать из-за неверного типа — даём шанс проверить.
        proxy.status = "free"
        proxy.note = None
    db.session.add(Log(
        user_id=current_user.id, username=current_user.username,
        action="proxy_type_changed", target=proxy.address,
        details=f"тип: {new_type}",
    ))
    db.session.commit()
    return jsonify(ok=True, type=new_type)


@bp.route("/proxies/delete", methods=["POST"])
@login_required
def proxy_delete_bulk():
    """Массовое удаление прокси: выбранные галочками или весь свой пул.

    Пул у каждого свой — админ тоже чистит свои, а не чужие: список на
    странице показывает только свои. Занятые аккаунтами прокси не удаляем,
    иначе профиль останется без записи; их возвращаем в «пропущено».
    """
    payload = request.get_json(silent=True) or request.form
    delete_all = str(payload.get("all") or "").lower() in ("1", "true", "on")
    pool = str(payload.get("purpose") or "ads").strip().lower()
    if pool not in ("ads", "reg"):
        pool = "ads"
    if pool == "reg" and current_user.role != "admin":
        return jsonify(ok=False, error="Пул регистрации доступен только админу"), 403

    query = Proxy.query.filter(Proxy.owner_id == current_user.id, Proxy.purpose == pool)
    if not delete_all:
        raw = payload.get("ids") or []
        if isinstance(raw, str):
            raw = raw.split(",")
        ids = []
        for value in raw:
            try:
                ids.append(int(value))
            except (TypeError, ValueError):
                continue
        if not ids:
            return jsonify(ok=False, error="Не выбраны прокси"), 400
        query = query.filter(Proxy.id.in_(ids))

    rows = query.all()
    removed, skipped = 0, 0
    for proxy in rows:
        if proxy.status == "busy":
            skipped += 1
            continue
        db.session.delete(proxy)
        removed += 1

    db.session.add(Log(
        user_id=current_user.id,
        username=current_user.username,
        action="proxies_deleted",
        target=("pool_reg" if pool == "reg" else "pool"),
        details=f"{'весь пул' if delete_all else 'выбранные'}: "
                f"удалено {removed}, занято аккаунтами (пропущено) {skipped}",
    ))
    db.session.commit()
    return jsonify(ok=True, removed=removed, skipped=skipped)


# ============================================================
# СИНХРОНИЗАЦИЯ С ADS POWER
# ============================================================
@bp.route("/adspower/sync", methods=["POST"])
@login_required
def sync():
    owner_id = None if current_user.role == "admin" else current_user.id
    try:
        linked, ambiguous, total = adspower_profiles.sync_links(owner_id)
    except adspower.AdsPowerError as problem:
        return _profile_error(problem)

    return jsonify(
        ok=True,
        linked=len(linked),
        total_profiles=total,
        ambiguous=ambiguous[:20],
        emails=linked[:20],
    )


@bp.route("/adspower/reconcile", methods=["POST"])
@login_required
def reconcile():
    """Сверяет записи сайта со списком профилей AdsPower.

    Нужно, когда профили удаляют или пересоздают прямо в Ads Browser:
    сайт забывает мёртвые id и привязывает новые, чтобы кнопка «Создать
    профиль» снова работала.
    """
    owner_id = None if current_user.role == "admin" else current_user.id
    relinked, forgotten, checked = adspower_profiles.reconcile_profiles(owner_id)
    db.session.add(Log(
        user_id=current_user.id,
        username=current_user.username,
        action="adspower_reconcile",
        target="profiles",
        details=f"проверено {checked}, привязано заново {relinked}, "
                f"забыто {forgotten}",
    ))
    db.session.commit()
    return jsonify(ok=True, relinked=relinked, forgotten=forgotten, checked=checked)


# ============================================================
# ПЕРЕВОД СТАРЫХ ПРОФИЛЕЙ НА НОВУЮ СХЕМУ
# ============================================================
@bp.route("/adspower/migrate")
@login_required
def migrate_page():
    # Показываем только свои аккаунты и свой AdsPower.
    owner_id = current_user.id

    query = Account.query.filter(
        db.or_(Account.adspower_profile_id.isnot(None), Account.is_on_pc.is_(True))
    )
    if current_user.role != "admin":
        query = query.filter(Account.created_by == owner_id)
    accounts = query.order_by(Account.id.asc()).all()

    profiles = {}
    problem = None
    if adspower.configured(owner_id):
        try:
            profiles = {
                str(item.get("name") or "").strip().casefold(): item
                for item in adspower.list_profiles(owner_id)
            }
        except adspower.AdsPowerError as error:
            problem = str(error)

    rows = []
    for account in accounts:
        profile = profiles.get((account.email or "").strip().casefold()) or {}
        config = profile.get("user_proxy_config") or {}
        rows.append({
            "account": account,
            "profile_id": account.adspower_profile_id or profile.get("profile_id") or "",
            "found": bool(profile),
            "proxy_host": config.get("proxy_host") or "",
            "proxy_port": config.get("proxy_port") or "",
            "cookies": bool(account.cookies_text),
            "snapshot": account.can_recreate_profile,
        })

    return render_template(
        "adspower_migrate.html",
        rows=rows,
        problem=problem,
        configured=adspower.configured(owner_id),
        free_proxies=proxies.free_count(owner_id),
    )