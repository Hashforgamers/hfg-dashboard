"""Numbers and switches of the host platform. Hash staff change them in the super admin."""
from datetime import date, datetime, timezone

from app.extension.extensions import db
from app.models.host_platform import TournamentSettings
from app.services.event_service import EventError, _amount, _whole

DEFAULTS = {
    "verification_fee": 999,  # rupees, GST included; 0 turns the fee off
    # Rupees per tournament, GST included, by its number of places. A fixed price for software: never a share of entry fees.
    "platform_fees": [
        {"teams": 16, "free": 0, "paid": 499},
        {"teams": 32, "free": 299, "paid": 999},
        {"teams": 64, "free": 599, "paid": 1999},
        {"teams": 128, "free": 999, "paid": 3499},
        {"teams": 512, "free": 1999, "paid": 6999},
    ],
    "dispute_days": 3,        # how long a team can dispute after the results
    # Only a game registered as an e-sport may have an entry fee and a prize together
    # (Promotion and Regulation of Online Gaming Act 2025, Rules 2026).
    "esports": [],            # [{game, certificate, valid_until}]
}


def get():
    row = db.session.get(TournamentSettings, 1)
    return {**DEFAULTS, **((row.data if row else None) or {})}


def _bands(value):
    from app.services.organizer_tournaments import MAX_TEAMS
    out = []
    for row in value if isinstance(value, list) else []:
        row = row if isinstance(row, dict) else {}
        teams = _whole(row.get("teams"), "platform_fees", "Teams", 2, MAX_TEAMS)
        out.append({"teams": teams, **{k: float(_amount(row.get(k), "platform_fees", "The price")) for k in ("free", "paid")}})
    out.sort(key=lambda r: r["teams"])
    if not out or out[-1]["teams"] != MAX_TEAMS or len({r["teams"] for r in out}) != len(out):
        raise EventError(f"Use each size once, and end with {MAX_TEAMS} teams", "platform_fees")
    return out


def _esports(value):
    out = []
    for row in value if isinstance(value, list) else []:
        game, certificate = (str((row or {}).get(k) or "").strip() for k in ("game", "certificate"))
        if not game or not certificate:
            raise EventError("Each game needs its certificate number", "esports")
        try:
            until = date.fromisoformat(str(row.get("valid_until") or "")).isoformat()
        except ValueError:
            raise EventError("Enter until when the certificate is valid", "esports")
        out.append({"game": game[:64].lower(), "certificate": certificate[:80], "valid_until": until})
    if len({r["game"] for r in out}) != len(out):
        raise EventError("A game is in the list twice", "esports")
    return out


def save(patch, actor):
    data = get()
    if "platform_fees" in patch:
        data["platform_fees"] = _bands(patch["platform_fees"])
    if "verification_fee" in patch:
        data["verification_fee"] = float(_amount(patch["verification_fee"], "verification_fee", "Verification fee"))
    if "dispute_days" in patch:
        data["dispute_days"] = _whole(patch["dispute_days"], "dispute_days", "Days for disputes", 1, 30)
    if "esports" in patch:
        data["esports"] = _esports(patch["esports"])
    row = db.session.get(TournamentSettings, 1) or TournamentSettings(id=1)
    row.data, row.updated_by = data, actor[:160]
    db.session.add(row)
    db.session.commit()
    return data


def is_registered_esport(game, settings=None):
    today = datetime.now(timezone.utc).date().isoformat()
    return any(r["game"] == str(game or "").lower() and r["valid_until"] >= today for r in (settings or get())["esports"])


def for_hosts():
    s = get()
    return {**{k: s[k] for k in ("verification_fee", "platform_fees", "dispute_days")},
            "esports": [r["game"] for r in s["esports"] if is_registered_esport(r["game"], s)]}
