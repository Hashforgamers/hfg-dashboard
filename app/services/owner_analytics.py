"""Owner analytics, smart page hints and the growth coach for one cafe.

Everything is computed from data the cafe already has (transactions, the cafe
wallet ledger, the per-cafe dashboard table, consoles, food orders, reviews,
passes and pricing offers). No new tables.

``load(vendor_id, days)`` reads the database; ``compute(raw)`` is a pure
function over plain dicts so it can be tested without Postgres. Money is in
rupees (float), times are cafe-local (IST).
"""
from __future__ import annotations

import logging
import re
import threading
import time as _time
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta

from sqlalchemy import text

from app.extension.extensions import db
from app.services import owner_analytics_reports as reports

logger = logging.getLogger(__name__)
IST_OFFSET = timedelta(hours=5, minutes=30)
ALLOWED_DAYS = (7, 14, 30, 60, 90, 180)
DEAD_SESSION_STATES = {"cancelled", "canceled", "rejected", "discarded", "no_show", "verification_failed"}
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
LAPSED_MIN_VISITS = 3
LAPSED_AFTER_DAYS = 21
LAPSED_UNTIL_DAYS = 120
CACHE_SECONDS = 300

_cache: dict = {}
_cache_lock = threading.Lock()


# --------------------------------------------------------------------------- helpers

def _round(value, digits=0):
    value = float(value or 0)
    return round(value, digits) if digits else int(round(value))


def _pct(part, whole, digits=1):
    return round(100.0 * float(part) / float(whole), digits) if whole else 0.0


def _change(current, previous):
    """Percent change, or None when there is nothing to compare with."""
    if not previous:
        return None
    return round(100.0 * (float(current) - float(previous)) / float(previous), 1)


def _hour_label(hour):
    hour = int(hour) % 24
    suffix = "AM" if hour < 12 else "PM"
    shown = hour % 12 or 12
    return f"{shown} {suffix}"


def _span_label(start_hour, end_hour):
    return f"{_hour_label(start_hour)}–{_hour_label(end_hour)}"


def _inr(value):
    value = int(round(float(value or 0)))
    sign = "-" if value < 0 else ""
    digits = str(abs(value))
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        digits = ",".join(groups + [tail])
    return f"{sign}₹{digits}"


def _clock_label(value):
    """Opening/closing time as '10:00 AM' text, whatever type the column has."""
    hours = parse_clock(value)
    if hours is None:
        return str(value) if value not in (None, "") else None
    hour, minute = int(hours), int(round((hours - int(hours)) * 60))
    return f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"


def to_json_safe(value):
    """Plain JSON types only: dates/times become ISO text, Decimals floats."""
    from decimal import Decimal
    if isinstance(value, dict):
        return {str(k): to_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_json_safe(v) for v in value]
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, Decimal):
        return float(value)
    return value


def parse_clock(value):
    """'10:00 AM', '10 am', '22:00', '9:30pm' -> hours as float, or None."""
    if value is None:
        return None
    if isinstance(value, time):
        return value.hour + value.minute / 60.0
    raw = str(value).strip().lower().replace(".", "")
    match = re.match(r"^(\d{1,2})(?::(\d{2}))?(?::\d{2})?\s*(am|pm)?$", raw)
    if not match:
        return None
    hour, minute, meridiem = int(match.group(1)), int(match.group(2) or 0), match.group(3)
    if meridiem == "pm" and hour < 12:
        hour += 12
    if meridiem == "am" and hour == 12:
        hour = 0
    if hour > 24 or minute > 59:
        return None
    return (hour % 24) + minute / 60.0


def open_hours(opening, closing):
    """Hours of the day the cafe is open (set of ints) and hours per day."""
    start, end = parse_clock(opening), parse_clock(closing)
    if start is None or end is None or start == end:
        return set(range(24)), 24.0
    length = (end - start) % 24
    hours = {int(start + i) % 24 for i in range(int(length + 0.999))}
    return hours, length


def _session_hours(start, end):
    """Yield (hour_of_day, fraction_of_hour, day_offset) covered by a session."""
    begin = start.hour + start.minute / 60.0
    finish = end.hour + end.minute / 60.0
    if finish <= begin:
        finish += 24
    cursor = begin
    while cursor < finish - 1e-9:
        nxt = min(finish, int(cursor) + 1)
        yield int(cursor) % 24, nxt - cursor, int(cursor) // 24
        cursor = nxt


# --------------------------------------------------------------------------- loading

def _exists(table):
    return bool(db.session.execute(text("SELECT to_regclass(:t)"), {"t": table}).scalar())


def _discarded_bookings(vendor_id):
    if not _exists("cafe_activity_audit"):
        return []
    return [r[0] for r in db.session.execute(text("""
        SELECT DISTINCT CAST(details->>'booking_id' AS int) FROM cafe_activity_audit
        WHERE vendor_id = :v AND action = 'payment.discarded' AND details->>'booking_id' IS NOT NULL
        -- unless the owner added the bill back
        AND NOT EXISTS (SELECT 1 FROM cafe_activity_audit r WHERE r.vendor_id = :v AND r.action = 'payment.restored'
            AND r.details->>'discard_id' = cafe_activity_audit.id::text)
    """), {"v": vendor_id})]


