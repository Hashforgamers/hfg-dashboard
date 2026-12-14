"""Stories, post insights and Meta ads (boosts, campaigns) against real PostgreSQL, with Meta
faked at the HTTP layer. Builds on the Instagram test setup.

Set CAFE_TEST_DATABASE_URL to a disposable PostgreSQL database.
"""
import importlib.util
import io
import json
import sys
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import text

from test_instagram import ROOT, FakeResponse, connect, env, owner, staff  # noqa: F401  (env is a fixture)

pytestmark = pytest.mark.skipif('CAFE_TEST_DATABASE_URL' not in __import__('os').environ or
                                not __import__('os').environ['CAFE_TEST_DATABASE_URL'].startswith('postgresql'),
                                reason='needs PostgreSQL (set CAFE_TEST_DATABASE_URL)')


class FakeFacebook:
    """Just enough of graph.facebook.com (Login + Marketing API)."""

    def __init__(self):
        self.calls = []
        self.fail = {}
        self.account = {'id': 'act_77', 'account_id': '77', 'name': 'Hash Cafe Ads', 'currency': 'INR', 'account_status': 1,
                        'min_daily_budget': 8900, 'funding_source': '555', 'business': {'name': 'Hash Cafe'}}
        self.pages = [{'id': 'P1', 'name': 'Hash Cafe', 'instagram_business_account': {'id': '1789', 'username': 'hash_cafe'}},
                      {'id': 'P2', 'name': 'Other page'}]
        self.deleted = []

    def __call__(self, method, url, timeout=None, params=None, data=None, json=None, headers=None):
        path = urlparse(url).path.split('/', 2)[2]
        self.calls.append((method, path, params or {}, data or {}, (headers or {}).get('Authorization')))
        for key, payload in self.fail.items():
            if path == key or path.endswith(key):
                return FakeResponse(400, payload)
        if path == 'oauth/access_token':
            if params.get('grant_type') == 'fb_exchange_token':
                return FakeResponse(200, {'access_token': 'fb-long', 'expires_in': 5183944})
            assert params['code'] == 'fb-code'
            return FakeResponse(200, {'access_token': 'fb-short', 'expires_in': 3600})
        if path == 'me':
            return FakeResponse(200, {'id': '42', 'name': 'Bhanu'})
        if path == 'me/permissions':
            return FakeResponse(200, {'data': [{'permission': p, 'status': 'granted'} for p in
                                               ('ads_management', 'ads_read', 'business_management', 'pages_show_list',
                                                'pages_read_engagement', 'instagram_basic')]})
        if path == 'me/adaccounts':
            return FakeResponse(200, {'data': [self.account]})
        if path == 'me/accounts':
            return FakeResponse(200, {'data': self.pages})
        if path == '901' and method == 'GET':
            return FakeResponse(200, {'boost_eligibility_info': {'eligible_to_boost': True}})
        if path == 'act_77/campaigns' and method == 'POST':
            return FakeResponse(200, {'id': '6001'})
        if path == 'act_77/adsets':
            return FakeResponse(200, {'id': '6002'})
        if path == 'act_77/adcreatives':
            return FakeResponse(200, {'id': '6003'})
        if path == 'act_77/ads':
            return FakeResponse(200, {'id': '6004'})
        if path == '6001' and method == 'POST':
            return FakeResponse(200, {'success': True})
        if path == '6001' and method == 'DELETE':
            self.deleted.append('6001')
            return FakeResponse(200, {'success': True})
        if path in ('6001', '7001') and method == 'GET':
            return FakeResponse(200, {'account_id': '77' if path == '6001' else '99'})
        if path == 'act_77/campaigns':
            return FakeResponse(200, {'data': [{
                'id': '6001', 'name': 'Hash boost', 'objective': 'OUTCOME_ENGAGEMENT', 'status': 'ACTIVE', 'effective_status': 'ACTIVE',
                'adsets': {'data': [{'daily_budget': '20000', 'end_time': '2026-12-20T00:00:00+0000'}]},
                'ads': {'data': [{'effective_status': 'PENDING_REVIEW'}]},
                'insights': {'data': [{'spend': '150.5', 'reach': '3200', 'impressions': '4100', 'clicks': '40',
                                       'actions': [{'action_type': 'post_engagement', 'value': '86'}]}]}}]})
        if path == 'act_77/insights':
            if params.get('time_increment'):
                return FakeResponse(200, {'data': [{'date_start': '2026-12-13', 'spend': '70', 'reach': '1500', 'clicks': '20'}]})
            return FakeResponse(200, {'data': [{'spend': '150.5', 'reach': '3200', 'impressions': '4100', 'clicks': '40', 'ctr': '0.97'}]})
        raise AssertionError(f'Unexpected Facebook call {method} {url}')


