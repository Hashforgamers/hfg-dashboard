"""Staff decide when a PC booking session ends.

Without this, a PC kiosk locks the moment a booking's paid time runs out unless
the gamer pressed Continue. With the cafe's opt-in (session_extension_policies
.end_hold_enabled) the server instead:

  T-5 min   alerts staff (notice ``end_decision_required`` + socket
            ``session.end_decision`` to room vendor_<id>); status awaiting_staff.
  T-90 s    with no decision, holds the PC open: reserved_until moves to
            min(T + end_hold_minutes, next booking start on that PC). The hold is a
            pay-at-desk ExtensionSegment metered per second (only minutes actually
            played are charged; staff can waive in the normal settlement).
            Runtime state ``staff_hold``, reason ``staff_decision_pending``.
  hold end  with no staff action, the session finishes at hold_until.

Staff can Extend (pay at desk), End now (one minute's notice), or push the next
booked gamer back a few minutes. Each push is a strike against the cafe; Hash super
admin sets the strike rules (cafe_delay_strike_policies, row 0 = global, a cafe row
overrides single fields).

The kiosk only follows reserved_until / stop_at from the runtime snapshot, so it
needs no change: everything here is server side and additive (snapshot field
``end_decision``; old clients ignore it). Applies only to booking runtimes (never
Self QR), while not rolling and with no stop set.

Console Lock TVs get the same card and the same three staff actions. With no
decision the TV locks at the paid end, unless the cafe turned on the PS TV setting
``session_end.hold_open`` (off by default): then it is held open and billed exactly
like a PC, for the same ``end_hold_minutes``. ``session_end.staff_card`` turns the
card, and with it the hold, off.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import uuid

from flask import current_app
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm.attributes import flag_modified

from app.extension.extensions import db
from app.models.session_extension import (SessionExtensionPolicy, ExtensionSegment, ExtensionQuote,
                                          RuntimeMutation, DelayStrike, DelayStrikePolicy)
from app.services.cafe_wallet_service import CafeError, key, fingerprint, audit

ALERT_BEFORE = timedelta(minutes=5)
HOLD_AT = timedelta(seconds=90)
END_NOTICE = timedelta(seconds=60)
OFFLINE_AFTER = timedelta(seconds=60)
NEXT_BOOKING_HORIZON = timedelta(minutes=60)
OPEN = ('awaiting_staff', 'hold')
PAY_AT_DESK = 'pay_at_desk'

STRIKE_DEFAULTS = {'max_strikes': 5, 'window_days': 30, 'max_delay_minutes': 15,
                   'max_delays_per_booking': 1, 'action_at_limit': 'block_delays', 'warn_at': None}
STRIKE_FIELDS = tuple(STRIKE_DEFAULTS)
STRIKE_LIMITS = {'max_strikes': (1, 100), 'window_days': (1, 365), 'max_delay_minutes': (1, 60),
                 'max_delays_per_booking': (0, 5), 'warn_at': (1, 100)}
ACTIONS = ('block_delays', 'block_delays_and_flag')


# ----------------------------------------------------------------- helpers

def engine():
    from app.services import session_extensions
    return session_extensions


def utcnow():
    # Same clock as the extension engine, so one monkeypatch drives both in tests.
    return engine().datetime.utcnow()


def stamp(value):
    return value.isoformat() + 'Z' if value else None


def parse(value):
    if not value:
        return None
    return datetime.fromisoformat(str(value).removesuffix('Z'))


def ist_clock(value):
    """'15:05' IST for a naive UTC datetime."""
    if not value:
        return ''
    return engine().local_window(value, value)[0].strftime('%H:%M')


def _ist():
    from zoneinfo import ZoneInfo
    return ZoneInfo('Asia/Kolkata')


def to_utc(local):
    return local.replace(tzinfo=_ist()).astimezone(timezone.utc).replace(tzinfo=None)


def config(vendor_id):
    row = db.session.get(SessionExtensionPolicy, vendor_id)
    return {'enabled': bool(row and row.end_hold_enabled),
            'minutes': int(row.end_hold_minutes or 10) if row else 10}


def decision(row):
    return dict(row.end_decision or {})


def save(row, data):
    row.end_decision = dict(data)
    flag_modified(row, 'end_decision')


def is_pc(row):
    """PC kiosks follow the cafe's end_hold_enabled; TVs have their own setting (tv_holds)."""
    try:
        from app.services import console_tv
    except ImportError:
        return True
    try:
        return not (console_tv.ready() and console_tv.device_type_of(row.link_id) == console_tv.CONSOLE_TV)
    except Exception:
        current_app.logger.exception('Console TV check failed runtime=%s', row.id)
        return False


def is_tv(row):
    try:
        from app.services import console_tv
        return console_tv.ready() and console_tv.device_type_of(row.link_id) == console_tv.CONSOLE_TV
    except ImportError:
        return False


def tv_card_enabled(vendor_id):
    from app.services import console_tv_settings
    return console_tv_settings.read(vendor_id)['settings']['session_end']['staff_card']


def tv_holds(vendor_id):
    from app.services import console_tv_settings
    chosen = console_tv_settings.read(vendor_id)['settings']['session_end']
    return bool(chosen['staff_card'] and chosen.get('hold_open'))


def screen(row):
    """What the player sits at, for messages staff read."""
    return 'TV' if is_tv(row) else 'PC'


def _eligible(row):
    return not (row.ended_at or row.source_kind != 'booking' or row.rolling or row.stop_at is not None)


def applies(row, cfg=None):
    if not _eligible(row):
        return False
    cfg = cfg or config(row.vendor_id)
    return cfg['enabled'] and is_pc(row)


def clear(row, message):
    """Gamer pressed Continue or Stop: the open decision no longer needs staff."""
    data = decision(row)
    if data.get('status') not in OPEN:
        return
    data.update(status='none', message=message, cleared_at=stamp(utcnow()))
    save(row, data)
    if row.status == 'staff_hold':
        row.status = 'active'
    if row.reason == 'staff_decision_pending':
        row.reason = None


