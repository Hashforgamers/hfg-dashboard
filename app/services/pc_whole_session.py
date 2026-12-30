"""Sessions where the gamer gets the whole PC (Windows desktop) instead of the kiosk.

Staff pick it when they start a session, or switch while it runs. Nothing about the session's
time, billing or end changes. This only sends the kiosk's existing ``unlock_pc`` / ``lock_pc``
commands (app/services/pc_remote.py) at the right moment:

* waiting  the session is not running on the PC yet
* open     the PC was handed over; "minutes left" messages are shown, because the kiosk's own
           timer is hidden meanwhile
* locking  the session ended or staff took the PC back. ``lock_pc`` is sent again, also after
           the PC was offline, until the PC confirms it
* done

``sweep()`` runs from the session worker every few seconds.
"""
from datetime import timedelta
import json
import uuid

from flask import current_app
from sqlalchemy import text

from app.extension.extensions import db
from app.services import pc_remote
from app.services.cafe_wallet_service import CafeError, audit

EVENT = 'pc.whole_session.updated'
# The kiosk needs a moment to put its session screen up before it can step aside.
SETTLE_SECONDS = 6
MAX_UNLOCK_ATTEMPTS = 5
WAIT_HOURS = 12
LOCK_DAYS = 7
WARN_MINUTES = (1, 5, 10)


def ready():
    """True once sql/20261225_pc_whole_sessions.sql ran (PostgreSQL only)."""
    from app.services import session_extensions
    try:
        return (pc_remote.ready() and session_extensions.ready()
                and bool(db.session.execute(text("SELECT to_regclass('pc_whole_sessions')")).scalar()))
    except Exception:
        db.session.rollback()
        return False


def require_ready():
    if not ready():
        raise CafeError('Whole PC sessions need the latest server update (migration 20261225_pc_whole_sessions).', 503)


def _public(row, names):
    return {'id': str(row['id']), 'console_id': row['console_id'], 'console_name': names.get(row['console_id']),
            'booking_ids': pc_remote._json(row['booking_ids']) or [], 'state': row['state'], 'note': row['note'],
            'requested_by': row['requested_by'], 'created_at': pc_remote.stamp(row['created_at']),
            'opened_at': pc_remote.stamp(row['opened_at'])}


def _online(vendor_id, link_id, now):
    seen = pc_remote._presence(vendor_id).get(link_id) if link_id else None
    return bool(seen and (now - seen).total_seconds() <= pc_remote.ONLINE_SECONDS)


def _problem(vendor_id, console_id, links, inventories, now):
    """Why this PC can't be handed over, or None."""
    link_id = links.get(console_id)
    if link_id is None:
        return 'Not linked to the kiosk app.'
    supported = pc_remote._supported((inventories.get(link_id) or {}).get('inventory')) or set()
    if not {'unlock_pc', 'lock_pc'} <= supported:
        return 'This PC needs the latest kiosk app to give the whole PC.'
    if not _online(vendor_id, link_id, now):
        return 'This PC is offline.'
    return None


def overview(vendor_id):
    """Live hand-overs, and which PCs can be handed over."""
    require_ready()
    now = pc_remote.utcnow()
    names, links, inventories = pc_remote._pcs(vendor_id), pc_remote._links(vendor_id), pc_remote._inventories(vendor_id)
    rows = db.session.execute(text(
        "SELECT * FROM pc_whole_sessions WHERE vendor_id=:v AND state <> 'done' ORDER BY created_at"),
        {'v': vendor_id}).mappings().all()
    return {'items': [_public(row, names) for row in rows],
            'pcs': [{'console_id': cid, 'console_name': names[cid],
                     'problem': _problem(vendor_id, cid, links, inventories, now)} for cid in sorted(names)]}


def _ids(value, name, required):
    if value is None and not required:
        return []
    if not isinstance(value, list) or len(value) > 50 or (required and not value) or any(type(v) is not int or v <= 0 for v in value):
        raise CafeError(f'{name} must be a list of ids')
    return list(dict.fromkeys(value))