@pytest.fixture
def biz(env, monkeypatch):
    def load(name, path):
        spec = importlib.util.spec_from_file_location(name, ROOT / path)
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        setattr(sys.modules[name.rsplit('.', 1)[0]], name.rsplit('.', 1)[1], module)
        return module

    ads = load('app.services.meta_ads_service', 'app/services/meta_ads_service.py')
    controller = load('app.controllers.meta_ads_controller', 'app/controllers/meta_ads_controller.py')
    controller.register_meta_ads(env.app)
    fb = FakeFacebook()
    instagram = env.meta

    def route(method, url, **kwargs):
        if url.startswith('https://graph.facebook.com'):
            return fb(method, url, **kwargs)
        if url.endswith('/901') and method == 'GET':
            return FakeResponse(200, {'id': '901', 'caption': 'Weekend tourney\nBook now', 'media_type': 'IMAGE',
                                      'media_url': 'https://cdn/901.jpg', 'permalink': 'https://www.instagram.com/p/901/'})
        return instagram(method, url, **kwargs)
    monkeypatch.setattr(ads.requests, 'request', route)
    monkeypatch.setenv('META_APP_ID', '555')
    monkeypatch.setenv('META_APP_SECRET', 'fb-secret')
    db = env.db
    db.session.execute(text((ROOT / 'sql/20261214_meta_ads.sql').read_text()))
    db.session.execute(text('''CREATE TABLE physical_address(id serial primary key, parent_id integer, parent_type varchar(50),
        latitude varchar(20), longitude varchar(20), pincode varchar(10), "addressLine1" varchar(255), country varchar(100),
        is_active boolean default true)'''))
    db.session.execute(text('''INSERT INTO physical_address(parent_id, parent_type, latitude, longitude, pincode, "addressLine1", country)
        VALUES (1, 'vendor', '19.076000', '72.877700', '400001', 'Fort', 'India')'''))
    db.session.commit()
    return SimpleNamespace(**vars(env), fb=fb, ads=ads)


def connect_ads(biz, vendor_id=1):
    res = biz.client.post(f'/api/vendors/{vendor_id}/instagram/ads/connect-url', headers=owner(vendor_id))
    assert res.status_code == 200, res.get_json()
    state = parse_qs(urlparse(res.get_json()['url']).query)['state'][0]
    # Facebook sends people back to the Instagram page, which posts to the usual /connect.
    return biz.client.post(f'/api/vendors/{vendor_id}/instagram/connect', json={'code': 'fb-code', 'state': state}, headers=owner(vendor_id))


# ------------------------------------------------------------------ stories and insights

def test_story_publishes_without_caption(env):
    connect(env)
    res = env.client.post('/api/vendors/1/instagram/posts', headers=owner(), content_type='multipart/form-data',
                          data={'kind': 'story', 'caption': 'ignored', 'client_id': str(uuid.uuid4()),
                                'files': (io.BytesIO(b'video'), 'clip.mp4', 'video/mp4')})
    assert res.status_code in (201, 202), res.get_json()
    assert env.uploads[-1][2] is True  # hosted as a video
    post = env.client.get(f"/api/vendors/1/instagram/posts/{res.get_json()['id']}", headers=owner()).get_json()
    container = next(c for c in env.meta.calls if c[1].endswith('1789/media'))
    assert container[3] == {'media_type': 'STORIES', 'video_url': 'https://res.cloudinary.com/c/1.mp4'}
    assert post['status'] in ('processing', 'published')
    bad = env.client.post('/api/vendors/1/instagram/posts', headers=owner(), content_type='multipart/form-data',
                          data={'kind': 'story', 'files': [(io.BytesIO(b'a'), 'a.jpg', 'image/jpeg'), (io.BytesIO(b'b'), 'b.jpg', 'image/jpeg')]})
    assert bad.status_code == 400 and bad.get_json()['code'] == 'bad_files'