def station_name(console, console_id):
    """The station name the dashboard shows (consoles.model_number), else "PC <number>"."""
    name = str(getattr(console, 'model_number', None) or '').strip()
    return name or f"PC {getattr(console, 'console_number', None) or console_id}"


def _console_name(console_id):
    try:
        from app.services import console_tv
        tv_name = console_tv.paired_station_name(console_id)
    except ImportError:
        tv_name = None
    if tv_name:
        return tv_name
    from app.models.console import Console
    return station_name(db.session.get(Console, console_id), console_id)


def _gamer_name(user_id):
    from app.models.user import User
    user = db.session.get(User, user_id)
    return getattr(user, 'name', None) or getattr(user, 'game_username', None) or 'Guest'


# ------------------------------------------------------- bookings on a PC

def _booking_rows(vendor_id, console_id, first, last):
    scope = 'd.console_id=:console'
    join = ''
    extra = ''
    if db.engine.dialect.name == 'postgresql':
        join = 'LEFT JOIN bookings b ON b.id=d.book_id'
        extra = ', b.user_id AS booking_user_id, b.status AS booking_status, b.squad_details'
        scope = ("(d.console_id=:console OR (COALESCE(b.squad_details::jsonb->'assigned_console_ids','[]'::jsonb) "
                 "@> to_jsonb(CAST(:console AS integer)) AND NOT COALESCE(b.squad_details::jsonb->'released_console_ids',"
                 "'[]'::jsonb) @> to_jsonb(CAST(:console AS integer))))")
    return db.session.execute(text(f'''SELECT d.book_id,d.console_id,d.date,d.start_time,d.end_time,d.book_status{extra}
        FROM VENDOR_{int(vendor_id)}_DASHBOARD d {join}
        WHERE {scope} AND d.book_status IN ('upcoming','current') AND d.date BETWEEN :first AND :last'''),
        {'console': console_id, 'first': first, 'last': last}).mappings().all()


def _window(item):
    from app.services.pricing_math import slot_window
    from app.services.cafe_slot_reservations import _day, _time
    left, right = slot_window(_day(item['date']), _time(item['start_time']), _time(item['end_time']))
    return left, right


def next_booking(row, now=None):
    """The earliest other booking on this PC that has not finished, or None.
    start/end are naive UTC; local_start/local_end are IST wall clock."""
    now = now or utcnow()
    local_now = engine().local_window(now, now)[0]
    own = {int(b) for b in (row.booking_ids or [])}
    best = None
    for item in _booking_rows(row.vendor_id, row.console_id, local_now.date() - timedelta(days=1),
                              local_now.date() + timedelta(days=1)):
        if item['book_id'] is None or int(item['book_id']) in own:
            continue
        if str(item.get('booking_status') or '').lower() in ('cancelled', 'canceled', 'completed'):
            continue
        left, right = _window(item)
        start, end = to_utc(left), to_utc(right)
        if end <= now or start < row.started_at:
            continue
        if best is None or start < best['start']:
            best = {'book_id': int(item['book_id']), 'start': start, 'end': end, 'local_start': left,
                    'local_end': right, 'book_status': item['book_status'], 'user_id': item.get('booking_user_id'),
                    'squad_details': item.get('squad_details') or {}, 'console_id': item['console_id']}
    return best


