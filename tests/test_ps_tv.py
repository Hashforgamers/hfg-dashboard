"""PS TV v2 (sql/20261215_ps_tv.sql) on top of Console Lock TV, against real PostgreSQL.

Same environment as tests/test_console_tv.py: real session engine and outbox,
only Socket.IO is a recording Mock. Covers TV settings, v2 commands with
capability and role gates, staff maintenance unlock and its automatic relock,
bulk commands, cafe-wide activity, app release info, and v1 behaviour before
the migration runs.
"""
import os
import sys
from datetime import datetime, timedelta

import jwt
import pytest
from sqlalchemy import text

from test_cafe_wallet import ROOT, env as cafe_env, fund  # noqa: F401  (fixture reuse)
from test_console_tv import _load, tv as tv_v1, auth, vendor_token, emitted, running_tv_session, commands  # noqa: F401

pytestmark = pytest.mark.skipif(not os.getenv('CAFE_TEST_DATABASE_URL', '').startswith('postgresql'),
                                reason='PS TV tables need PostgreSQL (set CAFE_TEST_DATABASE_URL)')


def migrate(e):
    raw = e.db.engine.raw_connection()
    try:
        for _ in range(2):  # second run proves it is repeatable
            raw.cursor().execute((ROOT / 'sql/20261215_ps_tv.sql').read_text()); raw.commit()
    finally:
        raw.close()


@pytest.fixture
def tv(tv_v1, monkeypatch):
    e = tv_v1
    _load(monkeypatch, 'app.services.console_tv_settings', 'app/services/console_tv_settings.py')
    # staff_token() below makes up a staff member; live access is covered in test_live_staff_access.py.
    monkeypatch.setattr(e.rbac, 'claims_permissions', lambda claims, vendor_id: claims['staff']['permissions'])
    with e.app.app_context():
        migrate(e)
    return e


def staff_token(e, role, vendor_id=1, permissions=('tv.manage', 'dashboard.view')):
    now = datetime.utcnow()
    return jwt.encode({'sub': 'staff-7', 'scope': 'vendor_access', 'type': 'access', 'vendor_id': vendor_id,
                       'staff': {'id': 7, 'name': 'Riya', 'role': role, 'permissions': list(permissions)},
                       'iat': now, 'exp': now + timedelta(minutes=5)}, e.app.config['JWT_SECRET_KEY'], algorithm='HS256')


def claim(e, **caps):
    """The TV reports v2 capabilities on its heartbeat."""
    beat = e.client.post('/api/kiosk/device/heartbeat', headers=auth('agent-secret'),
                         json={'appVersion': '1.0.0', 'controlCapabilities': caps})
    assert beat.status_code == 200, beat.json
    return beat.json


def owner(e):
    return auth(vendor_token(e))


def send(e, body, headers=None, device=1):
    return e.client.post(f'/api/vendors/1/console-devices/{device}/commands', headers=headers or owner(e), json=body)


def test_v1_behaviour_until_the_ps_tv_migration_runs(tv_v1):
    e = tv_v1
    with e.app.app_context():
        assert e.client.get('/api/vendors/1/console-devices/settings', headers=owner(e)).status_code == 503
        refused = send(e, {'commandType': 'SHOW_MESSAGE', 'params': {'text': 'hi'}})
        assert refused.status_code == 503 and refused.json['code'] == 'ps_tv_migration_required'
        maint = send(e, {'commandType': 'UNLOCK', 'maintenanceMinutes': 10})
        assert maint.status_code == 503 and maint.json['code'] == 'ps_tv_migration_required'
        state = e.client.get('/api/kiosk/device/state', headers=auth('agent-secret')).json
        assert 'settingsVersion' not in state and state['display']['maintenance']['active'] is False
        listing = e.client.get('/api/vendors/1/console-devices', headers=owner(e)).json
        assert listing['features'] == {'psTvV2': False, 'fleet': False} and 'commandTypes' not in listing
        # A v2 heartbeat is still accepted by a v1 server.
        assert claim(e, showMessage=True)['ok'] is True


