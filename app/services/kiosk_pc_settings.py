"""Per-cafe PC kiosk settings and PC health reports.

The cafe owner sets these in hash-dashboard (Settings > PC Kiosk); every PC kiosk
of the cafe reads them with its link token and is told to re-read them on the
socket. Nothing here changes how a session is started, timed, billed or ended:

* ``screensaver``   what an idle PC shows (attract screen) and after how long.
* ``launchers``     which client launchers (Steam, Epic, Riot, Battle.net, EA app,
                    ...) a gamer may open inside a session, and what the kiosk
                    cleans up when the session ends. ``paths`` says where a launcher's
                    program is, for PCs where the kiosk can't find it by itself.
* ``games``         game list caching, so a configured PC opens the launcher at once.
* ``switching``     the transition screen shown while a game starts or the gamer
                    switches games.
* ``troubleshoot``  whether the kiosk's troubleshoot panel is available.
* ``power``         whether an idle PC (no session, no input) may go to sleep, and
                    after how long. Off by default: PCs stay awake.
* ``staff_test``    how many minutes the kiosk's "Test the game screen" (gear > owner PIN)
                    runs before the PC locks again. Nothing is billed during it.
* ``session_end``   "auto end" or "ask staff". This is *not* stored here: it is the
                    existing ``session_extension_policies.end_hold_enabled`` /
                    ``end_hold_minutes`` (app/services/session_end_decision.py), read
                    and written through this API so there is one source of truth.

Storage is plain SQL on tables from sql/20261210_kiosk_pc_settings.sql. Until that
migration runs, ``ready()`` is False: the cafe API answers 503 and the kiosk API
answers with the defaults, so the code can deploy before or after the migration.
"""
from copy import deepcopy
from datetime import datetime
import json
import re

from flask import current_app
from sqlalchemy import text

from app.extension.extensions import db
from app.services.cafe_wallet_service import CafeError

SCHEMA_VERSION = 1
SETTINGS_EVENT = 'kiosk.settings.updated'
TROUBLESHOOT_EVENT = 'kiosk.troubleshoot.requested'
TROUBLESHOOT_ACTIONS = ('send_report', 'rescan_games', 'close_launchers', 'clear_game_cache')
REPORT_MAX_BYTES = 64 * 1024

