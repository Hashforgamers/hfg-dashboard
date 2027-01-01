"""The deeper owner reports on the Analytics page.

Pure functions over plain rows (no database, no app imports), used by
``owner_analytics.compute``: the live pulse, why sales moved, money still to
collect, leaks, staff, earnings per station and hour, and gamer retention.
Money is in rupees (float), dates and hours are cafe-local (IST).
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from statistics import median

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
DEAD_BOOKING_STATES = {"cancelled", "canceled", "rejected", "discarded", "no_show", "verification_failed"}
SOURCE_LABELS = {"app": "Hash app", "kiosk": "PC kiosk", "web": "Booking link", "website": "Booking link",
                 "booking_link": "Booking link", "whatsapp": "WhatsApp", "excel_import": "Imported"}
TYPE_LABELS = {"pc": "PC", "vr": "VR", "ps": "PlayStation", "ps4": "PS4", "ps5": "PS5", "xbox": "Xbox"}
# How far back the pulse and the gamer reports look, whatever period is selected.
TREND_DAYS = 130
VISIT_LOG_DAYS = 200
USUAL_WEEKS = 8


def pct(part, whole, digits=1):
    return round(100.0 * float(part) / float(whole), digits) if whole else 0.0


def rupees(value):
    return int(round(float(value or 0)))


def change(current, previous):
    """Percent change, or None when there is nothing to compare with."""
    if not previous or previous < 0:
        return None
    return round(100.0 * (float(current) - float(previous)) / float(previous), 1)


def nice_type(name):
    """'racing_rig' -> 'Racing Rig', 'pc' -> 'PC'; names the cafe typed itself stay as they are."""
    raw = str(name or "").strip()
    if raw.lower() in TYPE_LABELS:
        return TYPE_LABELS[raw.lower()]
    if raw and (raw == raw.lower() or "_" in raw):
        return " ".join(TYPE_LABELS.get(w.lower(), w.capitalize()) for w in raw.replace("_", " ").split())
    return raw


def station_names(consoles):
    """{console id: name}, in the order to list them: the Console Name the cafe set (kept in
    ``model_number``), else its type and number. Stations sharing a name get their number too."""
    def fallback(c):
        return f"{nice_type(c.get('console_type')) or 'Station'} {c.get('console_number') or ''}".strip()

    chosen = {c["id"]: str(c.get("model_number") or "").strip() or fallback(c) for c in consoles}
    used = Counter(name.lower() for name in chosen.values())

    def order(c):
        parts = re.split(r"(\d+)", chosen[c["id"]].lower().replace(" ", ""))   # PC2 before PC10
        return (str(c.get("console_type") or "").lower(), [(p.isdigit(), int(p) if p.isdigit() else 0, p) for p in parts],
                c.get("console_number") or 0)

    return {c["id"]: chosen[c["id"]] if used[chosen[c["id"]].lower()] == 1 or not c.get("console_number")
            else f"{chosen[c['id']]} (#{c['console_number']})" for c in sorted(consoles, key=order)}


def source_label(channel):
    return SOURCE_LABELS.get(str(channel or "").strip().lower(), "Front desk")


def is_dead(status):
    return str(status or "").strip().lower() in DEAD_BOOKING_STATES


# --------------------------------------------------------------------------- how a sale was paid

SCAN_AND_PLAY = "Scan & play"
NOT_FOR_THE_DESK = {"monthly_credit", "payment_gateway", "hash_wallet", "hash_global_pass"}


def payment_key(txn):
    """How a bill was paid, or 'unpaid' while the desk still has to collect it (the rule behind "Who owes you")."""
    mode = str(txn.get("mode_of_payment") or "other").strip().lower()
    if (float(txn.get("amount") or 0) > 0 and str(txn.get("settlement_status") or "").lower() in ("pending", "unpaid", "due")
            and str(txn.get("payment_use_case") or "").lower() not in NOT_FOR_THE_DESK
            and mode not in ("payment_gateway", "gateway", "online", "hash_wallet")):
        return "unpaid"
    return mode


def ledger_method(entry):
    return str(entry.get("method") or "other").strip().lower()


def ledger_staff(entry):
    """The staff member who took this money, or None when a gamer or Hash itself did."""
    name, actor = str(entry.get("actor_name") or "").strip(), str(entry.get("actor_id") or "")
    return name if name and not actor.startswith("gamer-") and actor != "runtime" else None


def lost_bucket(status, kind):
    """'no_show' or 'cancelled' when this bill was lost to one, else None."""
    status = str(status or "").strip().lower()
    if str(kind or "").strip().lower() in REFUND_TYPES:
        return None
    return "no_show" if status == "no_show" else "cancelled" if status in ("cancelled", "canceled", "rejected") else None


# --------------------------------------------------------------------------- sessions

def _span(row):
    start = datetime.combine(row["date"], row["start_time"])
    end = datetime.combine(row["date"], row["end_time"])
    return start, end + timedelta(days=1) if end <= start else end


def merge_sessions(rows):
    """One session per sitting.

    Every booked slot is its own row, so a gamer who plays 2 hours is four
    half-hour rows. Rows that follow on from each other for the same gamer on
    the same station are one session. Returns [{user_id, console_id, game_id, start, end, hours}].
    """
    sittings, open_by_key = [], defaultdict(list)
    for row in sorted(rows, key=lambda r: (_span(r)[0], r.get("book_id") or 0)):
        start, end = _span(row)
        key = (row.get("user_id"), row.get("console_id"), row.get("game_id"))
        current = next((s for s in open_by_key[key] if row.get("user_id") is not None
                        and timedelta(0) <= start - s["end"] <= timedelta(minutes=10)), None)
        if current is None:
            current = {"user_id": key[0], "console_id": key[1], "game_id": key[2], "start": start, "end": end}
            open_by_key[key].append(current)
            sittings.append(current)
        else:
            current["end"] = end
    for s in sittings:
        s["hours"] = (s["end"] - s["start"]).total_seconds() / 3600.0
    return sittings


def session_lengths(sittings):
    buckets = [("Up to 1 h", 1), ("1–2 h", 2), ("2–3 h", 3), ("Over 3 h", 1e9)]
    counts = Counter(next(label for label, top in buckets if s["hours"] <= top + 1e-6) for s in sittings)
    return [{"bucket": label, "sessions": counts[label]} for label, _ in buckets]


# --------------------------------------------------------------------------- pulse

def pulse(trend, today, now_hour):
    """Today, this week and this month against what is usual, from {(day, hour): rupees}."""
    by_day = defaultdict(float)
    for (day, _hour), amount in trend.items():
        by_day[day] += amount
    earning_days = [d for d, amount in by_day.items() if amount > 0]
    first = min(earning_days) if earning_days else None

    def total(start, end):
        return sum(amount for day, amount in by_day.items() if start <= day <= end)

    # Today against the same weekday, counting only what those days had earned by this hour.
    past = [today - timedelta(days=7 * i) for i in range(1, USUAL_WEEKS + 1)]
    past = [d for d in past if first and d >= first]
    by_now = [sum(a for (day, hour), a in trend.items() if day == d and hour < int(now_hour))
              + trend.get((d, int(now_hour)), 0) * (now_hour - int(now_hour)) for d in past]
    enough = len(past) >= 3
    usual_by_now = sum(by_now) / len(past) if enough else None
    usual_total = sum(by_day.get(d, 0) for d in past) / len(past) if enough else None

    week_start = today - timedelta(days=today.weekday())
    week_now = total(week_start, today)
    last_week_same = total(week_start - timedelta(days=7), today - timedelta(days=7))

    month_start = today.replace(day=1)
    prev_end = month_start - timedelta(days=1)
    prev_start = prev_end.replace(day=1)
    same_day = min(prev_end, prev_start + timedelta(days=(today - month_start).days))
    month_now = total(month_start, today)
    next_month = (month_start + timedelta(days=32)).replace(day=1)

    # Month forecast: what is in, plus a usual day (last 4 weeks) for every day still to come.
    forecast = None
    window = [today - timedelta(days=i) for i in range(1, 29)]
    window = [d for d in window if first and d >= first]
    if len(window) >= 14:
        per_weekday = defaultdict(list)
        for d in window:
            per_weekday[d.weekday()].append(by_day.get(d, 0))
        usual = {wd: sum(v) / len(v) for wd, v in per_weekday.items()}
        left = [today + timedelta(days=i) for i in range(1, (next_month - today).days)]
        rest_of_today = max(0.0, usual.get(today.weekday(), 0) - by_day.get(today, 0))
        forecast = month_now + rest_of_today + sum(usual.get(d.weekday(), 0) for d in left)

    best = max(earning_days, key=lambda d: by_day[d]) if earning_days else None
    weeks = []
    for i in range(11, -1, -1):
        start = week_start - timedelta(days=7 * i)
        if first and start + timedelta(days=6) >= first:
            weeks.append({"week": start.isoformat(), "label": start.strftime("%d %b"),
                          "revenue": rupees(total(start, start + timedelta(days=6))), "current": i == 0})
    return {
        "today": {"weekday": WEEKDAY_NAMES[today.weekday()], "revenue": rupees(by_day.get(today, 0)),
                  "usual_by_now": None if usual_by_now is None else rupees(usual_by_now),
                  "usual_total": None if usual_total is None else rupees(usual_total),
                  "yesterday": rupees(by_day.get(today - timedelta(days=1), 0))},
        "week": {"revenue": rupees(week_now), "last_week_same_point": rupees(last_week_same),
                 "change": change(week_now, last_week_same)},
        "month": {"name": today.strftime("%B"), "revenue": rupees(month_now),
                  "last_month_same_point": rupees(total(prev_start, same_day)),
                  "last_month_name": prev_end.strftime("%B"),
                  "last_month_total": rupees(total(prev_start, prev_end)),
                  "change": change(month_now, total(prev_start, same_day)),
                  "forecast": None if forecast is None else rupees(forecast)},
        "best_day": {"date": best.isoformat(), "label": best.strftime("%a, %d %b"), "revenue": rupees(by_day[best])} if best else None,
        "weeks": weeks,
    }


# --------------------------------------------------------------------------- why sales moved

def drivers(cur, prev):
    """Split the change in sales two ways that each add up to the whole change.

    cur/prev: {"revenue", "visits", "parts": {name: rupees}}.
    """
    if prev["revenue"] <= 0 or not prev["visits"] or not cur["visits"]:
        return None
    spend_before, spend_now = prev["revenue"] / prev["visits"], cur["revenue"] / cur["visits"]
    from_visits = (cur["visits"] - prev["visits"]) * spend_before
    parts = [{"name": name, "change": rupees(cur["parts"].get(name, 0) - prev["parts"].get(name, 0))}
             for name in set(cur["parts"]) | set(prev["parts"])]
    return {
        "total": rupees(cur["revenue"] - prev["revenue"]),
        "from_visits": rupees(from_visits), "from_spend": rupees(cur["revenue"] - prev["revenue"] - from_visits),
        "visits": cur["visits"], "visits_before": prev["visits"],
        "spend": rupees(spend_now), "spend_before": rupees(spend_before),
        "parts": sorted([p for p in parts if p["change"]], key=lambda p: -abs(p["change"]))[:6],
    }


# --------------------------------------------------------------------------- money

REFUND_TYPES = {"refund", "credit", "no_show_refund", "no_show_writeoff", "cancellation_fee", "meal_return"}


def money(txns, ledger, dues, credit, users, today):
    """Leaks and who handled the money. txns are this period's rows, each with its local `day`."""
    discount = gross = 0.0
    lost = {"no_show": {}, "cancelled": {}}
    channels = defaultdict(lambda: {"revenue": 0.0, "visits": set()})
    staff = defaultdict(lambda: {"sales": 0.0, "food": 0.0, "discount": 0.0, "bills": set()})
    for t in txns:
        amount = float(t.get("amount") or 0)
        off = max(0.0, float(t.get("discounted_amount") or 0))
        status = str(t.get("booking_status") or "").strip().lower()
        who = (t.get("user_id") or t.get("user_name"), t.get("booked_date") or t["day"])
        if is_dead(status):
            bucket = lost_bucket(status, t.get("booking_type"))
            if bucket:
                worth = max(amount, float(t.get("original_amount") or 0) - off, 0.0)
                lost[bucket][who] = lost[bucket].get(who, 0.0) + worth
            off = 0.0
        channel = channels[source_label(t.get("source_channel"))]
        channel["revenue"] += amount
        if t.get("user_id") is not None and not is_dead(status):
            channel["visits"].add((t["user_id"], t["day"]))
        if amount >= 0:
            discount += off
            gross += amount + off
        name = str(t.get("staff_name") or "").strip()
        if name:
            row = staff[name]
            row["sales"] += amount
            row["food"] += max(0.0, min(float(t.get("meals_amount") or 0), amount))
            row["discount"] += off if amount >= 0 else 0.0
            if amount > 0:
                row["bills"].add(who)
    for entry in ledger:
        name = ledger_staff(entry)
        if name:
            row = staff[name]
            row["sales"] += entry["rupees"]
            row["food"] += entry["rupees"] if entry["kind"] == "food_collection" else 0.0
            row["bills"].add((entry.get("user_id"), entry["day"]))

    owed = []
    for d in dues:
        info = users.get(d.get("user_id")) or {}
        owed.append({"user_id": d.get("user_id"), "name": info.get("name") or d.get("name") or "Walk-in", "phone": info.get("phone"),
                     "amount": rupees(d["amount"]), "days": max(0, (today - d["since"]).days), "kind": "bill"})
    for c in credit:
        info = users.get(c.get("user_id")) or {}
        owed.append({"user_id": c.get("user_id"), "name": c.get("name") or info.get("name") or "Gamer", "phone": c.get("phone") or info.get("phone"),
                     "amount": rupees(c["amount"]), "days": None, "kind": "credit"})
    owed = sorted([o for o in owed if o["amount"] > 0], key=lambda o: -o["amount"])
    return {
        "to_collect": {"total": sum(o["amount"] for o in owed), "gamers": len(owed),
                       "bills": sum(o["amount"] for o in owed if o["kind"] == "bill"),
                       "credit": sum(o["amount"] for o in owed if o["kind"] == "credit"), "list": owed[:25]},
        "discounts": {"total": rupees(discount), "share": pct(discount, gross)},
        "lost": {name: {"bookings": len(rows), "value": rupees(sum(rows.values()))} for name, rows in lost.items()},
        "channels": sorted([{"channel": k, "revenue": rupees(v["revenue"]), "visits": len(v["visits"])}
                            for k, v in channels.items() if v["revenue"] or v["visits"]], key=lambda c: -c["revenue"]),
        "staff": sorted([{"name": k, "sales": rupees(v["sales"]), "bills": len(v["bills"]), "food": rupees(v["food"]),
                          "discount": rupees(v["discount"]),
                          "avg_bill": rupees(v["sales"] / len(v["bills"])) if v["bills"] else 0}
                         for k, v in staff.items()], key=lambda s: -s["sales"])[:15],
    }


