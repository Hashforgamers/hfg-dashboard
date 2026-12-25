"""Entries, standings and results of a tournament, as the host works with them.

Players enter from the Hash website or app (hfg-user-onboard) or staff add them at the counter
(``source = walk_in``). A walk-in team has no Hash account behind it, only names and a phone number.
"""
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import func

from app.extension.extensions import db
from app.models.event import Event, EventStatus
from app.models.provisionalResult import ProvisionalResult
from app.models.registration import Registration
from app.models.team import Team
from app.models.teamMember import TeamMember
from app.models.tournamentMatch import TournamentMatch
from app.models.tournamentStage import TournamentStage
from app.models.winner import Winner
from app.services.event_service import EventError, active_registrations, has_winners, play_started

CLOSED = {EventStatus.DRAFT, EventStatus.CANCELED, EventStatus.COMPLETED}


def _now():
    return datetime.now(timezone.utc)


def lock_event(event):
    """One writer at a time per tournament, shared with hfg-user-onboard's entry endpoint."""
    return Event.query.filter_by(id=event.id).populate_existing().with_for_update().one()


def _text(value, limit, field, label, required=False):
    out = re.sub(r"\s+", " ", str(value or "")).strip()
    if required and not out:
        raise EventError(f"{label} is required", field)
    if len(out) > limit:
        raise EventError(f"{label} can have at most {limit} characters", field)
    return out or None


def _phone(value):
    phone = _text(value, 32, "contact_phone", "Phone number")
    if phone and not 10 <= len(re.sub(r"\D", "", phone)) <= 15:
        raise EventError("Enter a valid phone number", "contact_phone")
    return phone


def _email(value):
    from app.services.organizer_accounts import clean_email
    if not value:
        return None
    try:
        return clean_email(value)
    except EventError as error:
        error.field = "contact_email"
        raise


def _players(value, event):
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise EventError("Players must be a list of names", "players")
    names = [n for n in (_text(v, 80, "players", "Player name") for v in value) if n]
    if len(names) > (event.max_team_size or 1):
        raise EventError(f"A team can have at most {event.max_team_size} players", "players")
    return names


def _name_free(event, name, team_id=None):
    query = Team.query.filter(Team.event_id == event.id, func.lower(Team.team_name) == name.lower())
    if team_id:
        query = query.filter(Team.id != team_id)
    if query.first():
        raise EventError("Another team already uses this name", "team_name", "name_taken", 409)


def _bracket_exists(event):
    return play_started(event.id)


def add_walk_in(event, payload):
    event = lock_event(event)
    if event.status in CLOSED or has_winners(event.id):
        raise EventError("Entries are closed for this tournament", code="closed", status=409)
    if _bracket_exists(event):
        raise EventError("The bracket is already made. Clear it first to add a team.", code="has_bracket", status=409)
    if event.capacity_team and active_registrations(event.id).count() >= event.capacity_team:
        raise EventError("All places are taken. Raise the number of teams to add more.", "team_name", "full", 409)
    solo = event.max_team_size == 1
    name = _text(payload.get("team_name"), 120, "team_name", "Player name" if solo else "Team name", required=True)
    _name_free(event, name)
    team = Team(event_id=event.id, team_name=name, is_individual=solo,
                guest_players=_players(payload.get("players"), event) or ([name] if solo else []))
    db.session.add(team)
    db.session.flush()
    fee = (event.registration_fee or 0) > 0
    paid = not fee or bool(payload.get("paid"))
    reg = Registration(
        event_id=event.id, team_id=team.id, source="walk_in",
        contact_name=_text(payload.get("contact_name"), 120, "contact_name", "Contact name") or (name if solo else None),
        contact_phone=_phone(payload.get("contact_phone")), contact_email=_email(payload.get("contact_email")),
        notes=_text(payload.get("notes"), 500, "notes", "Note"),
        payment_status="paid" if paid else "pending", status="confirmed" if paid else "pending",
        checked_in_at=_now() if payload.get("checked_in") else None)
    db.session.add(reg)
    db.session.commit()
    return reg