# Order is the order the dashboard shows them in.
LAUNCHERS = (
    ('steam', 'Steam'),
    ('epic', 'Epic Games'),
    ('riot', 'Riot Client'),
    ('battlenet', 'Battle.net'),
    ('ea_app', 'EA app (EA Play)'),
    ('ubisoft', 'Ubisoft Connect'),
    ('xbox', 'Xbox app'),
    ('gog', 'GOG Galaxy'),
    ('rockstar', 'Rockstar Games Launcher'),
)
LAUNCHER_KEYS = tuple(k for k, _ in LAUNCHERS)
# How a kiosk finds each launcher (GET /api/kiosk/settings, launcher_catalog). When a launcher moves to
# another folder, or a new one comes out, add it here: every kiosk picks it up without an app update.
#   name     as in the kiosk's problem messages
#   exe      the only program its path may point to: the kiosk starts it on every PC
#   paths    where it is normally installed, tried in order
#   schemes  its link handlers in the registry, which hold its real path
# Xbox is not here, it is part of Windows.
LAUNCHER_PLACES = {
    'steam': {'name': 'Steam', 'exe': 'steam.exe', 'schemes': ['steam'],
              'paths': ['%PROGRAMFILES(X86)%\\Steam\\steam.exe']},
    'epic': {'name': 'Epic Games', 'exe': 'EpicGamesLauncher.exe', 'schemes': ['com.epicgames.launcher'],
             # The first one is Epic's rebuilt launcher (October 2026), installed per Windows user.
             'paths': ['%LOCALAPPDATA%\\Epic Games\\Launcher\\EpicGamesLauncher.exe',
                       '%PROGRAMFILES(X86)%\\Epic Games\\Launcher\\Portal\\Binaries\\Win64\\EpicGamesLauncher.exe',
                       '%PROGRAMFILES(X86)%\\Epic Games\\Launcher\\Portal\\Binaries\\Win32\\EpicGamesLauncher.exe',
                       '%PROGRAMFILES%\\Epic Games\\Launcher\\Portal\\Binaries\\Win64\\EpicGamesLauncher.exe',
                       '%PROGRAMFILES%\\Epic Games\\Launcher\\Portal\\Binaries\\Win32\\EpicGamesLauncher.exe']},
    'riot': {'name': 'Riot Client', 'exe': 'RiotClientServices.exe', 'schemes': ['riotclient'],
             'paths': ['C:\\Riot Games\\Riot Client\\RiotClientServices.exe']},
    'battlenet': {'name': 'Battle.net', 'exe': 'Battle.net.exe', 'schemes': ['battlenet'],
                  'paths': ['%PROGRAMFILES(X86)%\\Battle.net\\Battle.net.exe',
                            '%PROGRAMFILES%\\Battle.net\\Battle.net.exe']},
    'ea_app': {'name': 'EA app', 'exe': 'EADesktop.exe', 'schemes': ['link2ea', 'origin2'],
               'paths': ['%PROGRAMFILES%\\Electronic Arts\\EA Desktop\\EA Desktop\\EADesktop.exe']},
    'ubisoft': {'name': 'Ubisoft Connect', 'exe': 'UbisoftConnect.exe', 'schemes': ['uplay'],
                'paths': ['%PROGRAMFILES(X86)%\\Ubisoft\\Ubisoft Game Launcher\\UbisoftConnect.exe']},
    'gog': {'name': 'GOG Galaxy', 'exe': 'GalaxyClient.exe', 'schemes': ['goggalaxy'],
            'paths': ['%PROGRAMFILES(X86)%\\GOG Galaxy\\GalaxyClient.exe']},
    'rockstar': {'name': 'Rockstar Games', 'exe': 'Launcher.exe', 'schemes': ['rockstar'],
                 'paths': ['%PROGRAMFILES%\\Rockstar Games\\Launcher\\Launcher.exe']},
}
LAUNCHER_PATH_MAX = 260
CUSTOM_LAUNCHERS_MAX = 10
# A drive letter, or a variable the kiosk expands (the launcher can be installed per Windows user).
_LAUNCHER_PATH_START = re.compile(
    r'^(?:[A-Z]:|%(?:LOCALAPPDATA|APPDATA|PROGRAMDATA|PROGRAMFILES|PROGRAMFILES\(X86\)|USERPROFILE|SYSTEMDRIVE)%)\\',
    re.IGNORECASE)
SCREENSAVER_STYLES = ('cafe_brand', 'slideshow', 'clock')

DEFAULTS = {
    'screensaver': {
        'enabled': False,
        'idle_minutes': 5,
        'style': 'cafe_brand',
        'message': '',
        'show_booking_qr': True,
        'image_urls': [],
    },
    'launchers': {
        # Same launchers the kiosk already detects today, so nothing disappears
        # for a cafe that never opens this page.
        'allowed': ['steam', 'epic', 'riot'],
        'show_launcher_tiles': True,
        'close_on_session_end': True,
        'sign_out_on_session_end': False,
        'keep_running_between_sessions': True,
        # {launcher key: full path of its exe}. Missing key = the kiosk finds it by itself.
        'paths': {},
        # Launchers not in LAUNCHERS that the cafe added: [{key, name, path}]. Always allowed.
        'custom': [],
    },
    'games': {
        'cache_enabled': True,
        'rescan_hours': 24,
        'prewarm_launchers': True,
    },
    'switching': {
        'transition_screen': True,
        'launch_timeout_seconds': 90,
    },
    'troubleshoot': {
        'enabled': True,
        'require_owner_pin': True,
    },
    # Idle sleep (kiosk IdleSleepService). Off by default: a sleeping PC can't take a
    # session started from the dashboard, a remote command or a game download.
    'power': {
        'sleep_when_idle': False,
        'idle_sleep_minutes': 30,
    },
    # 15 is what the kiosk used before this setting existed.
    'staff_test': {
        'minutes': 15,
    },
}

