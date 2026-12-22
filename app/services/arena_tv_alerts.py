"""HASH Arena TV health alerts for the cafe dashboard.

An alert is one incident on one TV, opened and closed by the backend:

* ``OFFLINE_DURING_SESSION``    no heartbeat while a paid session runs,
* ``INPUT_SWITCH_FAILED``       the TV reported it could not switch input,
* ``PERMISSION_MISSING``        the TV app lost a permission it needs,
* ``NOT_LOCKED_AFTER_SESSION``  the session ended and no lock was confirmed.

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
}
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
    return beat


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
        emits += _open(link, 'OFFLINE_DURING_SESSION', f'{runtime.id}:{seen}', f'Last seen {seen}' if seen else 'Never seen online', runtime.id)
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


def health(vendor_id):
    """Every paired TV with what is wrong right now, whether or not staff resolved the alert."""
    tv.require_ready()
    now = tv.utcnow()
    ids = db.session.execute(text("""SELECT id FROM console_link_sessions WHERE vendor_id=:v AND status='active'
        AND device_type='CONSOLE_TV' ORDER BY console_id"""), {'v': vendor_id}).scalars().all()
    failed = set()
    if arena_tv.ready():
        failed = set(db.session.execute(text("""SELECT link_id FROM console_tv_alerts WHERE vendor_id=:v AND status='OPEN'
            AND alert_type='INPUT_SWITCH_FAILED'"""), {'v': vendor_id}).scalars())
    devices = []
    for link in filter(None, map(tv.link_by_id, ids)):
        beat, issues = link.get('last_heartbeat') or {}, []
        online = tv.is_online(link, now)
        if not online:
            playing = tv.lifecycle(tv.active_runtime(link['id']), now) in ('ACTIVE', 'EXPIRING')
            issues.append(('OFFLINE_DURING_SESSION', TITLES['OFFLINE_DURING_SESSION']) if playing else ('OFFLINE', 'TV is offline'))
        if link['id'] in failed:
            issues.append(('INPUT_SWITCH_FAILED', TITLES['INPUT_SWITCH_FAILED']))
        missing = missing_permissions(beat)
        if missing:
            issues.append(('PERMISSION_MISSING', 'Missing permission: ' + ', '.join(missing)))
        if not_locked(link, now):
            issues.append(('NOT_LOCKED_AFTER_SESSION', TITLES['NOT_LOCKED_AFTER_SESSION']))
        app = tv.app_info(link) if tv.v2_ready() else {}
        if app.get('updateRequired'):
            issues.append(('UPDATE_REQUIRED', f"TV app {app['minVersion']} or newer is required"))
        devices.append({'deviceId': link['id'], 'station': tv.station_view(link), 'online': online,
                        'lastSeenAt': tv.iso(link['last_heartbeat_at']),
                        'appVersion': beat.get('appVersion') or (link.get('device_metadata') or {}).get('appVersion'),
                        'lastTvAction': beat.get('lastTvAction'),
                        'issues': [{'code': code, 'message': message} for code, message in issues]})
    db.session.rollback()
    return {'serverTime': tv.iso(now), 'devices': devices}
