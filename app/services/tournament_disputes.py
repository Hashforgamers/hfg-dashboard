"""Disputes: a team writes and the host decides. The host runs the tournament, so its decision stands.
A team that thinks the host broke the rules can complain to Hash. Hash answers, and can warn, hide or suspend a host,
but it does not change results."""
from datetime import timedelta

from sqlalchemy import func

from app.extension.extensions import db
from app.models.event import Event
from app.models.host_platform import TournamentDispute
from app.models.organizer import Organizer
from app.models.registration import Registration
from app.models.team import Team
from app.models.winner import Winner
from app.services import host_settings
from app.services.event_service import EventError
from app.services.tournament_entries import _now

TOPICS = {"result", "cheating", "prize", "payment", "other"}
MAX_OPEN = 3


def _iso(value):
    return value.isoformat() if value else None


def _words(value, field, message):
    out = str(value or "").strip()
    if len(out) < 5:
        raise EventError(message, field)
    if len(out) > 1500:
        raise EventError("Use at most 1500 characters", field)
    return out


def closes_at(event):
    """Teams can dispute until a few days after the results."""
    first = db.session.query(func.min(Winner.published_at)).filter_by(event_id=event.id).scalar()
    return first + timedelta(days=host_settings.get()["dispute_days"]) if first else None


def _late(event):
    until = closes_at(event)
    return bool(until and until <= _now())


def open_dispute(event, reg, value):
    from app.services.organizer_accounts import web_address
    topic = value.get("topic")
    if topic not in TOPICS:
        raise EventError("Choose what this is about", "topic")
    body = _words(value.get("body"), "body", "Describe what happened")
    proof = web_address(value.get("proof_url"), "proof_url", "The proof link")
    event = Event.query.filter_by(id=event.id).with_for_update().one()
    if event.status in {"draft", "canceled"} or reg.status == "canceled":
        raise EventError("This entry is closed", code="closed", status=409)
    if topic not in {"prize", "payment"} and _late(event):
        raise EventError("The time for disputes about this tournament is over", code="too_late", status=409)
    mine = TournamentDispute.query.filter_by(registration_id=reg.id).filter(TournamentDispute.status.in_(("open", "escalated"))).count()
    if mine >= MAX_OPEN:
        raise EventError(f"You have {MAX_OPEN} open disputes. Wait for an answer first.", code="too_many", status=429)
    row = TournamentDispute(organizer_id=event.organizer_id, event_id=event.id, registration_id=reg.id, topic=topic, body=body, proof_url=proof)
    db.session.add(row)
    db.session.commit()
    return row


def decide(event, dispute_id, decision, who):
    row = TournamentDispute.query.filter_by(id=dispute_id, event_id=event.id).with_for_update().first_or_404()
    if row.status != "open":
        raise EventError("The team complained to Hash" if row.status == "escalated" else "This dispute already has a decision",
                         code="decided", status=409)
    row.decision = _words(decision, "decision", "Write your decision. The team sees it.")
    row.status, row.decided_by, row.decided_at = "decided", who[:254], _now()
    db.session.commit()
    _tell(row, "The host decided your dispute", row.decision)
    return row


def escalate(reg, dispute_id, reason):
    row = TournamentDispute.query.filter_by(id=dispute_id, registration_id=reg.id).with_for_update().first_or_404()
    if row.status != "decided":
        raise EventError("The host has to decide first" if row.status == "open" else "Hash already has your complaint", code="wrong_status", status=409)
    if row.topic not in {"prize", "payment"} and _late(db.session.get(Event, row.event_id)):
        raise EventError("The time for disputes about this tournament is over", code="too_late", status=409)
    row.appeal = _words(reason, "reason", "Say what the host did wrong")
    row.status, row.escalated_at = "escalated", _now()
    db.session.commit()
    return row


def close(dispute_id, decision, actor):
    """The answer of Hash staff to a complaint."""
    row = TournamentDispute.query.filter_by(id=dispute_id).with_for_update().first_or_404()
    if row.status != "escalated":
        raise EventError("This complaint is closed", code="closed", status=409)
    row.final_decision = _words(decision, "decision", "Write the answer. The team and the host see it.")
    row.status, row.closed_by, row.closed_at = "closed", actor[:160], _now()
    db.session.commit()
    _tell(row, "Hash answered your complaint", row.final_decision)
    return row


def _tell(row, subject, message):
    from app.services import tournament_passes
    from app.services.organizer_accounts import _send
    reg, event = db.session.get(Registration, row.registration_id), db.session.get(Event, row.event_id)
    if reg.contact_email:
        _send("tournament.dispute", reg.contact_email, {"subject": subject, "tournament": event.title, "message": message,
                                                        "url": tournament_passes.entry_url(reg)}, {
            "name": "Dispute decided (tournament)", "category": "transactional", "subject": "{{subject}}", "preheader": "{{tournament}}",
            "blocks": [{"type": "heading", "text": "{{subject}}", "level": 1}, {"type": "text", "text": "{{tournament}}\n\n{{message}}"},
                       {"type": "button", "label": "Open your entry", "url": "{{url}}"}]}, background=True)


def payload(row, team=None, event=None, organizer=None):
    return {"id": str(row.id), "event_id": str(row.event_id), "registration_id": str(row.registration_id), "topic": row.topic, "body": row.body,
            "proof_url": row.proof_url, "status": row.status, "decision": row.decision, "decided_at": _iso(row.decided_at),
            "appeal": row.appeal, "escalated_at": _iso(row.escalated_at), "final_decision": row.final_decision,
            "closed_at": _iso(row.closed_at), "created_at": _iso(row.created_at),
            **({"team": team} if team else {}), **({"event": event} if event else {}), **({"organizer": organizer} if organizer else {})}


def of_event(event_id):
    rows = (db.session.query(TournamentDispute, Team.team_name).join(Registration, Registration.id == TournamentDispute.registration_id)
            .join(Team, Team.id == Registration.team_id).filter(TournamentDispute.event_id == event_id)
            .order_by((TournamentDispute.status == "open").desc(), TournamentDispute.created_at.desc()).limit(300))
    return [{**payload(d, team), "decided_by": d.decided_by} for d, team in rows]


def of_entry(reg):
    return [payload(d) for d in TournamentDispute.query.filter_by(registration_id=reg.id).order_by(TournamentDispute.created_at.desc())]


def for_hash(closed=False):
    """Complaints to answer and disputes a host has left open, or the complaints Hash answered last."""
    rows = (db.session.query(TournamentDispute, Team.team_name, Event.title, Organizer.name)
            .join(Registration, Registration.id == TournamentDispute.registration_id).join(Team, Team.id == Registration.team_id)
            .join(Event, Event.id == TournamentDispute.event_id).join(Organizer, Organizer.id == TournamentDispute.organizer_id))
    if closed:
        rows = rows.filter(TournamentDispute.status == "closed").order_by(TournamentDispute.closed_at.desc()).limit(50)
    else:
        rows = rows.filter(TournamentDispute.status.in_(("escalated", "open"))).order_by(
            (TournamentDispute.status == "escalated").desc(), TournamentDispute.created_at).limit(200)
    return [{**payload(d, team, event, organizer), "organizer_id": d.organizer_id, "closed_by": d.closed_by} for d, team, event, organizer in rows]
