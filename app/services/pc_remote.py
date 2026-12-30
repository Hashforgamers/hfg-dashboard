"""Remote management of cafe PCs from hash-dashboard (PCs, PC Games, Screen wall).

Security model (read this before adding an action):

* **Allow-list only.** The dashboard can ask a PC to run one of the named actions in
  ``ACTIONS`` with typed, validated parameters. There is no "run this command" or
  "run this script" action, and the kiosk must refuse anything it does not know.
  Every script the kiosk runs ships inside the signed kiosk build
  (see the kiosk spec, "pc-remote-management"), never from this server.
* **Authenticated and role-gated.** Cafe routes need a named staff session with
  ``pc.kiosk``; each action also has a minimum role (staff < manager < owner).
  The PC side authenticates with its link ``session_token`` and can only read and
  answer its own commands.
* **Audited.** ``pc_remote_commands`` keeps one row per PC per request: who asked,
  their role, the parameters, whether they forced it past a running session, and
  what the PC answered. The cafe audit log also gets one line per request.
* **Sessions are protected.** Disruptive actions are refused on a PC with a running
  session unless a manager/owner forces them; "when idle" actions wait on the PC.

Transport: the command is a socket event ``kiosk.command.requested`` to the PC's room
``kiosk_link_<id>`` (same room as ``kiosk.settings.updated``), plus a pull endpoint
(``GET /api/kiosk/commands``) and a ``pc_commands_pending`` count on the heartbeat for
a PC that missed the event. Older kiosks that only know
``kiosk.troubleshoot.requested`` still get the four troubleshoot actions that way.

Storage is plain SQL on tables from sql/20261212_pc_remote_management.sql; until that
runs ``ready()`` is False, cafe routes answer 503 and kiosk reports are accepted but
not stored.
"""
from datetime import datetime, timedelta
import json
import re
import uuid

from flask import current_app
from sqlalchemy import text

from app.extension.extensions import db
from app.services.cafe_wallet_service import CafeError

COMMAND_EVENT = 'kiosk.command.requested'
CANCEL_EVENT = 'kiosk.command.cancelled'
LAN_SHARE_EVENT = 'kiosk.lan_share.requested'
LAN_PORT = 47810
DASHBOARD_COMMAND_EVENT = 'pc.command.updated'
DASHBOARD_INVENTORY_EVENT = 'pc.inventory.updated'
DASHBOARD_SCREEN_EVENT = 'pc.screen.updated'
CAPABILITY = 'pc_commands_v1'

INVENTORY_MAX_BYTES = 512 * 1024
RESULT_MAX_BYTES = 16 * 1024
SCREEN_MAX_BYTES = 300 * 1024
ONLINE_SECONDS = 90
MAX_TARGETS = 200

OPEN = ('queued', 'sent', 'accepted', 'running')
TERMINAL = ('succeeded', 'failed', 'rejected', 'expired', 'cancelled')
KIOSK_STATUSES = ('accepted', 'running', 'succeeded', 'failed', 'rejected')
ROLE_RANK = {'staff': 1, 'manager': 2, 'owner': 3}
NO_UNLOCK = 'Your role can\'t unlock the whole PC. The owner can turn on "Unlock Whole PC" in Team Access.'

STORES = ('steam', 'epic', 'riot', 'battlenet', 'ea_app', 'ubisoft', 'gog', 'xbox', 'rockstar', 'local')
LAUNCHER_KEYS = ('steam', 'epic', 'riot', 'battlenet', 'ea_app', 'ubisoft', 'xbox', 'gog', 'rockstar')
CLEANUP_TARGETS = ('temp_files', 'downloads', 'recycle_bin', 'browser_data', 'crash_dumps',
                   'shader_cache', 'windows_update_cache', 'game_logs')
DEFAULT_CLEANUP = ['temp_files', 'recycle_bin', 'crash_dumps', 'game_logs']
# Troubleshoot actions an older kiosk already understands (kiosk.troubleshoot.requested).
LEGACY_ACTIONS = ('send_report', 'rescan_games', 'close_launchers', 'clear_game_cache')

GAME_ID = re.compile(r'^[A-Za-z0-9._:\-]{1,200}$')
PROCESS = re.compile(r'^[A-Za-z0-9 ._()\-]{1,64}\.exe$', re.I)


# ----------------------------------------------------------------- parameter checks

def _int(value, name, low, high, default=None):
    if value is None and default is not None:
        return default
    if type(value) is not int or not low <= value <= high:
        raise CafeError(f'{name} must be a whole number from {low} to {high}')
    return value