def update_entry(event, registration_id, patch):
    event = lock_event(event)
    reg = Registration.query.filter_by(id=registration_id, event_id=event.id).with_for_update().first_or_404()
    team = db.session.get(Team, reg.team_id)
    if event.status == EventStatus.CANCELED:
        raise EventError("This tournament was canceled", code="canceled", status=409)
    if reg.status == "canceled" and patch.get("status") != "confirmed":
        raise EventError("This entry was removed", code="entry_canceled", status=409)
    if "team_name" in patch:
        name = _text(patch["team_name"], 120, "team_name", "Team name", required=True)
        _name_free(event, name, team.id)
        team.team_name = name
    if "players" in patch:
        team.guest_players = _players(patch["players"], event)
    if "contact_name" in patch:
        reg.contact_name = _text(patch["contact_name"], 120, "contact_name", "Contact name")
    if "contact_phone" in patch:
        reg.contact_phone = _phone(patch["contact_phone"])
    if "contact_email" in patch:
        reg.contact_email = _email(patch["contact_email"])
    if "notes" in patch:
        reg.notes = _text(patch["notes"], 500, "notes", "Note")
    if "checked_in" in patch:
        reg.checked_in_at = (reg.checked_in_at or _now()) if patch["checked_in"] else None
    if "status" in patch:
        target = patch["status"]
        if target not in {"confirmed", "canceled"}:
            raise EventError("Status must be confirmed or canceled", "status")
        if target != reg.status and _bracket_exists(event):
            raise EventError("The bracket is already made. Give the other team the win for a no-show, or clear the bracket.",
                             code="has_bracket", status=409)
        if target == "canceled":
            reg.status, reg.canceled_at, reg.checked_in_at, reg.seed_number = "canceled", _now(), None, None
        elif reg.status != "confirmed":
            if reg.status == "canceled" and event.capacity_team and \
                    active_registrations(event.id).count() >= event.capacity_team:
                raise EventError("All places are taken", code="full", status=409)
            reg.status, reg.canceled_at = "confirmed", None
    db.session.commit()
    return reg


def set_payment(event, registration_id, status):
    if status not in {"pending", "paid", "failed", "refunded"}:
        raise EventError("Invalid payment_status", "payment_status")
    event = lock_event(event)
    reg = Registration.query.filter_by(id=registration_id, event_id=event.id).with_for_update().first_or_404()
    if reg.status == "canceled" and status == "paid":
        raise EventError("This entry was removed", code="entry_canceled", status=409)
    reg.payment_status = status
    if status == "failed":
        reg.payment_sent_at = reg.payment_reference = None  # the team has to send the right number
    if status == "paid":
        reg.status = "confirmed"
    elif status in {"pending", "failed", "refunded"} and reg.status == "confirmed" and not _bracket_exists(event):
        # Once the bracket is made, a payment correction must not pull a team out of it.
        reg.status = "pending"
    db.session.commit()
    return reg


def set_points(event, scores):
    """Points table: staff type each team's total. An empty value clears it."""
    event = lock_event(event)
    if event.format != "points_table":
        raise EventError("Only points-table tournaments have points", code="wrong_format", status=409)
    if TournamentStage.query.filter_by(event_id=event.id).first():
        raise EventError("Points come from the match results of the groups", code="has_stages", status=409)
    if event.status in {EventStatus.DRAFT, EventStatus.CANCELED} or has_winners(event.id):
        raise EventError("Points can no longer change", code="closed", status=409)
    if not isinstance(scores, list) or not scores:
        raise EventError("Send the points to save", "scores")
    regs = {str(r.id): r for r in active_registrations(event.id).with_for_update().all()}
    for row in scores:
        reg = regs.get(str((row or {}).get("registration_id"))) if isinstance(row, dict) else None
        if not reg:
            raise EventError("Unknown entry", "scores")
        value = row.get("points")
        if value in (None, ""):
            reg.points = None
            continue
        try:
            points = Decimal(str(value))
        except InvalidOperation:
            raise EventError("Points must be a number", "scores")
        if not points.is_finite() or abs(points) > 999999:
            raise EventError("Points must be a number", "scores")
        reg.points = points.quantize(Decimal("0.01"))
    db.session.flush()
    save_provisional(event)
    db.session.commit()


