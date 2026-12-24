"""Groups, lobbies and match points for lobby games (BGMI, Free Fire and similar).

A stage splits the teams into groups. Every group plays its matches in one custom room at a time. The host
enters placement and kills per match; points, group tables and the final standings follow from those.
"""
from datetime import timedelta
from decimal import Decimal
from random import SystemRandom

from sqlalchemy import func

from app.extension.extensions import db
from app.models.event import EventStatus
from app.models.registration import Registration
from app.models.team import Team
from app.models.tournamentStage import Lobby, LobbyResult, StageEntry, TournamentStage
from app.services.event_service import EventError, _amount, _as_aware_datetime, _whole, has_winners
from app.services.tournament_entries import _now, _text, lock_event, save_provisional

# Official tables as of 2026. The host can change them per tournament.
POINT_PRESETS = {
    "bgmi": {"placement": [10, 6, 5, 4, 3, 2, 1, 1], "kill": 1},
    "freefire": {"placement": [12, 9, 8, 7, 6, 5, 4, 3, 2, 1], "kill": 1},
}
MAX_GROUPS, MAX_GROUP_MATCHES, MAX_PER_GROUP = 32, 30, 100


def default_points(game):
    return POINT_PRESETS.get((game or "").lower(), POINT_PRESETS["bgmi"])


def clean_points_system(value):
    if value in (None, ""):
        return None
    if not isinstance(value, dict) or not isinstance(value.get("placement"), list) or not 1 <= len(value["placement"]) <= 100:
        raise EventError("Enter the points for each placement", "points_system")
    placement = [float(_amount(v, "points_system", "Placement points")) for v in value["placement"]]
    if any(low > high for high, low in zip(placement, placement[1:])):
        raise EventError("A better placement cannot give fewer points", "points_system")
    kill = float(_amount(value.get("kill"), "points_system", "Points per kill"))
    if placement[0] > 1000 or kill > 100:
        raise EventError("These points are too high", "points_system")
    return {"placement": placement, "kill": kill}


def _open(event):
    event = lock_event(event)
    if event.format != "points_table":
        raise EventError("Only points-table tournaments have groups", code="wrong_format", status=409)
    if event.status in {EventStatus.DRAFT, EventStatus.CANCELED}:
        raise EventError("Publish the tournament first", code="closed", status=409)
    if has_winners(event.id):
        raise EventError("Results are already published, so this can no longer change", code="results_published", status=409)
    return event


def _stages(event_id):
    return TournamentStage.query.filter_by(event_id=event_id).order_by(TournamentStage.position.asc()).all()


def _stage(event, stage_id):
    return TournamentStage.query.filter_by(id=stage_id, event_id=event.id).first_or_404()


def _has_results(stage_id, group_number=None):
    query = Lobby.query.filter(Lobby.stage_id == stage_id, Lobby.results_at.isnot(None))
    return (query.filter_by(group_number=group_number) if group_number else query).first() is not None


def draw(ids, groups, shuffle):
    """{id: (group, slot)}. In order it is a snake, so the best teams of the list are spread over the groups."""
    ids = list(ids)
    if shuffle:
        SystemRandom().shuffle(ids)
    out, filled = {}, {}
    for index, item in enumerate(ids):
        row, column = divmod(index, groups)
        group = (column if row % 2 == 0 else groups - 1 - column) + 1
        filled[group] = filled.get(group, 0) + 1
        out[item] = (group, filled[group])
    return out


def create_stage(event, payload):
    event = _open(event)
    stages = _stages(event.id)
    name = _text(payload.get("name"), 60, "name", "Stage name") or ("Groups" if not stages else "Finals")
    groups = _whole(payload.get("group_count") or 1, "group_count", "Number of groups", 1, MAX_GROUPS)
    wanted = payload.get("registration_ids")
    if wanted is not None and not isinstance(wanted, list):
        raise EventError("Choose the teams for this stage", "registration_ids")
    if stages:
        previous = stages[-1]
        if Lobby.query.filter_by(stage_id=previous.id, results_at=None).first() or not _has_results(previous.id):
            raise EventError(f"Finish every match of {previous.name} first, or remove the ones you will not play",
                             code="stage_unfinished", status=409)
        if not wanted:
            raise EventError("Choose the teams that go through", "registration_ids")
        order = [row["registration_id"] for row in _ranked(_table(event.id, previous), across=True)]
    else:
        query = Registration.query.filter_by(event_id=event.id, status="confirmed")
        if payload.get("require_check_in"):
            query = query.filter(Registration.checked_in_at.isnot(None))
        order = [str(r.id) for r in query.order_by(Registration.created_at.asc(), Registration.id.asc()).all()]
    if wanted is not None:
        chosen = {str(w).lower() for w in wanted}
        if chosen - set(order):
            raise EventError("A chosen team cannot play in this stage", "registration_ids")
        order = [rid for rid in order if rid in chosen]
    if len(order) < max(2, groups):
        raise EventError("There are not enough teams for this many groups", "group_count")
    if len(order) > groups * MAX_PER_GROUP:
        raise EventError("Use more groups for this many teams", "group_count")
    if event.points_system is None:
        event.points_system = default_points(event.game)
    stage = TournamentStage(event_id=event.id, position=len(stages) + 1, name=name, group_count=groups)
    db.session.add(stage)
    db.session.flush()
    for rid, (group, slot) in draw(order, groups, bool(payload.get("shuffle"))).items():
        db.session.add(StageEntry(stage_id=stage.id, registration_id=rid, group_number=group, slot_number=slot))
    db.session.commit()
    return stage


