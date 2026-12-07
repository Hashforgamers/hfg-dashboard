"""Hash super admin rules for cafes pushing booked gamers back ("delay strikes").

Called server to server by hfg-onboard (super admin console backend) with the
shared SUPER_ADMIN_API_KEY, the same way it manages the subscription catalog.
hfg-onboard checks the team member's role and writes its audit log; it passes the
member's name as ``actor`` so strike forgiveness and policy edits are attributed.
"""
import hmac
import os

from flask import Blueprint, jsonify, request

from app.extension.extensions import db
from app.services import session_end_decision as decisions
from app.services.cafe_wallet_service import CafeError

bp_delay_strikes = Blueprint('delay_strikes', __name__)


def _admin_key():
    header = (request.headers.get('Authorization') or '').strip()
    if header.lower().startswith('bearer '):
        return header.split(' ', 1)[1].strip()
    return (request.headers.get('x-admin-key') or '').strip()


@bp_delay_strikes.before_request
def require_admin_key():
    expected = (os.getenv('SUPER_ADMIN_API_KEY') or '').strip()
    if not expected:
        return jsonify(success=False, message='Super-admin access is not configured'), 503
    if not hmac.compare_digest(_admin_key(), expected):
        return jsonify(success=False, message='Unauthorized'), 401
    return None


@bp_delay_strikes.after_request
def private_response(response):
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@bp_delay_strikes.errorhandler(CafeError)
def admin_error(exc):
    db.session.rollback()
    return jsonify(success=False, message=exc.message), exc.status


def _body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise CafeError('Supply a JSON object')
    return data


def _actor(data=None):
    value = (data or {}).get('actor') or request.headers.get('x-admin-user') or 'Hash admin'
    return str(value).strip()[:120] or 'Hash admin'


@bp_delay_strikes.get('/api/admin/delay-strikes/policy')
def read_policy():
    return jsonify(success=True, **decisions.admin_overview())


@bp_delay_strikes.put('/api/admin/delay-strikes/policy')
def update_policy():
    data = _body()
    decisions.save_policy(0, data, _actor(data))
    db.session.commit()
    return jsonify(success=True, **decisions.admin_overview())


@bp_delay_strikes.put('/api/admin/delay-strikes/cafes/<int:vendor_id>/policy')
def update_cafe_policy(vendor_id):
    if vendor_id <= 0:
        raise CafeError('Choose a cafe', 400)
    data = _body()
    decisions.save_policy(vendor_id, data, _actor(data))
    db.session.commit()
    return jsonify(success=True, **decisions.admin_cafe(vendor_id))


@bp_delay_strikes.delete('/api/admin/delay-strikes/cafes/<int:vendor_id>/policy')
def delete_cafe_policy(vendor_id):
    decisions.delete_override(vendor_id)
    db.session.commit()
    return jsonify(success=True, **decisions.admin_cafe(vendor_id))


@bp_delay_strikes.get('/api/admin/delay-strikes/cafes')
def list_cafes():
    return jsonify(success=True, cafes=decisions.admin_cafes((request.args.get('q') or '').strip()[:80] or None))


@bp_delay_strikes.get('/api/admin/delay-strikes/cafes/<int:vendor_id>')
def cafe_detail(vendor_id):
    return jsonify(success=True, **decisions.admin_cafe(vendor_id))


@bp_delay_strikes.post('/api/admin/delay-strikes/strikes/<strike_id>/forgive')
def forgive_strike(strike_id):
    data = _body()
    strike = decisions.forgive(strike_id, data.get('reason'), _actor(data))
    db.session.commit()
    return jsonify(success=True, strike=strike, **decisions.admin_cafe(strike['vendor_id']))
