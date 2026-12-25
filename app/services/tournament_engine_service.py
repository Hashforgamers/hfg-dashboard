from datetime import datetime, timezone
from math import ceil, log2
from random import SystemRandom

from app.extension.extensions import db
from app.models.event import Event, EventStatus
from app.models.registration import Registration
from app.models.team import Team
from app.models.tournamentSeed import TournamentSeed
from app.models.tournamentMatch import TournamentMatch, MatchStatus
from app.models.matchParticipant import MatchParticipant
from app.models.matchResultSubmission import MatchResultSubmission
from app.models.matchDispute import MatchDispute
from app.models.mapVetoAction import MapVetoAction
from app.models.provisionalResult import ProvisionalResult
from app.services.event_service import EventError, has_winners


DEFAULT_VALORANT_MAP_POOL = ["Bind", "Haven", "Split", "Ascent", "Icebox", "Lotus", "Sunset"]


def _now():
    return datetime.now(timezone.utc)


def _next_power_of_two(value):
    if value <= 1:
        return 1
    return 2 ** ceil(log2(value))


def _team_name_map(team_ids):
    if not team_ids:
        return {}
    teams = Team.query.filter(Team.id.in_(team_ids)).all()
    return {str(team.id): team.team_name for team in teams}


def _scores(match_ids):
    """Score of the accepted result of each match: {match_id: (a, b)}."""
    if not match_ids:
        return {}
    rows = (
        db.session.query(MatchResultSubmission.match_id, MatchResultSubmission.team_a_score, MatchResultSubmission.team_b_score)
        .filter(MatchResultSubmission.match_id.in_(match_ids), MatchResultSubmission.status == "accepted")
        .order_by(MatchResultSubmission.created_at.asc())
        .all()
    )
    return {row[0]: (row[1], row[2]) for row in rows}


def _match_payload(match, names=None, scores=None):
    if scores is None:
        scores = _scores([match.id])
    if names is None:
        names = _team_name_map([tid for tid in [match.team_a_id, match.team_b_id, match.winner_team_id] if tid])
    return {
        "id": str(match.id),
        "event_id": str(match.event_id),
        "round_number": match.round_number,
        "match_number": match.match_number,
        "status": match.status,
        "team_a_id": str(match.team_a_id) if match.team_a_id else None,
        "team_b_id": str(match.team_b_id) if match.team_b_id else None,
        "team_a_name": names.get(str(match.team_a_id)) if match.team_a_id else None,
        "team_b_name": names.get(str(match.team_b_id)) if match.team_b_id else None,
        "winner_team_id": str(match.winner_team_id) if match.winner_team_id else None,
        "winner_team_name": names.get(str(match.winner_team_id)) if match.winner_team_id else None,
        "team_a_score": scores.get(match.id, (None, None))[0] if match.winner_team_id else None,
        "team_b_score": scores.get(match.id, (None, None))[1] if match.winner_team_id else None,
        # A first-round slot without an opponent: the team goes straight to round 2.
        "is_bye": is_bye(match),
        "scheduled_at": match.scheduled_at.isoformat() if match.scheduled_at else None,
        "lobby_instructions": match.lobby_instructions,
        "map_name": match.map_name,
        "server_region": match.server_region,
        "admin_notes": match.admin_notes,
        "map_pool": match.map_pool or [],
        "veto_mode": match.veto_mode,
        "team_a_captain_confirmed_at": match.team_a_captain_confirmed_at.isoformat() if match.team_a_captain_confirmed_at else None,
        "team_b_captain_confirmed_at": match.team_b_captain_confirmed_at.isoformat() if match.team_b_captain_confirmed_at else None,
        "observer_user_id": match.observer_user_id,
        "stream_url": match.stream_url,
        "match_timer_started_at": match.match_timer_started_at.isoformat() if match.match_timer_started_at else None,
        "created_at": match.created_at.isoformat() if match.created_at else None,
        "updated_at": match.updated_at.isoformat() if match.updated_at else None,
    }


