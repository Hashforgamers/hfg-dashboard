"""Cafe-managed accounts: staff-created gamers who sign in on a cafe PC with a
cafe-scoped username and password instead of a phone, email or the Hash app.

Money, checkout and PC session start reuse the existing cafe wallet flow: a
successful kiosk login returns an ordinary ``cafe_gamer`` checkout token bound
to the PC that signed in, plus that PC's checkout ``qr`` value.
"""
from datetime import datetime, timedelta, timezone
import re
import secrets
import uuid

import jwt
from flask import current_app
from sqlalchemy import inspect, text, func
from werkzeug.security import generate_password_hash, check_password_hash

from app.extension.extensions import db
from app.models.cafe_managed_account import CafeManagedAccount, CafeManagedLoginAttempt
from app.services.cafe_wallet_service import CafeError, audit
from app.services import form_validation as fv

USERNAME_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{2,23}$')
PASSWORD_MIN, PASSWORD_MAX = 6, 64
# Reserved, never-routable TLD (RFC 2606): no mail can ever reach a real inbox.
PLACEHOLDER_EMAIL_DOMAIN = 'managed.hashforgamers.invalid'
GAMER_TOKEN_SECONDS = 15 * 60
CHANGE_TOKEN_SECONDS = 5 * 60
ACCOUNT_LOCK_FAILURES = 5
ACCOUNT_LOCK_MINUTES = 15
USERNAME_WINDOW_FAILURES = 5
PC_WINDOW_FAILURES = 20
WINDOW_MINUTES = 15
# Comparing against a real hash for unknown usernames keeps timing uniform.
_DUMMY_HASH = None


class ManagedError(CafeError):
    """CafeError with a stable machine-readable ``code`` for the kiosk."""

    def __init__(self, message, status=400, code='invalid_request', **extra):
        super().__init__(message, status)
        self.code, self.extra = code, extra


def _dummy_hash():
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = generate_password_hash(secrets.token_urlsafe(16))
    return _DUMMY_HASH


# ---------------------------------------------------------------- validation

def normalize_username(value):
    if not isinstance(value, str):
        raise ManagedError('Enter a username', 400, 'invalid_username')
    key = value.strip().lower()
    if not USERNAME_RE.fullmatch(key):
        raise ManagedError('Usernames are 3–24 characters: letters, numbers, dot, dash or underscore, '
                           'starting with a letter or number', 400, 'invalid_username')
    return value.strip(), key


def validate_password(value, field='password'):
    if not isinstance(value, str) or not PASSWORD_MIN <= len(value) <= PASSWORD_MAX:
        raise ManagedError(f'Passwords must be {PASSWORD_MIN}–{PASSWORD_MAX} characters', 400, 'weak_password')
    if len(set(value)) < 3:
        raise ManagedError('Choose a password with at least 3 different characters', 400, 'weak_password')
    if value.strip() != value:
        raise ManagedError('Passwords cannot start or end with a space', 400, 'weak_password')
    return value


def generate_password():
    # Easy to read aloud to a kid at the desk: no 0/O/1/l/I.
    alphabet = 'abcdefghjkmnpqrstuvwxyz23456789'
    return ''.join(secrets.choice(alphabet) for _ in range(8))


def _text(value, name, maximum, required=False):
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ManagedError(f'{name} is required', 400, 'invalid_request')
        return None
    if not isinstance(value, str) or len(value.strip()) > maximum:
        raise ManagedError(f'{name} must be at most {maximum} characters', 400, 'invalid_request')
    return value.strip()


def _phone(value):
    """Guardian mobile as 10 digits (Indian mobile, +91 / 0 prefix allowed), or None."""
    value = _text(value, 'Guardian phone', 20)
    try:
        return fv.indian_mobile(value, label='Guardian phone')
    except fv.FieldInvalid as err:
        raise ManagedError(str(err), 400, 'invalid_request')


def _person(value, name, maximum, required=False):
    """A person's name: letters required, single-spaced, no junk (see form_validation.name)."""
    value = _text(value, name, maximum, required=required)
    if value is None:
        return None
    try:
        return fv.name(value, label=name, max_len=maximum)
    except fv.FieldInvalid as err:
        raise ManagedError(str(err), 400, 'invalid_request')


