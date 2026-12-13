"""Cafe-managed accounts: staff create/reset, kiosk password sign-in, wallet checkout.

Uses the cafe wallet integration fixture. Set CAFE_TEST_DATABASE_URL to a
disposable PostgreSQL DB for the full checkout path.
"""
import importlib.util
import sys
from datetime import datetime, timedelta

import jwt
import pytest

from test_cafe_wallet import env, fund, staff_token, auth, ROOT  # noqa: F401  (fixture)


@pytest.fixture
def m(env, monkeypatch):
    def load(name, path):
        spec = importlib.util.spec_from_file_location(name, ROOT / path)
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        return module
    # The wallet fixture already maps the model (kid credit needs it); reuse it.
    models = sys.modules.get('app.models.cafe_managed_account') or load('app.models.cafe_managed_account', 'app/models/cafe_managed_account.py')
    service = load('app.services.cafe_managed_accounts', 'app/services/cafe_managed_accounts.py')
    controller = load('app.controllers.cafe_managed_accounts_controller',
                      'app/controllers/cafe_managed_accounts_controller.py')
    env.app.register_blueprint(controller.bp_managed)
    with env.app.app_context():
        models.CafeManagedAccount.__table__.create(env.db.engine, checkfirst=True)
        models.CafeManagedLoginAttempt.__table__.create(env.db.engine, checkfirst=True)
        if env.pg:  # the shared fixture inserts users 1 and 2 with explicit ids
            from sqlalchemy import text
            env.db.session.execute(text("SELECT setval(pg_get_serial_sequence('users','id'), 100)"))
            env.db.session.commit()
    env.managed, env.managed_models = service, models
    return env


def create(client, headers, **body):
    payload = dict(display_name='Aarav Kid', username='Aarav_07', password='rocket42',
                   guardian_name='Priya', guardian_phone='+91 98123 45678')
    payload.update(body)
    return client.post('/api/cafe/1/managed-accounts', headers=headers, json=payload)


def login(client, username='aarav_07', password='rocket42', pc='agent-secret'):
    return client.post('/api/cafe/agent/managed/login', headers=auth(pc),
                       json={'username': username, 'password': password})


def test_staff_creates_account_and_kiosk_login_returns_checkout_token(m):
    e = m; client = e.app.test_client(); headers = auth(staff_token(e))
    res = create(client, headers)
    assert res.status_code == 201, res.json
    account = res.json['account']
    assert account['username'] == 'Aarav_07' and account['is_minor'] is True
    assert res.json['temporary_password'] is None
    assert 'password_hash' not in account
    uid = account['user_id']
    with e.app.app_context():
        from sqlalchemy import text
        email = e.db.session.execute(text('SELECT email FROM contact_info WHERE parent_id=:u'), {'u': uid}).scalar()
        assert email.endswith('@managed.hashforgamers.invalid')
        row = e.db.session.get(e.managed_models.CafeManagedAccount, uid)
        assert row.password_hash != 'rocket42' and row.password_hash.startswith(('scrypt:', 'pbkdf2:'))
    # Duplicate username in the same cafe is rejected, case-insensitively.
    dup = create(client, headers, username='AARAV_07')
    assert dup.status_code == 409 and dup.json['code'] == 'username_taken'
    # Kiosk sign-in: username is case-insensitive, password is not.
    ok = login(client, username='AARAV_07')
    assert ok.status_code == 200, ok.json
    body = ok.json
    assert body['status'] == 'ok' and body['token_type'] == 'Bearer' and body['qr']
    assert body['account']['user_id'] == uid
    assert body['checkout']['console_id'] == 1 and body['checkout']['available_balance'] == 0
    claims = jwt.decode(body['token'], e.app.config['JWT_SECRET_KEY'], algorithms=['HS256'], audience='cafe-checkout')
    assert claims['scope'] == 'cafe_gamer' and claims['link_id'] == 1 and claims['managed'] is True
    # Token works on the existing gamer checkout endpoint for this PC.
    assert client.get('/api/cafe/checkout?qr=' + body['qr'], headers=auth(body['token'])).status_code == 200
    # ...but not on another PC's QR.
    other_qr = client.post('/api/cafe/agent/qr', headers=auth('agent-other')).json['token']
    assert client.get('/api/cafe/checkout?qr=' + other_qr, headers=auth(body['token'])).status_code == 403


