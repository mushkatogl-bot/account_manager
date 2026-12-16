"""HTTP-слой витрины: приём webhook xRocket и настройки в админке."""
from __future__ import annotations

from flask import Blueprint, abort, current_app, jsonify, redirect, request, url_for
from flask_login import current_user, login_required

from app import db, shop
from app.models import ShopSetting

bp = Blueprint("shop", __name__)

WEBHOOK_PATH = "/webhooks/xrocket"


def install_path_tolerance(app):
    """WSGI-обёртка: терпимость к хвостовой точке в URL вебхука.

    В @xRocket адрес вводят вручную; точка на конце (".../webhooks/xrocket.")
    даёт другой путь и 404, а xRocket после 10 неудач отключает вебхуки всего
    приложения. Внутри маршрута спасать уже нечего: 404 поднимается на
    матчинге URL, до before_request, поэтому путь чистится до роутинга.
    """
    inner = app.wsgi_app

    def wrapped(environ, start_response):
        raw = environ.get("RAW_URI") or environ.get("PATH_INFO", "")
        path, _, query = raw.partition("?")
        clean = path.rstrip(".")
        if clean != path and clean == WEBHOOK_PATH:
            app.logger.warning("Нормализован путь вебхука: %r -> %r", path, clean)
            environ["PATH_INFO"] = clean
            if environ.get("RAW_URI") is not None:
                environ["RAW_URI"] = clean + ("?" + query if query else "")
        return inner(environ, start_response)

    app.wsgi_app = wrapped


@bp.post("/webhooks/xrocket")
def xrocket_webhook():
    """Принимает подписанные события xRocket Pay. Публичный, но защищён подписью."""
    raw_body = request.get_data()
    event = shop.xrocket.verify_signature(headers=request.headers, raw_body=raw_body)
    if event is None:
        abort(401)
    try:
        result, _ = shop.handle_event(event)
    except Exception:
        current_app.logger.exception("xRocket webhook processing failed")
        # 500 -> xRocket повторит доставку позже.
        abort(500)
    return jsonify({"result": result}), 200


@bp.post("/shop/enable")
@login_required
def enable():
    setting = _setting()
    setting.enabled = True
    setting.contact_username = request.form.get("contact_username", "").strip()[:64] or None
    db.session.commit()
    return redirect(request.referrer or url_for("routes.index"))


@bp.post("/shop/disable")
@login_required
def disable():
    setting = _setting()
    setting.enabled = False
    db.session.commit()
    return redirect(request.referrer or url_for("routes.index"))


@bp.post("/shop/pay")
@login_required
def save_pay():
    """Свой кошелёк xRocket: токен и секрет вебхука.

    Токен вводит сам продавец — деньги по его аккаунтам идут сразу ему,
    владелец чужие ключи не держит.
    """
    from app.models import User

    user = db.session.get(User, current_user.id)

    if request.form.get("clear"):
        user.xrocket_api_token = None
        user.xrocket_webhook_secret = None
    else:
        token = (request.form.get("xrocket_api_token") or "").strip()
        secret = (request.form.get("xrocket_webhook_secret") or "").strip()
        if token:
            user.xrocket_api_token = token[:255]
        if secret:
            user.xrocket_webhook_secret = secret[:255]

    db.session.commit()
    return redirect(request.referrer or url_for("routes.index"))


def _setting():
    setting = db.session.get(ShopSetting, current_user.id)
    if setting is None:
        setting = ShopSetting(user_id=current_user.id)
        db.session.add(setting)
    return setting