def list_matches(event_id):
    matches = (
        TournamentMatch.query
        .filter_by(event_id=event_id)
        .order_by(TournamentMatch.round_number.asc(), TournamentMatch.match_number.asc())
        .all()
    )
    team_ids = {
        team_id
        for match in matches
        for team_id in (match.team_a_id, match.team_b_id, match.winner_team_id)
        if team_id
    }
    names = _team_name_map(list(team_ids))
    scores = _scores([match.id for match in matches])
    return [_match_payload(match, names, scores) for match in matches]


def get_bracket(event_id):
    matches = list_matches(event_id)
    rounds = {}
    for match in matches:
        rounds.setdefault(match["round_number"], []).append(match)
    return {
        "event_id": str(event_id),
        "rounds": [
            {"round_number": round_number, "matches": rounds[round_number]}
            for round_number in sorted(rounds)
        ],
    }


def build_lobby_instructions(event, match):
    if event.organizer_id and event.venue_type == "online":
        return ("The organizer posts the room ID and password on this page before the match. "
                "Afterwards both captains report the score here.")
    if event.organizer_id:
        return "Go to the match desk when your match is called."
    if (event.game or "").lower() != "valorant":
        return "Go to the front desk when your match is called. Staff will give you your stations."
    region = match.server_region or event.server or event.region or "Organizer selected"
    map_text = match.map_name or "Map veto/admin selection pending"
    return (
        f"Valorant custom lobby: Team A creates the lobby and invites Team B. "
        f"Server: {region}. Map: {map_text}. Captains must upload the final scoreboard screenshot."
    )


def _set_participants(match):
    MatchParticipant.query.filter_by(match_id=match.id).delete()
    if match.team_a_id:
        db.session.add(MatchParticipant(match_id=match.id, team_id=match.team_a_id, side="A"))
    if match.team_b_id:
        db.session.add(MatchParticipant(match_id=match.id, team_id=match.team_b_id, side="B"))


def is_bye(match):
    """Only round 1 can have a bye. Later, one team means the other feeder match is still to be played."""
    return match.round_number == 1 and bool(match.team_a_id) != bool(match.team_b_id)


def _ready_status(team_a_id, team_b_id):
    return MatchStatus.READY if team_a_id and team_b_id else MatchStatus.PENDING


def _next_match(match):
    return TournamentMatch.query.filter_by(
        event_id=match.event_id,
        round_number=match.round_number + 1,
        match_number=ceil(match.match_number / 2),
    ).with_for_update().first()


def _place(event, match, team_id):
    """Put ``team_id`` (or nobody) in the next match. Results that depended on another team are cleared."""
    following = _next_match(match)
    if not following:
        return
    side = "team_a_id" if match.match_number % 2 == 1 else "team_b_id"
    if str(getattr(following, side) or "") == str(team_id or ""):
        return
    if following.winner_team_id:
        _place(event, following, None)
        MatchResultSubmission.query.filter_by(match_id=following.id).update({"status": "superseded"})
    setattr(following, side, team_id)
    following.winner_team_id = None
    following.team_a_captain_confirmed_at = following.team_b_captain_confirmed_at = None
    following.match_timer_started_at = None
    following.status = _ready_status(following.team_a_id, following.team_b_id)
    following.lobby_instructions = build_lobby_instructions(event, following)
    db.session.flush()
    _set_participants(following)


def _advance_winner(event, match, winner_team_id):
    match.winner_team_id = winner_team_id
    match.status = MatchStatus.COMPLETED
    _place(event, match, winner_team_id)


def _later_result_depends_on(match):
    following = _next_match(match)
    return bool(following and following.winner_team_id)


def locked_match(event_id, match_id):
    """Two people entering results at once must not overwrite each other."""
    return (TournamentMatch.query.filter_by(id=match_id, event_id=event_id)
            .populate_existing().with_for_update().first_or_404())


