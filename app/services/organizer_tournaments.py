"""Tournaments of an esports organizer. The engine is the one cafes use; this adds the organizer's own rules:
only a verified organizer publishes, entry is free when there is a prize, and prizes are tracked until paid."""
from datetime import timedelta
from uuid import UUID

from sqlalchemy import func

from app.extension.extensions import db
from app.models.event import Event, EventStatus
from app.models.host_platform import TournamentDispute
from app.models.matchDispute import MatchDispute
from app.models.matchResultSubmission import MatchResultSubmission
from app.models.organizer import OrganizerActivity
from app.models.registration import Registration
from app.models.team import Team
from app.models.tournamentMatch import TournamentMatch
from app.models.tournamentStage import Announcement, Lobby, TournamentStage
from app.models.winner import Winner
from app.services import event_service, host_billing, host_secrets, tournament_entries
from app.services.event_service import EventError, _whole, has_winners
from app.services.organizer_accounts import _iso, web_address
from app.services.tournament_engine_service import (
    _refuse_if_published, admin_result, build_lobby_instructions, list_matches,
)
from app.services.tournament_entries import _now, _text, lock_event
from app.services.tournament_stages import _when, clean_points_system, default_points, room_patch

MAX_TEAMS = 512
WEB = {"stream_url": "The stream link", "discord_url": "The Discord link", "banner_image_url": "The banner"}
COPIED = ("title", "description", "game", "format", "registration_fee", "prize_pool", "prize_breakdown", "prize_source",
          "sponsor_name", "sponsors", "team_size", "min_team_size", "max_team_size", "match_rules", "region", "server",
          "map_pool", "veto_mode", "capacity_team", "capacity_player", "visibility", "banner_image_url", "banner_public_id",
          "venue_type", "venue", "stream_url", "discord_url", "entry_approval", "points_system",
          "payment_mode", "allow_solo", "allow_individual")


def owned(organizer):
    return {"organizer_id": organizer.id}


def find(organizer, event_id):
    return Event.query.filter_by(id=event_id, organizer_id=organizer.id).first_or_404()


def _split(payload, new):
    """(shared fields, organizer fields). Values only a cafe may use are dropped."""
    if not isinstance(payload, dict):
        raise EventError("A JSON object is required")
    shared = {k: v for k, v in payload.items() if k not in {"prize_source", "payment_mode", "qr_code_url", *WEB}}
    extra = {}
    for field, label in WEB.items():
        if field in payload:
            extra[field] = web_address(payload[field], field, label)
    if "venue_type" in payload or new:
        extra["venue_type"] = payload.get("venue_type", "online")
        if extra["venue_type"] not in {"online", "venue"}:
            raise EventError("Choose online or at a venue", "venue_type")
    if "venue" in payload:
        extra["venue"] = _text(payload["venue"], 300, "venue", "Venue")
    if "entry_approval" in payload:
        extra["entry_approval"] = bool(payload["entry_approval"])
    if "points_system" in payload:
        extra["points_system"] = clean_points_system(payload["points_system"])
    if "prize_source" in payload or new:
        extra["prize_source"] = "sponsor" if payload.get("prize_source") == "sponsor" else "organizer"
    if new:
        extra["payment_mode"] = "organizer"
    return shared, extra


def _guard(organizer, was_draft=True, paid_for=0):
    """``paid_for`` is the platform fee that covered the tournament before this change."""
    def check(event):
        if event.status in {EventStatus.DRAFT, EventStatus.CANCELED}:
            return
        if organizer.status != "verified":
            raise EventError("Hash has to verify you before you can publish", "status", "not_verified", 403)
        if not (event.match_rules or "").strip():
            raise EventError("Write the rules before publishing, so every team knows them", "match_rules")
        if not event.capacity_team:
            raise EventError("Choose how many teams can enter", "capacity_team")
        if event.venue_type == "venue" and not event.venue:
            raise EventError("Enter the address of the venue", "venue")
        if event.registration_fee:
            _refuse_fee(organizer)
        if was_draft and overdue_prizes(organizer.id):
            raise EventError("Pay the prizes of your last tournament first, then mark them as paid", "status", "prizes_overdue", 409)
        due = host_billing.platform_due(organizer, event, paid_for)
        if due:
            raise EventError(f"Pay the platform fee of ₹{due:,.0f} to publish" if was_draft else
                             "This needs a higher platform fee than you paid. Contact Hash support.", "status", "platform_fee", 402)
    return check


