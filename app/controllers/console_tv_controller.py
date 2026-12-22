"""Hash Console Lock (Smart TV) routes.

Device routes live next to the PC kiosk ones under /api/kiosk/device/* and use
the same opaque link bearer. Cafe admin routes mirror /api/vendors/<id>/pcs.
Session start/end/extend are NOT duplicated here: TVs use the existing
/api/kiosk/session, /api/kiosk/session/extension/quote, /continue, /stop and
/api/cafe/agent/* endpoints, and staff use the existing dashboard controls.
"""
import jwt
from flask import Blueprint, current_app, jsonify, request

from app.extension.extensions import db
from app.services import arena_tv_alerts, console_tv as tv
from app.services.kiosk_security import KioskError, bearer_token, check_scope, vendor_identity

bp_console_tv = Blueprint('console_tv', __name__)


def _body():
    data = request.get_json(silent=True)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise KioskError('invalid_json', 400)
    return data


def _private(response, status=200):
    response = jsonify(response) if not hasattr(response, 'headers') else response
    response.headers['Cache-Control'] = 'private, no-store'
    response.vary.add('Authorization')
    return response, status


def admin(vendor_id, permission):
    """Cafe owner token, or a staff access token holding `permission`, for this cafe only."""
    token = bearer_token()
    identity = vendor_identity(token, permission=permission)
    check_scope(identity, vendor_id)
    claims = jwt.decode(token, current_app.config['JWT_SECRET_KEY'], algorithms=['HS256'],
                        options={'verify_sub': False, 'require': ['exp', 'sub']})
    staff = claims.get('staff') or {}
    return {'id': str(staff.get('id') or f"owner-{identity['vendor_id']}")[:64],
            'name': str(staff.get('name') or 'Owner')[:80],
            'role': _role(vendor_id, claims)}


def _role(vendor_id, claims):
    """owner | manager | staff, same ranks as PC Kiosk. The cafe owner token is owner."""
    staff = claims.get('staff') or {}
    if not staff or staff.get('role') == 'owner':
        return 'owner'
    try:
        from sqlalchemy import text
        if db.session.execute(text("SELECT to_regclass('vendor_staff')")).scalar():
            role = db.session.execute(text('''SELECT role FROM vendor_staff WHERE id=:id AND vendor_id=:v AND is_active'''),
                                      {'id': staff.get('id'), 'v': vendor_id}).scalar()
            if role:
                return role
    except Exception:
        db.session.rollback()
    return staff.get('role') if staff.get('role') in tv.ROLE_RANK else 'staff'


# ------------------------------------------------------------- device

@bp_console_tv.post('/api/kiosk/device/pairing/challenges')
def create_pairing_challenge():
    return _private(tv.create_challenge(_body()), 201)


@bp_console_tv.post('/api/kiosk/device/pairing/challenges/<challenge_id>/claim')
def claim_pairing_challenge(challenge_id):
    status, result = tv.claim_pairing(challenge_id, _body())
    return _private(result, status)


@bp_console_tv.get('/api/kiosk/device/state')
def device_state():
    return _private(tv.device_state(tv.device_link()))


@bp_console_tv.post('/api/kiosk/device/heartbeat')
def device_heartbeat():
    return _private(tv.heartbeat(tv.device_link(), _body()))


@bp_console_tv.get('/api/kiosk/device/commands')
def device_pending_commands():
    link = tv.device_link()
    commands = tv.pending_commands(link)
    db.session.commit()
    return _private({'commands': commands, 'serverTime': tv.iso(tv.utcnow())})


@bp_console_tv.post('/api/kiosk/device/commands/<command_id>/result')
def device_command_result(command_id):
    link = tv.device_link()
    body = dict(_body(), commandId=command_id)
    result, follow_up = tv.record_result(link, body)
    db.session.commit()
    arena_tv_alerts.after_result(link, result)
    tv.publish([(link, [(c['type'], c) for c in follow_up])] if follow_up else [])
    tv.notify_vendor(link, 'command_result')
    return _private(dict(result, followUpCommands=follow_up))


@bp_console_tv.post('/api/kiosk/device/goodbye')
def device_goodbye():
    return _private(tv.say_goodbye(tv.device_link(), _body()))


@bp_console_tv.post('/api/kiosk/device/report')
def device_report():
    return _private(tv.save_report(tv.device_link(), _body()), 201)


@bp_console_tv.get('/api/kiosk/device/settings')
def device_settings():
    link = tv.device_link()
    return _private(tv.settings_for_device(link))


@bp_console_tv.post('/api/kiosk/device/credentials/rotate')
def rotate_device_credential():
    return _private(tv.rotate_credential(tv.device_link()))


# ------------------------------------------------------------- cafe admin

@bp_console_tv.get('/api/vendors/<int:vendor_id>/console-devices')
def list_console_devices(vendor_id):
    actor = admin(vendor_id, 'dashboard.view')
    return _private(dict(tv.stations(vendor_id), role=actor['role']))


@bp_console_tv.post('/api/vendors/<int:vendor_id>/console-devices/pairing/approve')
def approve_console_device(vendor_id):
    actor = admin(vendor_id, 'gaming.manage')
    from app.services.subscription_entitlements import require_feature
    blocked = require_feature(vendor_id, 'kiosk')
    if blocked:
        return blocked
    return _private(tv.approve_pairing(vendor_id, actor, _body()), 200)


@bp_console_tv.get('/api/vendors/<int:vendor_id>/console-devices/<int:device_id>/events')
def console_device_events(vendor_id, device_id):
    admin(vendor_id, 'dashboard.view')
    limit = request.args.get('limit', '100')
    if not limit.isdigit():
        raise KioskError('invalid_limit', 400)
    return _private({'events': tv.device_events(vendor_id, device_id, int(limit))})


