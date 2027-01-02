from datetime import datetime, timedelta, timezone
from functools import wraps
import os
import secrets
import uuid
import jwt
from flask import Blueprint, request, jsonify, current_app, g
from flask_jwt_extended import jwt_required, get_jwt
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from sqlalchemy.exc import IntegrityError
from sqlalchemy import func, or_, and_, text, bindparam
from app.extension.extensions import db
from app.models.cafe_wallet import *
from app.models.console_link_session import ConsoleLinkSession
from app.services.rbac_service import get_role_permissions
from app.services.cafe_wallet_service import (
    CafeError, policy, validate_policy, audit, wallet, topup, refund, reserve,
    acknowledge, expire_sessions, serialize, integer, drawer_shift,
)

QR_VALIDITY_SECONDS = 30 * 60

bp_cafe = Blueprint('cafe_wallet', __name__, url_prefix='/api/cafe')


@bp_cafe.errorhandler(CafeError)
def cafe_error(error):
    db.session.rollback()
    if error.message.startswith('No shift is open'):
        # The dashboard opens its Start shift screen on this code.
        return jsonify(error=error.message, code='shift_required'), error.status
    return jsonify(error=error.message), error.status


@bp_cafe.errorhandler(IntegrityError)
def conflict(error):
    db.session.rollback()
    return jsonify(error='Conflicting operation. Retry with the same idempotency key.'), 409


def staff_session(vendor_id):
    """(actor, current role) of the named staff session on this request."""
    claims = get_jwt()
    actor = claims.get('staff') or {}
    from app.services.demo_mode import is_demo_claims, is_demo_vendor
    if is_demo_claims(claims) and is_demo_vendor(vendor_id) and request.method in ('GET', 'HEAD'):
        # Public demo: the read-only demo token reads as the cafe owner. It never
        # gets this far on a write (app/services/demo_mode.py answers 403 first).
        sub = claims.get('sub') if isinstance(claims.get('sub'), dict) else {}
        if sub.get('type') == 'vendor' and str(sub.get('id')) == str(vendor_id):
            return {'id': f'owner-{vendor_id}', 'name': 'Demo owner'}, 'owner'
    if claims.get('scope') != 'vendor_access' or claims.get('vendor_id') != vendor_id or not actor.get('id'):
        raise CafeError('A named staff session for this cafe is required', 403)
    session = db.session.get(CafeStaffSession, claims.get('jti'))
    if not session or session.closed_at or session.expires_at <= datetime.utcnow():
        raise CafeError('Unlock your staff session again', 401)
    role = actor.get('role')
    if role != 'owner':
        from app.models.vendorStaff import VendorStaff
        member = VendorStaff.query.filter_by(id=actor['id'], vendor_id=vendor_id, is_active=True).first()
        if not member:
            raise CafeError('Staff account is disabled', 403)
        role = member.role
    return {'id': str(actor['id']), 'name': str(actor['name'])}, role


def staff_actor(vendor_id, permission):
    actor, role = staff_session(vendor_id)
    required = [permission] if isinstance(permission, str) else permission
    # The owner always has every permission (see rbac_service), so only other roles need the matrix.
    if role != 'owner' and not any(item in get_role_permissions(vendor_id).get(role, []) for item in required):
        raise CafeError('Permission denied', 403)
    return actor


def agent_link(token=None):
    token = token or request.headers.get('Authorization', '').removeprefix('Bearer ')
    if not token:
        raise CafeError('PC authentication required', 401)
    link = ConsoleLinkSession.query.filter_by(session_token=token, status='active').first()
    if not link:
        raise CafeError('PC authentication failed', 401)
    return link


def signer():
    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt='cafe-pc-qr-v1')


def resolve_qr(token):
    # Native scanners may submit the full checkout URL instead of its qr value.
    from urllib.parse import urlsplit, parse_qs
    if not isinstance(token, str) or not token.strip() or len(token) > 8192:
        raise CafeError('Scan the current checkout QR displayed on the PC.', 400)
    token = token.strip()
    if token.startswith(('https://', 'http://')):
        try:
            values = parse_qs(urlsplit(token).query).get('qr', [])
        except ValueError:
            values = []
        if len(values) != 1 or not values[0]:
            raise CafeError('This is not a checkout QR. Refresh the QR on the PC.', 400)
        token = values[0]
    try:
        data = signer().loads(token, max_age=QR_VALIDITY_SECONDS)
    except (BadSignature, SignatureExpired, TypeError):
        raise CafeError('QR expired. Scan the current code on the PC.', 410)
    if not isinstance(data, dict) or type(data.get('link_id')) is not int:
        raise CafeError('Invalid checkout QR.', 400)
    link = db.session.get(ConsoleLinkSession, data.get('link_id'))
    if not link or link.status != 'active':
        raise CafeError('PC is no longer linked', 410)
    return link


def gamer_qr(token):
    """resolve_qr for gamer-authenticated calls; managed tokens stay on their PC."""
    link = resolve_qr(token)
    bound = g.get('cafe_token_link_id')
    if bound is not None and bound != link.id:
        raise CafeError('This sign-in only works on the PC where it was made.', 403)
    return link


def gamer_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        token = request.headers.get('Authorization', '').removeprefix('Bearer ')
        try:
            claims = jwt.decode(token, current_app.config['JWT_SECRET_KEY'], algorithms=['HS256'],
                                audience='cafe-checkout', options={'require': ['exp', 'iat', 'sub']})
            if claims.get('scope') != 'cafe_gamer':
                raise ValueError()
            g.cafe_user_id = int(claims['sub'])
            # Cafe-managed (kiosk password) tokens only work on the PC that signed in.
            g.cafe_token_link_id = claims.get('link_id') if claims.get('managed') else None
        except (jwt.InvalidTokenError, ValueError, TypeError):
            raise CafeError('Sign in to Hash to continue', 401)
        return fn(*args, **kwargs)
    return wrapped


def wallet_page_integer(name, default=None, maximum=2147483647):
    value = request.args.get(name)
    if value is None:
        return default
    if not value.isascii() or not value.isdecimal() or len(value) > 10:
        raise CafeError(f'{name} must be a positive integer')
    number = int(value)
    if not 1 <= number <= maximum:
        raise CafeError(f'{name} must be between 1 and {maximum}')
    return number


def gamer_wallet_summary(vendor, row):
    balance = row.balance if row else 0
    reserved = row.reserved if row else 0
    from app.services.session_extensions import ready, debt
    due=debt(vendor.id,row.user_id) if row and ready() else 0
    return dict(credit_due_paise=due,net_balance_paise=balance-due,vendor_id=vendor.id, cafe_name=vendor.public_name, currency='INR',
                balance=balance, reserved=reserved, available_balance=balance-reserved,
                topup_at_cafe_only=True)


def gamer_wallet_vendor(vendor_id):
    from app.models.vendor import Vendor
    vendor = db.session.get(Vendor, vendor_id)
    if not vendor:
        raise CafeError('Cafe not found', 404)
    return vendor


