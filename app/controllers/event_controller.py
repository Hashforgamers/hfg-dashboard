from flask import Blueprint, request, jsonify, current_app
import time, datetime
import jwt  # PyJWT
from flask_jwt_extended import jwt_required, get_jwt
from app.services.event_service import (
    EventError, cancel_event, create_event, delete_draft, has_prize, list_events, sync_event_status, update_event,
)
from app.services import tournament_entries, tournament_notify
from app.services.cloudinary_event_service import CloudinaryEventImageService
from app.services.tournament_engine_service import list_matches
from app.services.websocket_service import socketio
from app.extension.extensions import db
from app.models.event import Event
from app.models.registration import Registration
from app.models.team import Team
from app.models.teamMember import TeamMember
from sqlalchemy import func

bp_events = Blueprint('events', __name__, url_prefix='/api/vendor/events')

@bp_events.before_request
def require_tournament_plan():
    if request.method=='OPTIONS': return
    from app.services.subscription_entitlements import require_feature
    from app.services.kiosk_security import vendor_identity, bearer_token, KioskError
    from flask_jwt_extended import verify_jwt_in_request
    if request.endpoint=='events.issue_jwt':
        try:
            identity=vendor_identity(bearer_token(),'tournaments.manage')
            supplied=(request.get_json(silent=True) or {}).get('vendor_id')
            if str(supplied)!=str(identity['vendor_id']): raise KioskError('vendor_mismatch',403)
            return require_feature(identity['vendor_id'],'tournaments')
        except KioskError as error:
            return jsonify(error=error.error_code),error.code
    verify_jwt_in_request()
    try: vendor_id=int((get_jwt().get('vendor') or {})['id'])
    except (KeyError,ValueError,TypeError): return jsonify(error='Vendor identity required'),403
    return require_feature(vendor_id,'tournaments')


@bp_events.app_errorhandler(EventError)
def event_error(error):
    db.session.rollback()
    return jsonify(error.payload()), error.status


def tournaments_changed(vendor_id, event=None, payload=None):
    """Refresh every dashboard of this cafe."""
    try:
        if event:
            socketio.emit(event, payload, room=f"vendor_{vendor_id}")
        socketio.emit("tournaments_updated", {"vendor_id": vendor_id}, room=f"vendor_{vendor_id}")
    except Exception:
        current_app.logger.warning("tournaments_updated not sent vendor=%s", vendor_id)


def _vendor_id():
    vendor = get_jwt().get("vendor") or {}
    return int(vendor.get("id"))


def _entry_counts(event_ids):
    if not event_ids:
        return {}
    rows = (
        db.session.query(
            Registration.event_id,
            func.count(Registration.id),
            func.count(Registration.id).filter(Registration.status == "confirmed"),
        )
        .filter(Registration.event_id.in_(event_ids), Registration.status != "canceled")
        .group_by(Registration.event_id)
        .all()
    )
    return {row[0]: (row[1], row[2]) for row in rows}


def _event_payload(e, counts=None):
    sync_event_status(e)
    if counts is None:
        counts = _entry_counts([e.id])
    return {
        "id": str(e.id),
        "title": e.title,
        "description": e.description,
        "status": e.status,
        "start_at": e.start_at.isoformat(),
        "end_at": e.end_at.isoformat(),
        "registration_deadline": e.registration_deadline.isoformat() if e.registration_deadline else None,
        "registration_fee": float(e.registration_fee or 0),
        "currency": e.currency,
        "game": e.game,
        "format": e.format,
        "prize_pool": float(e.prize_pool or 0),
        "team_size": e.team_size,
        "match_rules": e.match_rules,
        "region": e.region,
        "server": e.server,
        "check_in_starts_at": e.check_in_starts_at.isoformat() if e.check_in_starts_at else None,
        "check_in_ends_at": e.check_in_ends_at.isoformat() if e.check_in_ends_at else None,
        "map_pool": e.map_pool or [],
        "veto_mode": e.veto_mode,
        "capacity_team": e.capacity_team,
        "capacity_player": e.capacity_player,
        "min_team_size": e.min_team_size,
        "max_team_size": e.max_team_size,
        "allow_solo": e.allow_solo,
        "allow_individual": e.allow_individual,
        "visibility": e.visibility,
        "banner_image_url": e.banner_image_url,
        "banner_public_id": e.banner_public_id,
        "qr_code_url": e.qr_code_url,
        "payment_mode": e.payment_mode,
        "prize_source": e.prize_source,
        "sponsor_name": e.sponsor_name,
        "sponsors": e.sponsors or [],
        "prize_breakdown": e.prize_breakdown or [],
        "has_prize": has_prize(e),
        "fee_prize_ack_at": e.fee_prize_ack_at.isoformat() if e.fee_prize_ack_at else None,
        "cancel_reason": e.cancel_reason,
        "entries_count": counts.get(e.id, (0, 0))[0],
        "confirmed_count": counts.get(e.id, (0, 0))[1],
    }


