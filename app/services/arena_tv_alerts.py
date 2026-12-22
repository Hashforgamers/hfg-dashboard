"""HASH Arena TV health alerts for the cafe dashboard.

An alert is one incident on one TV, opened and closed by the backend:

* ``OFFLINE_DURING_SESSION``    no heartbeat while a paid session runs,
* ``INPUT_SWITCH_FAILED``       the TV reported it could not switch input,
* ``PERMISSION_MISSING``        the TV app lost a permission it needs,
* ``NOT_LOCKED_AFTER_SESSION``  the session ended and no lock was confirmed,
* ``CONTROLLER_DISCONNECTED``   a controller the TV could see is gone (*),
* ``CONSOLE_NO_PICTURE``        a paid session runs but the console sends no picture (*),
* ``CONSOLE_ON_UNPAID``         the console stays on with no paid session (*).

(*) Need sql/20261224_ps_tv_fleet.sql; the cafe can turn each off in PS TV settings
(``alerts``). A TV only sees controllers connected to the TV itself by USB or
Bluetooth. One paired to the PlayStation is invisible to it.

Each closes by itself when the TV recovers, or when staff resolve it. Staff
resolving an incident that is still going on does not raise it again; a new
incident does. Offline and not-locked are found by the 5 s session worker
(``sweep``), the other two arrive with the TV's own reports.
"""
import time as clock
import uuid
from datetime import datetime

from flask import current_app
from sqlalchemy import text

from app.extension.extensions import db
from app.services import arena_tv, console_tv as tv
from app.services.kiosk_security import KioskError, positive_id

TITLES = {
    'OFFLINE_DURING_SESSION': 'TV went offline during a session',
    'INPUT_SWITCH_FAILED': 'TV could not switch input',
    'PERMISSION_MISSING': 'TV app is missing a permission',
    'NOT_LOCKED_AFTER_SESSION': 'Session ended but the TV is not locked',
    'CONTROLLER_DISCONNECTED': 'Controller unplugged or disconnected',
    'CONSOLE_NO_PICTURE': 'No picture from the console during a paid session',
    'CONSOLE_ON_UNPAID': 'Console is on with no paid session',
}
CONNECTIONS = ('USB', 'BLUETOOTH')
MAX_CONTROLLERS = 8
NO_PICTURE_SECONDS = 60  # a console waking up or changing resolution is not a fault
LOW_STORAGE_MB = 300
PERMISSIONS = {'canReturnToApp': 'Return to the Hash app', 'notificationsAllowed': 'Notifications'}
SWITCH_COMMANDS = ('UNLOCK', 'HDMI_TEST')
SWEEP_SECONDS = 10
_last_sweep = 0.0

ALERT_SELECT = '''SELECT a.*, c.console_number, c.model_number, c.console_type FROM console_tv_alerts a
    LEFT JOIN consoles c ON c.id=a.console_id'''


def heartbeat_fields(body):
    """New optional heartbeat fields -> what is stored in last_heartbeat."""
    beat = {}
    for flag in PERMISSIONS:
        if body.get(flag) is not None:
            if type(body[flag]) is not bool:
                raise KioskError('invalid_' + flag, 400)
            beat[flag] = body[flag]
    action = body.get('lastTvAction')
    if action is not None:
        if not isinstance(action, dict) or not isinstance(action.get('action'), str) or action.get('result') not in tv.RESULT_STATUSES:
            raise KioskError('invalid_lastTvAction', 400)
        at = action.get('at')
        try:
            if tv.aware(datetime.fromisoformat(at.replace('Z', '+00:00'))) is None:
                raise ValueError()
        except (AttributeError, TypeError, ValueError):
            raise KioskError('invalid_lastTvAction', 400)
        detail = action.get('detail')
        # Platform error texts can be long: shorten them rather than lose the heartbeat.
        beat['lastTvAction'] = {'action': action['action'][:40], 'result': action['result'], 'at': at[:40],
                                'detail': detail[:200] if isinstance(detail, str) else None}
    if body.get('controllers') is not None:
        beat['controllers'] = _controllers(body['controllers'])
    return beat


def _controllers(value):
    """Every controller connected to the TV right now; an empty list means none."""
    if not isinstance(value, list) or len(value) > MAX_CONTROLLERS:
        raise KioskError('invalid_controllers', 400)
    out = {}
    for item in value:
        if (not isinstance(item, dict) or not isinstance(item.get('id'), str) or not 1 <= len(item['id']) <= 64
                or item.get('connection') not in CONNECTIONS):
            raise KioskError('invalid_controllers', 400)
        name, battery = item.get('name'), item.get('batteryPercent')
        out[item['id']] = {'id': item['id'], 'connection': item['connection'],
                           'name': name.strip()[:40] if isinstance(name, str) and name.strip() else 'Controller',
                           'batteryPercent': battery if type(battery) is int and 0 <= battery <= 100 else None}
    return list(out.values())