def test_settings_are_validated_versioned_role_gated_and_pushed_to_tvs(tv):
    e = tv
    with e.app.app_context():
        doc = e.client.get('/api/vendors/1/console-devices/settings', headers=owner(e)).json
        assert doc['settingsVersion'] == 0 and doc['settings']['warnings']['minutes_before_end'] == [5, 1]
        assert e.client.get('/api/vendors/1/console-devices/settings', headers=auth(vendor_token(e, 2))).status_code == 403
        staff = e.client.put('/api/vendors/1/console-devices/settings', headers=auth(staff_token(e, 'staff')),
                             json={'lock_screen': {'message': 'Hi'}})
        assert staff.status_code == 403 and staff.json['code'] == 'role_not_allowed'
        bad = e.client.put('/api/vendors/1/console-devices/settings', headers=owner(e), json={'volume': {'max_level': 500}})
        assert bad.status_code == 400 and bad.json['code'] == 'invalid_max_level'
        assert e.client.put('/api/vendors/1/console-devices/settings', headers=owner(e),
                            json={'lock_screen': {'image_urls': ['http://insecure']}}).status_code == 400
        assert e.client.put('/api/vendors/1/console-devices/settings', headers=owner(e),
                            json={'nope': {}}).json['code'] == 'unknown_settings_section'
        saved = e.client.put('/api/vendors/1/console-devices/settings', headers=auth(staff_token(e, 'manager')),
                             json={'lock_screen': {'message': 'Book the next slot at the desk'},
                                   'warnings': {'minutes_before_end': [1, 10, 5, 5]}})
        assert saved.status_code == 200, saved.json
        assert saved.json['settingsVersion'] == 1
        assert saved.json['settings']['warnings']['minutes_before_end'] == [10, 5, 1]
        assert saved.json['settings']['lock_screen']['show_booking_qr'] is True  # untouched keys keep defaults
        pushed = emitted(e, 'device.settings.updated', 'device_1')
        assert pushed and pushed[-1]['settingsVersion'] == 1 and pushed[-1]['v'] == 1
        assert not emitted(e, 'device.settings.updated', 'device_2')  # the PC link is not a TV
        device = e.client.get('/api/kiosk/device/settings', headers=auth('agent-secret')).json
        assert device['settingsVersion'] == 1 and device['settings']['lock_screen']['message'] == 'Book the next slot at the desk'
        assert e.client.get('/api/kiosk/device/settings', headers=auth('agent-other')).status_code == 403
        assert e.client.get('/api/kiosk/device/state', headers=auth('agent-secret')).json['settingsVersion'] == 1
        assert e.client.put('/api/vendors/1/console-devices/settings', headers=owner(e),
                            json={'maintenance': {'default_minutes': 60, 'max_minutes': 30}}).json['code'] == 'maintenance_default_above_max'