def _last_stage(event, stage_id, message):
    stage = _stage(event, stage_id)
    if TournamentStage.query.filter(TournamentStage.event_id == event.id, TournamentStage.position > stage.position).first():
        raise EventError(message, code="later_stage_exists", status=409)
    return stage


def delete_stage(event, stage_id, force=False):
    event = _open(event)
    stage = _last_stage(event, stage_id, "Remove the later stage first")
    if _has_results(stage.id) and not force:
        raise EventError("This stage has results. Removing it deletes them.", code="has_results", status=409)
    db.session.delete(stage)
    db.session.flush()
    save_provisional(event)
    db.session.commit()


def move_team(event, stage_id, registration_id, group_number):
    event = _open(event)
    stage = _last_stage(event, stage_id, "The next stage is already drawn")
    group = _whole(group_number, "group_number", "Group", 1, stage.group_count)
    entry = StageEntry.query.filter_by(stage_id=stage.id, registration_id=registration_id).first_or_404()
    if entry.group_number == group:
        return
    if _has_results(stage.id, entry.group_number) or _has_results(stage.id, group):
        raise EventError("One of these groups already played, so teams can no longer move", code="has_results", status=409)
    entry.slot_number = (db.session.query(func.max(StageEntry.slot_number))
                         .filter_by(stage_id=stage.id, group_number=group).scalar() or 0) + 1
    entry.group_number = group
    db.session.commit()


def _when(value, field="scheduled_at"):
    try:
        return _as_aware_datetime(value) if value else None
    except ValueError:
        raise EventError("Enter a valid date and time", field)


def add_lobbies(event, stage_id, payload):
    """``matches`` more matches for every group. Groups play at the same time, or one after the other."""
    event = _open(event)
    stage = _last_stage(event, stage_id, "The next stage is already drawn")
    count = _whole(payload.get("matches") or 1, "matches", "Matches per group", 1, MAX_GROUP_MATCHES)
    gap = _whole(payload.get("gap_minutes") or 45, "gap_minutes", "Minutes between matches", 5, 1440)
    first = _when(payload.get("first_at"), "first_at")
    maps = payload.get("maps") or []
    if not isinstance(maps, list) or len(maps) > MAX_GROUP_MATCHES:
        raise EventError("Maps must be a list", "maps")
    maps = [m for m in (_text(m, 80, "maps", "Map name") for m in maps) if m]
    together = bool(payload.get("groups_together", True))
    existing = dict(db.session.query(Lobby.group_number, func.max(Lobby.match_number))
                    .filter(Lobby.stage_id == stage.id).group_by(Lobby.group_number).all())
    if max(existing.values(), default=0) + count > MAX_GROUP_MATCHES:
        raise EventError(f"A group can play at most {MAX_GROUP_MATCHES} matches", "matches")
    for group in range(1, stage.group_count + 1):
        for index in range(count):
            step = index if together else (group - 1) * count + index
            db.session.add(Lobby(
                event_id=event.id, stage_id=stage.id, group_number=group,
                match_number=existing.get(group, 0) + index + 1, map_name=maps[index % len(maps)] if maps else None,
                scheduled_at=first + timedelta(minutes=gap * step) if first else None))
    db.session.commit()


def _lobby(event, lobby_id):
    return (Lobby.query.filter_by(id=lobby_id, event_id=event.id).populate_existing().with_for_update().first_or_404())