def _refuse_fee(organizer):
    """Only a college takes entry fees, paid straight to the account its committee named and Hash checked."""
    if organizer.kind != "college":
        raise EventError("Only a verified college can charge for entry. Make the entry free.", "registration_fee", "fee_not_allowed")
    if not organizer.payment_set_at:
        raise EventError("Hash has not set the payment details of your college yet", "registration_fee", "no_payment_details", 409)


def _refuse_unverified(organizer):
    if organizer.status != "verified":
        raise EventError("Hash has to verify you before you can create a tournament", None, "not_verified", 403)


def overdue_prizes(organizer_id):
    return db.session.query(Winner.id).join(Event, Event.id == Winner.event_id).filter(
        Event.organizer_id == organizer_id, Winner.prize_paid_at.is_(None), Winner.published_at < _now() - timedelta(days=7),
        Event.prize_breakdown.op("@>")(func.jsonb_build_array(func.jsonb_build_object("rank", Winner.rank)))).first() is not None


def create(organizer, payload):
    _refuse_unverified(organizer)
    shared, extra = _split(payload, True)
    return event_service.create_event(owned(organizer), shared, extra, MAX_TEAMS, _guard(organizer))


def update(organizer, event_id, patch):
    shared, extra = _split(patch, False)
    event = find(organizer, event_id)
    if "points_system" in extra and extra["points_system"] != event.points_system and \
            Lobby.query.filter(Lobby.event_id == event.id, Lobby.results_at.isnot(None)).first():
        raise EventError("Matches were already scored with these points", "points_system", "has_results", 409)
    if "prize_breakdown" in shared and event_service.play_started(event.id):
        if event_service._prizes(shared["prize_breakdown"]) != (event.prize_breakdown or []):
            raise EventError("Play has started, so the prizes can no longer change", "prize_breakdown", "has_bracket", 409)
    was_draft = event.status == EventStatus.DRAFT
    guard = _guard(organizer, was_draft, 0 if was_draft else host_billing.platform_fee(organizer, event))
    return event_service.update_event(owned(organizer), event_id, shared, extra, MAX_TEAMS, guard)