def _conflict_message(row, start):
    nxt = next_booking(row)
    if nxt and nxt['start'] > start:
        room = int((nxt['start'] - start).total_seconds() // 60)
        more = f'You can extend up to {room} min, or ask the next gamer to come later.' if room >= 1 else \
            'Ask the next gamer to come later, or end this session.'
        return f"{_console_name(row.console_id)} has the next booking at {ist_clock(nxt['start'])}. {more}"
    if nxt:
        return f"{_console_name(row.console_id)} has the next booking at {ist_clock(nxt['start'])}. Ask the next gamer to come later, or end this session."
    return f'This {screen(row)} has another booking during that time.'


# ------------------------------------------------------- desk-billed time

def _hold_capacity(row, local_start, local_end):
    """Hold the dated slot units this time uses so public availability stays right.
    The PC itself is already free (checked by ensure_console_window); a full grid or
    a window past the schedule must not lock the gamer out, so this is best effort."""
    se = engine()
    from app.models.cafe_wallet import CafeSlotReservation
    from app.services.flex_bookings import hold_keys
    link = SimpleNamespace(vendor_id=row.vendor_id, console_id=row.console_id)
    try:
        with db.session.begin_nested():
            slots = se.scheduled_slots(link, local_start, local_end, lock=True)
            owners = [row.id, row.source_id] + hold_keys(row.booking_ids)
            held = {(c.date, c.slot_id) for c in CafeSlotReservation.query.filter(
                CafeSlotReservation.session_id.in_(owners), CafeSlotReservation.released_at.is_(None)).all()}
            fresh = [item for item in slots if (item['date'], item['slot_id']) not in held]
            se.hold_slots(SimpleNamespace(id=row.id, vendor_id=row.vendor_id), fresh)
    except (ValueError, CafeError) as exc:
        current_app.logger.warning('End decision slot hold skipped runtime=%s: %s', row.id, exc)


def _check_window(row, start, end):
    se = engine()
    link = SimpleNamespace(vendor_id=row.vendor_id, console_id=row.console_id)
    local_start, local_end = se.local_window(start, end)
    try:
        se.ensure_console_window(link, local_start, local_end, exclude_bookings=row.booking_ids)
    except ValueError:
        raise CafeError(_conflict_message(row, start), 409)
    return local_start, local_end


def add_desk_time(row, start, end, free=False):
    """Pay-at-desk time [start, end) for a booking runtime, metered per second.

    free: a hold nobody asked for, in a cafe that does not charge extra time."""
    se = engine()
    if end <= start:
        raise CafeError('Choose a later end time', 409)
    if start > row.reserved_until:
        # Overtime already played is metered up to the new start, as grant() does.
        se.meter_overrun(row, start)
        se.accrue(row, start)
        for part in se.segments(row):
            if part.is_overrun and part.ends_at <= start:
                part.closed = True
    local_start, local_end = _check_window(row, start, end)
    amount = 0 if free else se.overtime_amount(row, start, end)
    _hold_capacity(row, local_start, local_end)
    part = ExtensionSegment(id=se.uid(), runtime_id=row.id, starts_at=start, ends_at=end, amount=amount,
                            funding=0, captured=0, charged=0, credit_due=0, credit_paid=0, closed=False,
                            credit_basis=PAY_AT_DESK)
    db.session.add(part)
    db.session.flush()
    return part


def hold_segment(row):
    data = decision(row)
    boundary = parse(data.get('boundary'))
    if not boundary:
        return None
    return ExtensionSegment.query.filter_by(runtime_id=row.id, starts_at=boundary, closed=False,
                                            is_overrun=False, credit_basis=PAY_AT_DESK).first()


def resize(row, part, end, free=False):
    """Move the end of an open desk segment (hold -> extension)."""
    se = engine()
    if end > part.ends_at:
        local_start, local_end = _check_window(row, part.ends_at, end)
        _hold_capacity(row, local_start, local_end)
    part.amount = max(0 if free else se.overtime_amount(row, part.starts_at, end), part.charged or 0)
    part.ends_at = end
    db.session.flush()


# ----------------------------------------------------------------- timeline

def _hold_end(row, boundary, nxt, cfg):
    end = boundary + timedelta(minutes=cfg['minutes'])
    if nxt and nxt['start'] < end:
        end = nxt['start']
    return end


def close_hold(row, until):
    """No one decided before the hold ran out."""
    data = decision(row)
    data.update(status='ending', ends_at=stamp(until),
                message='No one decided before the hold ended, so the session ended.')
    save(row, data)
    engine().notice(row, 'end_decision_hold_expired', ended_at=stamp(until))


def step(row, now):
    """Called by tick() for each live runtime. True when it handled this boundary."""
    se = engine()
    data = decision(row)
    status = data.get('status') or 'none'
    if status == 'hold' and not row.ended_at and row.stop_at is None:
        if now >= row.reserved_until:
            until = row.reserved_until
            close_hold(row, until)
            se.finish(row, until)
            se.changed(row, state_changed=False, decision_event=True)
            return True
        return False
    cfg = config(row.vendor_id)
    tv = _eligible(row) and is_tv(row)
    if tv:
        if now < row.reserved_until - ALERT_BEFORE or now >= row.reserved_until:
            return False
        if not tv_holds(row.vendor_id):
            return _step_tv(row, now, data)
    elif not applies(row, cfg):
        return False
    if status == 'ending':
        return False
    boundary = row.reserved_until
    if now < boundary - ALERT_BEFORE or now >= boundary:
        return False
    if data.get('boundary') != stamp(boundary):
        nxt = next_booking(row, now)
        can_hold = _hold_end(row, boundary, nxt, cfg) > boundary
        data = {'status': 'awaiting_staff', 'boundary': stamp(boundary), 'alerted_at': stamp(now),
                'ends_at': stamp(boundary), 'hold_until': None, 'extended_minutes': None,
                'next_booking_at': stamp(nxt['start']) if nxt else None, 'can_hold': can_hold,
                'message': (f"Time ends at {ist_clock(boundary)}. If no one decides, the {screen(row)} stays open up to "
                            f"{cfg['minutes']} min, billed at the desk.") if can_hold else
                           (f"Time ends at {ist_clock(boundary)}. The next booking starts then, so the {screen(row)} will lock "
                            "unless you push the next gamer back.")}
        save(row, data)
        se.notice(row, 'end_decision_required', ends_at=stamp(boundary), can_hold=can_hold,
                  next_booking_at=data['next_booking_at'])
        # TV: same revision, see _step_tv.
        se.changed(row, state_changed=not tv, decision_event=True)
        return True
    if status == 'awaiting_staff' and now >= boundary - HOLD_AT and data.get('hold_attempted') != stamp(boundary):
        grant_hold(row, now, cfg, data)
        return True
    return False


def _step_tv(row, now, data):
    """Card only: without session_end.hold_open a TV is not held open past the paid end."""
    boundary = row.reserved_until
    if (data.get('boundary') == stamp(boundary) or now < boundary - ALERT_BEFORE or now >= boundary
            or not tv_card_enabled(row.vendor_id)):
        return False
    nxt = next_booking(row, now)
    data = {'status': 'awaiting_staff', 'boundary': stamp(boundary), 'alerted_at': stamp(now),
            'ends_at': stamp(boundary), 'hold_until': None, 'extended_minutes': None,
            'next_booking_at': stamp(nxt['start']) if nxt else None, 'can_hold': False,
            'message': f'Time ends at {ist_clock(boundary)}. The TV locks then unless you add time.'}
    save(row, data)
    engine().notice(row, 'end_decision_required', ends_at=stamp(boundary), can_hold=False,
                    next_booking_at=data['next_booking_at'])
    # Same revision: a player paying from the TV's QR right now must not get "stale session".
    engine().changed(row, state_changed=False, decision_event=True)
    return True


def grant_hold(row, now, cfg, data):
    se = engine()
    boundary = row.reserved_until
    data['hold_attempted'] = stamp(boundary)
    nxt = next_booking(row, now)
    data['next_booking_at'] = stamp(nxt['start']) if nxt else None
    end = _hold_end(row, boundary, nxt, cfg)
    free = se.extra_time_is_free(row)
    reason = None
    if row.last_seen_at and row.last_seen_at < now - OFFLINE_AFTER:
        reason = f'The {screen(row)} is not reporting, so it was not held open.'
    elif end <= boundary:
        reason = (f"The next booking starts at {ist_clock(nxt['start'])}, so the {screen(row)} will lock at the paid end "
                  "unless you push the next gamer back.")
    else:
        try:
            with db.session.begin_nested():
                add_desk_time(row, boundary, end, free=free)
        except CafeError as exc:
            reason = f'The {screen(row)} could not be held open: {exc.message}'
    if reason:
        data.update(can_hold=False, message=reason)
        save(row, data)
        se.changed(row, decision_event=True)
        return False
    row.reserved_until = end
    row.status = 'staff_hold'
    row.reason = 'staff_decision_pending'
    data.update(status='hold', hold_until=stamp(end), ends_at=stamp(end), can_hold=True,
                message=f'Held open until {ist_clock(end)} while staff decide. '
                        + ('Not charged.' if free else 'Billed at the desk per minute played.'))
    save(row, data)
    se.notice(row, 'end_decision_hold', hold_until=stamp(end))
    se.changed(row, availability_changed=True, decision_event=True)
    return True


def emit_staff_event(socketio, row, snapshot):
    data = snapshot.get('end_decision') or {}
    payload = {'vendor_id': row.vendor_id, 'console_id': row.console_id, 'runtime_id': row.id,
               'gamer_name': _gamer_name(row.user_id), 'console_name': _console_name(row.console_id),
               'device_type': 'CONSOLE_TV' if is_tv(row) else 'PC_KIOSK',
               'ends_at': data.get('ends_at') or snapshot.get('reserved_until'),
               'next_booking_at': data.get('next_booking_at'), 'can_hold': bool(data.get('can_hold')),
               'status': data.get('status') or 'none', 'hold_until': data.get('hold_until'),
               'message': data.get('message'), 'server_time': stamp(datetime.utcnow())}
    socketio.emit('session.end_decision', payload, room=f'vendor_{row.vendor_id}')


# ----------------------------------------------------------------- staff actions

def _replay(row, body, parts):
    idem = key(body.get('idempotency_key'))
    fp = fingerprint([row.id] + list(parts))
    old = db.session.get(RuntimeMutation, (row.id, idem))
    if old:
        if old.fingerprint != fp:
            raise CafeError('Idempotency conflict', 409)
        return True
    db.session.add(RuntimeMutation(runtime_id=row.id, idempotency_key=idem, fingerprint=fp))
    return False


def _require_booking(row):
    if row.source_kind != 'booking':
        raise CafeError('Only booking sessions can be extended, ended or delayed here', 409)
    if row.ended_at:
        raise CafeError('This session has already ended', 409)
    if utcnow() >= row.reserved_until and is_tv(row):
        # The TV has locked itself; the next worker tick closes the session. No overtime on TVs.
        raise CafeError('Time is over and the TV is locked. Start a new session at the desk.', 409)


def staff_extend(row, body, actor):
    minutes = body.get('minutes')
    if type(minutes) is not int or not 5 <= minutes <= 240:
        raise CafeError('Choose between 5 and 240 minutes')
    if _replay(row, body, ['staff-extend', minutes]):
        return row
    _require_booking(row)
    now = utcnow()
    if row.stop_at and row.stop_at <= now:
        raise CafeError('This session is already ending', 409)
    data = decision(row)
    part = hold_segment(row)
    if part and part.ends_at == row.reserved_until:
        # The hold becomes the extension: the gamer gets N minutes past the paid end.
        end = part.starts_at + timedelta(minutes=minutes)
        if end <= now + END_NOTICE:
            raise CafeError('That much time has already been played in the hold. Choose more minutes.', 409)
        resize(row, part, end)
    else:
        start = max(row.reserved_until, now)
        end = start + timedelta(minutes=minutes)
        add_desk_time(row, start, end)
    row.reserved_until = end
    row.stop_at = None
    row.status = 'active'
    row.reason = None
    for pending in ExtensionQuote.query.filter(ExtensionQuote.runtime_id == row.id, ExtensionQuote.status.in_(
            ['approval_pending', 'conflict_pending', 'consent_required', 'credit_limit'])).all():
        pending.status = 'superseded'
    data.update(status='extended', ends_at=stamp(end), extended_minutes=minutes, decided_by=actor['name'],
                decided_at=stamp(now), message=f"{actor['name']} added {minutes} min, pay at desk. Now ends at {ist_clock(end)}.")
    save(row, data)
    engine().notice(row, 'end_decision_extended', minutes=minutes, ends_at=stamp(end), request_id=f'extend:{stamp(end)}')
    audit(row.vendor_id, actor, 'extension.staff_extend', {'runtime_id': row.id, 'minutes': minutes, 'ends_at': stamp(end)})
    engine().changed(row, availability_changed=True, decision_event=True)
    return row


def staff_end(row, body, actor):
    if _replay(row, body, ['staff-end']):
        return row
    _require_booking(row)
    se = engine()
    now = utcnow()
    data = decision(row)
    data.update(status='ending', decided_by=actor['name'], decided_at=stamp(now))
    audit(row.vendor_id, actor, 'extension.staff_end', {'runtime_id': row.id})
    if now >= row.reserved_until:
        # Past the paid end the PC is already locked: settle the overtime now.
        data.update(ends_at=stamp(now), message=f"{actor['name']} ended the session.")
        save(row, data)
        se.finish(row, now)
        se.changed(row, state_changed=False, decision_event=True)
        return row
    stop = min(now + END_NOTICE, row.reserved_until)
    row.rolling = False
    row.stop_at = stop
    for pending in ExtensionQuote.query.filter(ExtensionQuote.runtime_id == row.id, ExtensionQuote.status.in_(
            ['approval_pending', 'conflict_pending', 'consent_required', 'credit_limit'])).all():
        pending.status = 'cancelled'
    if row.status == 'staff_hold':
        row.status = 'active'
    if row.reason == 'staff_decision_pending':
        row.reason = None
    data.update(ends_at=stamp(stop), message=f"{actor['name']} ended the session. The {screen(row)} locks at {ist_clock(stop)}.")
    save(row, data)
    se.notice(row, 'end_decision_ending', ends_at=stamp(stop))
    se.changed(row, decision_event=True)
    return row


# ----------------------------------------------------------------- strikes

def effective_policy(vendor_id):
    result = dict(STRIKE_DEFAULTS)
    base = db.session.get(DelayStrikePolicy, 0)
    override = db.session.get(DelayStrikePolicy, int(vendor_id)) if vendor_id else None
    for row in (base, override):
        for name in STRIKE_FIELDS:
            value = getattr(row, name, None) if row else None
            if value is not None:
                result[name] = value
    if result['warn_at'] is None or result['warn_at'] > result['max_strikes']:
        result['warn_at'] = max(1, result['max_strikes'] - 1)
    result['has_override'] = bool(override)
    return result


def serialize_strike(row, since=None):
    return {'id': row.id, 'vendor_id': row.vendor_id, 'runtime_id': row.runtime_id,
            'delayed_booking_id': row.delayed_booking_id, 'console_id': row.console_id, 'minutes': row.minutes,
            'old_start_at': stamp(row.old_start_at), 'new_start_at': stamp(row.new_start_at), 'actor': row.actor,
            'reason': row.reason, 'created_at': stamp(row.created_at), 'forgiven_at': stamp(row.forgiven_at),
            'forgiven_by': row.forgiven_by, 'forgive_reason': row.forgive_reason,
            'counts': row.forgiven_at is None and (since is None or row.created_at >= since)}


def strike_status(vendor_id, now=None, recent=10):
    policy = effective_policy(vendor_id)
    now = now or utcnow()
    since = now - timedelta(days=int(policy['window_days']))
    count = DelayStrike.query.filter(DelayStrike.vendor_id == vendor_id, DelayStrike.forgiven_at.is_(None),
                                     DelayStrike.created_at >= since).count()
    rows = DelayStrike.query.filter_by(vendor_id=vendor_id).order_by(DelayStrike.created_at.desc()).limit(recent).all() \
        if recent else []
    limit = int(policy['max_strikes'])
    blocked = count >= limit
    return {'vendor_id': vendor_id, 'count': count, 'limit': limit, 'remaining': max(0, limit - count),
            'window_days': int(policy['window_days']), 'max_delay_minutes': int(policy['max_delay_minutes']),
            'max_delays_per_booking': int(policy['max_delays_per_booking']),
            'action_at_limit': policy['action_at_limit'], 'warn_at': int(policy['warn_at']),
            'blocked': blocked, 'flagged': blocked and policy['action_at_limit'] == 'block_delays_and_flag',
            'warning': count >= int(policy['warn_at']), 'has_override': policy['has_override'],
            'delays_enabled': int(policy['max_delays_per_booking']) > 0,
            'recent': [serialize_strike(r, since) for r in rows]}


def _assigned_consoles(nxt):
    details = nxt.get('squad_details') or {}
    if isinstance(details, str):
        import json
        details = json.loads(details or '{}')
    ids = {int(c) for c in details.get('assigned_console_ids', []) or [] if int(c) > 0}
    if nxt.get('console_id') and int(nxt['console_id']) > 0:
        ids.add(int(nxt['console_id']))
    ids -= {int(c) for c in details.get('released_console_ids', []) or []}
    return sorted(ids) or [int(nxt['console_id'])]


def _flex_columns_ready():
    if db.engine.dialect.name != 'postgresql':
        return False
    count = db.session.execute(text("""SELECT count(*) FROM information_schema.columns
        WHERE table_schema=current_schema() AND table_name='bookings'
          AND column_name IN ('start_at','end_at','duration_minutes','timing_mode')""")).scalar()
    return int(count or 0) == 4


def _shift_capacity(row, nxt, consoles, local_start, local_end):
    """Hold any dated slot the moved window newly overlaps, under flex:<booking_id>
    like flex-start bookings, so the app never oversells it. Best effort."""
    se = engine()
    from app.models.cafe_wallet import CafeSlotReservation
    from app.services.flex_bookings import hold_key
    bid = nxt['book_id']
    try:
        with db.session.begin_nested():
            link = SimpleNamespace(vendor_id=row.vendor_id, console_id=consoles[0])
            slots = se.scheduled_slots(link, local_start, local_end, lock=True)
            base = db.session.execute(text('SELECT slot_id FROM bookings WHERE id=:bid'), {'bid': bid}).scalar()
            held = {(c.date, c.slot_id) for c in CafeSlotReservation.query.filter_by(
                session_id=hold_key(bid), vendor_id=row.vendor_id, released_at=None).all()}
            from app.services.slot_capacity import reserve_slot
            for item in slots:
                day = item['date']
                if (day, item['slot_id']) in held or (item['slot_id'] == base and day == nxt['local_start'].date()):
                    continue
                reserve_slot(db.session, row.vendor_id, item['slot_id'], day, len(consoles))
                db.session.add(CafeSlotReservation(session_id=hold_key(bid), vendor_id=row.vendor_id,
                                                   slot_id=item['slot_id'], date=day, units=len(consoles)))
    except (ValueError, CafeError, DBAPIError) as exc:
        current_app.logger.warning('Delayed booking slot hold skipped booking=%s: %s', bid, exc)


def delay_next(row, body, actor):
    """Push the next booking on this PC back by N minutes (start and end, so its gamer
    keeps full time), record a strike and return what to notify after commit."""
    minutes = body.get('minutes')
    reason = str(body.get('reason') or '').strip()[:500] or None
    if type(minutes) is not int or minutes < 1:
        raise CafeError('Choose how many minutes to push the next gamer back')
    if _replay(row, body, ['delay-next', minutes]):
        return {'replay': True, 'strikes': strike_status(row.vendor_id)}
    _require_booking(row)
    se = engine()
    policy = effective_policy(row.vendor_id)
    if int(policy['max_delays_per_booking']) <= 0:
        raise CafeError('Hash has turned off pushing booked gamers back for this cafe.', 403)
    if minutes > int(policy['max_delay_minutes']):
        raise CafeError(f"You can push the next gamer back by at most {policy['max_delay_minutes']} minutes.", 409)
    status = strike_status(row.vendor_id, recent=0)
    if status['blocked']:
        raise CafeError(f"This cafe has used {status['count']} of {status['limit']} delay strikes in the last "
                        f"{status['window_days']} days, so pushing gamers back is paused. Contact Hash support.", 403)
    now = utcnow()
    nxt = next_booking(row, now)
    if not nxt:
        raise CafeError(f'There is no upcoming booking on this {screen(row)} to push back.', 409)
    if nxt['book_status'] == 'current' or nxt['start'] <= now:
        raise CafeError('The next gamer has already started their booking.', 409)
    if nxt['start'] > max(row.reserved_until, now) + NEXT_BOOKING_HORIZON:
        raise CafeError(f'The next booking on this {screen(row)} is more than an hour away; there is no need to push it.', 409)
    bid = nxt['book_id']
    if db.engine.dialect.name == 'postgresql':
        db.session.execute(text('SELECT id FROM bookings WHERE id=:bid FOR UPDATE'), {'bid': bid})
    used = DelayStrike.query.filter_by(delayed_booking_id=bid).count()
    if used >= int(policy['max_delays_per_booking']):
        raise CafeError('This booking was already pushed back once and cannot be pushed again.', 409)
    shift = timedelta(minutes=minutes)
    local_start, local_end = nxt['local_start'] + shift, nxt['local_end'] + shift
    consoles = _assigned_consoles(nxt)
    for cid in consoles:
        try:
            se.ensure_console_window(SimpleNamespace(vendor_id=row.vendor_id, console_id=cid), local_start, local_end,
                                     exclude_bookings=[bid] + list(row.booking_ids or []))
        except ValueError:
            raise CafeError(f'Pushing back {minutes} min would overlap the booking after it on '
                            f'{_console_name(cid)}. Choose fewer minutes.', 409)
    try:
        with db.session.begin_nested():
            db.session.execute(text(f'''UPDATE VENDOR_{int(row.vendor_id)}_DASHBOARD
                SET date=:day,start_time=:start,end_time=:end WHERE book_id=:bid'''),
                {'day': local_start.date(), 'start': local_start.time(), 'end': local_end.time(), 'bid': bid})
            if _flex_columns_ready():
                # Same exact-window fields flex bookings use, so app, kiosk and desk show the new time.
                db.session.execute(text('''UPDATE bookings SET start_at=:s,end_at=:e,duration_minutes=:m,
                    timing_mode='flex' WHERE id=:bid'''),
                    {'s': local_start.replace(tzinfo=_ist()), 'e': local_end.replace(tzinfo=_ist()),
                     'm': int((local_end - local_start).total_seconds() // 60), 'bid': bid})
    except DBAPIError:
        raise CafeError('The booking could not be moved: that PC is not free for the new time.', 409)
    _shift_capacity(row, nxt, consoles, local_start, local_end)
    strike = DelayStrike(id=str(uuid.uuid4()), vendor_id=row.vendor_id, runtime_id=row.id, delayed_booking_id=bid,
                         console_id=row.console_id, minutes=minutes, old_start_at=nxt['start'],
                         new_start_at=nxt['start'] + shift, actor=f"{actor['name']} ({actor['id']})"[:160],
                         reason=reason, created_at=now)
    db.session.add(strike)
    db.session.flush()
    _use_freed_window(row, now)
    data = decision(row)
    data['next_booking_at'] = stamp(nxt['start'] + shift)
    data['message'] = (f"Next gamer now starts at {ist_clock(nxt['start'] + shift)} (pushed {minutes} min). "
                       + (data.get('message') or ''))[:400]
    save(row, data)
    se.notice(row, 'next_booking_delayed', request_id=strike.id, booking_id=bid, minutes=minutes,
              new_start_at=stamp(nxt['start'] + shift))
    audit(row.vendor_id, actor, 'extension.delay_next', {'runtime_id': row.id, 'booking_id': bid, 'minutes': minutes,
                                                         'strike_id': strike.id, 'reason': reason})
    se.changed(row, availability_changed=True, decision_event=True)
    after = strike_status(row.vendor_id, now)
    return {'replay': False, 'booking_id': bid, 'user_id': nxt.get('user_id'), 'console_id': row.console_id,
            'minutes': minutes, 'old_start_at': stamp(nxt['start']), 'new_start_at': stamp(nxt['start'] + shift),
            'new_end_at': stamp(nxt['end'] + shift), 'local_start': local_start, 'local_end': local_end,
            'strike_id': strike.id, 'strikes': after,
            'warn_owner': after['count'] == after['warn_at'] or (after['blocked'] and after['count'] == after['limit'])}


def _use_freed_window(row, now):
    """After a push, a hold clipped by the next booking can run its full length."""
    cfg = config(row.vendor_id)
    data = decision(row)
    if data.get('status') == 'hold':
        part = hold_segment(row)
        if not part or part.ends_at != row.reserved_until:
            return
        target = _hold_end(row, part.starts_at, next_booking(row, now), cfg)
        if target > part.ends_at:
            try:
                with db.session.begin_nested():
                    resize(row, part, target, free=engine().extra_time_is_free(row))
            except CafeError:
                return
            row.reserved_until = target
            data.update(hold_until=stamp(target), ends_at=stamp(target), can_hold=True,
                        message=f'Held open until {ist_clock(target)} while staff decide.')
            save(row, data)
    elif data.get('status') == 'awaiting_staff' and is_tv(row):
        nxt = next_booking(row, now)
        data.update(next_booking_at=stamp(nxt['start']) if nxt else None)
        save(row, data)
    elif data.get('status') == 'awaiting_staff' and applies(row, cfg):
        nxt = next_booking(row, now)
        boundary = row.reserved_until
        data.update(can_hold=_hold_end(row, boundary, nxt, cfg) > boundary, hold_attempted=None,
                    next_booking_at=stamp(nxt['start']) if nxt else None)
        save(row, data)
        if now >= boundary - HOLD_AT and now < boundary:
            grant_hold(row, now, cfg, decision(row))


def after_delay(info):
    """Post-commit: tell the next gamer and staff screens; warn the owner near the limit."""
    if not info or info.get('replay'):
        return
    from app.services.websocket_service import socketio
    vendor_id = info['strikes']['vendor_id']
    try:
        socketio.emit('booking_slots_updated', {'vendor_id': vendor_id, 'console_id': info['console_id']},
                      room=f'vendor_{vendor_id}')
        if info.get('user_id'):
            socketio.emit('booking.delayed', {'vendor_id': vendor_id, 'booking_id': info['booking_id'],
                          'minutes': info['minutes'], 'start_at': info['new_start_at'], 'end_at': info['new_end_at'],
                          'message': 'Your booking now starts a little later. You still get your full time.'},
                          room=f"cafe-user:{info['user_id']}", namespace='/cafe-gamer')
    except Exception:
        current_app.logger.exception('Delay notification emit failed booking=%s', info.get('booking_id'))
    try:
        _email_gamer(info, vendor_id)
    except Exception:
        current_app.logger.exception('Delay email to gamer failed booking=%s', info.get('booking_id'))
    try:
        _notify_gamer_app(info, vendor_id)
    except Exception:
        current_app.logger.exception('Delay push to gamer failed booking=%s', info.get('booking_id'))
    if info.get('warn_owner'):
        try:
            _email_owner(info, vendor_id)
        except Exception:
            current_app.logger.exception('Delay strike warning email failed vendor=%s', vendor_id)


def _clock12(value):
    return value.strftime('%I:%M %p').lstrip('0')


def delay_push_content(info, cafe_name):
    """Title, body and FCM data for the gamer app (HFG-frontend handles type booking_delayed)."""
    start, end = info['local_start'], info['local_end']
    original = start - timedelta(minutes=int(info['minutes']))
    duration = int((end - start).total_seconds() // 60)
    title = 'Your booking time moved'
    body = (f"Your {_clock12(original)} slot at {cafe_name} now starts at {_clock12(start)}. "
            f"You keep your full {duration} minutes.")
    data = {'type': 'booking_delayed', 'booking_id': info['booking_id'], 'vendor_id': info['strikes']['vendor_id'],
            'minutes': info['minutes'], 'start_at': info['new_start_at'], 'end_at': info['new_end_at'],
            'original_start_at': info['old_start_at'], 'cafe_name': cafe_name, 'route': 'bookings'}
    return title, body, data


def _notify_gamer_app(info, vendor_id):
    from app.services.demo_mode import side_effects_blocked
    if not info.get('user_id') or side_effects_blocked(vendor_id):
        return
    from app.models.vendor import Vendor
    from app.services import gamer_push
    title, body, data = delay_push_content(info, _cafe_name(db.session.get(Vendor, vendor_id)))
    gamer_push.save_notification(info['user_id'], 'booking_delayed', info['booking_id'], title, body)
    gamer_push.push(info['user_id'], title, body, data)


def _cafe_name(vendor):
    return getattr(vendor, 'public_name', None) or getattr(vendor, 'cafe_name', None) or 'your cafe'


def _send(key_name, recipient, context, template):
    from app.services import hash_mail
    override = None if hash_mail.load_template(key_name) else template
    hash_mail.send_template(key_name, [recipient], context, override=override, background=True)


def _email_gamer(info, vendor_id):
    from app.services.demo_mode import side_effects_blocked
    if side_effects_blocked(vendor_id):
        return
    if not info.get('user_id'):
        return
    email = db.session.execute(text("""SELECT email FROM contact_info WHERE parent_id=:uid AND parent_type='user'
        AND email IS NOT NULL ORDER BY id DESC LIMIT 1"""), {'uid': int(info['user_id'])}).scalar()
    if not email:
        return
    from app.models.vendor import Vendor
    vendor = db.session.get(Vendor, vendor_id)
    start, end = info['local_start'], info['local_end']
    context = {'gamer_name': _gamer_name(info['user_id']), 'cafe_name': _cafe_name(vendor),
               'console': _console_name(info['console_id']), 'new_start': start.strftime('%I:%M %p').lstrip('0'),
               'new_end': end.strftime('%I:%M %p').lstrip('0'), 'booked_date': start.strftime('%d %b %Y'),
               'minutes': info['minutes'], 'duration': int((end - start).total_seconds() // 60)}
    _send('gamer.booking_delayed', email, context, {
        'name': 'Booking pushed back a few minutes (gamer)', 'category': 'transactional',
        'subject': 'Your booking at {{cafe_name}} now starts at {{new_start}}',
        'preheader': 'You still get your full {{duration}} minutes.',
        'blocks': [
            {'type': 'heading', 'text': 'Your start time moved by {{minutes}} min', 'level': 1},
            {'type': 'text', 'text': 'Hello {{gamer_name}},\n\nThe gamer before you needed a few more minutes. '
                                     'Your session now starts at {{new_start}} and ends at {{new_end}}, so you '
                                     'still get your full {{duration}} minutes. Sorry for the wait.'},
            {'type': 'details', 'rows': [{'label': 'Cafe', 'value': '{{cafe_name}}'},
                                         {'label': 'Date', 'value': '{{booked_date}}'},
                                         {'label': 'New time', 'value': '{{new_start}} to {{new_end}}', 'highlight': True}]},
        ]})


def _email_owner(info, vendor_id):
    from app.models.vendor import Vendor
    vendor = db.session.get(Vendor, vendor_id)
    account = getattr(vendor, 'account', None)
    contact = getattr(vendor, 'contact_info', None)
    recipient = getattr(account, 'email', None) or getattr(contact, 'email', None)
    if not recipient:
        return
    strikes = info['strikes']
    context = {'cafe_name': _cafe_name(vendor), 'count': strikes['count'], 'limit': strikes['limit'],
               'window_days': strikes['window_days'],
               'status_line': 'Pushing gamers back is now paused for your cafe.' if strikes['blocked'] else
               'One more push will pause this option for your cafe.'}
    _send('cafe.delay_strike_warning', recipient, context, {
        'name': 'Delay strike warning (cafe)', 'category': 'transactional',
        'subject': '{{cafe_name}}: {{count}} of {{limit}} delay strikes used',
        'preheader': '{{status_line}}',
        'blocks': [
            {'type': 'heading', 'text': 'Booked gamers are being kept waiting', 'level': 1},
            {'type': 'text', 'text': 'Your staff pushed a booked gamer back {{count}} times in the last '
                                     '{{window_days}} days (limit {{limit}}). {{status_line}}\n\nEnd sessions on '
                                     'time or extend only when the PC is free, so gamers who booked start on time.'},
        ]})


# ----------------------------------------------------------------- super admin

def _validate(data, cafe):
    clean = {}
    for name in STRIKE_FIELDS:
        if name not in data:
            continue
        value = data[name]
        if value is None:
            if not cafe and name != 'warn_at':
                raise CafeError(f'{name} is required for the global policy')
            clean[name] = None
            continue
        if name == 'action_at_limit':
            if value not in ACTIONS:
                raise CafeError('action_at_limit must be block_delays or block_delays_and_flag')
        else:
            low, high = STRIKE_LIMITS[name]
            if type(value) is not int or not low <= value <= high:
                raise CafeError(f'{name} must be a whole number from {low} to {high}')
        clean[name] = value
    return clean


def policy_row(vendor_id):
    row = db.session.get(DelayStrikePolicy, vendor_id)
    if not row:
        return None
    return {**{name: getattr(row, name) for name in STRIKE_FIELDS}, 'vendor_id': row.vendor_id, 'note': row.note,
            'updated_by': row.updated_by, 'updated_at': stamp(row.updated_at)}


def save_policy(vendor_id, data, actor_name):
    if not isinstance(data, dict):
        raise CafeError('Supply a JSON object')
    cafe = bool(vendor_id)
    clean = _validate(data, cafe)
    row = db.session.get(DelayStrikePolicy, vendor_id)
    if not row:
        if cafe:
            from app.models.vendor import Vendor
            if not db.session.get(Vendor, vendor_id):
                raise CafeError('Cafe not found', 404)
        row = DelayStrikePolicy(vendor_id=vendor_id)
        db.session.add(row)
    for name, value in clean.items():
        setattr(row, name, value)
    if 'note' in data:
        row.note = str(data.get('note') or '').strip()[:500] or None
    row.updated_by = str(actor_name or 'Hash admin')[:120]
    row.updated_at = datetime.utcnow()
    db.session.flush()
    merged = effective_policy(vendor_id)
    if data.get('warn_at') is not None and int(data['warn_at']) > int(merged['max_strikes']):
        raise CafeError('warn_at cannot be above max_strikes')
    return policy_row(vendor_id)


def delete_override(vendor_id):
    if not vendor_id:
        raise CafeError('The global policy cannot be deleted')
    row = db.session.get(DelayStrikePolicy, vendor_id)
    if row:
        db.session.delete(row)
    return True


def _vendor_names(ids):
    from app.models.vendor import Vendor
    names = {}
    if ids:
        for vendor in Vendor.query.filter(Vendor.id.in_(list(ids))).all():
            names[vendor.id] = {'cafe_name': getattr(vendor, 'cafe_name', None),
                                'display_name': getattr(vendor, 'display_name', None)}
    return names


def admin_overview():
    base = policy_row(0) or {}
    overrides = [policy_row(r.vendor_id) for r in DelayStrikePolicy.query.filter(DelayStrikePolicy.vendor_id != 0)
                 .order_by(DelayStrikePolicy.vendor_id).all()]
    names = _vendor_names({o['vendor_id'] for o in overrides})
    for item in overrides:
        item.update(names.get(item['vendor_id'], {}))
    return {'global': {**STRIKE_DEFAULTS, **{k: v for k, v in base.items() if v is not None}},
            'defaults': STRIKE_DEFAULTS, 'overrides': overrides, 'limits': STRIKE_LIMITS, 'actions': list(ACTIONS)}


def admin_cafes(query=None):
    ids = {r[0] for r in db.session.query(DelayStrike.vendor_id).distinct().all()}
    ids |= {r.vendor_id for r in DelayStrikePolicy.query.filter(DelayStrikePolicy.vendor_id != 0).all()}
    names = _vendor_names(ids)
    items = []
    for vid in sorted(ids):
        status = strike_status(vid, recent=0)
        total = DelayStrike.query.filter_by(vendor_id=vid).count()
        last = DelayStrike.query.filter_by(vendor_id=vid).order_by(DelayStrike.created_at.desc()).first()
        item = {**{k: status[k] for k in ('vendor_id', 'count', 'limit', 'window_days', 'blocked', 'flagged',
                                          'warning', 'has_override', 'max_delay_minutes')},
                **names.get(vid, {'cafe_name': None, 'display_name': None}),
                'total': total, 'last_strike_at': stamp(last.created_at) if last else None}
        label = f"{item.get('display_name') or ''} {item.get('cafe_name') or ''} {vid}".lower()
        if query and query.lower() not in label:
            continue
        items.append(item)
    items.sort(key=lambda i: (not i['blocked'], -i['count'], -(i['total'])))
    return items


def admin_cafe(vendor_id):
    status = strike_status(vendor_id, recent=0)
    since = utcnow() - timedelta(days=status['window_days'])
    rows = DelayStrike.query.filter_by(vendor_id=vendor_id).order_by(DelayStrike.created_at.desc()).limit(200).all()
    names = _vendor_names({vendor_id}).get(vendor_id, {})
    return {'cafe': {'vendor_id': vendor_id, **names}, 'status': status, 'policy': effective_policy(vendor_id),
            'override': policy_row(vendor_id), 'strikes': [serialize_strike(r, since) for r in rows]}


def forgive(strike_id, reason, actor_name):
    reason = str(reason or '').strip()
    if not 3 <= len(reason) <= 500:
        raise CafeError('A reason of 3–500 characters is required')
    row = DelayStrike.query.filter_by(id=str(strike_id)).with_for_update().first()
    if not row:
        raise CafeError('Strike not found', 404)
    if row.forgiven_at:
        raise CafeError('This strike was already forgiven', 409)
    row.forgiven_at = datetime.utcnow()
    row.forgiven_by = str(actor_name or 'Hash admin')[:160]
    row.forgive_reason = reason
    db.session.flush()
    return serialize_strike(row)
