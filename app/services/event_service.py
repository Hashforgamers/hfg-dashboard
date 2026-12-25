import os
from urllib.parse import urlsplit
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from app.extension.extensions import db
from app.models.event import Event, EventStatus
from app.models.registration import Registration
from app.models.tournamentMatch import TournamentMatch
from app.models.tournamentStage import TournamentStage
from app.models.winner import Winner


TERMINAL_STATUSES = {EventStatus.DRAFT, EventStatus.COMPLETED, EventStatus.CANCELED}
# Brackets run late. A tournament without published results stays "ongoing" this long after its
# planned end, so staff can finish the matches and publish the winners.
OVERRUN = timedelta(hours=12)

FORMATS = {"single_elimination", "points_table"}
PRIZE_SOURCES = {"cafe", "sponsor"}
MAX_TEAMS = 128
MAX_SPONSORS = 6
MAX_TEAM_SIZE = 20

_DATES = ("start_at", "end_at", "registration_deadline", "check_in_starts_at", "check_in_ends_at")
_TEXT = {"title": 200, "description": 5000, "match_rules": 10000, "region": 80, "server": 80,
         "sponsor_name": 120, "game": 64, "veto_mode": 64, "banner_image_url": 2000,
         "banner_public_id": 500, "qr_code_url": 2000}
_BOOLS = ("allow_solo", "allow_individual", "visibility")
EDITABLE = set(_DATES) | set(_TEXT) | set(_BOOLS) | {
    "registration_fee", "prize_pool", "prize_breakdown", "prize_source", "sponsors", "format", "map_pool", "status",
    "team_size", "min_team_size", "max_team_size", "capacity_team", "capacity_player", "payment_mode"}
# Changing these after teams entered would break entries or a bracket that already exists.
LOCKED_WITH_ENTRIES = {"registration_fee", "team_size", "payment_mode"}
LOCKED_WITH_BRACKET = {"format"}


class EventError(ValueError):
    """A request the host can fix. ``field`` lets the dashboard mark the input."""

    def __init__(self, message, field=None, code="invalid", status=400):
        super().__init__(message)
        self.field, self.code, self.status = field, code, status

    def payload(self):
        return {"error": str(self), "field": self.field, "code": self.code}


def _as_aware_datetime(value):
    if value is None or isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    else:
        raise ValueError("not a date")
    if parsed and parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _amount(value, field, label):
    try:
        amount = Decimal(str(value if value not in (None, "") else 0))
    except InvalidOperation:
        raise EventError(f"{label} must be a number", field)
    if not amount.is_finite() or amount < 0 or amount > Decimal("9999999"):
        raise EventError(f"{label} must be 0 or more", field)
    return amount.quantize(Decimal("0.01"))


def _whole(value, field, label, low, high):
    try:
        if isinstance(value, bool) or Decimal(str(value)) != int(Decimal(str(value))):
            raise ValueError
        number = int(Decimal(str(value)))
    except (ValueError, InvalidOperation, OverflowError):
        raise EventError(f"{label} must be a whole number", field)
    if not low <= number <= high:
        raise EventError(f"{label} must be between {low} and {high}", field)
    return number


def _prizes(value):
    """[{rank, label, amount}] in rank order. ``amount`` is 0 for a prize that is not cash."""
    if value in (None, ""):
        return []
    if not isinstance(value, list) or len(value) > 10:
        raise EventError("Add up to 10 prizes", "prize_breakdown")
    out = []
    for index, row in enumerate(value, start=1):
        if not isinstance(row, dict):
            raise EventError("Each prize needs a position", "prize_breakdown")
        amount = _amount(row.get("amount"), "prize_breakdown", "Prize amount")
        label = str(row.get("label") or "").strip()[:120]
        if not amount and not label:
            continue
        out.append({"rank": _whole(row.get("rank", index), "prize_breakdown", "Prize position", 1, 100),
                    "label": label, "amount": float(amount)})
    if len({p["rank"] for p in out}) != len(out):
        raise EventError("Two prizes have the same position", "prize_breakdown")
    return sorted(out, key=lambda p: p["rank"])


