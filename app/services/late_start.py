"""Late check-in: give the gamer the time they booked, when the cafe allows it.

A booking for 8:00-9:00 checked in at 8:13 used to run 8:13-9:00 (47 minutes)
whatever the cafe chose in Settings > Session Timing. ``shift_if_free`` now
moves the window to 8:13-9:13 for as far as the PC, the slot capacity and the
closing time allow; ``keep_end`` (the default) leaves the booked end alone.

The dashboard row is what the PC, the desk and overtime billing all read, so
moving it before the PC is unlocked keeps every clock the same. Price is never
touched. All datetimes here are naive IST and windows are half-open, so a
session may cross midnight.
"""
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from flask import current_app
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.extension.extensions import db
from app.services.pricing_math import slot_window

IST = ZoneInfo('Asia/Kolkata')


def _policy(vendor_id):
    """The cafe's Session Timing row when late arrivals get full time, else None."""
    if db.engine.dialect.name != 'postgresql':
        return None
    from app.services.flex_bookings import _ready
    if not _ready() or not db.session.execute(text("""SELECT to_regclass('vendor_flex_booking_settings') IS NOT NULL
            AND to_regclass('cafe_slot_reservations') IS NOT NULL""")).scalar():
        return None
    return db.session.execute(text("""SELECT allow_past_closing, partial_slot_grace_minutes
        FROM vendor_flex_booking_settings
        WHERE vendor_id=:v AND flex_enabled AND late_arrival_policy='shift_if_free'"""),
        {'v': int(vendor_id)}).mappings().first()


def _details(row):
    value = row['squad_details']
    if isinstance(value, str):
        value = json.loads(value or '{}')
    return value if isinstance(value, dict) else {}


def _base_day(row):
    """The date of the booking's own slot; the window's date once it has moved past midnight."""
    try:
        return date.fromisoformat(str(_details(row).get('booked_date'))[:10])
    except ValueError:
        return row['date']


def _load(vendor_id, booking_ids):
    rows = db.session.execute(text(f"""SELECT d.book_id, d.game_id, d.date, d.start_time, d.end_time,
            b.slot_id, b.squad_details
        FROM VENDOR_{int(vendor_id)}_DASHBOARD d JOIN bookings b ON b.id=d.book_id
        WHERE d.book_id=ANY(:ids) AND d.book_status IN ('current','upcoming') FOR UPDATE OF d, b"""),
        {'ids': booking_ids}).mappings().all()
    windows = []
    for row in rows:
        if None in (row['date'], row['start_time'], row['end_time']):
            return []
        windows.append((*slot_window(row['date'], row['start_time'], row['end_time']), row))
    windows.sort(key=lambda w: w[:2])
    if any(a[1] != b[0] for a, b in zip(windows, windows[1:])):
        return []  # Not one continuous session.
    return windows


def _next_booking_start(vendor_id, console_ids, booking_ids, end, target):
    """Start of the first other booking on these PCs inside [end, target)."""
    from app.services.kiosk_runtime import assigned_consoles
    rows = db.session.execute(text(f"""SELECT d.console_id, d.date, d.start_time, d.end_time, b.squad_details
        FROM VENDOR_{int(vendor_id)}_DASHBOARD d LEFT JOIN bookings b ON b.id=d.book_id
        WHERE d.book_status IN ('upcoming','current') AND NOT d.book_id=ANY(:ids)
          AND d.date BETWEEN :first AND :last AND d.start_time IS NOT NULL AND d.end_time IS NOT NULL"""),
        {'ids': booking_ids, 'first': end.date() - timedelta(days=1), 'last': target.date()}).mappings().all()
    starts = []
    for row in rows:
        reserved = {int(c) for c in _details(row).get('desk_console_ids') or []}
        if not (assigned_consoles(dict(row, squad_details=_details(row))) | reserved) & set(console_ids):
            continue
        left, right = slot_window(row['date'], row['start_time'], row['end_time'])
        if left < target and end < right:
            starts.append(max(left, end))
    return min(starts, default=target)