def console_on(beat):
    """Best evidence the TV has: HDMI-CEC power first, else a picture on the HDMI input."""
    power = beat.get('consolePower')
    return power == 'ON' if power in ('ON', 'STANDBY', 'OFF') else beat.get('hdmiSignal') is True


def _playing(link, now=None):
    return tv.lifecycle(tv.active_runtime(link['id']), now) in ('ACTIVE', 'EXPIRING')


def track(link, beat):
    """Carry what spans several heartbeats into this one, before it is stored. Returns the
    controllers that came and went since the last one."""
    if not tv.fleet_ready():
        return []
    before, now = link.get('last_heartbeat') or {}, beat['receivedAt']
    playing = _playing(link)
    # After a gap nobody knows what the console did meanwhile, so the clocks start again.
    since = before if tv.is_online(link) else {}
    if playing and beat.get('hdmiSignal') is False:
        beat['noPictureSince'] = since.get('noPictureSince') or now
    if not playing and not tv.maintenance(link)['active'] and console_on(beat):
        beat['consoleOnSince'] = since.get('consoleOnSince') or now
    if 'controllers' not in beat:
        return []
    connected = {c['id'] for c in beat['controllers']}
    missing = [c for c in before.get('controllersMissing') or [] if c['id'] not in connected]
    if 'controllers' not in before:
        return []  # first report after pairing or a restart: a starting point, not a change
    known = {c['id'] for c in before['controllers']}
    gone = [c for c in before['controllers'] if c['id'] not in connected]
    # An idle Bluetooth controller switches itself off to save battery. Only a cable
    # pulled from an idle station is worth a look.
    beat['controllersMissing'] = missing + [c for c in gone if playing or c['connection'] == 'USB']
    changes = [(c, True) for c in beat['controllers'] if c['id'] not in known] + [(c, False) for c in gone]
    for controller, on in changes:
        tv.event(link, 'in', 'device.controller.' + ('connected' if on else 'disconnected'),
                 {'name': controller['name'], 'connection': controller['connection']})
    return changes


def publish_controllers(link, changes):
    """Front desk notice for each controller plugged in or out."""
    if not changes or not _cafe_alerts(link)['controller']:
        return
    from app.services.websocket_service import socketio
    for controller, on in changes:
        try:
            socketio.emit('tv.controller.changed', {
                'vendorId': link['vendor_id'], 'deviceId': link['id'], 'station': tv.station_view(link), 'connected': on,
                'name': controller['name'], 'connection': controller['connection'], 'serverTime': tv.iso(tv.utcnow())},
                room=f"vendor_{link['vendor_id']}")
        except Exception:
            current_app.logger.exception('Controller notice failed link=%s', link['id'])


def _cafe_alerts(link):
    from app.services import console_tv_settings
    return console_tv_settings.read(link['vendor_id'])['settings']['alerts']


def _older_than(since, seconds):
    return bool(since) and (tv.utcnow() - datetime.fromisoformat(since.replace('Z', '+00:00'))).total_seconds() >= seconds


def _on_console(link, beat):
    """Controllers, picture and power, from one heartbeat."""
    wanted, emits = _cafe_alerts(link), []
    runtime = tv.active_runtime(link['id'])
    runtime_id = runtime.id if runtime else None

    missing = beat.get('controllersMissing')
    if missing and wanted['controller']:
        before = {c['id'] for c in (link.get('last_heartbeat') or {}).get('controllersMissing') or []}
        if {c['id'] for c in missing} - before:
            emits += _close(link, 'CONTROLLER_DISCONNECTED')
            emits += _open(link, 'CONTROLLER_DISCONNECTED', beat['receivedAt'],
                           ', '.join(c['name'] for c in missing) + ('' if _playing(link) else ' (nobody is playing here)'), runtime_id)
    elif 'controllers' in beat:
        emits += _close(link, 'CONTROLLER_DISCONNECTED')

    since = beat.get('noPictureSince')
    if not since:
        emits += _close(link, 'CONSOLE_NO_PICTURE')
    elif wanted['console_no_picture'] and _older_than(since, NO_PICTURE_SECONDS):
        emits += _open(link, 'CONSOLE_NO_PICTURE', since, 'Check that the console is on and its HDMI cable is in', runtime_id)

    since, minutes = beat.get('consoleOnSince'), wanted['console_on_minutes']
    if not since:
        emits += _close(link, 'CONSOLE_ON_UNPAID')
    elif minutes and _older_than(since, minutes * 60):
        emits += _open(link, 'CONSOLE_ON_UNPAID', since, f'On for more than {minutes} min. Check nobody is playing unpaid, or put it in standby.')
    return emits


