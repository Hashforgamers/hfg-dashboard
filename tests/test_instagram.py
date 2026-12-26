"""Instagram for cafes against real PostgreSQL, with Meta faked at the HTTP layer.

Set CAFE_TEST_DATABASE_URL to a disposable PostgreSQL database.
"""
import importlib.util
import io
import os
import sys
import time
import types
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from cryptography.fernet import Fernet
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
SECRET = 'test-jwt-secret-' * 5

pytestmark = pytest.mark.skipif(not os.getenv('CAFE_TEST_DATABASE_URL', '').startswith('postgresql'),
                                reason='Instagram tables need PostgreSQL (set CAFE_TEST_DATABASE_URL)')


class FakeResponse:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


class FakeMeta:
    """Just enough of graph.instagram.com for these flows. Records every call."""

    def __init__(self):
        self.calls = []
        self.container_status = {}
        self.fail = {}

    def __call__(self, method, url, timeout=None, params=None, data=None, json=None, headers=None):
        parsed = urlparse(url)
        path = parsed.path
        self.calls.append((method, path, params or {}, data or {}, json or {}, (headers or {}).get('Authorization')))
        for key, payload in self.fail.items():
            if key in path:
                return FakeResponse(400, payload)
        if url.startswith('https://api.instagram.com/oauth/access_token'):
            assert data['code'] == 'good-code'
            return FakeResponse(200, {'data': [{'access_token': 'short-token', 'user_id': '1789',
                                                'permissions': 'instagram_business_basic,instagram_business_manage_comments'}]})
        if path == '/access_token':
            return FakeResponse(200, {'access_token': 'long-token', 'token_type': 'bearer', 'expires_in': 5183944})
        if path == '/refresh_access_token':
            return FakeResponse(200, {'access_token': 'renewed-token', 'token_type': 'bearer', 'expires_in': 5183944})
        path = path.split('/', 2)[2]  # drop version
        if path == 'me' and method == 'GET':
            return FakeResponse(200, {'user_id': '1789', 'username': 'hash_cafe', 'followers_count': 1520,
                                      'follows_count': 80, 'media_count': 42, 'name': 'Hash Cafe'})
        if path == 'me/media' and method == 'GET':
            return FakeResponse(200, {'data': [
                {'id': '901', 'caption': 'Weekend tourney', 'comments_count': 2, 'media_type': 'IMAGE', 'timestamp': '2026-12-10T10:00:00+0000'},
                {'id': '902', 'caption': 'No comments', 'comments_count': 0, 'media_type': 'IMAGE'}],
                'paging': {'cursors': {'after': 'CUR'}, 'next': 'https://next'}})
        if path == '901/comments':
            return FakeResponse(200, {'data': [
                {'id': '5001', 'text': 'What time?', 'username': 'gamer1', 'timestamp': '2026-12-11T10:00:00+0000',
                 'replies': {'data': [{'id': '5003', 'text': '6pm!', 'username': 'hash_cafe', 'timestamp': '2026-12-11T11:00:00+0000'}]}},
                {'id': '5002', 'text': 'Price?', 'username': 'gamer2', 'timestamp': '2026-12-11T12:00:00+0000'}]})
        if path.endswith('/replies') and method == 'POST':
            return FakeResponse(200, {'id': '5010'})
        if path == '5002' and method in ('POST', 'DELETE'):
            return FakeResponse(200, {'success': True})
        if path == '1789/stories':
            return FakeResponse(200, {'data': []})
        if path in ('901/insights', '902/insights'):
            return FakeResponse(200, {'data': [{'name': 'reach', 'values': [{'value': 100}]}]})
        if path == '1789/insights':
            metric = params['metric']
            if metric == 'follower_demographics':
                return FakeResponse(200, {'data': [{'name': metric, 'total_value': {'breakdowns': [{'dimension_keys': [params['breakdown']], 'results': [
                    {'dimension_values': ['Pune, Maharashtra'], 'value': 300}, {'dimension_values': ['Mumbai, Maharashtra'], 'value': 500}]}]}}]})
            if metric == 'follows_and_unfollows':
                return FakeResponse(400, {'error': {'message': 'Not enough followers', 'code': 100}})
            if params.get('metric_type') == 'time_series':
                return FakeResponse(200, {'data': [{'name': 'reach', 'values': [{'value': 10, 'end_time': '2026-12-10T08:00:00+0000'}]}]})
            return FakeResponse(200, {'data': [{'name': m, 'total_value': {'value': 7}} for m in metric.split(',')]})
        if path == '1789/media' and method == 'POST':
            return FakeResponse(200, {'id': f'C{len(self.calls)}'})
        if path.startswith('C') and method == 'GET':
            return FakeResponse(200, {'status_code': self.container_status.get(path, 'FINISHED')})
        if path == '1789/media_publish':
            return FakeResponse(200, {'id': '9999'})
        if path == '9999':
            return FakeResponse(200, {'permalink': 'https://www.instagram.com/p/abc/'})
        if path == 'me/conversations':
            return FakeResponse(200, {'data': [{'id': 'aWdfZA', 'updated_time': '2026-12-12T07:00:00+0000',
                                                'participants': {'data': [{'username': 'hash_cafe', 'id': '1789'}, {'username': 'gamer1', 'id': '4455'}]},
                                                'messages': {'data': [{'id': 'm1', 'message': 'Hi', 'from': {'id': '4455'}, 'created_time': '2026-12-12T07:00:00+0000'}]}}]})
        if path == 'aWdfZA':
            when = (datetime.now(timezone.utc) - timedelta(hours=self.hours_since)).strftime('%Y-%m-%dT%H:%M:%S+0000')
            return FakeResponse(200, {'participants': {'data': [{'username': 'hash_cafe', 'id': '1789'}, {'username': 'gamer1', 'id': '4455'}]},
                                      'messages': {'data': [{'id': 'm2', 'message': 'Thanks', 'from': {'id': '1789'}, 'created_time': when},
                                                            {'id': 'm1', 'message': 'Hi', 'from': {'id': '4455'}, 'created_time': when}]}})
        if path == 'me/messages':
            return FakeResponse(200, {'recipient_id': json['recipient']['id'], 'message_id': 'mid.1'})
        raise AssertionError(f'Unexpected Meta call {method} {url}')