def standings(event):
    """[{team_id, team_name, rank, points?}] known so far. Equal rank means tied.
    Knockout: teams are ranked by the round they went out in, once the final is decided."""
    names = dict(db.session.query(Team.id, Team.team_name).filter(Team.event_id == event.id).all())
    if event.format == "points_table":
        if TournamentStage.query.filter_by(event_id=event.id).first():
            from app.services.tournament_stages import event_standings
            return event_standings(event)
        rows = active_registrations(event.id).filter(Registration.points.isnot(None)).order_by(
            Registration.points.desc(), Registration.created_at.asc()).all()
        out = []
        for index, reg in enumerate(rows, start=1):
            tied = out and out[-1]["points"] == float(reg.points)
            out.append({"team_id": str(reg.team_id), "team_name": names.get(reg.team_id),
                        "rank": out[-1]["rank"] if tied else index, "points": float(reg.points)})
        return out
    matches = TournamentMatch.query.filter_by(event_id=event.id).order_by(
        TournamentMatch.round_number.desc(), TournamentMatch.match_number.asc()).all()
    if not matches or not matches[0].winner_team_id:
        return []
    out = [{"team_id": str(matches[0].winner_team_id), "team_name": names.get(matches[0].winner_team_id), "rank": 1}]
    last_round = matches[0].round_number
    for match in matches:
        if not (match.team_a_id and match.team_b_id and match.winner_team_id):
            continue
        loser = match.team_b_id if match.winner_team_id == match.team_a_id else match.team_a_id
        out.append({"team_id": str(loser), "team_name": names.get(loser), "rank": 2 ** (last_round - match.round_number) + 1})
    return out


def save_provisional(event):
    """Unpublished standings, shown as the live leaderboard in the app until winners are published."""
    ProvisionalResult.query.filter_by(event_id=event.id).delete()
    for row in standings(event):
        db.session.add(ProvisionalResult(event_id=event.id, team_id=row["team_id"], proposed_rank=row["rank"],
                                         submitted_by_vendor=event.vendor_id))


def publish_winners(event, winners):
    event = lock_event(event)
    if event.status == EventStatus.CANCELED:
        raise EventError("This tournament was canceled", code="canceled", status=409)
    if event.status == EventStatus.DRAFT:
        raise EventError("Publish the tournament first", code="draft", status=409)
    if not isinstance(winners, list) or not winners:
        raise EventError("winners list required", "winners")
    entered = {str(r.team_id) for r in active_registrations(event.id).all()}
    rows, ranks, teams = [], set(), set()
    for w in winners:
        if not isinstance(w, dict) or not w.get("team_id") or w.get("rank") is None:
            raise EventError("team_id and rank required", "winners")
        team_id = str(w["team_id"]).lower()
        try:
            rank = int(w["rank"])
        except (TypeError, ValueError):
            raise EventError("Rank must be a whole number", "winners")
        if rank < 1 or rank > 100:
            raise EventError("Rank must be 1 or more", "winners")
        if team_id not in entered:
            raise EventError("A winner must be a team that entered this tournament", "winners")
        if rank in ranks or team_id in teams:
            raise EventError("Each position and each team can appear once", "winners")
        ranks.add(rank)
        teams.add(team_id)
        snapshot = w.get("verified_snapshot", w.get("result_image_url"))
        if snapshot is not None and not isinstance(snapshot, str):
            raise EventError("verified_snapshot must be a Cloudinary image URL string", "winners")
        rows.append(Winner(event_id=event.id, team_id=team_id, rank=rank, verified_snapshot=snapshot))
    if 1 not in ranks:
        raise EventError("Choose who came first", "winners")
    if Winner.query.filter(Winner.event_id == event.id, Winner.prize_paid_at.isnot(None)).first():
        raise EventError("A prize is already marked as paid, so the results can no longer change",
                         code="prize_paid", status=409)
    Winner.query.filter_by(event_id=event.id).delete()
    db.session.flush()
    db.session.add_all(rows)
    event.status = EventStatus.COMPLETED
    db.session.commit()
    return event


def members_by_team(event_id):
    """{team_id: [names]}: Hash accounts first, then names typed at the counter."""
    from app.models.user import User
    out = {}
    rows = (db.session.query(TeamMember.team_id, User.name, User.game_username)
            .join(User, User.id == TeamMember.user_id).join(Team, Team.id == TeamMember.team_id)
            .filter(Team.event_id == event_id).order_by(TeamMember.joined_at.asc()).all())
    for team_id, name, username in rows:
        out.setdefault(team_id, []).append(name or username or "Player")
    for team_id, guests in db.session.query(Team.id, Team.guest_players).filter(Team.event_id == event_id).all():
        out.setdefault(team_id, []).extend(guests or [])
    return out
