"""Hash super admin: onboard, verify and manage tournament hosts and their tournaments.

Called server to server by hfg-onboard with the shared SUPER_ADMIN_API_KEY, like the delay strike rules. hfg-onboard
checks the staff member's role, writes the audit log and passes the member's name as ``actor``.
"""
from flask import Blueprint, jsonify, request
from sqlalchemy import func, or_, text

from app.controllers.delay_strikes_controller import require_admin_key
from app.controllers.event_controller import _entry_counts
from app.extension.extensions import db
from app.models.event import Event
from app.models.organizer import Organizer, OrganizerMember
from app.services import admin_tournaments, event_service, organizer_accounts as accounts, organizer_tournaments as tournaments
from app.services import host_billing, host_settings, host_verification as verification, tournament_disputes
from app.services.event_service import EventError

bp_admin_organizers = Blueprint("admin_organizers", __name__, url_prefix="/api/admin/organizers")
bp_admin_organizers.before_request(require_admin_key)
PAGE = 200

@bp_admin_organizers.after_request
def private(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp_admin_organizers.errorhandler(EventError)
def rejected(error):
    db.session.rollback()
    return jsonify(success=False, message=str(error), field=error.field, code=error.code), error.status


def ok(data=None, status=200):
    return jsonify(success=True, data=data), status


def body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def actor():
    return str(body().get("actor") or "Hash admin").strip()[:120] or "Hash admin"


def find(organizer_id):
    return Organizer.query.filter_by(id=organizer_id).first_or_404()


def _payload(organizer):
    return {**accounts.organizer_payload(organizer), "admin_note": organizer.admin_note,
            "created_at": accounts._iso(organizer.created_at), "reviewed_at": accounts._iso(organizer.reviewed_at),
            "reviewed_by": organizer.reviewed_by}


def _tournaments(events, by_event):
    counts, needs = _entry_counts([e.id for e in events]), tournaments.attention(events)
    return [{"id": str(e.id), "organizer_id": e.organizer_id, "title": e.title, "game": e.game, "status": "ongoing" if e.status == "published" and needs[e.id]["playing"] else e.status,
             "start_at": e.start_at.isoformat(), "end_at": e.end_at.isoformat(), "visibility": e.visibility,
             "registration_fee": float(e.registration_fee or 0), "prize_pool": float(e.prize_pool or 0),
             "capacity_team": e.capacity_team, "entries_count": counts.get(e.id, (0, 0))[0],
             "disputes": needs[e.id]["disputes"], **by_event.get(e.id, {"prizes_due": 0, "prizes_overdue": 0})}
            for e in event_service.sync_event_statuses(events)]


@bp_admin_organizers.get("")
def overview():
    """?status=submitted&q=text. Counts cover every host; drafts without a name are only counted."""
    by_event, by_host = admin_tournaments.prizes()
    query = Organizer.query
    status, search = request.args.get("status"), (request.args.get("q") or "").strip()[:80]
    if status:
        query = query.filter_by(status=status)
    if search:
        like = "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        emails = db.session.query(OrganizerMember.organizer_id).filter(OrganizerMember.email.ilike(like))
        query = query.filter(or_(Organizer.name.ilike(like), Organizer.city.ilike(like), Organizer.phone.ilike(like),
                                 Organizer.id.in_(emails)))
    found = query.order_by((Organizer.status == "submitted").desc(), Organizer.updated_at.desc()).limit(PAGE).all()
    ids = [o.id for o in found]
    owners = {}
    for member in OrganizerMember.query.filter(OrganizerMember.organizer_id.in_(ids), OrganizerMember.role == "owner").order_by(
            OrganizerMember.created_at.desc()):
        owners[member.organizer_id] = member.email
    events = dict(db.session.query(Event.organizer_id, func.count(Event.id)).filter(
        Event.organizer_id.in_(ids), Event.status != "draft").group_by(Event.organizer_id).all())
    counts = dict(db.session.query(Organizer.status, func.count(Organizer.id)).group_by(Organizer.status).all())
    return ok({
        "counts": {s: counts.get(s, 0) for s in ("submitted", "verified", "draft", "rejected", "suspended")},
        "to_do": {"disputes": sum(d["status"] == "escalated" for d in tournament_disputes.for_hash()),
                  "refunds": host_billing.refunds_due()},
        "prizes_due": sum(p["prizes_due"] for p in by_host.values()),
        "prizes_overdue": sum(p["prizes_overdue"] for p in by_host.values()),
        "organizers": [{**_payload(o), "owner_email": owners.get(o.id), "tournaments": events.get(o.id, 0),
                        **by_host.get(o.id, {"prizes_due": 0, "prizes_overdue": 0})} for o in found]})


@bp_admin_organizers.get("/tournaments")
def all_tournaments():
    """?page=1&run_by=host|cafe&status=&q=&prize=due|overdue. Without a page: the newest host tournaments, as older consoles ask."""
    page = request.args.get("page", type=int)
    if page is not None:
        args = request.args
        events, by_event, paging = admin_tournaments.search(args.get("run_by"), args.get("status"), args.get("q"), args.get("prize"), page)
        owners = admin_tournaments.run_by(events)
        return ok({"tournaments": [{**row, **owners[e.id]} for e, row in zip(events, _tournaments(events, by_event))], **paging})
    events = Event.query.filter(Event.organizer_id.isnot(None), Event.status != "draft").order_by(
        Event.start_at.desc()).limit(PAGE).all()
    names = dict(db.session.query(Organizer.id, Organizer.name).all())
    return ok([{**row, "organizer_name": names.get(row["organizer_id"])} for row in _tournaments(events, admin_tournaments.prizes()[0])])


@bp_admin_organizers.get("/tournaments/<uuid:event_id>")
def one_tournament(event_id):
    event = admin_tournaments.find(event_id)
    return ok({**_tournaments([event], admin_tournaments.prizes()[0])[0], **admin_tournaments.run_by([event])[event.id],
               **admin_tournaments.detail(event)})


def _reason():
    reason = str(body().get("reason") or "").strip()
    if not reason:
        raise EventError("Write a reason. Teams see it.", "reason")
    return reason


@bp_admin_organizers.post("/tournaments/<uuid:event_id>/cancel")
def cancel_any(event_id):
    """Any tournament, run by a host or by a cafe."""
    event, reason = admin_tournaments.find(event_id), _reason()
    if admin_tournaments.cancel(event, reason) and event.organizer_id:
        accounts.log(event.organizer_id, "Hash", f"Canceled {event.title}", event.id)
        db.session.commit()
    return ok()


@bp_admin_organizers.post("/tournaments/<uuid:event_id>/visibility")
def visibility_of_any(event_id):
    """Take a tournament off the website and app, or put it back, without canceling it."""
    event, visible = admin_tournaments.find(event_id), body().get("visible") is True
    event.visibility = visible
    if event.organizer_id:
        accounts.log(event.organizer_id, "Hash", f"{'Showed' if visible else 'Hid'} {event.title}", event.id)
    db.session.commit()
    admin_tournaments.tell_cafe(event)
    return ok({"visibility": visible})


@bp_admin_organizers.post("")
def create():
    organizer = accounts.create_by_hash(body(), actor())
    return ok({**_payload(organizer), "email_sent": organizer.email_sent}, 201)


@bp_admin_organizers.get("/<int:organizer_id>")
def detail(organizer_id):
    organizer = find(organizer_id)
    events = Event.query.filter_by(organizer_id=organizer.id).order_by(Event.start_at.desc()).limit(PAGE).all()
    members = OrganizerMember.query.filter_by(organizer_id=organizer.id).order_by(OrganizerMember.created_at.asc()).all()
    return ok({"organizer": _payload(organizer), "members": [accounts.member_payload(m) for m in members],
               "tournaments": _tournaments(events, admin_tournaments.prizes()[0]),
               "verification": {**verification.payload(organizer, for_hash=True), "open": verification.open_checks(organizer)},
               "payments": host_billing.of_host(organizer.id),
               "activity": tournaments.activity_payload(organizer.id, limit=100)})


@bp_admin_organizers.patch("/<int:organizer_id>")
def edit(organizer_id):
    organizer, patch = find(organizer_id), body()
    if "admin_note" in patch:
        organizer.admin_note = str(patch["admin_note"] or "").strip()[:2000] or None
    profile = {k: v for k, v in patch.items() if k not in {"actor", "admin_note"}}
    if profile:
        organizer = accounts.update_profile(organizer, profile, by_hash=True)
        accounts.log(organizer.id, "Hash", "Changed the profile")
    db.session.commit()
    return ok(_payload(organizer))


@bp_admin_organizers.delete("/<int:organizer_id>")
def delete(organizer_id):
    organizer = Organizer.query.filter_by(id=organizer_id).with_for_update().first_or_404()
    if Event.query.filter_by(organizer_id=organizer.id).first():
        raise EventError("This host has tournaments. Suspend it instead.", code="has_tournaments", status=409)
    if host_billing.of_host(organizer.id):
        raise EventError("This host has paid Hash. Suspend it instead.", code="has_payments", status=409)
    host_billing.TournamentPayment.query.filter_by(organizer_id=organizer.id).delete()
    db.session.delete(organizer)
    db.session.commit()
    return ok()


@bp_admin_organizers.post("/<int:organizer_id>/decision")
def decision(organizer_id):
    organizer = accounts.decide(find(organizer_id), body().get("action"), body().get("note"), actor(), body().get("waive"))
    return ok({**_payload(organizer), "email_sent": organizer.email_sent})


@bp_admin_organizers.post("/<int:organizer_id>/team")
def add_member(organizer_id):
    organizer = find(organizer_id)
    member = accounts.add_member(organizer, "The Hash team", body())
    accounts.log(organizer.id, "Hash", f"Added {member.email} as {member.role}")
    db.session.commit()
    return ok({**accounts.member_payload(member), "email_sent": member.email_sent}, 201)


@bp_admin_organizers.patch("/<int:organizer_id>/team/<int:member_id>")
def edit_member(organizer_id, member_id):
    member = accounts.update_member(find(organizer_id), member_id, body())
    accounts.log(organizer_id, "Hash", f"Changed {member.email} to {member.role}")
    db.session.commit()
    return ok(accounts.member_payload(member))


@bp_admin_organizers.delete("/<int:organizer_id>/team/<int:member_id>")
def remove_member(organizer_id, member_id):
    email = accounts.remove_member(find(organizer_id), member_id)
    accounts.log(organizer_id, "Hash", f"Removed {email}")
    db.session.commit()
    return ok()


@bp_admin_organizers.post("/<int:organizer_id>/tournaments/<uuid:event_id>/cancel")
def cancel(organizer_id, event_id):
    Event.query.filter_by(id=event_id, organizer_id=organizer_id).first_or_404()
    return cancel_any(event_id)


@bp_admin_organizers.post("/<int:organizer_id>/tournaments/<uuid:event_id>/visibility")
def visibility(organizer_id, event_id):
    Event.query.filter_by(id=event_id, organizer_id=organizer_id).first_or_404()
    return visibility_of_any(event_id)


# ─── Documents ────────────────────────────────────────────────────────────────

@bp_admin_organizers.post("/<int:organizer_id>/documents/<uuid:document_id>/open")
def open_document(organizer_id, document_id):
    """POST, so that hfg-onboard asks for write rights and records who opened an identity document."""
    return ok(verification.read_document(organizer_id, document_id))


@bp_admin_organizers.post("/<int:organizer_id>/documents/<uuid:document_id>")
def review_document(organizer_id, document_id):
    row = verification.review_document(organizer_id, document_id, bool(body().get("accept")), body().get("note"), actor())
    accounts.log(organizer_id, "Hash", f"{'Accepted' if row.status == 'accepted' else 'Refused'} the {verification.KINDS[row.kind]}")
    db.session.commit()
    return ok()


@bp_admin_organizers.put("/<int:organizer_id>/payment-details")
def payment_details(organizer_id):
    """{payment: {name, upi | account + ifsc}} that players of a college pay to, or null to take it away."""
    organizer = verification.set_payment_details(organizer_id, body().get("payment"), actor())
    accounts.log(organizer_id, "Hash", "Set where players pay" if organizer.payment_set_at else "Removed where players pay")
    db.session.commit()
    return ok()


# ─── Money, disputes and settings ─────────────────────────────────────────────

@bp_admin_organizers.get("/money")
def money():
    return ok(host_billing.for_hash())


@bp_admin_organizers.post("/refunds/<uuid:payment_id>")
def send_back(payment_id):
    row = host_billing.refund(host_billing.TournamentPayment.query.filter_by(id=payment_id).first_or_404())
    if row.status != "refunded":
        raise EventError(f"Razorpay did not accept the refund: {row.problem}", code="refund_failed", status=409)
    accounts.log(row.organizer_id, "Hash", f"Sent back ₹{row.amount:,.0f}", row.event_id)
    db.session.commit()
    return ok()


@bp_admin_organizers.get("/disputes")
def disputes():
    return ok(tournament_disputes.for_hash(closed=request.args.get("status") == "closed"))


@bp_admin_organizers.post("/disputes/<uuid:dispute_id>")
def close_dispute(dispute_id):
    row = tournament_disputes.close(dispute_id, body().get("decision"), actor())
    accounts.log(row.organizer_id, "Hash", "Answered a complaint", row.event_id)
    db.session.commit()
    return ok()


@bp_admin_organizers.get("/settings")
def get_settings():
    return ok(host_settings.get())


@bp_admin_organizers.patch("/settings")
def patch_settings():
    return ok(host_settings.save(body(), actor()))
