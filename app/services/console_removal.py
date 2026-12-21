"""Deleting a gaming station cleanly.

A station that was linked to a PC kiosk (or used at one) has rows that point
at it: its kiosk licence (console_link_sessions), access codes redeemed on it
(kiosk_code_redemptions) and per-station game installs (vendor_games). The old
delete committed slot and type changes first and then failed on those rows,
which left the station hidden from the dashboard (no console type) while it
still held its kiosk licence and its floor-map cell.

Everything here runs inside the caller's transaction and never commits, so a
refused delete changes nothing. Plain SQL, Postgres and SQLite.
"""
from datetime import datetime, timezone

from sqlalchemy import text


class ConsoleRemovalError(ValueError):
    def __init__(self, message, status=409, code="console_in_use"):
        super().__init__(message)
        self.status = status
        self.code = code


def _optional(session, sql, params):
    """Run a statement on a table that may not exist on every database (older schemas, tests)."""
    savepoint = session.begin_nested()
    try:
        result = session.execute(text(sql), params)
        rows = result.fetchall() if result.returns_rows else result.rowcount
        savepoint.commit()
        return rows
    except Exception:
        savepoint.rollback()
        return None


def live_session_on(session, console_id):
    """True while a cafe play session is reserved or running on the station."""
    rows = _optional(session, "SELECT id FROM cafe_play_sessions WHERE console_id = :cid "
                              "AND state IN ('reserved', 'active') LIMIT 1", {"cid": int(console_id)})
    return bool(rows)


def release_console_references(session, vendor_id, console_id):
    """Free the station's kiosk licence and drop rows that would block deleting it.

    Returns the ids of the kiosk links that were closed. Raises
    ConsoleRemovalError when a session is still running on the station.
    """
    console_id, vendor_id = int(console_id), int(vendor_id)
    if live_session_on(session, console_id):
        raise ConsoleRemovalError("A session is running on this station. End it before deleting the station.")
    now = datetime.now(timezone.utc)
    closed = _optional(session, "SELECT id FROM console_link_sessions WHERE console_id = :cid AND status = 'active'",
                       {"cid": console_id}) or []
    if closed:
        session.execute(text(
            "UPDATE console_link_sessions SET status = 'closed', ended_at = :now, close_reason = 'console_deleted' "
            "WHERE console_id = :cid AND status = 'active'"
        ), {"cid": console_id, "now": now})
    # The link rows themselves go with the console (ON DELETE CASCADE); delete them
    # explicitly too so a database created without the cascade does not block the delete.
    _optional(session, "DELETE FROM console_link_sessions WHERE console_id = :cid", {"cid": console_id})
    # Redemptions only stop a code being used on a second station; this station is going away.
    _optional(session, "DELETE FROM kiosk_code_redemptions WHERE console_id = :cid", {"cid": console_id})
    _optional(session, "DELETE FROM vendor_games WHERE console_id = :cid", {"cid": console_id})
    return [row[0] for row in closed]


def blocking_table(error):
    """The table named by a foreign-key violation, for a readable message."""
    diag = getattr(getattr(error, "orig", None), "diag", None)
    return getattr(diag, "table_name", None)