def test_v2_commands_need_the_claimed_capability_and_the_right_role(tv):
    e = tv
    with e.app.app_context():
        refused = send(e, {'commandType': 'SHOW_MESSAGE', 'params': {'text': 'Your friend is here'}})
        assert refused.status_code == 409 and refused.json['code'] == 'capability_not_supported'
        claim(e, showMessage=True, volumeControl=True, consolePower=True, tvReboot=True, appUpdate=True)
        assert send(e, {'commandType': 'SHOW_MESSAGE', 'params': {'text': ''}}).json['code'] == 'invalid_message_text'
        assert send(e, {'commandType': 'SHOW_MESSAGE', 'params': {'text': 'x', 'seconds': 500}}).json['code'] == 'invalid_message_seconds'
        message = send(e, {'commandType': 'SHOW_MESSAGE', 'params': {'text': 'Your friend is here', 'seconds': 20}},
                       headers=auth(staff_token(e, 'staff')))
        assert message.status_code == 202, message.json
        assert message.json['type'] == 'device.message.requested' and message.json['params'] == {'text': 'Your friend is here', 'seconds': 20}
        assert emitted(e, 'device.message.requested', 'device_1')[-1]['commandId'] == message.json['commandId']
        done = e.client.post(f"/api/kiosk/device/commands/{message.json['commandId']}/result", headers=auth('agent-secret'),
                             json={'status': 'SUCCEEDED'})
        assert done.status_code == 200
        listing = e.client.get('/api/vendors/1/console-devices', headers=owner(e)).json
        tv_station = next(s for s in listing['stations'] if s['stationId'] == 1)
        assert tv_station['device']['capabilityVerification']['showMessage']['status'] == 'DEVICE_REPORTED_SUCCESS'
        assert listing['features']['psTvV2'] is True and 'REBOOT_TV' in listing['commandTypes']
        volume = send(e, {'commandType': 'SET_VOLUME', 'params': {'level': 30, 'muted': False}})
        assert volume.status_code == 202 and volume.json['params'] == {'level': 30, 'muted': False}
        assert send(e, {'commandType': 'SET_VOLUME', 'params': {}}).json['code'] == 'invalid_volume'
        # A message never supersedes the display decision.
        lock = send(e, {'commandType': 'LOCK'}).json
        send(e, {'commandType': 'CONSOLE_STANDBY'})
        assert e.db.session.execute(text('SELECT command_status FROM device_commands WHERE id=:id'), {'id': lock['commandId']}).scalar() == 'PENDING'
        # Manager-only actions.
        staff = send(e, {'commandType': 'REBOOT_TV'}, headers=auth(staff_token(e, 'staff')))
        assert staff.status_code == 403 and staff.json['code'] == 'role_not_allowed'
        reboot = send(e, {'commandType': 'REBOOT_TV'}, headers=auth(staff_token(e, 'manager')))
        assert reboot.status_code == 202
        ttl = e.db.session.execute(text('SELECT expires_at - issued_at FROM device_commands WHERE id=:id'), {'id': reboot.json['commandId']}).scalar()
        assert ttl.total_seconds() == 300
        # Screen power was never claimed.
        assert send(e, {'commandType': 'SCREEN_OFF'}).json['code'] == 'capability_not_supported'


def test_app_update_uses_the_configured_release(tv):
    e = tv
    with e.app.app_context():
        claim(e, appUpdate=True)
        assert send(e, {'commandType': 'UPDATE_APP'}).json['code'] == 'tv_app_release_not_configured'
        e.app.config.update(CONSOLE_TV_APP_VERSION='1.2.0', CONSOLE_TV_APP_MIN_VERSION='1.1.0',
                            CONSOLE_TV_APK_URL='https://downloads.example/pstv-1.2.0.apk', CONSOLE_TV_APK_SHA256='AB' * 32)
        info = e.client.get('/api/vendors/1/console-devices/app', headers=owner(e)).json
        assert info['latestVersion'] == '1.2.0' and info['sha256'] == 'ab' * 32
        state = e.client.get('/api/kiosk/device/state', headers=auth('agent-secret')).json
        assert state['app']['currentVersion'] == '1.0.0' and state['app']['updateAvailable'] is True and state['app']['updateRequired'] is True
        update = send(e, {'commandType': 'UPDATE_APP'}, headers=auth(staff_token(e, 'manager')))
        assert update.status_code == 202
        assert update.json['params'] == {'version': '1.2.0', 'url': 'https://downloads.example/pstv-1.2.0.apk', 'sha256': 'ab' * 32}