def _text(value, name, limit, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise CafeError(f'{name} is required')
    value = ' '.join(value.split())
    if len(value) > limit:
        raise CafeError(f'{name} can be at most {limit} characters')
    return value


def _choice(value, name, options, default=None):
    if value is None and default is not None:
        return default
    if value not in options:
        raise CafeError(f'{name} must be one of {", ".join(options)}')
    return value


def _game(params, need_name=False):
    store = _choice(params.get('store'), 'store', STORES)
    game_id = params.get('game_id')
    if not isinstance(game_id, str) or not GAME_ID.match(game_id):
        raise CafeError('game_id must be the store\'s id for the game (letters, numbers, . _ : -)')
    out = {'store': store, 'game_id': game_id}
    name = _text(params.get('name'), 'name', 120, required=need_name)
    if name:
        out['name'] = name
    return out


def _when(params):
    return _choice(params.get('when'), 'when', ('now', 'idle'), default='idle')


def _no_params(params):
    return {}


def _p_message(params):
    return {'text': _text(params.get('text'), 'text', 200),
            'seconds': _int(params.get('seconds'), 'seconds', 5, 120, default=15)}


def _p_volume(params):
    return {'percent': _int(params.get('percent'), 'percent', 0, 100)}


def _p_kill(params):
    name = params.get('process')
    if not isinstance(name, str) or not PROCESS.match(name.strip()):
        raise CafeError('process must be a program name like game.exe')
    return {'process': name.strip()}


def _p_cleanup(params):
    targets = params.get('targets', DEFAULT_CLEANUP)
    if not isinstance(targets, list) or not targets or any(t not in CLEANUP_TARGETS for t in targets):
        raise CafeError(f'targets must list some of: {", ".join(CLEANUP_TARGETS)}')
    return {'targets': [t for t in CLEANUP_TARGETS if t in targets]}


def _p_launcher(params):
    return {'launcher': _choice(params.get('launcher'), 'launcher', LAUNCHER_KEYS)}


def _p_windows_update(params):
    return {'mode': _choice(params.get('mode'), 'mode', ('check', 'install'), default='check')}


def _p_game_update(params):
    return dict(_game(params), when=_when(params))


def _p_game_install(params):
    return dict(_game(params, need_name=True), when=_when(params))


def _p_game_plain(params):
    return _game(params)


def _p_update_all(params):
    return {'when': _when(params)}


def _p_copy(params):
    out = dict(_game(params, need_name=True), when=_when(params))
    source = params.get('source_console_id')
    if type(source) is not int:
        raise CafeError('source_console_id must be a PC id')
    out['source_console_id'] = source
    return out


def _p_screen_watch(params):
    return {'seconds': _int(params.get('seconds'), 'seconds', 10, 300, default=60),
            'interval': _int(params.get('interval'), 'interval', 2, 30, default=5),
            'max_width': _int(params.get('max_width'), 'max_width', 320, 1280, default=640)}


HOSTNAME = re.compile(r'^(?![0-9]+$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,13}[A-Za-z0-9])?$')


def windows_name(name):
    """A valid Windows computer name from a station name: "PC 08" -> "PC-08" (max 15, letters/digits/hyphens)."""
    value = re.sub(r'[^A-Za-z0-9-]+', '-', str(name or '')).strip('-')
    value = re.sub(r'-{2,}', '-', value)[:15].strip('-')
    if not value or value.isdigit():
        value = ('PC-' + value)[:15].strip('-')
    return value


def _p_rename_pc(params):
    name = params.get('name')
    if not isinstance(name, str) or not HOSTNAME.match(name):
        raise CafeError('Windows computer name: up to 15 letters, numbers or hyphens, not only numbers')
    return {'name': name.upper()}


def _p_wallpaper(params):
    """One of: ``image_url`` (from POST .../pc-wallpapers, checked per cafe in create()) or ``reset: true``."""
    reset = params.get('reset', False)
    if type(reset) is not bool:
        raise CafeError('reset must be true or false')
    if reset:
        if params.get('image_url'):
            raise CafeError('Send either image_url or reset, not both')
        return {'reset': True}
    return {'image_url': _text(params.get('image_url'), 'image_url', 500)}


def _p_screenshot(params):
    return {'max_width': _int(params.get('max_width'), 'max_width', 320, 1920, default=1280)}


# key: (label, group, minimum role, on a PC with a running session, params, ttl minutes)
#   busy = 'allow'  safe during a session
#          'idle'   accepted now, the PC runs it once no session is running
#          'refuse' refused unless a manager/owner forces it (it interrupts the gamer)
ACTIONS = {
    # PC
    'send_report':        ('Refresh PC report', 'pc', 'staff', 'allow', _no_params, 10),
    'show_message':       ('Show a message on screen', 'pc', 'staff', 'allow', _p_message, 5),
    'screenshot':         ('Take a screenshot', 'screen', 'staff', 'allow', _p_screenshot, 2),
    'screen_watch':       ('Watch screen', 'screen', 'staff', 'allow', _p_screen_watch, 2),
    'set_volume':         ('Set volume', 'pc', 'staff', 'allow', _p_volume, 5),
    # Lock screen and launcher wallpaper. It changes behind the gamer's screen, so it is safe in a session.
    'set_wallpaper':      ('Change wallpaper', 'pc', 'manager', 'allow', _p_wallpaper, 24 * 60),
    'fix_display':        ('Fix kiosk screen', 'pc', 'staff', 'allow', _no_params, 5),
    'sync_time':          ('Sync clock', 'pc', 'staff', 'allow', _no_params, 10),
    'wake_pc':            ('Turn on (Wake-on-LAN)', 'power', 'staff', 'allow', _no_params, 5),
    'restart_kiosk_app':  ('Restart kiosk app', 'power', 'manager', 'refuse', _no_params, 10),
    # Full access without a remote session (e.g. staff at the PC): kiosk steps aside, no PIN/QR.
    # Allowed by pc.unlock in Team Access, not by the role here (see _allowed).
    'unlock_pc':          ('Unlock whole PC for admin', 'pc', 'manager', 'refuse', _no_params, 5),
    'lock_pc':            ('Lock PC back into kiosk', 'pc', 'staff', 'allow', _no_params, 5),
    'restart_pc':         ('Restart PC', 'power', 'manager', 'refuse', _no_params, 10),
    'shutdown_pc':        ('Shut down PC', 'power', 'manager', 'refuse', _no_params, 10),
    'update_kiosk_app':   ('Update kiosk app', 'power', 'owner', 'idle', _no_params, 24 * 60),
    # Windows computer name; Windows applies it at the next restart (the PC restarts when free).
    'rename_pc':          ('Rename Windows computer', 'pc', 'manager', 'idle', _p_rename_pc, 24 * 60),
    # Maintenance
    'cleanup_disk':       ('Clean up disk', 'maintenance', 'manager', 'idle', _p_cleanup, 24 * 60),
    'disk_check':         ('Check disk health', 'maintenance', 'staff', 'allow', _no_params, 30),
    'network_reset':      ('Reset network', 'maintenance', 'manager', 'refuse', _no_params, 10),
    'kill_process':       ('Close a program', 'maintenance', 'manager', 'allow', _p_kill, 5),
    'windows_update':     ('Windows update', 'maintenance', 'owner', 'idle', _p_windows_update, 24 * 60),
    'close_launchers':    ('Close launchers', 'launchers', 'staff', 'refuse', _no_params, 10),
    'restart_launcher':   ('Restart launcher', 'launchers', 'staff', 'refuse', _p_launcher, 10),
    'sign_out_launchers': ('Sign out of launchers', 'launchers', 'manager', 'refuse', _no_params, 10),
    # Games
    'close_game':         ('Close the running game', 'games', 'staff', 'refuse', _no_params, 5),
    'rescan_games':       ('Rescan games', 'games', 'staff', 'allow', _no_params, 30),
    'clear_game_cache':   ('Clear game list cache', 'games', 'staff', 'allow', _no_params, 30),
    'check_game_updates': ('Check for game updates', 'games', 'staff', 'allow', _no_params, 30),
    'update_game':        ('Update game', 'games', 'manager', 'idle', _p_game_update, 24 * 60),
    'update_all_games':   ('Update all games', 'games', 'manager', 'idle', _p_update_all, 24 * 60),
    'install_game':       ('Install game', 'games', 'manager', 'idle', _p_game_install, 24 * 60),
    'copy_game_lan':      ('Copy game from another PC (LAN)', 'games', 'manager', 'idle', _p_copy, 24 * 60),
    'verify_game':        ('Repair game files', 'games', 'manager', 'idle', _p_game_plain, 24 * 60),
    'uninstall_game':     ('Uninstall game', 'games', 'owner', 'idle', _p_game_plain, 24 * 60),
}
GROUPS = (('pc', 'PC'), ('power', 'Power'), ('screen', 'Screen'), ('maintenance', 'Maintenance'),
          ('launchers', 'Launchers'), ('games', 'Games'))
# Actions that change what is installed: the dashboard shows them per game too.
GAME_ACTIONS = ('update_game', 'install_game', 'copy_game_lan', 'verify_game', 'uninstall_game')


# ----------------------------------------------------------------- helpers

def utcnow():
    return datetime.utcnow()


def stamp(value):
    return value.isoformat() + 'Z' if value else None


def ready():
    try:
        if db.engine.dialect.name != 'postgresql':
            return False
        return bool(db.session.execute(text("SELECT to_regclass('pc_remote_commands')")).scalar())
    except Exception:
        db.session.rollback()
        return False


def require_ready():
    if not ready():
        raise CafeError('PC management needs the latest server update (migration 20261212_pc_remote_management).', 503)


def _json(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _emit(event, payload, room):
    try:
        from app.services.websocket_service import socketio
        socketio.emit(event, payload, room=room)
    except Exception:
        current_app.logger.exception('PC remote emit failed event=%s room=%s', event, room)


def role_allows(role, minimum):
    return ROLE_RANK.get(role or '', 0) >= ROLE_RANK[minimum]


def _allowed(action, role, can_unlock):
    """Unlocking the whole PC follows Team Access (``pc.unlock``); every other action its minimum role."""
    return can_unlock if action == 'unlock_pc' else role_allows(role, ACTIONS[action][2])


def catalog(role, can_control, can_unlock):
    """The action list the dashboard shows, with what this role may do."""
    return {'groups': [{'key': k, 'label': v} for k, v in GROUPS],
            'actions': [{'key': key, 'label': a[0], 'group': a[1], 'min_role': a[2], 'during_session': a[3],
                         'allowed': _allowed(key, role, can_unlock)} for key, a in ACTIONS.items()],
            'stores': list(STORES), 'launchers': list(LAUNCHER_KEYS),
            'cleanup_targets': list(CLEANUP_TARGETS), 'default_cleanup': list(DEFAULT_CLEANUP),
            'role': role, 'can_control': can_control}


def _pcs(vendor_id):
    """{console_id: name} for the cafe's PCs (same naming as the PC health list)."""
    from app.services.kiosk_pc_settings import _console_names
    return _console_names(vendor_id)


def _links(vendor_id):
    """{console_id: link_id} of the link each PC is really using.

    A PC can be left with more than one active link (e.g. rows from before the one-link check).
    The live one is the most recently seen by kiosk presence; with no presence, the newest link."""
    presence = db.engine.dialect.name == 'postgresql' and bool(
        db.session.execute(text("SELECT to_regclass('kiosk_pc_presence')")).scalar())
    if presence:
        rows = db.session.execute(text("""
            SELECT l.id, l.console_id FROM console_link_sessions l
            LEFT JOIN kiosk_pc_presence p ON p.link_id = l.id
            WHERE l.vendor_id=:v AND l.status='active'
            ORDER BY l.console_id, p.last_seen_at DESC NULLS LAST, l.id DESC"""), {'v': vendor_id}).mappings().all()
    else:
        rows = db.session.execute(text(
            "SELECT id, console_id FROM console_link_sessions WHERE vendor_id=:v AND status='active' "
            "ORDER BY console_id, id DESC"), {'v': vendor_id}).mappings().all()
    links = {}
    for row in rows:
        links.setdefault(row['console_id'], row['id'])
    return links


def _busy(vendor_id, console_id):
    """True while a booking/session is running on the PC."""
    try:
        from app.services.pc_commands import newer_player
        return bool(newer_player(vendor_id, console_id, 0))
    except Exception:
        db.session.rollback()
        current_app.logger.exception('PC busy check failed vendor=%s console=%s', vendor_id, console_id)
        return True  # unknown: protect the gamer


def _inventories(vendor_id):
    rows = db.session.execute(text(
        'SELECT link_id, console_id, inventory, reported_at FROM kiosk_pc_inventory WHERE vendor_id=:v'),
        {'v': vendor_id}).mappings().all()
    return {row['link_id']: dict(row, inventory=_json(row['inventory']) or {}) for row in rows}


def _supported(inventory):
    """Actions the PC's kiosk build says it can run; None = kiosk without pc_commands_v1."""
    caps = (inventory or {}).get('capabilities') or {}
    actions = caps.get('actions') if isinstance(caps, dict) else None
    if not isinstance(actions, list):
        return None
    return {a for a in actions if isinstance(a, str)}


def _expire(vendor_id=None, link_id=None):
    sql = "UPDATE pc_remote_commands SET status='expired', finished_at=:now WHERE status IN ('queued','sent') AND expires_at < :now"
    params = {'now': utcnow()}
    if vendor_id is not None:
        sql += ' AND vendor_id=:v'
        params['v'] = vendor_id
    if link_id is not None:
        sql += ' AND link_id=:l'
        params['l'] = link_id
    db.session.execute(text(sql), params)


def _public(row, names=None):
    return {'command_id': str(row['id']), 'batch_id': str(row['batch_id']), 'console_id': row['console_id'],
            'console_name': (names or {}).get(row['console_id']), 'action': row['action'],
            'label': ACTIONS.get(row['action'], (row['action'],))[0], 'params': _json(row['params']) or {},
            'status': row['status'], 'progress': row['progress'], 'message': row['message'],
            'result': _json(row['result']), 'requested_by': row['requested_by'], 'requested_role': row['requested_role'],
            'forced': row['forced'], 'created_at': stamp(row['created_at']), 'sent_at': stamp(row['sent_at']),
            'started_at': stamp(row['started_at']), 'finished_at': stamp(row['finished_at']),
            'expires_at': stamp(row['expires_at'])}


def lan_token(command_id):
    """One-time secret both PCs of a LAN copy know; never stored or shown on the dashboard."""
    import hashlib
    import hmac
    key = (current_app.config.get('SECRET_KEY') or '').encode()
    return hmac.new(key, f'pc-lan-copy:{command_id}'.encode(), hashlib.sha256).hexdigest()


def _lan_source(vendor_id, source_console_id):
    """(link_id, lan_ip) of the PC a game is copied from."""
    link_id = _links(vendor_id).get(source_console_id)
    inv = _inventories(vendor_id).get(link_id) if link_id else None
    ip = (((inv or {}).get('inventory') or {}).get('network') or {}).get('lan_ip')
    return link_id, ip if isinstance(ip, str) and re.match(r'^\d{1,3}(\.\d{1,3}){3}$', ip) else None


def _kiosk_payload(row, requested_by=None):
    params = _json(row['params']) or {}
    if row['action'] == 'copy_game_lan':
        # Only the two PCs get the address and token; the dashboard never sees the token.
        _link, ip = _lan_source(row['vendor_id'], params.get('source_console_id'))
        params = dict(params, source_lan_ip=ip, source_port=LAN_PORT, lan_token=lan_token(str(row['id'])))
    return {'command_id': str(row['id']), 'vendor_id': row['vendor_id'], 'console_id': row['console_id'],
            'action': row['action'], 'params': params, 'requested_by': requested_by or row['requested_by'],
            'created_at': stamp(row['created_at']), 'expires_at': stamp(row['expires_at']),
            'server_time': stamp(utcnow())}


def _lan_share(row, target_console_id):
    """Tells the source PC to serve one game folder to one target PC for this command."""
    params = _json(row['params']) or {}
    link_id, _ip = _lan_source(row['vendor_id'], params.get('source_console_id'))
    if not link_id:
        return
    target_link = _links(row['vendor_id']).get(target_console_id)
    target_inv = _inventories(row['vendor_id']).get(target_link) if target_link else None
    target_ip = (((target_inv or {}).get('inventory') or {}).get('network') or {}).get('lan_ip')
    _emit(LAN_SHARE_EVENT, {'command_id': str(row['id']), 'vendor_id': row['vendor_id'],
                            'console_id': params.get('source_console_id'), 'store': params.get('store'),
                            'game_id': params.get('game_id'), 'name': params.get('name'),
                            'target_console_id': target_console_id, 'target_lan_ip': target_ip,
                            'port': LAN_PORT, 'lan_token': lan_token(str(row['id'])),
                            'expires_at': stamp(row['expires_at']), 'server_time': stamp(utcnow())},
          f'kiosk_link_{link_id}')


# ----------------------------------------------------------------- dashboard: commands

def create(vendor_id, actor, role, data, can_unlock=False):
    """Queues one allow-listed action on one or more PCs and pushes it to them."""
    require_ready()
    if not isinstance(data, dict):
        raise CafeError('Supply a JSON object')
    action = data.get('action')
    if action not in ACTIONS:
        raise CafeError('Unknown PC action')
    label, _group, minimum, busy_rule, check, ttl = ACTIONS[action]
    if not _allowed(action, role, can_unlock):
        if action == 'unlock_pc':
            raise CafeError(NO_UNLOCK, 403)
        raise CafeError(f'Only a {minimum} or above can use "{label}"', 403)
    params = data.get('params') or {}
    if not isinstance(params, dict):
        raise CafeError('params must be an object')
    params = check(params)
    if busy_rule == 'idle':
        # The kiosk only waits for the gamer to finish when the command says so.
        params.setdefault('when', 'idle')
    force = data.get('force', False)
    if type(force) is not bool:
        raise CafeError('force must be true or false')
    if force and not role_allows(role, 'manager'):
        raise CafeError('Only a manager or the owner can interrupt a running session', 403)

    names = _pcs(vendor_id)
    links = _links(vendor_id)
    targets = data.get('console_ids')
    if targets == 'all':
        targets = sorted(names)
    if not isinstance(targets, list) or not targets or len(targets) > MAX_TARGETS or any(type(c) is not int for c in targets):
        raise CafeError('console_ids must be a list of PCs (or "all")')
    targets = list(dict.fromkeys(targets))
    unknown = [c for c in targets if c not in names]
    if unknown:
        raise CafeError('That PC does not belong to this cafe', 404)
    inventories = {inv['console_id']: inv['inventory'] for inv in _inventories(vendor_id).values()
                   if links.get(inv['console_id']) == inv['link_id']}

    if action == 'copy_game_lan':
        source = params['source_console_id']
        if source not in names or source in targets:
            raise CafeError('Pick another PC of this cafe to copy from')
        if source not in links:
            raise CafeError(f'{names[source]} is not linked to the kiosk app right now', 409)
        params['source_console_name'] = names[source]

    if action == 'set_wallpaper' and 'image_url' in params:
        from app.services import pc_wallpaper
        if not pc_wallpaper.owns(vendor_id, params['image_url']):
            raise CafeError('Upload the wallpaper image first')

    now = utcnow()
    batch_id = str(uuid.uuid4())
    created, skipped = [], []
    for console_id in targets:
        name = names[console_id]
        link_id = links.get(console_id)
        relay = None
        if action == 'wake_pc':
            # A sleeping PC can't hear us: another online PC on the same LAN sends the magic packet.
            mac = ((inventories.get(console_id) or {}).get('network') or {}).get('mac')
            if not isinstance(mac, str) or not re.match(r'^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$', mac):
                skipped.append({'console_id': console_id, 'console_name': name,
                                'reason': 'The PC has not reported its network card yet; turn it on once by hand.'})
                continue
            relay = _relay(vendor_id, links, inventories, exclude=set(targets))
            if relay is None:
                skipped.append({'console_id': console_id, 'console_name': name,
                                'reason': 'No other PC is online to send the wake signal.'})
                continue
            run_params = dict(params, target_console_id=console_id, target_console_name=name, mac=mac.upper().replace('-', ':'))
            run_link, run_console = relay
        else:
            if link_id is None:
                skipped.append({'console_id': console_id, 'console_name': name,
                                'reason': 'Not linked to the kiosk app.'})
                continue
            supported = _supported(inventories.get(console_id))
            if supported is None and action not in LEGACY_ACTIONS:
                skipped.append({'console_id': console_id, 'console_name': name,
                                'reason': 'This PC needs the latest kiosk app for this action.'})
                continue
            if supported is not None and action not in supported:
                skipped.append({'console_id': console_id, 'console_name': name,
                                'reason': 'This PC\'s kiosk app can\'t do this yet.'})
                continue
            if busy_rule == 'refuse' and not force and _busy(vendor_id, console_id):
                skipped.append({'console_id': console_id, 'console_name': name, 'busy': True,
                                'reason': 'A gamer is playing on this PC.'})
                continue
            if action == 'screen_watch' and params['max_width'] <= WALL_MAX_WIDTH:
                from app.services.pc_control import in_game
                if in_game(link_id, console_id):
                    skipped.append({'console_id': console_id, 'console_name': name, 'busy': True,
                                    'reason': 'A game is open. Open this PC to see its screen.'})
                    continue
            run_params, run_link, run_console = params, link_id, console_id
        command_id = str(uuid.uuid4())
        row = {'id': command_id, 'batch_id': batch_id, 'vendor_id': vendor_id, 'console_id': run_console,
               'link_id': run_link, 'action': action, 'params': json.dumps(run_params), 'status': 'queued',
               'progress': None, 'message': None, 'result': None, 'requested_by_id': (actor or {}).get('id'),
               'requested_by': (actor or {}).get('name'), 'requested_role': role, 'forced': bool(force),
               'created_at': now, 'sent_at': None, 'started_at': None, 'finished_at': None,
               'expires_at': now + timedelta(minutes=ttl)}
        if action == 'wake_pc':
            # Logged against the PC being woken; delivered to the relay PC's link.
            row['console_id'] = console_id
        db.session.execute(text("""
            INSERT INTO pc_remote_commands (id, batch_id, vendor_id, console_id, link_id, action, params, status,
                requested_by_id, requested_by, requested_role, forced, created_at, expires_at)
            VALUES (:id, :batch_id, :vendor_id, :console_id, :link_id, :action, CAST(:params AS jsonb), 'queued',
                :requested_by_id, :requested_by, :requested_role, :forced, :created_at, :expires_at)"""), row)
        row['params'] = run_params
        created.append((row, run_link, run_console, supported if action != 'wake_pc' else None))

    if not created:
        db.session.rollback()
        reasons = {s['reason'] for s in skipped}
        if len(skipped) == 1:
            raise CafeError(f"{skipped[0]['console_name']}: {skipped[0]['reason']}", 409)
        raise CafeError(reasons.pop() if len(reasons) == 1 else 'None of those PCs can run this right now', 409)
    from app.services.cafe_wallet_service import audit
    if action not in ('screen_watch', 'screenshot'):
        audit(vendor_id, actor, 'pc.command_requested',
              {'action': action, 'params': params, 'console_ids': [r[0]['console_id'] for r in created],
               'skipped': [s['console_id'] for s in skipped], 'batch_id': batch_id, 'forced': bool(force)})
    db.session.commit()

    for row, run_link, run_console, supported in created:
        payload = _kiosk_payload(dict(row, console_id=run_console, params=json.dumps(row['params'])))
        _emit(COMMAND_EVENT, payload, f'kiosk_link_{run_link}')
        if action == 'copy_game_lan':
            _lan_share(dict(row, params=json.dumps(row['params'])), run_console)
        if supported is None and action in LEGACY_ACTIONS:
            # Kiosk builds before pc_commands_v1 only know the troubleshoot event; the
            # report they send back carries this request_id and closes the command.
            _emit('kiosk.troubleshoot.requested',
                  {'vendor_id': vendor_id, 'console_id': run_console, 'action': action, 'request_id': row['id'],
                   'requested_by': row['requested_by'], 'server_time': stamp(utcnow())},
                  f'kiosk_link_{run_link}')
    commands = [_public(dict(r[0], params=json.dumps(r[0]['params'])), names) for r in created]
    for command in commands:
        _emit(DASHBOARD_COMMAND_EVENT, _dashboard_event(command), f'vendor_{vendor_id}')
    return {'batch_id': batch_id, 'action': action, 'commands': commands, 'skipped': skipped}


def queue(vendor_id, console_id, link_id, action, params, ttl, actor, role):
    """Adds one command the server itself decided on. The caller commits, then calls push()."""
    now = utcnow()
    row = {'id': str(uuid.uuid4()), 'batch_id': str(uuid.uuid4()), 'vendor_id': vendor_id, 'console_id': console_id,
           'link_id': link_id, 'action': action, 'params': json.dumps(params), 'requested_by_id': (actor or {}).get('id'),
           'requested_by': (actor or {}).get('name'), 'requested_role': role, 'created_at': now,
           'expires_at': now + timedelta(minutes=ttl)}
    return dict(db.session.execute(text("""
        INSERT INTO pc_remote_commands (id, batch_id, vendor_id, console_id, link_id, action, params, status,
            requested_by_id, requested_by, requested_role, forced, created_at, expires_at)
        VALUES (:id, :batch_id, :vendor_id, :console_id, :link_id, :action, CAST(:params AS jsonb), 'queued',
            :requested_by_id, :requested_by, :requested_role, false, :created_at, :expires_at) RETURNING *"""), row).mappings().one())


def push(row):
    """Sends a committed queue() command to its PC and tells the dashboard."""
    _emit(COMMAND_EVENT, _kiosk_payload(row), f"kiosk_link_{row['link_id']}")
    _emit(DASHBOARD_COMMAND_EVENT, _dashboard_event(_public(row)), f"vendor_{row['vendor_id']}")


def _relay(vendor_id, links, inventories, exclude):
    """An online, linked PC (not being woken) that can send Wake-on-LAN."""
    online = _presence(vendor_id)
    now = utcnow()
    for console_id, link_id in links.items():
        if console_id in exclude:
            continue
        seen = online.get(link_id)
        supported = _supported(inventories.get(console_id))
        if seen and (now - seen).total_seconds() <= ONLINE_SECONDS and supported and 'wake_pc' in supported:
            return link_id, console_id
    return None


def _dashboard_event(command):
    return {k: command.get(k) for k in ('command_id', 'batch_id', 'console_id', 'action', 'status', 'progress',
                                       'message', 'finished_at')}


def history(vendor_id, console_id=None, limit=50, before=None, include_screen=False):
    """Activity log (newest first)."""
    require_ready()
    _expire(vendor_id=vendor_id)
    db.session.commit()
    sql = 'SELECT * FROM pc_remote_commands WHERE vendor_id=:v'
    params = {'v': vendor_id, 'n': max(1, min(int(limit or 50), 200))}
    if console_id is not None:
        sql += ' AND console_id=:c'
        params['c'] = console_id
    if not include_screen:
        sql += " AND action NOT IN ('screen_watch','screenshot')"
    if before:
        try:
            params['b'] = datetime.fromisoformat(str(before).rstrip('Z'))
        except ValueError:
            raise CafeError('before must be a time')
        sql += ' AND created_at < :b'
    sql += ' ORDER BY created_at DESC LIMIT :n'
    names = _pcs(vendor_id)
    rows = db.session.execute(text(sql), params).mappings().all()
    items = [_public(row, names) for row in rows]
    return {'items': items, 'next_before': items[-1]['created_at'] if len(items) == params['n'] else None}


def cancel(vendor_id, command_id, actor):
    require_ready()
    try:
        command_id = str(uuid.UUID(str(command_id)))
    except ValueError:
        raise CafeError('Unknown command', 404)
    row = db.session.execute(text('SELECT * FROM pc_remote_commands WHERE id=:id AND vendor_id=:v FOR UPDATE'),
                             {'id': command_id, 'v': vendor_id}).mappings().first()
    if not row:
        raise CafeError('Unknown command', 404)
    if row['status'] not in OPEN:
        raise CafeError('This action already finished', 409)
    db.session.execute(text("UPDATE pc_remote_commands SET status='cancelled', finished_at=:now, message=:m WHERE id=:id"),
                       {'id': command_id, 'now': utcnow(), 'm': f"Cancelled by {(actor or {}).get('name')}"[:300]})
    from app.services.cafe_wallet_service import audit
    audit(vendor_id, actor, 'pc.command_cancelled', {'command_id': command_id, 'action': row['action'],
                                                    'console_id': row['console_id']})
    db.session.commit()
    if row['link_id']:
        _emit(CANCEL_EVENT, {'command_id': command_id, 'vendor_id': vendor_id, 'console_id': row['console_id'],
                             'server_time': stamp(utcnow())}, f"kiosk_link_{row['link_id']}")
    updated = db.session.execute(text('SELECT * FROM pc_remote_commands WHERE id=:id'), {'id': command_id}).mappings().first()
    result = _public(updated, _pcs(vendor_id))
    _emit(DASHBOARD_COMMAND_EVENT, _dashboard_event(result), f'vendor_{vendor_id}')
    return result


def announce_rename(vendor_id, console_id, name):
    """Tells the PC's kiosk and the open dashboards about a saved station name."""
    link_id = _links(vendor_id).get(console_id)
    payload = {'vendor_id': vendor_id, 'console_id': console_id, 'console_name': name, 'server_time': stamp(utcnow())}
    if link_id:
        _emit('kiosk.station.renamed', payload, f'kiosk_link_{link_id}')
    _emit('pc.inventory.updated', payload, f'vendor_{vendor_id}')


def rename_station(vendor_id, console_id, data, actor, role):
    """Renames the station everywhere (dashboard, kiosk lock screen/QR, bookings) and, if asked,
    the PC's Windows computer name too. The station name is consoles.model_number, the same field
    Gaming Stations edits."""
    if not isinstance(data, dict):
        raise CafeError('Supply a JSON object')
    name = data.get('name')
    if not isinstance(name, str) or not name.strip():
        raise CafeError('Enter a name for the PC')
    name = ' '.join(name.split())
    if len(name) > 50:
        raise CafeError('The name can be at most 50 characters')
    row = db.session.execute(text('SELECT console_number, model_number FROM consoles WHERE id=:c AND vendor_id=:v FOR UPDATE'),
                             {'c': console_id, 'v': vendor_id}).mappings().first()
    if not row:
        raise CafeError('That PC does not belong to this cafe', 404)
    old = str(row['model_number'] or '').strip() or f"PC {row['console_number']}"
    also_windows = data.get('windows_name', False)
    if type(also_windows) is not bool:
        raise CafeError('windows_name must be true or false')
    if also_windows and not role_allows(role, 'manager'):
        raise CafeError('Only a manager or the owner can rename the Windows computer', 403)
    db.session.execute(text('UPDATE consoles SET model_number=:n WHERE id=:c AND vendor_id=:v'),
                       {'n': name, 'c': console_id, 'v': vendor_id})
    from app.services.cafe_wallet_service import audit
    audit(vendor_id, actor, 'pc.renamed', {'console_id': console_id, 'from': old, 'to': name})
    db.session.commit()
    announce_rename(vendor_id, console_id, name)
    result = {'console_id': console_id, 'console_name': name, 'previous_name': old, 'windows': None}
    if also_windows and ready():
        try:
            result['windows'] = create(vendor_id, actor, role, {'action': 'rename_pc', 'console_ids': [console_id],
                                                                'params': {'name': windows_name(name)}})
        except CafeError as error:
            result['windows'] = {'error': error.message}
    return result


def station_name(link):
    """Name of this PC's station, for the kiosk heartbeat."""
    row = db.session.execute(text('SELECT console_number, model_number FROM consoles WHERE id=:c'),
                             {'c': link.console_id}).mappings().first()
    if not row:
        return None
    return str(row['model_number'] or '').strip() or f"PC {row['console_number']}"


# ----------------------------------------------------------------- kiosk: commands

def pending(link):
    """Open commands for this PC (pull fallback for a missed socket event). Marks them sent."""
    if not ready():
        return {'items': [], 'server_time': stamp(utcnow())}
    _expire(link_id=link.id)
    rows = db.session.execute(text("""
        SELECT * FROM pc_remote_commands WHERE link_id=:l AND status IN ('queued','sent','accepted','running')
        ORDER BY created_at LIMIT 50"""), {'l': link.id}).mappings().all()
    db.session.execute(text("UPDATE pc_remote_commands SET status='sent', sent_at=COALESCE(sent_at, :now) WHERE link_id=:l AND status='queued'"),
                       {'l': link.id, 'now': utcnow()})
    db.session.commit()
    items = []
    for row in rows:
        payload = _kiosk_payload(row)
        payload['console_id'] = link.console_id  # wake_pc rows are logged against the woken PC
        payload['status'] = 'sent' if row['status'] == 'queued' else row['status']
        items.append(payload)
    return {'items': items, 'server_time': stamp(utcnow())}


def lan_shares(link):
    """Open LAN copies this PC is the source of (pull fallback for kiosk.lan_share.requested)."""
    if not ready():
        return {'items': []}
    rows = db.session.execute(text("""
        SELECT * FROM pc_remote_commands WHERE vendor_id=:v AND action='copy_game_lan'
            AND status IN ('queued','sent','accepted','running') AND expires_at >= :now
            AND (params->>'source_console_id')::int = :c"""),
        {'v': link.vendor_id, 'c': link.console_id, 'now': utcnow()}).mappings().all()
    items = []
    for row in rows:
        params = _json(row['params']) or {}
        target_link = _links(link.vendor_id).get(row['console_id'])
        target_inv = _inventories(link.vendor_id).get(target_link) if target_link else None
        items.append({'command_id': str(row['id']), 'store': params.get('store'), 'game_id': params.get('game_id'),
                      'name': params.get('name'), 'target_console_id': row['console_id'],
                      'target_lan_ip': (((target_inv or {}).get('inventory') or {}).get('network') or {}).get('lan_ip'),
                      'port': LAN_PORT, 'lan_token': lan_token(str(row['id'])), 'expires_at': stamp(row['expires_at'])})
    return {'items': items, 'server_time': stamp(utcnow())}


def pending_count(link):
    if not ready():
        return 0
    return int(db.session.execute(text(
        "SELECT count(*) FROM pc_remote_commands WHERE link_id=:l AND status IN ('queued','sent') AND expires_at >= :now"),
        {'l': link.id, 'now': utcnow()}).scalar() or 0)


def report_status(link, command_id, data):
    """The PC tells us how a command went. Idempotent for repeats of the same final status."""
    if not ready():
        raise CafeError('PC management is not enabled on the server yet', 503)
    if not isinstance(data, dict):
        raise CafeError('Supply a JSON object')
    try:
        command_id = str(uuid.UUID(str(command_id)))
    except ValueError:
        raise CafeError('Unknown command', 404)
    status = data.get('status')
    if status not in KIOSK_STATUSES:
        raise CafeError(f'status must be one of {", ".join(KIOSK_STATUSES)}')
    progress = data.get('progress')
    if progress is not None and (type(progress) is not int or not 0 <= progress <= 100):
        raise CafeError('progress must be 0 to 100')
    message = data.get('message')
    if message is not None:
        if not isinstance(message, str):
            raise CafeError('message must be text')
        message = message.strip()[:300]
    result = data.get('result')
    if result is not None:
        if not isinstance(result, dict):
            raise CafeError('result must be an object')
        if len(json.dumps(result, default=str).encode()) > RESULT_MAX_BYTES:
            raise CafeError('result is too large', 413)
    row = db.session.execute(text('SELECT * FROM pc_remote_commands WHERE id=:id FOR UPDATE'),
                             {'id': command_id}).mappings().first()
    if not row or row['link_id'] != link.id or row['vendor_id'] != link.vendor_id:
        raise CafeError('Unknown command', 404)
    if row['status'] in TERMINAL:
        db.session.rollback()
        if row['status'] == status:
            return {'ok': True, 'status': status}
        # Cancelled/expired: the kiosk should stop; a late success is still recorded in the message only.
        return {'ok': False, 'status': row['status'], 'stop': row['status'] in ('cancelled', 'expired')}
    now = utcnow()
    db.session.execute(text("""
        UPDATE pc_remote_commands SET status=:s, progress=COALESCE(:p, progress), message=COALESCE(:m, message),
            result=COALESCE(CAST(:r AS jsonb), result), sent_at=COALESCE(sent_at, :now),
            started_at=CASE WHEN :s IN ('accepted','running') THEN COALESCE(started_at, :now) ELSE started_at END,
            finished_at=CASE WHEN :s IN ('succeeded','failed','rejected') THEN :now ELSE NULL END
        WHERE id=:id"""),
        {'id': command_id, 's': status, 'p': 100 if status == 'succeeded' else progress, 'm': message,
         'r': json.dumps(result, default=str) if result is not None else None, 'now': now})
    db.session.commit()
    updated = db.session.execute(text('SELECT * FROM pc_remote_commands WHERE id=:id'), {'id': command_id}).mappings().first()
    _emit(DASHBOARD_COMMAND_EVENT, _dashboard_event(_public(updated)), f'vendor_{link.vendor_id}')
    return {'ok': True, 'status': status}


def close_from_report(link, request_id):
    """An older kiosk answers a troubleshoot request with a report: close the matching command."""
    if not request_id or not ready():
        return
    try:
        command_id = str(uuid.UUID(str(request_id)))
    except ValueError:
        return
    try:
        row = db.session.execute(text("""
            UPDATE pc_remote_commands SET status='succeeded', progress=100, finished_at=:now,
                message=COALESCE(message, 'Report received') WHERE id=:id AND link_id=:l AND status IN ('queued','sent','accepted','running')
            RETURNING *"""), {'id': command_id, 'l': link.id, 'now': utcnow()}).mappings().first()
        db.session.commit()
        if row:
            _emit(DASHBOARD_COMMAND_EVENT, _dashboard_event(_public(row)), f'vendor_{link.vendor_id}')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Closing command from report failed link=%s', link.id)


# ----------------------------------------------------------------- presence

def touch(link):
    """Heartbeat: remember the PC was online (at most one write every 20 s)."""
    if not ready():
        return
    try:
        now = utcnow()
        db.session.execute(text("""
            INSERT INTO kiosk_pc_presence (link_id, vendor_id, console_id, last_seen_at) VALUES (:l, :v, :c, :now)
            ON CONFLICT (link_id) DO UPDATE SET last_seen_at = EXCLUDED.last_seen_at, console_id = EXCLUDED.console_id
            WHERE kiosk_pc_presence.last_seen_at < :cut"""),
            {'l': link.id, 'v': link.vendor_id, 'c': link.console_id, 'now': now, 'cut': now - timedelta(seconds=20)})
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('PC presence update failed link=%s', link.id)


# ----------------------------------------------------------------- LAN heartbeat

LAN_CAPABILITY = 'pc_lan_presence_v1'
LAN_MAX_PEERS = 64
LAN_MAX_AGE_SECONDS = 120


def lan_ready():
    try:
        return db.engine.dialect.name == 'postgresql' and bool(
            db.session.execute(text("SELECT to_regclass('kiosk_pc_lan_presence')")).scalar())
    except Exception:
        db.session.rollback()
        return False


def save_lan_peers(link, data):
    """A kiosk reports the PCs of its cafe it heard on the LAN: {"peers": [{"console_id": 7, "age_seconds": 4}]}.

    Only PCs of the reporter's own cafe count; the reporter itself is online by this call."""
    if not isinstance(data, dict) or not isinstance(data.get('peers', []), list):
        raise CafeError('Supply {"peers": [...]}')
    touch(link)
    if not lan_ready():
        return {'ok': True, 'stored': False, 'accepted': 0}
    now = utcnow()
    heard = {}
    for peer in (data.get('peers') or [])[:LAN_MAX_PEERS]:
        if not isinstance(peer, dict):
            continue
        console_id, age = peer.get('console_id'), peer.get('age_seconds', 0)
        if type(console_id) is not int or console_id == link.console_id:
            continue
        if not isinstance(age, (int, float)) or isinstance(age, bool) or age < 0 or age > LAN_MAX_AGE_SECONDS:
            continue
        seen = now - timedelta(seconds=age)
        if console_id not in heard or seen > heard[console_id]:
            heard[console_id] = seen
    mine = set(_pcs(link.vendor_id)) if heard else set()
    accepted = 0
    # Always in the same order: PCs reporting each other at the same moment would deadlock otherwise.
    for console_id, seen in sorted(heard.items()):
        if console_id not in mine:
            continue
        db.session.execute(text("""
            INSERT INTO kiosk_pc_lan_presence (vendor_id, console_id, seen_at, seen_by_console_id)
            VALUES (:v, :c, :at, :by)
            ON CONFLICT (vendor_id, console_id) DO UPDATE SET seen_at = EXCLUDED.seen_at,
                seen_by_console_id = EXCLUDED.seen_by_console_id
            WHERE kiosk_pc_lan_presence.seen_at < EXCLUDED.seen_at"""),
            {'v': link.vendor_id, 'c': console_id, 'at': seen, 'by': link.console_id})
        accepted += 1
    db.session.commit()
    return {'ok': True, 'stored': True, 'accepted': accepted}


def _lan_presence(vendor_id):
    if not lan_ready():
        return {}
    rows = db.session.execute(text(
        'SELECT console_id, seen_at, seen_by_console_id FROM kiosk_pc_lan_presence WHERE vendor_id=:v'),
        {'v': vendor_id}).mappings().all()
    return {row['console_id']: row for row in rows}


def _presence(vendor_id):
    rows = db.session.execute(text('SELECT link_id, last_seen_at FROM kiosk_pc_presence WHERE vendor_id=:v'),
                              {'v': vendor_id}).mappings().all()
    return {row['link_id']: row['last_seen_at'] for row in rows}


# ----------------------------------------------------------------- inventory

def save_inventory(link, data):
    if not isinstance(data, dict):
        raise CafeError('Supply a JSON object')
    raw = json.dumps(data, default=str)
    if len(raw.encode()) > INVENTORY_MAX_BYTES:
        raise CafeError('Inventory is too large', 413)
    if not isinstance(data.get('games', []), list):
        raise CafeError('games must be a list')
    if not ready():
        return {'ok': True, 'stored': False}
    db.session.execute(text("""
        INSERT INTO kiosk_pc_inventory (link_id, vendor_id, console_id, inventory, reported_at)
        VALUES (:l, :v, :c, CAST(:i AS jsonb), :at)
        ON CONFLICT (link_id) DO UPDATE SET vendor_id = EXCLUDED.vendor_id, console_id = EXCLUDED.console_id,
            inventory = EXCLUDED.inventory, reported_at = EXCLUDED.reported_at"""),
        {'l': link.id, 'v': link.vendor_id, 'c': link.console_id, 'i': raw, 'at': utcnow()})
    db.session.commit()
    touch(link)
    _emit(DASHBOARD_INVENTORY_EVENT, {'vendor_id': link.vendor_id, 'console_id': link.console_id,
                                      'server_time': stamp(utcnow())}, f'vendor_{link.vendor_id}')
    return {'ok': True, 'stored': True}


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _game_row(game):
    if not isinstance(game, dict):
        return None
    store = game.get('store') if game.get('store') in STORES else 'local'
    game_id = str(game.get('id') or game.get('game_id') or game.get('name') or '')[:200]
    if not game_id:
        return None
    state = game.get('update_state')
    if state not in ('up_to_date', 'update_available', 'updating', 'installing', 'broken', 'unknown'):
        state = 'update_available' if game.get('update_available') is True else (
            'up_to_date' if game.get('update_available') is False else 'unknown')
    return {'store': store, 'game_id': game_id, 'name': str(game.get('name') or game_id)[:120],
            'version': (str(game['version'])[:60] if game.get('version') is not None else None),
            'size_bytes': _num(game.get('size_bytes')), 'update_state': state,
            'update_size_bytes': _num(game.get('update_size_bytes')),
            'image_url': game.get('image_url') if isinstance(game.get('image_url'), str) and
                         game['image_url'].startswith('https://') else None,
            'last_played_at': game.get('last_played_at') if isinstance(game.get('last_played_at'), str) else None}


def _pc_summary(inventory):
    inventory = inventory or {}
    games = [g for g in (_game_row(x) for x in (inventory.get('games') or [])) if g]
    disks = [{'drive': str(d.get('drive'))[:8], 'free_bytes': _num(d.get('free_bytes')),
              'total_bytes': _num(d.get('total_bytes'))}
             for d in (inventory.get('disks') or []) if isinstance(d, dict)][:8]
    hw = inventory.get('hardware') if isinstance(inventory.get('hardware'), dict) else {}
    net = inventory.get('network') if isinstance(inventory.get('network'), dict) else {}
    windows = inventory.get('windows') if isinstance(inventory.get('windows'), dict) else {}
    return {'games_count': len(games),
            'updates_available': sum(1 for g in games if g['update_state'] == 'update_available'),
            'games_updating': sum(1 for g in games if g['update_state'] in ('updating', 'installing')),
            'disks': disks,
            'hardware': {k: hw.get(k) for k in ('cpu', 'gpu', 'gpu_driver', 'ram_gb', 'model', 'uptime_hours',
                                                'cpu_temp_c', 'gpu_temp_c') if hw.get(k) is not None},
            'network': {k: net.get(k) for k in ('lan_ip', 'mac', 'hostname', 'link_speed_mbps') if net.get(k) is not None},
            'windows': {k: windows.get(k) for k in ('version', 'build', 'pending_reboot', 'updates_pending',
                                                    'defender_enabled') if windows.get(k) is not None},
            'volume_percent': _num(inventory.get('volume_percent')),
            'running': [str(p)[:64] for p in (inventory.get('running_programs') or []) if isinstance(p, str)][:40]}


# These can only succeed when the PC's Windows helper service did the work. Restart and shut down are left
# out on purpose: kiosks up to 1.2.34 answer "Restarting in 30 s" before they ask the helper.
HELPER_PROOF = ('sync_time', 'rename_pc', 'cleanup_disk', 'disk_check', 'network_reset', 'kill_process', 'windows_update')


def _helper_states(vendor_id, inventories):
    """{link_id: 'ok' | 'down'} from the newest sign: what the kiosk reports (inventory helper.running, newer
    kiosks) or the last command that shows it. No sign = not in the dict."""
    signs = {}
    for link_id, row in inventories.items():
        helper = row['inventory'].get('helper')
        if isinstance(helper, dict) and isinstance(helper.get('running'), bool):
            signs[link_id] = (row['reported_at'], 'ok' if helper['running'] else 'down')
    for row in db.session.execute(text("""
            SELECT DISTINCT ON (link_id) link_id, status, finished_at FROM pc_remote_commands
            WHERE vendor_id=:v AND finished_at IS NOT NULL AND (
                (status='failed' AND message ILIKE '%helper service isn''t running%')
                OR (status='succeeded' AND (action = ANY(:a)
                    OR (action='update_kiosk_app' AND message LIKE 'Installing version%'))))
            ORDER BY link_id, finished_at DESC"""), {'v': vendor_id, 'a': list(HELPER_PROOF)}).mappings():
        known = signs.get(row['link_id'])
        if not known or row['finished_at'] > known[0]:
            signs[row['link_id']] = (row['finished_at'], 'ok' if row['status'] == 'succeeded' else 'down')
    return {link_id: state for link_id, (_, state) in signs.items()}


# ----------------------------------------------------------------- dashboard reads

def fleet(vendor_id, role, can_control, can_unlock):
    from app.services.kiosk_pc_settings import open_problems
    require_ready()
    names = _pcs(vendor_id)
    links = _links(vendor_id)
    inventories = _inventories(vendor_id)
    presence = _presence(vendor_id)
    lan = _lan_presence(vendor_id)
    helpers = _helper_states(vendor_id, inventories)
    reports = {row['console_id']: row for row in db.session.execute(text("""
        SELECT DISTINCT ON (console_id) console_id, app_version, report, reported_at FROM kiosk_pc_reports
        WHERE vendor_id=:v ORDER BY console_id, reported_at DESC"""), {'v': vendor_id}).mappings().all()} \
        if db.session.execute(text("SELECT to_regclass('kiosk_pc_reports')")).scalar() else {}
    screens = {row['console_id']: row['captured_at'] for row in db.session.execute(text(
        'SELECT console_id, captured_at FROM kiosk_pc_screens WHERE vendor_id=:v'), {'v': vendor_id}).mappings().all()}
    _expire(vendor_id=vendor_id)
    db.session.commit()
    open_rows = db.session.execute(text("""
        SELECT * FROM pc_remote_commands WHERE vendor_id=:v AND status IN ('queued','sent','accepted','running')
            AND action NOT IN ('screen_watch','screenshot') ORDER BY created_at DESC LIMIT 300"""),
        {'v': vendor_id}).mappings().all()
    open_by_pc = {}
    for row in open_rows:
        open_by_pc.setdefault(row['console_id'], []).append(_public(row, names))
    # The last finished download per PC (a day back), so a failed Steam install says why.
    last_download = {row['console_id']: _download_view(_public(row, names)) for row in db.session.execute(text("""
        SELECT DISTINCT ON (console_id) * FROM pc_remote_commands
        WHERE vendor_id=:v AND action = ANY(:a) AND status IN ('succeeded','failed','rejected','expired','cancelled')
          AND COALESCE(finished_at, created_at) > :since
        ORDER BY console_id, COALESCE(finished_at, created_at) DESC"""),
        {'v': vendor_id, 'a': list(DOWNLOAD_ACTIONS), 'since': utcnow() - timedelta(days=1)}).mappings().all()}
    now = utcnow()
    playing, open_sessions, whole = {}, {}, set()
    try:
        from app.services import pc_control
        playing = pc_control.now_playing(vendor_id)
        whole = pc_control.whole_pcs(list(names))
        if pc_control.ready():
            pc_control._expire(vendor_id=vendor_id)
            db.session.commit()
            for row in db.session.execute(text("""
                    SELECT * FROM pc_remote_sessions WHERE vendor_id=:v AND status IN ('requested','active')
                    ORDER BY created_at"""), {'v': vendor_id}).mappings().all():
                open_sessions.setdefault(row['console_id'], []).append(pc_control._session_public(row, names))
    except ImportError:
        pass
    except Exception:
        db.session.rollback()
        current_app.logger.exception('PC now playing failed vendor=%s', vendor_id)
    items = []
    for console_id in sorted(names):  # links to deleted or non-PC consoles are not PCs of this cafe
        link_id = links.get(console_id)
        inv_row = inventories.get(link_id) if link_id else None
        inventory = inv_row['inventory'] if inv_row else None
        seen = presence.get(link_id) if link_id else None
        report_row = reports.get(console_id)
        report = _json(report_row['report']) if report_row else None
        supported = _supported(inventory)
        helper_state = helpers.get(link_id, 'unknown')
        problems = open_problems(report)
        if helper_state == 'ok':  # the kiosk keeps this problem until its app restarts
            problems = [p for p in problems if p.get('code') != 'helper_missing']
        lan_row = lan.get(console_id)
        lan_seen = lan_row['seen_at'] if lan_row else None
        items.append({
            'console_id': console_id, 'console_name': names.get(console_id) or f'PC {console_id}',
            'linked': link_id is not None,
            'online': bool(seen and (now - seen).total_seconds() <= ONLINE_SECONDS),
            'last_seen_at': stamp(seen),
            # LAN heartbeat: another PC of the cafe heard this one on the LAN. Online here but
            # Offline above means the PC is on and lost its link to the server (not asleep or off).
            'lan_online': bool(lan_seen and (now - lan_seen).total_seconds() <= ONLINE_SECONDS),
            'lan_seen_at': stamp(lan_seen),
            'lan_seen_by': lan_row['seen_by_console_id'] if lan_row else None,
            'busy': _busy(vendor_id, console_id) if link_id else False,
            'kiosk_state': (report or {}).get('kiosk_state'),
            'app_version': (inventory or {}).get('app_version') or (report_row['app_version'] if report_row else None),
            'problems': problems[:10],
            'helper_state': helper_state,
            'inventory_at': stamp(inv_row['reported_at']) if inv_row else None,
            'summary': _pc_summary(inventory) if inventory else None,
            'supports': sorted(supported) if supported is not None else list(LEGACY_ACTIONS),
            'kiosk_update_needed': supported is None,
            'screen_at': stamp(screens.get(console_id)),
            'open_commands': open_by_pc.get(console_id, [])[:5],
            'downloads': _downloads(open_by_pc.get(console_id, [])),
            'last_download': last_download.get(console_id),
            'now_playing': playing.get(console_id),
            # The gamer has the Windows desktop, so the kiosk can't say which game is open.
            'whole_pc': console_id in whole,
            'remote_sessions': open_sessions.get(console_id, []),
        })
    from app.services.kiosk_pc_settings import _console_names
    # Half-deleted PCs are not part of the cafe any more; 'linked' ones still hold a kiosk licence.
    leftovers = [{'console_id': cid, 'console_name': name, 'linked': cid in links}
                 for cid, name in sorted(_console_names(vendor_id, leftovers=True).items())]
    return {'items': items, 'leftovers': leftovers, 'catalog': catalog(role, can_control, can_unlock), 'server_time': stamp(now),
            'online_seconds': ONLINE_SECONDS}


DOWNLOAD_ACTIONS = ('install_game', 'update_game', 'update_all_games', 'copy_game_lan', 'verify_game')


def _downloads(commands):
    """Game downloads on one PC (install, update, LAN copy, verify) for the PC Kiosk page:
    waiting (queued, or sent and waiting for the PC to be free) or running with progress."""
    return [_download_view(c) for c in commands if c.get('action') in DOWNLOAD_ACTIONS]


def _download_view(c):
    params = c.get('params') or {}
    state = {'running': 'downloading', 'succeeded': 'done', 'queued': 'waiting', 'sent': 'waiting',
             'accepted': 'waiting'}.get(c.get('status'), 'failed')
    return {'command_id': c.get('command_id'), 'action': c.get('action'), 'label': c.get('label'),
            'store': params.get('store'), 'game_id': params.get('game_id'),
            'name': params.get('name') or params.get('game_id') or c.get('label'),
            'state': state, 'status': c.get('status'), 'progress': c.get('progress'), 'message': c.get('message'),
            'when': params.get('when'), 'created_at': c.get('created_at'), 'started_at': c.get('started_at'),
            'finished_at': c.get('finished_at')}


def games(vendor_id):
    """Every game on every PC, grouped by game, with where an update is needed."""
    require_ready()
    names = _pcs(vendor_id)
    links = _links(vendor_id)
    inventories = _inventories(vendor_id)
    by_key = {}
    reporting = []
    for link_id, inv in inventories.items():
        console_id = inv['console_id']
        if links.get(console_id) != link_id:
            continue  # an old link of a relinked PC
        reporting.append(console_id)
        for game in (inv['inventory'].get('games') or []):
            row = _game_row(game)
            if not row:
                continue
            key = (row['store'], row['game_id'])
            entry = by_key.setdefault(key, {'store': row['store'], 'game_id': row['game_id'], 'name': row['name'],
                                            'image_url': row['image_url'], 'pcs': []})
            entry['image_url'] = entry['image_url'] or row['image_url']
            entry['pcs'].append({'console_id': console_id, 'console_name': names.get(console_id) or f'PC {console_id}',
                                 'version': row['version'], 'update_state': row['update_state'],
                                 'size_bytes': row['size_bytes'], 'update_size_bytes': row['update_size_bytes'],
                                 'last_played_at': row['last_played_at']})
    _expire(vendor_id=vendor_id)
    db.session.commit()
    open_rows = db.session.execute(text("""
        SELECT * FROM pc_remote_commands WHERE vendor_id=:v AND status IN ('queued','sent','accepted','running')
            AND action IN ('update_game','install_game','copy_game_lan','verify_game','uninstall_game','update_all_games')
        ORDER BY created_at DESC"""), {'v': vendor_id}).mappings().all()
    jobs = {}
    for row in open_rows:
        params = _json(row['params']) or {}
        key = (params.get('store'), params.get('game_id'))
        jobs.setdefault(key, []).append(_public(row, names))
    items = []
    for key, entry in by_key.items():
        pcs = sorted(entry['pcs'], key=lambda p: p['console_name'])
        versions = sorted({p['version'] for p in pcs if p['version']})
        items.append(dict(entry, pcs=pcs, installed_count=len(pcs),
                          update_count=sum(1 for p in pcs if p['update_state'] == 'update_available'),
                          versions=versions, mixed_versions=len(versions) > 1,
                          missing_on=[{'console_id': c, 'console_name': names.get(c) or f'PC {c}'}
                                      for c in sorted(reporting) if c not in {p['console_id'] for p in pcs}],
                          jobs=jobs.get(key, [])[:20]))
    # Installs of games not on any PC yet.
    for key, rows in jobs.items():
        if key not in by_key and key[0] and key[1]:
            first = rows[0]
            items.append({'store': key[0], 'game_id': key[1], 'name': first['params'].get('name') or key[1],
                          'image_url': None, 'pcs': [], 'installed_count': 0, 'update_count': 0, 'versions': [],
                          'mixed_versions': False, 'missing_on': [], 'jobs': rows[:20]})
    items.sort(key=lambda g: (-g['update_count'], g['name'].lower()))
    return {'items': items, 'pcs_total': len(names), 'pcs_reporting': len(reporting),
            'stores': list(STORES), 'server_time': stamp(utcnow())}


def search_catalog(query, store='steam'):
    """Steam store search for "Install game" (public store API); other launchers get Hash's
    list of known launcher ids (staff can also type any id)."""
    if store and store != 'steam':
        from app.services import pc_control
        return pc_control.launcher_catalog(store, query)
    query = _text(query, 'q', 80)
    import requests
    try:
        response = requests.get('https://store.steampowered.com/api/storesearch/',
                                params={'term': query, 'l': 'english', 'cc': 'IN'}, timeout=6)
        response.raise_for_status()
        items = (response.json() or {}).get('items') or []
    except Exception:
        current_app.logger.exception('Steam store search failed')
        raise CafeError('Steam search is not answering right now. Enter the Steam app id instead.', 502)
    return {'items': [{'store': 'steam', 'game_id': str(item.get('id')), 'name': item.get('name'),
                       'image_url': item.get('tiny_image')}
                      for item in items if item.get('type') in (None, 'app') and item.get('id')][:20]}


# ----------------------------------------------------------------- screens

# The dashboard's screen wall asks for 480 px pictures; a PC that staff opened, for 1280 px.
WALL_MAX_WIDTH = 480


def _watching(link):
    """A screenshot/screen-watch for this PC is open: only then do we accept its screen.

    Copying the screen every few seconds, with the privacy mark on top, can make a game stutter. So
    the wall (small pictures of every PC, open all day) ends for a PC once a game opens on it.
    create() does not start it there either.
    """
    rows = db.session.execute(text("""
        SELECT action, params, created_at, status FROM pc_remote_commands
        WHERE link_id=:l AND action IN ('screen_watch','screenshot') AND created_at >= :since
            AND status NOT IN ('cancelled','rejected','failed','expired')"""),
        {'l': link.id, 'since': utcnow() - timedelta(seconds=330)}).mappings().all()
    now = utcnow()
    in_game = None
    for row in rows:
        if row['action'] == 'screenshot':
            if row['status'] in OPEN and (now - row['created_at']).total_seconds() <= 120:
                return True
            continue
        params = _json(row['params']) or {}
        if (params.get('max_width') or 640) <= WALL_MAX_WIDTH:
            if in_game is None:
                from app.services.pc_control import in_game as check
                in_game = check(link.id, link.console_id)
            if in_game:
                continue  # Refusing the picture (409) makes the kiosk stop capturing.
        seconds = params.get('seconds') or 60
        if (now - row['created_at']).total_seconds() <= seconds + 15:
            return True
    return False


def save_screen(link, image, width=None, height=None):
    if not ready():
        return {'ok': True, 'stored': False}
    if not image or len(image) > SCREEN_MAX_BYTES:
        raise CafeError('Screen image must be a JPEG up to 300 KB', 413)
    if image[:3] != b'\xff\xd8\xff':
        raise CafeError('Screen image must be a JPEG')
    if not _watching(link):
        raise CafeError('Nobody asked for this PC\'s screen', 409)
    now = utcnow()
    db.session.execute(text("""
        INSERT INTO kiosk_pc_screens (vendor_id, console_id, link_id, image, width, height, captured_at)
        VALUES (:v, :c, :l, :img, :w, :h, :at)
        ON CONFLICT (vendor_id, console_id) DO UPDATE SET link_id = EXCLUDED.link_id, image = EXCLUDED.image,
            width = EXCLUDED.width, height = EXCLUDED.height, captured_at = EXCLUDED.captured_at
        WHERE kiosk_pc_screens.captured_at < :throttle"""),
        {'v': link.vendor_id, 'c': link.console_id, 'l': link.id, 'img': image, 'w': width, 'h': height, 'at': now,
         'throttle': now - timedelta(milliseconds=900)})
    db.session.commit()
    _emit(DASHBOARD_SCREEN_EVENT, {'vendor_id': link.vendor_id, 'console_id': link.console_id,
                                   'captured_at': stamp(now)}, f'vendor_{link.vendor_id}')
    return {'ok': True, 'stored': True}


def screens(vendor_id):
    require_ready()
    names = _pcs(vendor_id)
    rows = db.session.execute(text(
        'SELECT console_id, width, height, captured_at FROM kiosk_pc_screens WHERE vendor_id=:v'),
        {'v': vendor_id}).mappings().all()
    return {'items': [{'console_id': r['console_id'], 'console_name': names.get(r['console_id']) or f"PC {r['console_id']}",
                       'width': r['width'], 'height': r['height'], 'captured_at': stamp(r['captured_at'])}
                      for r in rows if r['console_id'] in names],
            'server_time': stamp(utcnow())}


def screen_image(vendor_id, console_id):
    require_ready()
    row = db.session.execute(text('SELECT image, captured_at FROM kiosk_pc_screens WHERE vendor_id=:v AND console_id=:c'),
                             {'v': vendor_id, 'c': console_id}).mappings().first()
    if not row:
        raise CafeError('No screen from this PC yet', 404)
    return bytes(row['image']), row['captured_at']