def room_patch(target, patch):
    """Room fields of a lobby or a knockout match. A changed room has to be released again."""
    if "scheduled_at" in patch:
        target.scheduled_at = _when(patch["scheduled_at"])
    if "map_name" in patch:
        target.map_name = _text(patch["map_name"], 80, "map_name", "Map name")
    for field, label in (("room_id", "Room ID"), ("room_password", "Password")):
        if field in patch:
            value = _text(patch[field], 80, field, label)
            if value != getattr(target, field):
                setattr(target, field, value)
                target.room_released_at = None


def update_lobby(event, lobby_id, patch):
    event = _open(event)
    lobby = _lobby(event, lobby_id)
    room_patch(lobby, patch)
    db.session.commit()
    return lobby


def delete_lobby(event, lobby_id):
    event = _open(event)
    lobby = _lobby(event, lobby_id)
    if lobby.results_at:
        raise EventError("This match has results", code="has_results", status=409)
    db.session.delete(lobby)
    db.session.commit()


def group_name(number):
    """1 is Group A, 26 is Group Z, 27 is Group AA."""
    name = ""
    while number:
        number, rest = divmod(number - 1, 26)
        name = chr(65 + rest) + name
    return "Group " + name


def release_lobby(event, lobby_id):
    """Returns (lobby, team ids to tell, title of the match)."""
    event = _open(event)
    lobby = _lobby(event, lobby_id)
    if not lobby.room_id:
        raise EventError("Enter the room ID first", "room_id")
    if lobby.results_at:
        raise EventError("This match has results", code="has_results", status=409)
    lobby.room_released_at = _now()
    stage = _stage(event, lobby.stage_id)
    teams = [t for (t,) in db.session.query(Registration.team_id)
             .join(StageEntry, StageEntry.registration_id == Registration.id)
             .filter(StageEntry.stage_id == stage.id, StageEntry.group_number == lobby.group_number,
                     Registration.status == "confirmed")]
    label = f"{stage.name}{f', {group_name(lobby.group_number)}' if stage.group_count > 1 else ''}, match {lobby.match_number}"
    db.session.commit()
    return lobby, teams, label


def save_lobby_results(event, lobby_id, rows, force=False):
    """[{registration_id, placement, kills, penalty}]. A team that is left out did not play. [] clears the match."""
    event = _open(event)
    lobby = _lobby(event, lobby_id)
    stage = _stage(event, lobby.stage_id)
    if not force and TournamentStage.query.filter(TournamentStage.event_id == event.id,
                                                  TournamentStage.position > stage.position).first():
        raise EventError("The next stage is already drawn from these results. Changing them does not redraw it.",
                         code="later_stage_exists", status=409)
    if not isinstance(rows, list):
        raise EventError("Send the results of the match", "results")
    allowed = {str(r) for (r,) in db.session.query(StageEntry.registration_id)
               .filter_by(stage_id=stage.id, group_number=lobby.group_number)}
    system = event.points_system or default_points(event.game)
    table, kill = system["placement"], Decimal(str(system["kill"]))
    placements, seen, saved = set(), set(), []
    for row in rows:
        rid = str((row or {}).get("registration_id") if isinstance(row, dict) else "").lower()
        if rid not in allowed or rid in seen:
            raise EventError("Each team of this group can appear once", "results")
        place = _whole(row.get("placement"), "results", "Placement", 1, len(allowed))
        if place in placements:
            raise EventError(f"Two teams have placement {place}", "results")
        seen.add(rid)
        placements.add(place)
        kills = _whole(row.get("kills") or 0, "results", "Kills", 0, 200)
        penalty = _amount(row.get("penalty"), "results", "Penalty")
        if penalty > 1000:
            raise EventError("The penalty is too high", "results")
        earned = Decimal(str(table[place - 1] if place <= len(table) else 0))
        saved.append(LobbyResult(lobby_id=lobby.id, registration_id=rid, placement=place, kills=kills, penalty=penalty,
                                 placement_points=earned, points=earned + kills * kill - penalty))
    if saved and 1 not in placements:
        raise EventError("Enter which team came first", "results")
    LobbyResult.query.filter_by(lobby_id=lobby.id).delete()
    db.session.flush()
    db.session.add_all(saved)
    lobby.results_at = _now() if saved else None
    db.session.flush()
    save_provisional(event)
    db.session.commit()
    return lobby


