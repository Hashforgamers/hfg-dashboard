"""Admin PC control of cafe gaming PCs (hash-dashboard > PC Kiosk).

Adds three things on top of app/services/pc_remote.py (which keeps the allow-listed actions):

* **Now playing.** The kiosk reports what the PC is doing (``POST /api/kiosk/activity``:
  idle / launching / playing, the game and the foreground app) whenever it changes and
  every 60 s while a game runs. The PCs list shows it live. Kiosks that don't report it
  yet get a best guess from the running programs in their last inventory.
* **Remote desktop.** Anyone whose role has ``pc.control`` in Team Access opens a session on a PC: the dashboard and the PC
  connect with WebRTC (screen video PC -> admin, mouse/keyboard/clipboard/files admin -> PC
  on data channels). On the cafe LAN the media goes straight between the admin PC and the
  gaming PC; this server only relays the handshake (offer/answer/ICE candidates), enforces
  roles, and keeps the audit trail (``pc_remote_sessions``). The PC always shows a
  "Controlled by cafe staff" banner while a session is open and the gamer can't hide it.
* **File transfer.** Files go admin -> PC over the session's ``files`` data channel. The
  server records each transfer (name, size, SHA-256, destination folder) and the kiosk
  fetches that record before it accepts a single byte, so nothing unaudited lands on a PC.

Storage: sql/20261214_pc_remote_control.sql. Until it runs ``ready()`` is False, cafe
routes answer 503 and kiosk reports are accepted but not stored.
"""
from datetime import datetime, timedelta
import json
import os
import re
import uuid

from flask import current_app
from sqlalchemy import text

from app.extension.extensions import db
from app.services.cafe_wallet_service import CafeError

CAPABILITY = 'pc_control_v1'

# Socket events. Kiosk room: kiosk_link_<id>. Dashboard room: vendor_<id>.
KIOSK_REQUEST_EVENT = 'kiosk.remote_control.requested'
KIOSK_SIGNAL_EVENT = 'kiosk.remote_control.signal'
KIOSK_END_EVENT = 'kiosk.remote_control.ended'
DASHBOARD_SIGNAL_EVENT = 'pc.remote_control.signal'
DASHBOARD_SESSION_EVENT = 'pc.remote_control.updated'
DASHBOARD_ACTIVITY_EVENT = 'pc.activity.updated'
DASHBOARD_TRANSFER_EVENT = 'pc.file_transfer.updated'

MODES = {
    # mode: (label, needs the pc.control permission)
    'view': ('Watch screen live', False),
    'control': ('Remote control', True),
    'files': ('Send files', True),
}
NO_CONTROL = 'Your role can\'t {}. The owner can turn on "PC Remote Control & Files" in Team Access.'
ACTIVITY_STATES = ('idle', 'launching', 'playing', 'session', 'screensaver', 'locked')
STORES = ('steam', 'epic', 'riot', 'battlenet', 'ea_app', 'ubisoft', 'gog', 'xbox', 'rockstar', 'local')
DESTS = {
    # key: where the kiosk saves it (the kiosk maps these to real folders; no free paths)
    'transfers': r'C:\HashTransfers',
    'desktop': 'Desktop of the PC\'s Windows user',
    'downloads': 'Downloads of the PC\'s Windows user',
    'documents': 'Documents of the PC\'s Windows user',
    'games': 'Hash games folder (first game library drive)',
}

ANSWER_SECONDS = 60          # the PC must answer a new session within this
IDLE_SECONDS = 120           # an active session with no keepalive from the dashboard ends
ACTIVITY_FRESH_SECONDS = 180  # kiosk activity older than this is not "now"
MAX_SDP = 64 * 1024
MAX_FILE_BYTES = 200 * 2**30
SAFE_NAME = re.compile(r'^[^\\/:*?"<>|\x00-\x1f]{1,200}$')
RESERVED = re.compile(r'^(con|prn|aux|nul|com\d|lpt\d)(\..*)?$', re.I)
SHA256 = re.compile(r'^[0-9a-f]{64}$')

