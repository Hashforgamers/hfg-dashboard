"""PS TV fleet (sql/20261224_ps_tv_fleet.sql) against real PostgreSQL.

Same environment as tests/test_arena_tv.py: real session engine, prices, commands and
alerts. Only Socket.IO is a recording Mock.
"""
import os
import sys
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from test_cafe_wallet import ROOT, env as cafe_env  # noqa: F401  (fixture reuse)
from test_console_tv import tv as tv_v1, auth, vendor_token, emitted, running_tv_session  # noqa: F401
from test_ps_tv import tv as ps_tv, staff_token, owner, claim  # noqa: F401
from test_arena_tv import bare, e as arena, beat, get, sql, alerts, TV  # noqa: F401
from test_session_end_decision import ACTOR, booking_runtime, clock, ed, get as runtime, next_booking, se

pytestmark = pytest.mark.skipif(not os.getenv('CAFE_TEST_DATABASE_URL', '').startswith('postgresql'),
                                reason='PS TV tables need PostgreSQL (set CAFE_TEST_DATABASE_URL)')
BASE = '/api/vendors/1/console-devices'
CAPS = {'appUpdate': True, 'appRestart': True, 'tvReboot': True, 'sendReport': True, 'volumeControl': True, 'showMessage': True}


@pytest.fixture
def f(arena):
    raw = arena.db.engine.raw_connection()
    try:
        for _ in range(2):  # second run proves it is repeatable
            raw.cursor().execute((ROOT / 'sql/20261224_ps_tv_fleet.sql').read_text()); raw.commit()
    finally:
        raw.close()
    return arena


def call(e, method, path, body=None, headers=None, code=200):
    response = getattr(e.client, method)(path, json=body, headers=headers or owner(e))
    assert response.status_code == code, (path, response.status_code, response.json)
    return response.json


def send(e, kind, code=202, **body):
    return call(e, 'post', f'{BASE}/1/commands', dict({'commandType': kind}, **body), code=code)


def go_offline(e):
    sql(e, "UPDATE console_link_sessions SET last_heartbeat_at=now() - interval '10 minutes' WHERE id=1")


def card(e):
    return next(s for s in get(e, BASE, owner(e))['stations'] if s['stationId'] == 1)


def result(e, command_id, code=200, **body):
    return call(e, 'post', f'/api/kiosk/device/commands/{command_id}/result', body, TV, code)


def row_of(e, command_id):
    return sql(e, 'SELECT * FROM device_commands WHERE id=:id', id=command_id)[0]


# ------------------------------------------------------------- before the migration

def test_old_behaviour_until_the_migration_runs(arena):
    e = arena
    state = claim(e, **CAPS)
    assert state['features'] == {'commandProgress': False, 'commandCancel': False, 'reports': False, 'controllers': False}
    go_offline(e)
    command = send(e, 'RESTART_APP')
    row = row_of(e, command['command']['commandId'] if 'command' in command else command['commandId'])
    assert (row['expires_at'] - row['issued_at']).total_seconds() == 120
    assert send(e, 'SEND_REPORT', code=503)['code'] == 'ps_tv_fleet_migration_required'
    call(e, 'post', '/api/kiosk/device/report', {}, TV, 503)
    call(e, 'get', f'{BASE}/station-settings', code=503)
    assert beat(e, controllers=[{'id': 'a', 'connection': 'USB'}]).status_code == 200
    assert beat(e, controllers=[], hdmiSignal=True).status_code == 200
    assert alerts(e) == [] and card(e)['actions'] == []


# ------------------------------------------------------------- actions that wait

def command_id(answer):
    return (answer.get('command') or answer)['commandId']


def test_an_action_for_an_offline_tv_waits_and_is_then_given_normal_time(f):
    e = f
    claim(e, **CAPS); go_offline(e)
    first, second = command_id(send(e, 'RESTART_APP')), command_id(send(e, 'RESTART_APP'))
    assert row_of(e, first)['command_status'] == 'SUPERSEDED'
    row = row_of(e, second)
    assert row['queued'] and (row['expires_at'] - row['issued_at']).total_seconds() == 24 * 3600
    waiting = card(e)['actions']
    assert [(a['commandId'], a['waiting'], a['waitsForIdle']) for a in waiting] == [(second, True, True)]
    message = command_id(send(e, 'SHOW_MESSAGE', params={'text': 'Hi'}))
    assert not row_of(e, message)['queued']

    back = beat(e).json
    assert second in [c['commandId'] for c in back['pendingCommands']]
    row = row_of(e, second)
    assert row['delivered_at'] and (row['expires_at'] - row['delivered_at']).total_seconds() == 120
    assert card(e)['actions'][0]['waiting'] is False
    assert result(e, second, status='SUCCEEDED')['commandStatus'] == 'SUCCEEDED'
    assert beat(e).json['pendingCommands'] == [] or second not in [c['commandId'] for c in beat(e).json['pendingCommands']]