def test_maintenance_unlock_is_manager_only_bounded_and_relocks_by_itself(tv):
    e = tv
    with e.app.app_context():
        staff = send(e, {'commandType': 'UNLOCK', 'maintenanceMinutes': 10}, headers=auth(staff_token(e, 'staff')))
        assert staff.status_code == 403
        assert send(e, {'commandType': 'UNLOCK', 'maintenanceMinutes': 500}).json['code'] == 'invalid_maintenance_minutes'
        assert send(e, {'commandType': 'UNLOCK'}).json['code'] == 'session_not_authorized'  # still no plain unlock
        unlock = send(e, {'commandType': 'UNLOCK', 'maintenanceMinutes': 10}, headers=auth(staff_token(e, 'manager')))
        assert unlock.status_code == 202, unlock.json
        assert unlock.json['reason'] == 'maintenance' and unlock.json['params']['maintenance'] is True and unlock.json['params']['until']
        result = e.client.post(f"/api/kiosk/device/commands/{unlock.json['commandId']}/result", headers=auth('agent-secret'),
                               json={'status': 'SUCCEEDED', 'observedInput': 'HDMI_1'}).json
        assert result['followUpCommands'] == []  # no stale-unlock relock during maintenance
        state = e.client.get('/api/kiosk/device/state', headers=auth('agent-secret')).json
        assert state['display']['security'] == 'MAINTENANCE' and state['display']['maintenance']['active'] is True
        # Time runs out: the worker sweep sends LOCK.
        e.db.session.execute(text("UPDATE console_link_sessions SET maintenance_until=now()-interval '1 second' WHERE id=1"))
        e.db.session.commit()
        e.engine.tick()
        last = commands(e)[-1]
        assert last['command_type'] == 'LOCK' and last['reason'] == 'maintenance_ended'
        assert emitted(e, 'device.lock.requested', 'device_1')[-1]['reason'] == 'maintenance_ended'
        state = e.client.get('/api/kiosk/device/state', headers=auth('agent-secret')).json
        assert state['display']['maintenance']['active'] is False and state['display']['security'] == 'NOT_SECURE'
        # A staff LOCK also ends maintenance at once.
        send(e, {'commandType': 'UNLOCK', 'maintenanceMinutes': 5})
        send(e, {'commandType': 'LOCK'})
        assert e.db.session.execute(text('SELECT maintenance_until FROM console_link_sessions WHERE id=1')).scalar() is None
        types_ = {x['type'] for x in e.client.get('/api/vendors/1/console-devices/1/events', headers=owner(e)).json['events']}
        assert {'device.maintenance.started', 'device.maintenance.ended'} <= types_


def test_maintenance_is_refused_while_a_paid_session_runs_and_a_session_start_ends_it(tv):
    e = tv
    with e.app.app_context():
        send(e, {'commandType': 'UNLOCK', 'maintenanceMinutes': 30})
        row, qr = running_tv_session(e)
        e.engine.dispatch()
        assert e.db.session.execute(text('SELECT maintenance_until FROM console_link_sessions WHERE id=1')).scalar() is None
        busy = send(e, {'commandType': 'UNLOCK', 'maintenanceMinutes': 5})
        assert busy.status_code == 409 and busy.json['code'] == 'session_running'


def test_bulk_commands_are_per_tv_and_cafe_scoped(tv):
    e = tv
    with e.app.app_context():
        result = e.client.post('/api/vendors/1/console-devices/commands', headers=owner(e),
                               json={'commandType': 'LOCK', 'deviceIds': [1, 2, 99]})
        assert result.status_code == 202
        by_id = {r['deviceId']: r for r in result.json['results']}
        assert by_id[1]['ok'] is True and by_id[2]['code'] == 'console_tv_required' and by_id[99]['code'] == 'device_not_found'
        assert result.json['sent'] == 1 and result.json['refused'] == 2
        everyone = e.client.post('/api/vendors/1/console-devices/commands', headers=owner(e),
                                 json={'commandType': 'SHOW_MESSAGE', 'deviceIds': 'all', 'params': {'text': 'Closing in 15 minutes'}})
        assert everyone.json['results'] == [{'deviceId': 1, 'ok': False, 'code': 'capability_not_supported'}]
        assert e.client.post('/api/vendors/1/console-devices/commands', headers=owner(e),
                             json={'commandType': 'HDMI_TEST', 'deviceIds': 'all'}).json['code'] == 'invalid_command_type'
        assert e.client.post('/api/vendors/1/console-devices/commands', headers=auth(vendor_token(e, 2)),
                             json={'commandType': 'LOCK', 'deviceIds': [1]}).status_code == 403