# --------------------------------------------------------------------------- earning hours

def windows(heatmap, money_map, length=3, count=3):
    """The busiest and quietest blocks of the week that do not overlap: [(weekday, start, occupancy, rupees)]."""
    blocks = []
    for wd, row in enumerate(heatmap):
        for h in range(24):
            hours = [(h + i) % 24 for i in range(length)]
            values = [row["hours"][x] for x in hours]
            if all(v is not None for v in values):
                blocks.append((sum(values) / length, wd, h, sum(money_map.get((wd, x), 0) for x in hours)))

    def pick(ordered):
        chosen = []
        for occupancy, wd, h, earned in ordered:
            if len(chosen) == count:
                break
            if all(c[0] != wd or min((h - c[1]) % 24, (c[1] - h) % 24) >= length for c in chosen):
                chosen.append((wd, h, occupancy, earned))
        return chosen

    busiest = pick(sorted((b for b in blocks if b[0] >= 1), key=lambda b: (-b[0], -b[3], b[1], b[2])))
    # One quiet block per day: three empty mornings on the same Tuesday are one idea, not three.
    quiet, days = [], set()
    for wd, h, occupancy, earned in ((b[1], b[2], b[0], b[3]) for b in sorted(blocks)):
        if wd not in days and len(quiet) < count:
            quiet.append((wd, h, occupancy, earned))
            days.add(wd)
    return busiest, quiet


