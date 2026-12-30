"""PC remote management API (PCs, PC Games, Screen wall in hash-dashboard).

Cafe routes: named staff session with ``pc.kiosk``; each action also needs a
minimum role (see app/services/pc_remote.py), and remote control / sending files need
``pc.control`` and unlocking the whole PC ``pc.unlock`` (Team Access). Kiosk routes: the PC's link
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
    claims = get_jwt()
    actor = (claims.get('staff') or {})
    from app.services.demo_mode import is_demo_claims
    if actor.get('role') == 'owner' or is_demo_claims(claims):
        return 'owner'
    from app.models.vendorStaff import VendorStaff
    member = VendorStaff.query.filter_by(id=actor.get('id'), vendor_id=vendor_id, is_active=True).first()
    return getattr(member, 'role', None) or 'staff'


def _cafe(vendor_id):
    actor = staff_actor(vendor_id, 'pc.kiosk')
    return actor, _role(vendor_id)


def _pc_access(vendor_id, role):
    """(remote control and files, unlock the whole PC) for this role, from Team Access."""
    from app.services.rbac_service import get_role_permissions
    granted = get_role_permissions(vendor_id).get(role, [])
    return 'pc.control' in granted, 'pc.unlock' in granted


# ---- dashboard

@bp_pc_remote.get('/api/cafe/<int:vendor_id>/pc-fleet')
@jwt_required()
def fleet(vendor_id):
    _actor, role = _cafe(vendor_id)
    return jsonify(service.fleet(vendor_id, role, *_pc_access(vendor_id, role)))


@bp_pc_remote.get('/api/cafe/<int:vendor_id>/pc-actions')
@jwt_required()
def actions(vendor_id):
    _actor, role = _cafe(vendor_id)
    return jsonify(service.catalog(role, *_pc_access(vendor_id, role)))


@bp_pc_remote.post('/api/cafe/<int:vendor_id>/pc-commands')
@jwt_required()
def create_command(vendor_id):
    actor, role = _cafe(vendor_id)
    return jsonify(service.create(vendor_id, actor, role, _body(), _pc_access(vendor_id, role)[1])), 201


@bp_pc_remote.post('/api/cafe/<int:vendor_id>/pc-wallpapers')
@jwt_required()
def upload_wallpaper(vendor_id):
    # Stores the image only; the set_wallpaper command puts it on the chosen PCs.
    _actor, role = _cafe(vendor_id)
    if not service.role_allows(role, 'manager'):
        raise CafeError('Only a manager or the owner can change the wallpaper', 403)
    from app.services import pc_wallpaper
    if request.content_length and request.content_length > pc_wallpaper.MAX_BYTES + 16 * 1024:
        raise CafeError(pc_wallpaper.TOO_BIG, 413)
    return jsonify(pc_wallpaper.upload(vendor_id, request.files.get('image'))), 201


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
    return jsonify(service.search_catalog(request.args.get('q'), request.args.get('store') or 'steam'))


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
    link = agent_link()
    service.touch(link)
    return jsonify(service.pending(link))


@bp_pc_remote.get('/api/kiosk/lan-shares')
def kiosk_lan_shares():
    link = agent_link()
    service.touch(link)  # polled every 60 s by an idle kiosk
    return jsonify(service.lan_shares(link))


@bp_pc_remote.post('/api/kiosk/lan-peers')
def kiosk_lan_peers():
    # LAN heartbeat (pc_lan_presence_v1): the PCs of this cafe this kiosk heard on the LAN.
    return jsonify(service.save_lan_peers(agent_link(), _body()))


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


# ---- admin PC control: now playing, remote desktop sessions, file transfers

class _Control:
    """app.services.pc_control, imported on first use."""
    def __getattr__(self, name):
        from app.services import pc_control as module
        return getattr(module, name)


pc_control = _Control()

# ---- whole PC sessions. Only "Unlock Whole PC" is needed: the front desk starts sessions without the PC Kiosk page.

@bp_pc_remote.get('/api/cafe/<int:vendor_id>/pc-whole-sessions')
@jwt_required()
def list_whole_sessions(vendor_id):
    from app.services import pc_whole_session
    staff_actor(vendor_id, 'pc.unlock')
    return jsonify(pc_whole_session.overview(vendor_id))


@bp_pc_remote.post('/api/cafe/<int:vendor_id>/pc-whole-sessions')
@jwt_required()
def create_whole_session(vendor_id):
    from app.services import pc_whole_session
    actor = staff_actor(vendor_id, 'pc.unlock')
    return jsonify(pc_whole_session.create(vendor_id, actor, _role(vendor_id), _body())), 201


@bp_pc_remote.post('/api/cafe/<int:vendor_id>/pc-whole-sessions/<int:console_id>/end')
@jwt_required()
def end_whole_session(vendor_id, console_id):
    from app.services import pc_whole_session
    actor = staff_actor(vendor_id, 'pc.unlock')
    return jsonify(pc_whole_session.end(vendor_id, actor, console_id))


# ---- session started, PC still locked. Whoever may start a session may start it on the PC again.

START_ACCESS = ('booking.manage', 'gaming.manage', 'pc.kiosk')


@bp_pc_remote.get('/api/cafe/<int:vendor_id>/pc-session-starts')
@jwt_required()
def list_session_starts(vendor_id):
    from app.services import pc_session_start
    staff_actor(vendor_id, START_ACCESS)
    return jsonify(pc_session_start.overview(vendor_id))


@bp_pc_remote.post('/api/cafe/<int:vendor_id>/pc-session-starts/<int:console_id>')
@jwt_required()
def start_session_on_pc(vendor_id, console_id):
    from app.services import pc_session_start
    actor = staff_actor(vendor_id, START_ACCESS)
    return jsonify(pc_session_start.start_again(vendor_id, actor, console_id))


# ---- the gamer moves to another PC while playing (the game is not on this one, a PC breaks down).

MOVE_ACCESS = ('booking.manage', 'gaming.manage')


@bp_pc_remote.get('/api/cafe/<int:vendor_id>/session-moves/<int:console_id>')
@jwt_required()
def list_session_moves(vendor_id, console_id):
    from app.services import session_move
    staff_actor(vendor_id, MOVE_ACCESS)
    return jsonify(session_move.options(vendor_id, console_id))


@bp_pc_remote.post('/api/cafe/<int:vendor_id>/session-moves/<int:console_id>')
@jwt_required()
def move_session(vendor_id, console_id):
    from app.services import session_move
    actor = staff_actor(vendor_id, MOVE_ACCESS)
    return jsonify(session_move.move(vendor_id, actor, console_id, _body().get('to_console_id')))


@bp_pc_remote.post('/api/cafe/<int:vendor_id>/pc-remote-sessions')
@jwt_required()
def start_remote_session(vendor_id):
    actor, role = _cafe(vendor_id)
    return jsonify(pc_control.start_session(vendor_id, actor, role, _body(), *_pc_access(vendor_id, role))), 201


@bp_pc_remote.get('/api/cafe/<int:vendor_id>/pc-remote-sessions')
@jwt_required()
def list_remote_sessions(vendor_id):
    _cafe(vendor_id)
    return jsonify(pc_control.list_sessions(vendor_id, console_id=request.args.get('console_id', type=int),
                                            active=request.args.get('active') == '1',
                                            limit=request.args.get('limit', 50, type=int)))


@bp_pc_remote.post('/api/cafe/<int:vendor_id>/pc-remote-sessions/<session_id>/signal')
@jwt_required()
def remote_session_signal(vendor_id, session_id):
    actor, role = _cafe(vendor_id)
    return jsonify(pc_control.dashboard_signal(vendor_id, actor, role, session_id, _body()))


@bp_pc_remote.post('/api/cafe/<int:vendor_id>/pc-remote-sessions/<session_id>/end')
@jwt_required()
def end_remote_session(vendor_id, session_id):
    actor, role = _cafe(vendor_id)
    return jsonify(pc_control.end_session(vendor_id, actor, role, session_id, request.get_json(silent=True) or {}))


@bp_pc_remote.post('/api/cafe/<int:vendor_id>/pc-file-transfers')
@jwt_required()
def create_file_transfer(vendor_id):
    actor, role = _cafe(vendor_id)
    return jsonify(pc_control.create_transfer(vendor_id, actor, role, _body(), _pc_access(vendor_id, role)[0])), 201


@bp_pc_remote.get('/api/cafe/<int:vendor_id>/pc-file-transfers')
@jwt_required()
def list_file_transfers(vendor_id):
    _cafe(vendor_id)
    return jsonify(pc_control.list_transfers(vendor_id, console_id=request.args.get('console_id', type=int),
                                             session_id=request.args.get('session_id'),
                                             limit=request.args.get('limit', 50, type=int)))


@bp_pc_remote.post('/api/kiosk/activity')
def kiosk_activity():
    return jsonify(pc_control.save_activity(agent_link(), _body()))


@bp_pc_remote.get('/api/kiosk/remote-sessions')
def kiosk_remote_sessions():
    link = agent_link()
    service.touch(link)
    return jsonify(pc_control.kiosk_sessions(link))


@bp_pc_remote.post('/api/kiosk/remote-sessions/<session_id>/signal')
def kiosk_remote_signal(session_id):
    link = agent_link()
    return jsonify(pc_control.kiosk_signal(link, session_id, _body()))


@bp_pc_remote.get('/api/kiosk/file-transfers/<transfer_id>')
def kiosk_file_transfer(transfer_id):
    return jsonify(pc_control.kiosk_transfer(agent_link(), transfer_id))


@bp_pc_remote.post('/api/kiosk/file-transfers/<transfer_id>/status')
def kiosk_file_transfer_status(transfer_id):
    link = agent_link()
    return jsonify(pc_control.kiosk_transfer_status(link, transfer_id, _body()))