def _bool(value, name, default):
    if value is None:
        return default
    if type(value) is not bool:
        raise ManagedError(f'{name} must be true or false', 400, 'invalid_request')
    return value


# ----------------------------------------------------------------- staff side

def _users_columns():
    return {column['name'] for column in inspect(db.engine).get_columns('users')}


def _insert_user(display_name, game_username):
    columns = _users_columns()
    values = {'name': display_name, 'game_username': game_username}
    optional = {'fid': f'cafe-managed:{uuid.uuid4()}', 'parent_type': 'user', 'platform': 'cafe_managed'}
    values.update({name: value for name, value in optional.items() if name in columns})
    names = ', '.join(values)
    params = ', '.join(':' + name for name in values)
    return db.session.execute(text(f'INSERT INTO users ({names}) VALUES ({params}) RETURNING id'), values).scalar_one()


def _unique_game_username(username_key, vendor_id):
    base = f'{username_key}.c{vendor_id}'
    candidate = base
    for _ in range(5):
        taken = db.session.execute(text('SELECT 1 FROM users WHERE lower(game_username)=lower(:u)'),
                                   {'u': candidate}).first()
        if not taken:
            return candidate
        candidate = f'{base}-{secrets.token_hex(2)}'
    raise ManagedError('Could not reserve a Hash username. Try a different username.', 409, 'username_taken')


def _vendor_lock(vendor_id):
    if db.engine.dialect.name == 'postgresql':
        from app.services.kiosk_security import vendor_lock
        vendor_lock(vendor_id)


def create_account(vendor_id, body, actor):
    if not isinstance(body, dict):
        raise ManagedError('Invalid request body')
    username, username_key = normalize_username(body.get('username'))
    display_name = _person(body.get('display_name'), 'Name', 80, required=True)
    supplied = body.get('password')
    password = validate_password(supplied) if supplied not in (None, '') else generate_password()
    _vendor_lock(vendor_id)
    if CafeManagedAccount.query.filter_by(vendor_id=vendor_id, username_key=username_key).first():
        raise ManagedError('This username is already used at this cafe', 409, 'username_taken')
    user_id = _insert_user(display_name, _unique_game_username(username_key, vendor_id))
    db.session.execute(text('''INSERT INTO contact_info (email, phone, parent_id, parent_type)
        VALUES (:email, :phone, :uid, 'user')'''),
        {'email': f'u{user_id}.c{vendor_id}@{PLACEHOLDER_EMAIL_DOMAIN}', 'phone': '', 'uid': user_id})
    now = datetime.utcnow()
    row = CafeManagedAccount(
        user_id=user_id, vendor_id=vendor_id, username=username, username_key=username_key,
        display_name=display_name, password_hash=generate_password_hash(password),
        must_change_password=_bool(body.get('require_password_change'), 'require_password_change', False),
        password_changed_at=now, is_minor=_bool(body.get('is_minor'), 'is_minor', True),
        guardian_name=_person(body.get('guardian_name'), 'Guardian name', 120),
        guardian_phone=_phone(body.get('guardian_phone')), notes=_text(body.get('notes'), 'Notes', 500),
        status='active', failed_attempts=0, created_by_id=actor['id'], created_by_name=actor['name'],
        created_at=now, updated_at=now)
    db.session.add(row)
    db.session.flush()
    audit(vendor_id, actor, 'managed_account.created', {
        'user_id': user_id, 'username': username, 'is_minor': row.is_minor,
        'password_generated': supplied in (None, ''), 'require_password_change': row.must_change_password})
    return row, (password if supplied in (None, '') else None)


def get_account(vendor_id, user_id, lock=False):
    query = CafeManagedAccount.query.filter_by(vendor_id=vendor_id, user_id=user_id)
    if lock:
        query = query.populate_existing().with_for_update()
    row = query.first()
    if not row:
        raise ManagedError('Managed account not found', 404, 'not_found')
    return row