@pytest.fixture
def env(monkeypatch):
    url = os.environ['CAFE_TEST_DATABASE_URL']
    schema = 'ig_test_' + uuid.uuid4().hex
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI=url, JWT_SECRET_KEY=SECRET, TESTING=True,
                      SQLALCHEMY_ENGINE_OPTIONS={'connect_args': {'options': f'-csearch_path={schema}'}},
                      CLOUDINARY_CLOUD_NAME='c', CLOUDINARY_API_KEY='k', CLOUDINARY_API_SECRET='s')
    db = SQLAlchemy(app)
    for name in ['app', 'app.services', 'app.controllers', 'app.extension']:
        module = types.ModuleType(name)
        module.__path__ = []
        monkeypatch.setitem(sys.modules, name, module)
    # staff() below makes up a staff member; live access is covered in test_live_staff_access.py.
    rbac = types.ModuleType('app.services.rbac_service')
    rbac.claims_permissions = lambda claims, vendor_id: claims['staff']['permissions']
    monkeypatch.setitem(sys.modules, rbac.__name__, rbac)
    ext = types.ModuleType('app.extension.extensions')
    ext.db = db
    monkeypatch.setitem(sys.modules, ext.__name__, ext)

    def load(name, path):
        spec = importlib.util.spec_from_file_location(name, ROOT / path)
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        setattr(sys.modules[name.rsplit('.', 1)[0]], name.rsplit('.', 1)[1], module)
        return module

    load('app.services.kiosk_security', 'app/services/kiosk_security.py')
    load('app.services.demo_mode', 'app/services/demo_mode.py')
    service = load('app.services.instagram_service', 'app/services/instagram_service.py')
    # Growth reads the cafe's habits from owner analytics; most tests here have none.
    analytics = types.ModuleType('app.services.owner_analytics')
    analytics.analytics = lambda vendor_id, days: {}
    analytics._inr = lambda value: f'₹{int(value):,}'
    monkeypatch.setitem(sys.modules, analytics.__name__, analytics)
    sys.modules['app.services'].owner_analytics = analytics
    growth = load('app.services.instagram_growth', 'app/services/instagram_growth.py')
    controller = load('app.controllers.instagram_controller', 'app/controllers/instagram_controller.py')
    controller.register_instagram(app)
    meta = FakeMeta()
    meta.hours_since = 1
    monkeypatch.setattr(service.requests, 'request', meta)
    uploads = []

    def fake_upload(vendor_id, storage, video):
        uploads.append((vendor_id, storage.filename, video))
        return f'https://res.cloudinary.com/c/{len(uploads)}.{"mp4" if video else "jpg"}'
    monkeypatch.setattr(service, '_upload', fake_upload)
    monkeypatch.setattr(service.time, 'sleep', lambda s: None)
    monkeypatch.setenv('INSTAGRAM_APP_ID', '123')
    monkeypatch.setenv('INSTAGRAM_APP_SECRET', 'app-secret')
    monkeypatch.setenv('INSTAGRAM_REDIRECT_URI', 'https://dashboard.test/social')
    monkeypatch.setenv('INSTAGRAM_TOKEN_KEY', Fernet.generate_key().decode())
    with app.app_context():
        db.session.execute(text(f'CREATE SCHEMA {schema}'))
        db.session.execute(text('CREATE TABLE vendors(id integer primary key); INSERT INTO vendors VALUES (1),(2)'))
        db.session.execute(text((ROOT / 'sql/20261212_instagram.sql').read_text()))
        db.session.execute(text((ROOT / 'sql/20261214_instagram_post_steps.sql').read_text()))
        db.session.execute(text((ROOT / 'sql/20261229_instagram_link_taps.sql').read_text()))
        db.session.commit()
        yield SimpleNamespace(app=app, db=db, client=app.test_client(), meta=meta, service=service, uploads=uploads, growth=growth)
        db.session.rollback()
        db.session.execute(text(f'DROP SCHEMA {schema} CASCADE'))
        db.session.commit()
        db.session.remove()
        db.engine.dispose()