def test_a_waiting_restart_never_interrupts_a_paid_session(f):
    e = f
    row, _ = running_tv_session(e)
    claim(e, **CAPS); go_offline(e)
    restart, volume = command_id(send(e, 'RESTART_APP')), command_id(send(e, 'SET_VOLUME', params={'level': 20}))
    ids = [c['commandId'] for c in beat(e).json['pendingCommands']]
    assert volume in ids and restart not in ids
    row = e.db.session.get(type(row), row.id); row.ended_at = datetime.utcnow(); e.db.session.commit()
    assert restart in [c['commandId'] for c in beat(e).json['pendingCommands']]


def test_progress_keeps_a_slow_update_alive_and_cancel_stops_it(f):
    e = f
    claim(e, **CAPS)
    cid = command_id(send(e, 'RESTART_APP'))
    sql(e, "UPDATE device_commands SET expires_at=now() + interval '5 seconds' WHERE id=:id", id=cid)
    assert result(e, cid, status='RUNNING', progress=45, detail='Downloading')['running'] is True
    action = card(e)['actions'][0]
    assert (action['progress'], action['detail'], action['received']) == (45, 'Downloading', True)
    left = row_of(e, cid)['expires_at'] - e.tv.utcnow()
    assert left > timedelta(seconds=100)
    assert result(e, cid, 400, status='RUNNING', progress=101)['code'] == 'invalid_progress'

    path = f'{BASE}/1/commands/{cid}/cancel'
    assert call(e, 'post', path)['commandStatus'] == 'CANCELLED'
    assert call(e, 'post', path)['duplicate'] is True
    assert emitted(e, 'device.command.cancelled', 'device_1')[-1]['commandId'] == cid
    assert result(e, cid, 409, status='RUNNING', progress=50)['code'] == 'command_cancelled'
    assert card(e)['actions'] == []


def test_cancel_is_limited(f):
    e = f
    claim(e, **CAPS)
    lock = command_id(send(e, 'LOCK'))
    assert call(e, 'post', f'{BASE}/1/commands/{lock}/cancel', code=409)['code'] == 'command_not_cancellable'
    reboot = command_id(send(e, 'REBOOT_TV'))
    staff = auth(staff_token(e, 'staff'))
    assert call(e, 'post', f'{BASE}/1/commands/{reboot}/cancel', headers=staff, code=403)['code'] == 'role_not_allowed'
    call(e, 'post', f'/api/vendors/2/console-devices/1/commands/{reboot}/cancel', headers=auth(vendor_token(e, 2)), code=404)
    result(e, reboot, status='SUCCEEDED')
    assert call(e, 'post', f'{BASE}/1/commands/{reboot}/cancel', code=409)['code'] == 'command_already_finished'
    call(e, 'post', f'{BASE}/1/commands/{uuid.uuid4()}/cancel', code=404)


# ------------------------------------------------------------- settings for one TV

def test_one_tv_can_differ_and_its_version_only_goes_up(f):
    e = f
    path, device = f'{BASE}/station-settings', '/api/kiosk/device/settings'
    before = get(e, device)['settingsVersion']
    saved = call(e, 'put', path, {'stationIds': [1], 'set': {'volume': {'lock_screen_level': 40}, 'lock_screen': {'message': 'VIP room'}}})
    assert saved['stations']['1']['overrides'] == {'volume': {'lock_screen_level': 40}, 'lock_screen': {'message': 'VIP room'}}
    doc = get(e, device)
    assert doc['settings']['volume'] == {'lock_screen_level': 40, 'max_level': 100} and doc['settingsVersion'] > before
    assert emitted(e, 'device.settings.updated', 'device_1')[-1]['settingsVersion'] == doc['settingsVersion']
    assert beat(e).json['settingsVersion'] == doc['settingsVersion'] and card(e)['ownSettings'] == ['lock_screen', 'volume']

    call(e, 'put', f'{BASE}/settings', {'volume': {'lock_screen_level': 5, 'max_level': 60}})
    after = get(e, device)
    assert after['settings']['volume'] == {'lock_screen_level': 40, 'max_level': 60} and after['settingsVersion'] > doc['settingsVersion']

    call(e, 'put', path, {'stationIds': [1], 'clear': 'all'})
    last = get(e, device)
    assert last['settings']['volume']['lock_screen_level'] == 5 and last['settingsVersion'] > after['settingsVersion']
    assert get(e, path, owner(e))['stations'] == {}

    call(e, 'post', f'{BASE}/1/reassign', {'consoleId': 3})
    assert get(e, device)['settingsVersion'] > last['settingsVersion']