def load(vendor_id: int, days: int, today: date | None = None) -> dict:
    vendor_id = int(vendor_id)
    today = today or (datetime.utcnow() + IST_OFFSET).date()
    end = today
    start = end - timedelta(days=days - 1)
    prev_start = start - timedelta(days=days)
    # Transactions are stamped in UTC; read one extra UTC day on each side.
    txn_from, txn_to = prev_start - timedelta(days=1), end + timedelta(days=1)

    txns = [dict(r._mapping) for r in db.session.execute(text("""
        SELECT t.id, t.user_id, t.booking_id, t.booking_date, t.booking_time, t.amount,
               COALESCE(t.meals_amount, 0) AS meals_amount, t.source_channel, t.mode_of_payment,
               t.booking_type, t.booked_date, t.original_amount, t.discounted_amount, t.user_name,
               t.initiated_by_staff_name AS staff_name, b.game_id, b.status AS booking_status
        FROM transactions t
        LEFT JOIN bookings b ON b.id = t.booking_id
        WHERE t.vendor_id = :v AND t.booking_date BETWEEN :f AND :t
    """), {"v": vendor_id, "f": txn_from, "t": txn_to})]

    history = [dict(r._mapping) for r in db.session.execute(text("""
        SELECT t.user_id, MIN(t.booking_date) AS first_date, MAX(t.booking_date) AS last_date,
               COUNT(DISTINCT t.booking_date) AS visit_days, COALESCE(SUM(t.amount), 0) AS lifetime
        FROM transactions t
        LEFT JOIN bookings b ON b.id = t.booking_id
        WHERE t.vendor_id = :v AND t.user_id IS NOT NULL
          AND NOT (lower(COALESCE(b.status, '')) = ANY(CAST(:dead AS text[])))
        GROUP BY t.user_id
    """), {"v": vendor_id, "dead": sorted(reports.DEAD_BOOKING_STATES)})]

    first_channel = {}
    for r in db.session.execute(text("""
        SELECT DISTINCT ON (t.user_id) t.user_id, t.source_channel
        FROM transactions t
        WHERE t.vendor_id = :v AND t.user_id IS NOT NULL
        ORDER BY t.user_id, t.booking_date, t.booking_time, t.id
    """), {"v": vendor_id}):
        first_channel[r.user_id] = r.source_channel

    ledger = []
    if _exists("cafe_wallet_ledger"):
        utc_from = datetime.combine(prev_start, time.min) - IST_OFFSET
        utc_to = datetime.combine(end + timedelta(days=1), time.min) - IST_OFFSET
        ledger = [dict(r._mapping) for r in db.session.execute(text("""
            SELECT kind, amount, created_at, user_id, actor_id, actor_name FROM cafe_wallet_ledger
            WHERE vendor_id = :v AND kind IN ('session_collection', 'food_collection')
              AND created_at >= :f AND created_at < :t AND amount <> 0
        """), {"v": vendor_id, "f": utc_from, "t": utc_to})]

    consoles = [dict(r._mapping) for r in db.session.execute(text("""
        SELECT id, console_number, console_type, model_number FROM consoles WHERE vendor_id = :v
    """), {"v": vendor_id})]

    games, game_prices = {}, []
    for r in db.session.execute(text(
            "SELECT id, game_name, single_slot_price FROM available_games WHERE vendor_id = :v ORDER BY id"),
            {"v": vendor_id}):
        games[r.id] = r.game_name
        if r.single_slot_price:
            game_prices.append({"id": r.id, "name": r.game_name, "price": float(r.single_slot_price)})

    sessions, food = [], []
    dash = f"VENDOR_{vendor_id}_DASHBOARD"
    if _exists(dash.lower()) or _exists(dash):
        # The owner discarded these bills: their play time and food must not count either.
        discarded = _discarded_bookings(vendor_id)
        sessions = [dict(r._mapping) for r in db.session.execute(text(f"""
            SELECT d.book_id, d.console_id, d.game_id, d.user_id, d.date, d.start_time, d.end_time,
                   d.book_status, b.status AS booking_status
            FROM {dash} d LEFT JOIN bookings b ON b.id = d.book_id
            WHERE d.date BETWEEN :f AND :t AND NOT (COALESCE(d.book_id, 0) = ANY(CAST(:gone AS int[])))
        """), {"f": prev_start, "t": end, "gone": discarded})]
        food = [dict(r._mapping) for r in db.session.execute(text(f"""
            SELECT m.name, d.date, SUM(e.quantity) AS qty, SUM(e.total_price) AS revenue
            FROM booking_extra_services e
            JOIN extra_service_menus m ON m.id = e.menu_item_id
            JOIN {dash} d ON d.book_id = e.booking_id
            WHERE d.date BETWEEN :f AND :t AND NOT (d.book_id = ANY(CAST(:gone AS int[])))
            GROUP BY m.name, d.date
        """), {"f": prev_start, "t": end, "gone": discarded})]

    timing = db.session.execute(text("""
        SELECT tm.opening_time, tm.closing_time FROM vendors v JOIN timing tm ON tm.id = v.timing_id WHERE v.id = :v
    """), {"v": vendor_id}).first()

    users = {}
    user_ids = list({h["user_id"] for h in history})
    if user_ids:
        for r in db.session.execute(text("""
            SELECT u.id, u.name, ci.phone FROM users u
            LEFT JOIN contact_info ci ON ci.parent_id = u.id AND ci.parent_type = 'user'
            WHERE u.id = ANY(:ids)
        """), {"ids": user_ids}):
            users[r.id] = {"name": r.name, "phone": r.phone}

    reviews = None
    if _exists("cafe_reviews"):
        row = db.session.execute(text("""
            SELECT COUNT(*) AS total, COALESCE(AVG(rating), 0) AS average,
                   COUNT(*) FILTER (WHERE created_at >= :f) AS recent
            FROM cafe_reviews WHERE vendor_id = :v AND status = 'published'
        """), {"v": vendor_id, "f": datetime.combine(start, time.min)}).first()
        reviews = {"total": int(row.total or 0), "average": float(row.average or 0), "recent": int(row.recent or 0)}

    active_passes = _count("SELECT COUNT(*) FROM cafe_passes WHERE vendor_id = :v AND is_active", vendor_id, "cafe_passes")
    active_offers = _count(
        "SELECT COUNT(*) FROM console_pricing_offers WHERE vendor_id = :v AND is_active AND end_date >= :d",
        vendor_id, "console_pricing_offers", d=today)

    return {
        "today": today, "days": days, "start": start, "end": end, "prev_start": prev_start,
        "txns": txns, "history": history, "first_channel": first_channel, "ledger": ledger,
        "consoles": consoles, "games": games, "game_prices": game_prices, "sessions": sessions, "food": food,
        "opening": timing.opening_time if timing else None, "closing": timing.closing_time if timing else None,
        "users": users, "reviews": reviews, "active_passes": active_passes, "active_offers": active_offers,
        "now_hour": _now_hour(), **_load_reports(vendor_id, today),
    }


def _now_hour():
    now = datetime.utcnow() + IST_OFFSET
    return now.hour + now.minute / 60.0


def _optional(sql, params, *tables):
    """Rows of a report that is nice to have: a cafe database without the table simply has none."""
    try:
        with db.session.begin_nested():
            if not all(_exists(t) for t in tables):
                return []
            return [dict(r._mapping) for r in db.session.execute(text(sql), params)]
    except Exception:
        logger.warning("owner analytics: skipped a report", exc_info=True)
        return []


# Transactions are stamped in UTC, except imported history which is already cafe-local.
_LOCAL_STAMP = """((t.booking_date + COALESCE(t.booking_time, TIME '00:00'))
    + CASE WHEN t.source_channel = 'excel_import' THEN INTERVAL '0' ELSE INTERVAL '5 hours 30 minutes' END)"""


