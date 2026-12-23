"""Gamers the Front Desk saved before they play: hfg-booking keeps one row per cafe in cafe_member_profiles."""
from sqlalchemy import Date, inspect, text

_ready = False


def saved_gamers(session, vendor_id, user_id=None):
    """user_id -> {phone, email, added_on} for this cafe. Empty until hfg-booking's SQL has created the table."""
    global _ready
    if not _ready:
        _ready = inspect(session.connection()).has_table("cafe_member_profiles")
        if not _ready:
            return {}
    only = "AND user_id = :user_id" if user_id is not None else ""
    rows = session.execute(text(f"""SELECT user_id, phone, email, CAST(created_at AS date) AS added_on
        FROM cafe_member_profiles WHERE vendor_id = :vendor_id {only}""").columns(added_on=Date),
        {"vendor_id": vendor_id, **({"user_id": user_id} if only else {})})
    return {row.user_id: {"phone": row.phone, "email": row.email, "added_on": row.added_on} for row in rows}