def private_wallet_response(**payload):
    response = jsonify(**payload)
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@bp_cafe.get('/wallets')
@gamer_required
def gamer_wallets():
    """List only the authenticated gamer's existing cafe wallets, including zero balances."""
    from app.models.vendor import Vendor
    limit = wallet_page_integer('limit', 20, 100)
    after = wallet_page_integer('after')
    query = db.session.query(CafeWallet, Vendor).join(Vendor, Vendor.id == CafeWallet.vendor_id).filter(
        CafeWallet.user_id == g.cafe_user_id)
    if after is not None:
        query = query.filter(CafeWallet.vendor_id > after)
    rows = query.order_by(CafeWallet.vendor_id.asc()).limit(limit + 1).all()
    page = rows[:limit]
    return private_wallet_response(items=[gamer_wallet_summary(vendor, row) for row, vendor in page],
        next_cursor=page[-1][0].vendor_id if len(rows) > limit else None)


@bp_cafe.get('/<int:vendor_id>/wallet')
@gamer_required
def gamer_wallet_balance(vendor_id):
    vendor = gamer_wallet_vendor(vendor_id)
    row = CafeWallet.query.filter_by(vendor_id=vendor_id, user_id=g.cafe_user_id).first()
    return private_wallet_response(**gamer_wallet_summary(vendor, row))


@bp_cafe.get('/<int:vendor_id>/wallet/history')
@gamer_required
def gamer_wallet_history(vendor_id):
    gamer_wallet_vendor(vendor_id)
    limit = wallet_page_integer('limit', 20, 100)
    before = wallet_page_integer('before')
    # Food collections belong to desk reconciliation, not the gaming wallet.
    query = CafeLedger.query.filter_by(vendor_id=vendor_id, user_id=g.cafe_user_id).filter(
        CafeLedger.kind.in_(['topup', 'capture', 'refund', 'adjustment', 'reserve', 'release']))
    if before is not None:
        query = query.filter(CafeLedger.id < before)
    rows = query.order_by(CafeLedger.id.desc()).limit(limit + 1).all()
    # Explicit public projection: never expose staff names, internal reasons or request keys.
    fields = ('id', 'kind', 'amount', 'balance_after', 'reserved_after', 'method',
              'session_id', 'reversal_of', 'created_at')
    items = [{field: entry[field] for field in fields} for entry in map(serialize, rows[:limit])]
    return private_wallet_response(vendor_id=vendor_id, currency='INR', items=items,
        next_cursor=items[-1]['id'] if len(rows) > limit else None)


@bp_cafe.get('/<int:vendor_id>/policy')
@jwt_required()
def get_policy(vendor_id):
    staff_actor(vendor_id, ('wallet.topup', 'account.manage'))
    return jsonify(policy(vendor_id))


@bp_cafe.put('/<int:vendor_id>/policy')
@jwt_required()
def set_policy(vendor_id):
    actor = staff_actor(vendor_id, 'account.manage')
    settings = validate_policy(request.get_json(silent=True))
    from app.models.vendor import Vendor
    if db.engine.dialect.name=='postgresql':
        from app.services.kiosk_security import vendor_lock
        vendor_lock(vendor_id)
    Vendor.query.filter_by(id=vendor_id).populate_existing().with_for_update().one()
    before = policy(vendor_id)
    if settings['self_service'] and db.engine.dialect.name == 'postgresql':
        from sqlalchemy import text
        db.session.execute(text('SELECT cafe_install_console_guards(:vid)'), {'vid': vendor_id})
    row = db.session.get(CafePaymentPolicy, vendor_id)
    if not row:
        row = CafePaymentPolicy(vendor_id=vendor_id)
        db.session.add(row)
    row.settings, row.updated_at = settings, datetime.utcnow()
    audit(vendor_id, actor, 'payment_policy.updated', {'before': before, 'after': settings})
    db.session.commit()
    return jsonify(settings)


def masked_contact(value, email=False):
    if not value:
        return value
    value = str(value).strip()
    if email:
        local, separator, domain = value.partition('@')
        return local[:min(2, max(0, len(local)-1))] + '***' + ('@' + domain if separator else '')
    digits = ''.join(char for char in value if char.isdigit())
    return '******' + (digits[-3:] if len(digits) > 3 else '')


def cafe_customer_ids(vendor_id, user_ids):
    if not user_ids:
        return set()
    # Real cafe activity establishes the relationship; creating an empty wallet does not.
    query = text("""SELECT user_id FROM transactions
        WHERE vendor_id=:vendor_id AND user_id IN :user_ids
          AND lower(COALESCE(settlement_status,'')) NOT IN ('failed','rejected','cancelled','canceled')
        UNION SELECT user_id FROM cafe_wallet_ledger
        WHERE vendor_id=:vendor_id AND user_id IN :user_ids AND kind='topup' AND amount>0
        UNION SELECT user_id FROM cafe_play_sessions
        WHERE vendor_id=:vendor_id AND user_id IN :user_ids AND state IN ('active','completed')
    """).bindparams(bindparam('user_ids', expanding=True))
    return {row[0] for row in db.session.execute(query, dict(vendor_id=vendor_id,user_ids=user_ids))}


@bp_cafe.get('/<int:vendor_id>/gamers')
@jwt_required()
def search_gamers(vendor_id):
    staff_actor(vendor_id, 'wallet.topup')
    from app.models.user import User
    from app.models.contactInfo import ContactInfo
    q = str(request.args.get('q') or '').strip()[:100]
    if len(q) < 2 and not q.isdigit():
        return jsonify([])
    pattern = '%' + q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
    conditions = [User.name.ilike(pattern, escape='\\'), User.game_username.ilike(pattern, escape='\\'),
                  ContactInfo.email.ilike(pattern, escape='\\'), ContactInfo.phone.ilike(pattern, escape='\\')]
    if q.isdigit() and len(q) <= 10 and int(q) <= 2147483647:
        conditions.append(User.id == int(q))
    rows = db.session.query(User.id, User.name, User.game_username, ContactInfo.email, ContactInfo.phone).outerjoin(
        ContactInfo, and_(ContactInfo.parent_id == User.id, ContactInfo.parent_type == 'user')
    ).filter(or_(*conditions)).distinct().order_by(User.name, User.id).limit(20).all()
    customers = cafe_customer_ids(vendor_id, [r.id for r in rows])
    response = jsonify([dict(id=r.id, name=r.name, game_username=r.game_username,
        email=r.email if r.id in customers else masked_contact(r.email, email=True),
        phone=r.phone if r.id in customers else masked_contact(r.phone),
        is_cafe_customer=r.id in customers, contact_masked=r.id not in customers) for r in rows])
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@bp_cafe.get('/<int:vendor_id>/collections')
@jwt_required()
def collections_summary(vendor_id):
    staff_actor(vendor_id, 'transactions.view')
    from zoneinfo import ZoneInfo
    zone = ZoneInfo('Asia/Kolkata')
    date_text = request.args.get('date') or datetime.now(zone).date().isoformat()
    try:
        day = datetime.strptime(date_text, '%Y-%m-%d').replace(tzinfo=zone)
    except ValueError:
        raise CafeError('Choose a valid date (YYYY-MM-DD)')
    start = day.astimezone(timezone.utc).replace(tzinfo=None)
    end = (day + timedelta(days=1)).astimezone(timezone.utc).replace(tzinfo=None)
    rows = db.session.query(CafeLedger.method, CafeLedger.kind, func.sum(CafeLedger.amount)).filter(
        CafeLedger.vendor_id == vendor_id, CafeLedger.created_at >= start, CafeLedger.created_at < end,
        CafeLedger.method.in_(['cash', 'cafe_upi']), CafeLedger.kind.in_(['topup', 'food_collection', 'session_collection', 'refund'])
    ).group_by(CafeLedger.method, CafeLedger.kind).all()
    methods = {method: dict(received=0, returned=0, net=0) for method in ['cash', 'cafe_upi']}
    for method, kind, amount in rows:
        amount = int(amount or 0)
        methods[method]['returned' if kind == 'refund' else 'received'] += -amount if kind == 'refund' else amount
        methods[method]['net'] += amount
    return jsonify(date=date_text, timezone='Asia/Kolkata', methods=methods,
                   net=sum(value['net'] for value in methods.values()))


