"""Moving a gamer who is playing to another PC of the same type.

The same session goes on: its start, end, price, unpaid bill, extra time and food stay as they
are. Only the PC changes, in one commit:

* bookings.squad_details and VENDOR_n_DASHBOARD name the new PC (a squad moves one PC at a time)
* the kiosk runtime (and a gamer's own QR session) is handed to the new PC's kiosk link
* the old PC is free again

The new PC gets the usual ``unlock_request`` (a QR session: its next lock-screen poll). The old
PC's kiosk only stops when it is told that *its* runtime ended, so it gets that same runtime as an
ended snapshot, now by ``session.updated`` and later on its heartbeat (``ended_for_old_pc``) if
it was offline. Neither needs a kiosk update.
"""
from datetime import datetime, timedelta, timezone
import json

from flask import current_app
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.extension.extensions import db
from app.services.cafe_wallet_service import CafeError, audit

# Which links a runtime was moved away from: kiosk_runtime_mutations(key = 'moved-from:<link id>').
MOVED = 'moved-from:'
# How long an old PC that was off still learns that its session went elsewhere.
REMEMBER = timedelta(hours=24)


def ready():
    from app.services import session_extensions
    return db.engine.dialect.name == 'postgresql' and session_extensions.ready()


def _require_ready():
    if not ready():
        raise CafeError('Moving a session needs the latest server update.', 503)


# ----------------------------------------------------------------- what runs on a PC

def _session(vendor_id, console_id):
    """{'runtime', 'qr', 'bookings', 'end' (naive UTC), 'game_ids'} running on this PC, or None."""
    from app.models.cafe_wallet import CafePlaySession
    from app.models.session_extension import RuntimeSession
    from app.services.kiosk_runtime import assigned_consoles, utc_window
    runtime = RuntimeSession.query.filter_by(vendor_id=vendor_id, console_id=console_id, ended_at=None).first()
    qr = CafePlaySession.query.filter_by(vendor_id=vendor_id, console_id=console_id, state='active').first()
    rows = db.session.execute(text(f"""
        SELECT d.*, b.squad_details, b.game_id AS booked_game_id
        FROM VENDOR_{int(vendor_id)}_DASHBOARD d JOIN bookings b ON b.id=d.book_id
        WHERE d.book_status='current' AND b.status NOT IN ('cancelled','canceled','completed')
        ORDER BY d.date, d.start_time, d.book_id""")).mappings().all()
    bookings = [row for row in rows if console_id in assigned_consoles(row)]
    if not (runtime or qr or bookings):
        return None
    if runtime:
        end = runtime.reserved_until
    elif bookings:
        end = max(utc_window(r['date'], r['start_time'], r['end_time'])[1] for r in bookings)
        end = end.astimezone(timezone.utc).replace(tzinfo=None)
    else:
        end = qr.ends_at
    games = {int(r['booked_game_id']) for r in bookings if r['booked_game_id']} or set(_games(vendor_id, console_id))
    return {'runtime': runtime, 'qr': qr, 'bookings': bookings, 'end': end, 'game_ids': games}


def _games(vendor_id, console_id):
    return db.session.execute(text("""SELECT ag.id FROM available_games ag
        JOIN available_game_console ac ON ac.available_game_id=ag.id
        WHERE ag.vendor_id=:v AND ac.console_id=:c"""), {'v': vendor_id, 'c': console_id}).scalars().all()


def _ids(value):
    return [int(x) for x in value if str(x).isdigit()] if isinstance(value, list) else []


def _next_booking(vendor_id, console_id, end, exclude):
    """IST start of the first booking on this PC that this session would run into."""
    from app.services.cafe_slot_reservations import local_window
    now = datetime.utcnow()
    start, finish = local_window(now, max(end or now, now + timedelta(minutes=1)))
    return db.session.execute(text(f"""
        SELECT d.date + d.start_time FROM VENDOR_{int(vendor_id)}_DASHBOARD d LEFT JOIN bookings b ON b.id=d.book_id
        WHERE d.book_status IN ('upcoming','current') AND NOT d.book_id = ANY(:mine)
          AND (d.console_id=:c
               OR COALESCE(b.squad_details::jsonb->'assigned_console_ids','[]'::jsonb) @> to_jsonb(CAST(:c AS integer))
               OR COALESCE(b.squad_details::jsonb->'desk_console_ids','[]'::jsonb) @> to_jsonb(CAST(:c AS integer)))
          AND NOT COALESCE(b.squad_details::jsonb->'released_console_ids','[]'::jsonb) @> to_jsonb(CAST(:c AS integer))
          AND d.date + d.start_time < :finish
          AND :start < d.date + d.end_time + CASE WHEN d.end_time<=d.start_time THEN interval '1 day' ELSE interval '0 day' END
        ORDER BY 1 LIMIT 1"""), {'c': console_id, 'mine': exclude, 'start': start, 'finish': finish}).scalar()


