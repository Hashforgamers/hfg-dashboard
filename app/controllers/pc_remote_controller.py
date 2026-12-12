"""PC remote management API (PCs, PC Games, Screen wall in hash-dashboard).

Cafe routes: named staff session with ``gaming.manage``; each action also needs a
minimum role (see app/services/pc_remote.py). Kiosk routes: the PC's link
``session_token`` (same bearer as /api/kiosk/session).
"""
from flask import Blueprint, Response, jsonify, request
from flask_jwt_extended import get_jwt, jwt_required

from app.controllers.cafe_wallet_controller import agent_link, staff_actor
from app.extension.extensions import db
from app.services import pc_remote as service
from app.services.cafe_wallet_service import CafeError

bp_pc_remote = Blueprint('pc_remote', __name__)


@bp_pc_remote.errorhandler(CafeError)
def cafe_error(error):
    db.session.rollback()
    return jsonify(error=error.message), error.status


@bp_pc_remote.after_request
def private_response(response):
    response.headers['Cache-Control'] = 'private, no-store'
    response.vary.add('Authorization')
    return response


def _body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise CafeError('Supply a JSON object')
    return data


def _role(vendor_id):
    """owner | manager | staff of the signed-in staff member (after staff_actor checked them)."""
    actor = (get_jwt().get('staff') or {})
    if actor.get('role') == 'owner':
        return 'owner'
    from app.models.vendorStaff import VendorStaff
    member = VendorStaff.query.filter_by(id=actor.get('id'), vendor_id=vendor_id, is_active=True).first()
    return getattr(member, 'role', None) or 'staff'


def _cafe(vendor_id):
    actor = staff_actor(vendor_id, 'gaming.manage')
    return actor, _role(vendor_id)


# ---- dashboard

@bp_pc_remote.get('/api/cafe/<int:vendor_id>/pc-fleet')
@jwt_required()
def fleet(vendor_id):
    _actor, role = _cafe(vendor_id)
    return jsonify(service.fleet(vendor_id, role))


@bp_pc_remote.get('/api/cafe/<int:vendor_id>/pc-actions')
@jwt_required()
def actions(vendor_id):
    _actor, role = _cafe(vendor_id)
    return jsonify(service.catalog(role))


@bp_pc_remote.post('/api/cafe/<int:vendor_id>/pc-commands')
@jwt_required()
def create_command(vendor_id):
    actor, role = _cafe(vendor_id)
    return jsonify(service.create(vendor_id, actor, role, _body())), 201


@bp_pc_remote.put('/api/cafe/<int:vendor_id>/pc-fleet/<int:console_id>/name')
@jwt_required()
def rename_pc(vendor_id, console_id):
    actor, role = _cafe(vendor_id)
    return jsonify(service.rename_station(vendor_id, console_id, _body(), actor, role))


@bp_pc_remote.get('/api/cafe/<int:vendor_id>/pc-commands')
@jwt_required()
def list_commands(vendor_id):
    _cafe(vendor_id)
    console_id = request.args.get('console_id', type=int)
    return jsonify(service.history(vendor_id, console_id=console_id, limit=request.args.get('limit', 50, type=int),
                                   before=request.args.get('before'),
                                   include_screen=request.args.get('include_screen') == '1'))


@bp_pc_remote.post('/api/cafe/<int:vendor_id>/pc-commands/<command_id>/cancel')
@jwt_required()
def cancel_command(vendor_id, command_id):
    actor, _role_name = _cafe(vendor_id)
    return jsonify(service.cancel(vendor_id, command_id, actor))


@bp_pc_remote.get('/api/cafe/<int:vendor_id>/pc-games')
@jwt_required()
def games(vendor_id):
    _cafe(vendor_id)
    return jsonify(service.games(vendor_id))


@bp_pc_remote.get('/api/cafe/<int:vendor_id>/pc-games/catalog')
@jwt_required()
def game_catalog(vendor_id):
    _cafe(vendor_id)
    return jsonify(service.search_catalog(request.args.get('q')))


@bp_pc_remote.get('/api/cafe/<int:vendor_id>/pc-screens')
@jwt_required()
def screens(vendor_id):
    _cafe(vendor_id)
    return jsonify(service.screens(vendor_id))


@bp_pc_remote.get('/api/cafe/<int:vendor_id>/pc-screens/<int:console_id>/image')
@jwt_required()
def screen_image(vendor_id, console_id):
    _cafe(vendor_id)
    image, captured_at = service.screen_image(vendor_id, console_id)
    response = Response(image, mimetype='image/jpeg')
    response.headers['X-Captured-At'] = service.stamp(captured_at)
    return response


# ---- kiosk (PC link bearer)

@bp_pc_remote.get('/api/kiosk/commands')
def kiosk_pending():
    return jsonify(service.pending(agent_link()))


@bp_pc_remote.get('/api/kiosk/lan-shares')
def kiosk_lan_shares():
    return jsonify(service.lan_shares(agent_link()))


@bp_pc_remote.post('/api/kiosk/commands/<command_id>/status')
def kiosk_status(command_id):
    link = agent_link()
    return jsonify(service.report_status(link, command_id, _body()))


@bp_pc_remote.post('/api/kiosk/inventory')
def kiosk_inventory():
    link = agent_link()
    if request.content_length and request.content_length > service.INVENTORY_MAX_BYTES + 1024:
        raise CafeError('Inventory is too large', 413)
    return jsonify(service.save_inventory(link, _body()))


@bp_pc_remote.post('/api/kiosk/screen')
def kiosk_screen():
    link = agent_link()
    if request.content_length and request.content_length > service.SCREEN_MAX_BYTES:
        raise CafeError('Screen image must be a JPEG up to 300 KB', 413)
    width = request.headers.get('X-Image-Width', type=int)
    height = request.headers.get('X-Image-Height', type=int)
    return jsonify(service.save_screen(link, request.get_data(cache=False), width, height))