def test_wrong_password_locks_account_and_staff_reset_unlocks(m):
    e = m; client = e.app.test_client(); headers = auth(staff_token(e))
    uid = create(client, headers).json['account']['user_id']
    for _ in range(4):
        bad = login(client, password='wrong-pass')
        assert bad.status_code == 401 and bad.json['code'] == 'invalid_credentials'
    locked = login(client, password='wrong-pass')
    assert locked.status_code == 423 and locked.json['code'] == 'account_locked' and locked.json['retry_after'] > 0
    # Even the right password is refused while locked.
    assert login(client).status_code == 423
    listed = client.get('/api/cafe/1/managed-accounts?q=aarav', headers=headers).json['items']
    assert listed[0]['locked'] is True
    reset = client.post(f'/api/cafe/1/managed-accounts/{uid}/password', headers=headers, json={})
    assert reset.status_code == 200
    temp = reset.json['temporary_password']
    assert temp and len(temp) == 8 and reset.json['account']['locked'] is False
    assert login(client).status_code == 401  # old password no longer works
    assert login(client, password=temp).json['status'] == 'ok'
    with e.app.app_context():
        actions = [r.action for r in e.m.CafeAudit.query.order_by(e.m.CafeAudit.id).all()]
        assert 'managed_account.locked' in actions and 'managed_account.password_reset' in actions
        details = [r.details for r in e.m.CafeAudit.query.all()]
        assert temp not in str(details) and 'rocket42' not in str(details)


def test_unknown_usernames_are_rate_limited_and_pc_auth_required(m):
    e = m; client = e.app.test_client()
    assert client.post('/api/cafe/agent/managed/login', json={'username': 'x', 'password': 'y'}).status_code == 401
    assert login(client, pc='not-a-pc').json['code'] == 'pc_auth_failed'
    for _ in range(5):
        assert login(client, username='ghost', password='nothing1').status_code == 401
    limited = login(client, username='ghost', password='nothing1')
    assert limited.status_code == 429 and limited.json['code'] == 'too_many_attempts'


def test_password_change_required_flow_and_self_change(m):
    e = m; client = e.app.test_client(); headers = auth(staff_token(e))
    uid = create(client, headers).json['account']['user_id']
    client.post(f'/api/cafe/1/managed-accounts/{uid}/password', headers=headers,
                json={'new_password': 'desk-temp1', 'require_password_change': True})
    first = login(client, password='desk-temp1')
    assert first.status_code == 200 and first.json['status'] == 'password_change_required'
    assert 'token' not in first.json
    change = first.json['change_token']
    # The change token is bound to the PC that signed in.
    assert client.post('/api/cafe/agent/managed/password', headers=auth('agent-other'),
                       json={'change_token': change, 'new_password': 'mynewpass'}).status_code == 401
    weak = client.post('/api/cafe/agent/managed/password', headers=auth('agent-secret'),
                       json={'change_token': change, 'new_password': 'aaaaaa'})
    assert weak.status_code == 400 and weak.json['code'] == 'weak_password'
    done = client.post('/api/cafe/agent/managed/password', headers=auth('agent-secret'),
                       json={'change_token': change, 'new_password': 'mynewpass'})
    assert done.status_code == 200 and done.json['status'] == 'ok' and done.json['token']
    # A change token cannot be replayed once the password changed.
    assert client.post('/api/cafe/agent/managed/password', headers=auth('agent-secret'),
                       json={'change_token': change, 'new_password': 'another1'}).status_code == 401
    # Voluntary change with the current password.
    again = client.post('/api/cafe/agent/managed/password', headers=auth('agent-secret'),
                        json={'username': 'aarav_07', 'current_password': 'mynewpass', 'new_password': 'pizza-time'})
    assert again.status_code == 200 and again.json['status'] == 'ok'
    assert login(client, password='pizza-time').json['status'] == 'ok'
    wrong = client.post('/api/cafe/agent/managed/password', headers=auth('agent-secret'),
                        json={'username': 'aarav_07', 'current_password': 'nope-nope', 'new_password': 'x1y2z3w4'})
    assert wrong.status_code == 401


def test_disabled_account_and_other_cafe_cannot_sign_in(m):
    e = m; client = e.app.test_client(); headers = auth(staff_token(e))
    uid = create(client, headers).json['account']['user_id']
    assert client.get('/api/cafe/2/managed-accounts', headers=headers).status_code == 403
    patched = client.patch(f'/api/cafe/1/managed-accounts/{uid}', headers=headers, json={'status': 'disabled'})
    assert patched.status_code == 200 and patched.json['account']['status'] == 'disabled'
    disabled = login(client)
    assert disabled.status_code == 403 and disabled.json['code'] == 'account_disabled'
    client.patch(f'/api/cafe/1/managed-accounts/{uid}', headers=headers, json={'status': 'active'})
    with e.app.app_context():
        e.db.session.add(e.Link(id=3, vendor_id=2, console_id=2, status='active', session_token='agent-cafe2'))
        e.db.session.commit()
    assert login(client, pc='agent-cafe2').status_code == 401


def test_generated_password_and_validation(m):
    e = m; client = e.app.test_client(); headers = auth(staff_token(e))
    res = create(client, headers, username='kid.two', password=None)
    assert res.status_code == 201 and len(res.json['temporary_password']) == 8
    assert create(client, headers, username='ab').json['code'] == 'invalid_username'
    assert create(client, headers, username='kid three').json['code'] == 'invalid_username'
    assert create(client, headers, username='kid3', password='12345').json['code'] == 'weak_password'
    assert create(client, headers, username='kid4', guardian_phone='call me').status_code == 400
    too_long = create(client, headers, username='kid5', guardian_phone='98547586558998555')
    assert too_long.status_code == 400 and '10-digit Indian mobile' in too_long.json['error']
    assert create(client, headers, username='kid6', display_name='12345').status_code == 400
    assert create(client, headers, username='kid7', guardian_name='!!!!').status_code == 400
    ok = create(client, headers, username='kid8', guardian_phone='098123 45678').json['account']
    assert ok['guardian_phone'] == '9812345678'