def _reach(vendor_id, windows, end, target, units, policy):
    """How far past ``end`` the slot schedule lets the session run, and the dated
    slots it would newly use. Slots the visit already holds are free to it."""
    from app.services.flex_bookings import hold_keys
    ids = [int(w[2]['book_id']) for w in windows]
    held = {(_base_day(w[2]), int(w[2]['slot_id'])) for w in windows if w[2]['slot_id']}
    held |= {(r.date, int(r.slot_id)) for r in db.session.execute(text("""SELECT date, slot_id
        FROM cafe_slot_reservations WHERE vendor_id=:v AND session_id=ANY(:keys) AND released_at IS NULL"""),
        {'v': int(vendor_id), 'keys': hold_keys(ids)})}
    rows = db.session.execute(text(f"""SELECT v.date, v.slot_id, v.available_slot, v.is_available, s.start_time, s.end_time
        FROM VENDOR_{int(vendor_id)}_SLOT v JOIN slots s ON s.id=v.slot_id
        WHERE v.vendor_id=:v AND s.gaming_type_id=:g AND v.date BETWEEN :first AND :last
        ORDER BY v.date, v.slot_id FOR UPDATE OF v"""),
        {'v': int(vendor_id), 'g': int(windows[0][2]['game_id']), 'first': end.date() - timedelta(days=1),
         'last': target.date()}).mappings().all()
    # Duplicate rows for one dated window: prefer the held one, then the roomiest.
    best = {}
    for row in rows:
        span = slot_window(row['date'], row['start_time'], row['end_time'])
        room = int(row['available_slot'] or 0) if row['is_available'] else 0
        item = ((row['date'], int(row['slot_id'])) in held, room, row)
        if span not in best or item[:2] > best[span][:2]:
            best[span] = item
    cursor, needed = end, []
    for (left, right), (mine, room, row) in sorted(best.items(), key=lambda entry: entry[0]):
        if right <= end or left >= target:
            continue
        if left > cursor:
            if not policy['allow_past_closing']:
                break  # The slot schedule is the cafe's opening hours.
            cursor = left
        # The session is already inside this slot at its booked end: no new use of it.
        if not mine and left >= end:
            brief = right > target and target - left <= timedelta(minutes=policy['partial_slot_grace_minutes'] or 0)
            if room < units:
                return min(cursor, target), needed
            if not (brief and room > units):
                needed.append((left, row['date'], int(row['slot_id'])))
        cursor = max(cursor, right)
        if cursor >= target:
            return target, needed
    return (target if policy['allow_past_closing'] else min(cursor, target)), needed


def start_from(vendor_id, booking_ids, console_ids, moment=None):
    """Re-time one gamer's back-to-back bookings so play runs from ``moment`` (now)
    for the booked length, or as much of it as fits. Returns the new end, or None
    when nothing moved. The caller holds vendor_lock and commits.

    A problem here never blocks a check-in: the session starts on its booked window.
    """
    vendor_id = int(vendor_id)
    policy = _policy(vendor_id)
    if not policy:
        return None
    from app.services.flex_bookings import hold_key
    from app.services.slot_capacity import booking_units, reserve_slot
    ids = sorted({int(b) for b in booking_ids})
    consoles = sorted({int(c) for c in console_ids if int(c) > 0})
    now = moment or datetime.now(IST).replace(tzinfo=None)
    moment = now.replace(second=0, microsecond=0)
    try:
        with db.session.begin_nested():
            windows = _load(vendor_id, ids)
            if not windows or len(windows) != len(ids):
                return None
            start, end = windows[0][0], windows[-1][1]
            if not start < moment < windows[0][1]:
                return None
            if moment < now and moment + timedelta(minutes=1) < windows[0][1]:
                moment += timedelta(minutes=1)  # Whole-minute windows: do not charge the gamer this minute's seconds.
            db.session.execute(text('SELECT id FROM consoles WHERE id=ANY(:ids) ORDER BY id FOR UPDATE'),
                               {'ids': consoles}).all()
            units = booking_units(_details(windows[0][2])) or 1
            target = _next_booking_start(vendor_id, consoles, ids, end, end + (moment - start))
            if target > end:
                target, needed = _reach(vendor_id, windows, end, target, units, policy)
            if target <= end:
                return None
            shift = target - end
            holder = int(windows[-1][2]['book_id'])
            for left, day, slot_id in needed:
                if left >= target:
                    continue
                reserve_slot(db.session, vendor_id, slot_id, day, units)
                db.session.execute(text("""INSERT INTO cafe_slot_reservations(session_id, vendor_id, date, slot_id, units)
                    VALUES(:key, :v, :day, :slot, :units)
                    ON CONFLICT (session_id, vendor_id, date, slot_id)
                    DO UPDATE SET units=excluded.units, released_at=NULL"""),
                    {'key': hold_key(holder), 'v': vendor_id, 'day': day, 'slot': slot_id, 'units': units})
            # Last booking first: the console guard refuses windows that overlap even for a moment.
            for index in range(len(windows) - 1, -1, -1):
                old_start, old_end, row = windows[index]
                new_start = moment if index == 0 else old_start + shift
                new_end = old_end + shift
                patch = {'late_start': {'booked_start': old_start.isoformat(), 'booked_end': old_end.isoformat()},
                         'booked_date': _base_day(row).isoformat()}
                db.session.execute(text("""UPDATE bookings SET start_at=:s, end_at=:e, duration_minutes=:m, timing_mode='flex',
                        squad_details=COALESCE(CAST(squad_details AS jsonb), '{}'::jsonb) || CAST(:patch AS jsonb)
                    WHERE id=:bid"""),
                    {'s': new_start.replace(tzinfo=IST), 'e': new_end.replace(tzinfo=IST),
                     'm': int((new_end - new_start).total_seconds() // 60), 'patch': json.dumps(patch), 'bid': row['book_id']})
                db.session.execute(text(f"""UPDATE VENDOR_{vendor_id}_DASHBOARD
                    SET date=:day, start_time=:s, end_time=:e WHERE book_id=:bid"""),
                    {'day': new_start.date(), 's': new_start.time(), 'e': new_end.time(), 'bid': row['book_id']})
        return target
    except (DBAPIError, ValueError) as error:
        current_app.logger.warning('Late start kept the booked end vendor=%s bookings=%s: %s', vendor_id, ids, error)
        return None
