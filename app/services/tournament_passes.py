"""One pass with a QR code for each player, and the gate that scans it."""
import re

from app.extension.extensions import db
from app.models.event import Event
from app.models.host_platform import TournamentPass
from app.models.registration import Registration
from app.models.team import Team
from app.models.teamMember import TeamMember
from app.models.user import User
from app.services.event_service import EventError
from app.services.tournament_entries import _now


def _iso(value):
    return value.isoformat() if value else None


def sync(regs):
    """Makes the passes that are missing and removes those of players who left. A used pass always stays."""
    regs = [r for r in regs if r.status == "confirmed"]
    if not regs:
        return {}
    # The same lock as every other change to the entries, so two requests cannot make a pass twice.
    for event_id in sorted({r.event_id for r in regs}, key=str):
        db.session.query(Event.id).filter_by(id=event_id).with_for_update().one()
    teams = {t.id: t for t in Team.query.filter(Team.id.in_([r.team_id for r in regs])).populate_existing()}
    members = {}
    for team_id, user_id, name, username in (db.session.query(TeamMember.team_id, User.id, User.name, User.game_username)
                                             .join(User, User.id == TeamMember.user_id)
                                             .filter(TeamMember.team_id.in_(teams)).order_by(TeamMember.joined_at)):
        members.setdefault(team_id, []).append((user_id, name or username or "Player"))
    existing = {}
    for p in TournamentPass.query.filter(TournamentPass.registration_id.in_([r.id for r in regs])).populate_existing():
        existing.setdefault(p.registration_id, []).append(p)
    out = {}
    for reg in regs:
        team = teams[reg.team_id]
        wanted = members.get(team.id, []) + [(None, n) for n in team.guest_players or []]
        if not wanted:
            wanted = [(None, team.team_name)]
        have, keep = existing.get(reg.id, []), []
        for user_id, name in wanted:
            found = next((p for p in have if (p.user_id == user_id if user_id else p.user_id is None and p.name == name[:120])), None)
            if found:
                have.remove(found)
            else:
                found = TournamentPass(registration_id=reg.id, user_id=user_id, name=name[:120])
                db.session.add(found)
            keep.append(found)
        for old in have:
            if old.checked_in_at:
                keep.append(old)
            else:
                db.session.delete(old)
        out[reg.id] = keep
    db.session.commit()
    return out


def confirmed(event):
    return Registration.query.filter_by(event_id=event.id, status="confirmed").order_by(Registration.created_at).all()


def entry_url(reg):
    from app.services.organizer_accounts import workspace_url
    return f"{workspace_url()}/entry/{reg.entry_token}"


def send(event, regs):
    """Emails the captain the link to all passes of the team. Returns how many emails went out."""
    from app.services.organizer_accounts import _send
    sent = 0
    names = {t.id: t.team_name for t in Team.query.filter(Team.id.in_([r.team_id for r in regs]))}
    for reg in regs:
        if reg.contact_email:
            sent += bool(_send("tournament.entry_pass", reg.contact_email, {
                "tournament": event.title, "team": names[reg.team_id], "url": entry_url(reg),
                "venue": event.venue if event.venue_type == "venue" else ""}, {
                "name": "Entry passes (tournament)", "category": "transactional",
                "subject": "You are in: {{tournament}}", "preheader": "Open the passes of {{team}}.",
                "blocks": [
                    {"type": "heading", "text": "{{team}} is in", "level": 1},
                    {"type": "text", "text": "Your entry to {{tournament}} is confirmed. Each player has a pass with a QR code. "
                                             "Open them here and send every player their own."},
                    {"type": "details", "rows": [{"label": "Venue", "value": "{{venue}}", "show_if": "venue"}]},
                    {"type": "button", "label": "Open the passes", "url": "{{url}}"},
                    {"type": "text", "text": "Keep this link to yourself. It also opens disputes and the prize of your team."}]},
                background=len(regs) > 1))
    return sent


