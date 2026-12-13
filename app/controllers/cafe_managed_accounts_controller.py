"""Staff management and kiosk sign-in for cafe-managed accounts.

Staff routes use the named staff session (same as wallet top-ups). Kiosk
routes are authenticated by the PC's link session token, exactly like
``/api/cafe/agent/qr``, so a managed password only works on PCs linked to
the cafe that created the account.
"""
from flask import Blueprint, jsonify, request
from flask_jwt_extended import jwt_required

from app.extension.extensions import db
from app.services.cafe_wallet_service import CafeError
from app.services import cafe_managed_accounts as managed

bp_managed = Blueprint('cafe_managed_accounts', __name__, url_prefix='/api/cafe')
STAFF_PERMISSIONS = ('wallet.topup', 'account.manage')


@bp_managed.errorhandler(CafeError)
def managed_error(error):
    db.session.rollback()
    payload = dict(error=error.message, code=getattr(error, 'code', None) or 'request_failed')
    payload.update(getattr(error, 'extra', {}) or {})
    response = jsonify(payload)
    response.status_code = error.status
    if payload.get('retry_after'):
        response.headers['Retry-After'] = str(payload['retry_after'])
    response.headers['Cache-Control'] = 'private, no-store'
    return response


def _private(payload, status=200):
    response = jsonify(payload)
    response.status_code = status
    response.headers['Cache-Control'] = 'private, no-store'
    return response


def _staff(vendor_id):
    from app.controllers.cafe_wallet_controller import staff_actor
    return staff_actor(vendor_id, STAFF_PERMISSIONS)


# ------------------------------------------------------------------ staff API

def _int_arg(name, default):
    value = request.args.get(name)
    if value in (None, ''):
        return default
    if not value.isascii() or not value.isdecimal() or len(value) > 6:
        raise managed.ManagedError(f'{name} must be a whole number')
    return int(value)


@bp_managed.get('/<int:vendor_id>/managed-accounts')
@jwt_required()
def list_accounts(vendor_id):
    _staff(vendor_id)
    args = request.args
    return _private(managed.list_page(
        vendor_id, q=args.get('q'), status=args.get('status'), sort=args.get('sort'),
        limit=_int_arg('limit', 50), offset=_int_arg('offset', 0)))


@bp_managed.post('/<int:vendor_id>/managed-accounts')
@jwt_required()
def create_account(vendor_id):
    actor = _staff(vendor_id)
    row, generated = managed.create_account(vendor_id, request.get_json(silent=True), actor)
    db.session.commit()
    return _private(dict(account=managed.staff_view(row), temporary_password=generated), 201)


@bp_managed.get('/<int:vendor_id>/managed-accounts/<int:user_id>')
@jwt_required()
def get_account(vendor_id, user_id):
    _staff(vendor_id)
    from app.models.cafe_wallet import CafeWallet
    from app.services.kid_credit import dues_by_user
    row = managed.get_account(vendor_id, user_id)
    return _private(dict(account=managed.staff_view(row, CafeWallet.query.filter_by(
        vendor_id=vendor_id, user_id=user_id).first(), dues_by_user(vendor_id, [user_id]).get(user_id, 0))))


@bp_managed.get('/<int:vendor_id>/managed-accounts/<int:user_id>/dues')
@jwt_required()
def account_dues(vendor_id, user_id):
    """Unpaid kid PC sessions on this kid's Gamer credit account, newest first."""
    _staff(vendor_id)
    from app.services.kid_credit import history
    managed.get_account(vendor_id, user_id)
    return _private(history(vendor_id, user_id))


@bp_managed.get('/<int:vendor_id>/kid-session-dues')
@jwt_required()
def kid_session_dues(vendor_id):
    """Open kid-session dues per gamer, for the Gamer credit page (cafe-scoped)."""
    from app.controllers.cafe_wallet_controller import staff_actor
    staff_actor(vendor_id, ('credit.manage', 'wallet.topup', 'account.manage'))
    from app.services.kid_credit import KidSessionCreditLink, serialize
    rows = KidSessionCreditLink.query.filter_by(vendor_id=vendor_id).filter(
        KidSessionCreditLink.status == 'open').order_by(KidSessionCreditLink.created_at.desc()).limit(500).all()
    user_id = request.args.get('user_id')
    if user_id and user_id.isdecimal():
        rows = [r for r in rows if r.user_id == int(user_id)]
    return _private(dict(items=[dict(serialize(r), user_id=r.user_id) for r in rows]))


@bp_managed.patch('/<int:vendor_id>/managed-accounts/<int:user_id>')
@jwt_required()
def update_account(vendor_id, user_id):
    actor = _staff(vendor_id)
    row = managed.update_account(vendor_id, user_id, request.get_json(silent=True), actor)
    db.session.commit()
    return _private(dict(account=managed.staff_view(row)))


@bp_managed.delete('/<int:vendor_id>/managed-accounts/<int:user_id>')
@jwt_required()
def delete_account(vendor_id, user_id):
    actor = _staff(vendor_id)
    removed = managed.delete_account(vendor_id, user_id, actor)
    db.session.commit()
    return _private(dict(deleted=True, **removed))


@bp_managed.post('/<int:vendor_id>/managed-accounts/<int:user_id>/password')
@jwt_required()
def reset_password(vendor_id, user_id):
    actor = _staff(vendor_id)
    row, generated = managed.reset_password(vendor_id, user_id, request.get_json(silent=True), actor)
    db.session.commit()
    return _private(dict(account=managed.staff_view(row), temporary_password=generated))


# ------------------------------------------------------------------ kiosk API

def _kiosk_context():
    from app.controllers.cafe_wallet_controller import agent_link, checkout_details, signer
    try:
        link = agent_link()
    except CafeError as error:
        raise managed.ManagedError(error.message, error.status, 'pc_auth_failed')
    return link, checkout_details, signer


@bp_managed.post('/agent/managed/login')
def kiosk_login():
    link, details, signer = _kiosk_context()
    return _private(managed.kiosk_login(link, request.get_json(silent=True), details, signer))


@bp_managed.post('/agent/managed/password')
def kiosk_change_password():
    link, details, signer = _kiosk_context()
    return _private(managed.kiosk_change_password(link, request.get_json(silent=True), details, signer))