# Fallback "now playing" for kiosks that don't report activity yet: the running program
# names in their inventory matched against well-known game executables (lower case).
KNOWN_GAMES = {
    'valorant-win64-shipping.exe': ('riot', 'valorant', 'VALORANT'),
    'league of legends.exe': ('riot', 'league_of_legends', 'League of Legends'),
    'cs2.exe': ('steam', '730', 'Counter-Strike 2'),
    'dota2.exe': ('steam', '570', 'Dota 2'),
    'r5apex.exe': ('steam', '1172470', 'Apex Legends'),
    'r5apex_dx12.exe': ('steam', '1172470', 'Apex Legends'),
    'tslgame.exe': ('steam', '578080', 'PUBG: BATTLEGROUNDS'),
    'gta5.exe': ('steam', '271590', 'Grand Theft Auto V'),
    'gta5_enhanced.exe': ('steam', '3240220', 'Grand Theft Auto V Enhanced'),
    'rdr2.exe': ('steam', '1174180', 'Red Dead Redemption 2'),
    'fortniteclient-win64-shipping.exe': ('epic', 'Fortnite', 'Fortnite'),
    'rocketleague.exe': ('epic', 'Sugar', 'Rocket League'),
    'overwatch.exe': ('battlenet', 'Pro', 'Overwatch 2'),
    'cod.exe': ('battlenet', 'auks', 'Call of Duty'),
    'diablo iv.exe': ('battlenet', 'Fen', 'Diablo IV'),
    'hearthstone.exe': ('battlenet', 'WTCG', 'Hearthstone'),
    'wow.exe': ('battlenet', 'WoW', 'World of Warcraft'),
    'rainbowsix.exe': ('ubisoft', '635', 'Rainbow Six Siege'),
    'rainbowsix_be.exe': ('ubisoft', '635', 'Rainbow Six Siege'),
    'eldenring.exe': ('steam', '1245620', 'ELDEN RING'),
    'cyberpunk2077.exe': ('steam', '1091500', 'Cyberpunk 2077'),
    'rocketleague-win64-shipping.exe': ('epic', 'Sugar', 'Rocket League'),
    'minecraft.windows.exe': ('xbox', 'minecraft', 'Minecraft'),
    'javaw.exe': ('local', 'minecraft', 'Minecraft (Java)'),
    'fc25.exe': ('ea_app', 'fc25', 'EA SPORTS FC 25'),
    'fc26.exe': ('ea_app', 'fc26', 'EA SPORTS FC 26'),
    'marvel-win64-shipping.exe': ('steam', '2767030', 'Marvel Rivals'),
    'deadlock.exe': ('steam', '1422450', 'Deadlock'),
    'naraka.exe': ('steam', '1203220', 'NARAKA: BLADEPOINT'),
    'bf2042.exe': ('ea_app', 'bf2042', 'Battlefield 2042'),
    'forzahorizon5.exe': ('steam', '1551360', 'Forza Horizon 5'),
}

# Install from other launchers: games the kiosk can start installing through the launcher's
# own install flow (spec: install_game for non-Steam stores). Ids are the launcher's own
# product keys; staff can also type any id. Steam uses the live Steam search instead.
LAUNCHER_CATALOG = {
    'riot': [('valorant', 'VALORANT'), ('league_of_legends', 'League of Legends'),
             ('bacon', 'Legends of Runeterra')],
    'epic': [('Fortnite', 'Fortnite'), ('Sugar', 'Rocket League')],
    'battlenet': [('Pro', 'Overwatch 2'), ('auks', 'Call of Duty'), ('Fen', 'Diablo IV'),
                  ('WTCG', 'Hearthstone'), ('WoW', 'World of Warcraft')],
    'ubisoft': [('635', 'Rainbow Six Siege')],
    'ea_app': [], 'gog': [], 'xbox': [], 'rockstar': [],
}


# ----------------------------------------------------------------- basics

def utcnow():
    return datetime.utcnow()


def stamp(value):
    return value.isoformat() + 'Z' if value else None


def ready():
    try:
        if db.engine.dialect.name != 'postgresql':
            return False
        return bool(db.session.execute(text("SELECT to_regclass('pc_remote_sessions')")).scalar())
    except Exception:
        db.session.rollback()
        return False


def require_ready():
    if not ready():
        raise CafeError('Remote control needs the latest server update (migration 20261214_pc_remote_control).', 503)


def _emit(event, payload, room):
    try:
        from app.services.websocket_service import socketio
        socketio.emit(event, payload, room=room)
    except Exception:
        current_app.logger.exception('PC control emit failed event=%s room=%s', event, room)


