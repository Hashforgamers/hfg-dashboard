"""HASH Arena TV routes: TV screens, dashboard inbox and the phone pages' API.

* ``/api/kiosk/device/*``  the TV, with its device token (console_tv.device_link)
* ``/api/dashboard/*``     staff; the cafe always comes from their login token
* ``/api/public/*``        a phone holding the signed token from a TV's QR
"""
import uuid

from flask import Blueprint, request

from app.controllers.console_tv_controller import _body, _private, admin
from app.services import arena_tv, arena_tv_alerts as alerts, arena_tv_requests as requests_, console_tv as tv
from app.services.kiosk_security import KioskError, bearer_token, vendor_identity

bp_arena_tv = Blueprint('arena_tv', __name__)


def _staff(permission):
    vendor_id = vendor_identity(bearer_token(), permission=permission)['vendor_id']
    return vendor_id, admin(vendor_id, permission)


def _uuid(value):
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise KioskError('invalid_id', 400)


def _page_args():
    limit = request.args.get('limit', '100')
    if not limit.isdigit() or not 1 <= int(limit) <= 200:
        raise KioskError('invalid_limit', 400)
    return request.args.get('status', 'open'), int(limit)


def _device(build):
    link = tv.device_link()
    now = tv.utcnow()
    return _private(dict(build(link, now), serverTime=tv.iso(now)))


# ------------------------------------------------------------- TV

@bp_arena_tv.get('/api/kiosk/device/rates')
def device_rates():
    return _device(arena_tv.rates)


@bp_arena_tv.get('/api/kiosk/device/schedule')
def device_schedule():
    return _device(arena_tv.schedule)


@bp_arena_tv.get('/api/kiosk/device/promotions')
def device_promotions():
    return _device(arena_tv.promotions)


@bp_arena_tv.get('/api/kiosk/device/sessions/<session_id>/summary')
def device_session_summary(session_id):
    return _device(lambda link, now: arena_tv.summary(link, session_id, now))


@bp_arena_tv.post('/api/kiosk/device/help-qr')
def device_help_qr():
    return _private(requests_.create_qr(tv.device_link(), 'help'), 201)


@bp_arena_tv.post('/api/kiosk/device/order-qr')
def device_order_qr():
    return _private(requests_.create_qr(tv.device_link(), 'order'), 201)


# ------------------------------------------------------------- phone

@bp_arena_tv.post('/api/public/help-requests')
def public_help_request():
    result = requests_.create_help(_body())
    return _private(result, 200 if result['duplicate'] else 201)


@bp_arena_tv.get('/api/public/menu')
def public_menu():
    return _private(requests_.menu(request.args.get('token')))


@bp_arena_tv.post('/api/public/orders')
def public_order():
    result = requests_.create_order(_body())
    return _private(result, 200 if result['duplicate'] else 201)


# ------------------------------------------------------------- dashboard

@bp_arena_tv.get('/api/dashboard/tv-devices/health')
def tv_health():
    return _private(alerts.health(_staff('dashboard.view')[0]))


@bp_arena_tv.get('/api/dashboard/tv-alerts')
def tv_alerts():
    return _private(alerts.list_alerts(_staff('dashboard.view')[0], *_page_args()))


@bp_arena_tv.post('/api/dashboard/tv-alerts/<alert_id>/resolve')
def resolve_tv_alert(alert_id):
    vendor_id, actor = _staff('gaming.manage')
    return _private(alerts.resolve(vendor_id, _uuid(alert_id), actor))


@bp_arena_tv.get('/api/dashboard/help-requests')
def help_requests():
    return _private(requests_.list_help(_staff('dashboard.view')[0], *_page_args()))


@bp_arena_tv.post('/api/dashboard/help-requests/<request_id>/acknowledge')
def acknowledge_help_request(request_id):
    vendor_id, actor = _staff('gaming.manage')
    return _private(requests_.move_help(vendor_id, _uuid(request_id), 'ACKNOWLEDGED', actor))


@bp_arena_tv.post('/api/dashboard/help-requests/<request_id>/resolve')
def resolve_help_request(request_id):
    vendor_id, actor = _staff('gaming.manage')
    return _private(requests_.move_help(vendor_id, _uuid(request_id), 'RESOLVED', actor))


@bp_arena_tv.get('/api/dashboard/orders')
def tv_orders():
    return _private(requests_.list_orders(_staff('booking.manage')[0], *_page_args()))


@bp_arena_tv.patch('/api/dashboard/orders/<order_id>')
def update_tv_order(order_id):
    vendor_id, actor = _staff('booking.manage')
    return _private(requests_.move_order(vendor_id, _uuid(order_id), _body(), actor, request.headers['Authorization']))