STORED_SECTIONS = tuple(DEFAULTS)


# ----------------------------------------------------------------- helpers

def utcnow():
    return datetime.utcnow()


def stamp(value):
    return value.isoformat() + 'Z' if value else None


def ready():
    """True once sql/20261210_kiosk_pc_settings.sql ran (PostgreSQL only)."""
    try:
        if db.engine.dialect.name != 'postgresql':
            return False
        return bool(db.session.execute(text("SELECT to_regclass('cafe_kiosk_settings')")).scalar())
    except Exception:
        db.session.rollback()
        return False


def require_ready():
    if not ready():
        raise CafeError('PC kiosk settings need the latest server update (migration 20261210_kiosk_pc_settings).', 503)


def _bool(value, name):
    if type(value) is not bool:
        raise CafeError(f'{name} must be true or false')
    return value


def _int(value, name, low, high):
    if type(value) is not int or not low <= value <= high:
        raise CafeError(f'{name} must be a whole number from {low} to {high}')
    return value


def _text(value, name, limit):
    if not isinstance(value, str):
        raise CafeError(f'{name} must be text')
    value = value.strip()
    if len(value) > limit:
        raise CafeError(f'{name} can be at most {limit} characters')
    return value


def _url_list(value, name, limit=10):
    if not isinstance(value, list) or len(value) > limit:
        raise CafeError(f'{name} must be a list of at most {limit} links')
    out = []
    for item in value:
        item = _text(item, name, 500)
        if not item.startswith('https://'):
            raise CafeError(f'{name} must be https:// links')
        out.append(item)
    return out


def _exe_path(value, label, exe=None):
    """A full Windows path to ``exe`` (or to any .exe), or '' when empty."""
    # Windows "Copy as path" puts quotes around it.
    path = _text(value, f'{label} path', LAUNCHER_PATH_MAX + 4).strip('"').strip().replace('/', '\\')
    if not path:
        return ''
    if len(path) > LAUNCHER_PATH_MAX:
        raise CafeError(f'{label} path can be at most {LAUNCHER_PATH_MAX} characters')
    start = _LAUNCHER_PATH_START.match(path)
    rest = path[start.end():] if start else ''
    if not start or re.search(r'[<>:"|?*%\x00-\x1f]', rest) or '..' in rest.split('\\'):
        raise CafeError(f"{label} path must be a full path on the PC, like C:\\Folder\\{exe or 'Launcher.exe'}")
    file = path.rsplit('\\', 1)[-1].lower()
    if exe and file != exe.lower():
        raise CafeError(f'{label} path must end with {exe}')
    if not file.endswith('.exe') or file == '.exe':
        raise CafeError(f'{label} path must end with the launcher program (.exe)')
    return path


def _launcher_paths(value, name):
    """{key: exe path}; an empty path puts that launcher back to automatic."""
    if not isinstance(value, dict):
        raise CafeError(f'{name} must be an object')
    if set(value) - set(LAUNCHER_PLACES):
        raise CafeError(f'{name} can only have: {", ".join(LAUNCHER_PLACES)}')
    out = {key: _exe_path(value[key], place['name'], place['exe']) for key, place in LAUNCHER_PLACES.items() if key in value}
    return {key: path for key, path in out.items() if path}