def test_station_settings_are_checked(f):
    e, path = f, f'{BASE}/station-settings'
    good = {'volume': {'lock_screen_level': 1}}
    for body, status, code in [
            ({'stationIds': [], 'set': good}, 400, 'invalid_station_ids'),
            ({'stationIds': [4], 'set': good}, 403, 'console_mismatch'),
            ({'stationIds': [1]}, 400, 'nothing_to_change'),
            ({'stationIds': [1], 'set': {'maintenance': {'max_minutes': 30}}}, 400, 'setting_is_cafe_wide'),
            ({'stationIds': [1], 'set': {'volume': {'lock_screen_level': 101}}}, 400, 'invalid_lock_screen_level'),
            ({'stationIds': [1], 'clear': ['staff_menu.enabled']}, 400, 'unknown_setting')]:
        assert call(e, 'put', path, body, code=status)['code'] == code
    call(e, 'put', path, {'stationIds': [1], 'set': good}, auth(staff_token(e, 'staff')), 403)


# ------------------------------------------------------------- reports, offline reason

def test_report_on_request_is_stored_without_tokens(f):
    e = f
    claim(e, **CAPS)
    cid = command_id(send(e, 'SEND_REPORT'))
    call(e, 'post', '/api/kiosk/device/report', {
        'commandId': cid, 'app': {'version': '1.4.0', 'deviceToken': 'agent-secret'}, 'network': {'type': 'wifi', 'signalDbm': -71},
        'errors': [{'at': '2026-12-22T10:00:00Z', 'message': 'Authorization: Bearer agent-secret'}],
        'log': 'start\nPOST /x token=agent-secret ok\nend'}, TV, 201)
    reports = call(e, 'get', f'{BASE}/1/reports')['reports']
    assert len(reports) == 1 and reports[0]['requested'] and reports[0]['report']['network']['signalDbm'] == -71
    assert 'agent-secret' not in str(reports) and 'end' in reports[0]['log']
    assert call(e, 'post', '/api/kiosk/device/report', {'network': []}, TV, 400)['code'] == 'invalid_network'
    call(e, 'post', '/api/kiosk/device/report', {'commandId': str(uuid.uuid4())}, TV, 403)
    assert call(e, 'post', '/api/kiosk/device/report', {'app': {'x': 'y' * 70000}}, TV, 413)['code'] == 'report_too_large'
    call(e, 'get', f'/api/vendors/2/console-devices/1/reports', headers=auth(vendor_token(e, 2)), code=404)


def test_offline_reason(f):
    e = f
    beat(e)
    assert card(e)['offlineReason'] is None
    assert call(e, 'post', '/api/kiosk/device/goodbye', {'reason': 'NOPE'}, TV, 400)['code'] == 'invalid_goodbye_reason'
    call(e, 'post', '/api/kiosk/device/goodbye', {'reason': 'POWER_OFF'}, TV)
    station = card(e)
    assert station['device']['online'] is False and station['offlineReason']['code'] == 'POWER_OFF'
    beat(e)
    assert card(e)['device']['online'] is True and card(e)['offlineReason'] is None

    link = lambda: e.tv.link_by_id(1)
    go_offline(e)
    now, seen = e.tv.utcnow(), link()['last_heartbeat_at']
    assert e.tv.offline_reason(link(), [now], now)['code'] == 'THIS_TV'
    assert e.tv.offline_reason(link(), [seen + timedelta(seconds=20)], now)['code'] == 'CAFE_INTERNET'
    assert e.tv.offline_reason(link(), [], now)['code'] == 'UNKNOWN'


# ------------------------------------------------------------- front desk alerts

PAD = {'id': 'pad-1', 'name': 'DualSense', 'connection': 'USB', 'batteryPercent': 80}
BT = {'id': 'pad-2', 'name': 'Xbox pad', 'connection': 'BLUETOOTH'}


def kinds(e):
    return sorted(a['type'] for a in alerts(e))


