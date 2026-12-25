"""Sponsors of a tournament: who they are, what they give and what the host promised them. They pay the host directly."""
from app.extension.extensions import db
from app.models.event import Event
from app.models.host_platform import TournamentSponsor
from app.services.event_service import EventError, _amount
from app.services.tournament_entries import _phone, _text

MAX = 20
SHOWN = 6
STATUSES = {"talking", "agreed", "paid", "declined"}


def _clean(value, new):
    from app.services.organizer_accounts import clean_email, web_address
    out = {}
    if new or "name" in value:
        out["name"] = _text(value.get("name"), 80, "name", "Name of the sponsor", required=True)
    for field, limit, label in (("contact_name", 120, "Contact name"), ("note", 500, "Note")):
        if field in value:
            out[field] = _text(value[field], limit, field, label)
    if "email" in value:
        out["email"] = clean_email(value["email"]) if value["email"] else None
    if "phone" in value:
        try:
            out["phone"] = _phone(value["phone"])
        except EventError as error:
            error.field = "phone"
            raise
    for field, label in (("logo_url", "The logo"), ("website_url", "The website")):
        if field in value:
            out[field] = web_address(value[field], field, label)
    if "amount" in value:
        out["amount"] = _amount(value["amount"], "amount", "Amount")
    if "presenter" in value:
        out["presenter"] = bool(value["presenter"])
    if "status" in value:
        if value["status"] not in STATUSES:
            raise EventError("Choose a status", "status")
        out["status"] = value["status"]
    if "promises" in value:
        rows = value["promises"] if isinstance(value["promises"], list) else []
        rows = [{"text": _text((r or {}).get("text"), 160, "promises", "Promise"), "done": bool((r or {}).get("done"))} for r in rows[:15]]
        out["promises"] = [r for r in rows if r["text"]]
    return out


def save(event, value, sponsor_id=None):
    values = _clean(value, sponsor_id is None)
    event = Event.query.filter_by(id=event.id).with_for_update().one()
    if sponsor_id:
        row = TournamentSponsor.query.filter_by(id=sponsor_id, event_id=event.id).with_for_update().first_or_404()
    else:
        if TournamentSponsor.query.filter_by(event_id=event.id).count() >= MAX:
            raise EventError(f"A tournament can have at most {MAX} sponsors", "name")
        row = TournamentSponsor(organizer_id=event.organizer_id, event_id=event.id)
        db.session.add(row)
    for key, item in values.items():
        setattr(row, key, item)
    db.session.flush()
    show_on_page(event)
    db.session.commit()
    return row


def remove(event, sponsor_id):
    event = Event.query.filter_by(id=event.id).with_for_update().one()
    db.session.delete(TournamentSponsor.query.filter_by(id=sponsor_id, event_id=event.id).with_for_update().first_or_404())
    db.session.flush()
    show_on_page(event)
    db.session.commit()


def show_on_page(event):
    """The public page and the poster show the sponsors that agreed or paid. Only one can present the tournament."""
    rows = (TournamentSponsor.query.filter(TournamentSponsor.event_id == event.id, TournamentSponsor.status.in_(("agreed", "paid")))
            .order_by(TournamentSponsor.presenter.desc(), TournamentSponsor.amount.desc(), TournamentSponsor.created_at).all())
    if sum(r.presenter for r in rows) > 1:
        raise EventError("Only one brand can present the tournament", "presenter")
    if len({r.name.lower() for r in rows}) != len(rows):
        raise EventError("Two sponsors have the same name", "name")
    event.sponsors = [{"name": r.name, "logo_url": r.logo_url or "", "url": r.website_url or "", "presenter": r.presenter} for r in rows[:SHOWN]]


def payload(row):
    from app.services.organizer_accounts import workspace_url
    return {"id": str(row.id), "name": row.name, "presenter": row.presenter, "logo_url": row.logo_url, "website_url": row.website_url,
            "contact_name": row.contact_name, "email": row.email, "phone": row.phone, "amount": float(row.amount or 0),
            "promises": row.promises or [], "note": row.note, "status": row.status, "offer_url": f"{workspace_url()}/sponsor/{row.token}"}


def of_event(event_id):
    return [payload(r) for r in TournamentSponsor.query.filter_by(event_id=event_id).order_by(TournamentSponsor.created_at)]


def send_link(event, sponsor_id):
    from app.models.organizer import Organizer
    from app.services.organizer_accounts import _send
    row = TournamentSponsor.query.filter_by(id=sponsor_id, event_id=event.id).first_or_404()
    if not row.email:
        raise EventError("Enter the sponsor's email first", "email")
    if row.status != "talking":
        raise EventError("This sponsor already answered", "status", "answered", 409)
    if not _send("tournament.sponsor", row.email, {
            "sponsor": row.name, "tournament": event.title, "host": db.session.get(Organizer, event.organizer_id).name,
            "amount": f"₹{row.amount:,.0f}" if row.amount else "", "url": payload(row)["offer_url"]}, {
            "name": "Sponsor offer (tournament)", "category": "transactional", "subject": "Sponsoring {{tournament}}",
            "preheader": "{{host}} sent you an offer.",
            "blocks": [{"type": "heading", "text": "{{sponsor}} and {{tournament}}", "level": 1},
                       {"type": "text", "text": "{{host}} would like you as a sponsor. The page lists what they offer you. Accept it "
                                                        "there, and then pay {{host}} directly."},
                       {"type": "details", "rows": [{"label": "Amount", "value": "{{amount}}", "highlight": True, "show_if": "amount"}]},
                       {"type": "button", "label": "Read the offer", "url": "{{url}}"}]}):
        raise EventError("The email could not be sent. Copy the link and send it yourself.", "email", "mail_failed", 502)


def answer(token, accept):
    row = TournamentSponsor.query.filter_by(token=token).first_or_404()
    event = Event.query.filter_by(id=row.event_id).with_for_update().one()
    row = TournamentSponsor.query.filter_by(id=row.id).populate_existing().with_for_update().one()
    if row.status != "talking" or event.status in {"canceled", "completed"}:
        raise EventError("This offer is closed. Contact the host.", code="closed", status=409)
    row.status = "agreed" if accept else "declined"
    db.session.flush()
    show_on_page(event)
    db.session.commit()
    return row


def find(token):
    return TournamentSponsor.query.filter_by(token=token).first_or_404()