def owner(vendor_id=1):
    now = int(time.time())
    return {'Authorization': 'Bearer ' + jwt.encode({'sub': {'type': 'vendor', 'id': vendor_id}, 'iat': now, 'exp': now + 600}, SECRET, algorithm='HS256')}


def staff(vendor_id=1, permissions=('dashboard.view',)):
    now = int(time.time())
    return {'Authorization': 'Bearer ' + jwt.encode({'sub': 'staff-1', 'scope': 'vendor_access', 'type': 'access', 'vendor_id': vendor_id,
                                                     'staff': {'id': 7, 'name': 'Asha', 'permissions': list(permissions)},
                                                     'iat': now, 'exp': now + 600}, SECRET, algorithm='HS256')}


def connect(env, vendor_id=1):
    url = env.client.post(f'/api/vendors/{vendor_id}/instagram/connect-url', headers=owner(vendor_id)).get_json()['url']
    state = parse_qs(urlparse(url).query)['state'][0]
    return env.client.post(f'/api/vendors/{vendor_id}/instagram/connect', json={'code': 'good-code#_', 'state': state}, headers=owner(vendor_id))


def test_connect_stores_encrypted_long_lived_token(env):
    res = env.client.get('/api/vendors/1/instagram', headers=owner())
    assert res.get_json() == {'configured': True, 'connected': False}
    url = env.client.post('/api/vendors/1/instagram/connect-url', headers=owner()).get_json()['url']
    query = parse_qs(urlparse(url).query)
    assert query['client_id'] == ['123'] and query['redirect_uri'] == ['https://dashboard.test/social']
    assert set(query['scope'][0].split(',')) == set(env.service.SCOPES)
    res = connect(env)
    assert res.status_code == 200, res.get_json()
    body = res.get_json()
    assert body['connected'] and body['profile']['followers_count'] == 1520 and body['profile']['username'] == 'hash_cafe'
    stored = env.db.session.execute(text('SELECT token_encrypted, ig_user_id, token_expires_at FROM instagram_accounts WHERE vendor_id=1')).first()
    assert 'long-token' not in stored[0] and stored[1] == '1789'
    assert stored[2] > datetime.now(timezone.utc) + timedelta(days=59)
    assert 'long-token' not in res.get_data(as_text=True)
    # Every later call uses the cafe's long-lived token.
    assert env.meta.calls[-1][5] == 'Bearer long-token'