def _refuse_if_published(event):
    if has_winners(event.id):
        raise EventError("Results are already published, so the bracket can no longer change",
                         code="results_published", status=409)


def seed_order(size):
    """Bracket slots by seed: 1 meets the lowest seed, 1 and 2 can only meet in the final.
    With fewer teams than slots, the missing (lowest) seeds are the byes, one per top seed."""
    order = [1]
    while len(order) < size:
        total = len(order) * 2 + 1
        order = [seed for top in order for seed in (top, total - top)]
    return order


def open_check_in(event):
    now = _now()
    if not event.check_in_starts_at or event.check_in_starts_at > now:
        event.check_in_starts_at = now
    if event.check_in_ends_at and event.check_in_ends_at <= now:
        event.check_in_ends_at = None  # opened again after closing
    db.session.commit()
    return event


def close_check_in(event):
    event.check_in_ends_at = _now()
    db.session.commit()
    return event


def clear_bracket(event):
    _refuse_if_published(event)
    MatchDispute.query.filter_by(event_id=event.id).delete()
    MatchResultSubmission.query.filter_by(event_id=event.id).delete()
    MapVetoAction.query.filter_by(event_id=event.id).delete()
    TournamentMatch.query.filter_by(event_id=event.id).delete()
    TournamentSeed.query.filter_by(event_id=event.id).delete()
    ProvisionalResult.query.filter_by(event_id=event.id).delete()
    Registration.query.filter_by(event_id=event.id).update({"seed_number": None})
    db.session.flush()


def generate_single_elimination_bracket(event, require_check_in=False, force=False, shuffle=False):
    if event.format != "single_elimination":
        raise ValueError("Only knockout tournaments have a bracket")
    # Serializes with entries and with a second click on the button.
    db.session.query(Event.id).filter_by(id=event.id).with_for_update().one()
    if event.status in {EventStatus.DRAFT, EventStatus.CANCELED}:
        raise ValueError("Publish the tournament before making the bracket")
    _refuse_if_published(event)

    existing = TournamentMatch.query.filter_by(event_id=event.id).first()
    if existing and not force:
        raise ValueError("Bracket already exists. Pass force=true to regenerate.")

    if force:
        clear_bracket(event)

    query = (
        Registration.query
        .filter(Registration.event_id == event.id)
        .filter(Registration.status == "confirmed")
        .order_by(Registration.created_at.asc(), Registration.id.asc())
    )
    if require_check_in:
        query = query.filter(Registration.checked_in_at.isnot(None))
    regs = query.all()
    if len(regs) < 2:
        raise ValueError("At least two checked-in teams are required" if require_check_in
                         else "At least two confirmed teams are required")
    if shuffle:
        SystemRandom().shuffle(regs)

    for idx, reg in enumerate(regs, start=1):
        reg.seed_number = idx
        db.session.add(TournamentSeed(event_id=event.id, team_id=reg.team_id, seed_number=idx))

    bracket_size = _next_power_of_two(len(regs))
    total_rounds = int(log2(bracket_size))
    slots = [regs[seed - 1].team_id if seed <= len(regs) else None for seed in seed_order(bracket_size)]
    map_pool = event.map_pool or (DEFAULT_VALORANT_MAP_POOL if event.game == "valorant" else [])
    byes = []

    for round_number in range(1, total_rounds + 1):
        match_count = bracket_size // (2 ** round_number)
        for match_number in range(1, match_count + 1):
            team_a_id = slots[(match_number - 1) * 2] if round_number == 1 else None
            team_b_id = slots[(match_number - 1) * 2 + 1] if round_number == 1 else None
            match = TournamentMatch(
                event_id=event.id,
                round_number=round_number,
                match_number=match_number,
                team_a_id=team_a_id,
                team_b_id=team_b_id,
                status=_ready_status(team_a_id, team_b_id),
                map_pool=map_pool,
                veto_mode=event.veto_mode or "none",
                server_region=event.server or event.region,
            )
            match.lobby_instructions = build_lobby_instructions(event, match)
            db.session.add(match)
            db.session.flush()
            _set_participants(match)
            if is_bye(match):
                byes.append(match)

    for match in byes:
        _advance_winner(event, match, match.team_a_id or match.team_b_id)

    db.session.commit()
    return get_bracket(event.id)


