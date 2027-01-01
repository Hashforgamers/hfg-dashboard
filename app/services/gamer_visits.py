"""One line per visit for a gamer's history.

A booking is charged in several transactions (play time, food, extra time, discounts), and extending a
session makes another booking, so the history groups them. Who played when comes from ``playtime_report``.
"""
from __future__ import annotations

from datetime import datetime

from flask import current_app

FOOD = 'additional_meals'
EXTRA_TIME = ('extra', 'kiosk_extension')
UNPAID = ('pending', 'due', 'unpaid')


def _norm(value):
    return str(value or '').strip().lower()


def _details(booking):
    found = getattr(booking, 'squad_details', None)
    return found if isinstance(found, dict) else {}


def group_charges(transactions, same_visit):
    """Transactions of one visit together, in the order given; a sale without a booking stands alone."""
    groups = {}
    for t in transactions:
        key = ('booking', same_visit.get(t.booking_id, t.booking_id)) if t.booking_id else ('sale', t.id)
        groups.setdefault(key, []).append(t)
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
    """The charges of one visit added up: amounts, how it was paid and by whom it was recorded."""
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


def play_visits(vendor_id, booking_ids):
    """({booking id: (time in, time out)}, {booking id: first booking of the same visit}), cafe-local (IST),
    the same as on Transactions. Both are empty when they can't be read: the history must still open."""
    ids = [int(b) for b in booking_ids if b]
    if not ids:
        return {}, {}
    from app.extension.extensions import db
    from app.services import playtime_report
    try:
        raw = playtime_report.load_times(vendor_id, ids, [], datetime.utcnow() + playtime_report.IST_OFFSET)
        return playtime_report.times(raw), playtime_report.visits(raw)
    except Exception as exc:
        db.session.rollback()
        current_app.logger.warning('Gamer visits skipped vendor=%s error=%s', vendor_id, exc)
        return {}, {}