def _load_reports(vendor_id, today):
    """Rows for the pulse and the money, food and gamer reports, which look past the selected period."""
    dead = sorted(reports.DEAD_BOOKING_STATES)
    trend_from, log_from = today - timedelta(days=reports.TREND_DAYS), today - timedelta(days=reports.VISIT_LOG_DAYS)
    trend = defaultdict(float)
    for r in _optional(f"""
            SELECT CAST({_LOCAL_STAMP} AS date) AS day, CAST(EXTRACT(HOUR FROM {_LOCAL_STAMP}) AS int) AS hour, SUM(t.amount) AS amount
            FROM transactions t WHERE t.vendor_id = :v AND t.booking_date >= :f GROUP BY 1, 2
            """, {"v": vendor_id, "f": trend_from}, "transactions"):
        trend[(r["day"], r["hour"])] += float(r["amount"] or 0)
    for r in _optional("""
            SELECT CAST(created_at + INTERVAL '5 hours 30 minutes' AS date) AS day,
                   CAST(EXTRACT(HOUR FROM created_at + INTERVAL '5 hours 30 minutes') AS int) AS hour, SUM(amount) AS paise
            FROM cafe_wallet_ledger WHERE vendor_id = :v AND created_at >= :f
              AND kind IN ('session_collection', 'food_collection') GROUP BY 1, 2
            """, {"v": vendor_id, "f": trend_from}, "cafe_wallet_ledger"):
        trend[(r["day"], r["hour"])] += float(r["paise"] or 0) / 100.0
    return {
        "trend": dict(trend),
        "visit_log": _optional(f"""
            SELECT DISTINCT t.user_id, CAST({_LOCAL_STAMP} AS date) AS day
            FROM transactions t LEFT JOIN bookings b ON b.id = t.booking_id
            WHERE t.vendor_id = :v AND t.user_id IS NOT NULL AND t.booking_date >= :f
              AND NOT (lower(COALESCE(b.status, '')) = ANY(CAST(:dead AS text[])))
            """, {"v": vendor_id, "f": log_from, "dead": dead}, "transactions"),
        # Bills for play that is already over and still not paid. Money Hash collects online and
        # gamer credit (its own balance below) are not the desk's to chase.
        "dues": _optional("""
            SELECT t.user_id, t.user_name AS name, SUM(t.amount) AS amount, MIN(t.booked_date) AS since
            FROM transactions t LEFT JOIN bookings b ON b.id = t.booking_id
            WHERE t.vendor_id = :v AND t.amount > 0 AND t.booked_date >= :f AND t.booked_date < :today
              AND lower(COALESCE(t.settlement_status, '')) IN ('pending', 'unpaid', 'due')
              AND lower(COALESCE(t.payment_use_case, '')) NOT IN ('monthly_credit', 'payment_gateway', 'hash_wallet', 'hash_global_pass')
              AND lower(COALESCE(t.mode_of_payment, '')) NOT IN ('payment_gateway', 'gateway', 'online', 'hash_wallet')
              AND NOT (lower(COALESCE(b.status, '')) = ANY(CAST(:dead AS text[])))
            GROUP BY t.user_id, t.user_name
            """, {"v": vendor_id, "f": today - timedelta(days=90), "today": today, "dead": dead}, "transactions"),
        "credit": _optional("""
            SELECT user_id, customer_name AS name, COALESCE(NULLIF(whatsapp_number, ''), phone_number) AS phone, outstanding_amount AS amount
            FROM monthly_credit_accounts WHERE vendor_id = :v AND is_active AND outstanding_amount > 0
            """, {"v": vendor_id}, "monthly_credit_accounts"),
        "desk_food": _optional("""
            SELECT i->>'name' AS name, CAST(s.created_at AT TIME ZONE 'Asia/Kolkata' AS date) AS date,
                   SUM(CAST(i->>'quantity' AS numeric)) AS qty, SUM(CAST(i->>'total_price' AS numeric)) AS revenue
            FROM desk_meal_sales s CROSS JOIN LATERAL jsonb_array_elements(s.items) i
            WHERE s.vendor_id = :v AND s.created_at >= :f GROUP BY 1, 2
            """, {"v": vendor_id, "f": today - timedelta(days=2 * max(ALLOWED_DAYS))}, "desk_meal_sales"),
        "food_returns": _optional("""
            SELECT item_name AS name, CAST(created_at AT TIME ZONE 'Asia/Kolkata' AS date) AS date,
                   -SUM(quantity) AS qty, -SUM(bill_reduced + refunded) AS revenue
            FROM meal_returns WHERE vendor_id = :v AND created_at >= :f GROUP BY 1, 2
            """, {"v": vendor_id, "f": today - timedelta(days=2 * max(ALLOWED_DAYS))}, "meal_returns"),
        "passes_ending": _optional("""
            SELECT up.user_id, cp.name AS pass_name, up.valid_to
            FROM user_passes up JOIN cafe_passes cp ON cp.id = up.cafe_pass_id
            WHERE cp.vendor_id = :v AND up.is_active AND up.valid_to BETWEEN :d AND :e ORDER BY up.valid_to
            """, {"v": vendor_id, "d": today, "e": today + timedelta(days=7)}, "user_passes", "cafe_passes"),
    }


def _count(sql, vendor_id, table, **params):
    try:
        if not _exists(table):
            return None
        return int(db.session.execute(text(sql), {"v": vendor_id, **params}).scalar() or 0)
    except Exception:
        db.session.rollback()
        return None


# --------------------------------------------------------------------------- compute

def _local_stamp(txn):
    if not txn.get("booking_date"):
        return None
    moment = datetime.combine(txn["booking_date"], txn.get("booking_time") or time.min)
    if str(txn.get("source_channel") or "") == "excel_import":
        return moment
    return moment + IST_OFFSET


def _was_played(session):
    return (str(session.get("booking_status") or "").lower() not in DEAD_SESSION_STATES
            and str(session.get("book_status") or "").lower() not in ("discarded", "upcoming")
            and bool(session.get("start_time") and session.get("end_time") and session.get("date")))


