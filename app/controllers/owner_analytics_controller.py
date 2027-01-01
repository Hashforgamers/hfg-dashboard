"""Owner analytics (owner only) and smart page hints (any signed-in staff).

GET /api/cafe/<vendor_id>/analytics?days=30         owner only: full analytics + growth plays
GET /api/cafe/<vendor_id>/analytics/playtime?from=2027-01-01&to=2027-01-07
                                                    owner only: time played per station and day
GET /api/cafe/<vendor_id>/analytics/sales?from=2027-01-01&to=2027-01-07
                                                    owner only: every sale and every food or extra item sold
GET /api/cafe/<vendor_id>/insights?page=gaming      any staff with dashboard.view: up to 3 hints
                                                    (money figures only for the owner)
"""
from flask import Blueprint, jsonify, request
from flask_jwt_extended import get_jwt, jwt_required

from app.controllers.cafe_wallet_controller import staff_actor
from app.services import owner_analytics as service, playtime_report, sales_report
from app.services.cafe_wallet_service import CafeError

bp_owner_analytics = Blueprint('owner_analytics', __name__)


@bp_owner_analytics.after_request
def private_response(response):
    response.headers['Cache-Control'] = 'private, no-store'
    response.vary.add('Authorization')
    return response


def _role():
    return (get_jwt().get('staff') or {}).get('role')


def _days():
    try:
        return int(request.args.get('days', 30))
    except (TypeError, ValueError):
        return 30


@bp_owner_analytics.get('/api/cafe/<int:vendor_id>/analytics')
@jwt_required()
def owner_analytics(vendor_id):
    staff_actor(vendor_id, 'dashboard.view')
    if _role() != 'owner':
        raise CafeError('Analytics is only available to the cafe owner', 403)
    fresh = request.args.get('fresh') in ('1', 'true')
    return jsonify(service.analytics(vendor_id, _days(), fresh=fresh))


@bp_owner_analytics.get('/api/cafe/<int:vendor_id>/analytics/playtime')
@jwt_required()
def playtime(vendor_id):
    return _dated(playtime_report, vendor_id)


@bp_owner_analytics.get('/api/cafe/<int:vendor_id>/analytics/sales')
@jwt_required()
def sales(vendor_id):
    return _dated(sales_report, vendor_id)


def _dated(service_module, vendor_id):
    staff_actor(vendor_id, 'dashboard.view')
    if _role() != 'owner':
        raise CafeError('Analytics is only available to the cafe owner', 403)
    try:
        return jsonify(service_module.report(vendor_id, request.args.get('from'), request.args.get('to')))
    except ValueError as error:
        raise CafeError(str(error), 400)


@bp_owner_analytics.get('/api/cafe/<int:vendor_id>/insights')
@jwt_required()
def page_insights(vendor_id):
    staff_actor(vendor_id, 'dashboard.view')
    page = (request.args.get('page') or '').strip().lower()[:40]
    result = service.analytics(vendor_id, 30)
    return jsonify({'page': page, 'insights': service.page_insights(result, page, _role() == 'owner')})