@bp_cafe.get('/<int:vendor_id>/collections/<int:entry_id>/payment')
@jwt_required()
def get_collection_payment(vendor_id, entry_id):
    staff_actor(vendor_id, 'wallet.refund')
    from app.services.collection_edit import read
    return jsonify(payment=read(vendor_id, entry_id))


@bp_cafe.put('/<int:vendor_id>/collections/<int:entry_id>/payment')
@jwt_required()
def put_collection_payment(vendor_id, entry_id):
    actor = staff_actor(vendor_id, 'wallet.refund')
    from app.services.collection_edit import edit
    body = request.get_json(silent=True)
    payment, changed = edit(vendor_id, entry_id, body if isinstance(body, dict) else {}, actor)
    db.session.commit()
    if changed:
        try:
            from app.services.websocket_service import socketio
            socketio.emit('booking_payment_update', {'vendor_id': vendor_id, 'payment_use_case': 'payment_edited', 'status': 'paid'},
                          room=f'vendor_{vendor_id}')
        except Exception:
            current_app.logger.warning('collection edit: socket emit failed for vendor %s', vendor_id)
    return jsonify(payment=payment, changed=changed)


@bp_cafe.get('/<int:vendor_id>/wallets/<int:user_id>')
@jwt_required()
def get_wallet(vendor_id, user_id):
    staff_actor(vendor_id, 'wallet.topup')
    row = CafeWallet.query.filter_by(vendor_id=vendor_id, user_id=user_id).first()
    entries = CafeLedger.query.filter_by(vendor_id=vendor_id, user_id=user_id).filter(~replaced_entry()).order_by(CafeLedger.id.desc()).limit(100).all()
    from app.services.session_extensions import ready, debt
    due=debt(vendor_id,user_id) if ready() else 0
    return jsonify(balance=row.balance if row else 0, reserved=row.reserved if row else 0,
                   credit_due_paise=due,net_balance_paise=(row.balance if row else 0)-due,
                   ledger=[serialize(e) for e in entries])


# One desk top-up or correction moves at most ₹1,00,000 (the dashboard form has the same cap).
DESK_MAX_PAISE = 10_000_000


def _desk_amount_cap(amount):
    if type(amount) is int and abs(amount) > DESK_MAX_PAISE:
        raise CafeError('Amount must be at most ₹1,00,000 at a time')


@bp_cafe.post('/<int:vendor_id>/wallets/<int:user_id>/topups')
@jwt_required()
def desk_topup(vendor_id, user_id):
    actor = staff_actor(vendor_id, 'wallet.topup')
    body = request.get_json(silent=True) or {}
    _desk_amount_cap(body.get('amount'))
    entry = topup(vendor_id, user_id, body, actor)
    db.session.commit()
    return jsonify(serialize(entry))


@bp_cafe.post('/<int:vendor_id>/ledger/<int:entry_id>/refund')
@jwt_required()
def refund_entry(vendor_id, entry_id):
    actor = staff_actor(vendor_id, 'wallet.refund')
    entry = refund(vendor_id, entry_id, request.get_json(silent=True) or {}, actor)
    db.session.commit()
    return jsonify(serialize(entry))


SHIFT_PERMISSIONS = ['wallet.topup', 'booking.manage', 'gaming.manage', 'transactions.view']


def _shift_actor(vendor_id):
    actor = staff_actor(vendor_id, SHIFT_PERMISSIONS)
    claims = get_jwt()
    actor['role'] = (claims.get('staff') or {}).get('role')
    return actor


def _can_view_all_shifts(vendor_id):
    try:
        staff_actor(vendor_id, 'transactions.view')
        return True
    except CafeError:
        return False


def _ist_range(args):
    import pytz
    zone = pytz.timezone('Asia/Kolkata')
    def parse(name):
        value = args.get(name)
        if not value:
            return None
        try:
            return datetime.strptime(value, '%Y-%m-%d').date()
        except ValueError:
            raise CafeError('Use dates like 2026-12-02')
    first, last = parse('from'), parse('to')
    to_utc = lambda day: zone.localize(datetime.combine(day, datetime.min.time())).astimezone(timezone.utc).replace(tzinfo=None)
    return (to_utc(first) if first else None), (to_utc(last + timedelta(days=1)) if last else None)


@bp_cafe.get('/<int:vendor_id>/shifts')
@jwt_required()
def shifts(vendor_id):
    """Shift history. Staff with report access see the whole cafe; others see their own."""
    from app.services import cafe_shift_service as shifts_service
    actor = _shift_actor(vendor_id)
    start, end = _ist_range(request.args)
    everyone = request.args.get('scope') != 'mine' and _can_view_all_shifts(vendor_id)
    rows = shifts_service.history(vendor_id, start, end, None if everyone else actor['id'],
                                  limit=500 if (start or end) else 50)
    return jsonify([shifts_service.present(r) for r in rows])


@bp_cafe.get('/<int:vendor_id>/shifts/current')
@jwt_required()
def current_shift(vendor_id):
    """What the dashboard needs on login: the open drawer shift and the last count."""
    from app.services import cafe_shift_service as shifts_service
    actor = _shift_actor(vendor_id)
    row = shifts_service.open_shift_for(vendor_id, actor)
    last = shifts_service.last_closed_shift(vendor_id)
    return jsonify(
        shift=shifts_service.present(row) if row else None,
        mine=bool(row and row.actor_id == actor['id']),
        last_closed=shifts_service.present(last, live=False) if last else None,
        actor={'id': actor['id'], 'name': actor['name'], 'role': actor.get('role')},
    )


@bp_cafe.post('/<int:vendor_id>/shifts/open')
@jwt_required()
def open_shift(vendor_id):
    from app.services import cafe_shift_service as shifts_service
    actor = _shift_actor(vendor_id)
    body = request.get_json(silent=True) or {}
    if 'opening_cash' not in body:
        body['opening_cash'] = 0
    try:
        row, previous = shifts_service.start(vendor_id, actor, body)
    except shifts_service.ShiftOpenElsewhere as busy:
        db.session.rollback()
        return jsonify(error=busy.message, code='shift_open_elsewhere', shift=shifts_service.present(busy.shift)), 409
    db.session.commit()
    _shift_changed(vendor_id)
    return jsonify(shifts_service.present(row))