def duplicate(organizer, event_id):
    """A draft with the same setup, one or more whole weeks later so the weekday stays."""
    _refuse_unverified(organizer)
    source = find(organizer, event_id)
    weeks = max(1, -((source.start_at - _now()) // timedelta(days=7)))
    shift = timedelta(days=7 * weeks)
    copy = Event(organizer_id=organizer.id, status=EventStatus.DRAFT, currency=source.currency,
                 start_at=source.start_at + shift, end_at=source.end_at + shift,
                 registration_deadline=source.registration_deadline + shift if source.registration_deadline else None,
                 **{field: getattr(source, field) for field in COPIED})
    db.session.add(copy)
    db.session.commit()
    return copy


def decide(event, registration_ids, accept):
    """Accept or refuse waiting entries. Returns the team ids that changed."""
    if not isinstance(registration_ids, list) or not 1 <= len(registration_ids) <= MAX_TEAMS:
        raise EventError("Choose the entries", "registration_ids")
    event = lock_event(event)
    if event.status in tournament_entries.CLOSED or has_winners(event.id):
        raise EventError("This tournament no longer takes entries", code="closed", status=409)
    if event_service.play_started(event.id):
        raise EventError("The teams are already drawn. Clear the draw first.", code="has_bracket", status=409)
    rows = (Registration.query.filter(Registration.event_id == event.id, Registration.status == "pending",
                                      Registration.id.in_([UUID(str(r)) for r in registration_ids])).with_for_update().all())
    if accept and event.registration_fee and any(r.payment_status != "paid" for r in rows):
        raise EventError("Mark the entry fee as received first", code="not_paid", status=409)
    for reg in rows:
        if accept:
            reg.status = "confirmed"
        else:
            reg.status, reg.canceled_at, reg.checked_in_at = "canceled", _now(), None
    db.session.commit()
    return [reg.team_id for reg in rows]


# ─── Knockout matches ─────────────────────────────────────────────────────────

def update_match(event, match, patch):
    _refuse_if_published(event)
    room_patch(match, patch)
    if "server_region" in patch:
        match.server_region = _text(patch["server_region"], 80, "server_region", "Server")
    if "stream_url" in patch:
        match.stream_url = web_address(patch["stream_url"], "stream_url", "The stream link")
    if "admin_notes" in patch:
        match.admin_notes = _text(patch["admin_notes"], 500, "admin_notes", "Note")
    db.session.commit()


def release_match(event, match):
    _refuse_if_published(event)
    if match.winner_team_id:
        raise EventError("This match already has a result", code="has_results", status=409)
    if not match.team_a_id or not match.team_b_id:
        raise EventError("Both teams have to be known first", code="no_teams", status=409)
    if not match.room_id:
        raise EventError("Enter the room ID first", "room_id")
    match.room_released_at = _now()
    match.lobby_instructions = match.lobby_instructions or build_lobby_instructions(event, match)
    db.session.commit()


def match_result(event, match, payload):
    admin_result(event, match, None, payload)
    tournament_entries.save_provisional(event)
    db.session.commit()


def schedule_round(event, round_number, payload):
    """Start times for one round: ``at_once`` matches together, then the next ones after the gap."""
    event = lock_event(event)
    _refuse_if_published(event)
    first = _when(payload.get("first_at"), "first_at")
    if not first:
        raise EventError("Choose when the round starts", "first_at")
    gap = _whole(payload.get("gap_minutes") or 60, "gap_minutes", "Minutes between matches", 5, 1440)
    at_once = _whole(payload.get("at_once") or 1, "at_once", "Matches at the same time", 1, 256)
    matches = TournamentMatch.query.filter_by(event_id=event.id, round_number=round_number).order_by(
        TournamentMatch.match_number.asc()).all()
    playable = [m for m in matches if not m.winner_team_id]
    if not playable:
        raise EventError("This round has no matches left to play", code="empty_round", status=409)
    for index, match in enumerate(playable):
        match.scheduled_at = first + timedelta(minutes=gap * (index // at_once))
    db.session.commit()


def _disputes(event_id, names):
    reports = {}
    for r in MatchResultSubmission.query.filter(
            MatchResultSubmission.event_id == event_id, MatchResultSubmission.submitted_by_user.isnot(None)).order_by(
            MatchResultSubmission.created_at.desc()):
        reports.setdefault(r.match_id, []).append({
            "team_id": str(r.team_id), "team_name": names.get(r.team_id),
            "winner_team_id": str(r.winner_team_id) if r.winner_team_id else None,
            "team_a_score": r.team_a_score, "team_b_score": r.team_b_score, "screenshot_url": r.screenshot_url,
            "notes": r.notes, "status": r.status, "created_at": _iso(r.created_at)})
    disputes = {}
    for d in MatchDispute.query.filter_by(event_id=event_id, status="open").order_by(MatchDispute.created_at.asc()):
        disputes.setdefault(d.match_id, []).append({
            "team_id": str(d.team_id) if d.team_id else None, "team_name": names.get(d.team_id), "reason": d.reason,
            "created_at": _iso(d.created_at)})
    return reports, disputes


def matches_payload(event):
    rows = {str(m.id): m for m in TournamentMatch.query.filter_by(event_id=event.id)}
    if not rows:
        return []
    names = dict(db.session.query(Team.id, Team.team_name).filter(Team.event_id == event.id).all())
    reports, disputes = _disputes(event.id, names)
    return [{**m, "room_id": row.room_id, "room_password": row.room_password,
             "room_released_at": _iso(row.room_released_at), "reports": reports.get(row.id, []),
             "disputes": disputes.get(row.id, [])}
            for m in list_matches(event.id) for row in [rows[m["id"]]]]


# ─── Results and prizes ───────────────────────────────────────────────────────

def publish(event, winners):
    open_matches = {d.match_id for d in MatchDispute.query.filter_by(event_id=event.id, status="open")}
    if open_matches:
        raise EventError(f"Settle {len(open_matches)} open dispute{'s' if len(open_matches) > 1 else ''} first",
                         code="open_disputes", status=409)
    if TournamentDispute.query.filter_by(event_id=event.id, status="open").first():
        raise EventError("Decide the open disputes first", code="open_disputes", status=409)
    return tournament_entries.publish_winners(event, winners)


def prizes_payload(event, with_details=False):
    names = dict(db.session.query(Team.id, Team.team_name).filter(Team.event_id == event.id).all())
    prizes = {p["rank"]: p for p in event.prize_breakdown or []}
    regs = {r.team_id: r for r in Registration.query.filter_by(event_id=event.id)} if with_details else {}
    return [{"rank": w.rank, "send_to": host_secrets.unseal_json(regs[w.team_id].prize_details) if w.team_id in regs else None, "team_id": str(w.team_id), "team_name": names.get(w.team_id),
             "prize": prizes.get(w.rank), "prize_paid_at": _iso(w.prize_paid_at), "prize_reference": w.prize_reference,
             "prize_confirmed_at": _iso(w.prize_confirmed_at)}
            for w in Winner.query.filter_by(event_id=event.id).order_by(Winner.rank.asc())]


def set_prize_paid(event, rank, payload):
    winner = Winner.query.filter_by(event_id=event.id, rank=rank).with_for_update().first_or_404()
    if rank not in {p["rank"] for p in event.prize_breakdown or []}:
        raise EventError("There is no prize for this position", code="no_prize", status=409)
    if payload.get("paid"):
        winner.prize_paid_at = winner.prize_paid_at or _now()
        if "reference" in payload:
            winner.prize_reference = _text(payload["reference"], 120, "reference", "Payment reference")
    elif winner.prize_confirmed_at:
        raise EventError("The team already confirmed this prize", code="prize_confirmed", status=409)
    else:
        winner.prize_paid_at = winner.prize_reference = None
    db.session.commit()
    return winner


def announce(event, body):
    if event.status == EventStatus.DRAFT:
        raise EventError("Publish the tournament first", code="draft", status=409)
    message = str(body or "").strip()
    if not message or len(message) > 1000:
        raise EventError("Write a message of up to 1000 characters", "body")
    latest = Announcement.query.filter_by(event_id=event.id).order_by(Announcement.created_at.desc()).first()
    if latest and latest.body == message and latest.created_at > _now() - timedelta(minutes=5):
        raise EventError("You just sent this message", "body", "duplicate", 409)
    if Announcement.query.filter(Announcement.event_id == event.id,
                                 Announcement.created_at > _now() - timedelta(hours=1)).count() >= 20:
        raise EventError("You sent many messages this hour. Try again later.", "body", "too_many", 429)
    db.session.add(Announcement(event_id=event.id, body=message))
    db.session.commit()
    return message


# ─── Payloads ─────────────────────────────────────────────────────────────────

def extra_payload(event):
    return {"venue_type": event.venue_type, "venue": event.venue, "stream_url": event.stream_url,
            "discord_url": event.discord_url, "entry_approval": event.entry_approval,
            "points_system": event.points_system or (default_points(event.game) if event.format == "points_table" else None)}


def announcements_payload(event):
    return [{"id": a.id, "body": a.body, "created_at": _iso(a.created_at)} for a in
            Announcement.query.filter_by(event_id=event.id).order_by(Announcement.created_at.desc()).limit(100)]


def activity_payload(organizer_id, event_id=None, limit=50):
    query = OrganizerActivity.query.filter_by(organizer_id=organizer_id)
    if event_id:
        query = query.filter_by(event_id=event_id)
    return [{"id": a.id, "actor": a.actor, "action": a.action, "event_id": str(a.event_id) if a.event_id else None,
             "created_at": _iso(a.created_at)}
            for a in query.order_by(OrganizerActivity.created_at.desc(), OrganizerActivity.id.desc()).limit(limit)]


def attention(events):
    """{event_id: {pending, disputes, prizes_due, playing}} for the overview."""
    ids = [e.id for e in events]
    out = {i: {"pending": 0, "disputes": 0, "prizes_due": 0, "playing": False} for i in ids}
    if not ids:
        return out
    for event_id, count in (db.session.query(Registration.event_id, func.count(Registration.id))
                            .filter(Registration.event_id.in_(ids), Registration.status == "pending")
                            .group_by(Registration.event_id)):
        out[event_id]["pending"] = count
    for event_id, count in (db.session.query(MatchDispute.event_id, func.count(func.distinct(MatchDispute.match_id)))
                            .filter(MatchDispute.event_id.in_(ids), MatchDispute.status == "open")
                            .group_by(MatchDispute.event_id)):
        out[event_id]["disputes"] = count
    for model in (TournamentMatch, TournamentStage):
        for (event_id,) in db.session.query(model.event_id).filter(model.event_id.in_(ids)).distinct():
            out[event_id]["playing"] = True
    prized = {e.id: {p["rank"] for p in e.prize_breakdown or []} for e in events}
    for winner in Winner.query.filter(Winner.event_id.in_(ids), Winner.prize_paid_at.is_(None)):
        out[winner.event_id]["prizes_due"] += winner.rank in prized[winner.event_id]
    return out