def test_controller_plugged_and_unplugged(f):
    e = f
    beat(e, controllers=[PAD, BT])
    assert emitted(e, 'tv.controller.changed') == []  # a first report is a starting point
    beat(e, controllers=[PAD])
    assert kinds(e) == []  # an idle Bluetooth controller going to sleep is normal
    beat(e, controllers=[])
    alert = alerts(e)[0]
    assert alert['type'] == 'CONTROLLER_DISCONNECTED' and alert['detail'] == 'DualSense (nobody is playing here)'
    beat(e, controllers=[])
    assert len(alerts(e)) == 1
    assert [i['code'] for i in card(e)['issues']] == ['CONTROLLER_DISCONNECTED']
    beat(e, controllers=[PAD])
    assert kinds(e) == []
    notices = emitted(e, 'tv.controller.changed', 'vendor_1')
    assert [(n['name'], n['connected']) for n in notices] == [('Xbox pad', False), ('DualSense', False), ('DualSense', True)]

    running_tv_session(e)
    beat(e, controllers=[PAD, BT]); beat(e, controllers=[PAD])
    assert alerts(e)[0]['detail'] == 'Xbox pad'
    # Closed by staff: not raised again for the same controller, but a second one is.
    call(e, 'post', f"/api/dashboard/tv-alerts/{alerts(e)[0]['id']}/resolve")
    beat(e, controllers=[PAD])
    assert kinds(e) == []
    beat(e, controllers=[])
    assert alerts(e)[0]['detail'] == 'Xbox pad, DualSense'
    for wrong in ({}, [{'id': 'x'}], [{'id': '', 'connection': 'USB'}], [PAD] * 9):
        assert beat(e, controllers=wrong).json['code'] == 'invalid_controllers'


def test_controller_alerts_can_be_turned_off(f):
    e = f
    call(e, 'put', f'{BASE}/settings', {'alerts': {'controller': False}})
    beat(e, controllers=[PAD]); beat(e, controllers=[])
    assert kinds(e) == [] and emitted(e, 'tv.controller.changed') == []


def backdate(e, field, minutes):
    at = e.tv.iso(e.tv.utcnow() - timedelta(minutes=minutes))
    sql(e, "UPDATE console_link_sessions SET last_heartbeat=jsonb_set(last_heartbeat, ARRAY[:f], to_jsonb(CAST(:t AS text))) WHERE id=1", f=field, t=at)


def test_no_picture_during_a_paid_session(f):
    e = f
    running_tv_session(e)
    beat(e, hdmiSignal=False)
    assert kinds(e) == []
    backdate(e, 'noPictureSince', 2); beat(e, hdmiSignal=False)
    assert kinds(e) == ['CONSOLE_NO_PICTURE']
    beat(e, hdmiSignal=True)
    assert kinds(e) == []


def test_console_on_without_a_paid_session(f):
    e = f
    beat(e, consolePower='ON'); backdate(e, 'consoleOnSince', 10); beat(e, consolePower='ON')
    assert kinds(e) == []
    backdate(e, 'consoleOnSince', 16); beat(e, consolePower='ON')
    assert kinds(e) == ['CONSOLE_ON_UNPAID']
    beat(e, consolePower='STANDBY', hdmiSignal=True)
    assert kinds(e) == []
    # A TV that was away for an hour does not know the console was on all along.
    beat(e, hdmiSignal=True); backdate(e, 'consoleOnSince', 60); go_offline(e); beat(e, hdmiSignal=True)
    assert kinds(e) == []
    running_tv_session(e)
    beat(e, consolePower='ON')
    assert 'consoleOnSince' not in card(e)['device']['heartbeat']


# ------------------------------------------------------------- staff card at the end

def tick(e, monkeypatch, rid, when):
    clock(monkeypatch, when)
    monkeypatch.setattr(e.tv, 'expiry_due', lambda row, now: not row.ended_at and now >= row.reserved_until)
    se().tick()
    return runtime(e, rid)


@pytest.fixture
def booked(f, monkeypatch):
    f.db.session.execute(text('ALTER TABLE vendor_1_dashboard DROP COLUMN IF EXISTS user_id'))
    f.db.session.commit()
    rid, end, local_end = booking_runtime(f, monkeypatch, hold=None)
    return f, rid, end, local_end


