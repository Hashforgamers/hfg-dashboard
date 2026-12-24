"""PC kiosk settings (screensaver, launchers, game cache, troubleshoot, session end) and PC health.

Cafe routes use the named staff session (``staff_actor``); kiosk routes use the PC's
existing link ``session_token`` (``agent_link``), the same bearer the kiosk already
sends to /api/kiosk/session. See app/services/kiosk_pc_settings.py.
"""
from flask import Blueprint, jsonify, request
from flask_jwt_extended import get_jwt, jwt_required

from app.controllers.cafe_wallet_controller import agent_link, pc_seen, staff_actor
from app.services import kiosk_pc_settings as service
from app.services.cafe_wallet_service import CafeError

bp_kiosk_pc_settings = Blueprint('kiosk_pc_settings', __name__)


@bp_kiosk_pc_settings.errorhandler(CafeError)
def cafe_error(error):
    # Without this the app-wide Exception handler turned e.g. "needs the migration" (503) into a 500.
    from app.extension.extensions import db
    db.session.rollback()
    return jsonify(error=error.message), error.status


@bp_kiosk_pc_settings.after_request
def private_response(response):
    response.headers['Cache-Control'] = 'private, no-store'
    response.vary.add('Authorization')
    return response


def _body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise CafeError('Supply a JSON object')
    return data


def _is_owner():
    return (get_jwt().get('staff') or {}).get('role') == 'owner'


# ---- dashboard

@bp_kiosk_pc_settings.get('/api/cafe/<int:vendor_id>/kiosk-settings')
@jwt_required()
def cafe_read(vendor_id):
    staff_actor(vendor_id, 'dashboard.view')
    return jsonify(service.read(vendor_id))


@bp_kiosk_pc_settings.put('/api/cafe/<int:vendor_id>/kiosk-settings')
@jwt_required()
def cafe_write(vendor_id):
    actor = staff_actor(vendor_id, 'account.manage')
    return jsonify(service.write(vendor_id, _body(), actor, _is_owner()))


@bp_kiosk_pc_settings.get('/api/cafe/<int:vendor_id>/kiosk-pcs')
@jwt_required()
def cafe_reports(vendor_id):
    staff_actor(vendor_id, 'dashboard.view')
    return jsonify(service.reports(vendor_id))


@bp_kiosk_pc_settings.post('/api/cafe/<int:vendor_id>/kiosk-pcs/troubleshoot')
@jwt_required()
def cafe_troubleshoot(vendor_id):
    actor = staff_actor(vendor_id, 'pc.kiosk')
    data = _body()
    console_id = data.get('console_id')
    if console_id is not None and type(console_id) is not int:
        raise CafeError('console_id must be a number')
    return jsonify(service.request_troubleshoot(vendor_id, console_id, data.get('action'), actor))


# ---- kiosk (PC link bearer)

@bp_kiosk_pc_settings.get('/api/kiosk/settings')
def kiosk_read():
    link = agent_link()
    pc_seen(link)
    result = service.read(link.vendor_id, include_meta=False)
    result.update(console_id=link.console_id, launcher_catalog=service.launcher_catalog(),
                  server_time=service.stamp(service.utcnow()))
    return jsonify(result)


@bp_kiosk_pc_settings.post('/api/kiosk/diagnostics')
def kiosk_report():
    link = agent_link()
    pc_seen(link)
    return jsonify(dict(service.save_report(link, _body()), ok=True))