def _custom_launchers(value, name):
    """Launchers the cafe added. The key is made here and stays with the launcher when it is renamed."""
    if not isinstance(value, list) or len(value) > CUSTOM_LAUNCHERS_MAX:
        raise CafeError(f'You can add at most {CUSTOM_LAUNCHERS_MAX} launchers')
    taken = {label.lower() for _, label in LAUNCHERS} | {p['name'].lower() for p in LAUNCHER_PLACES.values()}
    keys = {item.get('key') for item in value if isinstance(item, dict) and isinstance(item.get('key'), str)}
    out, used = [], set()
    for item in value:
        if not isinstance(item, dict) or set(item) - {'key', 'name', 'path'}:
            raise CafeError(f'{name} must list launchers with a name and a path')
        title = _text(item.get('name'), 'Launcher name', 40)
        if not title:
            raise CafeError('Give the launcher a name')
        if title.lower() in taken:
            raise CafeError(f'{title} is already in the list')
        taken.add(title.lower())
        path = _exe_path(item.get('path'), title)
        if not path:
            raise CafeError(f'Set the path of {title}')
        key = item.get('key')
        if key is None:
            base = 'custom_' + (re.sub(r'[^a-z0-9]+', '_', title.lower()).strip('_') or 'launcher')
            key, n = base, 2
            while key in keys:
                key, n = f'{base}_{n}', n + 1
            keys.add(key)
        elif not isinstance(key, str) or not re.fullmatch(r'custom_[a-z0-9_]{1,60}', key) or key in used:
            raise CafeError(f'{name} has an invalid key')
        used.add(key)
        out.append({'key': key, 'name': title, 'path': path})
    return out


# ----------------------------------------------------------------- validation

def merge(current, patch):
    """Validated copy of ``current`` with the sections/fields in ``patch`` applied.

    Unknown sections and fields are refused (typos would otherwise be silently
    dropped). Fields a client leaves out keep their stored values.
    """
    if not isinstance(patch, dict):
        raise CafeError('Supply a JSON object')
    result = deepcopy(current)
    for section, fields in patch.items():
        if section not in DEFAULTS:
            raise CafeError(f'Unknown kiosk setting: {section}')
        if not isinstance(fields, dict):
            raise CafeError(f'{section} must be an object')
        for name, value in fields.items():
            if name not in DEFAULTS[section]:
                raise CafeError(f'Unknown kiosk setting: {section}.{name}')
            result[section][name] = _check(section, name, value)
    return result


def _check(section, name, value):
    label = f'{section}.{name}'
    if section == 'screensaver':
        if name == 'idle_minutes':
            return _int(value, label, 1, 120)
        if name == 'style':
            if value not in SCREENSAVER_STYLES:
                raise CafeError(f'{label} must be one of {", ".join(SCREENSAVER_STYLES)}')
            return value
        if name == 'message':
            return _text(value, label, 140)
        if name == 'image_urls':
            return _url_list(value, label)
        return _bool(value, label)
    if section == 'launchers':
        if name == 'allowed':
            if not isinstance(value, list) or any(item not in LAUNCHER_KEYS for item in value):
                raise CafeError(f'{label} must list launchers from: {", ".join(LAUNCHER_KEYS)}')
            return [key for key in LAUNCHER_KEYS if key in value]
        if name == 'paths':
            return _launcher_paths(value, label)
        if name == 'custom':
            return _custom_launchers(value, label)
        return _bool(value, label)
    if section == 'games':
        if name == 'rescan_hours':
            return _int(value, label, 1, 168)
        return _bool(value, label)
    if section == 'power':
        if name == 'idle_sleep_minutes':
            return _int(value, label, 5, 240)
        return _bool(value, label)
    if section == 'staff_test':
        return _int(value, label, 5, 120)
    if section == 'switching':
        if name == 'launch_timeout_seconds':
            return _int(value, label, 15, 300)
        return _bool(value, label)
    return _bool(value, label)


def normalized(stored):
    """Defaults overlaid with whatever valid values are stored (older rows, newer fields)."""
    result = deepcopy(DEFAULTS)
    if not isinstance(stored, dict):
        return result
    for section in STORED_SECTIONS:
        fields = stored.get(section)
        if not isinstance(fields, dict):
            continue
        for name, value in fields.items():
            if name not in DEFAULTS[section]:
                continue
            try:
                result[section][name] = _check(section, name, value)
            except CafeError:
                current_app.logger.warning('Ignoring invalid stored kiosk setting %s.%s', section, name)
    return result


