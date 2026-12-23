from app.services.kiosk_security import KioskError, vendor_required
from flask import Blueprint, request, jsonify, current_app
from sqlalchemy.exc import SQLAlchemyError
from app.services.link_service import list_vendor_pcs, create_link
from app.services.subscription_service import get_vendor_pc_limit
from app.models.console_link_session import ConsoleLinkSession
from app.models.console import Console
from app.extension.extensions import db


def station_name(console):
    """The station name the dashboard shows: the console's saved name, else `PC <number>`."""
    if console is None:
        return None
    name = (console.model_number or '').strip()
    return name or f"PC {console.console_number}"

bp_vendor_pc = Blueprint('vendor_pc', __name__, url_prefix='/api/vendors/<int:vendor_id>/pcs')

@bp_vendor_pc.get('', strict_slashes=False)
@bp_vendor_pc.get('/', strict_slashes=False)
@vendor_required
def get_pcs(vendor_id):
    try:
        pcs = list_vendor_pcs(vendor_id)

        try:
            limit = get_vendor_pc_limit(vendor_id)
        except SQLAlchemyError:
            current_app.logger.exception(
                "Subscription lookup failed for vendor_id=%s, using default limit", vendor_id
            )
            db.session.rollback()
            return jsonify(error="Unable to verify kiosk licence capacity"), 503

        active_console_ids = set()
        try:
            active_console_ids = {
                row[0] for row in ConsoleLinkSession.query.with_entities(ConsoleLinkSession.console_id)
                .filter_by(vendor_id=vendor_id, status='active')
                .all()
            }
            active = len(active_console_ids)
            from app.services.link_service import count_active_links
            active = count_active_links(vendor_id)  # TVs count only on shared-station plans
        except SQLAlchemyError:
            current_app.logger.exception(
                "Active link lookup failed for vendor_id=%s, using zero links", vendor_id
            )
            active = 0

        return jsonify({
            "plan_limit": limit,
            "active_links": active,
            "remaining_capacity": max(0, limit - active),
            "pcs": [{
                "id": c.id, "number": c.console_number, "brand": c.brand, "model": c.model_number,
                # Same station name the dashboard shows (Gaming Stations card title).
                "name": station_name(c),
                "linked": c.id in active_console_ids
            } for c in pcs]
        }), 200
    except SQLAlchemyError as e:
        current_app.logger.exception(
            "Database error while fetching vendor PCs for vendor_id=%s", vendor_id
        )
        return jsonify({
            "error": "Failed to fetch PCs due to a database issue",
            "details": str(e)
        }), 500
    except Exception as e:
        current_app.logger.exception(
            "Unexpected error while fetching vendor PCs for vendor_id=%s", vendor_id
        )
        return jsonify({
            "error": "Failed to fetch PCs",
            "details": str(e)
        }), 500

@bp_vendor_pc.post('/link')
@vendor_required
def link_pc(vendor_id):
    try:
        data = request.get_json(silent=True) or {}
        console_id = data.get('console_id')
        if console_id is None:
            return jsonify({"error": "console_id is required"}), 400

        sess, err = create_link(vendor_id, console_id, kiosk_id=data.get('kiosk_id'))
        if err:
            return jsonify({"error": err}), 409
        return jsonify({
            "session_token": sess.session_token,
            "ws_url": current_app.config.get("KIOSK_WS_URL") or request.host_url.rstrip("/"),
            "socket_path": "/socket.io",
            "session_expires_in": None,
            "console_id": sess.console_id,
            "console_name": station_name(db.session.get(Console, sess.console_id)),
            "vendor_id": sess.vendor_id
        }), 201
    except SQLAlchemyError as e:
        current_app.logger.exception("Database error while linking PC for vendor_id=%s", vendor_id)
        return jsonify({"error": "Failed to link PC due to a database issue", "details": str(e)}), 500
    except Exception as e:
        current_app.logger.exception("Unexpected error while linking PC for vendor_id=%s", vendor_id)
        return jsonify({"error": "Failed to link PC", "details": str(e)}), 500

@bp_vendor_pc.post('/unlink')
@vendor_required
def unlink_pc(vendor_id):
    try:
        data = request.get_json(silent=True) or {}
        if data.get('session_id') is None and data.get('console_id') is None:
            return jsonify({"error": "Either session_id or console_id is required"}), 400

        console_id = data.get('console_id')
        if console_id is None:
            link = ConsoleLinkSession.query.filter_by(
                id=data['session_id'], vendor_id=vendor_id, status='active').first()
            if link is None:
                return jsonify({"closed": 0, "message": "This PC is not linked."}), 200
            console_id = link.console_id
        from app.services.device_links import unlink
        result = unlink(vendor_id, {'id': 'dashboard', 'name': 'Cafe dashboard'}, [console_id])
        body = {"closed": len(result['unlinked'])}
        if result['skipped']:
            body["message"] = result['skipped'][0]['reason']
        return jsonify(body), 200
    except KioskError:
        raise
    except SQLAlchemyError as e:
        current_app.logger.exception("Database error while unlinking PC for vendor_id=%s", vendor_id)
        return jsonify({"error": "Failed to unlink PC due to a database issue", "details": str(e)}), 500
    except Exception as e:
        current_app.logger.exception("Unexpected error while unlinking PC for vendor_id=%s", vendor_id)
        return jsonify({"error": "Failed to unlink PC", "details": str(e)}), 500