@bp_cafe.post('/<int:vendor_id>/shifts/<shift_id>/close')
@jwt_required()
def close_shift(vendor_id, shift_id):
    from app.services import cafe_shift_service as shifts_service
    actor = _shift_actor(vendor_id)
    shifts_service.lock_cafe(vendor_id)
    row = CafeShift.query.filter_by(id=shift_id, vendor_id=vendor_id).populate_existing().with_for_update().first()
    if not row:
        raise CafeError('Shift not found', 404)
    if row.actor_id != actor['id'] and not row.closed_at and actor.get('role') not in ('owner', 'manager'):
        raise CafeError(f"Only {row.actor_name} or a manager can end this shift. Use Start shift to take over.", 403)
    shifts_service.close(vendor_id, row, actor, request.get_json(silent=True) or {})
    db.session.commit()
    _shift_changed(vendor_id)
    return jsonify(shifts_service.present(row))


@bp_cafe.get('/<int:vendor_id>/shifts/<shift_id>/cash-entries')
@jwt_required()
def shift_cash_entries(vendor_id, shift_id):
    """Every cash payment, refund and hand-over behind "Should be in drawer"."""
    from app.services import cafe_shift_service as shifts_service
    actor = _shift_actor(vendor_id)
    row = CafeShift.query.filter_by(id=shift_id, vendor_id=vendor_id).first()
    if not row:
        raise CafeError('Shift not found', 404)
    # An open drawer is shown to whoever may count it; past shifts follow the shift history rule.
    if row.closed_at and row.actor_id != actor['id'] and not _can_view_all_shifts(vendor_id):
        raise CafeError('You can only see your own past shifts', 403)
    return jsonify(shifts_service.cash_entries(row))


@bp_cafe.post('/<int:vendor_id>/shifts/<shift_id>/cash-drops')
@jwt_required()
def shift_cash_drop(vendor_id, shift_id):
    """Hand cash from the open drawer to the owner mid-shift."""
    from app.services import cafe_shift_service as shifts_service
    actor = _shift_actor(vendor_id)
    shifts_service.lock_cafe(vendor_id)
    row = CafeShift.query.filter_by(id=shift_id, vendor_id=vendor_id).populate_existing().with_for_update().first()
    if not row:
        raise CafeError('Shift not found', 404)
    shifts_service.cash_drop(vendor_id, row, actor, request.get_json(silent=True) or {})
    db.session.commit()
    _shift_changed(vendor_id)
    return jsonify(shifts_service.present(row))


def _shift_changed(vendor_id):
    try:
        from app.services.websocket_service import socketio
        socketio.emit('shift.updated', {'vendor_id': vendor_id}, room=f'vendor_{vendor_id}')
    except Exception:
        pass


@bp_cafe.get('/<int:vendor_id>/audit')
@jwt_required()
def audit_history(vendor_id):
    staff_actor(vendor_id, 'transactions.view')
    before = request.args.get('before', type=int)
    query = CafeAudit.query.filter_by(vendor_id=vendor_id)
    if before:
        query = query.filter(CafeAudit.id < before)
    return jsonify([serialize(r) for r in query.order_by(CafeAudit.id.desc()).limit(100).all()])


@bp_cafe.get('/<int:vendor_id>/activity')
@jwt_required()
def desk_activity(vendor_id):
    staff_actor(vendor_id, 'transactions.view')
    paged = 'page' in request.args
    try:
        page = integer(int(request.args.get('page', 1)), 1, 100000)
        size = integer(int(request.args.get('page_size', 25)), 1, 100)
    except (ValueError, TypeError):
        raise CafeError('Invalid activity page or page size',400)
    offset = (page-1)*size
    # A corrected payment shows as one "Payment edited" line, not as its ledger rows.
    queries = [CafeAudit.query.filter_by(vendor_id=vendor_id),
               CafeLedger.query.filter_by(vendor_id=vendor_id).filter(~CafeLedger.idempotency_key.startswith(CORRECTION_PREFIX))]
    models = [CafeAudit, CafeLedger]
    if request.args.get('shift_id'):
        shift = CafeShift.query.filter_by(id=request.args['shift_id'], vendor_id=vendor_id).first()
        if not shift:
            raise CafeError('Shift not found', 404)
        # Rows that name a shift belong to it (a close is written just after closed_at); the rest go by time.
        for index, model in enumerate(models):
            named = CafeAudit.details['shift_id'].as_string() if index == 0 else CafeLedger.shift_id
            during = [named.is_(None), model.created_at >= shift.opened_at]
            if shift.closed_at:
                during.append(model.created_at < shift.closed_at)
            queries[index] = queries[index].filter(or_(named == shift.id, and_(*during)))
    for index, model in enumerate(models):
        query = queries[index]
        if request.args.get('staff'):
            query = query.filter(model.actor_name == request.args['staff'])
        if request.args.get('action'):
            query = query.filter((model.action if index == 0 else model.kind) == request.args['action'])
        for parameter, upper in [('from',False),('to',True)]:
            if request.args.get(parameter):
                try:
                    boundary = datetime.strptime(request.args[parameter], '%Y-%m-%d') - timedelta(hours=5, minutes=30)
                except ValueError:
                    raise CafeError('Dates must use YYYY-MM-DD',400)
                query = query.filter(model.created_at < boundary+timedelta(days=1)) if upper else query.filter(model.created_at >= boundary)
        if request.args.get('search','').strip():
            from sqlalchemy import String, cast
            term = '%' + request.args['search'].strip().replace('%',r'\%').replace('_',r'\_') + '%'
            query = query.filter(or_(model.actor_name.ilike(term,escape='\\'),
                (model.action if index == 0 else model.kind).ilike(term,escape='\\'),
                cast(model.details if index == 0 else model.reason,String).ilike(term,escape='\\')))
        queries[index] = query
    total = sum(query.count() for query in queries) if paged else 0
    limit = offset+size if paged else 100
    records = []
    for row in queries[0].order_by(CafeAudit.created_at.desc(),CafeAudit.id.desc()).limit(limit).all():
        item = serialize(row)
        item['id'] = f'audit-{row.id}'
        # A discarded transaction keeps a full copy of its rows for restoring; the page needs only the summary.
        if isinstance(item.get('details'), dict) and 'rows' in item['details']:
            item['details'] = {k: v for k, v in item['details'].items() if k != 'rows'}
        records.append(item)
    for row in queries[1].order_by(CafeLedger.created_at.desc(),CafeLedger.id.desc()).limit(limit).all():
        records.append(dict(id=f'payment-{row.id}', actor_name=row.actor_name, action=row.kind,
            created_at=serialize(row)['created_at'], details=dict(user_id=row.user_id, amount=row.amount,
            method=row.method, reason=row.reason, transaction_id=row.id)))
    records.sort(key=lambda item: (item['created_at'], item['id']), reverse=True)
    if not paged:
        return jsonify(records[:100])
    staff = sorted(set(name for model in models for (name,) in db.session.query(model.actor_name).filter_by(vendor_id=vendor_id).distinct().all() if name))
    actions = sorted(set(name for model,field in [(CafeAudit,CafeAudit.action),(CafeLedger,CafeLedger.kind)] for (name,) in db.session.query(field).filter(model.vendor_id==vendor_id).distinct().all() if name))
    return jsonify(items=records[offset:offset+size],total=total,page=page,page_size=size,staff=staff,actions=actions)