def missing_permissions(beat):
    return [label for flag, label in PERMISSIONS.items() if (beat or {}).get(flag) is False]


def is_switch(action):
    name = str(action or '').upper()
    return name in SWITCH_COMMANDS or 'HDMI' in name or 'INPUT' in name


def view(row):
    return {'id': str(row['id']), 'type': row['alert_type'], 'title': TITLES[row['alert_type']], 'detail': row['detail'],
            'status': row['status'], 'deviceId': row['link_id'], 'station': tv.station_view(row), 'sessionId': row['runtime_id'],
            'createdAt': tv.iso(row['created_at']), 'resolvedAt': tv.iso(row['resolved_at']),
            'resolvedBy': row['resolved_by'], 'autoResolved': row['status'] == 'RESOLVED' and row['resolved_by'] is None}


def _one(alert_id):
    return view(db.session.execute(text(ALERT_SELECT + ' WHERE a.id=:id'), {'id': alert_id}).mappings().one())


def _open(link, kind, key, detail=None, runtime_id=None):
    created = db.session.execute(text('''INSERT INTO console_tv_alerts
        (id, vendor_id, console_id, link_id, runtime_id, alert_type, detail, dedupe_key)
        VALUES (:id, :v, :c, :l, :r, :t, :d, :k) ON CONFLICT DO NOTHING RETURNING id'''),
        {'id': str(uuid.uuid4()), 'v': link['vendor_id'], 'c': link['console_id'], 'l': link['id'], 'r': runtime_id,
         't': kind, 'd': (detail or '')[:200] or None, 'k': f"{link['id']}:{kind}:{key}"[:200]}).scalar()
    if not created:
        return []
    tv.event(link, 'system', 'device.alert.created', {'alertId': str(created), 'type': kind})
    return [(link['vendor_id'], 'tv.alert.created', _one(created))]


def _close(link, kind):
    ids = db.session.execute(text('''UPDATE console_tv_alerts SET status='RESOLVED', resolved_at=CURRENT_TIMESTAMP
        WHERE link_id=:l AND alert_type=:t AND status='OPEN' RETURNING id'''), {'l': link['id'], 't': kind}).scalars().all()
    return [(link['vendor_id'], 'tv.alert.resolved', _one(i)) for i in ids]


def publish(emits):
    """After commit: tell this cafe's dashboards."""
    if not emits:
        return
    from app.services.websocket_service import socketio
    for vendor_id, name, alert in emits:
        try:
            socketio.emit(name, {'vendorId': vendor_id, 'serverTime': tv.iso(tv.utcnow()), 'alert': alert}, room=f'vendor_{vendor_id}')
        except Exception:
            current_app.logger.exception('Arena TV alert emit failed vendor=%s', vendor_id)


def guarded(fn, *args):
    """Alerts are bookkeeping: a failure must never lose a heartbeat or a command result."""
    try:
        if not arena_tv.ready():
            return []
        with db.session.begin_nested():
            return fn(*args)
    except Exception:
        current_app.logger.exception('Arena TV alert check failed')
        return []


def on_heartbeat(link, beat):
    """``link`` is the row before this heartbeat, so its last_heartbeat is the previous one."""
    before = link.get('last_heartbeat') or {}
    emits = _close(link, 'OFFLINE_DURING_SESSION')
    missing = missing_permissions(beat)
    if missing and missing != missing_permissions(before):
        emits += _close(link, 'PERMISSION_MISSING')
        emits += _open(link, 'PERMISSION_MISSING', beat['receivedAt'], ', '.join(missing))
    elif not missing and any(flag in beat for flag in PERMISSIONS):
        emits += _close(link, 'PERMISSION_MISSING')
    action = beat.get('lastTvAction')
    # The TV repeats its last action on every beat; only a new one counts.
    if action and is_switch(action['action']) and action != before.get('lastTvAction'):
        emits += _switch_result(link, action['result'], action['at'], action['detail'])
    if beat.get('lockScreenVisible') is True:
        emits += _close(link, 'NOT_LOCKED_AFTER_SESSION')
    if tv.fleet_ready():
        emits += _on_console(link, beat)
    return emits