def test_stories_and_post_insights(env):
    connect(env)
    original = env.meta.__call__

    def meta(method, url, **kwargs):
        path = urlparse(url).path.split('/', 2)[-1]
        if path == '1789/stories':
            return FakeResponse(200, {'data': [{'id': '801', 'media_type': 'IMAGE', 'timestamp': '2026-12-14T10:00:00+0000'},
                                               {'id': '802', 'media_type': 'VIDEO', 'timestamp': '2026-12-14T12:00:00+0000'}]})
        if path == '802/insights':  # under 5 views: Meta refuses
            return FakeResponse(400, {'error': {'message': 'Not enough viewers', 'code': 10}})
        if path.endswith('/insights') and path[:3] in ('801', '901', '902'):
            return FakeResponse(200, {'data': [{'name': m, 'values': [{'value': 11}]} for m in kwargs['params']['metric'].split(',')]})
        if path == '901' and method == 'GET':
            return FakeResponse(200, {'id': '901', 'media_product_type': 'REELS', 'media_type': 'VIDEO'})
        return original(method, url, **kwargs)
    env.service.requests.request = meta
    items = env.client.get('/api/vendors/1/instagram/stories', headers=owner()).get_json()['items']
    assert [s['id'] for s in items] == ['802', '801']
    assert items[0]['metrics'] is None and items[1]['metrics']['replies'] == 11
    body = env.client.get('/api/vendors/1/instagram/media/901/insights', headers=owner()).get_json()
    assert body['media_product_type'] == 'REELS' and body['metrics']['ig_reels_avg_watch_time'] == 11
    content = env.client.get('/api/vendors/1/instagram/content', headers=owner()).get_json()['items']
    assert [c['metrics']['reach'] for c in content] == [11, 11]
    assert env.client.get('/api/vendors/1/instagram/stories', headers=staff()).status_code == 403


def test_missing_insights_permission_is_reported(env):
    connect(env)  # the fake login grants only two permissions
    body = env.client.get('/api/vendors/1/instagram', headers=owner()).get_json()
    assert 'instagram_business_manage_insights' in body['missing_scopes']


# ------------------------------------------------------------------ Meta ads

def test_ads_connect_picks_page_linked_to_instagram(biz):
    connect(biz)
    res = connect_ads(biz)
    assert res.status_code == 200, res.get_json()
    body = res.get_json()['ads']
    assert body['connected'] and body['ready'] and body['issues'] == []
    assert body['page']['id'] == 'P1' and body['ad_account']['id'] == 'act_77'
    assert body['ad_account']['min_daily_budget'] == 89 and body['ad_account']['has_payment_method'] is True
    stored = biz.db.session.execute(text('SELECT token_encrypted, token_expires_at, ig_user_id FROM meta_ad_connections')).first()
    assert 'fb-long' not in stored[0] and stored[1] > datetime.now(timezone.utc) + timedelta(days=59) and stored[2] == '1789'
    assert 'fb-long' not in res.get_data(as_text=True)


def test_ads_need_instagram_first_and_config(biz, monkeypatch):
    res = biz.client.post('/api/vendors/1/instagram/ads/connect-url', headers=owner())
    assert res.status_code == 409 and res.get_json()['code'] == 'not_connected'
    connect(biz)
    url = biz.client.post('/api/vendors/1/instagram/ads/connect-url', headers=owner()).get_json()['url']
    query = parse_qs(urlparse(url).query)
    assert set(query['scope'][0].split(',')) == set(biz.ads.SCOPES)
    monkeypatch.setenv('META_LOGIN_CONFIG_ID', 'cfg9')
    query = parse_qs(urlparse(biz.client.post('/api/vendors/1/instagram/ads/connect-url', headers=owner()).get_json()['url']).query)
    assert query['config_id'] == ['cfg9'] and 'scope' not in query
    monkeypatch.delenv('META_APP_SECRET')
    assert biz.client.get('/api/vendors/1/instagram/ads', headers=owner()).get_json() == {'configured': False, 'connected': False}


def test_ads_status_lists_what_to_fix(biz):
    connect(biz)
    biz.fb.account = dict(biz.fb.account, funding_source=None)
    biz.fb.pages = [{'id': 'P2', 'name': 'Other page'}]
    body = connect_ads(biz).get_json()['ads']
    assert not body['ready']
    assert any('payment method' in i for i in body['issues']) and any('Choose the Facebook Page' in i for i in body['issues'])
    res = biz.client.put('/api/vendors/1/instagram/ads/settings', json={'ad_account_id': 'act_77', 'page_id': 'P9'}, headers=owner())
    assert res.status_code == 400 and res.get_json()['code'] == 'bad_page'
    body = biz.client.put('/api/vendors/1/instagram/ads/settings', json={'ad_account_id': 'act_77', 'page_id': 'P2'}, headers=owner()).get_json()
    assert any('not linked to @hash_cafe' in i for i in body['issues'])


def boost(biz, **overrides):
    body = {'client_id': str(uuid.uuid4()), 'media_id': '901', 'goal': 'messages', 'daily_budget': 200, 'days': 5,
            'audience': {'radius_km': 8, 'age_min': 18, 'age_max': 35, 'gender': 'all'}}
    body.update(overrides)
    return biz.client.post('/api/vendors/1/instagram/ads/boosts', json=body, headers=owner()), body