def _web_address(value, label):
    """https address or "". A host types "brand.com", so a missing scheme becomes https."""
    text = str(value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    try:
        parts = urlsplit(text)
        host = parts.hostname or ""
        parts.port
    except ValueError:
        host = ""
    if (not host or parts.scheme not in {"http", "https"} or "." not in host or parts.username is not None
            or len(text) > 500 or any(c.isspace() or c in '<>"\\' for c in text)):
        raise EventError(f"{label} must be a web address like https://brand.com", "sponsors")
    return "https" + text[len(parts.scheme):]


def _sponsors(value):
    """[{name, logo_url, url, presenter}]; the presenting brand comes first."""
    if value in (None, ""):
        return []
    if not isinstance(value, list) or len(value) > MAX_SPONSORS:
        raise EventError(f"Add up to {MAX_SPONSORS} sponsors", "sponsors")
    out = []
    for row in value:
        if not isinstance(row, dict) or not str(row.get("name") or "").strip():
            raise EventError("Each sponsor needs a name", "sponsors")
        name = " ".join(str(row["name"]).split())
        if len(name) > 80:
            raise EventError("Use at most 80 characters for a sponsor's name", "sponsors")
        out.append({"name": name, "logo_url": _web_address(row.get("logo_url"), "The logo"),
                    "url": _web_address(row.get("url"), f"The website of {name}"), "presenter": bool(row.get("presenter"))})
    if len({s["name"].lower() for s in out}) != len(out):
        raise EventError("Two sponsors have the same name", "sponsors")
    if sum(s["presenter"] for s in out) > 1:
        raise EventError("Only one brand can present the tournament", "sponsors")
    return sorted(out, key=lambda s: not s["presenter"])


def _owner(host):
    """Filter for the tournaments of one host: a cafe's id, or {"organizer_id": n} for an esports organizer."""
    return host if isinstance(host, dict) else {"vendor_id": host}


def play_started(event_id):
    """The bracket is made or groups are drawn, so the list of teams is fixed."""
    return (TournamentMatch.query.filter_by(event_id=event_id).first() is not None
            or TournamentStage.query.filter_by(event_id=event_id).first() is not None)


def clean(payload, max_teams=MAX_TEAMS):
    """Validated values for the known fields in ``payload``; unknown keys are ignored."""
    if not isinstance(payload, dict):
        raise EventError("A JSON object is required")
    out = {}
    for key, value in payload.items():
        if key not in EDITABLE:
            continue
        if key in _DATES:
            try:
                out[key] = _as_aware_datetime(value) if value else None
            except ValueError:
                raise EventError("Enter a valid date and time", key)
        elif key in _TEXT:
            text = str(value).strip() if value is not None else None
            if text and len(text) > _TEXT[key]:
                raise EventError(f"Use at most {_TEXT[key]} characters", key)
            out[key] = text or None
        elif key in _BOOLS:
            out[key] = bool(value)
        elif key == "registration_fee":
            out[key] = _amount(value, key, "Entry fee")
        elif key == "prize_pool":
            out[key] = _amount(value, key, "Prize")
        elif key == "prize_breakdown":
            out[key] = _prizes(value)
        elif key == "sponsors":
            out[key] = _sponsors(value)
        elif key == "prize_source":
            if value not in PRIZE_SOURCES:
                raise EventError("Prize source must be cafe or sponsor", key)
            out[key] = value
        elif key == "payment_mode":
            if value not in {"at_cafe", "online"}:
                raise EventError("Payment must be at_cafe or online", key)
            out[key] = value
        elif key == "format":
            if value not in FORMATS:
                raise EventError("Choose knockout or points table", key)
            out[key] = value
        elif key == "map_pool":
            if value is not None and (not isinstance(value, list) or len(value) > 30):
                raise EventError("Map pool must be a list", key)
            out[key] = [str(m).strip()[:80] for m in value or [] if str(m).strip()]
        elif key == "status":
            if value not in {EventStatus.DRAFT, EventStatus.PUBLISHED, EventStatus.ONGOING,
                             EventStatus.COMPLETED, EventStatus.CANCELED}:
                raise EventError("Unknown status", key)
            out[key] = value
        elif key == "capacity_team":
            out[key] = _whole(value, key, "Number of teams", 2, max_teams) if value else None
        elif key == "capacity_player":
            out[key] = _whole(value, key, "Number of players", 2, max_teams * MAX_TEAM_SIZE) if value else None
        else:  # team_size, min_team_size, max_team_size
            out[key] = _whole(value, key, "Team size", 1, MAX_TEAM_SIZE)
    if out.get("prize_breakdown") and "prize_pool" not in out:
        out["prize_pool"] = sum((Decimal(str(p["amount"])) for p in out["prize_breakdown"]), Decimal(0))
    for key in ("title", "game", "veto_mode"):
        if key in out and not out[key]:
            if key == "title":
                raise EventError("Give the tournament a name", "title")
            out.pop(key)
    return out


def check(event, previous_fee_and_prize=None):
    """Rules that need more than one field. ``event`` holds the values about to be saved."""
    if not event.start_at or not event.end_at:
        raise EventError("Choose when the tournament starts and ends", "start_at")
    start, end = _as_aware_datetime(event.start_at), _as_aware_datetime(event.end_at)
    if end <= start:
        raise EventError("The end must be after the start", "end_at")
    if end - start > timedelta(days=60):
        raise EventError("A tournament can run for at most 60 days", "end_at")
    deadline = _as_aware_datetime(event.registration_deadline)
    if deadline and deadline > end:
        raise EventError("Entries must close before the tournament ends", "registration_deadline")
    if (event.min_team_size or 1) > (event.max_team_size or 1):
        raise EventError("The smallest team size is larger than the largest", "min_team_size")
    if event.prize_source == "sponsor" and has_prize(event) and not event.sponsor_name:
        raise EventError("Enter the sponsor's name", "sponsor_name")


def has_prize(event):
    return (event.prize_pool or 0) > 0 or bool(event.prize_breakdown)


def check_fee_with_prize(event, accepted):
    """Each cafe decides. A fee together with a prize needs the host's explicit yes, because the
    Promotion and Regulation of Online Gaming Act, 2025 can treat it as an online money game.
    TOURNAMENT_FEE_WITH_PRIZE=block turns the combination off for every cafe. An esports organizer may combine them only
    for a game that Hash staff recorded as a registered e-sport in the super admin."""
    if not ((event.registration_fee or 0) > 0 and has_prize(event)):
        event.fee_prize_ack_at = None
        return
    if event.organizer_id:
        from app.services.host_settings import is_registered_esport
        if is_registered_esport(event.game):
            return
        raise EventError("A tournament can have an entry fee or prizes, not both, unless the game is registered as an "
                         "e-sport in India.", "registration_fee", "fee_with_prize_blocked")
    if os.getenv("TOURNAMENT_FEE_WITH_PRIZE", "allow").strip().lower() == "block":
        raise EventError("A tournament with a prize must be free to enter", "registration_fee", "fee_with_prize_blocked")
    if accepted:
        event.fee_prize_ack_at = event.fee_prize_ack_at or datetime.now(timezone.utc)
    if not event.fee_prize_ack_at:
        raise EventError("Accept the notice about charging a fee on a tournament with a prize",
                         "registration_fee", "fee_with_prize_ack_required", 409)


def has_winners(event_id):
    return db.session.query(Winner.id).filter_by(event_id=event_id).first() is not None


def derive_event_status(event, now=None):
    status = event.status or EventStatus.DRAFT
    if status in TERMINAL_STATUSES:
        return status

    start_at = _as_aware_datetime(event.start_at)
    end_at = _as_aware_datetime(event.end_at)
    current_time = now or datetime.now(timezone.utc)

    if not start_at or not end_at:
        return status
    if current_time > end_at + OVERRUN:
        return EventStatus.COMPLETED
    if current_time >= start_at:
        return EventStatus.ONGOING
    return EventStatus.PUBLISHED


def sync_event_status(event, now=None):
    next_status = derive_event_status(event, now)
    changed = event.status != next_status
    if changed:
        event.status = next_status
    return changed


def sync_event_statuses(events):
    changed = False
    now = datetime.now(timezone.utc)
    for event in events:
        changed = sync_event_status(event, now) or changed
    if changed:
        db.session.commit()
    return events


def create_event(host, payload, extra=None, max_teams=MAX_TEAMS, guard=None):
    """``extra`` holds values the host's own rules already checked; ``guard(event)`` may refuse before saving."""
    values = {**clean(payload, max_teams), **(extra or {})}
    if not values.get("title"):
        raise EventError("Give the tournament a name", "title")
    for key in ("start_at", "end_at"):
        if not values.get(key):
            raise EventError("Choose when the tournament starts and ends", key)
    status = values.pop("status", EventStatus.DRAFT)
    if status not in {EventStatus.DRAFT, EventStatus.PUBLISHED}:
        raise EventError("A new tournament is a draft or published", "status")
    size = values.setdefault("team_size", values.get("max_team_size", 5))
    values.setdefault("max_team_size", size)
    values.setdefault("min_team_size", 1)
    values.setdefault("payment_mode", "at_cafe")
    values.setdefault("prize_breakdown", [])
    values.setdefault("sponsors", [])
    values.setdefault("map_pool", [])
    ev = Event(**_owner(host), currency="INR", status=status, prize_source=values.pop("prize_source", "cafe"))
    for key, value in values.items():
        setattr(ev, key, value)
    if status == EventStatus.PUBLISHED and _as_aware_datetime(ev.end_at) <= datetime.now(timezone.utc):
        raise EventError("The end time has already passed", "end_at")
    check(ev)
    check_fee_with_prize(ev, bool(payload.get("accept_fee_with_prize")))
    if guard:
        guard(ev)
    sync_event_status(ev)
    db.session.add(ev)
    db.session.commit()
    return ev


def list_events(host, status=None):
    q = Event.query.filter_by(**_owner(host))
    events = q.order_by(Event.created_at.desc()).all()
    sync_event_statuses(events)
    if status:
        events = [event for event in events if event.status == status]
    return events


def _change_status(ev, target):
    current = ev.status
    if target == current:
        return
    if current == EventStatus.CANCELED:
        raise EventError("A canceled tournament cannot be reopened. Create a new one.", "status", status=409)
    if target == EventStatus.CANCELED:
        raise EventError("Use cancel so the entered teams are told", "status", status=409)
    if target == EventStatus.DRAFT:
        if active_registrations(ev.id).first():
            raise EventError("Teams have entered, so this cannot go back to draft", "status", status=409)
    if target == EventStatus.ONGOING:
        # Starting early: the start time moves to now, or the clock would put it back to published.
        now = datetime.now(timezone.utc)
        if _as_aware_datetime(ev.start_at) > now:
            ev.start_at = now
    if target == EventStatus.PUBLISHED:
        if has_winners(ev.id):
            raise EventError("Results are already published", "status", status=409)
        if _as_aware_datetime(ev.end_at) <= datetime.now(timezone.utc):
            raise EventError("The end time has already passed", "end_at")
    ev.status = target


def update_event(host, event_id, patch, extra=None, max_teams=MAX_TEAMS, guard=None):
    ev = Event.query.filter_by(id=event_id, **_owner(host)).with_for_update().first_or_404()
    values = {**clean(patch, max_teams), **(extra or {})}
    target = values.pop("status", None)
    changed = {k for k, v in values.items() if getattr(ev, k) != v}
    if ev.status == EventStatus.CANCELED and (changed or target not in (None, EventStatus.CANCELED)):
        raise EventError("A canceled tournament cannot be changed", code="canceled", status=409)
    if changed & LOCKED_WITH_ENTRIES and active_registrations(ev.id).first():
        field = sorted(changed & LOCKED_WITH_ENTRIES)[0]
        raise EventError("Teams have already entered, so this can no longer change", field, "has_entries", 409)
    if changed & LOCKED_WITH_BRACKET and play_started(ev.id):
        raise EventError("The bracket exists, so the format can no longer change", "format", "has_bracket", 409)
    if values.get("capacity_team") and values["capacity_team"] < active_registrations(ev.id).count():
        raise EventError("More teams than this have already entered", "capacity_team", "has_entries", 409)
    for key in changed:
        setattr(ev, key, values[key])
    check(ev)
    if changed & {"registration_fee", "prize_pool", "prize_breakdown"} or patch.get("accept_fee_with_prize"):
        check_fee_with_prize(ev, bool(patch.get("accept_fee_with_prize")))
    if target:
        _change_status(ev, target)
    elif changed & {"start_at", "end_at"} and ev.status == EventStatus.COMPLETED and not has_winners(ev.id):
        ev.status = EventStatus.PUBLISHED  # closed only by the clock; the new dates reopen it
    if guard:
        guard(ev)
    sync_event_status(ev)
    db.session.commit()
    return ev


def active_registrations(event_id):
    return Registration.query.filter(Registration.event_id == event_id, Registration.status != "canceled")


def cancel_event(host, event_id, reason=None):
    ev = Event.query.filter_by(id=event_id, **_owner(host)).with_for_update().first_or_404()
    if ev.status == EventStatus.CANCELED:
        return ev, False
    if has_winners(ev.id):
        raise EventError("Results are already published", code="completed", status=409)
    ev.status = EventStatus.CANCELED
    ev.cancel_reason = str(reason or "").strip()[:500] or None
    ev.canceled_at = datetime.now(timezone.utc)
    db.session.commit()
    return ev, True


def delete_draft(host, event_id):
    ev = Event.query.filter_by(id=event_id, **_owner(host)).with_for_update().first_or_404()
    if ev.status != EventStatus.DRAFT or Registration.query.filter_by(event_id=ev.id).first():
        raise EventError("Only a draft without entries can be deleted. Cancel it instead.", code="not_draft", status=409)
    db.session.delete(ev)
    db.session.commit()