def _switch_result(link, result, key, detail):
    if result == 'SUCCEEDED':
        return _close(link, 'INPUT_SWITCH_FAILED')
    if result == 'FAILED':
        runtime = tv.active_runtime(link['id'])
        return _open(link, 'INPUT_SWITCH_FAILED', key, detail, runtime.id if runtime else None)
    return []


def _on_command(link, command_id):
    row = db.session.execute(text('SELECT command_type, command_status, failure_reason FROM device_commands WHERE id=:id'),
                             {'id': command_id}).mappings().one()
    if row['command_type'] in SWITCH_COMMANDS:
        return _switch_result(link, row['command_status'], command_id, row['failure_reason'])
    if row['command_type'] == 'LOCK' and row['command_status'] == 'SUCCEEDED':
        return _close(link, 'NOT_LOCKED_AFTER_SESSION')
    return []


def after_result(link, result):
    """The TV's answer to a command is already committed; ``result`` is record_result's reply."""
    if result.get('received') or result.get('duplicate'):
        return
    emits = guarded(_on_command, link, result['commandId'])
    db.session.commit()
    publish(emits)


def not_locked(link, now=None):
    """The ended session's id when its lock is overdue, else None."""
    now = now or tv.utcnow()
    if tv.active_runtime(link['id']) or tv.maintenance(link, now)['active']:
        return None
    if tv.is_online(link, now) and (link.get('last_heartbeat') or {}).get('lockScreenVisible') is True:
        return None
    runtime = tv.current_runtime(link['id'], now)
    if runtime is None:
        return None
    lock = db.session.execute(text("""SELECT command_status, expires_at FROM device_commands WHERE link_id=:l
        AND command_type='LOCK' AND command_status <> 'SUPERSEDED' AND issued_at >= :ended ORDER BY issued_at DESC LIMIT 1"""),
        {'l': link['id'], 'ended': tv.aware(runtime.ended_at)}).mappings().first()
    if not lock or lock['command_status'] == 'SUCCEEDED':
        return None  # no lock yet: the session's own dispatcher sends it within seconds
    if lock['command_status'] == 'PENDING' and tv.aware(lock['expires_at']) > now:
        return None
    return runtime.id


def check(link, now=None):
    """Time-based incidents of one TV."""
    now = now or tv.utcnow()
    runtime = tv.active_runtime(link['id'])
    playing = tv.lifecycle(runtime, now) in ('ACTIVE', 'EXPIRING')
    emits = []
    if playing and not tv.is_online(link, now):
        seen = tv.iso(link['last_heartbeat_at'])
        others = [t for link_id, t in tv.last_seen_times(link['vendor_id']).items() if link_id != link['id']]
        emits += _open(link, 'OFFLINE_DURING_SESSION', f'{runtime.id}:{seen}', tv.offline_reason(link, others, now)['label'], runtime.id)
    else:
        emits += _close(link, 'OFFLINE_DURING_SESSION')
    ended = not_locked(link, now)
    if ended:
        emits += _open(link, 'NOT_LOCKED_AFTER_SESSION', ended, 'No confirmed lock from the TV', ended)
    elif playing:
        emits += _close(link, 'NOT_LOCKED_AFTER_SESSION')
    return emits


def sweep(force=False):
    global _last_sweep
    if not force and clock.monotonic() - _last_sweep < SWEEP_SECONDS:
        return
    _last_sweep = clock.monotonic()
    if not arena_tv.ready():
        db.session.rollback()
        return
    # Running, just ended, or already carrying an open alert: every other TV has nothing to check.
    ids = db.session.execute(text("""SELECT s.id FROM console_link_sessions s WHERE s.status='active' AND s.device_type='CONSOLE_TV'
        AND (EXISTS (SELECT 1 FROM kiosk_runtime_sessions r WHERE r.link_id=s.id AND (r.ended_at IS NULL
                OR r.ended_at > (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - make_interval(secs => :recent)))
             OR EXISTS (SELECT 1 FROM console_tv_alerts a WHERE a.link_id=s.id AND a.status='OPEN')) ORDER BY s.id"""),
        {'recent': tv.RECENT_SESSION_SECONDS}).scalars().all()
    for link_id in ids:
        link = tv.link_by_id(link_id)
        emits = guarded(check, link) if link else []
        db.session.commit()
        publish(emits)


# ---------------------------------------------------------------- dashboard