def create(vendor_id, actor, role, data):
    """Give the whole PC for the given bookings, or for the session running now when none are given."""
    require_ready()
    if not isinstance(data, dict):
        raise CafeError('Supply a JSON object')
    console_ids = _ids(data.get('console_ids'), 'console_ids', True)
    booking_ids = _ids(data.get('booking_ids'), 'booking_ids', False)
    now = pc_remote.utcnow()
    names, links, inventories = pc_remote._pcs(vendor_id), pc_remote._links(vendor_id), pc_remote._inventories(vendor_id)
    if any(cid not in names for cid in console_ids):
        raise CafeError('That PC does not belong to this cafe', 404)
    created, skipped = [], []
    for console_id in console_ids:
        problem = _problem(vendor_id, console_id, links, inventories, now)
        runtime = None if problem else _runtime(vendor_id, console_id, booking_ids)
        if not problem and not booking_ids and not runtime:
            problem = 'No session is running on this PC.'
        if problem:
            skipped.append({'console_id': console_id, 'console_name': names[console_id], 'reason': problem})
            continue
        # Serializes two staff members choosing for the same PC.
        db.session.execute(text('SELECT id FROM consoles WHERE id=:c FOR UPDATE'), {'c': console_id})
        current = db.session.execute(text(
            "SELECT * FROM pc_whole_sessions WHERE console_id=:c AND state IN ('waiting','open') FOR UPDATE"),
            {'c': console_id}).mappings().first()
        if current:
            same = runtime.id == current['runtime_id'] if runtime and current['runtime_id'] else \
                bool(booking_ids) and set(booking_ids) == set(pc_remote._json(current['booking_ids']) or [])
            if same:
                created.append(current['id'])
                continue
            _set(current['id'], state='locking' if current['state'] == 'open' else 'done', ended_at=now,
                 finished_at=None if current['state'] == 'open' else now, note='Replaced by a newer session')
        row_id = str(uuid.uuid4())
        db.session.execute(text("""
            INSERT INTO pc_whole_sessions (id, vendor_id, console_id, booking_ids, runtime_id, state,
                requested_by_id, requested_by, requested_role, created_at, attached_at)
            VALUES (:id, :v, :c, CAST(:b AS jsonb), :r, 'waiting', :aid, :aname, :role, :now, :attached)"""),
            {'id': row_id, 'v': vendor_id, 'c': console_id, 'b': json.dumps(booking_ids),
             'r': runtime.id if runtime else None, 'aid': (actor or {}).get('id'), 'aname': (actor or {}).get('name'),
             'role': role, 'now': now,
             # Switching a session that already runs needs no settling time; a start does.
             'attached': None if booking_ids or not runtime else now - timedelta(seconds=SETTLE_SECONDS)})
        created.append(row_id)
    if not created:
        db.session.rollback()
        raise CafeError(f"{skipped[0]['console_name']}: {skipped[0]['reason']}", 409)
    audit(vendor_id, actor, 'pc.whole_session_requested',
          {'console_ids': [c for c in console_ids if c not in {s['console_id'] for s in skipped}], 'booking_ids': booking_ids})
    db.session.commit()
    for row_id in created:
        _advance(row_id)
    rows = db.session.execute(text('SELECT * FROM pc_whole_sessions WHERE id = ANY(CAST(:ids AS uuid[]))'),
                              {'ids': [str(i) for i in created]}).mappings().all()
    return {'items': [_public(row, names) for row in rows], 'skipped': skipped}


def end(vendor_id, actor, console_id):
    """Back to the kiosk while the session goes on."""
    require_ready()
    row = db.session.execute(text("""
        SELECT * FROM pc_whole_sessions WHERE vendor_id=:v AND console_id=:c AND state IN ('waiting','open') FOR UPDATE"""),
        {'v': vendor_id, 'c': console_id}).mappings().first()
    if not row:
        raise CafeError('This PC is already in the kiosk', 409)
    now = pc_remote.utcnow()
    waiting = row['state'] == 'waiting'
    _set(row['id'], state='done' if waiting else 'locking', ended_at=now, finished_at=now if waiting else None,
         note=f"Back to the kiosk by {(actor or {}).get('name')}"[:200])
    audit(vendor_id, actor, 'pc.whole_session_ended', {'console_id': console_id})
    db.session.commit()
    _advance(row['id'])
    row = db.session.execute(text('SELECT * FROM pc_whole_sessions WHERE id=:id'), {'id': row['id']}).mappings().first()
    return _public(row, pc_remote._pcs(vendor_id))