@bp_console_tv.post('/api/vendors/<int:vendor_id>/console-devices/<int:device_id>/commands')
def console_device_command(vendor_id, device_id):
    actor = admin(vendor_id, 'gaming.manage')
    return _private(tv.admin_command(vendor_id, device_id, _body(), actor, actor['role']), 202)


# ------------------------------------------------------------- PS TV v2 (sql/20261215_ps_tv.sql)

@bp_console_tv.post('/api/vendors/<int:vendor_id>/console-devices/commands')
def console_devices_bulk_command(vendor_id):
    actor = admin(vendor_id, 'gaming.manage')
    return _private(tv.bulk_command(vendor_id, _body(), actor, actor['role']), 202)


@bp_console_tv.get('/api/vendors/<int:vendor_id>/console-devices/settings')
def console_tv_settings_read(vendor_id):
    admin(vendor_id, 'dashboard.view')
    tv.require_v2()
    from app.services import console_tv_settings
    doc = console_tv_settings.read(vendor_id)
    db.session.rollback()
    return _private(doc)


@bp_console_tv.put('/api/vendors/<int:vendor_id>/console-devices/settings')
def console_tv_settings_save(vendor_id):
    actor = admin(vendor_id, 'gaming.manage')
    if not tv.role_allows(actor['role'], 'manager'):
        raise KioskError('role_not_allowed', 403)
    return _private(tv.save_settings(vendor_id, _body(), actor))


@bp_console_tv.get('/api/vendors/<int:vendor_id>/console-devices/events')
def console_devices_activity(vendor_id):
    admin(vendor_id, 'dashboard.view')
    args = request.args
    for name in ('limit', 'before', 'deviceId'):
        if args.get(name) is not None and not args.get(name).isdigit():
            raise KioskError('invalid_' + name, 400)
    return _private(tv.cafe_events(vendor_id, int(args.get('limit', '100')),
                                   int(args['before']) if args.get('before') else None,
                                   int(args['deviceId']) if args.get('deviceId') else None))


@bp_console_tv.get('/api/vendors/<int:vendor_id>/console-devices/app')
def console_tv_app(vendor_id):
    admin(vendor_id, 'dashboard.view')
    return _private(tv.app_info())


@bp_console_tv.post('/api/vendors/<int:vendor_id>/console-devices/<int:device_id>/commands/<command_id>/verify')
def console_device_verify(vendor_id, device_id, command_id):
    actor = admin(vendor_id, 'gaming.manage')
    return _private(tv.confirm_command(vendor_id, device_id, command_id, _body(), actor))


@bp_console_tv.post('/api/vendors/<int:vendor_id>/console-devices/<int:device_id>/revoke')
def revoke_console_device(vendor_id, device_id):
    actor = admin(vendor_id, 'gaming.manage')
    return _private(tv.revoke(vendor_id, device_id, actor))


@bp_console_tv.post('/api/vendors/<int:vendor_id>/console-devices/<int:device_id>/reassign')
def reassign_console_device(vendor_id, device_id):
    actor = admin(vendor_id, 'gaming.manage')
    return _private(tv.reassign(vendor_id, device_id, _body(), actor))


@bp_console_tv.put('/api/vendors/<int:vendor_id>/console-devices/stations/<int:console_id>/display')
def configure_station_display(vendor_id, console_id):
    actor = admin(vendor_id, 'gaming.manage')
    return _private(tv.set_station_input(vendor_id, console_id, _body(), actor))


# ------------------------------------------------------------- PS TV fleet (sql/20261224_ps_tv_fleet.sql)

def _manager(vendor_id):
    actor = admin(vendor_id, 'gaming.manage')
    if not tv.role_allows(actor['role'], 'manager'):
        raise KioskError('role_not_allowed', 403)
    return actor


@bp_console_tv.post('/api/vendors/<int:vendor_id>/console-devices/<int:device_id>/commands/<command_id>/cancel')
def console_device_cancel(vendor_id, device_id, command_id):
    actor = admin(vendor_id, 'gaming.manage')
    return _private(tv.cancel_command(vendor_id, device_id, command_id, actor, actor['role']))


@bp_console_tv.get('/api/vendors/<int:vendor_id>/console-devices/<int:device_id>/reports')
def console_device_reports(vendor_id, device_id):
    admin(vendor_id, 'gaming.manage')
    return _private(tv.device_reports(vendor_id, device_id))


@bp_console_tv.get('/api/vendors/<int:vendor_id>/console-devices/station-settings')
def console_station_settings(vendor_id):
    admin(vendor_id, 'dashboard.view')
    return _private(tv.station_settings(vendor_id))


@bp_console_tv.put('/api/vendors/<int:vendor_id>/console-devices/station-settings')
def console_station_settings_save(vendor_id):
    return _private(tv.save_station_settings(vendor_id, _body(), _manager(vendor_id)))


@bp_console_tv.post('/api/vendors/<int:vendor_id>/console-devices/images')
def console_tv_image(vendor_id):
    """A lock screen picture; the returned image_url goes into lock_screen.image_urls."""
    _manager(vendor_id)
    from app.services import pc_wallpaper
    from app.services.cafe_wallet_service import CafeError
    try:
        return _private(pc_wallpaper.upload(vendor_id, request.files.get('image')), 201)
    except CafeError as exc:
        return _private({'status': 'error', 'code': 'image_not_uploaded', 'message': exc.message}, exc.status)