def test_heartbeat_v2_health_and_cafe_activity(tv):
    e = tv
    with e.app.app_context():
        bad = e.client.post('/api/kiosk/device/heartbeat', headers=auth('agent-secret'), json={'consolePower': 'MAYBE'})
        assert bad.status_code == 400
        assert e.client.post('/api/kiosk/device/heartbeat', headers=auth('agent-secret'), json={'volume': 101}).status_code == 400
        beat = e.client.post('/api/kiosk/device/heartbeat', headers=auth('agent-secret'),
                             json={'appVersion': '1.0.0', 'consolePower': 'STANDBY', 'consoleName': 'PS5', 'hdmiSignal': False,
                                   'screenOn': True, 'volume': 22, 'muted': False, 'settingsVersion': 0}).json
        health = beat['device']['heartbeat']
        assert health['consolePower'] == 'STANDBY' and health['consoleName'] == 'PS5' and health['volume'] == 22
        send(e, {'commandType': 'LOCK'})
        activity = e.client.get('/api/vendors/1/console-devices/events?limit=50', headers=owner(e)).json
        kinds = [x['type'] for x in activity['events']]
        assert 'device.command.requested' in kinds and 'device.online' in kinds
        first = activity['events'][0]
        assert first['stationName'] == 'Lounge PS5' and first['consoleType'] == 'PS5' and 'session' not in first['payload']
        page = e.client.get(f"/api/vendors/1/console-devices/events?limit=1", headers=owner(e)).json
        older = e.client.get(f"/api/vendors/1/console-devices/events?limit=50&before={page['nextBefore']}", headers=owner(e)).json
        assert all(x['id'] < page['nextBefore'] for x in older['events'])
        assert e.client.get('/api/vendors/1/console-devices/events?deviceId=x', headers=owner(e)).status_code == 400
        assert e.client.get('/api/vendors/1/console-devices/events', headers=auth(vendor_token(e, 2))).status_code == 403


RELEASES = '''CREATE TABLE IF NOT EXISTS console_tv_releases (id bigserial PRIMARY KEY, version varchar(40) UNIQUE NOT NULL,
  download_url text NOT NULL, sha256 char(64), size_bytes bigint, notes text NOT NULL DEFAULT '', status varchar(12) NOT NULL DEFAULT 'draft',
  is_current boolean NOT NULL DEFAULT false, required boolean NOT NULL DEFAULT false, auto_update boolean NOT NULL DEFAULT true,
  published_at timestamptz)'''