def test_managed_kid_pays_from_cafe_wallet_at_pc(m):
    e = m
    if not e.pg:
        pytest.skip('Checkout needs PostgreSQL console guards')
    client = e.app.test_client(); headers = auth(staff_token(e))
    uid = create(client, headers).json['account']['user_id']
    with e.app.app_context():
        fund(e, user=uid, amount=20000)
    body = login(client).json
    assert body['checkout']['available_balance'] == 20000
    res = client.post('/api/cafe/checkout', headers=auth(body['token']), json={
        'qr': body['qr'], 'minutes': 60, 'payment_method': 'cafe_wallet', 'expected_amount': 10000,
        'idempotency_key': 'kid-checkout-01'})
    assert res.status_code == 202, res.json
    session = res.json
    with e.app.app_context():
        row = e.db.session.get(e.m.CafePlaySession, session['id'])
        assert row.user_id == uid and row.link_id == 1
        token = row.command_token
    ack = client.post('/api/cafe/agent/ack', headers=auth('agent-secret'),
                      json={'session_id': session['id'], 'command_token': token, 'success': True})
    assert ack.json['state'] == 'active'
    with e.app.app_context():
        assert e.db.session.get(e.m.CafeWallet, (1, uid)).balance == 10000


def test_staff_list_filters_counts_and_paging(m):
    e = m; client = e.app.test_client(); headers = auth(staff_token(e))
    a = create(client, headers, display_name='Aarav Kid', username='aarav_07').json['account']['user_id']
    b = create(client, headers, display_name='Bela Kid', username='bela', guardian_name=None).json['account']['user_id']
    create(client, headers, display_name='Chirag Kid', username='chirag')
    client.patch(f'/api/cafe/1/managed-accounts/{b}', headers=headers, json={'status': 'disabled'})
    with e.app.app_context():
        fund(e, user=a, amount=15000)
    res = client.get('/api/cafe/1/managed-accounts', headers=headers)
    assert res.status_code == 200, res.json
    body = res.json
    assert body['total'] == 3 and [i['display_name'] for i in body['items']] == ['Aarav Kid', 'Bela Kid', 'Chirag Kid']
    assert body['counts'] == {'all': 3, 'active': 2, 'disabled': 1, 'locked': 0}
    assert body['total_balance'] == 15000
    disabled = client.get('/api/cafe/1/managed-accounts?status=disabled', headers=headers).json
    assert disabled['total'] == 1 and disabled['items'][0]['user_id'] == b
    by_balance = client.get('/api/cafe/1/managed-accounts?sort=balance', headers=headers).json['items']
    assert by_balance[0]['user_id'] == a and by_balance[0]['available_balance'] == 15000
    page = client.get('/api/cafe/1/managed-accounts?limit=2&offset=2', headers=headers).json
    assert page['total'] == 3 and len(page['items']) == 1 and page['items'][0]['display_name'] == 'Chirag Kid'
    # Search keeps the old shape the desk search relies on.
    assert [i['user_id'] for i in client.get('/api/cafe/1/managed-accounts?q=bela', headers=headers).json['items']] == [b]
    assert client.get('/api/cafe/1/managed-accounts?status=gone', headers=headers).status_code == 400
    assert client.get('/api/cafe/1/managed-accounts?limit=abc', headers=headers).status_code == 400


def test_delete_needs_empty_wallet_and_frees_username(m):
    e = m; client = e.app.test_client(); headers = auth(staff_token(e))
    uid = create(client, headers).json['account']['user_id']
    with e.app.app_context():
        fund(e, user=uid, amount=5000)
    blocked = client.delete(f'/api/cafe/1/managed-accounts/{uid}', headers=headers)
    assert blocked.status_code == 409 and blocked.json['code'] == 'balance_remaining' and blocked.json['balance'] == 5000
    with e.app.app_context():
        e.db.session.get(e.m.CafeWallet, (1, uid)).balance = 0
        e.db.session.commit()
    done = client.delete(f'/api/cafe/1/managed-accounts/{uid}', headers=headers)
    assert done.status_code == 200 and done.json['deleted'] is True
    assert client.get(f'/api/cafe/1/managed-accounts/{uid}', headers=headers).status_code == 404
    assert login(client).status_code == 401
    assert client.delete(f'/api/cafe/2/managed-accounts/{uid}', headers=headers).status_code == 403
    # The username can be given to a new kid; history of the old gamer row is untouched.
    again = create(client, headers)
    assert again.status_code == 201 and again.json['account']['user_id'] != uid
    with e.app.app_context():
        actions = [r.action for r in e.m.CafeAudit.query.all()]
        assert 'managed_account.deleted' in actions
