"""Tells players with a Hash account what happened in their tournament: a row in the app's
notifications plus a push. Runs off the request thread; a failure never breaks the caller."""
import threading

from flask import current_app

from app.extension.extensions import db
from app.models.registration import Registration
from app.models.teamMember import TeamMember
from app.services import gamer_push
from app.services.demo_mode import side_effects_blocked


def _players(event_id, team_ids=None, active_only=True):
    query = (db.session.query(TeamMember.user_id, TeamMember.team_id)
             .join(Registration, Registration.team_id == TeamMember.team_id)
             .filter(Registration.event_id == event_id))
    if active_only:
        query = query.filter(Registration.status != "canceled")
    if team_ids is not None:
        query = query.filter(TeamMember.team_id.in_(team_ids))
    return query.distinct().all()


def _deliver(app, messages, event_id, source="cafe"):
    with app.app_context():
        for user_id, title, body in messages:
            try:
                gamer_push.save_notification(user_id, "tournament", event_id, title, body)
                gamer_push.push(user_id, title, body, {"type": "tournament", "event_id": event_id, "source": source},
                                background=False)
            except Exception:
                app.logger.exception("tournament notice failed user=%s", user_id)
            finally:
                db.session.remove()


def _send(event, messages):
    if not messages or side_effects_blocked(event.vendor_id):
        return
    app = current_app._get_current_object()
    threading.Thread(target=_deliver, args=(app, messages, str(event.id), "organizer" if event.organizer_id else "cafe"), name="tournament-notify", daemon=True).start()


def bracket_ready(event, matches):
    opponent = {}
    for m in matches:
        if m["round_number"] == 1:
            opponent[m["team_a_id"]] = m["team_b_name"]
            opponent[m["team_b_id"]] = m["team_a_name"]
    _send(event, [(uid, "Bracket is out", f"{event.title}: your first match is against {opponent[str(tid)]}."
                   if opponent[str(tid)] else f"{event.title}: you go straight to round 2.")
                  for uid, tid in _players(event.id) if str(tid) in opponent])


def canceled(event):
    body = f"{event.title} was canceled by the {'organizer' if event.organizer_id else 'cafe'}." + (f" {event.cancel_reason}" if event.cancel_reason else "")
    _send(event, [(uid, "Tournament canceled", body) for uid, _ in _players(event.id)])


def results(event, ranks):
    """``ranks``: {team_id: rank}."""
    _send(event, [(uid, "Results are out", f"{event.title}: your team finished #{ranks[str(tid)]}. Congratulations!"
                   if str(tid) in ranks else f"{event.title}: see the final results.")
                  for uid, tid in _players(event.id)])


def entry_decided(event, team_id, accepted):
    title, body = (("You're in", f"{event.title}: the organizer accepted your entry.") if accepted else
                   ("Entry not accepted", f"{event.title}: the organizer did not accept your entry."))
    _send(event, [(uid, title, body) for uid, _ in _players(event.id, [team_id], active_only=accepted)])


def room_open(event, team_ids, match_name, room_id, room_password):
    """The room ID goes only to the teams that play in it."""
    body = f"{event.title}, {match_name}. Room ID: {room_id}" + (f", password: {room_password}" if room_password else "")
    _send(event, [(uid, "Your room is open", body) for uid, _ in _players(event.id, team_ids)])


def announcement(event, text):
    _send(event, [(uid, event.title, text) for uid, _ in _players(event.id)])