def test_tv_card_opens_and_the_tv_still_locks_on_time(booked, monkeypatch):
    e, rid, end, _ = booked
    assert tick(e, monkeypatch, rid, end - timedelta(minutes=6)).end_decision in (None, {})
    revision = runtime(e, rid).revision
    row = tick(e, monkeypatch, rid, end - timedelta(minutes=4))
    assert row.end_decision['status'] == 'awaiting_staff' and row.end_decision['can_hold'] is False
    assert row.revision == revision
    sent = emitted(e, 'session.end_decision', 'vendor_1')[-1]
    assert sent['console_name'] == 'Lounge PS5' and sent['device_type'] == 'CONSOLE_TV' and 'TV locks' in sent['message']
    assert tick(e, monkeypatch, rid, end - timedelta(seconds=60)).status != 'staff_hold'
    row = tick(e, monkeypatch, rid, end + timedelta(seconds=2))
    assert row.ended_at == end and se().snapshot(row)['billing']['total_paise'] == 0


def test_tv_card_follows_the_cafe_setting(booked, monkeypatch):
    e, rid, end, _ = booked
    call(e, 'put', f'{BASE}/settings', {'session_end': {'staff_card': False}})
    assert not (tick(e, monkeypatch, rid, end - timedelta(minutes=4)).end_decision or {}).get('status')


def test_staff_extend_end_and_delay_on_a_tv(booked, monkeypatch):
    e, rid, end, local_end = booked
    next_booking(e, local_end, 10)
    tick(e, monkeypatch, rid, end - timedelta(minutes=4))
    CafeError = sys.modules['app.services.cafe_wallet_service'].CafeError
    lock = lambda: se().lock_row(rid, vendor_id=1)
    with pytest.raises(CafeError, match='Lounge PS5 has the next booking'):
        ed().staff_extend(lock(), {'minutes': 15, 'idempotency_key': 'tv-extend-1'}, ACTOR)
    e.db.session.rollback()
    assert ed().delay_next(lock(), {'minutes': 10, 'idempotency_key': 'tv-delay-1'}, ACTOR)['minutes'] == 10
    e.db.session.commit()
    ed().staff_extend(lock(), {'minutes': 15, 'idempotency_key': 'tv-extend-2'}, ACTOR); e.db.session.commit()
    row = runtime(e, rid)
    assert row.reserved_until == end + timedelta(minutes=15) and row.end_decision['status'] == 'extended'
    assert se().segments(row)[0].amount > 0
    se().dispatch()
    assert emitted(e, 'session.extended', 'device_1')
    ed().staff_end(lock(), {'idempotency_key': 'tv-end-1'}, ACTOR); e.db.session.commit()
    row = runtime(e, rid)
    assert 'The TV locks' in row.end_decision['message']
    row = tick(e, monkeypatch, rid, row.stop_at + timedelta(seconds=1))
    assert row.ended_at and not e.tv.active_runtime(1)


def test_no_action_after_the_tv_locked_itself(booked, monkeypatch):
    e, rid, end, _ = booked
    clock(monkeypatch, end + timedelta(seconds=1))
    CafeError = sys.modules['app.services.cafe_wallet_service'].CafeError
    with pytest.raises(CafeError, match='TV is locked'):
        ed().staff_extend(se().lock_row(rid, vendor_id=1), {'minutes': 15, 'idempotency_key': 'tv-late-1'}, ACTOR)


def test_a_cafe_can_hold_tvs_open_like_pcs(booked, monkeypatch):
    e, rid, end, _ = booked
    call(e, 'put', f'{BASE}/settings', {'session_end': {'hold_open': True}})
    row = tick(e, monkeypatch, rid, end - timedelta(minutes=4))
    assert row.end_decision['can_hold'] is True and 'the TV stays open' in row.end_decision['message']
    row.last_seen_at = end - timedelta(seconds=70); e.db.session.commit()
    row = tick(e, monkeypatch, rid, end - timedelta(seconds=60))
    assert row.status == 'staff_hold' and row.reserved_until == end + timedelta(minutes=10)
    assert emitted(e, 'session.extended', 'device_1')[-1]['session']['runtimeState'] == 'staff_hold'
    row = tick(e, monkeypatch, rid, end + timedelta(minutes=3))
    assert row.ended_at is None  # still playing while the desk decides
    row = tick(e, monkeypatch, rid, end + timedelta(minutes=10, seconds=2))
    assert row.ended_at == end + timedelta(minutes=10) and row.end_decision['status'] == 'ending'
    assert se().snapshot(row)['billing']['total_paise'] > 0
    assert emitted(e, 'device.lock.requested', 'device_1')


def test_the_hold_needs_the_staff_card(booked, monkeypatch):
    e, rid, end, _ = booked
    call(e, 'put', f'{BASE}/settings', {'session_end': {'hold_open': True, 'staff_card': False}})
    tick(e, monkeypatch, rid, end - timedelta(seconds=60))
    assert tick(e, monkeypatch, rid, end + timedelta(seconds=2)).ended_at == end