def update_account(vendor_id, user_id, body, actor):
    if not isinstance(body, dict):
        raise ManagedError('Invalid request body')
    row = get_account(vendor_id, user_id, lock=True)
    changes = {}
    if 'display_name' in body:
        changes['display_name'] = _person(body['display_name'], 'Name', 80, required=True)
    if 'guardian_name' in body:
        changes['guardian_name'] = _person(body['guardian_name'], 'Guardian name', 120)
    if 'guardian_phone' in body:
        changes['guardian_phone'] = _phone(body['guardian_phone'])
    if 'notes' in body:
        changes['notes'] = _text(body['notes'], 'Notes', 500)
    if 'is_minor' in body:
        changes['is_minor'] = _bool(body['is_minor'], 'is_minor', row.is_minor)
    if 'status' in body:
        if body['status'] not in ('active', 'disabled'):
            raise ManagedError('Status must be active or disabled')
        changes['status'] = body['status']
    if 'unlock' in body and _bool(body['unlock'], 'unlock', False):
        changes['failed_attempts'], changes['locked_until'] = 0, None
    before = {name: getattr(row, name) for name in changes}
    for name, value in changes.items():
        setattr(row, name, value)
    if 'display_name' in changes:
        db.session.execute(text('UPDATE users SET name=:n WHERE id=:id'), {'n': changes['display_name'], 'id': user_id})
    row.updated_at = datetime.utcnow()
    # Guardian contact is personal data: record which fields changed, not values.
    audit(vendor_id, actor, 'managed_account.updated', {
        'user_id': user_id, 'fields': sorted(changes),
        **({'status': [before['status'], changes['status']]} if 'status' in changes else {})})
    return row


def reset_password(vendor_id, user_id, body, actor):
    body = body if isinstance(body, dict) else {}
    row = get_account(vendor_id, user_id, lock=True)
    supplied = body.get('new_password')
    password = validate_password(supplied) if supplied not in (None, '') else generate_password()
    row.password_hash = generate_password_hash(password)
    row.must_change_password = _bool(body.get('require_password_change'), 'require_password_change', False)
    row.password_changed_at = row.updated_at = datetime.utcnow()
    row.failed_attempts, row.locked_until = 0, None
    audit(vendor_id, actor, 'managed_account.password_reset', {
        'user_id': user_id, 'username': row.username, 'password_generated': supplied in (None, ''),
        'require_password_change': row.must_change_password})
    return row, (password if supplied in (None, '') else None)


LIST_STATUSES = ('active', 'disabled', 'locked')
LIST_SORTS = ('name', 'recent', 'last_login', 'balance')
LIST_MAX = 200


def _search_filter(query, q):
    from sqlalchemy import or_
    q = (q or '').strip()[:80]
    if not q:
        return query
    pattern = '%' + q.lower().replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
    conditions = [CafeManagedAccount.username_key.like(pattern, escape='\\'),
                  func.lower(CafeManagedAccount.display_name).like(pattern, escape='\\'),
                  func.lower(func.coalesce(CafeManagedAccount.guardian_name, '')).like(pattern, escape='\\'),
                  func.coalesce(CafeManagedAccount.guardian_phone, '').like(pattern, escape='\\')]
    if q.isdigit() and len(q) <= 10:
        conditions.append(CafeManagedAccount.user_id == int(q))
    return query.filter(or_(*conditions))


def _status_filter(query, status, now):
    locked = (CafeManagedAccount.locked_until.isnot(None)) & (CafeManagedAccount.locked_until > now)
    if status == 'locked':
        return query.filter(locked)
    if status in ('active', 'disabled'):
        return query.filter(CafeManagedAccount.status == status)
    return query