def test_boost_builds_paused_then_switches_on(biz):
    connect(biz)
    connect_ads(biz)
    options = biz.client.get('/api/vendors/1/instagram/ads/boost-options?media_id=901', headers=owner()).get_json()
    assert options['eligible'] and options['currency'] == 'INR' and options['location']['latitude'] == 19.076
    res, body = boost(biz)
    assert res.status_code == 201, res.get_json()
    assert res.get_json()['status'] == 'active' and res.get_json()['campaign_id'] == '6001'
    posts = [(c[1], c[3]) for c in biz.fb.calls if c[0] == 'POST']
    assert [p for p, _ in posts] == ['act_77/campaigns', 'act_77/adsets', 'act_77/adcreatives', 'act_77/ads', '6001']
    campaign, adset, creative, ad, switch = [d for _, d in posts]
    assert campaign['status'] == 'PAUSED' and campaign['objective'] == 'OUTCOME_ENGAGEMENT' and campaign['special_ad_categories'] == '[]'
    assert adset['daily_budget'] == 20000 and adset['destination_type'] == 'INSTAGRAM_DIRECT'
    assert json.loads(adset['promoted_object']) == {'page_id': 'P1'}
    targeting = json.loads(adset['targeting'])
    assert targeting['geo_locations']['custom_locations'][0]['radius'] == 8 and targeting['publisher_platforms'] == ['instagram']
    assert targeting['age_max'] == 35 and 'genders' not in targeting
    assert creative['source_instagram_media_id'] == '901' and creative['instagram_user_id'] == '1789' and creative['object_id'] == 'P1'
    assert json.loads(ad['creative']) == {'creative_id': '6003'} and switch == {'status': 'ACTIVE'}
    # A retry of the same boost returns the first one; nothing new is created at Meta.
    count = len(biz.fb.calls)
    again = biz.client.post('/api/vendors/1/instagram/ads/boosts', json=body, headers=owner())
    assert again.get_json()['id'] == res.get_json()['id'] and len(biz.fb.calls) == count


def test_failed_boost_deletes_the_half_made_campaign(biz):
    connect(biz)
    connect_ads(biz)
    biz.fb.fail['act_77/adcreatives'] = {'error': {'code': 100, 'message': 'Invalid parameter',
                                                    'error_user_title': 'Post can\'t be boosted', 'error_user_msg': 'It has copyrighted music.'}}
    res, _ = boost(biz, goal='website', website_url='https://hashforgamers.com/cafe/1')
    assert res.status_code == 400 and 'copyrighted music' in res.get_json()['error']
    assert biz.fb.deleted == ['6001']
    row = biz.db.session.execute(text('SELECT status, error FROM meta_boosts')).first()
    assert row[0] == 'failed' and 'copyrighted' in row[1]


def test_boost_validation(biz):
    connect(biz)
    connect_ads(biz)
    assert boost(biz, daily_budget=50)[0].get_json()['code'] == 'budget_too_low'
    assert boost(biz, days=45)[0].get_json()['code'] == 'bad_value'
    assert boost(biz, goal='website', website_url='http://x')[0].get_json()['code'] == 'bad_link'
    assert boost(biz, goal='likes')[0].get_json()['code'] == 'bad_goal'
    assert not any(c[0] == 'POST' for c in biz.fb.calls)


def test_campaigns_overview_and_pause(biz):
    connect(biz)
    connect_ads(biz)
    boost(biz, goal='engagement')
    body = biz.client.get('/api/vendors/1/instagram/ads/campaigns?days=7', headers=owner()).get_json()
    item = body['items'][0]
    assert item['daily_budget'] == 200 and item['review'] == 'PENDING_REVIEW'
    assert item['insights']['results'] == 86 and item['insights']['cost_per_result'] == 1.75
    assert item['boost']['goal'] == 'engagement' and item['boost']['media_id'] == '901'
    assert body['totals']['spend'] == 150.5 and body['daily'][0]['reach'] == 1500
    res = biz.client.post('/api/vendors/1/instagram/ads/campaigns/6001/status', json={'status': 'PAUSED'}, headers=owner())
    assert res.get_json() == {'id': '6001', 'status': 'PAUSED'}
    # Another account's campaign cannot be touched.
    assert biz.client.post('/api/vendors/1/instagram/ads/campaigns/7001/status', json={'status': 'PAUSED'}, headers=owner()).status_code == 404


def test_ads_permissions_and_tenancy(biz):
    connect(biz)
    assert biz.client.get('/api/vendors/1/instagram/ads', headers=staff()).status_code == 403
    assert biz.client.get('/api/vendors/2/instagram/ads', headers=owner(1)).status_code == 403
    url = biz.client.post('/api/vendors/1/instagram/ads/connect-url', headers=owner(1)).get_json()['url']
    state = parse_qs(urlparse(url).query)['state'][0]
    res = biz.client.post('/api/vendors/2/instagram/ads/connect', json={'code': 'fb-code', 'state': state}, headers=owner(2))
    assert res.get_json()['code'] == 'state_mismatch'
