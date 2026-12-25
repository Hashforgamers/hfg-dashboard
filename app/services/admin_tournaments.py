"""Every tournament on Hash for the super admin: the ones hosts run and the ones cafes run.

A tournament's stored status is only brought up to date when someone opens it, so the filters
here work from its times, like event_service.derive_event_status does.
"""
from datetime import datetime, timezone

from sqlalchemy import case, func, or_, text

from app.extension.extensions import db
from app.models.event import Event
from app.models.organizer import Organizer
from app.models.registration import Registration
from app.models.team import Team
from app.models.tournamentMatch import TournamentMatch
from app.models.tournamentStage import TournamentStage
from app.models.vendor import Vendor
from app.models.winner import Winner
from app.services import event_service, tournament_entries, tournament_notify
from app.services.event_service import OVERRUN, EventError
from app.services.demo_mode import demo_vendor_ids

PAGE = 25
STATUSES = ("published", "ongoing", "completed", "canceled")

# Prizes a host has not marked as paid a week after the results are the first sign of trouble.
# Cafes hand prizes over at the counter and have no "paid" record, so they are not counted.
PRIZES = """
    SELECT e.organizer_id, e.id AS event_id, COUNT(*)::int AS due,
           COUNT(*) FILTER (WHERE w.published_at < now() - interval '7 days')::int AS overdue
    FROM winners w JOIN events e ON e.id = w.event_id
    WHERE e.organizer_id IS NOT NULL AND w.prize_paid_at IS NULL
      AND EXISTS (SELECT 1 FROM jsonb_array_elements(e.prize_breakdown) p WHERE (p->>'rank')::int = w.rank)
    GROUP BY e.organizer_id, e.id"""


def prizes():
    """({event_id: due and overdue}, {organizer_id: due and overdue})."""
    by_event, by_host = {}, {}
    for r in db.session.execute(text(PRIZES)).mappings():
        by_event[r["event_id"]] = {"prizes_due": r["due"], "prizes_overdue": r["overdue"]}
        total = by_host.setdefault(r["organizer_id"], {"prizes_due": 0, "prizes_overdue": 0})
        total["prizes_due"] += r["due"]
        total["prizes_overdue"] += r["overdue"]
    return by_event, by_host


def _status(now):
    playing = or_(*(db.session.query(model.id).filter(model.event_id == Event.id).exists() for model in (TournamentMatch, TournamentStage)))
    return case((Event.status.in_(("canceled", "completed")), Event.status),
                (Event.end_at < now - OVERRUN, "completed"), (or_(Event.start_at <= now, playing), "ongoing"), else_="published")


def search(run_by=None, status=None, q="", prize=None, page=1):
    """(events, by_event, {counts, page, pages, total}) for one page, newest start first."""
    for value, allowed in ((run_by, ("host", "cafe")), (status, STATUSES), (prize, ("due", "overdue"))):
        if value and value not in allowed:
            raise EventError("Unknown filter")
    by_event, _ = prizes()
    query = (db.session.query(Event).outerjoin(Vendor, Vendor.id == Event.vendor_id).outerjoin(Organizer, Organizer.id == Event.organizer_id)
             .filter(Event.status != "draft"))
    if demo_vendor_ids():
        query = query.filter(or_(Event.vendor_id.is_(None), Event.vendor_id.notin_(demo_vendor_ids())))
    if run_by:
        query = query.filter(Event.organizer_id.isnot(None) if run_by == "host" else Event.organizer_id.is_(None))
    q = (q or "").strip()[:80]
    if q:
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        query = query.filter(or_(Event.title.ilike(like), Event.game.ilike(like), Organizer.name.ilike(like), Vendor.cafe_name.ilike(like)))
    if prize:
        query = query.filter(Event.id.in_([i for i, p in by_event.items() if p[f"prizes_{prize}"]]))
    state = _status(datetime.now(timezone.utc))
    found = dict(query.with_entities(state, func.count(Event.id)).group_by(state).all())
    if status:
        query = query.filter(state == status)
    total = found.get(status, 0) if status else sum(found.values())
    pages = max(1, (total + PAGE - 1) // PAGE)
    page = min(max(1, page), pages)
    events = query.order_by(Event.start_at.desc(), Event.id).limit(PAGE).offset((page - 1) * PAGE).all()
    return events, by_event, {"counts": {s: found.get(s, 0) for s in STATUSES}, "page": page, "pages": pages, "total": total, "per_page": PAGE}


def run_by(events):
    """{event_id: who runs it}, with the ID that opens the host or the cafe."""
    hosts = dict(db.session.query(Organizer.id, Organizer.name).filter(Organizer.id.in_({e.organizer_id for e in events if e.organizer_id})).all())
    cafes = dict(db.session.query(Vendor.id, Vendor.cafe_name).filter(Vendor.id.in_({e.vendor_id for e in events if not e.organizer_id and e.vendor_id})).all())
    return {e.id: {"organizer_id": e.organizer_id, "organizer_name": hosts.get(e.organizer_id), "vendor_id": None, "cafe_name": None} if e.organizer_id
            else {"organizer_id": None, "organizer_name": None, "vendor_id": e.vendor_id, "cafe_name": cafes.get(e.vendor_id)} for e in events}


def find(event_id):
    return Event.query.filter(Event.id == event_id, Event.status != "draft").first_or_404()


def detail(event):
    """Entries, results and prizes, enough to answer a player or a host who writes to support."""
    players = tournament_entries.members_by_team(event.id)
    prize = {p["rank"]: p for p in event.prize_breakdown or []}
    iso = lambda at: at.isoformat() if at else None
    entries = (db.session.query(Registration, Team.team_name).join(Team, Team.id == Registration.team_id)
               .filter(Registration.event_id == event.id).order_by(Registration.created_at.asc()).all())
    winners = (db.session.query(Winner, Team.team_name).join(Team, Team.id == Winner.team_id)
               .filter(Winner.event_id == event.id).order_by(Winner.rank).all())
    return {
        "description": event.description, "rules": event.match_rules, "format": event.format, "venue_type": event.venue_type, "venue": event.venue,
        "registration_deadline": iso(event.registration_deadline), "payment_mode": event.payment_mode, "cancel_reason": event.cancel_reason,
        "entries": [{"id": str(r.id), "team_name": name, "status": r.status, "payment_status": r.payment_status, "payment_reference": r.payment_reference,
                     "contact_name": r.contact_name, "contact_phone": r.contact_phone, "contact_email": r.contact_email, "checked_in": bool(r.checked_in_at),
                     "players": players.get(r.team_id, []), "created_at": iso(r.created_at)} for r, name in entries],
        "winners": [{"rank": w.rank, "team_name": name, "prize": prize.get(w.rank), "paid_at": iso(w.prize_paid_at), "reference": w.prize_reference,
                     "confirmed_at": iso(w.prize_confirmed_at)} for w, name in winners],
    }


def tell_cafe(event):
    """Refresh the cafe's open dashboards. Call after the commit, or they read the old state."""
    from app.controllers.event_controller import tournaments_changed
    if event.vendor_id and not event.organizer_id:
        tournaments_changed(event.vendor_id, "event_updated", {"event_id": str(event.id), "status": event.status})


def cancel(event, reason):
    """Cancel for the host or cafe and tell the entered teams. True when it was not canceled already."""
    owner = {"organizer_id": event.organizer_id} if event.organizer_id else {"vendor_id": event.vendor_id}
    event, changed = event_service.cancel_event(owner, event.id, reason)
    if changed:
        tournament_notify.canceled(event)
        tell_cafe(event)
    return changed