def _table(event_id, stage):
    """Totals of every team in the stage, not ranked yet."""
    rows = {}
    for entry, team_id, name in (
            db.session.query(StageEntry, Team.id, Team.team_name)
            .join(Registration, Registration.id == StageEntry.registration_id).join(Team, Team.id == Registration.team_id)
            .filter(StageEntry.stage_id == stage.id)
            .order_by(StageEntry.group_number.asc(), StageEntry.slot_number.asc())):
        rows[entry.registration_id] = {
            "registration_id": str(entry.registration_id), "team_id": str(team_id), "team_name": name,
            "group_number": entry.group_number, "slot_number": entry.slot_number, "played": 0, "wins": 0,
            "placement_points": 0.0, "kills": 0, "penalty": 0.0, "points": 0.0, "last_placement": None}
    for result in (db.session.query(LobbyResult).join(Lobby, Lobby.id == LobbyResult.lobby_id)
                   .filter(Lobby.stage_id == stage.id).order_by(Lobby.match_number.asc())):
        row = rows.get(result.registration_id)
        if not row:
            continue
        row["played"] += 1
        row["wins"] += result.placement == 1
        row["kills"] += result.kills
        for key in ("placement_points", "penalty", "points"):
            row[key] = round(row[key] + float(getattr(result, key)), 2)
        row["last_placement"] = result.placement
    return list(rows.values())


def _key(row):
    """Points, then wins, placement points, kills, and the placement in the last match."""
    return (not row["played"], -row["points"], -row["wins"], -row["placement_points"], -row["kills"],
            row["last_placement"] or 999)


def _ranked(rows, across=False):
    """Rank inside each group. ``across`` puts all group winners first, then all runners-up, and so on."""
    out = []
    for group in sorted({r["group_number"] for r in rows}):
        previous = None
        for index, row in enumerate(sorted((r for r in rows if r["group_number"] == group), key=_key), start=1):
            rank = previous["rank"] if previous and _key(previous) == _key(row) else index
            previous = {**row, "rank": rank}
            out.append(previous)
    return sorted(out, key=lambda r: (r["rank"], _key(r))) if across else out


def event_standings(event):
    """Final order: the teams of the last stage that has results, then the teams that went out before it."""
    out, placed = [], set()
    for stage in reversed(_stages(event.id)):
        rows = [r for r in _table(event.id, stage) if r["team_id"] not in placed]
        if not any(r["played"] for r in rows):
            continue
        offset, previous = len(out), None
        for index, row in enumerate(sorted(rows, key=_key), start=1):
            tied = previous and _key(previous) == _key(row)
            out.append({"team_id": row["team_id"], "team_name": row["team_name"], "points": row["points"],
                        "rank": out[-1]["rank"] if tied else offset + index, "stage": stage.name})
            placed.add(row["team_id"])
            previous = row
    return out


def lobby_payload(lobby, results=None, private=True):
    out = {
        "id": str(lobby.id), "group_number": lobby.group_number, "match_number": lobby.match_number,
        "map_name": lobby.map_name, "scheduled_at": lobby.scheduled_at.isoformat() if lobby.scheduled_at else None,
        "room_released_at": lobby.room_released_at.isoformat() if lobby.room_released_at else None,
        "results_at": lobby.results_at.isoformat() if lobby.results_at else None,
        "results": results or []}
    if private:
        out.update(room_id=lobby.room_id, room_password=lobby.room_password)
    return out


def stages_payload(event):
    results = {}
    for r in (db.session.query(LobbyResult).join(Lobby, Lobby.id == LobbyResult.lobby_id)
              .filter(Lobby.event_id == event.id).order_by(LobbyResult.placement.asc())):
        results.setdefault(r.lobby_id, []).append({
            "registration_id": str(r.registration_id), "placement": r.placement, "kills": r.kills,
            "penalty": float(r.penalty), "placement_points": float(r.placement_points), "points": float(r.points)})
    lobbies = {}
    for lobby in Lobby.query.filter_by(event_id=event.id).order_by(Lobby.group_number.asc(), Lobby.match_number.asc()):
        lobbies.setdefault(lobby.stage_id, []).append(lobby_payload(lobby, results.get(lobby.id)))
    out = []
    for stage in _stages(event.id):
        table = _ranked(_table(event.id, stage))
        mine = lobbies.get(stage.id, [])
        out.append({"id": str(stage.id), "position": stage.position, "name": stage.name, "group_count": stage.group_count,
                    "finished": bool(mine) and all(m["results_at"] for m in mine),
                    "groups": [{"group_number": n, "name": group_name(n),
                                "standings": [r for r in table if r["group_number"] == n],
                                "lobbies": [m for m in mine if m["group_number"] == n]}
                               for n in range(1, stage.group_count + 1)]})
    return out
