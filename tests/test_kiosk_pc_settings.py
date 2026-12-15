"""PC kiosk settings, session-end mode through the existing end-hold policy, PC health
reports and troubleshoot requests. Real PostgreSQL (CAFE_TEST_DATABASE_URL)."""
from pathlib import Path

import pytest

from test_cafe_wallet import env, auth, staff_token  # noqa: F401

ROOT = Path(__file__).parents[1]
PC = {'Authorization': 'Bearer agent-secret'}


@pytest.fixture(autouse=True)
def postgres_only(env):
    if not env.pg:
        pytest.skip('needs CAFE_TEST_DATABASE_URL (PostgreSQL)')


def migrate(e, *names):
    raw = e.db.engine.raw_connection()
    try:
        for name in names:
            raw.cursor().execute((ROOT / 'sql' / name).read_text()); raw.commit()
    finally:
        raw.close()


def test_kiosk_gets_defaults_before_the_migration(env):
    e = env
    with e.app.app_context():
        client = e.app.test_client()
        got = client.get('/api/kiosk/settings', headers=PC)
        assert got.status_code == 200 and got.json['version'] == 0
        assert got.json['settings']['screensaver']['enabled'] is False
        assert got.json['settings']['launchers']['allowed'] == ['steam', 'epic', 'riot']
        assert got.json['settings']['session_end']['mode'] == 'auto_end'
        owner = auth(staff_token(e, 'owner'))
        assert client.put('/api/cafe/1/kiosk-settings', headers=owner, json={'screensaver': {'enabled': True}}).status_code == 503
        assert client.get('/api/kiosk/settings').status_code == 401


def test_owner_saves_settings_and_every_pc_is_told(env, monkeypatch):
    e = env
    with e.app.app_context():
        migrate(e, '20261207_session_end_staff_decision.sql', '20261210_kiosk_pc_settings.sql')
        sent = []
        from app.services import websocket_service
        monkeypatch.setattr(websocket_service.socketio, 'emit', lambda event, data, **kw: sent.append((event, data, kw)))
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        put = client.put('/api/cafe/1/kiosk-settings', headers=owner, json={'version': 0, 'settings': {
            'screensaver': {'enabled': True, 'idle_minutes': 3, 'message': ' Book at the desk '},
            'launchers': {'allowed': ['battlenet', 'steam', 'ea_app']},
            'session_end': {'mode': 'staff_decision', 'hold_minutes': 12}}})
        assert put.status_code == 200, put.json
        body = put.json
        assert body['version'] == 1 and body['settings']['screensaver'] == dict(body['settings']['screensaver'], enabled=True, idle_minutes=3, message='Book at the desk')
        assert body['settings']['launchers']['allowed'] == ['steam', 'battlenet', 'ea_app']
        assert body['settings']['session_end'] == {'mode': 'staff_decision', 'hold_minutes': 12, 'alert_minutes_before': 5}
        # Same policy the end-decision engine reads.
        policy = client.get('/api/cafe/1/extension-policy', headers=owner).json
        assert policy['end_hold_enabled'] is True and policy['end_hold_minutes'] == 12
        rooms = {kw.get('room') for event, _, kw in sent if event == 'kiosk.settings.updated'}
        assert {'kiosk_link_1', 'kiosk_link_2', 'vendor_1'} <= rooms
        # The kiosk reads the same values with its link token.
        pc = client.get('/api/kiosk/settings', headers=PC).json
        assert pc['version'] == 1 and pc['console_id'] == 1 and pc['settings']['launchers']['allowed'] == ['steam', 'battlenet', 'ea_app']
        # Heartbeat carries the version and the capability (additive).
        heartbeat = client.get('/api/kiosk/session', headers=PC).json
        assert heartbeat['kiosk_settings_version'] == 1 and 'kiosk_settings_v1' in heartbeat['capabilities']
        # Stale version is refused; unchanged save does not bump.
        assert client.put('/api/cafe/1/kiosk-settings', headers=owner, json={'version': 0, 'settings': {}}).status_code == 409
        same = client.put('/api/cafe/1/kiosk-settings', headers=owner, json={'settings': {'screensaver': {'enabled': True}}})
        assert same.json['version'] == 1
        # Back to auto end.
        auto = client.put('/api/cafe/1/kiosk-settings', headers=owner, json={'settings': {'session_end': {'mode': 'auto_end'}}})
        assert auto.json['settings']['session_end']['mode'] == 'auto_end' and auto.json['version'] == 2