@bp_cafe.get('/<int:vendor_id>/report')
@jwt_required()
def money_report(vendor_id):
    staff_actor(vendor_id, 'transactions.view')
    totals = db.session.query(CafeLedger.kind, func.sum(CafeLedger.amount)).filter_by(vendor_id=vendor_id).group_by(CafeLedger.kind).all()
    return jsonify(totals={kind:int(amount) for kind,amount in totals}, sessions=[serialize(r) for r in CafePlaySession.query.filter_by(vendor_id=vendor_id).order_by(CafePlaySession.created_at.desc()).limit(100).all()])


@bp_cafe.post('/<int:vendor_id>/logout')
@jwt_required()
def logout(vendor_id):
    actor = staff_actor(vendor_id, 'dashboard.view')
    row = CafeStaffSession.query.filter_by(jti=get_jwt()['jti']).populate_existing().with_for_update().one()
    row.closed_at = datetime.utcnow()
    audit(vendor_id, actor, 'session.logout', {'jti': row.jti})
    db.session.commit()
    return jsonify(ok=True)


@bp_cafe.post('/agent/qr')
def agent_qr():
    link = agent_link()
    pc_seen(link)
    from urllib.parse import urlencode
    token = signer().dumps({'link_id': link.id})
    base = current_app.config.get('CAFE_CHECKOUT_URL')
    if not base:
        raise CafeError('Cafe checkout URL has not been configured', 503)
    return jsonify(token=token, checkout_url=base + '?' + urlencode({'qr': token}), expires_in=QR_VALIDITY_SECONDS,
                   console_id=link.console_id, vendor_id=link.vendor_id,
                   # The dashboard station name (e.g. "PC 08"). The kiosk polls
                   # this, so already-linked PCs can show it without relinking.
                   console_name=agent_console_name(link))


def pc_seen(link):
    """Any poll from a linked kiosk proves the PC is on: keep it Online on the PC Kiosk page.

    An idle PC at the lock screen only polls /agent/session and /agent/qr; without this it
    showed Offline 90 s after its last game or session although it was still running."""
    try:
        from app.services import pc_remote
        pc_remote.touch(link)
    except ImportError:
        pass


def agent_console_name(link):
    from app.models.console import Console
    console = db.session.get(Console, link.console_id)
    if console is None:
        return None
    name = str(getattr(console, 'model_number', None) or '').strip()
    if name:
        return name
    # A PS TV station has no model name set more often than a PC: label it by type
    # ("PS5 3"), never "PC 3". PC kiosks keep their old fallback.
    slug = ''.join(ch for ch in str(getattr(console, 'console_type', None) or '').lower() if ch.isalnum())
    kind = next((label for prefix, label in (('ps5', 'PS5'), ('ps4', 'PS4'), ('xbox', 'Xbox'))
                 if slug.startswith(prefix)), 'PC')
    return f"{kind} {console.console_number}"


def checkout_details(link, user_id, include_bookings=False):
    from app.models.vendor import Vendor
    from app.models.console import Console
    row = CafeWallet.query.filter_by(vendor_id=link.vendor_id, user_id=user_id).first()
    from app.services.payment_methods import accepted_methods
    accepted = accepted_methods(link.vendor_id)
    # The self-service QR flow can only collect cafe wallet funds today. Other
    # accepted methods require a separate booking checkout or staff collection.
    result = dict(enabled_payment_methods=sorted(accepted),
        qr_payment_methods=(['cafe_wallet'] if 'cafe_wallet' in accepted else []),
        cafe_name=db.session.get(Vendor, link.vendor_id).public_name,
        console_number=db.session.get(Console, link.console_id).console_number,
        console_name=agent_console_name(link),
        vendor_id=link.vendor_id, console_id=link.console_id, policy=policy(link.vendor_id),
        available_balance=(row.balance-row.reserved) if row else 0)
    from app.services.cafe_session_pricing import session_prices, console_durations
    try:
        result['policy']['durations'] = session_prices(link, console_durations(link))
    except ValueError as error:
        result['policy']['durations'] = []
        result['pricing_error'] = str(error)
    result['pricing_source'] = 'console_pricing'
    if include_bookings:
        from app.services.cafe_booking_service import existing_bookings
        result['bookings'] = existing_bookings(link, user_id)
        active = CafePlaySession.query.filter_by(link_id=link.id, user_id=user_id).filter(CafePlaySession.state.in_(['reserved','active'])).first()
        result['active_session_id'] = active.id if active else None
    return result


def public_session(row):
    link = db.session.get(ConsoleLinkSession, row.link_id)
    from app.services.cafe_continuation_service import snapshot
    return dict(snapshot(row), checkout=checkout_details(link, row.user_id))


@bp_cafe.get('/checkout')
@gamer_required
def checkout_info():
    link = gamer_qr(request.args.get('qr'))
    return jsonify(checkout_details(link, g.cafe_user_id, include_bookings=True))


@bp_cafe.post('/checkout')
@gamer_required
def checkout():
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict) or body.get('meals'):
        raise CafeError('Food orders have a separate checkout.')
    link = gamer_qr(body.get('qr'))
    if body.get('booking_id') is not None:
        if body.get('payment_method') not in (None, 'existing_booking'):
            raise CafeError('Existing bookings do not require a second payment.')
        from app.services.cafe_booking_service import reserve_booking
        session = reserve_booking(link, g.cafe_user_id, body['booking_id'], body.get('idempotency_key'))
    else:
        method = body.get('payment_method')
        if method not in ('cafe_wallet',):
            raise CafeError('This QR checkout currently supports cafe wallet only. Use a supported booking checkout or visit the cafe desk.', 400)
        if type(body.get('use_available_balance',False)) is not bool:
            raise CafeError('use_available_balance must be boolean')
        session = reserve(link.vendor_id, g.cafe_user_id, link, body.get('minutes'), body.get('idempotency_key'),
                          expected_amount=integer(body.get('expected_amount'), minimum=0),
                          use_available_balance=body.get('use_available_balance',False))
    db.session.commit()
    from app.services.cafe_slot_reservations import notify_slot_changes
    notify_slot_changes(session)
    return jsonify(public_session(session)), 202 if session.state == 'reserved' else 200


def command(session):
    from app.services.cafe_continuation_service import snapshot
    return dict(snapshot(session), command_token=session.command_token)


