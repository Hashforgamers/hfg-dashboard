"""Super admin: see and move a cafe's next subscription charge.

Called server to server by hfg-onboard with the shared SUPER_ADMIN_API_KEY, like the
device links. hfg-onboard checks the team member's role and writes its audit log.
"""
from flask import Blueprint, current_app, jsonify

from app.controllers.delay_strikes_controller import _actor, _body, private_response, require_admin_key
from app.extension.extensions import db
from app.models.vendor import Vendor
from app.services import subscription_schedule as schedule
from app.services.cafe_wallet_service import CafeError

bp_admin_subscriptions = Blueprint('admin_subscriptions', __name__, url_prefix='/api/admin/subscriptions')
bp_admin_subscriptions.before_request(require_admin_key)
bp_admin_subscriptions.after_request(private_response)


@bp_admin_subscriptions.errorhandler(CafeError)
def cafe_error(exc):
    db.session.rollback()
    return jsonify(success=False, message=exc.message), exc.status


@bp_admin_subscriptions.errorhandler(ValueError)
def invalid(exc):
    db.session.rollback()
    return jsonify(success=False, message=str(exc)), 400


def _cafe(vendor_id):
    if not db.session.get(Vendor, vendor_id):
        raise ValueError('Cafe not found')


def _gateway(action, *args):
    """Run a change; a Razorpay failure is reported, never shown as done."""
    try:
        return action(*args)
    except ValueError:
        raise
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Subscription date change failed')
        raise CafeError('Razorpay did not accept the change. Nothing was moved; please try again.', 422)


@bp_admin_subscriptions.get('/cafes/<int:vendor_id>/schedule')
def read_schedule(vendor_id):
    _cafe(vendor_id)
    return jsonify(success=True, schedule=schedule.view(vendor_id))


@bp_admin_subscriptions.post('/cafes/<int:vendor_id>/schedule')
def change_schedule(vendor_id):
    data = _body()
    _cafe(vendor_id)
    result = _gateway(schedule.change, vendor_id, data.get('date'), _actor(data))
    return jsonify(success=True, result=result, schedule=schedule.view(vendor_id))


@bp_admin_subscriptions.post('/cafes/<int:vendor_id>/schedule/withdraw')
def withdraw_schedule(vendor_id):
    _cafe(vendor_id)
    _gateway(schedule.withdraw, vendor_id)
    return jsonify(success=True, result='withdrawn', schedule=schedule.view(vendor_id))
