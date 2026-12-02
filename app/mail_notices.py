import hashlib
import re
from secrets import compare_digest, token_urlsafe

from flask import Blueprint, abort, request, session
from flask_login import current_user, login_required
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app import db

bp = Blueprint('mail_notices', __name__)


class MailDevice(db.Model):
    __tablename__ = 'mail_devices'

    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    key_hash = db.Column(db.String(64), unique=True, nullable=False)
    user = db.relationship('User', backref=db.backref('mail_device', uselist=False, cascade='all, delete-orphan'))


class MailNotice(db.Model):
    __tablename__ = 'mail_notices'
    __table_args__ = (db.UniqueConstraint('account_id', 'event_id'),)

    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey('accounts.id', ondelete='CASCADE'), nullable=False, index=True)
    event_id = db.Column(db.String(64), nullable=False)
    seen = db.Column(db.Boolean, nullable=False, default=False)
    account = db.relationship('Account', backref=db.backref('mail_notices', cascade='all, delete-orphan'))


def _hash(key):
    return hashlib.sha256(key.encode()).hexdigest()


@bp.app_template_global()
def mail_csrf():
    if 'mail_csrf' not in session:
        session['mail_csrf'] = token_urlsafe(32)
    return session['mail_csrf']


def _check_csrf():
    token = session.get('mail_csrf')
    if not token or not compare_digest(request.headers.get('X-Mail-CSRF', '').encode(), token.encode()):
        abort(403)


@bp.post('/profile/mail-key')
@login_required
def mail_key():
    _check_csrf()
    device = db.session.get(MailDevice, current_user.id)
    if request.args.get('revoke') == '1':
        if device:
            db.session.delete(device)
            db.session.commit()
        return '', 204
    key = token_urlsafe(32)
    if device:
        device.key_hash = _hash(key)
    else:
        db.session.add(MailDevice(user_id=current_user.id, key_hash=_hash(key)))
    db.session.commit()
    return {'key': key}, 200, {'Cache-Control': 'no-store'}


@bp.post('/api/mail-notices')
def receive():
    from app.models import Account

    auth = request.headers.get('Authorization', '')
    if not re.fullmatch(r'Bearer [A-Za-z0-9_-]{43}', auth):
        return '', 401
    device = db.session.scalar(select(MailDevice).where(MailDevice.key_hash == _hash(auth[7:])))
    if device is None:
        return '', 401
    request.max_content_length = 2048
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or set(body) != {'email', 'event_id'}:
        return '', 400
    email, event_id = body['email'], body['event_id']
    if (not isinstance(email, str) or len(email) > 254 or not re.fullmatch(r'[^\s@]+@[^\s@]+', email)
            or not isinstance(event_id, str) or not re.fullmatch(r'[a-fA-F0-9-]{32,64}', event_id)):
        return '', 400
    matches = db.session.scalars(select(Account.id).where(
        Account.created_by == device.user_id, func.lower(func.trim(Account.email)) == email.lower(),
    ).limit(2)).all()
    if len(matches) != 1:
        return '', 204
    account_id = matches[0]
    event_id = event_id.lower()
    db.session.add(MailNotice(account_id=account_id, event_id=event_id))
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        duplicate = db.session.scalar(select(MailNotice.id).where(
            MailNotice.account_id == account_id, MailNotice.event_id == event_id,
        ))
        if duplicate is None:
            raise
    return '', 204


@bp.get('/profile/mail-notices')
@login_required
def pending():
    from app.models import Account

    rows = db.session.execute(select(MailNotice.account_id, func.max(MailNotice.id)).join(
        Account, Account.id == MailNotice.account_id,
    ).where(Account.created_by == current_user.id, MailNotice.seen.is_(False)).group_by(MailNotice.account_id))
    return {str(account_id): latest for account_id, latest in rows}, 200, {'Cache-Control': 'no-store'}


@bp.post('/profile/mail-notices/<int:account_id>/<int:latest>/seen')
@login_required
def seen(account_id, latest):
    from app.models import Account

    _check_csrf()
    owned = select(Account.id).where(Account.id == account_id, Account.created_by == current_user.id)
    db.session.execute(update(MailNotice).where(
        MailNotice.account_id.in_(owned), MailNotice.id <= latest, MailNotice.seen.is_(False),
    ).values(seen=True))
    db.session.commit()
    return '', 204