def list_page(vendor_id, q=None, status=None, sort=None, limit=50, offset=0):
    """Every kid account at one cafe, for the staff list: filtered, sorted and paged,
    with per-status counts and the total wallet balance held across all of them."""
    from app.models.cafe_wallet import CafeWallet
    if status not in (None, '', 'all') and status not in LIST_STATUSES:
        raise ManagedError('Status must be active, disabled or locked')
    if sort not in (None, '') and sort not in LIST_SORTS:
        raise ManagedError('Sort must be name, recent, last_login or balance')
    limit = max(1, min(int(limit or 50), LIST_MAX))
    offset = max(0, int(offset or 0))
    now = datetime.utcnow()
    joined = (CafeWallet.vendor_id == CafeManagedAccount.vendor_id) & (CafeWallet.user_id == CafeManagedAccount.user_id)
    base = db.session.query(CafeManagedAccount, CafeWallet).outerjoin(CafeWallet, joined).filter(
        CafeManagedAccount.vendor_id == vendor_id)
    query = _status_filter(_search_filter(base, q), status, now)
    total = query.count()
    order = {
        'recent': [CafeManagedAccount.created_at.desc()],
        'last_login': [CafeManagedAccount.last_login_at.desc().nullslast()],
        'balance': [func.coalesce(CafeWallet.balance - CafeWallet.reserved, 0).desc()],
    }.get(sort or 'name', [])
    order += [func.lower(CafeManagedAccount.display_name), CafeManagedAccount.user_id]
    rows = query.order_by(*order).offset(offset).limit(limit).all()
    locked = func.sum(db.case(((CafeManagedAccount.locked_until.isnot(None)) & (CafeManagedAccount.locked_until > now), 1), else_=0))
    counts = db.session.query(
        func.count(CafeManagedAccount.user_id),
        func.sum(db.case((CafeManagedAccount.status == 'active', 1), else_=0)),
        func.sum(db.case((CafeManagedAccount.status == 'disabled', 1), else_=0)),
        locked,
        func.coalesce(func.sum(CafeWallet.balance - CafeWallet.reserved), 0),
    ).outerjoin(CafeWallet, joined).filter(CafeManagedAccount.vendor_id == vendor_id).one()
    from app.services.kid_credit import dues_by_user, KidSessionCreditLink
    dues = dues_by_user(vendor_id, [account.user_id for account, _ in rows])
    open_links = KidSessionCreditLink.query.filter_by(vendor_id=vendor_id, status='open').all()
    return dict(
        items=[staff_view(account, wallet, dues.get(account.user_id, 0)) for account, wallet in rows],
        total=total, limit=limit, offset=offset,
        total_credit_due=sum(link.open_paise for link in open_links),
        counts=dict(all=int(counts[0] or 0), active=int(counts[1] or 0), disabled=int(counts[2] or 0),
                    locked=int(counts[3] or 0)),
        total_balance=int(counts[4] or 0))


def list_accounts(vendor_id, q=None, limit=50):
    return list_page(vendor_id, q=q, limit=limit)['items']


def delete_account(vendor_id, user_id, actor):
    """Remove a kid's PC login for good. Only allowed once their wallet here is empty, so no
    money is stranded. The underlying gamer record and its wallet history are kept for the books."""
    from app.models.cafe_wallet import CafeWallet
    row = get_account(vendor_id, user_id, lock=True)
    wallet = CafeWallet.query.filter_by(vendor_id=vendor_id, user_id=user_id)
    if db.engine.dialect.name == 'postgresql':
        wallet = wallet.with_for_update()
    wallet = wallet.first()
    if wallet and wallet.reserved > 0:
        raise ManagedError('This player has a PC session holding money. End it before deleting.', 409,
                           'session_active', reserved=wallet.reserved)
    if wallet and wallet.balance > 0:
        raise ManagedError('This player still has money in their wallet. Refund or use it before deleting.',
                           409, 'balance_remaining', balance=wallet.balance)
    try:
        from app.services.session_extensions import ready, debt
        due = debt(vendor_id, user_id) if ready() else 0
    except Exception:  # extensions are optional; never block a delete on their absence
        due = 0
    if due > 0:
        raise ManagedError('This player owes the cafe money. Collect it before deleting.', 409,
                           'credit_due', credit_due=due)
    username = row.username
    db.session.delete(row)
    audit(vendor_id, actor, 'managed_account.deleted', {'user_id': user_id, 'username': username})
    return dict(user_id=user_id, username=username)


def _iso(value):
    return value.replace(tzinfo=timezone.utc).isoformat().replace('+00:00', 'Z') if value else None


def staff_view(row, wallet=None, credit_due=None):
    now = datetime.utcnow()
    return dict(
        user_id=row.user_id, vendor_id=row.vendor_id, username=row.username, display_name=row.display_name,
        is_minor=row.is_minor, guardian_name=row.guardian_name, guardian_phone=row.guardian_phone,
        notes=row.notes, status=row.status, must_change_password=row.must_change_password,
        locked=bool(row.locked_until and row.locked_until > now), locked_until=_iso(row.locked_until),
        password_changed_at=_iso(row.password_changed_at), last_login_at=_iso(row.last_login_at),
        created_by=row.created_by_name, created_at=_iso(row.created_at),
        balance=wallet.balance if wallet else 0, reserved=wallet.reserved if wallet else 0,
        available_balance=(wallet.balance - wallet.reserved) if wallet else 0,
        # Paise still owed for kid PC sessions ended without payment (on Gamer credit too).
        credit_due=int(credit_due or 0) if credit_due is not None else None)