def test_state_is_bound_to_the_cafe(env):
    url = env.client.post('/api/vendors/1/instagram/connect-url', headers=owner(1)).get_json()['url']
    state = parse_qs(urlparse(url).query)['state'][0]
    res = env.client.post('/api/vendors/2/instagram/connect', json={'code': 'good-code', 'state': state}, headers=owner(2))
    assert res.status_code == 400 and res.get_json()['code'] == 'state_mismatch'
    res = env.client.post('/api/vendors/1/instagram/connect', json={'code': 'good-code', 'state': 'forged'}, headers=owner(1))
    assert res.get_json()['code'] == 'state_invalid'


def test_one_instagram_account_per_cafe(env):
    assert connect(env, 1).status_code == 200
    res = connect(env, 2)
    assert res.status_code == 409 and res.get_json()['code'] == 'in_use'


def test_permissions_and_tenancy(env):
    assert env.client.get('/api/vendors/1/instagram').status_code == 401
    assert env.client.get('/api/vendors/2/instagram', headers=owner(1)).status_code == 403
    res = env.client.get('/api/vendors/1/instagram', headers=staff(permissions=('dashboard.view',)))
    assert res.status_code == 403 and 'Settings access' in res.get_json()['error']
    assert env.client.get('/api/vendors/1/instagram', headers=staff(permissions=('account.manage',))).status_code == 200


def test_not_configured(env, monkeypatch):
    monkeypatch.delenv('INSTAGRAM_TOKEN_KEY')
    assert env.client.get('/api/vendors/1/instagram', headers=owner()).get_json()['configured'] is False
    res = env.client.post('/api/vendors/1/instagram/connect-url', headers=owner())
    assert res.status_code == 503 and res.get_json()['code'] == 'not_configured'


def test_comments_inbox_reply_hide_delete(env):
    connect(env)
    items = env.client.get('/api/vendors/1/instagram/comments', headers=owner()).get_json()['items']
    assert [c['id'] for c in items] == ['5002', '5001']
    assert items[1]['answered'] is True and items[0]['answered'] is False
    assert items[0]['media']['caption'] == 'Weekend tourney'
    assert not any(call[1].endswith('902/comments') for call in env.meta.calls)  # posts without comments are skipped
    res = env.client.post('/api/vendors/1/instagram/comments/5002/replies', json={'message': '₹100 an hour'}, headers=owner())
    assert res.status_code == 201 and env.meta.calls[-1][3] == {'message': '₹100 an hour'}
    assert env.client.post('/api/vendors/1/instagram/comments/5002/replies', json={'message': '  '}, headers=owner()).status_code == 400
    assert env.client.post('/api/vendors/1/instagram/comments/5002/hide', json={'hide': True}, headers=owner()).get_json()['hidden'] is True
    assert env.meta.calls[-1][3] == {'hide': 'true'}
    assert env.client.delete('/api/vendors/1/instagram/comments/5002', headers=owner()).get_json()['deleted'] is True
    assert env.client.delete('/api/vendors/1/instagram/comments/..%2Fme', headers=owner()).status_code == 404


def test_insights_degrade_when_meta_has_no_data(env):
    connect(env)
    body = env.client.get('/api/vendors/1/instagram/insights?days=30', headers=owner()).get_json()
    assert body['days'] == 28 and body['totals']['reach'] == 7
    assert body['follows'] is None  # fewer than 100 followers: Meta refuses, the page still loads
    assert body['audience']['city'][0] == {'label': 'Mumbai, Maharashtra', 'value': 500}
    assert body['reach_daily'] == [{'date': '2026-12-10', 'value': 10}]


def post(env, kind='image', files=None, client_id=None, caption='Open till 2am #gaming', vendor_id=1):
    data = {'kind': kind, 'caption': caption,
            'files': files or [(io.BytesIO(b'jpg'), 'a.jpg', 'image/jpeg')]}
    if client_id:
        data['client_id'] = client_id
    return env.client.post(f'/api/vendors/{vendor_id}/instagram/posts', data=data, headers=owner(vendor_id),
                           content_type='multipart/form-data')


def poll(env, post_id, times=1):
    body = None
    for _ in range(times):
        body = env.client.get(f'/api/vendors/1/instagram/posts/{post_id}', headers=owner()).get_json()
    return body


def publishes(env):
    return sum(1 for c in env.meta.calls if c[1].endswith('/media_publish'))


