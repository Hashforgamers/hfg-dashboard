"""/api/organizer/public: pages that open with a private link and no sign-in.

entry/<token>    the captain: pay the college, passes, disputes, prize
pass/<token>     one player's pass
sponsor/<token>  a sponsor reads the offer and accepts it
approval/<token> a college faculty member confirms
"""
from flask import Blueprint, abort, jsonify, request
from sqlalchemy.exc import IntegrityError

from app.extension.extensions import db
from app.models.event import Event
from app.models.organizer import Organizer
from app.models.registration import Registration
from app.models.team import Team
from app.models.winner import Winner
from app.services import host_secrets, host_verification as verification, tournament_disputes, tournament_passes, tournament_sponsors
from app.services.event_service import EventError
from app.services.tournament_entries import _now, _text

bp_host_public = Blueprint("host_public", __name__, url_prefix="/api/organizer/public")


@bp_host_public.after_request
def private(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@bp_host_public.errorhandler(EventError)
def rejected(error):
    db.session.rollback()
    return jsonify(error.payload()), error.status


@bp_host_public.errorhandler(404)
def missing(_):
    return jsonify(error="This link does not work. Ask for a new one.", field=None, code="not_found"), 404


def body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


# ─── The captain's page ───────────────────────────────────────────────────────

def _entry(token):
    reg = Registration.query.filter_by(entry_token=token).first_or_404()
    event = db.session.get(Event, reg.event_id)
    if not event.organizer_id:
        abort(404)
    return reg, event


def _prize(reg, event):
    winner = Winner.query.filter_by(event_id=event.id, team_id=reg.team_id).first()
    prize = next((p for p in event.prize_breakdown or [] if winner and p["rank"] == winner.rank), None)
    if not prize:
        return None
    details = host_secrets.unseal_json(reg.prize_details)
    return {**prize, "paid_at": winner.prize_paid_at.isoformat() if winner.prize_paid_at else None, "reference": winner.prize_reference,
            "confirmed_at": winner.prize_confirmed_at.isoformat() if winner.prize_confirmed_at else None,
            "send_to": {"name": details["name"], "to": details.get("upi") or f"account ending {details['account'][-4:]}"} if details else None}


def _entry_payload(reg, event):
    organizer = db.session.get(Organizer, event.organizer_id)
    open_entry = reg.status != "canceled" and event.status in {"published", "ongoing"}
    fee = float(event.registration_fee or 0)
    passes = tournament_passes.sync([reg]).get(reg.id, []) if reg.status == "confirmed" else []
    until = tournament_disputes.closes_at(event)
    return {"event": tournament_passes.public_event(event), "team": db.session.get(Team, reg.team_id).team_name, "status": reg.status,
            "approval": event.entry_approval, "fee": fee, "payment_status": reg.payment_status,
            # The college receives the fee itself. Hash only shows where to pay.
            "pay_to": verification.payment_details(organizer) if open_entry and fee and reg.payment_status != "paid" else None,
            "payment_reference": reg.payment_reference, "payment_sent_at": reg.payment_sent_at.isoformat() if reg.payment_sent_at else None,
            "pay_note": reg.id.hex[:8].upper(), "passes": [{**tournament_passes.pass_payload(p), "token": p.token} for p in passes],
            "disputes": tournament_disputes.of_entry(reg), "dispute_until": until.isoformat() if until else None, "prize": _prize(reg, event)}


@bp_host_public.get("/entry/<uuid:token>")
def get_entry(token):
    return jsonify(_entry_payload(*_entry(token))), 200


@bp_host_public.post("/entry/<uuid:token>/paid")
def post_paid(token):
    """{reference}: the number of the UPI or bank transfer, which the host compares with the college account."""
    reg, event = _entry(token)
    Event.query.filter_by(id=event.id).with_for_update().one()
    db.session.refresh(reg)
    if reg.payment_status == "paid" or reg.status == "canceled" or not event.registration_fee or event.status not in {"published", "ongoing"}:
        raise EventError("This entry has nothing to pay", code="closed", status=409)
    reference = _text(body().get("reference"), 40, "reference", "Payment number", required=True).upper().replace(" ", "")
    if not reference.isalnum() or not 8 <= len(reference) <= 40:
        raise EventError("Enter the UPI or bank reference number from your payment app", "reference")
    # One payment pays for one entry, also across tournaments. The database makes sure of it.
    reg.payment_reference, reg.payment_sent_at, reg.payment_status = reference, _now(), "pending"
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise EventError("Another team already used this payment number", "reference", "used", 409)
    return jsonify(_entry_payload(reg, event)), 200


@bp_host_public.post("/entry/<uuid:token>/disputes")
def post_dispute(token):
    reg, event = _entry(token)
    tournament_disputes.open_dispute(event, reg, body())
    return jsonify(_entry_payload(reg, event)), 201


@bp_host_public.post("/entry/<uuid:token>/disputes/<uuid:dispute_id>/escalate")
def post_escalate(token, dispute_id):
    reg, event = _entry(token)
    tournament_disputes.escalate(reg, dispute_id, body().get("reason"))
    return jsonify(_entry_payload(reg, event)), 200


@bp_host_public.put("/entry/<uuid:token>/prize")
def put_prize(token):
    """{name, upi | account + ifsc}: where the host sends the prize. Or {received: true}."""
    reg, event = _entry(token)
    winner = Winner.query.filter_by(event_id=event.id, team_id=reg.team_id).with_for_update().first()
    if not _prize(reg, event):
        raise EventError("This team has no prize", code="no_prize", status=404)
    if body().get("received"):
        if not winner.prize_paid_at:
            raise EventError("The host has not marked this prize as paid yet", code="not_paid", status=409)
        winner.prize_confirmed_at = winner.prize_confirmed_at or _now()
    elif winner.prize_paid_at:
        raise EventError("The host already paid this prize", code="prize_paid", status=409)
    else:
        reg.prize_details = host_secrets.seal_json(verification.clean_account(body()))
    db.session.commit()
    return jsonify(_entry_payload(reg, event)), 200


@bp_host_public.get("/pass/<string(length=32):token>")
def get_pass(token):
    return jsonify(tournament_passes.public_pass(token)), 200


# ─── Sponsor ──────────────────────────────────────────────────────────────────

def _sponsor(row):
    event = db.session.get(Event, row.event_id)
    return {"event": tournament_passes.public_event(event), "name": row.name, "logo_url": row.logo_url, "amount": float(row.amount or 0),
            "presenter": row.presenter, "promises": [p["text"] for p in row.promises or []], "status": row.status,
            "open": row.status == "talking" and event.status not in {"canceled", "completed"}}


@bp_host_public.get("/sponsor/<uuid:token>")
def get_sponsor(token):
    return jsonify(_sponsor(tournament_sponsors.find(token))), 200


@bp_host_public.post("/sponsor/<uuid:token>")
def post_sponsor(token):
    return jsonify(_sponsor(tournament_sponsors.answer(token, bool(body().get("accept"))))), 200


# ─── College approval ─────────────────────────────────────────────────────────

def _approval(o):
    return {"college": o.name, "city": o.city, "person": o.contact_name, "about": o.about, "name": o.committee_name, "role": o.committee_role,
            "payment": host_secrets.unseal_json(o.payment_details) if o.committee_confirmed_at else None,
            "confirmed_at": o.committee_confirmed_at.isoformat() if o.committee_confirmed_at else None}


@bp_host_public.get("/approval/<token>")
def get_approval(token):
    return jsonify(_approval(verification.find_approval(token))), 200


@bp_host_public.post("/approval/<token>")
def post_approval(token):
    return jsonify({**_approval(verification.answer_approval(token, body())), "answered": True}), 200
