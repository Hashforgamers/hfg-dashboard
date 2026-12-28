"""Taking one station out of service, so nobody can start or book it until it is back.

The choice lives in maintenance_status, which the floor map, QR/kiosk starts and
hfg-booking (services/live_slot_capacity.py) already read. Bookings the station
already has are kept: the cafe moves them itself.
"""
from datetime import date

from sqlalchemy import text

OUT = "Under Maintenance"
IS_OUT = "lower(COALESCE({0}.available_status, '')) LIKE '%maintenance%'"


class StationServiceError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def out_of_service_names(session, console_ids):
    """Names of the given stations that are out of service."""
    if session.execute(text("SELECT to_regclass('maintenance_status')")).scalar() is None:
        return []
    return list(session.execute(text(f"""
        SELECT c.model_number FROM consoles c
        WHERE c.id = ANY(:ids) AND EXISTS (SELECT 1 FROM maintenance_status m WHERE m.console_id=c.id AND {IS_OUT.format('m')})
        ORDER BY c.id
    """), {"ids": [int(c) for c in console_ids]}).scalars())


def refusal(session, console_ids):
    """Why a session cannot start on these stations, or None."""
    names = out_of_service_names(session, console_ids)
    if not names:
        return None
    return f"{', '.join(names)} {'is' if len(names) == 1 else 'are'} out of service. Choose another station."


def set_out_of_service(session, vendor_id, console_id, payload):
    """Save the choice. The caller commits. Returns what the dashboard shows."""
    value = payload.get("out_of_service") if isinstance(payload, dict) else None
    if not isinstance(value, bool):
        raise StationServiceError("Choose whether the station is out of service.")
    vendor_id, console_id = int(vendor_id), int(console_id)
    if not session.execute(text("SELECT 1 FROM consoles WHERE id=:c AND vendor_id=:v FOR UPDATE"),
                           {"c": console_id, "v": vendor_id}).first():
        raise StationServiceError("Station not found at this cafe.", 404)
    status = OUT if value else "Available"
    saved = session.execute(text("UPDATE maintenance_status SET available_status=:s WHERE console_id=:c"),
                            {"s": status, "c": console_id}).rowcount
    if not saved and value:
        session.execute(text("""INSERT INTO maintenance_status(console_id, available_status, condition, last_maintenance, next_maintenance)
            VALUES(:c, :s, 'good', :today, :today)"""), {"c": console_id, "s": status, "today": date.today()})
    if value:
        session.execute(text(f"UPDATE VENDOR_{vendor_id}_CONSOLE_AVAILABILITY SET is_available=FALSE WHERE console_id=:c"),
                        {"c": console_id})
    else:
        # Frees only stations no live session holds.
        from app.services.kiosk_runtime import heal_console_availability
        heal_console_availability(vendor_id)
    kept = session.execute(text(f"""
        SELECT d.book_status, COUNT(*) FROM VENDOR_{vendor_id}_DASHBOARD d LEFT JOIN bookings b ON b.id=d.book_id
        WHERE d.book_status IN ('current', 'upcoming')
          AND (d.console_id=:c OR COALESCE(b.squad_details::jsonb->'assigned_console_ids', '[]'::jsonb) @> to_jsonb(CAST(:c AS integer))
               OR COALESCE(b.squad_details::jsonb->'desk_console_ids', '[]'::jsonb) @> to_jsonb(CAST(:c AS integer)))
        GROUP BY d.book_status"""), {"c": console_id}).all()
    kept = {row[0]: int(row[1]) for row in kept}
    return {"console_id": console_id, "out_of_service": value,
            "in_session": bool(kept.get("current")), "upcoming_bookings": kept.get("upcoming", 0)}