# ----------------------------------------------------------------- kiosk side

def _advisory(key):
    if db.engine.dialect.name == 'postgresql':
        db.session.execute(text('SELECT pg_advisory_xact_lock(hashtext(:k))'), {'k': key})


def _recent_failures(**filters):
    since = datetime.utcnow() - timedelta(minutes=WINDOW_MINUTES)
    return CafeManagedLoginAttempt.query.filter_by(success=False, **filters).filter(
        CafeManagedLoginAttempt.created_at > since).count()


def _record(link, username_key, user_id, success):
    db.session.add(CafeManagedLoginAttempt(vendor_id=link.vendor_id, link_id=link.id,
        username_key=username_key[:64], user_id=user_id, success=success, created_at=datetime.utcnow()))


def _fail(link, username_key, row):
    """Persist the failure (commit) then return the error to raise."""
    _record(link, username_key, row.user_id if row else None, False)
    if row:
        row.failed_attempts += 1
        if row.failed_attempts >= ACCOUNT_LOCK_FAILURES:
            row.locked_until = datetime.utcnow() + timedelta(minutes=ACCOUNT_LOCK_MINUTES)
            row.failed_attempts = 0
            audit(link.vendor_id, {'id': f'pc-link-{link.id}', 'name': 'Kiosk PC'}, 'managed_account.locked',
                  {'user_id': row.user_id, 'username': row.username, 'console_id': link.console_id,
                   'minutes': ACCOUNT_LOCK_MINUTES})
    db.session.commit()
    if row and row.locked_until and row.locked_until > datetime.utcnow():
        return _locked(row)
    return ManagedError('Wrong username or password', 401, 'invalid_credentials')


def _locked(row):
    seconds = max(1, int((row.locked_until - datetime.utcnow()).total_seconds()))
    return ManagedError('Too many wrong passwords. Ask the cafe desk or try again later.', 423,
                        'account_locked', retry_after=seconds)


def _guard(link, username_key):
    """Rate limits and account lookup shared by login and password change."""
    _advisory(f'cafe-managed:{link.vendor_id}:{username_key}')
    if _recent_failures(link_id=link.id) >= PC_WINDOW_FAILURES:
        db.session.rollback()
        raise ManagedError('Too many sign-in attempts on this PC. Try again in a few minutes.', 429,
                           'too_many_attempts', retry_after=WINDOW_MINUTES * 60)
    row = CafeManagedAccount.query.filter_by(vendor_id=link.vendor_id, username_key=username_key
                                             ).populate_existing().with_for_update().first()
    if not row and _recent_failures(vendor_id=link.vendor_id, username_key=username_key) >= USERNAME_WINDOW_FAILURES:
        db.session.rollback()
        raise ManagedError('Too many sign-in attempts. Try again in a few minutes.', 429,
                           'too_many_attempts', retry_after=WINDOW_MINUTES * 60)
    if row and row.locked_until and row.locked_until > datetime.utcnow():
        db.session.rollback()
        raise _locked(row)
    return row


def _check(link, username_key, row, password):
    ok = check_password_hash(row.password_hash if row else _dummy_hash(), password if isinstance(password, str) else '')
    if not ok or not row:
        raise _fail(link, username_key, row)
    if row.status != 'active':
        db.session.rollback()
        raise ManagedError('This account is disabled. Ask the cafe desk.', 403, 'account_disabled')


def _stamp(value):
    return int(value.replace(tzinfo=timezone.utc).timestamp() * 1000)


def gamer_token(row, link):
    now = datetime.now(timezone.utc)
    return jwt.encode({'sub': str(row.user_id), 'scope': 'cafe_gamer', 'aud': 'cafe-checkout',
                       'iat': now, 'exp': now + timedelta(seconds=GAMER_TOKEN_SECONDS),
                       'managed': True, 'vendor_id': link.vendor_id, 'link_id': link.id},
                      current_app.config['JWT_SECRET_KEY'], algorithm='HS256')