# --------------------------------------------------------------------------- gamers

def _month_add(day, months):
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def cohorts(history, visit_log, today, months=5):
    """Of the gamers who first came in a month, the share who came again in each later month."""
    came = defaultdict(set)
    for v in visit_log:
        came[v["user_id"]].add(v["day"].replace(day=1))
    this_month = today.replace(day=1)
    rows = []
    for back in range(months, -1, -1):
        month = _month_add(this_month, -back)
        members = [h["user_id"] for h in history if h["first_date"].replace(day=1) == month]
        if not members:
            continue
        cells = []
        for n in range(1, months + 1):
            later = _month_add(month, n)
            cells.append(None if later > this_month else pct(sum(1 for u in members if later in came[u]), len(members), 0))
        rows.append({"month": month.strftime("%b %Y"), "gamers": len(members), "returned": cells,
                     "partial_index": back - 1 if back else None})
    return rows


def habits(history, visit_log, today):
    """Typical days between visits, and how fast first-timers who do return come back."""
    days = defaultdict(list)
    for v in visit_log:
        days[v["user_id"]].append(v["day"])
    since = today - timedelta(days=VISIT_LOG_DAYS - 2)
    second, gaps = [], []
    for h in history:
        seen = sorted(set(days.get(h["user_id"], [])))
        if len(seen) >= 2 and h["first_date"] >= since:
            second.append((seen[1] - seen[0]).days)
        if len(seen) >= 4:
            gaps.append(median((b - a).days for a, b in zip(seen, seen[1:])))
    return {"days_to_second_visit": int(round(median(second))) if len(second) >= 5 else None,
            "regular_gap_days": int(round(median(gaps))) if len(gaps) >= 3 else None}