def test_photo_post_returns_quickly_then_publishes_once(env):
    connect(env)
    calls_before = len(env.meta.calls)
    res = post(env)
    body = res.get_json()
    assert res.status_code == 202 and body['status'] == 'processing', body
    # The request itself only uploads: no Instagram calls beyond the account check.
    assert not any(c[1].endswith('/media') or c[1].endswith('/media_publish') for c in env.meta.calls[calls_before:])
    assert poll(env, body['id'])['status'] == 'processing'  # container created
    create = next(c for c in env.meta.calls if c[1].endswith('1789/media'))
    assert create[3] == {'image_url': 'https://res.cloudinary.com/c/1.jpg', 'caption': 'Open till 2am #gaming'}
    done = poll(env, body['id'])
    assert done['status'] == 'published' and done['permalink'] == 'https://www.instagram.com/p/abc/'
    assert poll(env, body['id'], times=3)['status'] == 'published'
    assert publishes(env) == 1
    # Another cafe cannot read it.
    assert env.client.get(f"/api/vendors/2/instagram/posts/{body['id']}", headers=owner(2)).status_code == 404


def test_retry_with_same_client_id_never_posts_twice(env):
    connect(env)
    key = str(uuid.uuid4())
    first = post(env, client_id=key).get_json()
    again = post(env, client_id=key).get_json()  # e.g. the browser lost the first reply and retried
    assert first['id'] == again['id'] == key and len(env.uploads) == 1
    assert env.db.session.execute(text('SELECT count(*) FROM instagram_posts')).scalar() == 1
    poll(env, key, times=4)
    assert publishes(env) == 1
    assert post(env, client_id='not-a-uuid').status_code == 400


def test_lost_publish_reply_is_not_published_again(env):
    connect(env)
    body = post(env).get_json()
    poll(env, body['id'])  # container created
    container = env.db.session.execute(text('SELECT container_id FROM instagram_posts WHERE id=:id'), {'id': body['id']}).scalar()
    env.meta.container_status = {container: 'PUBLISHED'}
    done = poll(env, body['id'])
    assert done['status'] == 'published' and publishes(env) == 0


def test_instagram_hiccup_is_retried_not_failed(env):
    connect(env)
    body = post(env).get_json()
    env.meta.fail = {'1789/media': {'error': {'message': 'busy', 'code': 4}}}
    assert poll(env, body['id'])['status'] == 'processing'
    env.meta.fail = {}
    assert poll(env, body['id'], times=2)['status'] == 'published'


def test_bad_file_fails_with_reason(env):
    connect(env)
    body = post(env).get_json()
    env.meta.fail = {'1789/media': {'error': {'message': 'Only photo or video can be accepted as media type.', 'code': 9004}}}
    failed = poll(env, body['id'])
    assert failed['status'] == 'failed' and 'photo or video' in failed['error']


def test_reel_is_sent_as_reels(env):
    connect(env)
    body = post(env, kind='reel', caption='Clip', files=[(io.BytesIO(b'mp4'), 'a.mp4', 'video/mp4')]).get_json()
    poll(env, body['id'])
    create = next(c for c in env.meta.calls if c[1].endswith('1789/media'))
    assert create[3]['media_type'] == 'REELS' and create[3]['video_url'].endswith('.mp4') and env.uploads[-1][2] is True
    assert poll(env, body['id'])['status'] == 'published'


def test_reel_in_progress_is_polled(env):
    connect(env)

    class Pending(dict):
        def get(self, key, default=None):
            return 'IN_PROGRESS'
    body = post(env, kind='reel', files=[(io.BytesIO(b'mp4'), 'a.mp4', 'video/mp4')]).get_json()
    env.meta.container_status = Pending()
    assert poll(env, body['id'], times=3)['status'] == 'processing'
    env.meta.container_status = {}
    assert poll(env, body['id'])['status'] == 'published'


def test_bad_uploads_are_refused_before_upload(env):
    connect(env)
    cases = [({'kind': 'carousel', 'files': [(io.BytesIO(b'x'), 'a.jpg', 'image/jpeg')]}, 'bad_files'),
             ({'kind': 'image', 'files': [(io.BytesIO(b'x'), 'a.gif', 'image/gif')]}, 'bad_type'),
             ({'kind': 'reel', 'files': [(io.BytesIO(b'x'), 'a.jpg', 'image/jpeg')]}, 'bad_type'),
             ({'kind': 'image', 'caption': '#a ' * 31, 'files': [(io.BytesIO(b'x'), 'a.jpg', 'image/jpeg')]}, 'too_many_tags')]
    for data, code in cases:
        res = env.client.post('/api/vendors/1/instagram/posts', data=data, headers=owner(), content_type='multipart/form-data')
        assert res.status_code == 400 and res.get_json()['code'] == code
    assert env.uploads == []