def _json(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _text(value, name, limit, required=False):
    if value is None or value == '':
        if required:
            raise CafeError(f'{name} is required')
        return None
    if not isinstance(value, str):
        raise CafeError(f'{name} must be text')
    value = value.strip()
    if len(value) > limit:
        raise CafeError(f'{name} is too long (max {limit})')
    return value


def ice_servers():
    """STUN/TURN for the WebRTC handshake. On the cafe LAN no server is needed (direct host
    candidates); STUN/TURN only matter when the admin isn't on the same network."""
    servers = []
    stun = os.getenv('PC_RC_STUN_URLS', 'stun:stun.l.google.com:19302')
    if stun.strip():
        servers.append({'urls': [u.strip() for u in stun.split(',') if u.strip()]})
    turn = os.getenv('PC_RC_TURN_URLS', '')
    if turn.strip():
        servers.append({'urls': [u.strip() for u in turn.split(',') if u.strip()],
                        'username': os.getenv('PC_RC_TURN_USERNAME', ''),
                        'credential': os.getenv('PC_RC_TURN_CREDENTIAL', '')})
    return servers


def _pc(vendor_id, console_id):
    """(station name, active link id) of one PC of this cafe."""
    from app.services import pc_remote
    names = pc_remote._pcs(vendor_id)
    if console_id not in names:
        raise CafeError('That PC does not belong to this cafe', 404)
    return names[console_id], pc_remote._links(vendor_id).get(console_id)


def _supports(vendor_id, link_id, feature):
    """The PC's kiosk build lists remote_control / receive_file in its inventory capabilities."""
    from app.services import pc_remote
    inv = pc_remote._inventories(vendor_id).get(link_id)
    supported = pc_remote._supported((inv or {}).get('inventory'))
    return supported is not None and feature in supported


# ----------------------------------------------------------------- now playing

def _game(value):
    if not isinstance(value, dict):
        return None
    name = value.get('name')
    if not isinstance(name, str) or not name.strip():
        return None
    out = {'name': name.strip()[:120]}
    store = value.get('store')
    out['store'] = store if store in STORES else 'local'
    for key, limit in (('id', 200), ('exe', 120), ('image_url', 500)):
        item = value.get(key)
        if isinstance(item, (str, int)) and str(item).strip():
            out[key] = str(item).strip()[:limit]
    if 'image_url' in out and not out['image_url'].startswith('https://'):
        out.pop('image_url')
    return out


def save_activity(link, data):
    """Kiosk: what this PC is doing now. Sent on every change and every 60 s while playing."""
    if not isinstance(data, dict):
        raise CafeError('Supply a JSON object')
    state = data.get('state')
    if state not in ACTIVITY_STATES:
        raise CafeError(f'state must be one of: {", ".join(ACTIVITY_STATES)}')
    game = _game(data.get('game')) if state in ('playing', 'launching') else None
    fg = data.get('foreground') if isinstance(data.get('foreground'), dict) else {}
    foreground = {k: str(fg[k]).strip()[:120] for k in ('exe', 'title') if isinstance(fg.get(k), str) and fg[k].strip()} or None
    started = None
    if game and isinstance(data.get('started_at'), str):
        try:
            started = datetime.fromisoformat(data['started_at'].replace('Z', '+00:00')).replace(tzinfo=None)
        except ValueError:
            started = None
    if not ready():
        return {'ok': True, 'stored': False}
    now = utcnow()
    db.session.execute(text("""
        INSERT INTO kiosk_pc_activity (link_id, vendor_id, console_id, state, game, foreground, game_started_at, updated_at)
        VALUES (:l, :v, :c, :s, CAST(:g AS jsonb), CAST(:f AS jsonb), :gs, :now)
        ON CONFLICT (link_id) DO UPDATE SET vendor_id=EXCLUDED.vendor_id, console_id=EXCLUDED.console_id,
            state=EXCLUDED.state, game=EXCLUDED.game, foreground=EXCLUDED.foreground,
            game_started_at=CASE WHEN EXCLUDED.game IS NULL THEN NULL
                                 WHEN kiosk_pc_activity.game->>'name' = EXCLUDED.game->>'name'
                                      AND kiosk_pc_activity.game_started_at IS NOT NULL
                                 THEN kiosk_pc_activity.game_started_at
                                 ELSE COALESCE(EXCLUDED.game_started_at, EXCLUDED.updated_at) END,
            updated_at=EXCLUDED.updated_at"""),
        {'l': link.id, 'v': link.vendor_id, 'c': link.console_id, 's': state,
         'g': json.dumps(game) if game else None, 'f': json.dumps(foreground) if foreground else None,
         'gs': started or (now if game else None), 'now': now})
    db.session.commit()
    _log_game(link, game if state == 'playing' else None, now)
    try:
        from app.services import pc_remote
        pc_remote.touch(link)
    except Exception:
        db.session.rollback()
    _emit(DASHBOARD_ACTIVITY_EVENT, {'vendor_id': link.vendor_id, 'console_id': link.console_id,
                                     'now_playing': now_playing(link.vendor_id).get(link.console_id),
                                     'server_time': stamp(now)}, f'vendor_{link.vendor_id}')
    return {'ok': True, 'stored': True}


def _log_game(link, game, now):
    """Remember which games this PC played and when, so a bill can name them (playtime_report.stations).

    One row per stretch of a game, kept up to date by the 60 s reports. Needs 20270102_kiosk_game_plays.sql."""
    try:
        if not db.session.execute(text("SELECT to_regclass('kiosk_game_plays')")).scalar():
            return
        # The report that follows a game also closes it: it was open until now.
        open_game = db.session.execute(text("""
            UPDATE kiosk_game_plays SET last_seen_at=:now WHERE id = (
                SELECT id FROM kiosk_game_plays WHERE link_id=:l AND ended_at IS NULL AND last_seen_at >= :fresh
                ORDER BY id DESC LIMIT 1)
            RETURNING id, game_name, console_id"""),
            {'l': link.id, 'now': now, 'fresh': now - timedelta(seconds=ACTIVITY_FRESH_SECONDS)}).mappings().first()
        same = bool(open_game and game and open_game['game_name'] == game['name'] and open_game['console_id'] == link.console_id)
        if open_game and not same:
            db.session.execute(text('UPDATE kiosk_game_plays SET ended_at=:now WHERE id=:i'), {'now': now, 'i': open_game['id']})
        if game and not same:
            db.session.execute(text("""
                INSERT INTO kiosk_game_plays (vendor_id, console_id, link_id, game_name, started_at, last_seen_at)
                VALUES (:v, :c, :l, :g, :now, :now)"""),
                {'v': link.vendor_id, 'c': link.console_id, 'l': link.id, 'g': game['name'], 'now': now})
        db.session.commit()
    except Exception:
        # The PC's live status matters more than its history.
        db.session.rollback()


def _guess(inventory):
    """Best guess from an inventory's running programs, for kiosks without activity reports."""
    for program in (inventory or {}).get('running_programs') or []:
        if isinstance(program, str) and program.lower() in KNOWN_GAMES:
            store, game_id, name = KNOWN_GAMES[program.lower()]
            return {'store': store, 'id': game_id, 'name': name, 'exe': program}
    return None


def in_game(link_id, console_id):
    """The kiosk says a game is open or opening right now, or the gamer has the whole PC: games
    they start from the Windows desktop are not reported by the kiosk."""
    if not ready():
        return False
    if db.session.execute(text("""
        SELECT 1 FROM kiosk_pc_activity WHERE link_id=:l AND state IN ('launching','playing') AND updated_at >= :since"""),
            {'l': link_id, 'since': utcnow() - timedelta(seconds=ACTIVITY_FRESH_SECONDS)}).first():
        return True
    return console_id in whole_pcs([console_id])


def whole_pcs(console_ids):
    """Which of these PCs are handed over to a gamer now (app/services/pc_whole_session.py)."""
    if not console_ids or not db.session.execute(text("SELECT to_regclass('pc_whole_sessions')")).scalar():
        return set()
    return set(db.session.execute(text(
        "SELECT console_id FROM pc_whole_sessions WHERE console_id = ANY(:c) AND state='open'"),
        {'c': list(console_ids)}).scalars())


def now_playing(vendor_id):
    """console_id -> {state, game, since, foreground, source, updated_at} for this cafe's PCs."""
    out = {}
    now = utcnow()
    from app.services import pc_remote
    links = pc_remote._links(vendor_id)
    if ready():
        rows = db.session.execute(text('SELECT * FROM kiosk_pc_activity WHERE vendor_id=:v'), {'v': vendor_id}).mappings().all()
        for row in rows:
            if links.get(row['console_id']) != row['link_id']:
                continue
            if (now - row['updated_at']).total_seconds() > ACTIVITY_FRESH_SECONDS:
                continue
            out[row['console_id']] = {'state': row['state'], 'game': _json(row['game']),
                                      'since': stamp(row['game_started_at']), 'foreground': _json(row['foreground']),
                                      'source': 'kiosk', 'updated_at': stamp(row['updated_at'])}
    try:
        inventories = pc_remote._inventories(vendor_id)
    except Exception:
        db.session.rollback()
        inventories = {}
    for link_id, inv in inventories.items():
        console_id = inv['console_id']
        if console_id in out or links.get(console_id) != link_id:
            continue
        # Running programs are only as fresh as the inventory (30 min, or after each action).
        if (now - inv['reported_at']).total_seconds() > 35 * 60:
            continue
        game = _guess(inv['inventory'])
        if game:
            out[console_id] = {'state': 'playing', 'game': game, 'since': None, 'foreground': None,
                               'source': 'inventory', 'updated_at': stamp(inv['reported_at'])}
    return out


# ----------------------------------------------------------------- remote desktop sessions

def _session_public(row, names=None):
    return {'session_id': str(row['id']), 'console_id': row['console_id'],
            'console_name': (names or {}).get(row['console_id']), 'mode': row['mode'],
            'label': MODES.get(row['mode'], (row['mode'],))[0], 'status': row['status'],
            'requested_by': row['requested_by'], 'requested_by_id': row['requested_by_id'],
            'requested_role': row['requested_role'], 'forced': row['forced'],
            'unlock_pc': bool(row.get('unlock_pc')), 'keep_unlocked': bool(row.get('keep_unlocked')),
            'created_at': stamp(row['created_at']), 'accepted_at': stamp(row['accepted_at']),
            'ended_at': stamp(row['ended_at']), 'ended_by': row['ended_by'], 'end_reason': row['end_reason']}


def _expire(vendor_id=None, link_id=None):
    """Unanswered requests and sessions the dashboard stopped keeping alive end on their own."""
    now = utcnow()
    where, params = '', {'now': now, 'idle': now - timedelta(seconds=IDLE_SECONDS)}
    if vendor_id is not None:
        where += ' AND vendor_id=:v'; params['v'] = vendor_id
    if link_id is not None:
        where += ' AND link_id=:l'; params['l'] = link_id
    rows = db.session.execute(text(f"""
        UPDATE pc_remote_sessions SET
            status = CASE WHEN status='requested' THEN 'expired' ELSE 'ended' END,
            ended_at = :now,
            end_reason = CASE WHEN status='requested' THEN 'The PC did not answer' ELSE 'Connection lost' END
        WHERE ((status='requested' AND expires_at < :now) OR (status='active' AND last_seen_at < :idle)) {where}
        RETURNING *"""), params).mappings().all()
    for row in rows:
        _emit(KIOSK_END_EVENT, {'session_id': str(row['id']), 'console_id': row['console_id'],
                                'reason': row['end_reason'], 'server_time': stamp(now)}, f'kiosk_link_{row["link_id"]}')
        _emit(DASHBOARD_SESSION_EVENT, {'vendor_id': row['vendor_id'], 'session': _session_public(row)},
              f'vendor_{row["vendor_id"]}')
    return rows


def _kiosk_request(row, names=None):
    return {'session_id': str(row['id']), 'vendor_id': row['vendor_id'], 'console_id': row['console_id'],
            'mode': row['mode'], 'requested_by': row['requested_by'], 'requested_role': row['requested_role'],
            'forced': row['forced'], 'ice_servers': ice_servers(),
            # Full access: hide the lock screen and session QR, no owner PIN, whole desktop; relock at the end
            # unless keep_unlocked (then only the "Lock PC" action relocks it).
            'unlock_pc': bool(row.get('unlock_pc')), 'keep_unlocked': bool(row.get('keep_unlocked')),
            'banner': f'{row["requested_by"] or "Cafe staff"} is {"controlling" if row["mode"] == "control" else "viewing" if row["mode"] == "view" else "sending files to"} this PC',
            'expires_at': stamp(row['expires_at']), 'server_time': stamp(utcnow())}


def start_session(vendor_id, actor, role, data, can_control, can_unlock):
    require_ready()
    if not isinstance(data, dict):
        raise CafeError('Supply a JSON object')
    mode = data.get('mode', 'control')
    if mode not in MODES:
        raise CafeError('mode must be control, view or files')
    from app.services import pc_remote
    label, needs_control = MODES[mode]
    if needs_control and not can_control:
        raise CafeError(NO_CONTROL.format('send files to PCs' if mode == 'files' else 'control PCs'), 403)
    console_id = data.get('console_id')
    if type(console_id) is not int:
        raise CafeError('console_id must be a PC id')
    force = data.get('force', False)
    takeover = data.get('takeover', False)
    unlock = data.get('unlock_pc', False)
    keep = data.get('keep_unlocked', False)
    if any(type(v) is not bool for v in (force, takeover, unlock, keep)):
        raise CafeError('force, takeover, unlock_pc and keep_unlocked must be true or false')
    if (unlock or keep) and mode != 'control':
        raise CafeError('Full access is only for remote control')
    if keep and not unlock:
        raise CafeError('keep_unlocked needs unlock_pc')
    if unlock and not can_unlock:
        # Full access: the kiosk steps aside, with no lock screen, session QR or PIN.
        raise CafeError(pc_remote.NO_UNLOCK, 403)
    name, link_id = _pc(vendor_id, console_id)
    if link_id is None:
        raise CafeError(f'{name} is not linked to the kiosk app', 409)
    feature = 'receive_file' if mode == 'files' else 'remote_control'
    if not _supports(vendor_id, link_id, feature):
        raise CafeError(f'{name} needs the latest kiosk app for {label.lower()}.', 409)
    if mode == 'control' and not force and pc_remote._busy(vendor_id, console_id):
        raise CafeError(f'A gamer is playing on {name}. Take control anyway?', 409)
    _expire(link_id=link_id)
    open_rows = db.session.execute(text("""
        SELECT * FROM pc_remote_sessions WHERE link_id=:l AND status IN ('requested','active') AND mode <> 'view'
        FOR UPDATE"""), {'l': link_id}).mappings().all()
    now = utcnow()
    if mode != 'view' and open_rows:
        mine = [r for r in open_rows if r['requested_by_id'] == str((actor or {}).get('id'))]
        others = [r for r in open_rows if r not in mine]
        if others and not takeover:
            who = others[0]['requested_by'] or 'Someone'
            raise CafeError(f'{who} is already connected to {name}. Take over their session?', 409)
        for row in open_rows:
            _end_row(row, 'Replaced by a new session', actor)
    row = {'id': str(uuid.uuid4()), 'vendor_id': vendor_id, 'console_id': console_id, 'link_id': link_id,
           'mode': mode, 'status': 'requested', 'requested_by_id': str((actor or {}).get('id') or ''),
           'requested_by': (actor or {}).get('name'), 'requested_role': role, 'forced': bool(force),
           'unlock_pc': unlock, 'keep_unlocked': keep,
           'created_at': now, 'accepted_at': None, 'last_seen_at': now, 'ended_at': None, 'ended_by': None,
           'end_reason': None, 'expires_at': now + timedelta(seconds=ANSWER_SECONDS)}
    db.session.execute(text("""
        INSERT INTO pc_remote_sessions (id, vendor_id, console_id, link_id, mode, status, requested_by_id, requested_by,
            requested_role, forced, unlock_pc, keep_unlocked, created_at, last_seen_at, expires_at)
        VALUES (:id, :vendor_id, :console_id, :link_id, :mode, 'requested', :requested_by_id, :requested_by,
            :requested_role, :forced, :unlock_pc, :keep_unlocked, :created_at, :last_seen_at, :expires_at)"""), row)
    from app.services.cafe_wallet_service import audit
    audit(vendor_id, actor, 'pc.remote_session_started',
          {'session_id': row['id'], 'console_id': console_id, 'mode': mode, 'forced': bool(force), 'takeover': bool(takeover),
           'unlock_pc': unlock, 'keep_unlocked': keep})
    db.session.commit()
    names = {console_id: name}
    _emit(KIOSK_REQUEST_EVENT, _kiosk_request(row), f'kiosk_link_{link_id}')
    public = _session_public(row, names)
    _emit(DASHBOARD_SESSION_EVENT, {'vendor_id': vendor_id, 'session': public}, f'vendor_{vendor_id}')
    return dict(public, ice_servers=ice_servers(), answer_seconds=ANSWER_SECONDS, idle_seconds=IDLE_SECONDS)


def _end_row(row, reason, actor=None, notify_kiosk=True):
    now = utcnow()
    status = 'ended' if row['status'] == 'active' else ('refused' if reason.startswith('Refused') else 'ended')
    updated = db.session.execute(text("""
        UPDATE pc_remote_sessions SET status=:s, ended_at=:now, ended_by=:by, end_reason=:r
        WHERE id=:id AND status IN ('requested','active') RETURNING *"""),
        {'s': status, 'now': now, 'by': (actor or {}).get('name'), 'r': reason[:200], 'id': row['id']}).mappings().first()
    if not updated:
        return None
    db.session.execute(text("""
        UPDATE pc_file_transfers SET status='cancelled', finished_at=:now, message='Session ended'
        WHERE session_id=:id AND status IN ('pending','receiving')"""), {'now': now, 'id': row['id']})
    if notify_kiosk:
        _emit(KIOSK_END_EVENT, {'session_id': str(row['id']), 'console_id': row['console_id'], 'reason': reason,
                                'server_time': stamp(now)}, f'kiosk_link_{row["link_id"]}')
    _emit(DASHBOARD_SESSION_EVENT, {'vendor_id': row['vendor_id'], 'session': _session_public(updated)},
          f'vendor_{row["vendor_id"]}')
    return updated


def _own_session(vendor_id, session_id, actor, role, lock=True):
    try:
        uuid.UUID(str(session_id))
    except ValueError:
        raise CafeError('Remote session not found', 404)
    row = db.session.execute(text(f"""
        SELECT * FROM pc_remote_sessions WHERE id=:id AND vendor_id=:v {'FOR UPDATE' if lock else ''}"""),
        {'id': session_id, 'v': vendor_id}).mappings().first()
    if not row:
        raise CafeError('Remote session not found', 404)
    if row['requested_by_id'] != str((actor or {}).get('id')) and role != 'owner':
        raise CafeError('This remote session belongs to someone else', 403)
    return row


def dashboard_signal(vendor_id, actor, role, session_id, data):
    """Dashboard -> PC: offer, ICE candidate, keepalive (not relayed) or bye."""
    require_ready()
    if not isinstance(data, dict):
        raise CafeError('Supply a JSON object')
    kind = data.get('type')
    if kind not in ('offer', 'candidate', 'keepalive', 'bye'):
        raise CafeError('type must be offer, candidate, keepalive or bye')
    row = _own_session(vendor_id, session_id, actor, role)
    if row['status'] not in ('requested', 'active'):
        raise CafeError('This remote session has ended', 410)
    now = utcnow()
    db.session.execute(text('UPDATE pc_remote_sessions SET last_seen_at=:now WHERE id=:id'), {'now': now, 'id': row['id']})
    if kind == 'bye':
        _end_row(row, 'Closed by ' + ((actor or {}).get('name') or 'staff'), actor)
        db.session.commit()
        return {'ok': True, 'status': 'ended'}
    db.session.commit()
    if kind == 'keepalive':
        return {'ok': True, 'status': row['status']}
    payload = {'session_id': str(row['id']), 'console_id': row['console_id'], 'type': kind, 'server_time': stamp(now)}
    if kind == 'offer':
        sdp = data.get('sdp')
        if not isinstance(sdp, str) or not sdp.startswith('v=0') or len(sdp) > MAX_SDP:
            raise CafeError('sdp must be a WebRTC session description')
        payload['sdp'] = sdp
    else:
        candidate = data.get('candidate')
        if candidate is not None and (not isinstance(candidate, dict) or len(json.dumps(candidate)) > 4096):
            raise CafeError('candidate must be an ICE candidate object')
        payload['candidate'] = candidate
    _emit(KIOSK_SIGNAL_EVENT, payload, f'kiosk_link_{row["link_id"]}')
    return {'ok': True, 'status': row['status']}


def end_session(vendor_id, actor, role, session_id, data=None):
    require_ready()
    row = _own_session(vendor_id, session_id, actor, role)
    reason = _text((data or {}).get('reason'), 'reason', 120) or ('Closed by ' + ((actor or {}).get('name') or 'staff'))
    updated = _end_row(row, reason, actor)
    db.session.commit()
    return _session_public(updated or row)


def list_sessions(vendor_id, console_id=None, active=False, limit=50):
    require_ready()
    _expire(vendor_id=vendor_id)
    db.session.commit()
    from app.services import pc_remote
    names = pc_remote._pcs(vendor_id)
    where, params = 'vendor_id=:v', {'v': vendor_id, 'n': max(1, min(int(limit or 50), 200))}
    if console_id is not None:
        where += ' AND console_id=:c'; params['c'] = console_id
    if active:
        where += " AND status IN ('requested','active')"
    rows = db.session.execute(text(f'SELECT * FROM pc_remote_sessions WHERE {where} ORDER BY created_at DESC LIMIT :n'),
                              params).mappings().all()
    return {'items': [_session_public(r, names) for r in rows], 'server_time': stamp(utcnow())}


def kiosk_sessions(link):
    """Kiosk pull (socket missed): open session requests for this PC."""
    if not ready():
        return {'items': []}
    _expire(link_id=link.id)
    rows = db.session.execute(text("""
        SELECT * FROM pc_remote_sessions WHERE link_id=:l AND status IN ('requested','active') ORDER BY created_at"""),
        {'l': link.id}).mappings().all()
    db.session.commit()
    return {'items': [dict(_kiosk_request(r), status=r['status']) for r in rows], 'server_time': stamp(utcnow())}


def kiosk_signal(link, session_id, data):
    """PC -> dashboard: ready, answer, candidate, refused, bye or error."""
    if not ready():
        raise CafeError('Remote control is not enabled on the server yet', 503)
    if not isinstance(data, dict):
        raise CafeError('Supply a JSON object')
    kind = data.get('type')
    if kind not in ('ready', 'answer', 'candidate', 'refused', 'bye', 'error', 'info'):
        raise CafeError('type must be ready, answer, candidate, refused, bye, error or info')
    try:
        uuid.UUID(str(session_id))
    except ValueError:
        raise CafeError('Remote session not found', 404)
    row = db.session.execute(text('SELECT * FROM pc_remote_sessions WHERE id=:id AND link_id=:l FOR UPDATE'),
                             {'id': session_id, 'l': link.id}).mappings().first()
    if not row:
        raise CafeError('Remote session not found', 404)
    if row['status'] not in ('requested', 'active'):
        db.session.rollback()
        return {'ok': False, 'stop': True, 'status': row['status']}
    now = utcnow()
    message = _text(data.get('message'), 'message', 200)
    payload = {'vendor_id': row['vendor_id'], 'session_id': str(row['id']), 'console_id': row['console_id'],
               'type': kind, 'server_time': stamp(now)}
    if kind in ('refused', 'bye', 'error'):
        reason = message or {'refused': 'Refused by the PC', 'bye': 'Closed on the PC', 'error': 'The PC hit a problem'}[kind]
        if kind == 'refused' and not reason.startswith('Refused'):
            reason = 'Refused: ' + reason
        _end_row(row, reason, {'name': 'PC'}, notify_kiosk=False)
        db.session.commit()
        _emit(DASHBOARD_SIGNAL_EVENT, dict(payload, message=reason), f'vendor_{row["vendor_id"]}')
        return {'ok': True, 'status': 'ended'}
    if kind == 'answer':
        sdp = data.get('sdp')
        if not isinstance(sdp, str) or not sdp.startswith('v=0') or len(sdp) > MAX_SDP:
            raise CafeError('sdp must be a WebRTC session description')
        payload['sdp'] = sdp
        updated = db.session.execute(text("""
            UPDATE pc_remote_sessions SET status='active', accepted_at=COALESCE(accepted_at, :now), last_seen_at=:now
            WHERE id=:id RETURNING *"""), {'now': now, 'id': row['id']}).mappings().first()
        _emit(DASHBOARD_SESSION_EVENT, {'vendor_id': row['vendor_id'], 'session': _session_public(updated)},
              f'vendor_{row["vendor_id"]}')
    elif kind == 'candidate':
        candidate = data.get('candidate')
        if candidate is not None and (not isinstance(candidate, dict) or len(json.dumps(candidate)) > 4096):
            raise CafeError('candidate must be an ICE candidate object')
        payload['candidate'] = candidate
    elif kind == 'info':
        info = data.get('info')
        if not isinstance(info, dict) or len(json.dumps(info)) > 8192:
            raise CafeError('info must be an object')
        payload['info'] = info
    db.session.commit()
    _emit(DASHBOARD_SIGNAL_EVENT, payload, f'vendor_{row["vendor_id"]}')
    return {'ok': True, 'status': 'active' if kind == 'answer' else row['status']}


# ----------------------------------------------------------------- file transfers

def _transfer_public(row, names=None):
    return {'transfer_id': str(row['id']), 'session_id': str(row['session_id']), 'console_id': row['console_id'],
            'console_name': (names or {}).get(row['console_id']), 'name': row['name'], 'size_bytes': row['size_bytes'],
            'sha256': row['sha256'], 'dest': row['dest'], 'subfolder': row['subfolder'], 'status': row['status'],
            'bytes_done': row['bytes_done'], 'saved_path': row['saved_path'], 'message': row['message'],
            'requested_by': row['requested_by'], 'created_at': stamp(row['created_at']),
            'finished_at': stamp(row['finished_at'])}


def _safe_name(value, name='name', limit=200, required=True):
    value = _text(value, name, limit, required=required)
    if value is None:
        return None
    if not SAFE_NAME.match(value) or value in ('.', '..') or value.endswith(('.', ' ')) or RESERVED.match(value):
        raise CafeError(f'{name} can\'t contain \\ / : * ? " < > | or be a reserved Windows name')
    return value


def create_transfer(vendor_id, actor, role, data, can_control):
    """Registers one file before the dashboard sends it on the session's data channel."""
    require_ready()
    if not can_control:
        raise CafeError(NO_CONTROL.format('send files to PCs'), 403)
    if not isinstance(data, dict):
        raise CafeError('Supply a JSON object')
    row = _own_session(vendor_id, data.get('session_id'), actor, role)
    if row['status'] != 'active' or row['mode'] not in ('control', 'files'):
        raise CafeError('Connect to the PC first (remote control or send files)', 409)
    if not _supports(vendor_id, row['link_id'], 'receive_file'):
        raise CafeError('This PC needs the latest kiosk app to receive files', 409)
    name = _safe_name(data.get('name'))
    size = data.get('size_bytes')
    if type(size) is not int or size < 0 or size > MAX_FILE_BYTES:
        raise CafeError('size_bytes must be the file size (up to 200 GB)')
    sha = data.get('sha256')
    if sha is not None and (not isinstance(sha, str) or not SHA256.match(sha.lower())):
        raise CafeError('sha256 must be 64 hex characters')
    dest = data.get('dest', 'transfers')
    if dest not in DESTS:
        raise CafeError(f'dest must be one of: {", ".join(DESTS)}')
    sub = data.get('subfolder')
    if sub:
        parts = [p for p in re.split(r'[\\/]+', str(sub)) if p]
        if len(parts) > 4:
            raise CafeError('subfolder can be at most 4 folders deep')
        sub = '\\'.join(_safe_name(p, 'subfolder', 60) for p in parts)[:120] or None
    now = utcnow()
    item = {'id': str(uuid.uuid4()), 'session_id': str(row['id']), 'vendor_id': vendor_id,
            'console_id': row['console_id'], 'link_id': row['link_id'], 'name': name, 'size_bytes': size,
            'sha256': sha.lower() if sha else None, 'dest': dest, 'subfolder': sub, 'status': 'pending',
            'bytes_done': 0, 'saved_path': None, 'message': None, 'requested_by_id': str((actor or {}).get('id') or ''),
            'requested_by': (actor or {}).get('name'), 'created_at': now, 'finished_at': None}
    db.session.execute(text("""
        INSERT INTO pc_file_transfers (id, session_id, vendor_id, console_id, link_id, name, size_bytes, sha256, dest,
            subfolder, status, requested_by_id, requested_by, created_at)
        VALUES (:id, :session_id, :vendor_id, :console_id, :link_id, :name, :size_bytes, :sha256, :dest,
            :subfolder, 'pending', :requested_by_id, :requested_by, :created_at)"""), item)
    from app.services.cafe_wallet_service import audit
    audit(vendor_id, actor, 'pc.file_sent', {'transfer_id': item['id'], 'session_id': item['session_id'],
                                             'console_id': row['console_id'], 'name': name, 'size_bytes': size,
                                             'dest': dest, 'subfolder': sub})
    db.session.commit()
    public = _transfer_public(item)
    _emit(DASHBOARD_TRANSFER_EVENT, {'vendor_id': vendor_id, 'transfer': public}, f'vendor_{vendor_id}')
    return public


def list_transfers(vendor_id, console_id=None, session_id=None, limit=50):
    require_ready()
    from app.services import pc_remote
    names = pc_remote._pcs(vendor_id)
    where, params = 'vendor_id=:v', {'v': vendor_id, 'n': max(1, min(int(limit or 50), 200))}
    if console_id is not None:
        where += ' AND console_id=:c'; params['c'] = console_id
    if session_id:
        try:
            uuid.UUID(str(session_id))
        except ValueError:
            raise CafeError('Remote session not found', 404)
        where += ' AND session_id=:s'; params['s'] = session_id
    rows = db.session.execute(text(f'SELECT * FROM pc_file_transfers WHERE {where} ORDER BY created_at DESC LIMIT :n'),
                              params).mappings().all()
    return {'items': [_transfer_public(r, names) for r in rows]}


def kiosk_transfer(link, transfer_id):
    """Kiosk: the server's record of a file before accepting it (name, size, hash, where to save)."""
    require_ready()
    try:
        uuid.UUID(str(transfer_id))
    except ValueError:
        raise CafeError('Transfer not found', 404)
    row = db.session.execute(text("""
        SELECT t.*, s.status AS session_status FROM pc_file_transfers t JOIN pc_remote_sessions s ON s.id = t.session_id
        WHERE t.id=:id AND t.link_id=:l"""), {'id': transfer_id, 'l': link.id}).mappings().first()
    if not row:
        raise CafeError('Transfer not found', 404)
    out = _transfer_public(row)
    out['session_active'] = row['session_status'] == 'active'
    return out


def kiosk_transfer_status(link, transfer_id, data):
    require_ready()
    if not isinstance(data, dict):
        raise CafeError('Supply a JSON object')
    status = data.get('status')
    if status not in ('receiving', 'saved', 'failed', 'cancelled'):
        raise CafeError('status must be receiving, saved, failed or cancelled')
    try:
        uuid.UUID(str(transfer_id))
    except ValueError:
        raise CafeError('Transfer not found', 404)
    row = db.session.execute(text('SELECT * FROM pc_file_transfers WHERE id=:id AND link_id=:l FOR UPDATE'),
                             {'id': transfer_id, 'l': link.id}).mappings().first()
    if not row:
        raise CafeError('Transfer not found', 404)
    if row['status'] in ('saved', 'failed', 'cancelled'):
        db.session.rollback()
        return {'ok': row['status'] == status, 'status': row['status']}
    done = data.get('bytes_done', row['bytes_done'])
    if type(done) is not int or done < 0:
        raise CafeError('bytes_done must be a number of bytes')
    now = utcnow()
    final = status != 'receiving'
    updated = db.session.execute(text("""
        UPDATE pc_file_transfers SET status=:s, bytes_done=:b, saved_path=COALESCE(:p, saved_path), message=:m,
            finished_at=CASE WHEN :final THEN :now ELSE finished_at END
        WHERE id=:id RETURNING *"""),
        {'s': status, 'b': min(done, row['size_bytes']), 'p': _text(data.get('saved_path'), 'saved_path', 300),
         'm': _text(data.get('message'), 'message', 300), 'final': final, 'now': now, 'id': row['id']}).mappings().first()
    db.session.commit()
    _emit(DASHBOARD_TRANSFER_EVENT, {'vendor_id': row['vendor_id'], 'transfer': _transfer_public(updated)},
          f'vendor_{row["vendor_id"]}')
    return {'ok': True, 'status': status}


# ----------------------------------------------------------------- installs from other launchers

def launcher_catalog(store, query=None):
    """Game search for "Install game" on non-Steam launchers: {items, elsewhere}."""
    if store not in LAUNCHER_CATALOG:
        raise CafeError('Pick a launcher')
    from app.services import launcher_catalog as catalog
    return catalog.search(store, query)