def change_token(row, link):
    now = datetime.now(timezone.utc)
    return jwt.encode({'sub': str(row.user_id), 'scope': 'cafe_managed_password', 'aud': 'cafe-managed',
                       'iat': now, 'exp': now + timedelta(seconds=CHANGE_TOKEN_SECONDS),
                       'link_id': link.id, 'pwv': _stamp(row.password_changed_at)},
                      current_app.config['JWT_SECRET_KEY'], algorithm='HS256')


def account_view(row):
    return dict(user_id=row.user_id, username=row.username, display_name=row.display_name, is_minor=row.is_minor)


def signed_in(row, link, checkout_details, signer):
    row.failed_attempts, row.locked_until, row.last_login_at = 0, None, datetime.utcnow()
    _record(link, row.username_key, row.user_id, True)
    db.session.commit()
    return dict(status='ok', token=gamer_token(row, link), token_type='Bearer', expires_in=GAMER_TOKEN_SECONDS,
                account=account_view(row), qr=signer().dumps({'link_id': link.id}),
                checkout=checkout_details(link, row.user_id, include_bookings=True))


def kiosk_login(link, body, checkout_details, signer):
    body = body if isinstance(body, dict) else {}
    raw = body.get('username')
    username_key = raw.strip().lower()[:64] if isinstance(raw, str) else ''
    if not username_key or not isinstance(body.get('password'), str) or not body['password']:
        raise ManagedError('Enter your username and password', 400, 'invalid_request')
    if len(body['password']) > 256:
        raise ManagedError('Wrong username or password', 401, 'invalid_credentials')
    row = _guard(link, username_key)
    _check(link, username_key, row, body['password'])
    if row.must_change_password:
        row.failed_attempts, row.locked_until = 0, None
        _record(link, username_key, row.user_id, True)
        db.session.commit()
        return dict(status='password_change_required', change_token=change_token(row, link),
                    expires_in=CHANGE_TOKEN_SECONDS, account=account_view(row))
    return signed_in(row, link, checkout_details, signer)


def kiosk_change_password(link, body, checkout_details, signer):
    body = body if isinstance(body, dict) else {}
    new_password = validate_password(body.get('new_password'), 'new_password')
    token = body.get('change_token')
    if token:
        try:
            claims = jwt.decode(token, current_app.config['JWT_SECRET_KEY'], algorithms=['HS256'],
                                audience='cafe-managed', options={'require': ['exp', 'iat', 'sub']})
            if claims.get('scope') != 'cafe_managed_password' or claims.get('link_id') != link.id:
                raise ValueError()
            user_id = int(claims['sub'])
        except (jwt.InvalidTokenError, ValueError, TypeError):
            raise ManagedError('Sign in again to change your password', 401, 'change_token_invalid')
        _advisory(f'cafe-managed-user:{user_id}')
        row = CafeManagedAccount.query.filter_by(vendor_id=link.vendor_id, user_id=user_id
                                                 ).populate_existing().with_for_update().first()
        if not row or claims.get('pwv') != _stamp(row.password_changed_at):
            raise ManagedError('Sign in again to change your password', 401, 'change_token_invalid')
        if row.status != 'active':
            raise ManagedError('This account is disabled. Ask the cafe desk.', 403, 'account_disabled')
        if check_password_hash(row.password_hash, new_password):
            raise ManagedError('Choose a password different from the current one', 400, 'password_reused')
    else:
        raw = body.get('username')
        username_key = raw.strip().lower()[:64] if isinstance(raw, str) else ''
        current = body.get('current_password')
        if not username_key or not isinstance(current, str) or not current:
            raise ManagedError('Enter your username and current password', 400, 'invalid_request')
        row = _guard(link, username_key)
        _check(link, username_key, row, current[:256])
        if current == new_password:
            db.session.rollback()
            raise ManagedError('Choose a password different from the current one', 400, 'password_reused')
    row.password_hash = generate_password_hash(new_password)
    row.must_change_password = False
    row.password_changed_at = row.updated_at = datetime.utcnow()
    audit(link.vendor_id, {'id': f'gamer-{row.user_id}', 'name': f'{row.display_name} (kiosk)'},
          'managed_account.password_changed', {'user_id': row.user_id, 'username': row.username,
                                               'console_id': link.console_id})
    return signed_in(row, link, checkout_details, signer)