def segments(history, today, lapsed_ids):
    """Every gamer in exactly one group, most valuable first."""
    groups = {k: {"gamers": 0, "lifetime": 0.0} for k in ("regular", "new", "occasional", "slipping", "once", "gone")}
    for h in history:
        visits, gap = int(h["visit_days"] or 0), (today - h["last_date"]).days
        if h["user_id"] in lapsed_ids:
            key = "slipping"
        elif visits >= 4 and gap <= 21:
            key = "regular"
        elif (today - h["first_date"]).days <= 30:
            key = "new"
        elif visits == 1:
            key = "once"
        elif gap <= 45:
            key = "occasional"
        else:
            key = "gone"
        groups[key]["gamers"] += 1
        groups[key]["lifetime"] += float(h["lifetime"] or 0)
    total = sum(g["lifetime"] for g in groups.values() if g["lifetime"] > 0)
    labels = {"regular": ("Regulars", "4+ visits, seen in the last 3 weeks"), "new": ("New", "First visit in the last 30 days"),
              "occasional": ("Occasional", "Drop in now and then"), "slipping": ("Slipping away", "3+ visits, not seen for 3+ weeks"),
              "once": ("Came once", "One visit, over a month ago"), "gone": ("Gone quiet", "Not seen for a long time")}
    return [{"key": k, "label": labels[k][0], "hint": labels[k][1], "gamers": g["gamers"],
             "lifetime": rupees(g["lifetime"]), "share": pct(max(0, g["lifetime"]), total, 0)} for k, g in groups.items()]


def concentration(spend):
    """How much of the sales the ten biggest spenders bring, and how many gamers bring half."""
    amounts = sorted((v for v in spend.values() if v > 0), reverse=True)
    total = sum(amounts)
    if len(amounts) < 10:
        return None
    running, half = 0.0, 0
    for amount in amounts:
        running += amount
        half += 1
        if running >= total / 2:
            break
    return {"top10_share": pct(sum(amounts[:10]), total, 0), "half_of_sales_from": half, "gamers": len(amounts)}


def first_timers(history, users, today, limit=25):
    """Came once, 3 to 30 days ago: the moment a message still works."""
    rows = []
    for h in history:
        gap = (today - h["last_date"]).days
        if int(h["visit_days"] or 0) == 1 and 3 <= gap <= 30:
            info = users.get(h["user_id"]) or {}
            rows.append({"user_id": h["user_id"], "name": info.get("name") or f"Gamer {h['user_id']}", "phone": info.get("phone"),
                         "lifetime": rupees(h["lifetime"]), "days_away": gap})
    rows.sort(key=lambda r: (not r["phone"], r["days_away"]))
    return rows[:limit], len(rows)
