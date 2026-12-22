"""Call staff and order food from a phone, by scanning a QR on the TV.

The QR opens a page on the dashboard site with a signed, short-lived token that
names one TV and the session it was shown for. The phone never signs in, so the
token only allows raising a help request or placing an order for that station;
it reads nothing about the player. A token shown to one player stops working
once another player's session starts.

Orders carry no payment. The server prices every item from the cafe menu. When
staff accept an order for a running booking it goes on that booking's bill
through hfg-booking's own ``add-meals`` (GST, membership discount, stock and
settlement stay in one place); any other order is collected at the desk.
"""
import json
import uuid
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlencode

import requests
from flask import current_app
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import text

from app.extension.extensions import db
from app.services import arena_tv, console_tv as tv
from app.services.kiosk_security import KioskError

HELP_TYPES = ('HELP', 'CONTROLLER', 'FOOD', 'OTHER')
TOKEN_SECONDS = {'help': 600, 'order': 1800}
MAX_LINES, MAX_QTY, MAX_OPEN_ORDERS = 20, 20, 5
NEXT_STATUS = {
    'NEW': ('ACCEPTED', 'CANCELLED'),
    'ACCEPTED': ('PREPARING', 'READY', 'DELIVERED', 'CANCELLED'),
    'PREPARING': ('READY', 'DELIVERED', 'CANCELLED'),
    'READY': ('DELIVERED', 'CANCELLED'),
}
HELP_MESSAGE = {'OPEN': 'Staff have been told', 'ACKNOWLEDGED': 'Staff are coming', 'RESOLVED': 'Done'}
ORDER_MESSAGE = {'NEW': 'Order sent to the counter', 'ACCEPTED': 'Order accepted', 'PREPARING': 'Your order is being prepared',
                 'READY': 'Your order is ready', 'DELIVERED': 'Enjoy!', 'CANCELLED': 'Order cancelled. Please ask staff.'}
BILLING_STUCK = timedelta(minutes=1)


# ---------------------------------------------------------------- QR tokens

def _signer(kind):
    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt=f'arena-tv-{kind}-v1')


def _page(kind):
    """/play/help and /play/order next to the cafe checkout page the kiosk QR already opens."""
    base = str(current_app.config.get('CAFE_CHECKOUT_URL') or '').rstrip('/')
    if not base:
        raise KioskError('phone_page_not_configured', 503)
    return f'{base}/{kind}'


def food_allowed(vendor_id):
    from app.services.cafe_wallet_service import policy
    from app.services.subscription_entitlements import require_feature
    return not require_feature(vendor_id, 'food') and policy(vendor_id)['food_ordering'] is True


def create_qr(link, kind):
    arena_tv.require_ready()
    if kind == 'order' and not food_allowed(link['vendor_id']):
        raise KioskError('food_ordering_off', 403)
    runtime = tv.active_runtime(link['id'])
    token = _signer(kind).dumps({'l': link['id'], 'c': link['console_id'], 'r': runtime.id if runtime else None})
    now = tv.utcnow()
    return {'url': _page(kind) + '?' + urlencode({'token': token}), 'serverTime': tv.iso(now),
            'expiresAt': tv.iso(now + timedelta(seconds=TOKEN_SECONDS[kind]))}


def _resolve(kind, token):
    """Token from a phone -> (link, running session it was shown for or None)."""
    arena_tv.require_ready()
    if not isinstance(token, str) or not 0 < len(token) <= 1024:
        raise KioskError('invalid_qr', 400)
    try:
        data = _signer(kind).loads(token, max_age=TOKEN_SECONDS[kind])
        link_id, console_id, runtime_id = data['l'], data['c'], data['r']
    except SignatureExpired:
        raise KioskError('qr_expired', 410)
    except (BadSignature, KeyError, TypeError):
        raise KioskError('invalid_qr', 400)
    link = tv.link_by_id(link_id)
    if not link or link['status'] != 'active' or link['console_id'] != console_id:
        raise KioskError('qr_expired', 410)
    active = tv.active_runtime(link['id'])
    if active is not None and runtime_id is not None and active.id != runtime_id:
        raise KioskError('qr_expired', 410)
    return link, active if active is not None and active.id == runtime_id else None


def _note(value):
    if value is None or value == '':
        return None
    if not isinstance(value, str) or len(value) > 200:
        raise KioskError('invalid_note', 400)
    return ' '.join(value.split()) or None


