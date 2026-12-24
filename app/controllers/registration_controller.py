# app/controllers/registration_controller.py
from flask import Blueprint, request, jsonify
from flask_jwt_extended import jwt_required

from app.controllers.event_controller import (
    _registration_payloads, _vendor_id, require_tournament_plan, tournaments_changed,
)
from app.models.event import Event
from app.services import tournament_entries
from app.services.event_service import EventError

bp_regs = Blueprint('registrations', __name__, url_prefix='/api/vendor/events/<uuid:event_id>/registrations')
bp_regs.before_request(require_tournament_plan)


def _event(event_id):
    return Event.query.filter_by(id=event_id, vendor_id=_vendor_id()).first_or_404()


def _body():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise EventError("A JSON object is required")
    return body


@bp_regs.get('/')
@jwt_required()
def list_registrations(event_id):
    _event(event_id)
    return jsonify(_registration_payloads(event_id)), 200


@bp_regs.post('/')
@jwt_required()
def add_walk_in(event_id):
    """Team that signed up at the counter or on WhatsApp.
    Body: {team_name, contact_name?, contact_phone?, players?: [names], paid?, checked_in?, notes?}"""
    reg = tournament_entries.add_walk_in(_event(event_id), _body())
    tournaments_changed(_vendor_id())
    return jsonify({"id": str(reg.id), "team_id": str(reg.team_id), "status": reg.status}), 201


@bp_regs.patch('/<uuid:registration_id>')
@jwt_required()
def update_registration(event_id, registration_id):
    """Body, any of: {checked_in, status: confirmed|canceled, team_name, players, contact_name, contact_phone, notes}"""
    reg = tournament_entries.update_entry(_event(event_id), registration_id, _body())
    tournaments_changed(_vendor_id())
    return jsonify({"ok": True, "status": reg.status}), 200


@bp_regs.patch('/<uuid:registration_id>/payment')
@jwt_required()
def update_payment_status(event_id, registration_id):
    tournament_entries.set_payment(_event(event_id), registration_id, _body().get("payment_status"))
    tournaments_changed(_vendor_id())
    return jsonify({"ok": True}), 200