# ----------------------------------------------------------------- session end (existing policy)

def session_end(vendor_id):
    from app.services import session_extensions
    try:
        policy = session_extensions.settings(vendor_id)
    except Exception:
        db.session.rollback()
        policy = {'end_hold_enabled': False, 'end_hold_minutes': 10}
    return {'mode': 'staff_decision' if policy.get('end_hold_enabled') else 'auto_end',
            'hold_minutes': int(policy.get('end_hold_minutes') or 10),
            'alert_minutes_before': 5}


def save_session_end(vendor_id, data):
    """Writes the existing end-hold policy columns (owner only, like extension-policy)."""
    if not isinstance(data, dict):
        raise CafeError('session_end must be an object')
    unknown = set(data) - {'mode', 'hold_minutes'}
    if unknown:
        raise CafeError(f'Unknown kiosk setting: session_end.{sorted(unknown)[0]}')
    mode = data.get('mode')
    if mode is not None and mode not in ('auto_end', 'staff_decision'):
        raise CafeError('session_end.mode must be auto_end or staff_decision')
    minutes = data.get('hold_minutes')
    if minutes is not None:
        _int(minutes, 'session_end.hold_minutes', 2, 30)
    from app.models.session_extension import SessionExtensionPolicy
    row = db.session.get(SessionExtensionPolicy, vendor_id)
    if not row:
        row = SessionExtensionPolicy(vendor_id=vendor_id, credit_mode='automatic', kiosk_auto_extend=False,
                                     end_hold_enabled=False, end_hold_minutes=10)
        db.session.add(row)
    if mode is not None:
        row.end_hold_enabled = mode == 'staff_decision'
    if minutes is not None:
        row.end_hold_minutes = minutes
    row.updated_at = utcnow()


# ----------------------------------------------------------------- read / write

def _row(vendor_id, lock=False):
    sql = 'SELECT settings, version, updated_by, updated_at FROM cafe_kiosk_settings WHERE vendor_id=:v'
    if lock:
        sql += ' FOR UPDATE'
    return db.session.execute(text(sql), {'v': vendor_id}).mappings().first()


def _stored(row):
    value = row['settings'] if row else None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    return value


def current_version(vendor_id):
    """Settings version only (cheap; sent on every kiosk heartbeat). 0 = defaults."""
    if not ready():
        return 0
    value = db.session.execute(text('SELECT version FROM cafe_kiosk_settings WHERE vendor_id=:v'),
                               {'v': vendor_id}).scalar()
    return int(value or 0)


def read(vendor_id, include_meta=True):
    """Effective settings for a cafe. Works (defaults) before the migration."""
    row = _row(vendor_id) if ready() else None
    result = {'schema_version': SCHEMA_VERSION, 'vendor_id': vendor_id,
              'version': int(row['version']) if row else 0,
              'settings': dict(normalized(_stored(row)), session_end=session_end(vendor_id))}
    if include_meta:
        result.update(updated_by=row['updated_by'] if row else None,
                      updated_at=stamp(row['updated_at']) if row else None,
                      launcher_catalog=[{'key': k, 'label': label, 'exe': LAUNCHER_PLACES.get(k, {}).get('exe')}
                                        for k, label in LAUNCHERS],
                      screensaver_styles=list(SCREENSAVER_STYLES),
                      ready=ready())
    return result