@bp_cafe.get('/sessions/<session_id>')
@gamer_required
def session_status(session_id):
    row = CafePlaySession.query.filter_by(id=session_id, user_id=g.cafe_user_id).first()
    if not row:
        raise CafeError('Session not found', 404)
    return jsonify(public_session(row))


@bp_cafe.get('/agent/session')
def agent_session():
    link = agent_link()
    pc_seen(link)
    # A staff-started session whose unlock_request the kiosk missed (socket reconnecting).
    from app.services.kiosk_unlock_redelivery import poll_start, redeliver_unlock
    missed = redeliver_unlock(link, 'lock screen poll')
    row = CafePlaySession.query.filter_by(link_id=link.id).filter(CafePlaySession.state.in_(['reserved', 'active'])).first()
    from app.services.session_extensions import ready, RuntimeSession, seen, dispatch
    if row and ready():
        runtime=RuntimeSession.query.filter_by(source_kind='self_qr',source_id=row.id,ended_at=None).first()
        # The lock screen polls this every few seconds. It proves the kiosk app
        # is running, not that anyone is playing: the PC locks at the paid end
        # (it only plays until reserved_until). Counting the poll as a heartbeat
        # after that end metered a locked PC as overtime all night. Past the
        # paid end only the playing timer's own heartbeat (/api/kiosk/session)
        # keeps the meter running.
        if runtime and datetime.utcnow()<runtime.reserved_until:
            seen(runtime);db.session.commit();dispatch()
    return jsonify(command(row) if row else poll_start(missed))


@bp_cafe.post('/agent/ack')
def agent_ack():
    link = agent_link()
    body = request.get_json(silent=True) or {}
    if type(body.get('success')) is not bool:
        raise CafeError('success must be boolean')
    row = acknowledge(body.get('session_id'), link, body.get('command_token'), body['success'])
    if row.state=='active' and row.kind=='wallet':
        from app.services.session_extensions import ready,attach
        if ready():attach(link,{'kind':'self_qr','id':row.id})
    db.session.commit()
    from app.services.cafe_slot_reservations import notify_slot_changes
    notify_slot_changes(row)
    return jsonify(serialize(row))


def register_cafe_runtime(app, socketio):
    app.register_error_handler(CafeError, cafe_error)
    from flask_socketio import join_room
    @socketio.on('connect', namespace='/cafe-agent')
    def connect(auth):
        try:
            link = agent_link((auth or {}).get('token'))
            join_room(f'cafe-agent:{link.id}')
        except CafeError:
            return False

    @app.cli.command('cafe-reconcile')
    def reconcile():
        """Expire reservations, complete sessions and record staff session expiry."""
        expire_sessions()

    def worker():
        while True:
            with app.app_context():
                try:
                    expire_sessions()
                except Exception:
                    db.session.rollback()
                    app.logger.exception('Cafe reconciliation failed')
                finally:
                    db.session.remove()
            socketio.sleep(5)
    @app.cli.command('cafe-email-dispatch')
    def email_dispatch():
        from app.services.cafe_owner_email import dispatch_owner_emails
        dispatch_owner_emails()

    def email_worker():
        # SMTP cannot delay expiry and slot reconciliation.
        while True:
            with app.app_context():
                try:
                    from app.services.cafe_owner_email import dispatch_owner_emails
                    dispatch_owner_emails()
                except Exception:
                    db.session.rollback()
                    app.logger.exception('Cafe owner email dispatch failed')
                finally:
                    db.session.remove()
            socketio.sleep(15)

    if app.config.get('CAFE_RECONCILER_ENABLED', False):
        socketio.start_background_task(worker)
        socketio.start_background_task(email_worker)


@bp_cafe.get('/food/menu')
@gamer_required
def food_menu():
    from app.models.extraServiceMenu import ExtraServiceMenu
    from app.models.extraServiceCategory import ExtraServiceCategory
    link = food_context(request.args)
    settings = policy(link.vendor_id)
    if not settings['food_ordering']:
        raise CafeError('Food ordering is disabled', 403)
    rows = db.session.query(ExtraServiceMenu).join(ExtraServiceCategory).filter(
        ExtraServiceCategory.vendor_id == link.vendor_id, ExtraServiceCategory.is_active.is_(True),
        ExtraServiceMenu.is_active.is_(True)).all()
    from decimal import Decimal, ROUND_HALF_UP
    return jsonify(collector=settings['food_collection'], items=[{'id':r.id,'name':r.name,
        'amount':int((Decimal(str(r.price))*100).quantize(Decimal('1'), rounding=ROUND_HALF_UP)),
        'stock':r.stock_quantity} for r in rows])


