"""HTTP-слой витрины: приём webhook xRocket и настройки в админке."""
from __future__ import annotations

from flask import Blueprint, abort, current_app, jsonify, redirect, request, url_for
from flask_login import current_user, login_required

from app import db, shop
from app.models import ShopSetting

bp = Blueprint("shop", __name__)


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


def _setting():
    setting = db.session.get(ShopSetting, current_user.id)
    if setting is None:
        setting = ShopSetting(user_id=current_user.id)
        db.session.add(setting)
    return setting