def _limit(link):
    # A whole cafe (or the site's proxy) can share one address, so the per-IP limit is loose and the per-TV one tight.
    tv.throttle([('arena-ip:' + tv.client_ip(), 300), (f"arena-tv:{link['id']}", 8)])


def _emit_vendor(vendor_id, name, body):
    try:
        from app.services.websocket_service import socketio
        socketio.emit(name, dict(body, vendorId=vendor_id, serverTime=tv.iso(tv.utcnow())), room=f'vendor_{vendor_id}')
    except Exception:
        current_app.logger.exception('Arena TV %s emit failed vendor=%s', name, vendor_id)


def _tell_tv(row, name, **body):
    """Only while the player who asked is still the one at this TV."""
    link = tv.link_by_id(row['link_id'])
    if not link or link['status'] != 'active' or link['console_id'] != row['console_id']:
        return
    active = tv.active_runtime(link['id'])
    if active is not None and active.id != row['runtime_id']:
        return
    tv.send_to_device(link, name, tv.envelope(name, link, **body))


# ---------------------------------------------------------------- help requests

HELP_SELECT = '''SELECT h.*, c.console_number, c.model_number, c.console_type FROM console_tv_help_requests h
    LEFT JOIN consoles c ON c.id=h.console_id'''


def _help_view(row):
    return {'id': str(row['id']), 'type': row['request_type'], 'note': row['note'], 'status': row['status'],
            'deviceId': row['link_id'], 'station': tv.station_view(row), 'sessionId': row['runtime_id'],
            'createdAt': tv.iso(row['created_at']), 'acknowledgedAt': tv.iso(row['acknowledged_at']),
            'acknowledgedBy': row['acknowledged_by'], 'resolvedAt': tv.iso(row['resolved_at']), 'resolvedBy': row['resolved_by']}


def _help(where, params):
    return db.session.execute(text(f'{HELP_SELECT} WHERE {where}'), params).mappings().first()


def _help_to_tv(row):
    _tell_tv(row, 'help_request.updated', requestId=str(row['id']), requestType=row['request_type'],
             status=row['status'], message=HELP_MESSAGE[row['status']])


def create_help(body):
    link, runtime = _resolve('help', body.get('token'))
    kind, note = body.get('type'), _note(body.get('note'))
    if kind not in HELP_TYPES:
        raise KioskError('invalid_help_type', 400)
    _limit(link)
    created = db.session.execute(text('''INSERT INTO console_tv_help_requests
        (id, vendor_id, console_id, link_id, runtime_id, request_type, note) VALUES (:id, :v, :c, :l, :r, :t, :n)
        ON CONFLICT (link_id, request_type) WHERE status <> 'RESOLVED' DO NOTHING RETURNING id'''),
        {'id': str(uuid.uuid4()), 'v': link['vendor_id'], 'c': link['console_id'], 'l': link['id'],
         'r': runtime.id if runtime else None, 't': kind, 'n': note}).scalar()
    # Pressing the button again shows the request that is already waiting.
    row = _help("h.link_id=:l AND h.request_type=:t AND h.status <> 'RESOLVED'", {'l': link['id'], 't': kind})
    db.session.commit()
    if created:
        _emit_vendor(link['vendor_id'], 'help_request.created', {'request': _help_view(row)})
        _help_to_tv(row)
    return {'id': str(row['id']), 'status': row['status'], 'message': HELP_MESSAGE[row['status']], 'duplicate': not created}


def list_help(vendor_id, status='open', limit=100):
    arena_tv.require_ready()
    where = {'open': " AND h.status <> 'RESOLVED'", 'resolved': " AND h.status='RESOLVED'", 'all': ''}.get(status)
    if where is None:
        raise KioskError('invalid_status', 400)
    rows = db.session.execute(text(f'{HELP_SELECT} WHERE h.vendor_id=:v{where} ORDER BY h.created_at DESC, h.id LIMIT :n'),
                              {'v': vendor_id, 'n': limit}).mappings().all()
    return {'serverTime': tv.iso(tv.utcnow()), 'requests': [_help_view(r) for r in rows]}