def test_messages_respect_the_24_hour_window(env):
    connect(env)
    items = env.client.get('/api/vendors/1/instagram/conversations', headers=owner()).get_json()['items']
    assert items[0]['customer'] == {'id': '4455', 'username': 'gamer1'} and items[0]['last_message']['from_cafe'] is False
    thread = env.client.get('/api/vendors/1/instagram/conversations/aWdfZA', headers=owner()).get_json()
    assert [m['text'] for m in thread['messages']] == ['Hi', 'Thanks'] and thread['can_reply'] is True
    res = env.client.post('/api/vendors/1/instagram/conversations/aWdfZA/messages', json={'message': 'See you at 6'}, headers=owner())
    assert res.status_code == 201 and env.meta.calls[-1][4] == {'recipient': {'id': '4455'}, 'message': {'text': 'See you at 6'}}
    env.meta.hours_since = 30
    res = env.client.post('/api/vendors/1/instagram/conversations/aWdfZA/messages', json={'message': 'Hello?'}, headers=owner())
    assert res.status_code == 409 and res.get_json()['code'] == 'outside_window'


def test_expired_access_asks_to_reconnect(env):
    connect(env)
    env.meta.fail = {'me/media': {'error': {'message': 'Error validating access token', 'code': 190}}}
    res = env.client.get('/api/vendors/1/instagram/media', headers=owner())
    assert res.status_code == 409 and res.get_json()['code'] == 'reconnect'
    assert env.db.session.execute(text('SELECT last_error FROM instagram_accounts WHERE vendor_id=1')).scalar()


def test_tokens_renew_quietly_and_in_daily_job(env):
    connect(env)
    env.db.session.execute(text("UPDATE instagram_accounts SET token_refreshed_at=now()-interval '40 days', token_expires_at=now()+interval '20 days'"))
    env.db.session.commit()
    env.client.get('/api/vendors/1/instagram/media', headers=owner())
    assert any(c[1] == '/refresh_access_token' for c in env.meta.calls)
    assert env.meta.calls[-1][5] == 'Bearer renewed-token'
    env.db.session.execute(text("UPDATE instagram_accounts SET token_refreshed_at=now()-interval '40 days', token_expires_at=now()+interval '20 days'"))
    env.db.session.commit()
    assert env.service.refresh_due_tokens() == {'refreshed': 1, 'failed': 0}
    assert env.service.refresh_due_tokens() == {'refreshed': 0, 'failed': 0}  # just renewed, nothing due
    env.db.session.execute(text("UPDATE instagram_accounts SET token_refreshed_at=now()-interval '40 days', token_expires_at=now()+interval '20 days'"))
    env.db.session.commit()
    env.meta.fail = {'refresh_access_token': {'error': {'message': 'Invalid', 'code': 190}}}
    assert env.service.refresh_due_tokens() == {'refreshed': 0, 'failed': 1}  # a failure is recorded once, no retry loop
    assert env.db.session.execute(text('SELECT last_error FROM instagram_accounts WHERE vendor_id=1')).scalar()
    env.meta.fail = {}
    env.db.session.execute(text("UPDATE instagram_accounts SET token_expires_at=now()-interval '1 day'"))
    env.db.session.commit()
    assert env.client.get('/api/vendors/1/instagram/media', headers=owner()).get_json()['code'] == 'reconnect'


def test_disconnect(env):
    connect(env)
    assert env.client.delete('/api/vendors/1/instagram', headers=owner()).get_json() == {'connected': False}
    assert env.client.get('/api/vendors/1/instagram/media', headers=owner()).get_json()['code'] == 'not_connected'


def test_account_meta_has_not_approved_gets_a_clear_message(env):
    env.meta.fail = {'/me': {'error': {'message': 'Application does not have permission for this action', 'code': 10}}}
    res = connect(env)
    assert res.status_code == 403 and res.get_json()['code'] == 'app_not_approved'
    assert env.db.session.execute(text('SELECT count(*) FROM instagram_accounts')).scalar() == 0
