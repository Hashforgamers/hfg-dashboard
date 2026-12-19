"""Nightly safety net for the public demo cafes (flask demo-cleanup).

Demo tokens cannot write (app/services/demo_mode.py), so this should find
nothing. If activity still reached the demo cafes (DEMO_VENDOR_IDS), it deletes
the activity rows created for them since midnight IST today:

* bookings of the demo cafes (bookings.game_id -> available_games.vendor_id)
  and the rows that hang off them (extras, squad members, the cafe's
  VENDOR_<id>_DASHBOARD rows, booking claims);
* rows with a vendor_id in the activity tables listed in ACTIVITY_TABLES
  (transactions, sessions, ledgers, audit and notification logs).

Setup is never touched: vendors, consoles, games, pricing, slots, the
VENDOR_<id>_SLOT and VENDOR_<id>_CONSOLE_AVAILABILITY tables, staff, passes and
subscriptions are not in the list. Slot availability counters are not restored.

It runs as a dry run (counts only) unless both DEMO_CLEANUP_ENABLED=true and
apply=True. Each table runs in its own savepoint: a table that is missing, has
no vendor_id or creation time, or fails is reported and skipped.
"""
from __future__ import annotations

import os
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.services.demo_mode import demo_vendor_ids

IST = ZoneInfo("Asia/Kolkata")

# Children before parents, so foreign keys hold. Only tables with a vendor_id.
ACTIVITY_TABLES = (
    "cafe_owner_email_outbox",
    "cafe_continuations",
    "cafe_booking_claims",
    "cafe_food_orders",
    "kid_session_credit_links",
    "monthly_credit_ledgers",
    "kiosk_session_credit_ledger",
    "kiosk_session_receipts",
    "kiosk_session_outbox",
    "kiosk_session_notices",
    "kiosk_runtime_mutations",
    "kiosk_extension_quotes",
    "kiosk_extension_segments",
    "kiosk_base_slot_releases",
    "kiosk_runtime_sessions",
    "cafe_delay_strikes",
    "cafe_play_sessions",
    "cafe_slot_reservations",
    "cafe_wallet_ledger",
    "cafe_staff_shifts",
    "cafe_staff_sessions",
    "cafe_activity_audit",
    "pay_at_cafe_notification",
    "pass_redemption_logs",
    "cafe_managed_login_attempts",
    "transactions",
)
BOOKING_CHILD_TABLES = ("booking_extra_services", "booking_squad_members")
TIME_COLUMNS = ("created_at", "started_at", "opened_at", "requested_at", "timestamp", "booked_date")


def cleanup_enabled() -> bool:
    return str(os.getenv("DEMO_CLEANUP_ENABLED", "false")).strip().lower() in {"1", "true", "yes", "y", "on"}


def today_start_utc(now: datetime | None = None) -> datetime:
    """Midnight IST today, as a naive UTC datetime (the tables store UTC)."""
    now = now or datetime.now(timezone.utc)
    midnight_ist = datetime.combine(now.astimezone(IST).date(), time.min, tzinfo=IST)
    return midnight_ist.astimezone(timezone.utc).replace(tzinfo=None)


def _columns(session, table: str) -> set:
    rows = session.execute(text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND lower(table_name) = lower(:t)"
    ), {"t": table}).scalars().all()
    return {str(c).lower() for c in rows}


def _time_column(columns: set):
    return next((c for c in TIME_COLUMNS if c in columns), None)


def run_cleanup(session, apply: bool = False, now: datetime | None = None) -> dict:
    ids = sorted(demo_vendor_ids())
    since = today_start_utc(now)
    report = {"vendor_ids": ids, "since_utc": since.isoformat(), "applied": bool(apply), "tables": {}, "skipped": {}}
    if not ids:
        report["skipped"]["*"] = "DEMO_VENDOR_IDS is empty"
        return report

    def step(name, count_sql, delete_sql, params):
        savepoint = session.begin_nested()
        try:
            count = int(session.execute(text(count_sql), params).scalar() or 0)
            if apply and count:
                session.execute(text(delete_sql), params)
            savepoint.commit()
            report["tables"][name] = count
        except Exception as error:  # noqa: BLE001 - report and keep going
            savepoint.rollback()
            report["skipped"][name] = f"failed: {type(error).__name__}"

    params = {"ids": ids, "since": since}

    # Bookings first: their children and the per-cafe dashboard rows point at them.
    booking_cols = _columns(session, "bookings")
    booking_time = _time_column(booking_cols)
    if booking_time and "game_id" in booking_cols:
        booking_ids_sql = (
            "SELECT b.id FROM bookings b JOIN available_games ag ON ag.id = b.game_id "
            f"WHERE ag.vendor_id = ANY(:ids) AND b.{booking_time} >= :since"
        )
        for child in BOOKING_CHILD_TABLES:
            if "booking_id" in _columns(session, child):
                step(child, f"SELECT COUNT(*) FROM {child} WHERE booking_id IN ({booking_ids_sql})",
                     f"DELETE FROM {child} WHERE booking_id IN ({booking_ids_sql})", params)
            else:
                report["skipped"][child] = "no booking_id column"
        for vendor_id in ids:
            table = f"VENDOR_{int(vendor_id)}_DASHBOARD"
            if "book_id" in _columns(session, table):
                step(table, f"SELECT COUNT(*) FROM {table} WHERE book_id IN ({booking_ids_sql})",
                     f"DELETE FROM {table} WHERE book_id IN ({booking_ids_sql})", params)
        if "booking_id" in _columns(session, "cafe_booking_claims"):
            step("cafe_booking_claims(bookings)",
                 f"SELECT COUNT(*) FROM cafe_booking_claims WHERE booking_id IN ({booking_ids_sql})",
                 f"DELETE FROM cafe_booking_claims WHERE booking_id IN ({booking_ids_sql})", params)
        # Transactions of these bookings go before the bookings themselves.
        if "booking_id" in _columns(session, "transactions"):
            step("transactions(bookings)",
                 f"SELECT COUNT(*) FROM transactions WHERE booking_id IN ({booking_ids_sql})",
                 f"DELETE FROM transactions WHERE booking_id IN ({booking_ids_sql})", params)
        step("bookings", f"SELECT COUNT(*) FROM ({booking_ids_sql}) q",
             f"DELETE FROM bookings WHERE id IN ({booking_ids_sql})", params)
    else:
        report["skipped"]["bookings"] = "no game_id or creation time column"

    for table in ACTIVITY_TABLES:
        cols = _columns(session, table)
        if not cols:
            report["skipped"][table] = "table not found"
            continue
        when = _time_column(cols)
        if "vendor_id" not in cols or not when:
            report["skipped"][table] = "no vendor_id or creation time column"
            continue
        where = f"vendor_id = ANY(:ids) AND {when} >= :since"
        step(table, f"SELECT COUNT(*) FROM {table} WHERE {where}", f"DELETE FROM {table} WHERE {where}", params)

    if apply:
        session.commit()
    else:
        session.rollback()
    return report