def pass_payload(p):
    return {"id": str(p.id), "name": p.name, "code": p.token[:8].upper(), "checked_in_at": _iso(p.checked_in_at)}


def gate_payload(event):
    regs = confirmed(event)
    passes = sync(regs)
    names = {t.id: t.team_name for t in Team.query.filter_by(event_id=event.id)}
    teams = [{"registration_id": str(r.id), "team": names.get(r.team_id), "players": [pass_payload(p) for p in passes.get(r.id, [])]}
             for r in regs]
    players = [p for t in teams for p in t["players"]]
    return {"event": {"id": str(event.id), "title": event.title, "venue": event.venue, "start_at": event.start_at.isoformat(),
                      "venue_type": event.venue_type, "status": event.status},
            "teams": teams, "players": len(players), "inside": sum(bool(p["checked_in_at"]) for p in players)}


def _find(value):
    """From a scanned link or a typed code of at least 8 characters."""
    code = re.sub(r"[^0-9a-f]", "", str(value or "").strip().split("?")[0].rstrip("/").split("/")[-1].lower())
    if len(code) == 32:
        return TournamentPass.query.filter_by(token=code)
    if len(code) == 8:
        return TournamentPass.query.filter(TournamentPass.token.startswith(code))
    raise EventError("This is not a Hash pass", "code", "not_a_pass", 404)


def scan(event, value, who):
    """Lets one player in. Scanning the same pass again says when it was used."""
    row = (_find(value).join(Registration, Registration.id == TournamentPass.registration_id)
           .filter(Registration.event_id == event.id).with_for_update(of=TournamentPass).first())
    if not row:
        raise EventError("This pass is not for this tournament", "code", "wrong_event", 404)
    reg = db.session.get(Registration, row.registration_id)
    team = db.session.get(Team, reg.team_id)
    if event.status == "canceled":
        raise EventError("This tournament was canceled", code="canceled", status=409)
    if reg.status != "confirmed":
        raise EventError(f"The entry of {team.team_name} was removed", "code", "entry_canceled", 409)
    first = row.checked_in_at is None
    if first:
        row.checked_in_at, row.checked_in_by = _now(), who[:254]
        reg.checked_in_at = reg.checked_in_at or row.checked_in_at
    passes = TournamentPass.query.filter_by(registration_id=reg.id).all()
    out = {"result": "in" if first else "used", "team": team.team_name, "player": pass_payload(row), "checked_in_by": row.checked_in_by,
           "inside": sum(p.checked_in_at is not None for p in passes), "of": len(passes)}
    db.session.commit()
    return out


def undo(event, pass_id):
    row = (TournamentPass.query.join(Registration, Registration.id == TournamentPass.registration_id)
           .filter(Registration.event_id == event.id, TournamentPass.id == pass_id).with_for_update(of=TournamentPass).first_or_404())
    row.checked_in_at = row.checked_in_by = None
    db.session.flush()
    if not TournamentPass.query.filter(TournamentPass.registration_id == row.registration_id, TournamentPass.checked_in_at.isnot(None)).first():
        db.session.get(Registration, row.registration_id).checked_in_at = None
    db.session.commit()


def public_pass(token):
    row = TournamentPass.query.filter_by(token=str(token)).first_or_404()
    reg = db.session.get(Registration, row.registration_id)
    event, team = db.session.get(Event, reg.event_id), db.session.get(Team, reg.team_id)
    return {**pass_payload(row), "token": row.token, "team": team.team_name, "valid": reg.status == "confirmed" and event.status != "canceled",
            "event": public_event(event)}


def public_event(event):
    from app.models.organizer import Organizer
    organizer = db.session.get(Organizer, event.organizer_id)
    return {"id": str(event.id), "title": event.title, "game": event.game, "start_at": event.start_at.isoformat(), "status": event.status,
            "venue_type": event.venue_type, "venue": event.venue, "host": organizer.name, "host_slug": organizer.slug,
            "banner": event.banner_image_url}