def list_alerts(vendor_id, status='open', limit=100):
    arena_tv.require_ready()
    if status not in ('open', 'resolved', 'all'):
        raise KioskError('invalid_status', 400)
    where = 'a.vendor_id=:v' + ('' if status == 'all' else ' AND a.status=:s')
    rows = db.session.execute(text(f'{ALERT_SELECT} WHERE {where} ORDER BY a.created_at DESC, a.id LIMIT :n'),
                              {'v': vendor_id, 's': status.upper(), 'n': limit}).mappings().all()
    return {'serverTime': tv.iso(tv.utcnow()), 'alerts': [view(r) for r in rows]}


def resolve(vendor_id, alert_id, actor):
    arena_tv.require_ready()
    row = db.session.execute(text('SELECT id, status FROM console_tv_alerts WHERE id=:id AND vendor_id=:v FOR UPDATE'),
                             {'id': alert_id, 'v': positive_id(vendor_id)}).mappings().first()
    if not row:
        raise KioskError('alert_not_found', 404)
    if row['status'] == 'OPEN':
        db.session.execute(text("""UPDATE console_tv_alerts SET status='RESOLVED', resolved_at=CURRENT_TIMESTAMP, resolved_by=:by
            WHERE id=:id"""), {'id': alert_id, 'by': actor['id']})
        tv.cafe_audit(vendor_id, actor, 'console_tv.alert_resolved', {'alertId': alert_id})
    alert = _one(alert_id)
    db.session.commit()
    if row['status'] == 'OPEN':
        publish([(vendor_id, 'tv.alert.resolved', alert)])
    return alert


def open_types(vendor_id):
    """{link id: alert types open right now}."""
    result = {}
    if arena_tv.ready():
        for row in db.session.execute(text("SELECT link_id, alert_type FROM console_tv_alerts WHERE vendor_id=:v AND status='OPEN'"),
                                      {'v': vendor_id}).mappings():
            result.setdefault(row['link_id'], set()).add(row['alert_type'])
    return result


def issues(link, open_alerts=(), now=None):
    """What is wrong with one TV right now, whether or not staff resolved the alert."""
    now = now or tv.utcnow()
    beat, found = link.get('last_heartbeat') or {}, []
    if not tv.is_online(link, now):
        found.append(('OFFLINE_DURING_SESSION', TITLES['OFFLINE_DURING_SESSION']) if _playing(link, now) else ('OFFLINE', 'TV is offline'))
    for kind in ('INPUT_SWITCH_FAILED', 'CONTROLLER_DISCONNECTED', 'CONSOLE_NO_PICTURE', 'CONSOLE_ON_UNPAID'):
        if kind in open_alerts:
            found.append((kind, TITLES[kind]))
    missing = missing_permissions(beat)
    if missing:
        found.append(('PERMISSION_MISSING', 'Missing permission: ' + ', '.join(missing)))
    if not_locked(link, now):
        found.append(('NOT_LOCKED_AFTER_SESSION', TITLES['NOT_LOCKED_AFTER_SESSION']))
    if beat.get('freeStorageMb') is not None and beat['freeStorageMb'] < LOW_STORAGE_MB:
        found.append(('LOW_STORAGE', f"Only {beat['freeStorageMb']} MB free on the TV, so app updates may fail"))
    app = tv.app_info(link) if tv.v2_ready() else {}
    if app.get('updateRequired'):
        found.append(('UPDATE_REQUIRED', f"TV app {app['minVersion']} or newer is required"))
    return [{'code': code, 'message': message} for code, message in found]


def health(vendor_id):
    """Every paired TV with what is wrong right now, whether or not staff resolved the alert."""
    tv.require_ready()
    now = tv.utcnow()
    ids = db.session.execute(text("""SELECT id FROM console_link_sessions WHERE vendor_id=:v AND status='active'
        AND device_type='CONSOLE_TV' ORDER BY console_id"""), {'v': vendor_id}).scalars().all()
    opened = open_types(vendor_id)
    devices = []
    for link in filter(None, map(tv.link_by_id, ids)):
        beat = link.get('last_heartbeat') or {}
        devices.append({'deviceId': link['id'], 'station': tv.station_view(link), 'online': tv.is_online(link, now),
                        'lastSeenAt': tv.iso(link['last_heartbeat_at']),
                        'appVersion': beat.get('appVersion') or (link.get('device_metadata') or {}).get('appVersion'),
                        'lastTvAction': beat.get('lastTvAction'),
                        'issues': issues(link, opened.get(link['id'], ()), now)})
    db.session.rollback()
    return {'serverTime': tv.iso(now), 'devices': devices}
