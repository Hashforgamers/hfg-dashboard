"""Friends who played on someone else's booking.

The Gamers page is built from transactions, and a squad booking has one payer,
so friends are read from booking_squad_members. Only friends with a mobile
number have a gamer account; a name alone shows in the payer's history.
"""
from collections import defaultdict

from sqlalchemy import Date, bindparam, text

_DATES = {"visited_on": Date, "booked_on": Date}


def friend_visits(session, vendor_id, user_id=None):
    """One row per friend per booking at this cafe: user_id, booking_id, visited_on, booked_on.

    A booking the friend also has a transaction on is left out: it already counts as theirs.
    """
    only = "AND m.member_user_id = :user_id" if user_id is not None else ""
    rows = session.execute(text(f"""
        SELECT m.member_user_id AS user_id, m.booking_id AS booking_id,
               -- Food and discounts added after midnight may carry the day before; the play charge has the day played.
               COALESCE(MIN(CASE WHEN lower(COALESCE(t.booking_type, '')) NOT IN
                            ('additional_meals', 'meal_return', 'settlement_waive_off') THEN t.booked_date END),
                        MIN(t.booked_date)) AS visited_on, MIN(t.booking_date) AS booked_on
        FROM booking_squad_members m
        JOIN transactions t ON t.booking_id = m.booking_id AND t.vendor_id = :vendor_id
        WHERE m.member_user_id IS NOT NULL AND NOT m.is_captain {only}
          AND NOT EXISTS (SELECT 1 FROM transactions own WHERE own.booking_id = m.booking_id
                          AND own.vendor_id = :vendor_id AND own.user_id = m.member_user_id)
        GROUP BY m.member_user_id, m.booking_id
    """).columns(**_DATES), {"vendor_id": vendor_id, **({"user_id": user_id} if only else {})})
    return rows.mappings().all()


def players_by_booking(session, booking_ids):
    """booking_id -> [{user_id, name}], main gamer first."""
    ids = sorted({int(b) for b in booking_ids if b})
    players = defaultdict(list)
    if ids:
        for row in session.execute(text("""
            SELECT booking_id, member_user_id, name_snapshot FROM booking_squad_members
            WHERE booking_id IN :ids ORDER BY booking_id, member_position
        """).bindparams(bindparam("ids", expanding=True)), {"ids": ids}):
            if (row.name_snapshot or "").strip():
                players[row.booking_id].append({"user_id": row.member_user_id, "name": row.name_snapshot.strip()})
    return players