def follow_move(vendor_id, runtime_id, source, target):
    """The session goes to another PC (session_move): lock the old one, hand over the new one if it can be.
    The caller commits, then calls ``advance_console``."""
    if not ready():
        return
    row = db.session.execute(text(
        "SELECT * FROM pc_whole_sessions WHERE console_id=:c AND state IN ('waiting','open') FOR UPDATE"),
        {'c': source}).mappings().first()
    if not row:
        return
    now = pc_remote.utcnow()
    opened = row['state'] == 'open'
    db.session.execute(text("""UPDATE pc_remote_commands SET status='cancelled', finished_at=:now, message='The gamer moved to another PC'
        WHERE id=:id AND status IN ('queued','sent')"""), {'id': row['unlock_command_id'], 'now': now})
    _set(row['id'], state='locking' if opened else 'done', ended_at=now, finished_at=None if opened else now,
         note='The gamer moved to another PC')
    if _problem(vendor_id, target, pc_remote._links(vendor_id), pc_remote._inventories(vendor_id), now):
        return  # The session runs in the kiosk there.
    db.session.execute(text("""
        INSERT INTO pc_whole_sessions (id, vendor_id, console_id, booking_ids, runtime_id, state,
            requested_by_id, requested_by, requested_role, created_at, attached_at)
        SELECT :id, vendor_id, :c, booking_ids, :r, 'waiting', requested_by_id, requested_by, requested_role, :now, :now
        FROM pc_whole_sessions WHERE id=:old"""),
        {'id': str(uuid.uuid4()), 'c': target, 'r': runtime_id, 'now': now, 'old': row['id']})


def advance_console(vendor_id, console_ids):
    if not ready():
        return
    ids = db.session.execute(text(
        "SELECT id FROM pc_whole_sessions WHERE vendor_id=:v AND console_id=ANY(:c) AND state <> 'done'"),
        {'v': vendor_id, 'c': console_ids}).scalars().all()
    db.session.rollback()
    for row_id in ids:
        _advance(row_id)


# ----------------------------------------------------------------- worker

def sweep():
    """Moves every live hand-over on. Never raises; safe with several workers."""
    if not ready():
        db.session.rollback()
        return
    ids = db.session.execute(text("SELECT id FROM pc_whole_sessions WHERE state <> 'done' ORDER BY created_at")).scalars().all()
    db.session.rollback()
    for row_id in ids:
        _advance(row_id)


def _advance(row_id):
    try:
        row = db.session.execute(text(
            "SELECT * FROM pc_whole_sessions WHERE id=:id AND state <> 'done' FOR UPDATE SKIP LOCKED"),
            {'id': row_id}).mappings().first()
        if not row:
            db.session.rollback()
            return
        sent = []
        _step(row, pc_remote.utcnow(), sent)
        after = db.session.execute(text('SELECT * FROM pc_whole_sessions WHERE id=:id'), {'id': row_id}).mappings().first()
        db.session.commit()
        for command in sent:
            pc_remote.push(command)
        if after['state'] != row['state'] or after['note'] != row['note']:
            pc_remote._emit(EVENT, {'console_id': row['console_id'], 'state': after['state']}, f"vendor_{row['vendor_id']}")
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Whole PC session step failed id=%s', row_id)


def _set(row_id, **values):
    db.session.execute(text(f"UPDATE pc_whole_sessions SET {', '.join(f'{k}=:{k}' for k in values)} WHERE id=:id"),
                       dict(values, id=row_id))


def _runtime(vendor_id, console_id, booking_ids):
    """The session running on this PC now; with booking_ids only when it is one of those."""
    from app.models.session_extension import RuntimeSession
    row = RuntimeSession.query.filter_by(vendor_id=vendor_id, console_id=console_id, ended_at=None).first()
    if row and booking_ids and (row.source_kind != 'booking' or not set(booking_ids) & {int(b) for b in row.booking_ids or []}):
        return None
    return row


def _bookings_over(booking_ids, console_id):
    if not booking_ids:
        return True
    return not db.session.execute(text("""
        SELECT 1 FROM bookings WHERE id = ANY(:ids) AND status NOT IN ('cancelled','canceled','completed')
          AND NOT COALESCE(squad_details::jsonb->'released_console_ids','[]'::jsonb) @> to_jsonb(CAST(:c AS integer)) LIMIT 1"""),
        {'ids': booking_ids, 'c': console_id}).scalar()


def _command(command_id):
    return db.session.execute(text('SELECT id, status, message FROM pc_remote_commands WHERE id=:id'),
                              {'id': command_id}).mappings().first() if command_id else None