def write(vendor_id, data, actor, is_owner):
    """Applies a partial update; bumps the version and tells every PC of the cafe."""
    require_ready()
    if not isinstance(data, dict):
        raise CafeError('Supply a JSON object')
    patch = data.get('settings', data)
    if not isinstance(patch, dict):
        raise CafeError('settings must be an object')
    patch = dict(patch)
    end = patch.pop('session_end', None)
    if end is not None and not is_owner:
        raise CafeError('Only the owner can change how sessions end', 403)
    expected = data.get('version')
    if expected is not None and type(expected) is not int:
        raise CafeError('version must be a whole number')

    db.session.execute(text('SELECT pg_advisory_xact_lock(:k)'), {'k': 7_301_000_000 + int(vendor_id)})
    row = _row(vendor_id, lock=True)
    version = int(row['version']) if row else 0
    if expected is not None and expected != version:
        raise CafeError('Someone else changed these settings. Reload and try again.', 409)
    current = normalized(_stored(row))
    merged = merge(current, patch)
    # Any program can be added this way, and it starts on every PC of the cafe.
    if merged['launchers']['custom'] != current['launchers']['custom'] and not is_owner:
        raise CafeError('Only the owner can add or change your own launchers', 403)
    if end is not None:
        save_session_end(vendor_id, end)
    changed = merged != current or end is not None
    if changed:
        version += 1
        db.session.execute(text("""
            INSERT INTO cafe_kiosk_settings (vendor_id, settings, version, updated_by, updated_at)
            VALUES (:v, CAST(:s AS jsonb), :ver, :by, :at)
            ON CONFLICT (vendor_id) DO UPDATE SET settings = EXCLUDED.settings, version = EXCLUDED.version,
                updated_by = EXCLUDED.updated_by, updated_at = EXCLUDED.updated_at"""),
            {'v': vendor_id, 's': json.dumps(merged), 'ver': version, 'by': (actor or {}).get('name'), 'at': utcnow()})
        from app.services.cafe_wallet_service import audit
        audit(vendor_id, actor, 'kiosk.settings_changed', {'version': version, 'changes': data.get('settings', data)})
    db.session.commit()
    if changed:
        notify_pcs(vendor_id, version)
    return read(vendor_id)


# ----------------------------------------------------------------- sockets

def _active_links(vendor_id, console_id=None):
    sql = "SELECT id, console_id FROM console_link_sessions WHERE vendor_id=:v AND status='active'"
    params = {'v': vendor_id}
    if console_id is not None:
        sql += ' AND console_id=:c'
        params['c'] = console_id
    return db.session.execute(text(sql), params).mappings().all()


def notify_pcs(vendor_id, version):
    """``kiosk.settings.updated`` to every PC kiosk of the cafe (room kiosk_link_<id>) and the dashboard.

    PC kiosks that do not know the event ignore it. Console Lock TVs are in their
    own ``device_<id>`` rooms and never receive it.
    """
    try:
        from app.services.websocket_service import socketio
        payload = {'vendor_id': vendor_id, 'version': version, 'schema_version': SCHEMA_VERSION,
                   'server_time': stamp(utcnow())}
        for link in _active_links(vendor_id):
            socketio.emit(SETTINGS_EVENT, payload, room=f"kiosk_link_{link['id']}")
        socketio.emit(SETTINGS_EVENT, payload, room=f'vendor_{vendor_id}')
    except Exception:
        current_app.logger.exception('Kiosk settings notify failed vendor=%s', vendor_id)


def request_troubleshoot(vendor_id, console_id, action, actor):
    """Asks one PC (or all PCs of the cafe when console_id is None) to run a troubleshoot action."""
    require_ready()
    if action not in TROUBLESHOOT_ACTIONS:
        raise CafeError(f'action must be one of {", ".join(TROUBLESHOOT_ACTIONS)}')
    links = _active_links(vendor_id, console_id)
    if not links:
        raise CafeError('That PC is not linked to the kiosk app right now', 404)
    import uuid
    request_id = str(uuid.uuid4())
    from app.services.cafe_wallet_service import audit
    audit(vendor_id, actor, 'kiosk.troubleshoot_requested',
          {'console_id': console_id, 'action': action, 'request_id': request_id})
    db.session.commit()
    sent = 0
    try:
        from app.services.websocket_service import socketio
        for link in links:
            socketio.emit(TROUBLESHOOT_EVENT, {'vendor_id': vendor_id, 'console_id': link['console_id'],
                                               'action': action, 'request_id': request_id,
                                               'requested_by': (actor or {}).get('name'),
                                               'server_time': stamp(utcnow())},
                          room=f"kiosk_link_{link['id']}")
            sent += 1
    except Exception:
        current_app.logger.exception('Kiosk troubleshoot emit failed vendor=%s', vendor_id)
    return {'request_id': request_id, 'action': action, 'sent_to': sent}


