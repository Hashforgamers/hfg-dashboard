"""Super admin: see a cafe's linked devices and unlink one, several or all of them.

Called server to server by hfg-onboard with the shared SUPER_ADMIN_API_KEY, like the
delay strike rules. hfg-onboard checks the team member's role and writes its audit log;
the member's name arrives as ``actor`` for the cafe's own activity log.
"""
from flask import Blueprint, jsonify

from app.controllers.delay_strikes_controller import _actor, _body, private_response, require_admin_key
from app.extension.extensions import db
from app.services import device_links
from app.services.cafe_wallet_service import CafeError
from app.services.kiosk_security import KioskError

bp_admin_devices = Blueprint('admin_devices', __name__, url_prefix='/api/admin/devices')
bp_admin_devices.before_request(require_admin_key)
bp_admin_devices.after_request(private_response)


@bp_admin_devices.errorhandler(CafeError)
def cafe_error(exc):
    db.session.rollback()
    return jsonify(success=False, message=exc.message), exc.status


@bp_admin_devices.errorhandler(KioskError)
def kiosk_error(exc):
    db.session.rollback()
    return jsonify(success=False, message=exc.error_code.replace('_', ' ').capitalize()), exc.code


@bp_admin_devices.get('/cafes/<int:vendor_id>')
def cafe_devices(vendor_id):
    return jsonify(success=True, devices=device_links.list_devices(vendor_id))


@bp_admin_devices.post('/cafes/<int:vendor_id>/unlink')
def unlink_devices(vendor_id):
    data = _body()
    ids = data.get('console_ids')
    # "All" must be asked for by name: a missing or empty list never means every device.
    if data.get('all') is True and ids is None:
        ids = None
    elif not isinstance(ids, list) or not ids or 'all' in data:
        raise CafeError('Choose the devices to unlink, or ask for all of them')
    actor = {'id': 'hash-admin', 'name': f'{_actor(data)} (Hash)'[:120]}
    result = device_links.unlink(vendor_id, actor, ids, reason='super_admin')
    return jsonify(success=True, **result, devices=device_links.list_devices(vendor_id))
