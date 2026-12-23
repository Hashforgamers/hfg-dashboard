"""Unlinking kiosk PCs and TVs from the cafe dashboard and the super admin console.
Real PostgreSQL (CAFE_TEST_DATABASE_URL), same engines as production."""
import os
import sys
import types

import pytest
from sqlalchemy import text

from test_cafe_wallet import auth, env as cafe_env, fund, staff_token  # noqa: F401
from test_console_tv import _load, tv  # noqa: F401

pytestmark = pytest.mark.skipif(not os.getenv('CAFE_TEST_DATABASE_URL', '').startswith('postgresql'),
                                reason='needs CAFE_TEST_DATABASE_URL (PostgreSQL)')
KEY = {'x-admin-key': 'k' * 40}
URL = '/api/admin/devices/cafes/1'


@pytest.fixture
def api(tv, monkeypatch):
    e = tv
    monkeypatch.setenv('SUPER_ADMIN_API_KEY', KEY['x-admin-key'])
    # Station 1 is a TV, station 2 a PC (see the tv fixture); station 5 becomes a second PC.
    e.cleared = []
    routes = types.ModuleType('app.routes')
    routes._invalidate_vendor_caches = e.cleared.append
    monkeypatch.setitem(sys.modules, routes.__name__, routes)
    _load(monkeypatch, 'app.services.link_service', 'app/services/link_service.py')
    e.links = _load(monkeypatch, 'app.services.device_links', 'app/services/device_links.py')
    monkeypatch.setattr(sys.modules['app.services'], 'device_links', e.links, raising=False)
    e.app.register_blueprint(_load(monkeypatch, 'app.controllers.admin_devices_controller',
                                   'app/controllers/admin_devices_controller.py').bp_admin_devices)
    e.app.register_blueprint(_load(monkeypatch, 'app.controllers.vendor_pc_controller',
                                   'app/controllers/vendor_pc_controller.py').bp_vendor_pc)
    with e.app.app_context():
        e.db.session.execute(text("""UPDATE consoles SET console_type='pc' WHERE id=5;
            INSERT INTO console_link_sessions(id,vendor_id,console_id,status,session_token,kiosk_id)
              VALUES (10,1,5,'active','pc-five','KIOSK-5'), (11,2,4,'active','other-cafe','OTHER')"""))
        e.db.session.commit()
    return e


def active(e):
    with e.app.app_context():
        return set(e.db.session.execute(text("SELECT id FROM console_link_sessions WHERE status='active'")).scalars())


def test_needs_the_admin_key(api):
    assert api.client.get(URL).status_code == 401
    assert api.client.post(URL + '/unlink', json={'all': True}).status_code == 401
    assert active(api) == {1, 2, 10, 11}


def test_lists_only_this_cafes_devices(api):
    devices = api.client.get(URL, headers=KEY).json['devices']
    assert {d['console_id']: d['device_type'] for d in devices} == {1: 'CONSOLE_TV', 2: 'PC_KIOSK', 5: 'PC_KIOSK'}
    assert next(d for d in devices if d['console_id'] == 5)['kiosk_id'] == 'KIOSK-5'
    assert 'session_token' not in devices[0]


def test_unlinks_only_the_selected_pc_and_it_can_link_again(api):
    r = api.client.post(URL + '/unlink', json={'console_ids': [5], 'actor': 'Asha'}, headers=KEY)
    assert r.status_code == 200 and [d['console_id'] for d in r.json['unlinked']] == [5] and r.json['skipped'] == []
    assert {d['console_id'] for d in r.json['devices']} == {1, 2}
    assert active(api) == {1, 2, 11} and api.cleared == [1]
    # The kiosk polls with its old token: 401 is what makes it offer "Relink this PC".
    poll = lambda token: api.client.get('/api/cafe/agent/session', headers={'Authorization': 'Bearer ' + token}).status_code
    assert poll('pc-five') == 401 and poll('agent-other') == 200
    with api.app.app_context():
        audit = api.db.session.execute(text("SELECT actor_name, details FROM cafe_activity_audit WHERE action='kiosk.unlinked'")).one()
        assert audit[0] == 'Asha (Hash)' and audit[1]['kiosk_id'] == 'KIOSK-5'
        assert not sys.modules['app.services.link_service'].pc_is_linked(5)


def test_unlinks_everything_in_this_cafe_only(api):
    r = api.client.post(URL + '/unlink', json={'all': True}, headers=KEY)
    assert {d['console_id'] for d in r.json['unlinked']} == {1, 2, 5} and r.json['devices'] == []
    assert active(api) == {11}
    assert any(c.args[0] == 'device.revoked' for c in api.socket.emit.call_args_list)  # the TV is told at once


@pytest.mark.parametrize('body', [{}, {'console_ids': []}, {'console_ids': 5}, {'all': False}, {'all': 'yes'},
                                  {'all': True, 'console_ids': [5]}, {'console_ids': ['x']}])
def test_unclear_requests_unlink_nothing(api, body):
    assert api.client.post(URL + '/unlink', json=body, headers=KEY).status_code == 400
    assert active(api) == {1, 2, 10, 11}


def test_other_cafes_station_is_never_touched(api):
    r = api.client.post(URL + '/unlink', json={'console_ids': [4]}, headers=KEY)
    assert r.json['unlinked'] == [] and r.json['skipped'][0]['console_id'] == 4 and 11 in active(api)


def test_a_running_session_is_skipped_and_the_rest_unlink(api):
    with api.app.app_context():
        fund(api)
        link = api.db.session.get(api.Link, 2)
        api.s.reserve(1, 1, link, 60, 'checkout-1'); api.db.session.commit()
    r = api.client.post(URL + '/unlink', json={'all': True}, headers=KEY)
    assert {d['console_id'] for d in r.json['unlinked']} == {1, 5}
    assert [d['console_id'] for d in r.json['skipped']] == [2] and 'session is running' in r.json['skipped'][0]['reason']
    assert active(api) == {2, 11} and r.json['devices'][0]['session_running'] is True


def owner(e):
    return auth(staff_token(e, role='owner'))


def test_cafe_dashboard_unlink_clears_leftover_links_and_cache(api):
    # A PC left with two active links stayed "Linked" after one unlink.
    with api.app.app_context():
        api.db.session.execute(text("INSERT INTO console_link_sessions(id,vendor_id,console_id,status,session_token) VALUES (12,1,5,'active','old')"))
        api.db.session.commit()
    r = api.client.post('/api/vendors/1/pcs/unlink', json={'console_id': 5}, headers=owner(api))
    assert r.status_code == 200 and r.json == {'closed': 1}
    assert active(api) == {1, 2, 11} and api.cleared == [1]


def test_cafe_dashboard_unlink_needs_login_and_says_why_nothing_happened(api):
    assert api.client.post('/api/vendors/1/pcs/unlink', json={'console_id': 5}).status_code == 401
    assert api.client.post('/api/vendors/2/pcs/unlink', json={'console_id': 4}, headers=owner(api)).status_code == 403
    with api.app.app_context():
        fund(api)
        api.s.reserve(1, 1, api.db.session.get(api.Link, 2), 60, 'checkout-1'); api.db.session.commit()
    r = api.client.post('/api/vendors/1/pcs/unlink', json={'console_id': 2}, headers=owner(api))
    assert r.json['closed'] == 0 and 'session is running' in r.json['message']
    r = api.client.post('/api/vendors/1/pcs/unlink', json={'session_id': 10}, headers=owner(api))
    assert r.json['closed'] == 1 and active(api) == {1, 2, 11}