# ----------------------------------------------------------------- PC health reports

def save_report(link, data):
    """Stores the latest troubleshoot/health report a PC sent. Returns the settings version."""
    if not isinstance(data, dict):
        raise CafeError('Supply a JSON object')
    raw = json.dumps(data, default=str)
    if len(raw.encode()) > REPORT_MAX_BYTES:
        raise CafeError('Report is too large', 413)
    if not ready():
        return {'stored': False, 'settings_version': 0}
    app_version = data.get('app_version')
    app_version = str(app_version)[:40] if app_version is not None else None
    db.session.execute(text("""
        INSERT INTO kiosk_pc_reports (link_id, vendor_id, console_id, app_version, report, request_id, reported_at)
        VALUES (:l, :v, :c, :av, CAST(:r AS jsonb), :rid, :at)
        ON CONFLICT (link_id) DO UPDATE SET vendor_id = EXCLUDED.vendor_id, console_id = EXCLUDED.console_id,
            app_version = EXCLUDED.app_version, report = EXCLUDED.report, request_id = EXCLUDED.request_id,
            reported_at = EXCLUDED.reported_at"""),
        {'l': link.id, 'v': link.vendor_id, 'c': link.console_id, 'av': app_version, 'r': raw,
         'rid': str(data.get('request_id'))[:64] if data.get('request_id') else None, 'at': utcnow()})
    row = _row(link.vendor_id)
    db.session.commit()
    try:
        # A report answering a dashboard action (older kiosks echo its id as request_id).
        from app.services import pc_remote
        pc_remote.close_from_report(link, data.get('request_id'))
    except ImportError:
        pass
    try:
        from app.services.websocket_service import socketio
        socketio.emit('kiosk.report.updated', {'vendor_id': link.vendor_id, 'console_id': link.console_id,
                                               'request_id': data.get('request_id'), 'server_time': stamp(utcnow())},
                      room=f'vendor_{link.vendor_id}')
    except Exception:
        current_app.logger.exception('Kiosk report notify failed vendor=%s', link.vendor_id)
    return {'stored': True, 'settings_version': int(row['version']) if row else 0}


def leftover_console_ids(vendor_id):
    """PCs whose delete stopped halfway (before 2026-12-21): they lost their console type, so Gaming
    Stations hides them, but the row and its kiosk licence stayed. Same rule as getConsoles."""
    savepoint = db.session.begin_nested()
    try:
        rows = db.session.execute(text("""
            SELECT c.id FROM consoles c WHERE c.vendor_id=:v AND NOT EXISTS (
                SELECT 1 FROM available_game_console agc JOIN available_games ag ON ag.id = agc.available_game_id
                WHERE ag.vendor_id=:v AND agc.console_id = c.id)"""), {'v': vendor_id}).all()
        savepoint.commit()
        return {row[0] for row in rows}
    except Exception:
        savepoint.rollback()
        return set()


def _console_names(vendor_id, leftovers=False):
    """{console_id: name} of the cafe's PCs, or with leftovers=True only of its half-deleted ones."""
    from app.models.console import Console
    # Same station name the dashboard and the PC's QR show (consoles.model_number), else "PC <number>".
    saved = {}
    try:
        saved = {r[0]: str(r[1] or '').strip() for r in db.session.execute(
            text('SELECT id, model_number FROM consoles WHERE vendor_id=:v'), {'v': vendor_id}).all()}
    except Exception:
        db.session.rollback()
    hidden = leftover_console_ids(vendor_id)
    names = {}
    for console in Console.query.filter_by(vendor_id=vendor_id).all():
        kind = (getattr(console, 'console_type', None) or 'pc').lower()
        if kind != 'pc' or (console.id in hidden) != leftovers:
            continue
        names[console.id] = saved.get(console.id) or f"PC {getattr(console, 'console_number', None) or console.id}"
    return names