def move_help(vendor_id, request_id, status, actor):
    """status ACKNOWLEDGED ("Staff are coming") or RESOLVED."""
    arena_tv.require_ready()
    column = 'acknowledged' if status == 'ACKNOWLEDGED' else 'resolved'
    allowed = "'OPEN'" if status == 'ACKNOWLEDGED' else "'OPEN','ACKNOWLEDGED'"
    changed = db.session.execute(text(f'''UPDATE console_tv_help_requests SET status=:s, {column}_at=CURRENT_TIMESTAMP, {column}_by=:by
        WHERE id=:id AND vendor_id=:v AND status IN ({allowed}) RETURNING id'''),
        {'s': status, 'by': actor['id'], 'id': request_id, 'v': vendor_id}).scalar()
    row = _help('h.id=:id AND h.vendor_id=:v', {'id': request_id, 'v': vendor_id})
    if not row:
        raise KioskError('help_request_not_found', 404)
    db.session.commit()
    if changed:
        _help_to_tv(row)
        _emit_vendor(vendor_id, 'help_request.updated', {'request': _help_view(row)})
    return _help_view(row)


# ---------------------------------------------------------------- menu and orders

def _menu_rows(vendor_id, ids=None):
    where = ' AND m.id = ANY(:ids)' if ids is not None else ''
    return db.session.execute(text(f'''SELECT m.id, m.name, m.description, m.price, m.stock_quantity, c.id AS category_id, c.name AS category,
            (SELECT i.image_url FROM extra_service_menu_images i WHERE i.menu_id=m.id AND i.is_active
             ORDER BY i.is_primary DESC, i.id LIMIT 1) AS image_url
        FROM extra_service_menus m JOIN extra_service_categories c ON c.id=m.category_id
        WHERE c.vendor_id=:v AND c.is_active AND m.is_active AND m.price > 0{where} ORDER BY c.name, c.id, m.name, m.id'''),
        {'v': vendor_id, 'ids': ids}).mappings().all()


def _food_link(token):
    link, runtime = _resolve('order', token)
    if not food_allowed(link['vendor_id']):
        raise KioskError('food_ordering_off', 403)
    return link, runtime


def _billable_booking(vendor_id, runtime):
    """Booking whose bill can still take food, or None when the desk collects."""
    from app.services.cafe_wallet_service import policy
    if runtime is None or runtime.ended_at or runtime.source_kind != 'booking' or policy(vendor_id)['food_collection'] != 'cafe':
        return None
    return int(runtime.source_id)


def menu(token):
    link, runtime = _food_link(token)
    tv.throttle([(f"arena-menu:{link['id']}", 60)])
    categories = {}
    for row in _menu_rows(link['vendor_id']):
        stock = row['stock_quantity']
        most = MAX_QTY if stock is None else max(0, min(MAX_QTY, int(stock)))
        categories.setdefault(row['category_id'], {'name': row['category'], 'items': []})['items'].append({
            'itemId': row['id'], 'name': row['name'], 'description': row['description'] or None, 'price': arena_tv.rupees(row['price']),
            'imageUrl': arena_tv.https(row['image_url']), 'available': most > 0, 'maxQty': most})
    return {'serverTime': tv.iso(tv.utcnow()), 'currency': 'INR', 'stationName': tv.station_view(link)['stationName'],
            'payment': 'ADDED_TO_BILL' if _billable_booking(link['vendor_id'], runtime) else 'PAY_AT_DESK',
            'categories': list(categories.values())}


ORDER_SELECT = '''SELECT o.*, c.console_number, c.model_number, c.console_type FROM console_tv_orders o
    LEFT JOIN consoles c ON c.id=o.console_id'''


def _order(where, params):
    return db.session.execute(text(f'{ORDER_SELECT} WHERE {where}'), params).mappings().first()


def _order_view(row):
    return {'id': str(row['id']), 'status': row['status'], 'billing': row['billing'], 'bookingId': row['booking_id'],
            'items': row['items'], 'total': arena_tv.rupees(row['total']), 'currency': 'INR', 'note': row['note'],
            'deviceId': row['link_id'], 'station': tv.station_view(row), 'sessionId': row['runtime_id'],
            'createdAt': tv.iso(row['created_at']), 'updatedAt': tv.iso(row['updated_at']), 'updatedBy': row['updated_by']}


def _order_changed(row, event='order.updated'):
    _emit_vendor(row['vendor_id'], event, {'order': _order_view(row)})
    _tell_tv(row, 'order.updated', orderId=str(row['id']), status=row['status'], message=ORDER_MESSAGE[row['status']],
             itemCount=sum(i['qty'] for i in row['items']), total=arena_tv.rupees(row['total']))


