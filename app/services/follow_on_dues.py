"""What the station floor owes for the rest of a running visit.

Extending a session creates a second booking right after the first. For one gamer it
joins the running session straight away, but for a group it stays 'upcoming' until the
desk ends the session (kiosk_runtime.adopt_follow_on_bookings skips squads). The bill
already counts it (hfg-booking services.early_release._chain), so the floor must too.

Takes the SQLAlchemy session explicitly, like station_map.
"""
from datetime import datetime, timedelta

from sqlalchemy import text


def _span(row):
    start = datetime.combine(row["date"], row["start_time"])
    end = datetime.combine(row["date"], row["end_time"])
    return start, end if end > start else end + timedelta(days=1)


def follow_ons(rows, booking_id):
    """Ids of the 'upcoming' bookings that run on from booking_id without a gap: same gamer, same station."""
    own = [r for r in rows if int(r["book_id"]) == int(booking_id)]
    if not own:
        return set()
    who = (own[0]["user_id"], own[0]["console_id"])
    spans = [(*_span(r), r) for r in rows if (r["user_id"], r["console_id"]) == who]
    start = min(_span(r)[0] for r in own)
    end = max(_span(r)[1] for r in own)
    grew = True
    while grew:
        grew = False
        for begin, finish, _ in spans:
            if begin <= end < finish:
                end, grew = finish, True
            if begin < start <= finish:
                start, grew = begin, True
    return {int(r["book_id"]) for begin, finish, r in spans
            if r["book_status"] == "upcoming" and start <= begin and finish <= end} - {int(booking_id)}


def follow_on_dues(session, vendor_id, booking_by_console):
    """{console_id: rupees} unpaid on the bookings that extend the one running on each console."""
    if not booking_by_console:
        return {}
    table = f"VENDOR_{int(vendor_id)}_DASHBOARD"
    rows = [r for r in session.execute(text(f"""
        SELECT d.book_id, d.user_id, d.console_id, d.date, d.start_time, d.end_time, d.book_status
        FROM {table} d
        WHERE d.book_status IN ('current', 'upcoming')
          AND d.user_id IN (SELECT user_id FROM {table} WHERE book_id = ANY(:ids))
    """), {"ids": sorted(set(booking_by_console.values()))}).mappings().all()
            if r["date"] and r["start_time"] and r["end_time"]]
    found = {cid: follow_ons(rows, bid) for cid, bid in booking_by_console.items()}
    ids = sorted(set().union(*found.values()))
    if not ids:
        return {}
    owed = dict(session.execute(text("""
        SELECT booking_id, SUM(CASE WHEN total_with_tax > 0 THEN total_with_tax ELSE amount END)
        FROM transactions
        WHERE booking_id = ANY(:ids) AND vendor_id = :v AND settlement_status = 'pending'
        GROUP BY booking_id
    """), {"ids": ids, "v": int(vendor_id)}).tuples().all())
    dues = {cid: round(sum(float(owed.get(b) or 0) for b in bids), 2) for cid, bids in found.items()}
    return {cid: due for cid, due in dues.items() if due > 0}