@bp_cafe.post('/food/orders')
@gamer_required
def food_order():
    from decimal import Decimal, ROUND_HALF_UP
    from app.models.extraServiceMenu import ExtraServiceMenu
    from app.models.extraServiceCategory import ExtraServiceCategory
    from app.services.cafe_wallet_service import fingerprint, key
    from app.models.vendor import Vendor
    body = request.get_json(silent=True) or {}
    link = food_context(body)
    if db.engine.dialect.name=='postgresql':
        from app.services.kiosk_security import vendor_lock
        vendor_lock(link.vendor_id)
    Vendor.query.filter_by(id=link.vendor_id).populate_existing().with_for_update().one()
    settings = policy(link.vendor_id)
    if not settings['food_ordering']:
        raise CafeError('Food ordering is disabled', 403)
    selections = body.get('items')
    if not isinstance(selections, list) or not 1 <= len(selections) <= 30:
        raise CafeError('Select 1–30 food items')
    idem = key(body.get('idempotency_key'))
    fp = fingerprint(selections)
    existing = CafeFoodOrder.query.filter_by(vendor_id=link.vendor_id, user_id=g.cafe_user_id, idempotency_key=idem).first()
    if existing:
        if existing.fingerprint != fp:
            raise CafeError('Idempotency key already used', 409)
        return jsonify(serialize(existing))
    items, total, seen = [], 0, set()
    for selected in selections:
        if not isinstance(selected, dict):
            raise CafeError('Invalid food item')
        menu_id, quantity = integer(selected.get('id')), integer(selected.get('quantity'), 1, 50)
        if menu_id in seen:
            raise CafeError('Duplicate food item')
        seen.add(menu_id)
        menu = db.session.query(ExtraServiceMenu).join(ExtraServiceCategory).filter(
            ExtraServiceMenu.id == menu_id, ExtraServiceCategory.vendor_id == link.vendor_id,
            ExtraServiceCategory.is_active.is_(True), ExtraServiceMenu.is_active.is_(True)
        ).with_for_update(of=ExtraServiceMenu).first()
        if not menu or (menu.stock_quantity is not None and menu.stock_quantity < quantity):
            raise CafeError('Food item unavailable', 409)
        unit = int((Decimal(str(menu.price))*100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
        if unit < 0:
            raise CafeError('Invalid menu price')
        if menu.stock_quantity is not None:
            menu.stock_quantity -= quantity
        items.append({'id': menu.id, 'name': menu.name, 'quantity': quantity, 'unit_amount': unit})
        total += unit * quantity
    order = CafeFoodOrder(id=str(uuid.uuid4()), vendor_id=link.vendor_id, user_id=g.cafe_user_id,
        items=items, amount=total, collector=settings['food_collection'], state='pay_at_store',
        idempotency_key=idem, fingerprint=fp)
    db.session.add(order)
    audit(link.vendor_id, {'id':f'gamer-{g.cafe_user_id}', 'name':'Gamer self-service'},
          'food.ordered', {'order_id':order.id,'collector':order.collector,'amount':total})
    db.session.commit()
    return jsonify(serialize(order)), 201


@bp_cafe.get('/<int:vendor_id>/food/orders')
@jwt_required()
def desk_food_orders(vendor_id):
    staff_actor(vendor_id, 'store.manage')
    return jsonify([serialize(o) for o in CafeFoodOrder.query.filter_by(vendor_id=vendor_id).order_by(CafeFoodOrder.created_at.desc()).limit(100).all()])


@bp_cafe.post('/<int:vendor_id>/food/orders/<order_id>/collect')
@jwt_required()
def collect_food(vendor_id, order_id):
    actor = staff_actor(vendor_id, 'wallet.topup')
    body = request.get_json(silent=True) or {}
    order = CafeFoodOrder.query.filter_by(id=order_id, vendor_id=vendor_id).first()
    if not order:
        raise CafeError('Order not found', 404)
    if order.collector != 'cafe':
        raise CafeError('The food store collects this order directly', 403)
    from app.services.cafe_wallet_service import ledger, fingerprint
    w = wallet(vendor_id, order.user_id)
    order = CafeFoodOrder.query.filter_by(id=order_id).populate_existing().with_for_update().one()
    if order.state == 'paid':
        return jsonify(serialize(order))
    method = body.get('method')
    if method not in policy(vendor_id)['desk_methods']:
        raise CafeError('Desk payment method disabled', 403)
    shift = drawer_shift(vendor_id, actor)
    if method == 'cash' and not shift:
        raise CafeError('No shift is open. Start a shift before taking cash.', 409)
    # Collection enters shift reconciliation, never the gamer's wallet balance.
    ledger(w, 'food_collection', order.amount, actor, f'food:{order.id}', fingerprint([order.id]),
           method=method, shift_id=shift.id if shift else None, reason=f'Food order {order.id}')
    order.state = 'paid'
    audit(vendor_id, actor, 'food.collected', {'order_id':order.id, 'method':method, 'amount':order.amount})
    db.session.commit()
    return jsonify(serialize(order))


@bp_cafe.post('/<int:vendor_id>/wallets/<int:user_id>/adjustments')
@jwt_required()
def adjust_wallet(vendor_id, user_id):
    from app.services.cafe_wallet_service import key, fingerprint, ledger
    actor = staff_actor(vendor_id, 'wallet.adjust')
    body = request.get_json(silent=True) or {}
    amount = integer(body.get('amount'), -100000000, 100000000)
    _desk_amount_cap(amount)
    reason = str(body.get('reason') or '').strip()
    if not amount or not 3 <= len(reason) <= 500:
        raise CafeError('A nonzero amount and adjustment reason are required')
    idem = key(body.get('idempotency_key'))
    fp = fingerprint([user_id, amount, reason])
    w = wallet(vendor_id, user_id)
    from app.models.user import User
    if not db.session.get(User,user_id):
        raise CafeError('Gamer not found', 404)
    existing = CafeLedger.query.filter_by(vendor_id=vendor_id,idempotency_key=idem).first()
    if existing:
        if existing.fingerprint != fp or existing.actor_id != actor['id']:
            raise CafeError('Idempotency key already used', 409)
        return jsonify(serialize(existing))
    if w.balance + amount < w.reserved:
        raise CafeError('Adjustment would spend reserved funds', 409)
    w.balance += amount
    entry = ledger(w, 'adjustment', amount, actor, idem, fp, reason=reason)
    audit(vendor_id, actor, 'wallet.adjusted', {'user_id':user_id, 'amount':amount, 'reason':reason})
    db.session.commit()
    return jsonify(serialize(entry))


def food_context(data):
    session_id = data.get('session_id')
    if session_id:
        row = CafePlaySession.query.filter_by(id=session_id, user_id=g.cafe_user_id).first()
        if not row or row.state not in ('reserved', 'active'):
            raise CafeError('An active session is required', 403)
        return db.session.get(ConsoleLinkSession, row.link_id)
    return gamer_qr(data.get('qr'))


@bp_cafe.get('/<int:vendor_id>/sessions/live')
@jwt_required()
def live_qr_sessions(vendor_id):
    staff_actor(vendor_id, 'dashboard.view')
    from app.services.cafe_continuation_service import snapshot
    from app.models.user import User
    from app.models.console import Console
    items=[]
    # Notifications only need approval requests; avoid computing every live bill.
    if request.args.get('requests_only') != '1':
        query = db.session.query(CafePlaySession, User.name, Console).outerjoin(
            User, User.id == CafePlaySession.user_id).outerjoin(
            Console, Console.id == CafePlaySession.console_id).filter(
            CafePlaySession.vendor_id == vendor_id,
            or_(CafePlaySession.state.in_(['reserved','active']),
                and_(CafePlaySession.due_amount>0,CafePlaySession.settled_at.is_(None)),
                CafePlaySession.id.in_(db.session.query(CafeContinuation.parent_id).filter_by(vendor_id=vendor_id,state='pending'))))
        # Regular bookings are already supplied by the dashboard booking feed.
        # Keep the default response compatible with existing clients.
        if request.args.get('exclude_existing_bookings') == '1':
            query = query.filter(CafePlaySession.kind != 'existing_booking')
        for row, name, console in query.order_by(CafePlaySession.created_at.desc()).all():
            items.append(dict(snapshot(row),gamer_name=name or f'Gamer {row.user_id}',
                              console_name=str(getattr(console, 'model_number', None) or '').strip() or None,
                              console_number=console.console_number if console is not None and console.console_number is not None else row.console_id))
    requests=[]
    pending = db.session.query(CafeContinuation, CafeOwnerEmail).outerjoin(
        CafeOwnerEmail, CafeOwnerEmail.request_id == CafeContinuation.id).filter(
        CafeContinuation.vendor_id == vendor_id, CafeContinuation.state == 'pending').all()
    for row, email in pending:
        requests.append(dict(serialize(row),email_delivery={
            'sent': bool(email and email.sent_at), 'error': email.last_error if email else 'Email not queued'}))
    return jsonify(items=items,requests=requests)


@bp_cafe.get('/sessions/<session_id>/continuation/quote')
@gamer_required
def continuation_quote(session_id):
    row=CafePlaySession.query.filter_by(id=session_id,user_id=g.cafe_user_id).first()
    if not row: raise CafeError('Session not found',404)
    from app.services.cafe_session_pricing import session_prices, console_durations
    from app.services.cafe_slot_reservations import local_window
    start=max(datetime.utcnow(),row.ends_at or datetime.utcnow())
    local,_=local_window(start,start)
    local=local.replace(second=0,microsecond=0)
    return jsonify(durations=session_prices(db.session.get(ConsoleLinkSession,row.link_id),
        console_durations(db.session.get(ConsoleLinkSession,row.link_id),now=local),now=local,check_capacity=False),billing='fixed_duration',
        owner_approval_required=True,slots_reserved_on_approval=True)


@bp_cafe.post('/sessions/<session_id>/continuation')
@gamer_required
def gamer_continuation(session_id):
    from app.services.cafe_continuation_service import request_continuation, publish_session
    row=request_continuation(session_id,g.cafe_user_id,request.get_json(silent=True) or {})
    db.session.commit()
    publish_session(db.session.get(CafePlaySession,row.parent_id))
    return jsonify(serialize(row)),202


@bp_cafe.post('/<int:vendor_id>/continuations/<request_id>/decision')
@jwt_required()
def owner_continuation_decision(vendor_id,request_id):
    actor=staff_actor(vendor_id,'dashboard.view')
    # Financial credit authority cannot be delegated through custom RBAC permissions.
    if (get_jwt().get('staff') or {}).get('role')!='owner':
        raise CafeError('Only the cafe owner can approve or reject credit play',403)
    from app.services.cafe_continuation_service import decide, publish_session
    row=decide(vendor_id,request_id,request.get_json(silent=True) or {},actor)
    db.session.commit()
    publish_session(db.session.get(CafePlaySession,row.parent_id))
    if row.session_id:
        from app.services.cafe_slot_reservations import notify_slot_changes
        notify_slot_changes(db.session.get(CafePlaySession,row.session_id))
    return jsonify(serialize(row))


@bp_cafe.post('/<int:vendor_id>/sessions/<session_id>/end')
@jwt_required()
def staff_end_qr_session(vendor_id,session_id):
    actor=staff_actor(vendor_id,'dashboard.view')
    if (get_jwt().get('staff') or {}).get('role')!='owner':
        staff_actor(vendor_id,'booking.manage')
    if not CafePlaySession.query.filter_by(id=session_id,vendor_id=vendor_id).first():
        raise CafeError('Session not found',404)
    from app.services.cafe_continuation_service import end_session,snapshot
    row=end_session(session_id,actor);db.session.commit()
    from app.services.cafe_slot_reservations import notify_slot_changes
    notify_slot_changes(row)
    payload=snapshot(row)
    # Kid accounts: say where the unpaid due went (Gamer credit), for the End dialog.
    from app.models.kid_credit import KidSessionCreditLink
    link=KidSessionCreditLink.query.filter_by(vendor_id=vendor_id,session_id=row.id).first()
    payload['kid_credit']={'open_paise':link.open_paise,'over_limit':bool(link.over_limit)} if link and link.open_paise else None
    return jsonify(payload)


@bp_cafe.post('/agent/session/end')
def agent_end_qr_session():
    link=agent_link();body=request.get_json(silent=True) or {}
    row=CafePlaySession.query.filter_by(id=body.get('session_id'),link_id=link.id).first()
    if not row or not secrets.compare_digest(row.command_token,str(body.get('command_token'))):
        raise CafeError('Invalid PC session',403)
    from app.services.cafe_continuation_service import end_session,snapshot
    row=end_session(row.id,{'id':f'pc-{link.console_id}','name':f'PC {link.console_id}'})
    db.session.commit()
    from app.services.cafe_slot_reservations import notify_slot_changes
    notify_slot_changes(row)
    return jsonify(snapshot(row))


@bp_cafe.post('/<int:vendor_id>/sessions/<session_id>/settle')
@jwt_required()
def settle_qr_session(vendor_id,session_id):
    actor=staff_actor(vendor_id,'wallet.topup')
    from app.services.cafe_continuation_service import settle,publish_session,snapshot
    row=settle(vendor_id,session_id,request.get_json(silent=True) or {},actor)
    db.session.commit();publish_session(row)
    return jsonify(snapshot(row))


@bp_cafe.get('/agent/status')
def agent_realtime_snapshot():
    """Reconnect snapshot includes the last stopped session and any pending decision."""
    link=agent_link()
    row=CafePlaySession.query.filter_by(link_id=link.id).order_by(CafePlaySession.created_at.desc()).first()
    from app.services.cafe_continuation_service import snapshot
    return jsonify(session=command(row) if row else None,play_allowed=bool(row and snapshot(row)['play_allowed']),
                   server_time=datetime.utcnow().isoformat()+'Z')


@bp_cafe.post('/agent/continuation')
def agent_request_continuation():
    link=agent_link();body=request.get_json(silent=True) or {}
    row=CafePlaySession.query.filter_by(id=body.get('session_id'),link_id=link.id).first()
    if not row or not secrets.compare_digest(row.command_token,str(body.get('command_token'))):
        raise CafeError('Invalid PC session',403)
    from app.services.cafe_continuation_service import request_continuation,publish_session
    continuation=request_continuation(row.id,row.user_id,body);db.session.commit()
    publish_session(row)
    return jsonify(serialize(continuation)),202


@bp_cafe.get('/agent/continuation/quote')
def agent_continuation_quote():
    link=agent_link()
    row=CafePlaySession.query.filter_by(id=request.args.get('session_id'),link_id=link.id).first()
    if not row or not secrets.compare_digest(row.command_token,str(request.headers.get('X-Session-Command'))):
        raise CafeError('Invalid PC session',403)
    from app.services.cafe_session_pricing import session_prices, console_durations
    from app.services.cafe_slot_reservations import local_window
    start=max(datetime.utcnow(),row.ends_at or datetime.utcnow());local,_=local_window(start,start)
    local=local.replace(second=0,microsecond=0)
    return jsonify(durations=session_prices(link,console_durations(db.session.get(ConsoleLinkSession,row.link_id),now=local),now=local,check_capacity=False),
                   billing='fixed_duration',owner_approval_required=True)


@bp_cafe.get('/checkout/affordable')
@gamer_required
def wallet_affordable_checkout():
    link=gamer_qr(request.args.get('qr'))
    from app.services.cafe_session_pricing import affordable_duration, console_durations
    row=CafeWallet.query.filter_by(vendor_id=link.vendor_id,user_id=g.cafe_user_id).first()
    balance=row.balance-row.reserved if row else 0
    quote=affordable_duration(link,balance,console_durations(link))
    return jsonify(duration=quote,available_balance=balance,currency='INR',
                   reason=None if quote else 'Balance or slots do not cover a five-minute session. Visit the desk.')


@bp_cafe.get('/<int:vendor_id>/ledger')
@jwt_required()
def financial_movement_ledger(vendor_id):
    staff_actor(vendor_id,'transactions.view')
    from app.services.cafe_audit_reports import ledger_report
    return jsonify(ledger_report(vendor_id,request.args))


@bp_cafe.get('/<int:vendor_id>/consoles/<int:console_id>/history')
@jwt_required()
def console_usage_history(vendor_id,console_id):
    staff_actor(vendor_id,'gaming.manage')
    from app.services.cafe_audit_reports import console_history
    return jsonify(console_history(vendor_id,console_id,request.args))