def _lines(items):
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_LINES:
        raise KioskError('invalid_items', 400)
    wanted = {}
    for line in items:
        if not isinstance(line, dict) or type(line.get('itemId')) is not int or type(line.get('qty')) is not int or line['qty'] < 1:
            raise KioskError('invalid_items', 400)
        wanted[line['itemId']] = wanted.get(line['itemId'], 0) + line['qty']
    if max(wanted.values()) > MAX_QTY or not all(0 < i < 2 ** 31 for i in wanted):
        raise KioskError('invalid_items', 400)
    return wanted


def _receipt(row, duplicate):
    return {'id': str(row['id']), 'status': row['status'], 'items': row['items'], 'total': arena_tv.rupees(row['total']), 'currency': 'INR',
            'payment': 'ADDED_TO_BILL' if row['booking_id'] else 'PAY_AT_DESK', 'message': ORDER_MESSAGE[row['status']], 'duplicate': duplicate}


def create_order(body):
    link, runtime = _food_link(body.get('token'))
    wanted, note = _lines(body.get('items')), _note(body.get('note'))
    request_id = body.get('requestId')
    if request_id is None:
        request_id = str(uuid.uuid4())
    elif not isinstance(request_id, str) or not 8 <= len(request_id) <= 80:
        raise KioskError('invalid_request_id', 400)
    _limit(link)
    # One order at a time per TV: makes the retry check and the open-order limit exact.
    db.session.execute(text('SELECT id FROM console_link_sessions WHERE id=:id FOR UPDATE'), {'id': link['id']})
    again = _order('o.link_id=:l AND o.request_id=:q', {'l': link['id'], 'q': request_id})
    if again:
        db.session.rollback()
        return _receipt(again, True)
    waiting = db.session.execute(text("SELECT count(*) FROM console_tv_orders WHERE link_id=:l AND status='NEW'"), {'l': link['id']}).scalar()
    if waiting >= MAX_OPEN_ORDERS:
        raise KioskError('too_many_open_orders', 429)
    rows = {r['id']: r for r in _menu_rows(link['vendor_id'], list(wanted))}
    if set(rows) != set(wanted) or any(r['stock_quantity'] is not None and r['stock_quantity'] < wanted[i] for i, r in rows.items()):
        raise KioskError('item_unavailable', 409)
    items, total = [], Decimal(0)
    for item_id, qty in wanted.items():
        price = Decimal(str(rows[item_id]['price'])).quantize(Decimal('.01'))
        total += price * qty
        items.append({'itemId': item_id, 'name': rows[item_id]['name'], 'qty': qty, 'unitPrice': arena_tv.rupees(price), 'lineTotal': arena_tv.rupees(price * qty)})
    booking_id = _billable_booking(link['vendor_id'], runtime)
    order_id = str(uuid.uuid4())
    db.session.execute(text('''INSERT INTO console_tv_orders
        (id, vendor_id, console_id, link_id, runtime_id, booking_id, items, total, note, request_id, billing)
        VALUES (:id, :v, :c, :l, :r, :b, CAST(:items AS jsonb), :total, :note, :q, :billing)'''),
        {'id': order_id, 'v': link['vendor_id'], 'c': link['console_id'], 'l': link['id'], 'r': runtime.id if runtime else None,
         'b': booking_id, 'items': json.dumps(items), 'total': total, 'note': note, 'q': request_id,
         'billing': 'NOT_BILLED' if booking_id else 'COLLECT_AT_DESK'})
    db.session.commit()
    row = _order('o.id=:id', {'id': order_id})
    _order_changed(row, 'order.created')
    return _receipt(row, False)


def list_orders(vendor_id, status='open', limit=100):
    arena_tv.require_ready()
    done = "('DELIVERED','CANCELLED')"
    where = {'open': f' AND o.status NOT IN {done}', 'closed': f' AND o.status IN {done}', 'all': ''}.get(status)
    if where is None:
        raise KioskError('invalid_status', 400)
    rows = db.session.execute(text(f'{ORDER_SELECT} WHERE o.vendor_id=:v{where} ORDER BY o.created_at DESC, o.id LIMIT :n'),
                              {'v': vendor_id, 'n': limit}).mappings().all()
    return {'serverTime': tv.iso(tv.utcnow()), 'orders': [_order_view(r) for r in rows]}


def _locked(vendor_id, order_id):
    row = db.session.execute(text('SELECT * FROM console_tv_orders WHERE id=:id AND vendor_id=:v FOR UPDATE'),
                             {'id': order_id, 'v': vendor_id}).mappings().first()
    if not row:
        raise KioskError('order_not_found', 404)
    return dict(row)


