"""More of /api/organizer: verification, fees to Hash, gate, disputes and sponsors. Same sign-in and roles as organizer_controller."""
from flask import g, jsonify, request

from app.controllers.organizer_controller import T, access, body, bp_organizer, note, ok
from app.services import host_billing, host_verification as verification, organizer_tournaments as tournaments
from app.services import tournament_disputes, tournament_passes, tournament_sponsors
from app.services.event_service import EventError


def _who():
    return g.member.name or g.member.email


# ─── Verification ─────────────────────────────────────────────────────────────

@bp_organizer.get("/verification")
@access("owner")
def get_verification():
    host_billing.check_open_orders(organizer_id=g.organizer.id, purpose="verification")
    return jsonify(verification.payload(g.organizer)), 200


@bp_organizer.post("/verification/documents")
@access("owner")
def post_document():
    """multipart: file, kind, id_type, number, consent=1."""
    form = request.form
    verification.upload(g.organizer, form.get("kind"), request.files.get("file"), form.get("id_type"), form.get("number"),
                        form.get("consent") == "1")
    note(f"Uploaded the {verification.KINDS[form['kind']]}")
    return jsonify(verification.payload(g.organizer)), 201


@bp_organizer.post("/verification/committee")
@access("owner")
def post_committee():
    verification.ask_committee(g.organizer, body())
    note("Asked the college committee to confirm")
    return jsonify(verification.payload(g.organizer)), 200


@bp_organizer.post("/verification/fee")
@access("owner")
def post_fee():
    return jsonify(verification.start_fee(g.organizer)), 201


# ─── Fees to Hash ─────────────────────────────────────────────────────────────

@bp_organizer.get("/billing")
@access("fees")
def get_billing():
    return jsonify(host_billing.of_host(g.organizer.id)), 200


@bp_organizer.post("/payments/confirm")
@access("fees")
def post_confirm():
    """After Razorpay's window closed: {order_id, payment_id, signature}."""
    data = body()
    row = host_billing.confirm(g.organizer, data.get("order_id"), data.get("payment_id"), data.get("signature"))
    note(f"Paid ₹{row.amount:,.0f} to Hash", row.event_id)
    return ok()


@bp_organizer.post(T + "/platform-fee")
@access("fees")
def post_platform_fee(event_id):
    return jsonify(host_billing.start_platform(g.organizer, tournaments.find(g.organizer, event_id))), 201


# ─── Gate ─────────────────────────────────────────────────────────────────────

@bp_organizer.get(T + "/gate")
@access("gate")
def get_gate(event_id):
    return jsonify(tournament_passes.gate_payload(tournaments.find(g.organizer, event_id))), 200


@bp_organizer.post(T + "/gate/scan")
@access("gate")
def post_scan(event_id):
    return jsonify(tournament_passes.scan(tournaments.find(g.organizer, event_id), body().get("code"), _who())), 200


@bp_organizer.delete(T + "/gate/<uuid:pass_id>")
@access("gate")
def delete_scan(event_id, pass_id):
    tournament_passes.undo(tournaments.find(g.organizer, event_id), pass_id)
    note("Undid a check-in at the gate", event_id)
    return ok()


@bp_organizer.post(T + "/passes/send")
@access("run")
def post_passes(event_id):
    event = tournaments.find(g.organizer, event_id)
    if event.status not in {"published", "ongoing"}:
        raise EventError("This tournament is not open", code="closed", status=409)
    regs = tournament_passes.confirmed(event)
    if body().get("registration_id"):
        regs = [r for r in regs if str(r.id) == body()["registration_id"]]
    sent = tournament_passes.send(event, regs)
    note(f"Sent the passes to {sent} team{'' if sent == 1 else 's'}", event_id)
    return ok(sent=sent, without_email=sum(not r.contact_email for r in regs))


# ─── Disputes ─────────────────────────────────────────────────────────────────

@bp_organizer.post(T + "/disputes/<uuid:dispute_id>")
@access("disputes")
def post_dispute_decision(event_id, dispute_id):
    tournament_disputes.decide(tournaments.find(g.organizer, event_id), dispute_id, body().get("decision"), _who())
    note("Decided a dispute", event_id)
    return ok()


# ─── Sponsors ─────────────────────────────────────────────────────────────────

@bp_organizer.post(T + "/sponsors")
@access("sponsors")
def post_sponsor(event_id):
    row = tournament_sponsors.save(tournaments.find(g.organizer, event_id), body())
    note(f"Added the sponsor {row.name}", event_id)
    return jsonify(tournament_sponsors.payload(row)), 201


@bp_organizer.patch(T + "/sponsors/<uuid:sponsor_id>")
@access("sponsors")
def patch_sponsor(event_id, sponsor_id):
    row = tournament_sponsors.save(tournaments.find(g.organizer, event_id), body(), sponsor_id)
    note(f"Changed the sponsor {row.name}", event_id)
    return jsonify(tournament_sponsors.payload(row)), 200


@bp_organizer.delete(T + "/sponsors/<uuid:sponsor_id>")
@access("sponsors")
def delete_sponsor(event_id, sponsor_id):
    tournament_sponsors.remove(tournaments.find(g.organizer, event_id), sponsor_id)
    note("Removed a sponsor", event_id)
    return ok()


@bp_organizer.post(T + "/sponsors/<uuid:sponsor_id>/send")
@access("sponsors")
def send_sponsor(event_id, sponsor_id):
    tournament_sponsors.send_link(tournaments.find(g.organizer, event_id), sponsor_id)
    note("Sent a sponsor the offer", event_id)
    return ok()