def _clock(value):
    return value.strftime('%I:%M %p').lstrip('0')


def _card_refuses(vendor_id, session, target):
    """The booking's rate card, when it does not cover the target PC (another variant is priced differently)."""
    if not db.session.execute(text("SELECT to_regclass('desk_rate_cards')")).scalar():
        return None
    for row in session['bookings']:
        details = row['squad_details'] or {}
        desk = details.get('desk_pricing') if isinstance(details.get('desk_pricing'), dict) else {}
        if not desk.get('profile') or not _ids(details.get('desk_console_ids')):
            continue
        definition = db.session.execute(text("""SELECT definition FROM desk_rate_cards
            WHERE vendor_id=:v AND game_id=:g AND profile=:p"""),
            {'v': vendor_id, 'g': row['booked_game_id'], 'p': desk['profile']}).scalar()
        definition = json.loads(definition) if isinstance(definition, str) else definition or {}
        covered = _ids(definition.get('console_ids'))
        if covered and target not in covered:
            return desk.get('rate_name') or desk.get('model_name') or 'its rate card'
    return None


def _online(vendor_id, link_id):
    from app.services import pc_remote
    if not pc_remote.ready():
        return True  # This server can't tell.
    seen = pc_remote._presence(vendor_id).get(link_id)
    return bool(seen and (pc_remote.utcnow() - seen).total_seconds() <= pc_remote.ONLINE_SECONDS)


def _link(vendor_id, console_id):
    from app.services.kiosk_unlock_redelivery import live_link
    return live_link(vendor_id, console_id)


def _problem(vendor_id, session, target, busy):
    """Why the session can't go to this PC now, or None."""
    from app.models.session_extension import RuntimeMutation, RuntimeSession
    from app.services.station_service import out_of_service_names
    runtime = session['runtime']
    if not session['game_ids'] <= set(_games(vendor_id, target)):
        return 'Different type of PC.'
    if out_of_service_names(db.session, [target]):
        return 'Out of service.'
    if target in busy:
        return 'In use.'
    begins = _next_booking(vendor_id, target, session['end'], [int(r['book_id']) for r in session['bookings']])
    if begins:
        return f'Booked from {_clock(begins)}.'
    card = _card_refuses(vendor_id, session, target)
    if card:
        return f'Not covered by {card}, so the price differs.'
    link = _link(vendor_id, target)
    if (runtime or session['qr']) and not link:
        return 'Not linked to the kiosk app.'
    if link and not _online(vendor_id, link.id):
        return 'Off or offline. Turn it on first.'
    if runtime and RuntimeSession.query.filter(
            RuntimeSession.source_kind == runtime.source_kind, RuntimeSession.source_id == runtime.source_id,
            RuntimeSession.console_id == target, RuntimeSession.id != runtime.id).first():
        return 'This booking already ended here.'
    # The kiosk never starts the same QR session twice.
    if runtime and session['qr'] and link and db.session.get(RuntimeMutation, (runtime.id, f'{MOVED}{link.id}')):
        return 'This QR session was moved from here.'
    return None


def _busy(vendor_id):
    """PCs that something live holds."""
    from app.services.kiosk_runtime import heal_console_availability
    heal_console_availability(vendor_id)
    busy = set(db.session.execute(text(
        f'SELECT console_id FROM VENDOR_{int(vendor_id)}_CONSOLE_AVAILABILITY WHERE NOT is_available')).scalars())
    return busy | set(db.session.execute(text("""
        SELECT console_claim FROM cafe_play_sessions WHERE vendor_id=:v AND console_claim IS NOT NULL
        UNION SELECT console_id FROM kiosk_runtime_sessions WHERE vendor_id=:v AND ended_at IS NULL"""),
        {'v': vendor_id}).scalars())


def options(vendor_id, console_id):
    """The cafe's other PCs, and why the session on this one can't go to them."""
    from app.services import pc_remote
    from app.services.kiosk_security import vendor_lock
    _require_ready()
    names = pc_remote._pcs(vendor_id)
    if console_id not in names:
        raise CafeError('That PC does not belong to this cafe', 404)
    vendor_lock(vendor_id)
    session = _session(vendor_id, console_id)
    if not session:
        raise CafeError(f'No session is running on {names[console_id]}.', 409)
    busy = _busy(vendor_id)
    items = [{'console_id': cid, 'console_name': name, 'problem': _problem(vendor_id, session, cid, busy)}
             for cid, name in sorted(names.items()) if cid != console_id]
    db.session.rollback()
    return {'console_id': console_id, 'items': items}


# ----------------------------------------------------------------- the move

