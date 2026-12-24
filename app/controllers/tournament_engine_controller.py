from flask import Blueprint, request, jsonify
from flask_jwt_extended import jwt_required

from app.models.event import Event
from app.controllers.event_controller import _vendor_id, require_tournament_plan, tournaments_changed as _emit
from app.extension.extensions import db
from app.services import tournament_entries, tournament_notify
from app.services.event_service import EventError
from app.services.tournament_engine_service import (
    admin_result,
    clear_bracket,
    close_check_in,
    generate_single_elimination_bracket,
    get_bracket,
    list_matches,
    locked_match,
    open_check_in,
    resolve_dispute,
    start_match,
    update_match,
)


bp_tournament_engine = Blueprint("tournament_engine", __name__, url_prefix="/api/vendor/events/<uuid:event_id>")

bp_tournament_engine.before_request(require_tournament_plan)


def _event_for_vendor(event_id):
    return Event.query.filter_by(id=event_id, vendor_id=_vendor_id()).first_or_404()


@bp_tournament_engine.post("/check-in/open")
@jwt_required()
def open_event_check_in(event_id):
    event = _event_for_vendor(event_id)
    open_check_in(event)
    _emit(_vendor_id())
    return jsonify({"ok": True, "check_in_starts_at": event.check_in_starts_at.isoformat()}), 200


@bp_tournament_engine.post("/check-in/close")
@jwt_required()
def close_event_check_in(event_id):
    event = _event_for_vendor(event_id)
    close_check_in(event)
    _emit(_vendor_id())
    return jsonify({"ok": True, "check_in_ends_at": event.check_in_ends_at.isoformat()}), 200


@bp_tournament_engine.post("/bracket/generate")
@jwt_required()
def generate_bracket(event_id):
    event = _event_for_vendor(event_id)
    payload = request.get_json(silent=True) or {}
    try:
        bracket = generate_single_elimination_bracket(
            event,
            require_check_in=bool(payload.get("require_check_in", False)),
            force=bool(payload.get("force", False)),
            shuffle=bool(payload.get("shuffle", False)),
        )
    except ValueError as exc:
        if isinstance(exc, EventError):
            raise
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400
    tournament_notify.bracket_ready(event, [m for r in bracket["rounds"] for m in r["matches"]])
    _emit(_vendor_id())
    return jsonify(bracket), 201


@bp_tournament_engine.delete("/bracket")
@jwt_required()
def delete_bracket(event_id):
    event = tournament_entries.lock_event(_event_for_vendor(event_id))
    clear_bracket(event)
    db.session.commit()
    _emit(_vendor_id())
    return jsonify({"ok": True}), 200


@bp_tournament_engine.get("/bracket")
@jwt_required()
def get_event_bracket(event_id):
    _event_for_vendor(event_id)
    return jsonify(get_bracket(event_id)), 200


@bp_tournament_engine.get("/matches")
@jwt_required()
def get_event_matches(event_id):
    _event_for_vendor(event_id)
    return jsonify(list_matches(event_id)), 200


@bp_tournament_engine.patch("/matches/<uuid:match_id>")
@jwt_required()
def patch_match(event_id, match_id):
    _event_for_vendor(event_id)
    match = locked_match(event_id, match_id)
    payload = update_match(match, request.get_json(silent=True) or {})
    _emit(_vendor_id())
    return jsonify(payload), 200


@bp_tournament_engine.post("/matches/<uuid:match_id>/start")
@jwt_required()
def start_event_match(event_id, match_id):
    event = _event_for_vendor(event_id)
    match = locked_match(event_id, match_id)
    try:
        payload = start_match(event, match)
    except ValueError as exc:
        if isinstance(exc, EventError):
            raise
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400
    _emit(_vendor_id())
    return jsonify(payload), 200


@bp_tournament_engine.post("/matches/<uuid:match_id>/admin-result")
@jwt_required()
def admin_match_result(event_id, match_id):
    event = _event_for_vendor(event_id)
    match = locked_match(event_id, match_id)
    try:
        payload = admin_result(event, match, _vendor_id(), request.get_json(silent=True) or {})
        tournament_entries.save_provisional(event)
        db.session.commit()
    except ValueError as exc:
        if isinstance(exc, EventError):
            raise
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400
    _emit(_vendor_id())
    return jsonify(payload), 200


@bp_tournament_engine.post("/matches/<uuid:match_id>/resolve-dispute")
@jwt_required()
def resolve_match_dispute(event_id, match_id):
    event = _event_for_vendor(event_id)
    match = locked_match(event_id, match_id)
    try:
        payload = resolve_dispute(event, match, _vendor_id(), request.get_json(silent=True) or {})
        tournament_entries.save_provisional(event)
        db.session.commit()
    except ValueError as exc:
        if isinstance(exc, EventError):
            raise
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400
    _emit(_vendor_id())
    return jsonify(payload), 200
