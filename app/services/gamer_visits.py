"""One line per booking for a gamer's history, with when they really played.

A booking is charged in several transactions (play time, food, extra time, discounts),
so the history groups them. Check-in and check-out come from the PC or TV clock when
Hash kept one (``kiosk_runtime_sessions``), else from the desk: ``assigned_at`` is saved
when staff start the session and ``released_at`` when they end it. Times returned are
cafe-local (IST). None means nobody recorded it.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from sqlalchemy import DateTime, bindparam, inspect, text

IST_OFFSET = timedelta(hours=5, minutes=30)
FOOD = 'additional_meals'
EXTRA_TIME = ('extra', 'kiosk_extension')
UNPAID = ('pending', 'due', 'unpaid')


def _norm(value):
    return str(value or '').strip().lower()


def _details(booking):
    found = getattr(booking, 'squad_details', None)
    return found if isinstance(found, dict) else {}


def _stamp(value, utc=False):
    """An ISO stamp as naive IST, or None. ``utc`` says what a stamp without an offset is in."""
    try:
        moment = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    if moment.tzinfo is not None:
        return (moment - moment.utcoffset()).replace(tzinfo=None) + IST_OFFSET
    return moment + IST_OFFSET if utc else moment


def group_charges(transactions):
    """Transactions of one booking together, in the order given; a sale without a booking stands alone."""
    groups = {}
    for t in transactions:
        groups.setdefault(('booking', t.booking_id) if t.booking_id else ('sale', t.id), []).append(t)
    return list(groups.values())


def visit_day(booking, charges, fallback=None):
    """The day played: the booking's own, else its first charge's. Food added later is asked last,
    because food added after midnight used to be dated by the UTC day."""
    stated = _details(booking).get('booked_date')
    try:
        if stated:
            return datetime.fromisoformat(str(stated)[:10]).date()
    except ValueError:
        pass
    dated = sorted((t for t in charges if t.booked_date), key=lambda t: (_norm(t.booking_type) == FOOD, t.id))
    return dated[0].booked_date if dated else fallback


def bill(charges):
    """The charges of one booking added up: amounts, how it was paid and by whom it was recorded."""
    paying = [t for t in charges if float(t.amount or 0) > 0] or charges
    joined = lambda values: ', '.join(dict.fromkeys(v for v in values if v)) or None
    # Food added later is one charge; food sold with the slot is part of the play charge.
    food = sum(float(t.amount if _norm(t.booking_type) == FOOD else t.meals_amount or 0) for t in charges)
    return {
        'amount': round(sum(float(t.amount or 0) for t in charges), 2),
        'meals_amount': round(food, 2),
        'extra_time_amount': round(sum(float(t.amount or 0) for t in charges if _norm(t.booking_type) in EXTRA_TIME), 2),
        'payment_mode': joined(_norm(t.mode_of_payment) for t in paying),
        'settlement_status': next((t.settlement_status for t in paying if _norm(t.settlement_status) in UNPAID),
                                  paying[0].settlement_status),
        'staff_name': joined(t.initiated_by_staff_name for t in charges),
    }


def _clock_runs(session, vendor_id, user_id, booking_ids):
    """{booking_id: (started, ended)} in IST from the PC/TV clock. ended is None while it runs."""
    if not booking_ids or not inspect(session.connection()).has_table('kiosk_runtime_sessions'):
        return {}
    wanted, runs = set(booking_ids), {}
    rows = session.execute(text("""
        SELECT source_id, booking_ids, started_at, ended_at FROM kiosk_runtime_sessions
        WHERE vendor_id = :v AND source_kind = 'booking' AND (user_id = :u OR source_id IN :ids)
    """).bindparams(bindparam('ids', expanding=True)).columns(started_at=DateTime, ended_at=DateTime),
        {'v': vendor_id, 'u': user_id, 'ids': [str(b) for b in wanted]}).mappings()
    for row in rows:
        others = row['booking_ids']
        if isinstance(others, str):
            others = json.loads(others or '[]')
        bids = {int(b) for b in [row['source_id'], *(others or [])] if str(b).isdigit()}
        start = row['started_at'] + IST_OFFSET
        end = row['ended_at'] + IST_OFFSET if row['ended_at'] else None
        for bid in bids & wanted:
            first, last = runs.get(bid, (start, end))
            runs[bid] = (min(first, start), max(last, end) if last and end else None)
    return runs


def check_times(session, vendor_id, user_id, visits):
    """{booking_id: (check_in, check_out)} as naive IST datetimes.

    ``visits``: [(booking, day, slot_start, slot_end)]. Back-to-back bookings run as one sitting
    with one check-in, so each gets its own part of it: 1-2 and 2-3 meet at 2.
    """
    runs = _clock_runs(session, vendor_id, user_id, [b.id for b, *_ in visits])
    times, spans = {}, []
    for booking, day, start, end in visits:
        details = _details(booking)
        early = details.get('early_release') if isinstance(details.get('early_release'), dict) else {}
        run = runs.get(booking.id)
        began = run[0] if run else _stamp(details.get('assigned_at'), utc=True)
        ended = run[1] if run else _stamp(early.get('ended_at')) or _stamp(details.get('released_at'))
        times[booking.id] = [began, ended]
        if day and start and end:
            opens, closes = datetime.combine(day, start), datetime.combine(day, end)
            spans.append((opens, closes + timedelta(days=1) if closes <= opens else closes, booking))
    spans.sort(key=lambda s: (s[0], s[2].id))
    original = {bid: tuple(pair) for bid, pair in times.items()}
    for _, closes, one in spans:
        for opens, _, two in spans:
            if opens != closes or one.game_id != two.game_id or one.id == two.id:
                continue
            (in_one, out_one), (in_two, _) = original[one.id], original[two.id]
            # Checked in before its own slot began: it ran on from the booking before it.
            if in_one and in_two and in_two < opens:
                times[two.id][0] = opens
                if out_one and out_one > closes:
                    times[one.id][1] = closes
    # Left before this part of the sitting began, so it was not played.
    return {bid: (None, None) if a and b and b <= a else (a, b) for bid, (a, b) in times.items()}