def test_super_admin_release_drives_app_info_and_idle_auto_update(tv):
    e = tv
    with e.app.app_context():
        try:
            e.db.session.execute(text(RELEASES))
            e.db.session.execute(text("""INSERT INTO console_tv_releases (version, download_url, sha256, size_bytes, notes, status, is_current, required, auto_update, published_at)
                VALUES ('1.0.0','https://cdn.example/pstv-1.0.0.apk',repeat('a',64),10,'','published',false,true,true,now()),
                       ('1.3.0','https://cdn.example/pstv-1.3.0.apk',repeat('b',64),20,'Faster lock','published',true,false,true,now()),
                       ('1.4.0','https://cdn.example/pstv-1.4.0.apk',repeat('c',64),20,'','draft',false,true,true,NULL)"""))
            e.db.session.commit()
            e.app.config.update(CONSOLE_TV_APP_VERSION='9.9.9', CONSOLE_TV_APK_URL='https://env.example/old.apk')
            info = e.client.get('/api/vendors/1/console-devices/app', headers=owner(e)).json
            assert info['source'] == 'super_admin' and info['latestVersion'] == '1.3.0' and info['minVersion'] == '1.0.0'
            assert info['notes'] == 'Faster lock' and info['sha256'] == 'b' * 64 and info['downloadUrl'].endswith('1.3.0.apk')
            # A TV that can update, idle and behind: it is told to update once.
            beat = claim(e, appUpdate=True)
            assert beat['app']['updateAvailable'] is True and beat['app']['updateRequired'] is False
            sent = emitted(e, 'device.app_update.requested', 'device_1')
            assert len(sent) == 1 and sent[0]['reason'] == 'auto_update'
            assert sent[0]['params'] == {'version': '1.3.0', 'url': 'https://cdn.example/pstv-1.3.0.apk', 'sha256': 'b' * 64}
            claim(e, appUpdate=True)
            assert len(emitted(e, 'device.app_update.requested', 'device_1')) == 1  # once per version per day
            # Auto update off and not required: nothing is pushed, staff can still send it.
            e.db.session.execute(text("UPDATE console_tv_releases SET auto_update=false"))
            e.db.session.execute(text("DELETE FROM device_commands WHERE command_type='UPDATE_APP'"))
            e.db.session.commit()
            claim(e, appUpdate=True)
            assert len(emitted(e, 'device.app_update.requested', 'device_1')) == 1
            # Below the minimum: pushed even with auto update off, but never during a paid session.
            e.db.session.execute(text("UPDATE console_tv_releases SET required=true WHERE version='1.3.0'"))
            e.db.session.commit()
            row, qr = running_tv_session(e)
            e.engine.dispatch()
            assert claim(e, appUpdate=True)['app']['updateRequired'] is True
            assert len(emitted(e, 'device.app_update.requested', 'device_1')) == 1
            e.engine.finish(e.engine.lock_row(row.id)); e.db.session.commit()
            claim(e, appUpdate=True)
            assert len(emitted(e, 'device.app_update.requested', 'device_1')) == 2
        finally:
            e.db.session.rollback()
            e.db.session.execute(text('DROP TABLE IF EXISTS console_tv_releases'))
            e.db.session.commit()


def test_tv_booking_qr_names_the_station_by_console_type(tv, monkeypatch):
    """The TV's lock-screen QR must not call a PS5 station "PC 1" when it has no model name."""
    e = tv
    # The fixture's Console model maps only id/vendor/number; the real one maps console_type too.
    monkeypatch.setattr(sys.modules['app.models.console'].Console, 'console_type', 'ps5', raising=False)
    qr = e.client.post('/api/cafe/agent/qr', headers=auth('agent-secret'), json={})
    assert qr.status_code == 200, qr.json
    assert qr.json['console_name'] == 'PS5 1'


def test_google_play_release_is_offered_but_never_pushed_as_a_file(tv):
    e = tv
    play = 'https://play.google.com/store/apps/details?id=com.hashforgamers.pstv'
    with e.app.app_context():
        try:
            e.db.session.execute(text(RELEASES))
            e.db.session.execute(text("""INSERT INTO console_tv_releases (version, download_url, status, is_current, required, published_at)
                VALUES ('1.3.0',:u,'published',true,true,now())"""), {'u': play})
            e.db.session.commit()
            info = e.client.get('/api/vendors/1/console-devices/app', headers=owner(e)).json
            assert info['latestVersion'] == '1.3.0' and info['downloadUrl'] == play and info['store'] == 'google_play'
            assert claim(e, appUpdate=True)['app']['updateRequired'] is True
            assert not emitted(e, 'device.app_update.requested', 'device_1')
            assert send(e, {'commandType': 'UPDATE_APP'}, headers=auth(staff_token(e, 'manager'))).json['code'] == 'tv_app_updates_from_google_play'
        finally:
            e.db.session.rollback()
            e.db.session.execute(text('DROP TABLE IF EXISTS console_tv_releases'))
            e.db.session.commit()