def _save(row, actor, status=None, billing=None):
    db.session.execute(text('''UPDATE console_tv_orders SET status=:s, billing=:b, updated_at=CURRENT_TIMESTAMP, updated_by=:by WHERE id=:id'''),
                       {'s': status or row['status'], 'b': billing or row['billing'], 'by': actor['id'], 'id': row['id']})


def _add_to_bill(row, authorization):
    """Ask hfg-booking to add the food. Returns (billing, refusal message).

    ``add-meals`` has no retry key, so an unclear answer is never retried: staff check the bill."""
    from app.services.websocket_service import BOOKING_HTTP_URL
    try:
        response = requests.post(f"{BOOKING_HTTP_URL}/api/booking/{row['booking_id']}/add-meals", timeout=(5, 20),
                                 headers={'Authorization': authorization},
                                 json={'meals': [{'menu_item_id': i['itemId'], 'quantity': i['qty']} for i in row['items']],
                                       'settle_on_release': True})
    except requests.ConnectTimeout:
        return 'NOT_BILLED', 'The booking service did not answer. Try again.'
    except requests.RequestException:
        current_app.logger.warning('Arena TV order %s: no clear answer from add-meals', row['id'], exc_info=True)
        return 'CHECK_BILL', None
    if 200 <= response.status_code < 300:
        return 'BILLED', None
    if 400 <= response.status_code < 500:
        try:
            body = response.json()
            message = body.get('message') or body.get('error')
        except (ValueError, AttributeError):
            message = None
        return 'NOT_BILLED', str(message or 'The bill refused this order.')[:300]
    return 'CHECK_BILL', None


def move_order(vendor_id, order_id, body, actor, authorization):
    """Staff progress an order. Accepting one for a running booking bills it first."""
    arena_tv.require_ready()
    status, on_bill = body.get('status'), body.get('addToBill', True)
    if status not in ORDER_MESSAGE or type(on_bill) is not bool:
        raise KioskError('invalid_status', 400)
    row = _locked(vendor_id, order_id)
    if row['billing'] == 'BILLING':
        if tv.utcnow() - tv.aware(row['updated_at']) < BILLING_STUCK:
            raise KioskError('billing_in_progress', 409)
        # The worker that was billing stopped halfway: the charge may or may not exist.
        _save(row, actor, billing='CHECK_BILL', status='ACCEPTED' if row['status'] == 'NEW' else None)
        row = _locked(vendor_id, order_id)
    if row['status'] == status:
        db.session.commit()
        return _order_view(_order('o.id=:id', {'id': order_id}))
    if status not in NEXT_STATUS.get(row['status'], ()):
        db.session.commit()
        raise KioskError('invalid_status_change', 409)
    if status == 'CANCELLED' and row['billing'] in ('BILLED', 'CHECK_BILL'):
        db.session.commit()
        # Money already on a bill is taken off with the bill's own Return items.
        raise KioskError('order_already_billed', 409)
    billing = row['billing']
    if status == 'ACCEPTED' and billing == 'NOT_BILLED':
        runtime = db.session.get(tv.runtime_model(), row['runtime_id'])
        if not on_bill or _billable_booking(vendor_id, runtime) != row['booking_id']:
            billing = 'COLLECT_AT_DESK'  # staff chose to, or the session ended and its bill may be settled
        else:
            current = {r['id']: Decimal(str(r['price'])) for r in _menu_rows(vendor_id, [i['itemId'] for i in row['items']])}
            if any(current.get(i['itemId']) != Decimal(str(i['unitPrice'])) for i in row['items']):
                raise KioskError('price_changed', 409)
            _save(row, actor, billing='BILLING')
            db.session.commit()  # claimed: a second click cannot bill it again
            billing, refusal = _add_to_bill(row, authorization)
            row = _locked(vendor_id, order_id)
            if billing == 'NOT_BILLED':
                _save(row, actor, billing=billing)
                db.session.commit()
                raise KioskError('billing_refused', 409, {'reason': refusal})
    _save(row, actor, status=status, billing=billing)
    tv.cafe_audit(vendor_id, actor, 'console_tv.order_' + status.lower(), {'orderId': order_id, 'billing': billing})
    db.session.commit()
    fresh = _order('o.id=:id', {'id': order_id})
    _order_changed(fresh)
    return _order_view(fresh)