def _registration_payloads(event_id):
    rows = (
        db.session.query(Registration, Team.team_name)
        .join(Team, Team.id == Registration.team_id)
        .filter(Registration.event_id == event_id)
        .order_by(Registration.created_at.desc())
        .all()
    )
    members = tournament_entries.members_by_team(event_id)
    return [{
        "id": str(r.id),
        "event_id": str(r.event_id),
        "team_id": str(r.team_id),
        "team_name": team_name,
        "contact_name": r.contact_name,
        "contact_phone": r.contact_phone,
        "contact_email": r.contact_email,
        "waiver_signed": bool(r.waiver_signed),
        "payment_status": r.payment_status,
        "payment_reference": r.payment_reference,
        "payment_sent_at": r.payment_sent_at.isoformat() if r.payment_sent_at else None,
        "status": r.status,
        "checked_in_at": r.checked_in_at.isoformat() if r.checked_in_at else None,
        "seed_number": r.seed_number,
        "notes": r.notes,
        "source": r.source,
        "points": float(r.points) if r.points is not None else None,
        "players": members.get(r.team_id, []),
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r, team_name in rows]


def _team_payloads(event_id):
    teams = Team.query.filter_by(event_id=event_id).order_by(Team.created_at.asc()).all()
    team_ids = [t.id for t in teams]
    counts = {}
    if team_ids:
        counts = dict(
            db.session.query(TeamMember.team_id, func.count(TeamMember.user_id))
            .filter(TeamMember.team_id.in_(team_ids))
            .group_by(TeamMember.team_id)
            .all()
        )
    return [{
        "id": str(t.id),
        "name": t.team_name,
        "created_by_user": t.created_by_user,
        "created_at": t.created_at.isoformat(),
        "is_individual": t.is_individual,
        "member_count": int(counts.get(t.id, 0))
    } for t in teams]

@bp_events.post('/getJwt')
def issue_jwt():   # ✅ renamed function to avoid shadowing
    """
    Issue a short-lived JWT for vendor or service-to-service calls.
    Body (JSON):
    {
      "vendor_id": 14,
      "type": "vendor",
      "ttl_minutes": 480,
      "extra": { "email": "owner@x" }
    }
    """
    try:
        data = request.get_json(silent=True) or {}
        vendor_id = data.get("vendor_id")
        ttl_minutes = int(data.get("ttl_minutes") or 480)
        extra = data.get("extra") or {}

        if not vendor_id:
            return jsonify({"error": "vendor_id is required"}), 400
        if ttl_minutes <= 0 or ttl_minutes > 24*60:
            return jsonify({"error": "ttl_minutes must be in 1..1440"}), 400

        secret = current_app.config.get("JWT_SECRET_KEY")
        alg = current_app.config.get("JWT_ALGORITHM", "HS256")
        if not secret:
            return jsonify({"error": "Server JWT not configured"}), 500

        now = int(time.time())
        exp = now + ttl_minutes * 60

        payload = {
            "sub": str(vendor_id),
            "vendor": {"id": int(vendor_id)},
            "iat": now,
            "exp": exp,
        }

        for k, v in extra.items():
            if k not in {"sub", "iat", "exp", "vendor", "type", "scope", "staff", "vendor_id"}:
                payload[k] = v

        token = jwt.encode(payload, secret, algorithm=alg)
        return jsonify({
            "token": token,
            "token_type": "Bearer",
            "expires_in": ttl_minutes * 60,
            "vendor_id": int(vendor_id)
        }), 201

    except Exception as e:
        current_app.logger.exception("issue_jwt error")
        return jsonify({"error": "failed_to_issue_token", "detail": str(e)}), 500


@bp_events.post('/')
@jwt_required()
def post_event():
    vid = _vendor_id()
    ev = create_event(vid, request.get_json(silent=True))
    tournaments_changed(vid, "event_created", {"event_id": str(ev.id), "title": ev.title})
    return jsonify({"id": str(ev.id)}), 201

@bp_events.get('/')
@jwt_required()
def get_events():
    vid = _vendor_id()
    status = request.args.get("status")
    items = list_events(vid, status)
    counts = _entry_counts([e.id for e in items])
    return jsonify([_event_payload(e, counts) for e in items]), 200


@bp_events.get('/<uuid:event_id>')
@jwt_required()
def get_event(event_id):
    vid = _vendor_id()
    event = Event.query.filter_by(id=event_id, vendor_id=vid).first_or_404()
    if sync_event_status(event):
        db.session.commit()
    return jsonify(_event_payload(event)), 200


@bp_events.get('/<uuid:event_id>/detail')
@jwt_required()
def get_event_detail(event_id):
    vid = _vendor_id()
    event = Event.query.filter_by(id=event_id, vendor_id=vid).first_or_404()
    if sync_event_status(event):
        db.session.commit()
    return jsonify({
        "event": _event_payload(event),
        "registrations": _registration_payloads(event_id),
        "teams": _team_payloads(event_id),
        "matches": list_matches(event_id),
        "standings": tournament_entries.standings(event),
    }), 200

@bp_events.patch('/<uuid:event_id>')
@jwt_required()
def patch_event(event_id):
    vid = _vendor_id()
    patch = request.get_json(silent=True)
    if not isinstance(patch, dict):
        raise EventError("A JSON object is required")
    if patch.get("status") == "canceled":  # older dashboards cancel through PATCH
        return _cancel(vid, event_id, patch.get("cancel_reason"))
    ev = update_event(vid, event_id, patch)
    tournaments_changed(vid, "event_updated", {"event_id": str(ev.id), "status": ev.status})
    return jsonify({"ok": True, "status": ev.status}), 200


def _cancel(vid, event_id, reason):
    ev, changed = cancel_event(vid, event_id, reason)
    if changed:
        tournament_notify.canceled(ev)
        tournaments_changed(vid, "event_updated", {"event_id": str(ev.id), "status": ev.status})
    return jsonify({"ok": True, "status": ev.status}), 200


@bp_events.post('/<uuid:event_id>/cancel')
@jwt_required()
def post_cancel(event_id):
    return _cancel(_vendor_id(), event_id, (request.get_json(silent=True) or {}).get("reason"))


@bp_events.delete('/<uuid:event_id>')
@jwt_required()
def delete_event(event_id):
    vid = _vendor_id()
    delete_draft(vid, event_id)
    tournaments_changed(vid)
    return jsonify({"ok": True}), 200


@bp_events.put('/<uuid:event_id>/points')
@jwt_required()
def put_points(event_id):
    vid = _vendor_id()
    event = Event.query.filter_by(id=event_id, vendor_id=vid).first_or_404()
    tournament_entries.set_points(event, (request.get_json(silent=True) or {}).get("scores"))
    tournaments_changed(vid)
    return jsonify({"ok": True, "standings": tournament_entries.standings(event)}), 200

@bp_events.post('/upload-banner')
@jwt_required()
def upload_banner():
    """
    Upload event banner image, or a sponsor's logo, to Cloudinary.
    Accepts: multipart/form-data
      - image (file)           ← required
      - event_title (string)   ← optional, used for public_id naming
      - kind (string)          ← optional, "sponsor_logo" keeps the picture's own shape
    Returns: { url, public_id }
    """
    vid         = _vendor_id()
    image_file  = request.files.get('image')
    event_title = request.form.get('event_title', 'event')

    if not image_file:
        return jsonify({"error": "image file is required"}), 400

    result = CloudinaryEventImageService.upload_event_banner(
        image_file, vid, event_title, logo=request.form.get('kind') == 'sponsor_logo')

    if not result['success']:
        return jsonify({"error": result['error']}), 400

    return jsonify({
        "url":        result['url'],
        "public_id":  result['public_id']
    }), 200


@bp_events.delete('/delete-banner')
@jwt_required()
def delete_banner():
    """
    Delete event banner from Cloudinary.
    Body: { "public_id": "EVENT_BANNERS/..." }
    """
    data      = request.get_json(silent=True) or {}
    public_id = data.get('public_id')

    if not public_id:
        return jsonify({"error": "public_id is required"}), 400
    # Banners are stored under the cafe's own folder; another cafe's banner is never deletable.
    if not CloudinaryEventImageService.owns(public_id, _vendor_id()):
        return jsonify({"error": "banner not found"}), 404

    result = CloudinaryEventImageService.delete_event_banner(public_id)

    if not result['success']:
        return jsonify({"error": result['error']}), 400

    return jsonify({"ok": True}), 200