def compute(raw: dict) -> dict:
    start, end, prev_start, days = raw["start"], raw["end"], raw["prev_start"], raw["days"]
    today = raw["today"]
    games = raw.get("games") or {}
    users = raw.get("users") or {}

    # ---- money and visits per period
    periods = {"cur": defaultdict(float), "prev": defaultdict(float)}
    visits = {"cur": set(), "prev": set()}
    bookings = {"cur": set(), "prev": set()}
    gamers = {"cur": set(), "prev": set()}
    daily = {start + timedelta(days=i): {"revenue": 0.0, "gaming": 0.0, "fnb": 0.0, "visits": set(), "new": 0}
             for i in range(days)}
    payment_mix, gamer_spend = Counter(), Counter()
    type_revenue = {"cur": Counter(), "prev": Counter()}
    booking_gaming = defaultdict(float)   # booking -> gaming rupees paid in this period
    food_visits, period_txns, period_ledger = set(), [], []

    def bucket(day):
        if start <= day <= end:
            return "cur"
        if prev_start <= day < start:
            return "prev"
        return None

    for txn in raw.get("txns") or []:
        stamp = _local_stamp(txn)
        if stamp is None:
            continue
        key = bucket(stamp.date())
        if key is None:
            continue
        amount = float(txn.get("amount") or 0)
        meals = max(0.0, min(float(txn.get("meals_amount") or 0), amount)) if amount > 0 else 0.0
        p = periods[key]
        p["revenue"] += amount
        p["fnb"] += meals
        p["gaming"] += amount - meals
        uid = txn.get("user_id")
        came = uid is not None and not reports.is_dead(txn.get("booking_status"))
        type_revenue[key][games.get(txn.get("game_id")) or "Other"] += amount - meals
        if came:
            visits[key].add((uid, stamp.date()))
            gamers[key].add(uid)
        if txn.get("booking_id"):
            bookings[key].add(txn["booking_id"])
        if key == "cur":
            d = daily[stamp.date()]
            d["revenue"] += amount
            d["fnb"] += meals
            d["gaming"] += amount - meals
            period_txns.append(dict(txn, day=stamp.date()))
            if txn.get("booking_id"):
                booking_gaming[txn["booking_id"]] += amount - meals
            if came:
                d["visits"].add(uid)
                if meals > 0:
                    food_visits.add((uid, stamp.date()))
            if uid is not None:
                gamer_spend[uid] += amount
            payment_mix[str(txn.get("mode_of_payment") or "other").lower()] += amount

    for entry in raw.get("ledger") or []:
        local = entry["created_at"] + IST_OFFSET
        key = bucket(local.date())
        if key is None:
            continue
        amount = float(entry.get("amount") or 0) / 100.0
        part = "fnb" if entry["kind"] == "food_collection" else "gaming"
        periods[key]["revenue"] += amount
        periods[key][part] += amount
        if key == "cur":
            daily[local.date()]["revenue"] += amount
            daily[local.date()][part] += amount
            period_ledger.append(dict(entry, day=local.date(), rupees=amount))
            if part == "fnb" and (entry.get("user_id"), local.date()) in visits["cur"]:
                food_visits.add((entry["user_id"], local.date()))
            if entry.get("user_id") is not None:
                gamer_spend[entry["user_id"]] += amount

    # ---- gamers: new, returning, retention, lapsed
    history = {h["user_id"]: h for h in raw.get("history") or []}
    new_ids = {uid for uid in gamers["cur"] if uid in history and history[uid]["first_date"] >= start}
    prev_new = {uid for uid in gamers["prev"] if uid in history and prev_start <= history[uid]["first_date"] < start}
    for uid in new_ids:
        first = history[uid]["first_date"]
        if first in daily:
            daily[first]["new"] += 1
    returning_ids = gamers["cur"] - new_ids

    # Did first-timers come back? Only count gamers whose first visit is at least a week old.
    cohort = [h for h in history.values() if start - timedelta(days=60) <= h["first_date"] <= today - timedelta(days=7)]
    came_back = [h for h in cohort if int(h["visit_days"] or 0) >= 2]
    repeat_rate = _pct(len(came_back), len(cohort)) if cohort else None

    freq = Counter()
    for uid in gamers["cur"]:
        n = int(history.get(uid, {}).get("visit_days") or 1)
        freq["1 visit" if n == 1 else "2–3 visits" if n <= 3 else "4–9 visits" if n <= 9 else "10+ visits"] += 1

    lapsed = []
    for h in history.values():
        gap = (today - h["last_date"]).days
        if int(h["visit_days"] or 0) >= LAPSED_MIN_VISITS and LAPSED_AFTER_DAYS <= gap <= LAPSED_UNTIL_DAYS:
            info = users.get(h["user_id"], {})
            lapsed.append({
                "user_id": h["user_id"], "name": info.get("name") or f"Gamer {h['user_id']}",
                "phone": info.get("phone"), "visits": int(h["visit_days"]), "lifetime": _round(h["lifetime"]),
                "last_visit": h["last_date"].isoformat(), "days_away": gap,
            })
    lapsed.sort(key=lambda r: (-r["lifetime"], r["days_away"]))

    regulars = [uid for uid in gamers["cur"] if int(history.get(uid, {}).get("visit_days") or 0) >= 4]
    regular_monthly_spend = (
        _round(sum(gamer_spend.get(uid, 0) for uid in regulars) / len(regulars) * 30 / days) if regulars else None)

    acquisition = Counter()
    channel_names = {"app": "Hash app", "excel_import": "Imported", "kiosk": "PC kiosk", "cafe_wallet": "Walk-in (desk)"}
    for uid in new_ids:
        channel = str(raw.get("first_channel", {}).get(uid) or "").strip().lower()
        acquisition[channel_names.get(channel, "Walk-in (desk)")] += 1

    top_gamers = []
    for uid, spend in gamer_spend.most_common(8):
        info = users.get(uid, {})
        top_gamers.append({"user_id": uid, "name": info.get("name") or f"Gamer {uid}", "spend": _round(spend),
                           "visits": sum(1 for (u, _) in visits["cur"] if u == uid),
                           "lifetime_visits": int(history.get(uid, {}).get("visit_days") or 0)})

    # ---- stations and hours
    consoles = raw.get("consoles") or []
    console_by_id = {c["id"]: c for c in consoles}
    hours_open, hours_per_day = open_hours(raw.get("opening"), raw.get("closing"))
    station_count = max(1, len(consoles))
    weekday_count = Counter((start + timedelta(days=i)).weekday() for i in range(days))
    # A cafe that started a week ago has no empty stations to average for the weeks before that.
    first_play = min((s["date"] for s in raw.get("sessions") or [] if _was_played(s)), default=start)
    use_start = min(max(start, first_play), end)
    use_days = (end - use_start).days + 1
    use_weekdays = Counter((use_start + timedelta(days=i)).weekday() for i in range(use_days))
    prev_days = min(days, max(1, (start - first_play).days))
    heat = defaultdict(float)          # (weekday, hour) -> station-hours
    hour_load = defaultdict(float)     # hour -> station-hours
    station_hours, station_money = defaultdict(float), defaultdict(float)
    heat_money = defaultdict(float)    # (weekday, hour) -> gaming rupees
    station_sessions = Counter()
    type_hours, type_sessions = defaultdict(float), Counter()
    prev_hours = 0.0
    played = []
    for s in raw.get("sessions") or []:
        if not _was_played(s):
            continue
        key = bucket(s["date"])
        if key is None:
            continue
        pieces = list(_session_hours(s["start_time"], s["end_time"]))
        total = sum(fraction for _, fraction, _ in pieces)
        if key == "prev":
            prev_hours += total
            continue
        earned = booking_gaming.get(s.get("book_id"), 0.0)
        for hour, fraction, offset in pieces:
            wd = (s["date"] + timedelta(days=offset)).weekday()
            heat[(wd, hour)] += fraction
            heat_money[(wd, hour)] += earned * fraction / total
            hour_load[hour] += fraction
        played.append(s)
        console = console_by_id.get(s.get("console_id"))
        if console:
            station_hours[console["id"]] += total
            station_money[console["id"]] += earned
        type_hours[games.get(s.get("game_id")) or (console or {}).get("console_type") or "Other"] += total

    # A sitting is one session, however many slots it was booked as.
    sittings = reports.merge_sessions(played)
    for s in sittings:
        console = console_by_id.get(s["console_id"])
        if console:
            station_sessions[console["id"]] += 1
        type_sessions[games.get(s["game_id"]) or (console or {}).get("console_type") or "Other"] += 1

    cur_hours = sum(station_hours.values()) or sum(type_hours.values())
    capacity = station_count * hours_per_day * use_days
    utilization = _pct(cur_hours, capacity)
    prev_utilization = _pct(prev_hours, station_count * hours_per_day * prev_days)

    heatmap = []
    for wd in range(7):
        row = []
        for hour in range(24):
            slots = station_count * use_weekdays[wd]
            row.append(_pct(heat[(wd, hour)], slots, 0) if slots and hour in hours_open else None)
        heatmap.append({"day": WEEKDAYS[wd], "hours": row, "money": [
            _round(heat_money[(wd, hour)] / use_weekdays[wd]) if use_weekdays[wd] and hour in hours_open else None for hour in range(24)]})

    by_hour = [{"hour": h, "label": _hour_label(h), "open": h in hours_open,
                "occupancy": _pct(hour_load[h], station_count * use_days, 0)} for h in range(24)]

    stations = []
    for c in sorted(consoles, key=lambda c: (str(c.get("console_type") or ""), c.get("console_number") or 0)):
        hours = station_hours[c["id"]]
        stations.append({
            "id": c["id"], "name": f"{reports.nice_type(c.get('console_type')) or 'Station'} {c.get('console_number') or ''}".strip(),
            "type": c.get("console_type"), "model": c.get("model_number"), "hours": round(hours, 1),
            "sessions": station_sessions[c["id"]], "utilization": _pct(hours, hours_per_day * use_days),
            "revenue": _round(station_money[c["id"]]), "per_hour": _round(station_money[c["id"]] / hours) if hours >= 1 else None,
        })

    console_types = []
    for label in sorted(set(type_hours) | set(type_revenue["cur"]), key=lambda k: -type_revenue["cur"].get(k, 0)):
        type_stations = [c for c in consoles if (c.get("console_type") or "").lower() in label.lower()] or []
        cap = max(1, len(type_stations)) * hours_per_day * use_days
        earned = type_revenue["cur"].get(label, 0)
        console_types.append({"name": label, "label": reports.nice_type(label), "revenue": _round(earned), "hours": round(type_hours[label], 1),
                              "stations": len(type_stations), "per_hour": _round(earned / type_hours[label]) if type_hours[label] >= 1 else None,
                              "sessions": type_sessions[label], "utilization": _pct(type_hours[label], cap) if type_stations else None})

    # ---- food & drinks
    food_items = Counter()
    food_qty, food_before = Counter(), Counter()
    for f in (raw.get("food") or []) + (raw.get("desk_food") or []) + (raw.get("food_returns") or []):
        if start <= f["date"] <= end:
            food_items[f["name"]] += float(f.get("revenue") or 0)
            food_qty[f["name"]] += int(f.get("qty") or 0)
        elif prev_start <= f["date"] < start:
            food_before[f["name"]] += int(f.get("qty") or 0)
    attach_rate = _pct(len(food_visits), len(visits["cur"])) if visits["cur"] else None

    cur, prev = periods["cur"], periods["prev"]
    visit_count = len(visits["cur"])
    kpis = {
        "revenue": _round(cur["revenue"]), "revenue_change": _change(cur["revenue"], prev["revenue"]),
        "gaming_revenue": _round(cur["gaming"]), "fnb_revenue": _round(cur["fnb"]),
        "fnb_change": _change(cur["fnb"], prev["fnb"]),
        "visits": visit_count, "visits_change": _change(visit_count, len(visits["prev"])),
        "bookings": len(bookings["cur"]), "sessions": len(sittings),
        "gamers": len(gamers["cur"]), "gamers_change": _change(len(gamers["cur"]), len(gamers["prev"])),
        "new_gamers": len(new_ids), "new_gamers_change": _change(len(new_ids), len(prev_new)),
        "returning_gamers": len(returning_ids),
        "avg_spend_per_visit": _round(cur["revenue"] / visit_count) if visit_count else 0,
        "avg_session_hours": round(sum(s["hours"] for s in sittings) / len(sittings), 1) if sittings else 0,
        "utilization": utilization, "utilization_change": round(utilization - prev_utilization, 1) if prev_hours else None,
        "repeat_rate": repeat_rate, "fnb_attach_rate": attach_rate,
        "lapsed_regulars": len(lapsed), "regulars": len(regulars), "stations": len(consoles),
    }

    # The chart compares each day with the same weekday earlier, so weekends sit on weekends.
    # Longer periods than the trend reaches back for go without.
    shift, earlier = 7 * (days // 7), defaultdict(float)
    for (day, _hour), amount in (raw.get("trend") or {}).items():
        earlier[day] += amount
    comparable = days <= 30 and start - timedelta(days=shift) >= today - timedelta(days=reports.TREND_DAYS)

    series = [{"date": d.isoformat(), "label": d.strftime("%d %b"), "weekday": WEEKDAYS[d.weekday()],
               "revenue": _round(v["revenue"]), "gaming": _round(v["gaming"]), "fnb": _round(v["fnb"]),
               "visits": len(v["visits"]), "new_gamers": v["new"],
               "previous": _round(earlier[d - timedelta(days=shift)]) if comparable else None} for d, v in sorted(daily.items())]

    weekday_revenue = defaultdict(float)
    for d, v in daily.items():
        weekday_revenue[d.weekday()] += v["revenue"]
    by_weekday = [{"day": WEEKDAYS[wd], "avg_revenue": _round(weekday_revenue[wd] / weekday_count[wd]) if weekday_count[wd] else 0}
                  for wd in range(7)]

    # ---- the deeper reports
    parts = {key: {**{reports.nice_type(n): v for n, v in type_revenue[key].items()}, "Food & drinks": periods[key]["fnb"]} for key in periods}
    ends = [{"user_id": p["user_id"], "name": (users.get(p["user_id"]) or {}).get("name") or f"Gamer {p['user_id']}",
             "phone": (users.get(p["user_id"]) or {}).get("phone"), "pass_name": p["pass_name"],
             "days_left": (p["valid_to"] - today).days} for p in raw.get("passes_ending") or []]
    once, once_total = reports.first_timers(list(history.values()), users, today)
    busiest, quietest = reports.windows(heatmap, {k: v / use_weekdays[k[0]] for k, v in heat_money.items() if use_weekdays[k[0]]})
    hour_value = cur["gaming"] / cur_hours if cur_hours >= 5 and cur["gaming"] > 0 else None

    result = {
        "period": {"days": days, "from": start.isoformat(), "to": end.isoformat(),
                   "previous_from": prev_start.isoformat(), "previous_to": (start - timedelta(days=1)).isoformat()},
        "opening_hours": {"opening": _clock_label(raw.get("opening")), "closing": _clock_label(raw.get("closing")),
                          "hours_per_day": round(hours_per_day, 1)},
        "kpis": kpis,
        "series": series,
        "by_weekday": by_weekday,
        "by_hour": by_hour,
        "heatmap": heatmap,
        "stations": stations,
        "console_types": console_types,
        "gamers": {
            "new": len(new_ids), "returning": len(returning_ids), "frequency": [
                {"bucket": b, "gamers": freq[b]} for b in ("1 visit", "2–3 visits", "4–9 visits", "10+ visits")],
            "acquisition": [{"channel": k, "gamers": v} for k, v in acquisition.most_common()],
            "top": top_gamers, "lapsed": lapsed[:25], "lapsed_total": len(lapsed),
            "repeat_rate": repeat_rate, "repeat_cohort": len(cohort),
            "cohorts": reports.cohorts(list(history.values()), raw.get("visit_log") or [], today),
            "habits": reports.habits(list(history.values()), raw.get("visit_log") or [], today),
            "segments": reports.segments(list(history.values()), today, {g["user_id"] for g in lapsed}),
            "concentration": reports.concentration(gamer_spend),
            "first_timers": once, "first_timers_total": once_total, "passes_ending": ends[:25],
            "regular_monthly_spend": regular_monthly_spend,
        },
        "fnb": {
            "revenue": _round(cur["fnb"]), "attach_rate": attach_rate,
            "per_visit": _round(cur["fnb"] / visit_count) if visit_count else 0,
            "visits_with_food": len(food_visits),
            "top_items": [{"name": k, "revenue": _round(v), "qty": food_qty[k], "qty_before": food_before[k]} for k, v in food_items.most_common(8) if food_qty[k] > 0],
        },
        "pulse": reports.pulse(raw.get("trend") or {}, today, raw.get("now_hour") or 0),
        "drivers": reports.drivers({"revenue": cur["revenue"], "visits": visit_count, "parts": parts["cur"]},
                                   {"revenue": prev["revenue"], "visits": len(visits["prev"]), "parts": parts["prev"]}),
        "money": reports.money(period_txns, period_ledger, raw.get("dues") or [], raw.get("credit") or [], users, today),
        "session_lengths": reports.session_lengths(sittings),
        "hours": {
            "value_per_hour": None if hour_value is None else _round(hour_value),
            # What filling one more hour in a hundred would bring in 30 days.
            "one_percent_worth": None if hour_value is None else _round(hour_value * station_count * hours_per_day * 30 / 100),
            "busiest": busiest, "quietest": quietest if utilization >= 8 else [],
        },
        "payment_mix": [{"method": k, "amount": _round(v)} for k, v in payment_mix.most_common() if v],
        "reviews": raw.get("reviews"),
        "setup": {"active_passes": raw.get("active_passes"), "active_offers": raw.get("active_offers")},
        "price_list": raw.get("game_prices") or [],
    }
    result["hours"]["busiest"] = [_window(result, w) for w in result["hours"]["busiest"]]
    result["hours"]["quietest"] = [_window(result, w, offer=True) for w in result["hours"]["quietest"]]
    result["insights"] = build_insights(result)
    result["plays"] = build_plays(result)
    return result


# --------------------------------------------------------------------------- insights

def _peak_and_quiet(result, min_len=2):
    """Busiest and quietest open blocks (weekday, start, end, occupancy)."""
    cells = []
    for wd, row in enumerate(result["heatmap"]):
        for hour, value in enumerate(row["hours"]):
            if value is not None:
                cells.append((value, wd, hour))
    if not cells:
        return None, None
    peak = max(cells)
    quiet_blocks = []
    for wd, row in enumerate(result["heatmap"]):
        hours = row["hours"]
        for h in range(24):
            window = [hours[(h + i) % 24] for i in range(min_len + 1)]
            if all(v is not None for v in window):
                quiet_blocks.append((sum(window) / len(window), wd, h, h + min_len + 1))
    quiet = min(quiet_blocks) if quiet_blocks else None
    return peak, quiet


def _quiet_block(result, length=3, min_start=None, max_start=None):
    """Quietest block of `length` open hours, optionally starting inside [min_start, max_start]."""
    best = None
    for wd, row in enumerate(result["heatmap"]):
        hours = row["hours"]
        for h in range(24):
            if (min_start is not None and h < min_start) or (max_start is not None and h > max_start):
                continue
            window = [hours[(h + i) % 24] for i in range(length)]
            if all(v is not None for v in window):
                cand = (sum(window) / length, wd, h, h + length)
                best = cand if best is None or cand < best else best
    return best


def _window(result, block, length=3, offer=False):
    wd, start, occupancy, earned = block
    span = _span_label(start, start + length)
    return {"day": reports.WEEKDAY_NAMES[wd], "window": span, "occupancy": _round(occupancy), "revenue": _round(earned),
            "action": offer_action(result, f"Happy hour {WEEKDAYS[wd]} {span}",
                                   "Discounted play in a quiet window. Created from Hash insights.",
                                   weekday=wd, start_hour=start, end_hour=start + length) if offer else None}


def _round_to(value, step=50, floor=0):
    return max(floor, int(round((value or 0) / step)) * step)


def offer_action(result, name, description, *, weekday=None, start_hour=None, end_hour=None,
                 discount_pct=20, weeks=4, days=None, game_names=None):
    """A ready-to-create pricing offer the dashboard can post to /pricing-offers.

    schedule "weekly": one offer per week on `weekday` between start/end hour (IST).
    schedule "range": one continuous offer from today for `days` days.
    """
    prices = result.get("price_list") or []
    if not prices:
        return None
    wanted = {n.lower() for n in game_names} if game_names else None
    consoles = [{"id": p["id"], "name": p["name"], "price": p["price"],
                 "selected": wanted is None or p["name"].lower() in wanted} for p in prices]
    if not any(c["selected"] for c in consoles):
        for c in consoles:
            c["selected"] = True
    action = {"type": "offer", "label": "Create offer", "name": name[:100], "description": description[:255],
              "discount_pct": discount_pct, "consoles": consoles}
    if days:
        action.update(schedule="range", days=days)
    else:
        action.update(schedule="weekly", weekday=weekday, weekday_label=WEEKDAYS[weekday], weeks=weeks,
                      start=f"{start_hour % 24:02d}:00", end=f"{end_hour % 24:02d}:00",
                      window=_span_label(start_hour, end_hour))
    return action


def pass_action(result):
    k, g = result["kpis"], result["gamers"]
    monthly = g.get("regular_monthly_spend") or (k.get("avg_spend_per_visit") or 0) * 8
    if not monthly:
        return None
    price = _round_to(monthly * 0.85, 50, floor=300)
    hourly = None
    if k.get("avg_spend_per_visit") and k.get("avg_session_hours"):
        hourly = k["avg_spend_per_visit"] / max(k["avg_session_hours"], 0.5)
    return {
        "type": "pass", "label": "Create pass", "name": "Monthly Regular Pass", "pass_mode": "date_based",
        "days_valid": 30, "price": price,
        "description": "Unlimited visits for 30 days. Priced about 15% below what a regular spends in a month.",
        "based_on": _inr(monthly) + " a regular spends a month",
        "hour_option": {"name": "10-Hour Pass", "total_hours": 10, "days_valid": 30,
                        "price": _round_to(hourly * 10 * 0.85, 50, floor=200) if hourly else None},
    }


def build_insights(result):
    k = result["kpis"]
    out = []

    def add(area, tone, title, detail, href=None, money=False, priority=50, action=None):
        out.append({"area": area, "tone": tone, "title": title, "detail": detail, "href": href,
                    "owner_only": money, "priority": priority, "action": action})

    days = result["period"]["days"]
    moved = result["drivers"]
    if k["revenue_change"] is not None:
        up = k["revenue_change"] >= 0
        reason = ""
        if moved:
            by_visits = abs(moved["from_visits"]) >= abs(moved["from_spend"])
            reason = (f" Mostly because of {'more' if moved['from_visits'] > 0 else 'fewer'} visits ({moved['visits_before']} → {moved['visits']})." if by_visits
                      else f" Mostly because gamers spent {'more' if moved['from_spend'] > 0 else 'less'} per visit ({_inr(moved['spend_before'])} → {_inr(moved['spend'])}).")
        add("overview", "good" if up else "warn",
            f"Sales {'up' if up else 'down'} {abs(k['revenue_change']):.0f}% vs the previous {days} days",
            f"{_inr(k['revenue'])} in the last {days} days, {_inr(k['avg_spend_per_visit'])} per visit on average.{reason}",
            "/analytics", money=True, priority=90 if not up else 60)
    owed = result["money"]["to_collect"]
    if owed["total"] > 0:
        add("overview", "warn", f"{_inr(owed['total'])} still to collect",
            f"{owed['gamers']} gamer{'s' if owed['gamers'] != 1 else ''} played and {'have' if owed['gamers'] != 1 else 'has'} not paid yet. "
            "A reminder on the same day works best.", "/analytics?tab=money", money=True, priority=92)
    no_show = result["money"]["lost"]["no_show"]
    if no_show["bookings"] >= 3:
        add("overview", "warn", f"{no_show['bookings']} bookings were no-shows",
            f"About {_inr(no_show['value'])} of play that held a station for nobody. Call ahead, or ask for payment while booking.",
            "/analytics?tab=money", money=True, priority=78)
    given = result["money"]["discounts"]
    if given["share"] >= 10 and given["total"] >= 500:
        add("overview", "tip", f"{given['share']:.0f}% of your sales went in discounts",
            f"{_inr(given['total'])} given away in {days} days. See who gave it and check it was planned.",
            "/analytics?tab=money", money=True, priority=74)
    waiting = result["gamers"]["first_timers_total"]
    if waiting >= 3:
        soon = result["gamers"]["habits"]["days_to_second_visit"]
        add("gamers", "tip", f"{waiting} new gamers came once and haven't returned",
            (f"Those who do return usually come within {soon} day{'s' if soon != 1 else ''}. " if soon else "The first month decides if they become regulars. ")
            + "A short message now is worth it.", "/analytics?tab=gamers", priority=77)
    ending = result["gamers"]["passes_ending"]
    if ending:
        add("passes", "tip", f"{len(ending)} pass{'es end' if len(ending) != 1 else ' ends'} this week",
            "Remind them to renew before it runs out.", "/analytics?tab=gamers", priority=83)
    peak, quiet = _peak_and_quiet(result)
    quiet_offer = None
    if quiet:
        quiet_offer = offer_action(
            result, f"Happy hour {WEEKDAYS[quiet[1]][:3]} {_span_label(quiet[2], quiet[3])}",
            "Discounted play in a quiet window. Created from Hash insights.",
            weekday=quiet[1], start_hour=quiet[2], end_hour=quiet[3])
    if peak and peak[0] >= 80:
        add("stations", "good", f"{WEEKDAYS[peak[1]]} {_hour_label(peak[2])} is {peak[0]:.0f}% full",
            "Your busiest hour. Gamers may be turned away then; a small peak-time price can lift earnings without losing them.",
            "/console-pricing", priority=70)
    if k["stations"] and k["utilization"] < 8 and days >= 7:
        add("stations", "warn", f"Stations are {'only ' + format(k['utilization'], '.0f') if k['utilization'] >= 1 else 'less than 1'}% busy overall",
            f"Across open hours in the last {days} days. Getting new gamers in is the biggest lever right now.",
            "/analytics?tab=growth", priority=86, action=quiet_offer)
    elif quiet and quiet[0] <= 25:
        add("stations", "tip", f"{WEEKDAYS[quiet[1]]} {_span_label(quiet[2], quiet[3])} is quiet ({quiet[0]:.0f}% busy)",
            "A happy-hour offer for this window fills empty seats that otherwise earn nothing.",
            "/console-pricing", priority=75, action=quiet_offer)
    if k["utilization"] and k["stations"]:
        idle = [s for s in result["stations"] if s["sessions"] == 0]
        if idle:
            names = ", ".join(s["name"] for s in idle[:3])
            add("stations", "warn", f"{len(idle)} station{'s' if len(idle) > 1 else ''} had no sessions",
                f"{names}{'…' if len(idle) > 3 else ''} sat unused in the last {days} days. Check they are online and listed in the app.",
                "/gaming", priority=80)
    if k["lapsed_regulars"]:
        add("gamers", "warn", f"{k['lapsed_regulars']} regular{'s' if k['lapsed_regulars'] != 1 else ''} {'haven' if k['lapsed_regulars'] != 1 else 'hasn'}'t come back in 3+ weeks",
            "They visited at least 3 times before. A personal message with a small credit usually brings a few back.",
            "/analytics?tab=gamers", priority=85)
    if k["repeat_rate"] is not None:
        tone = "good" if k["repeat_rate"] >= 40 else "tip"
        add("gamers", tone, f"{k['repeat_rate']:.0f}% of first-time gamers came back",
            "Cafes that give a 'come back this week' offer on the first visit usually see this rise." if tone == "tip"
            else "Good stickiness. Keep first visits smooth and ask happy gamers for a review.",
            "/analytics?tab=growth", priority=65)
    if k["new_gamers"] == 0 and days >= 14:
        add("gamers", "warn", "No new gamers in this period",
            "Put your booking QR poster at the counter and post on Instagram to reach new players.", "/booking-link", priority=88)
    elif k["new_gamers_change"] is not None:
        up = k["new_gamers_change"] >= 0
        add("gamers", "good" if up else "tip",
            f"{k['new_gamers']} new gamers ({'+' if up else ''}{k['new_gamers_change']:.0f}%)",
            "New faces vs the previous period.", "/know-your-gamers", priority=55)
    if k["fnb_attach_rate"] is not None and k["visits"] >= 10:
        if k["fnb_attach_rate"] < 20:
            item = (result["fnb"]["top_items"] or [{}])[0].get("name")
            add("fnb", "tip", f"Only {k['fnb_attach_rate']:.0f}% of visits include food or drinks" if k["fnb_attach_rate"] else "Nobody is buying food or drinks",
                f"Offer a session + {item} combo at the desk." if item else "Add a snack combo and show it at check-in.",
                "/manage-extraservice", priority=60)
        else:
            add("fnb", "good", f"{k['fnb_attach_rate']:.0f}% of visits add food or drinks",
                f"{_inr(k['fnb_revenue'])} from food & drinks this period.", "/manage-extraservice", money=True, priority=40)
    reviews = result.get("reviews") or {}
    if reviews and reviews.get("total", 0) < 10:
        add("reviews", "tip", f"Only {reviews['total']} review{'' if reviews['total'] == 1 else 's'} so far" if reviews.get("total") else "No reviews yet",
            "Gamers pick cafes with more reviews. Ask regulars to rate you in the Hash app after a good session.", "/reviews", priority=50)
    elif reviews and reviews.get("average", 0) and reviews["average"] < 4:
        add("reviews", "warn", f"Average rating is {reviews['average']:.1f}",
            "Reply to low reviews and fix the most-mentioned issue; it shows new gamers you care.", "/reviews", priority=70)
    setup = result.get("setup") or {}
    if setup.get("active_offers") == 0 and quiet:
        add("pricing", "tip", "No pricing offers are running",
            "A time-limited offer on quiet hours is the quickest way to fill seats.", "/console-pricing", priority=58,
            action=quiet_offer)
    if setup.get("active_passes") == 0 and k["regulars"] >= 3:
        add("passes", "tip", f"{k['regulars']} regulars and no passes on sale",
            "Regulars buy monthly or hour passes, which locks in their visits and brings cash upfront.", "/pass", priority=62,
            action=pass_action(result))
    top_types = [t for t in result["console_types"] if t["hours"]]
    if len(top_types) >= 2:
        best = max(top_types, key=lambda t: t["revenue"])
        add("stations", "info", f"{best['label']} earns the most",
            f"{_inr(best['revenue'])} from {best['sessions']} session{'s' if best['sessions'] != 1 else ''} this period."
            + (f" That is {_inr(best['per_hour'])} for every hour played." if best["per_hour"] else ""), "/gaming", money=True, priority=35)
    out.sort(key=lambda i: -i["priority"])
    return out


PAGE_AREAS = {
    "dashboard": ["overview", "stations", "gamers"],
    "transaction": ["overview", "fnb"],
    "gaming": ["stations"],
    "pc-kiosk": ["stations"],
    "console-pricing": ["pricing", "stations"],
    "games": ["stations"],
    "manage-extraservice": ["fnb"],
    "store": ["fnb"],
    "know-your-gamers": ["gamers"],
    "gamers-credit": ["gamers"],
    "pass": ["passes", "gamers"],
    "tournaments": ["gamers", "stations"],
    "reviews": ["reviews"],
    "instagram": ["gamers"],
}


def page_insights(result, page, is_owner, limit=3):
    areas = PAGE_AREAS.get(page)
    if not areas:
        return []
    picked = [i for i in result["insights"] if i["area"] in areas and (is_owner or not i["owner_only"])]
    # Don't point a page at itself.
    picked = [dict(i, href=None if i["href"] and i["href"].split("?")[0] == f"/{page}" else i["href"]) for i in picked]
    return picked[:limit]


# --------------------------------------------------------------------------- growth coach

GOALS = {
    "new": "Get new gamers",
    "return": "Bring gamers back",
    "quiet": "Fill quiet hours",
    "spend": "Raise spend per visit",
}


def build_plays(result):
    k = result["kpis"]
    g = result["gamers"]
    plays = []

    def play(pid, goals, title, why, steps, cta_label, cta_href, impact=None, score=50, action=None):
        plays.append({"id": pid, "goals": goals, "title": title, "why": why, "steps": steps,
                      "cta": {"label": cta_label, "href": cta_href}, "impact": impact, "score": score,
                      "action": action})

    avg = k["avg_spend_per_visit"] or 0
    peak, quiet = _peak_and_quiet(result)
    app_new = sum(a["gamers"] for a in g["acquisition"] if a["channel"] == "Hash app")
    walk_new = sum(a["gamers"] for a in g["acquisition"] if a["channel"] == "Walk-in (desk)")

    # New gamers
    play("qr-poster", ["new"], "Put your booking QR where people see it",
         (f"{k['new_gamers']} new gamers in {result['period']['days']} days"
          + (f", {walk_new} walked in and only {app_new} found you in the app." if walk_new > app_new else ".")),
         ["Print the booking poster from Booking link and stick it at the entrance and counter.",
          "Share the same link on WhatsApp groups of nearby colleges and offices.",
          "Gamers who book through the link land straight in your schedule."],
         "Open booking link", "/booking-link",
         impact="More discoverable for walk-past traffic", score=70 if k["new_gamers"] < 15 else 45)
    play("first-visit-offer", ["new", "return"], "Give every first-timer a reason to come back",
         (f"Only {g['repeat_rate']:.0f}% of first-time gamers came back." if g["repeat_rate"] is not None
          else "Most cafes lose half their first-time gamers after one visit."),
         ["At checkout, give first-time gamers a small credit (for example ₹50) valid for 7 days.",
          "Tell them in person; it feels like a gift, not an ad.",
          "Track it here: the repeat rate on this page should move within a month."],
         "Give gamer credit", "/gamers-credit",
         impact=(f"+{max(1, round(k['new_gamers'] * 0.15))} returning gamers / period ≈ {_inr(max(1, round(k['new_gamers'] * 0.15)) * avg)}"
                 if k["new_gamers"] and avg else None),
         score=85 if (g["repeat_rate"] is not None and g["repeat_rate"] < 40) else 55)
    evening = _quiet_block(result, 3, min_start=17, max_start=21) or quiet
    squad_offer = offer_action(
        result, f"Squad night {WEEKDAYS[evening[1]][:3]} {_span_label(evening[2], evening[3])}",
        "Bring a friend: discounted play on squad night. Created from Hash insights.",
        weekday=evening[1], start_hour=evening[2], end_hour=evening[3], discount_pct=25) if evening else None
    play("bring-a-friend", ["new"], "Run a 'bring a friend' squad night",
         ("Friends of your regulars are the cheapest new gamers you can get."
          + (f" {WEEKDAYS[evening[1]]} {_span_label(evening[2], evening[3])} is your quietest evening." if evening else "")),
         ["Pick your quietest evening and announce: book 2 seats, get the 2nd hour half price.",
          "Post it on Instagram and pin it for the week.",
          "Ask staff to mention it to every regular at check-in."],
         "Create an offer", "/console-pricing", score=60, action=squad_offer)
    play("tournament", ["new", "return"], "Host a small monthly tournament",
         (f"{max(result['console_types'], key=lambda t: t['sessions'])['label']} is your most played setup."
          if result["console_types"] else "Tournaments bring groups who then return for practice."),
         ["Pick one popular game and a quiet weekend afternoon.",
          "Keep the entry fee low and the prize simple (free hours or a pass).",
          "Share the tournament link on Instagram and the poster at the counter."],
         "Plan a tournament", "/tournaments", score=55)
    play("instagram", ["new"], "Post your cafe on Instagram twice a week",
         "Gamers choose cafes they have seen. Setups, high scores and events get the most reach.",
         ["Post a short clip of your setup and a weekly 'top gamer' shout-out.",
          "Add your booking link to the bio.", "Reply to every comment and DM within a day."],
         "Open Instagram", "/instagram", score=50)

    # Bring gamers back
    if g["lapsed_total"]:
        names = ", ".join(r["name"] for r in g["lapsed"][:3])
        play("win-back", ["return"], f"Win back {g['lapsed_total']} regular{'s' if g['lapsed_total'] != 1 else ''} who stopped coming",
             f"{names}{' and others' if g['lapsed_total'] > 3 else ''} visited 3+ times but not in the last 3 weeks.",
             ["Send each a personal WhatsApp: 'We miss you, here's an hour on us this week.'",
              "Add the credit from Gamer Credit so it is ready when they arrive.",
              "Ask what made them stop; fix it if it is something you control."],
             "See the list", "/analytics?tab=gamers",
             impact=f"If 1 in 4 return: ≈ {_inr(max(1, g['lapsed_total'] // 4) * avg * 2)}" if avg else None,
             score=90)
    if k["regulars"] >= 3:
        play("passes", ["return", "spend"], "Sell a monthly pass to your regulars",
             f"{k['regulars']} gamers have visited 4+ times. Passes lock in their visits and bring cash upfront.",
             ["Create a monthly or 10-hour pass priced at about 15% below what a regular spends.",
              "Offer it at the desk to anyone on their 3rd visit.",
              "Remind pass holders when hours are running low."],
             "Create a pass", "/pass", score=75 if (result["setup"] or {}).get("active_passes") == 0 else 45,
             action=pass_action(result))
    play("reviews", ["new", "return"], "Ask happy gamers for a review",
         (f"You have {(result.get('reviews') or {}).get('total', 0)} reviews"
          + (f" averaging {(result.get('reviews') or {}).get('average', 0):.1f}." if (result.get('reviews') or {}).get('total') else ".")),
         ["After a good session, ask the gamer to rate you in the Hash app.",
          "Reply to every review, especially the low ones."],
         "Open reviews", "/reviews", score=65 if (result.get("reviews") or {}).get("total", 0) < 10 else 35)

    # Quiet hours
    if quiet and k["utilization"] >= 8:
        play("happy-hour", ["quiet", "new"], f"Happy hour on {WEEKDAYS[quiet[1]]} {_span_label(quiet[2], quiet[3])}",
             f"Stations are only {quiet[0]:.0f}% busy then. An empty seat earns nothing, so a discount costs you little.",
             ["Create a 20–30% offer for that window, every week.",
              "Target students: post it as 'after-class hour'.",
              "Check this page in 2 weeks; the block should get warmer."],
             "Create the offer", "/console-pricing",
             impact=f"2 extra sessions a week ≈ {_inr(avg * 2 * 4 * 0.75)} / month" if avg else None, score=80,
             action=offer_action(result, f"Happy hour {WEEKDAYS[quiet[1]][:3]} {_span_label(quiet[2], quiet[3])}",
                                 "Discounted play in a quiet window. Created from Hash insights.",
                                 weekday=quiet[1], start_hour=quiet[2], end_hour=quiet[3]))
    if peak and peak[0] >= 80:
        play("peak-pricing", ["spend"], f"Charge a little more at peak ({WEEKDAYS[peak[1]]} {_hour_label(peak[2])})",
             f"You are {peak[0]:.0f}% full then. Gamers who want that slot will pay a small premium.",
             ["Raise the price 10–15% only for your top 2–3 peak hours.",
              "Pair it with the happy-hour offer so the total feels fair."],
             "Adjust pricing", "/console-pricing", score=60)
    used = [t for t in result["console_types"] if t.get("utilization") is not None]
    best_use = max((t["utilization"] for t in used), default=0)
    idle_types = [t for t in used if t["utilization"] < 10 and best_use >= max(10, 2 * t["utilization"])]
    if idle_types:
        t = min(idle_types, key=lambda t: t["utilization"])
        play("underused", ["quiet"], f"Promote your {t['label']} setup",
             f"{t['label']} is only {t['utilization']:.0f}% used.",
             ["Add popular titles for it in the Game Library.", "Run a launch-week offer just for this setup."],
             "Open game library", "/games", score=55,
             action=offer_action(result, f"{t['label']} launch week"[:100],
                                 f"7 days of discounted {t['label']} play. Created from Hash insights.",
                                 days=7, discount_pct=20, game_names=[t["name"]]))

    # Spend per visit
    fnb_rate = result["fnb"]["attach_rate"]
    item = (result["fnb"]["top_items"] or [{}])[0].get("name")
    play("combo", ["spend"], f"Sell a session + {item or 'snack'} combo",
         (f"Only {fnb_rate:.0f}% of visits add food or drinks." if fnb_rate is not None else "Food is the easiest add-on at the desk."),
         ["Create a combo price slightly below buying both separately.",
          "Mention it at check-in: 'Want the combo for ₹X?'",
          "Keep the top item always in stock."],
         "Open food & extras", "/manage-extraservice", score=70 if (fnb_rate is not None and fnb_rate < 20) else 40)
    if k["avg_session_hours"] and k["avg_session_hours"] < 1.5:
        play("longer-sessions", ["spend"], "Nudge gamers to play a bit longer",
             f"The average session is {k['avg_session_hours']} h.",
             ["Price 2 hours slightly better than 2 × 1 hour.",
              "Let the PC kiosk offer an extension before time runs out."],
             "Adjust pricing", "/console-pricing", score=55)

    plays.sort(key=lambda p: -p["score"])
    return plays


# --------------------------------------------------------------------------- cached entry point

def analytics(vendor_id: int, days: int = 30, *, fresh=False):
    days = days if days in ALLOWED_DAYS else 30
    key = (int(vendor_id), days)
    now = _time.time()
    if not fresh:
        with _cache_lock:
            hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    result = to_json_safe(compute(load(vendor_id, days)))
    result["generated_at"] = (datetime.utcnow() + IST_OFFSET).replace(microsecond=0).isoformat()
    with _cache_lock:
        if len(_cache) > 500:
            _cache.clear()
        _cache[key] = (now + CACHE_SECONDS, result)
    return result