def _step(row, now, sent):
    from app.models.session_extension import RuntimeSession
    vendor_id, console_id = row['vendor_id'], row['console_id']
    link_id = pc_remote._links(vendor_id).get(console_id)
    online = _online(vendor_id, link_id, now)
    if link_id:
        pc_remote._expire(link_id=link_id)

    def send(action, params=None, ttl=5):
        command = pc_remote.queue(vendor_id, console_id, link_id, action, params or {}, ttl,
                                  {'id': row['requested_by_id'], 'name': row['requested_by']}, row['requested_role'])
        sent.append(command)
        return command['id']

    runtime = db.session.get(RuntimeSession, row['runtime_id'], populate_existing=True) if row['runtime_id'] else None
    state = row['state']
    # Today's kiosk ignores this; a later one can relock by itself when this session ends.
    params = {'for_session': str(row['id'])}

    if state == 'waiting':
        booking_ids = pc_remote._json(row['booking_ids']) or []
        runtime = runtime or _runtime(vendor_id, console_id, booking_ids)
        if not runtime:
            if _bookings_over(booking_ids, console_id) or now - row['created_at'] > timedelta(hours=WAIT_HOURS):
                _set(row['id'], state='done', finished_at=now, note='The session never ran on this PC')
            return
        if runtime.ended_at:
            _set(row['id'], state='done', finished_at=now)
            return
        if not row['attached_at']:
            _set(row['id'], runtime_id=runtime.id, attached_at=now)
            return
        # An earlier hand-over must be locked first, or its lock would end this one.
        locking = db.session.execute(text("SELECT 1 FROM pc_whole_sessions WHERE console_id=:c AND state='locking' LIMIT 1"),
                                     {'c': console_id}).scalar()
        if locking or not online or (now - row['attached_at']).total_seconds() < SETTLE_SECONDS:
            return
        _set(row['id'], state='open', opened_at=now, unlock_command_id=send('unlock_pc', params), attempts=1,
             warned_minutes=_minutes_left(runtime, now)[1])
        left = _minutes_left(runtime, now)[0]
        if left:
            send('show_message', {'text': f'You have the whole PC for {left} min. It locks when your time ends, so save your work.',
                                  'seconds': 20})
        return

    if state == 'open':
        unlock = _command(row['unlock_command_id'])
        status = unlock['status'] if unlock else 'failed'
        staff_locked = db.session.execute(text("""
            SELECT 1 FROM pc_remote_commands WHERE console_id=:c AND action='lock_pc' AND status='succeeded'
              AND created_at > :since LIMIT 1"""), {'c': console_id, 'since': row['opened_at']}).scalar()
        if staff_locked:
            _set(row['id'], state='done', ended_at=now, finished_at=now, note='Locked by cafe staff')
            return
        if runtime and not runtime.ended_at and status != 'cancelled':
            if status in ('failed', 'rejected', 'expired'):
                if status != 'rejected' and row['attempts'] < MAX_UNLOCK_ATTEMPTS:
                    if online:
                        _set(row['id'], unlock_command_id=send('unlock_pc', params), attempts=row['attempts'] + 1)
                elif not row['note']:
                    _set(row['id'], note=f"The PC could not be unlocked: {unlock['message'] or status}"[:200] if unlock else 'The PC could not be unlocked')
                return
            _warn(row, runtime, now, online, send)
            return
        # Session over (or the unlock was cancelled). A PC that never got the unlock must not run it later.
        db.session.execute(text("""UPDATE pc_remote_commands SET status='cancelled', finished_at=:now, message='The session ended'
            WHERE id=:id AND status IN ('queued','sent')"""), {'id': row['unlock_command_id'], 'now': now})
        _set(row['id'], state='locking', ended_at=now)
        state = 'locking'

    if state == 'locking':
        lock = _command(row['lock_command_id'])
        if lock and lock['status'] == 'succeeded':
            _set(row['id'], state='done', finished_at=now)
        elif lock and lock['status'] in pc_remote.OPEN:
            return
        elif online:
            _set(row['id'], lock_command_id=send('lock_pc'))
        elif now - (row['ended_at'] or now) > timedelta(days=LOCK_DAYS):
            _set(row['id'], state='done', finished_at=now, note='The PC stayed offline and never confirmed the lock')


def _minutes_left(runtime, now):
    """(minutes left, warning step it falls in). (None, None) when time adds itself or has run out."""
    seconds = (runtime.reserved_until - now).total_seconds()
    if runtime.rolling or seconds <= 0:
        return None, None
    minutes = max(1, round(seconds / 60))
    return minutes, next((m for m in WARN_MINUTES if seconds <= m * 60), None)


def _warn(row, runtime, now, online, send):
    left, step = _minutes_left(runtime, now)
    if left and step is None and row['warned_minutes'] is not None:
        _set(row['id'], warned_minutes=None)  # time was added
    elif online and step and (row['warned_minutes'] is None or step < row['warned_minutes']):
        _set(row['id'], warned_minutes=step)
        send('show_message', {'text': f'{left} min left. Save your work: this PC locks when your time ends.', 'seconds': 15}, ttl=1)