def _label(console_id):
    row = db.session.execute(text('SELECT to_jsonb(c) FROM consoles c WHERE c.id=:c'), {'c': console_id}).scalar() or {}
    return str(row.get('console_number') or '').strip() or str(row.get('model_number') or '').strip() or f'Console-{console_id}'


def _moved_details(details, source, target, actor):
    """squad_details with the old PC replaced by the new one."""
    details = dict(details or {})
    swap = lambda ids: list(dict.fromkeys(target if cid == source else cid for cid in ids))
    assigned = _ids(details.get('assigned_console_ids')) or [source]
    labels = details.get('assigned_console_labels')
    if isinstance(labels, list) and len(labels) == len(assigned) and source in assigned:
        labels = list(labels)
        labels[assigned.index(source)] = _label(target)
        details['assigned_console_labels'] = labels
    details['assigned_console_ids'] = swap(assigned)
    if _ids(details.get('desk_console_ids')):
        details['desk_console_ids'] = swap(_ids(details['desk_console_ids']))
    if _ids(details.get('released_console_ids')):
        details['released_console_ids'] = [cid for cid in _ids(details['released_console_ids']) if cid != target]
    if isinstance(details.get('member_console_map'), list):
        details['member_console_map'] = [
            dict(m, console_id=target, console_label=_label(target))
            if isinstance(m, dict) and str(m.get('console_id')) == str(source) else m
            for m in details['member_console_map']]
    moves = [m for m in details.get('station_moves') or [] if isinstance(m, dict)]
    from app.services.late_start import IST
    # Same shape as a move before the start (hfg-booking booking_move_controller).
    moves.append({'from': source, 'to': target, 'by': actor.get('name'), 'while_playing': True,
                  'at': datetime.now(IST).replace(tzinfo=None).isoformat(timespec='seconds')})
    details['station_moves'] = moves[-10:]
    return details


def move(vendor_id, actor, source, target):
    """Carry the session running on ``source`` over to ``target``. Commits."""
    from app.services import pc_remote
    from app.services.kiosk_security import vendor_lock
    _require_ready()
    if type(source) is not int or type(target) is not int or source <= 0 or target <= 0:
        raise CafeError('Choose a PC to move to')
    if source == target:
        raise CafeError('The gamer is already on this PC', 409)
    names = pc_remote._pcs(vendor_id)
    if source not in names or target not in names:
        raise CafeError('That PC does not belong to this cafe', 404)
    vendor_lock(vendor_id)  # same lock as starts, ends and the session worker
    session = _session(vendor_id, source)
    if not session:
        raise CafeError(f'No session is running on {names[source]}.', 409)
    problem = _problem(vendor_id, session, target, _busy(vendor_id))
    if problem:
        raise CafeError(f'{names[target]}: {problem}', 409)
    booking_ids = [int(r['book_id']) for r in session['bookings']]
    runtime_id = session['runtime'].id if session['runtime'] else None
    try:
        old_link = _hand_over(vendor_id, actor, session, booking_ids, source, target)
        audit(vendor_id, actor, 'session.moved', {
            'from_console_id': source, 'to_console_id': target, 'from': names[source], 'to': names[target],
            'booking_ids': booking_ids, 'runtime_id': runtime_id})
        db.session.commit()
    except DBAPIError as error:
        db.session.rollback()
        # The database's own guard: something took the PC in the same moment.
        if getattr(error.orig, 'pgcode', None) in ('23514', '23505'):
            raise CafeError(f'{names[target]} was just taken. Pick another PC.', 409) from error
        raise
    _announce(vendor_id, source, target, runtime_id, old_link, booking_ids)
    return {'from_console_id': source, 'to_console_id': target, 'console_name': names[target], 'booking_ids': booking_ids}