def open_problems(report):
    """The report's problems, without launcher warnings its own launcher list no longer backs.

    Kiosks up to 1.2.33 never take a problem back until the app restarts, so "Epic Games is
    allowed but not installed" stayed after the launcher was found or was no longer allowed."""
    report = report or {}
    problems = [p for p in (report.get('problems') or []) if isinstance(p, dict)]
    launchers = report.get('launchers')
    if not isinstance(launchers, list):
        return problems
    known = {place['name'] for place in LAUNCHER_PLACES.values()}
    missing = {LAUNCHER_PLACES.get(l.get('key'), {}).get('name') for l in launchers
               if isinstance(l, dict) and l.get('installed') is False}

    out = []
    for problem in problems:
        name, not_found, _ = str(problem.get('message') or '').partition(' is allowed but not installed')
        if problem.get('code') == 'launcher_not_installed' and not_found and name in known:
            if name not in missing:
                continue
            # The kiosk only knows it didn't find it: the launcher may well be installed elsewhere.
            problem = dict(problem, message=f"{name} is allowed, but the kiosk can't find it")
        out.append(problem)
    return out


def summary(report):
    """The few fields the dashboard shows per PC; the full report stays available."""
    report = report or {}
    games = report.get('games') or {}
    launchers = report.get('launchers') or []
    problems = open_problems(report)[:20]
    return {
        'kiosk_state': report.get('kiosk_state'),
        'settings_version': report.get('settings_version'),
        'games_cached': games.get('cached_count'),
        'games_cache_built_at': games.get('cache_built_at'),
        'last_launch_ms': games.get('last_launch_ms'),
        'launchers': [{'key': l.get('key'), 'installed': l.get('installed'), 'running': l.get('running'),
                       'signed_in': l.get('signed_in'), 'path': l.get('path'), 'found_by': l.get('found_by')} for l in launchers if isinstance(l, dict)][:20],
        # The kiosk uses launchers.paths (newer kiosks only; older ones ignore the setting).
        'launcher_paths': bool(report.get('launcher_paths')),
        'problems': problems,
    }


def reports(vendor_id):
    require_ready()
    names = _console_names(vendor_id)
    linked = {row['console_id']: row['id'] for row in _active_links(vendor_id)}
    rows = db.session.execute(text("""
        SELECT DISTINCT ON (console_id) console_id, link_id, app_version, report, request_id, reported_at
        FROM kiosk_pc_reports WHERE vendor_id=:v ORDER BY console_id, reported_at DESC"""), {'v': vendor_id}).mappings().all()
    by_console = {row['console_id']: row for row in rows}
    version = current_version(vendor_id)
    items = []
    for console_id in sorted(set(names) | set(linked) | set(by_console)):
        row = by_console.get(console_id)
        report = row['report'] if row else None
        if isinstance(report, str):
            try:
                report = json.loads(report)
            except ValueError:
                report = None
        items.append({'console_id': console_id, 'console_name': names.get(console_id) or f'PC {console_id}',
                      'linked': console_id in linked, 'app_version': row['app_version'] if row else None,
                      'reported_at': stamp(row['reported_at']) if row else None,
                      'request_id': row['request_id'] if row else None,
                      'summary': summary(report) if row else None, 'report': report})
    return {'items': items, 'settings_version': version, 'server_time': stamp(utcnow())}


def launcher_catalog():
    """Where the kiosk looks for each launcher (LAUNCHER_PLACES as a list)."""
    return [dict(place, key=key) for key, place in LAUNCHER_PLACES.items()]