def test_validation_and_roles(env):
    e = env
    with e.app.app_context():
        migrate(e, '20261207_session_end_staff_decision.sql', '20261210_kiosk_pc_settings.sql')
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        for bad in ({'screensaver': {'idle_minutes': 0}}, {'launchers': {'allowed': ['origin']}},
                    {'nope': {}}, {'screensaver': {'image_urls': ['http://insecure']}},
                    {'session_end': {'mode': 'sometimes'}}, {'session_end': {'hold_minutes': 45}}):
            assert client.put('/api/cafe/1/kiosk-settings', headers=owner, json={'settings': bad}).status_code == 400, bad
        staff = auth(staff_token(e, 'staff'))
        assert client.put('/api/cafe/1/kiosk-settings', headers=staff, json={'screensaver': {'enabled': True}}).status_code == 403
        assert client.get('/api/cafe/1/kiosk-settings', headers=staff).status_code == 200


def test_pc_report_and_troubleshoot_request(env, monkeypatch):
    e = env
    with e.app.app_context():
        migrate(e, '20261210_kiosk_pc_settings.sql')
        sent = []
        from app.services import websocket_service
        monkeypatch.setattr(websocket_service.socketio, 'emit', lambda event, data, **kw: sent.append((event, data, kw)))
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        req = client.post('/api/cafe/1/kiosk-pcs/troubleshoot', headers=owner, json={'console_id': 1, 'action': 'send_report'})
        assert req.status_code == 200 and req.json['sent_to'] == 1
        event = [d for ev, d, kw in sent if ev == 'kiosk.troubleshoot.requested' and kw.get('room') == 'kiosk_link_1']
        assert event and event[0]['action'] == 'send_report'
        assert client.post('/api/cafe/1/kiosk-pcs/troubleshoot', headers=owner, json={'action': 'format_disk'}).status_code == 400
        report = {'request_id': req.json['request_id'], 'app_version': '1.3.0+30', 'kiosk_state': 'idle',
                  'settings_version': 0, 'games': {'cached_count': 14, 'last_launch_ms': 2100},
                  'launchers': [{'key': 'steam', 'installed': True, 'running': True, 'signed_in': False}],
                  'problems': [{'code': 'launcher_not_installed', 'message': 'Battle.net is allowed but not installed'}]}
        saved = client.post('/api/kiosk/diagnostics', headers=PC, json=report)
        assert saved.status_code == 200 and saved.json['stored'] is True
        listing = client.get('/api/cafe/1/kiosk-pcs', headers=owner).json
        pc1 = next(i for i in listing['items'] if i['console_id'] == 1)
        assert pc1['linked'] and pc1['app_version'] == '1.3.0+30' and pc1['summary']['games_cached'] == 14
        assert pc1['summary']['problems'][0]['code'] == 'launcher_not_installed'
        assert client.post('/api/kiosk/diagnostics', headers=PC, json={'blob': 'x' * 70000}).status_code == 413


def test_migration_is_repeatable(env):
    e = env
    with e.app.app_context():
        migrate(e, '20261210_kiosk_pc_settings.sql', '20261210_kiosk_pc_settings.sql')


def test_power_idle_sleep_is_off_by_default_and_can_be_set(env):
    e = env
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        # Before the migration and after it: PCs stay awake unless the cafe turns sleep on.
        assert client.get('/api/kiosk/settings', headers=PC).json['settings']['power'] == {
            'sleep_when_idle': False, 'idle_sleep_minutes': 30}
        e.db.session.rollback()
        migrate(e, '20261207_session_end_staff_decision.sql', '20261210_kiosk_pc_settings.sql')
        assert client.get('/api/kiosk/settings', headers=PC).json['settings']['power']['sleep_when_idle'] is False
        put = client.put('/api/cafe/1/kiosk-settings', headers=owner, json={'settings': {
            'power': {'sleep_when_idle': True, 'idle_sleep_minutes': 45}}})
        assert put.status_code == 200 and put.json['settings']['power'] == {'sleep_when_idle': True, 'idle_sleep_minutes': 45}
        assert client.get('/api/kiosk/settings', headers=PC).json['settings']['power']['idle_sleep_minutes'] == 45
        for bad in ({'idle_sleep_minutes': 1}, {'idle_sleep_minutes': '30'}, {'sleep_when_idle': 'yes'}, {'deep_sleep': True}):
            assert client.put('/api/cafe/1/kiosk-settings', headers=owner, json={'settings': {'power': bad}}).status_code == 400