def update_match(match, patch):
    allowed = {
        "scheduled_at", "lobby_instructions", "map_name", "server_region",
        "admin_notes", "observer_user_id", "stream_url", "veto_mode", "map_pool",
    }
    for key, value in patch.items():
        if key in allowed:
            setattr(match, key, value)
    db.session.commit()
    return _match_payload(match)


def start_match(event, match):
    _refuse_if_published(event)
    if not match.team_a_id or not match.team_b_id:
        raise ValueError("Both teams are required to start a match")
    if match.winner_team_id:
        raise ValueError("This match already has a result")
    match.status = MatchStatus.IN_PROGRESS
    match.match_timer_started_at = match.match_timer_started_at or _now()
    match.lobby_instructions = match.lobby_instructions or build_lobby_instructions(event, match)
    db.session.commit()
    return _match_payload(match)


def _score(value):
    if value in (None, ""):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise EventError("Scores must be whole numbers", "score")
    if not 0 <= number <= 9999:
        raise EventError("Scores must be 0 or more", "score")
    return number


def admin_result(event, match, vendor_id, payload):
    _refuse_if_published(event)
    winner_team_id = payload.get("winner_team_id")
    if not match.team_a_id or not match.team_b_id:
        raise ValueError("Both teams are required before entering a result")
    if not winner_team_id or str(winner_team_id) not in {str(match.team_a_id), str(match.team_b_id)}:
        raise ValueError("winner_team_id must be one of the match teams")
    winner_team_id = match.team_a_id if str(winner_team_id) == str(match.team_a_id) else match.team_b_id
    a_score, b_score = _score(payload.get("team_a_score")), _score(payload.get("team_b_score"))
    if a_score is not None and b_score is not None and a_score != b_score:
        if (a_score > b_score) != (winner_team_id == match.team_a_id):
            raise EventError("The score does not match the winner", "score")
    changes_winner = bool(match.winner_team_id) and match.winner_team_id != winner_team_id
    if changes_winner and _later_result_depends_on(match) and not payload.get("force"):
        raise EventError("The next match was already played with the other team. Changing this clears its result.",
                         code="later_result_exists", status=409)
    MatchResultSubmission.query.filter_by(match_id=match.id, status="accepted").update({"status": "superseded"})
    MatchDispute.query.filter_by(match_id=match.id, status="open").update(
        {"status": "resolved", "resolved_by_vendor": vendor_id, "resolved_at": _now()})
    db.session.add(MatchResultSubmission(
        event_id=event.id,
        match_id=match.id,
        team_id=winner_team_id,
        winner_team_id=winner_team_id,
        submitted_by_vendor=vendor_id,
        team_a_score=a_score,
        team_b_score=b_score,
        screenshot_url=payload.get("screenshot_url"),
        notes=payload.get("notes"),
        status="accepted",
    ))
    _advance_winner(event, match, winner_team_id)
    db.session.commit()
    return _match_payload(match)


def resolve_dispute(event, match, vendor_id, payload):
    """Kept for older dashboards. A dispute always ends with a winner, or the bracket would stop here."""
    resolution = payload.get("resolution")
    MatchDispute.query.filter_by(match_id=match.id, status="open").update(
        {"status": "resolved", "resolution": resolution, "resolved_by_vendor": vendor_id, "resolved_at": _now()})
    return admin_result(event, match, vendor_id, payload)