def _hand_over(vendor_id, actor, session, bookings, source, target):
    """All rows of the move. Returns the link of the PC the gamer leaves."""
    from app.models.session_extension import RuntimeMutation
    from app.services import pc_commands, pc_whole_session, session_extensions
    now = datetime.utcnow()
    runtime, qr = session['runtime'], session['qr']
    link = _link(vendor_id, target)
    old_link = runtime.link_id if runtime else qr.link_id if qr else None
    db.session.execute(text('SELECT id FROM consoles WHERE id = ANY(:ids) ORDER BY id FOR UPDATE'), {'ids': [source, target]})
    if runtime:
        runtime = session_extensions.lock_row(runtime.id, vendor_id=vendor_id)
        runtime.console_id = runtime.console_claim = target
        runtime.link_id = link.id
        runtime.last_seen_at = now  # the new PC gets the usual time to report in
        db.session.flush()
        back = db.session.get(RuntimeMutation, (runtime.id, f'{MOVED}{link.id}'))
        if back:
            db.session.delete(back)
        key = f'{MOVED}{old_link}'
        if old_link != link.id and not db.session.get(RuntimeMutation, (runtime.id, key)):
            db.session.add(RuntimeMutation(runtime_id=runtime.id, idempotency_key=key, fingerprint=now.isoformat()))
    if qr:
        qr.console_id = qr.console_claim = target
        qr.link_id = link.id
        db.session.flush()
    # One booking at a time: the guards compare each with the ones already on the new PC.
    for row in session['bookings']:
        bid = int(row['book_id'])
        details = _moved_details(row['squad_details'], source, target, actor)
        db.session.execute(text('UPDATE bookings SET squad_details=CAST(:d AS json) WHERE id=:b'),
                           {'d': json.dumps(details), 'b': bid})
        db.session.execute(text(f"""UPDATE VENDOR_{int(vendor_id)}_DASHBOARD SET console_id=:t
            WHERE book_id=:b AND console_id=:s"""), {'t': target, 'b': bid, 's': source})
    if bookings:
        # The gamer's code keeps working, now on the new PC.
        db.session.execute(text('UPDATE kiosk_code_redemptions SET console_id=:t WHERE booking_id=ANY(:b) AND console_id=:s'),
                           {'t': target, 'b': bookings, 's': source})
        if link:
            pc_commands.reissue(vendor_id, target, bookings[0])  # new even when they played here before
    db.session.execute(text(f"""UPDATE VENDOR_{int(vendor_id)}_CONSOLE_AVAILABILITY
        SET is_available=(console_id=:s) WHERE console_id IN (:s, :t)"""), {'s': source, 't': target})
    if runtime:
        pc_whole_session.follow_move(vendor_id, runtime.id, source, target)
        session_extensions.changed(runtime, availability_changed=True)
    return old_link


# ----------------------------------------------------------------- telling the PCs

def ended_snapshot(runtime):
    """This runtime as its former PC must see it: over, with nothing to pay there."""
    from app.services.session_extensions import snapshot, stamp
    state, now = snapshot(runtime), stamp(datetime.utcnow())
    state.update(state='settled', play_allowed=False, ended_at=now, stop_at=now, moved=True)
    state['billing'] = dict(state['billing'], amount_due_paise=0, credit_due_paise=0)
    state['extension'] = dict(state['extension'], rolling_enabled=False)
    return state


def ended_for_old_pc(link):
    """For a kiosk heartbeat with nothing running: the session that was moved away from this PC."""
    from app.models.session_extension import RuntimeSession
    if not ready():
        return None
    runtime_id = db.session.execute(text("""SELECT m.runtime_id FROM kiosk_runtime_mutations m
        JOIN kiosk_runtime_sessions r ON r.id=m.runtime_id
        WHERE r.vendor_id=:v AND m.idempotency_key=:k AND m.fingerprint > :since
        ORDER BY m.fingerprint DESC LIMIT 1"""),
        {'v': link.vendor_id, 'k': f'{MOVED}{link.id}', 'since': (datetime.utcnow() - REMEMBER).isoformat()}).scalar()
    return ended_snapshot(db.session.get(RuntimeSession, runtime_id)) if runtime_id else None


def _announce(vendor_id, source, target, runtime_id, old_link, booking_ids):
    """After the commit. A failure here is made up for by the PCs' own polling."""
    from app.models.session_extension import RuntimeSession
    from app.services import pc_whole_session, session_extensions
    from app.services.kiosk_runtime import notify_console_runtime
    from app.services.websocket_service import socketio
    try:
        if runtime_id and old_link:
            state = ended_snapshot(db.session.get(RuntimeSession, runtime_id))
            payload = {'event_id': session_extensions.uid(), 'session_ref': state['session_ref'], 'revision': state['revision'],
                       'server_time': state['server_time'], 'event_sequence': state['event_sequence'], 'snapshot': state}
            socketio.emit('session.updated', payload, room=f'kiosk_link_{old_link}')
            socketio.emit('session.updated', payload, to=f'cafe-agent:{old_link}', namespace='/cafe-agent')
            db.session.rollback()
        try:
            from app.routes import _invalidate_vendor_caches
            _invalidate_vendor_caches(vendor_id)
        except ImportError:
            pass
        if booking_ids:
            notify_console_runtime(vendor_id, [target], unlock_only=True)
        for console_id, free in ((source, True), (target, False)):
            socketio.emit('console_availability', {'vendorId': vendor_id, 'vendor_id': vendor_id, 'console_id': console_id,
                                                   'is_available': free}, room=f'vendor_{vendor_id}')
        socketio.emit('booking_queue_updated', {'vendorId': vendor_id, 'console_id': target, 'reason': 'session_moved',
                                                'booking_ids': booking_ids}, room=f'vendor_{vendor_id}')
        session_extensions.dispatch()
        pc_whole_session.advance_console(vendor_id, [source, target])
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Session move notice failed vendor=%s from=%s to=%s', vendor_id, source, target)
