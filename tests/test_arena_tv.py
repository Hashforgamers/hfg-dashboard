"""Arena TV APIs (sql/20261223_arena_tv.sql) against real PostgreSQL.

Same environment as tests/test_ps_tv.py. Only Socket.IO and the call to
hfg-booking are replaced; prices, sessions, commands and alerts are real.
"""
import json
import os
import re
import sys
import types
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text

from test_cafe_wallet import ROOT, env as cafe_env  # noqa: F401  (fixture reuse)
from test_console_tv import _load, tv as tv_v1, auth, vendor_token, emitted, running_tv_session, commands  # noqa: F401
from test_ps_tv import tv as ps_tv, staff_token, owner  # noqa: F401

pytestmark = pytest.mark.skipif(not os.getenv('CAFE_TEST_DATABASE_URL', '').startswith('postgresql'),
                                reason='Arena TV tables need PostgreSQL (set CAFE_TEST_DATABASE_URL)')
IST = ZoneInfo('Asia/Kolkata')
TV = {'Authorization': 'Bearer agent-secret'}


def sql(e, statement, **params):
    result = e.db.session.execute(text(statement), params)
    rows = result.mappings().all() if result.returns_rows else None
    e.db.session.commit()
    return rows


@pytest.fixture
def bare(ps_tv, monkeypatch):
    """Everything deployed, the new migration not run yet."""
    e = ps_tv
    e.requests = _load(monkeypatch, 'app.services.arena_tv_requests', 'app/services/arena_tv_requests.py')
    e.arena, e.alerts = sys.modules['app.services.arena_tv'], sys.modules['app.services.arena_tv_alerts']
    controller = _load(monkeypatch, 'app.controllers.arena_tv_controller', 'app/controllers/arena_tv_controller.py')
    e.app.register_blueprint(controller.bp_arena_tv)
    sys.modules['app.services.websocket_service'].BOOKING_HTTP_URL = 'https://booking.invalid'
    e.bill = []
    e.bill_answer = lambda: types.SimpleNamespace(status_code=200, json=lambda: {})

    def post(url, **kwargs):
        e.bill.append((url, kwargs))
        return e.bill_answer()
    monkeypatch.setattr(e.requests.requests, 'post', post)
    with e.app.app_context():
        sql(e, '''ALTER TABLE vendor_1_dashboard ADD COLUMN IF NOT EXISTS user_id integer;
            ALTER TABLE extra_service_categories ADD COLUMN IF NOT EXISTS name varchar DEFAULT 'Snacks';
            ALTER TABLE extra_service_menus ADD COLUMN IF NOT EXISTS description varchar;
            CREATE TABLE extra_service_menu_images (id serial PRIMARY KEY, menu_id integer, image_url varchar, is_primary boolean, is_active boolean);
            INSERT INTO extra_service_menu_images(menu_id, image_url, is_primary, is_active) VALUES (1, 'https://img.example/snack.jpg', true, true);
            INSERT INTO extra_service_menus(id, category_id, name, price, stock_quantity, is_active) VALUES (2, 1, 'Cola', 40.5, 0, true), (3, 1, 'Off', 10, 5, false);
            INSERT INTO extra_service_categories(id, vendor_id, is_active, name) VALUES (9, 2, true, 'Other cafe');
            INSERT INTO extra_service_menus(id, category_id, name, price, stock_quantity, is_active) VALUES (9, 9, 'Not ours', 5, 5, true);
            UPDATE vendors SET cafe_name='Test & Co. Cafe' WHERE id=1''')
    return e


@pytest.fixture
def e(bare):
    with bare.app.app_context():
        raw = bare.db.engine.raw_connection()
        try:
            for _ in range(2):  # second run proves it is repeatable
                raw.cursor().execute((ROOT / 'sql/20261223_arena_tv.sql').read_text()); raw.commit()
        finally:
            raw.close()
        yield bare


def beat(e, **body):
    response = e.client.post('/api/kiosk/device/heartbeat', headers=TV, json=dict({'appVersion': '1.0.0'}, **body))
    return response


def get(e, path, headers=TV, code=200):
    response = e.client.get(path, headers=headers)
    assert response.status_code == code, (path, response.json)
    return response.json


def booking_session(e, minutes_left=30):
    row, _ = running_tv_session(e, minutes_left=minutes_left)
    sql(e, "INSERT INTO bookings(id, user_id, game_id, status) VALUES (700, 1, 100, 'checked_in')")
    sql(e, "UPDATE kiosk_runtime_sessions SET source_kind='booking', source_id='700' WHERE id=:id", id=row.id)
    e.db.session.expire_all()
    return row


def end(e, row, ago=5):
    row.ended_at = datetime.utcnow() - timedelta(seconds=ago)
    e.db.session.commit()


def alerts(e, status='open'):
    return get(e, f'/api/dashboard/tv-alerts?status={status}', owner(e))['alerts']


def qr(e, kind):
    response = e.client.post(f'/api/kiosk/device/{kind}-qr', headers=TV)
    assert response.status_code == 201, response.json
    url = urlparse(response.json['url'])
    assert url.path == f'/play/{kind}' and url.scheme == 'https'
    return parse_qs(url.query)['token'][0]


# ----------------------------------------------------------------- before the migration

def test_everything_old_still_works_before_the_migration(bare):
    e = bare
    with e.app.app_context():
        ok = beat(e, canReturnToApp=False, notificationsAllowed=False,
                  lastTvAction={'action': 'SWITCH_HDMI', 'result': 'FAILED', 'detail': 'x', 'at': '2026-12-22T10:00:00Z'})
        assert ok.status_code == 200
        assert 'feedVersions' not in get(e, '/api/kiosk/device/state')
        for path in ('rates', 'schedule', 'promotions'):
            assert get(e, '/api/kiosk/device/' + path)['serverTime']
        assert get(e, '/api/dashboard/tv-devices/health', owner(e))['devices'][0]['issues'][0]['code'] == 'PERMISSION_MISSING'
        for path in ('tv-alerts', 'help-requests', 'orders'):
            assert get(e, '/api/dashboard/' + path, owner(e), 503)['code'] == 'arena_tv_migration_required'
        assert e.client.post('/api/kiosk/device/help-qr', headers=TV).status_code == 503
        e.alerts.sweep(force=True)
        e.arena.sweep_feeds(force=True)


# ----------------------------------------------------------------- rates

def test_rates_use_the_slot_price_offers_and_the_show_rates_setting(e):
    base = get(e, '/api/kiosk/device/rates')
    assert base['currency'] == 'INR' and base['offers'] == []
    assert base['rates'] == [{'name': 'Gaming PC', 'durationMinutes': 30, 'price': 50, 'players': 1}]
    now = datetime.now(IST)
    sql(e, '''INSERT INTO console_pricing_offers(vendor_id, available_game_id, default_price, offered_price, start_date, start_time,
        end_date, end_time, offer_name, is_active) VALUES (1, 100, 50, 35, :a, :at, :b, :bt, 'Happy hour', true),
        (1, 100, 50, 10, :c, :bt, :c, '23:59', 'Later', true)''',
        a=(now - timedelta(hours=2)).date(), at=(now - timedelta(hours=2)).time(), b=(now + timedelta(hours=2)).date(),
        bt=(now + timedelta(hours=2)).time(), c=now.date() + timedelta(days=2))
    offer = get(e, '/api/kiosk/device/rates')
    assert [o['title'] for o in offer['offers']] == ['Happy hour'] and offer['offers'][0]['endsAt'].endswith('Z')
    assert offer['rates'][0]['price'] == 35 and offer['rates'][0]['regularPrice'] == 50 and offer['rates'][0]['validTo'] == offer['offers'][0]['endsAt']
    e.client.put('/api/vendors/1/console-devices/settings', headers=owner(e), json={'lock_screen': {'show_rates': False}})
    hidden = get(e, '/api/kiosk/device/rates')
    assert hidden['showRates'] is False and hidden['rates'] == [] and hidden['offers'] == []


def test_rates_follow_the_desk_rate_cards(e):
    def rule(amount, low, high, unit, players=(1, 4)):
        return {'amount': str(amount), 'min_minutes': low, 'max_minutes': high, 'min_players': players[0], 'max_players': players[1],
                'unit_minutes': unit, 'per_player': True}
    sql(e, '''CREATE TABLE desk_pricing_settings (vendor_id integer, game_id integer, mode varchar);
        CREATE TABLE desk_rate_cards (vendor_id integer, game_id integer, profile varchar, definition json, rates json, is_active boolean, archived boolean);
        INSERT INTO desk_pricing_settings VALUES (1, 100, 'variants')''')
    for profile, definition, active in (
            ('a', {'name': 'Standard', 'rules': [rule(100, 1, 119, 60), rule(80, 120, None, 60)], 'console_ids': []}, True),
            ('b', {'name': 'Night pack', 'rules': [rule(400, 300, 300, 0)], 'console_ids': [1]}, True),
            ('c', {'name': 'Other station', 'rules': [rule(1, 1, None, 60)], 'console_ids': [2]}, True),
            ('d', {'name': 'Retired', 'rules': [rule(1, 1, None, 60)], 'console_ids': []}, False)):
        sql(e, 'INSERT INTO desk_rate_cards VALUES (1, 100, :p, CAST(:d AS json), NULL, :a, false)', p=profile, d=json.dumps(definition), a=active)
    rates = get(e, '/api/kiosk/device/rates')['rates']
    assert [(r['name'], r['durationMinutes'], r['price']) for r in rates] == [
        ('Standard', 30, 50), ('Standard', 60, 100), ('Standard', 120, 160), ('Standard', 180, 240), ('Night pack', 300, 400)]


# ----------------------------------------------------------------- health alerts

def test_new_heartbeat_fields_are_optional_and_validated(e):
    assert beat(e).status_code == 200
    for field, value in (('canReturnToApp', 'yes'), ('notificationsAllowed', 1), ('lastTvAction', 'x'), ('lastTvAction', {'action': 'A', 'result': 'MAYBE', 'at': '2026-12-22T10:00:00Z'}),
                         ('lastTvAction', {'action': 'A', 'result': 'FAILED', 'at': 'yesterday'})):
        bad = beat(e, **{field: value})
        assert bad.status_code == 400 and bad.json['code'] == 'invalid_' + field
    assert beat(e, lastTvAction={'action': 'A', 'result': 'SUCCEEDED', 'detail': 'y' * 900, 'at': '2026-12-22T10:00:00Z'}).status_code == 200
    device = next(d for d in get(e, '/api/dashboard/tv-devices/health', owner(e))['devices'])
    assert device['online'] is True and device['appVersion'] == '1.0.0' and device['issues'] == [] and len(device['lastTvAction']['detail']) == 200


def test_permission_alert_opens_once_and_closes_when_fixed(e):
    beat(e, canReturnToApp=False, notificationsAllowed=True)
    beat(e, canReturnToApp=False, notificationsAllowed=True)
    [alert] = alerts(e)
    assert alert['type'] == 'PERMISSION_MISSING' and alert['detail'] == 'Return to the Hash app' and alert['station']['stationName'] == 'Lounge PS5'
    created = emitted(e, 'tv.alert.created', 'vendor_1')
    assert len(created) == 1 and created[0]['alert']['id'] == alert['id'] and created[0]['serverTime']
    # Staff close it: the same missing permission does not nag again, but health still shows it.
    path = f"/api/dashboard/tv-alerts/{alert['id']}/resolve"
    assert e.client.post(path, headers=auth(vendor_token(e, 2))).status_code == 404
    assert e.client.post(path, headers=TV).status_code in (401, 403)
    done = e.client.post(path, headers=auth(staff_token(e, 'staff')))
    assert done.status_code == 200 and done.json['status'] == 'RESOLVED' and done.json['autoResolved'] is False
    assert len(emitted(e, 'tv.alert.resolved', 'vendor_1')) == 1
    beat(e, canReturnToApp=False)
    assert alerts(e) == []
    assert [i['code'] for i in get(e, '/api/dashboard/tv-devices/health', owner(e))['devices'][0]['issues']] == ['PERMISSION_MISSING']
    beat(e, canReturnToApp=True, notificationsAllowed=False)
    assert alerts(e)[0]['detail'] == 'Notifications'
    beat(e, canReturnToApp=True, notificationsAllowed=True)
    assert alerts(e) == [] and alerts(e, 'resolved')[0]['autoResolved'] is True


def test_input_switch_failure_from_the_tv_action_and_from_a_command(e):
    failed = {'action': 'SWITCH_HDMI', 'result': 'FAILED', 'detail': 'HDMI 2 not found', 'at': '2026-12-22T10:00:00Z'}
    beat(e, lastTvAction=failed); beat(e, lastTvAction=failed)
    [alert] = alerts(e)
    assert alert['type'] == 'INPUT_SWITCH_FAILED' and alert['detail'] == 'HDMI 2 not found'
    e.client.post(f"/api/dashboard/tv-alerts/{alert['id']}/resolve", headers=owner(e))
    beat(e, lastTvAction=failed)  # the TV keeps repeating its last action
    assert alerts(e) == []

    def hdmi(status):
        sent = e.client.post('/api/vendors/1/console-devices/1/commands', headers=owner(e), json={'commandType': 'HDMI_TEST'})
        assert sent.status_code == 202, sent.json
        done = e.client.post(f"/api/kiosk/device/commands/{sent.json['commandId']}/result", headers=TV, json={'status': status, 'detail': 'No signal'})
        assert done.status_code == 200, done.json
    hdmi('FAILED')
    assert [(a['type'], a['detail']) for a in alerts(e)] == [('INPUT_SWITCH_FAILED', 'No signal')]
    hdmi('SUCCEEDED')
    assert alerts(e) == []


def test_offline_during_a_session_alerts_and_clears_on_return(e):
    beat(e)
    sql(e, "UPDATE console_link_sessions SET last_heartbeat_at=now() - interval '1 hour' WHERE id=1")
    e.alerts.sweep(force=True)
    assert alerts(e) == []  # offline with nobody playing is not an incident
    row, _ = running_tv_session(e)
    e.alerts.sweep(force=True); e.alerts.sweep(force=True)
    [alert] = alerts(e)
    assert alert['type'] == 'OFFLINE_DURING_SESSION' and alert['sessionId'] == row.id
    assert get(e, '/api/dashboard/tv-devices/health', owner(e))['devices'][0]['issues'][0]['code'] == 'OFFLINE_DURING_SESSION'
    assert beat(e).status_code == 200
    assert alerts(e) == [] and len(emitted(e, 'tv.alert.resolved', 'vendor_1')) == 1


def test_not_locked_after_session_until_the_tv_confirms(e):
    row, _ = running_tv_session(e, minutes_left=30)
    beat(e, lockScreenVisible=False)
    end(e, row, ago=1)
    lock = e.tv.issue_command(e.tv.link_by_id(1), 'LOCK', runtime=row, reason='session_end')
    e.db.session.commit()
    e.alerts.sweep(force=True)
    assert alerts(e) == []  # still inside the command's own time limit
    sql(e, "UPDATE device_commands SET expires_at=now() - interval '1 second' WHERE id=:id", id=lock['commandId'])
    e.alerts.sweep(force=True); e.alerts.sweep(force=True)
    [alert] = alerts(e)
    assert alert['type'] == 'NOT_LOCKED_AFTER_SESSION' and alert['sessionId'] == row.id
    beat(e, lockScreenVisible=True)
    assert alerts(e) == []
    e.alerts.sweep(force=True)
    assert alerts(e) == []


def test_a_broken_alert_table_never_loses_a_heartbeat(e):
    sql(e, 'ALTER TABLE console_tv_alerts DROP COLUMN detail')
    assert beat(e, canReturnToApp=False).status_code == 200
    assert sql(e, 'SELECT last_heartbeat FROM console_link_sessions WHERE id=1')[0]['last_heartbeat']['canReturnToApp'] is False


# ----------------------------------------------------------------- summary

def test_session_summary_counts_played_and_extended_minutes(e):
    row, _ = running_tv_session(e, minutes_left=60)
    e.engine.dispatch()
    first = sql(e, "SELECT payload->'session'->>'expiresAt' AS at FROM device_events WHERE runtime_id=:r AND direction='out' ORDER BY id LIMIT 1", r=row.id)
    assert first and first[0]['at']
    expires = datetime.fromisoformat(first[0]['at'].replace('Z', '+00:00')).replace(tzinfo=None)
    row.started_at = expires - timedelta(minutes=60)
    row.reserved_until = expires + timedelta(minutes=30)
    row.ended_at = row.reserved_until
    e.db.session.commit()
    got = get(e, f'/api/kiosk/device/sessions/{row.id}/summary')
    assert (got['minutesPlayed'], got['minutesExtended'], got['reviewUrl']) == (90, 30, None)
    assert '/book/test-and-co-cafe-1?' in got['bookAgainUrl']
    bad = e.client.put('/api/vendors/1/console-devices/settings', headers=owner(e), json={'session_end': {'review_url': 'http://x'}})
    assert bad.status_code == 400 and bad.json['code'] == 'invalid_review_url'
    e.client.put('/api/vendors/1/console-devices/settings', headers=owner(e), json={'session_end': {'review_url': 'https://g.page/r/abc'}})
    row.ended_at = row.started_at + timedelta(minutes=20)  # left early
    e.db.session.commit()
    got = get(e, f'/api/kiosk/device/sessions/{row.id}/summary')
    assert (got['minutesPlayed'], got['minutesExtended'], got['reviewUrl']) == (20, 0, 'https://g.page/r/abc')
    assert get(e, '/api/kiosk/device/sessions/nope/summary', code=404)['code'] == 'session_not_found'
    sql(e, 'UPDATE kiosk_runtime_sessions SET link_id=2 WHERE id=:id', id=row.id)
    e.db.session.expire_all()
    get(e, f'/api/kiosk/device/sessions/{row.id}/summary', code=404)


# ----------------------------------------------------------------- schedule and promotions

def test_schedule_shows_the_next_booking_with_a_first_name_only(e):
    now = datetime.now(IST).replace(tzinfo=None)
    start = now.replace(minute=0 if now.minute < 30 else 30, second=0, microsecond=0) + timedelta(hours=1)
    sql(e, "UPDATE users SET name='Rahul Sharma' WHERE id=1")
    for n in range(2):  # two back-to-back slots are one visit
        begin = start + timedelta(minutes=30 * n)
        sql(e, "INSERT INTO bookings(id, user_id, game_id, status, squad_details) VALUES (:id, 1, 100, 'confirmed', '{}')", id=800 + n)
        sql(e, "INSERT INTO vendor_1_dashboard(book_id, book_status, console_id, user_id, date, start_time, end_time) VALUES (:id, 'upcoming', 1, 1, :d, :s, :t)",
            id=800 + n, d=begin.date(), s=begin.time(), t=(begin + timedelta(minutes=30)).time())
    got = get(e, '/api/kiosk/device/schedule')
    utc = lambda t: t.replace(tzinfo=IST).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M')
    assert got['nextBooking']['displayName'] == 'Rahul' and 'Sharma' not in json.dumps(got)
    assert got['nextBooking']['startsAt'].startswith(utc(start)) and got['nextBooking']['endsAt'].startswith(utc(start + timedelta(hours=1)))
    assert got['availableNow'] is True and got['freeUntil'] == got['nextBooking']['startsAt']
    sql(e, "UPDATE bookings SET status='pending_acceptance'")
    assert get(e, '/api/kiosk/device/schedule')['nextBooking'] is None
    # Every console taken for the next slot: free only until it starts.
    slot = now.replace(minute=0 if now.minute < 30 else 30, second=0, microsecond=0) + timedelta(minutes=30)
    sql(e, 'UPDATE vendor_1_slot v SET available_slot=0 FROM slots s WHERE s.id=v.slot_id AND v.date=:d AND s.start_time=:t', d=slot.date(), t=slot.time())
    assert get(e, '/api/kiosk/device/schedule')['freeUntil'].startswith(utc(slot))
    sql(e, 'UPDATE vendor_1_slot SET available_slot=2; DELETE FROM vendor_1_dashboard')
    running_tv_session(e)
    assert get(e, '/api/kiosk/device/schedule')['availableNow'] is False


@pytest.mark.parametrize('raw,shown', [('Asha Rao', 'Asha'), ('9876543210', None), ('Asha 9876543210', None), ('a@b.com', None), ('Walk-in', None), ('', None), (None, None)])
def test_display_names_never_carry_contact_details(e, raw, shown):
    assert e.arena.first_name(raw) == shown


def test_promotions_and_leaderboard(e):
    sql(e, '''CREATE TABLE events (id integer, vendor_id integer, title varchar, game varchar, start_at timestamptz, end_at timestamptz, banner_image_url varchar, status varchar, visibility boolean);
        CREATE TABLE teams (id integer, event_id integer, team_name varchar, is_individual boolean, created_at timestamptz DEFAULT now());
        CREATE TABLE tournament_matches (id integer, event_id integer, winner_team_id integer);
        CREATE TABLE winners (event_id integer, team_id integer, rank integer);
        INSERT INTO events VALUES (1, 1, 'FC Cup', 'EA FC', now() + interval '2 days', now() + interval '3 days', 'http://insecure/x.png', 'published', true),
          (2, 1, 'Draft', 'x', now() + interval '1 day', now() + interval '2 days', NULL, 'draft', true),
          (3, 2, 'Other cafe', 'x', now() + interval '1 day', now() + interval '2 days', NULL, 'published', true),
          (4, 1, 'Last week', 'Tekken', now() - interval '7 days', now() - interval '6 days', NULL, 'completed', true);
        INSERT INTO teams(id, event_id, team_name, is_individual) VALUES (1, 4, 'Priya Nair', true), (2, 4, 'Night Owls', false), (3, 4, 'No wins', false);
        INSERT INTO tournament_matches VALUES (1, 4, 1), (2, 4, 1), (3, 4, 2); INSERT INTO winners VALUES (4, 1, 1)''')
    got = get(e, '/api/kiosk/device/promotions')
    assert [t['title'] for t in got['tournaments']] == ['FC Cup'] and got['tournaments'][0]['imageUrl'] is None
    assert got['tournaments'][0]['joinUrl'].startswith('https://') and got['leaderboardTitle'] == 'Last week'
    assert got['leaderboard'] == [{'rank': 1, 'displayName': 'Priya', 'score': 2}, {'rank': 2, 'displayName': 'Night Owls', 'score': 1}]


def test_changes_are_announced_once_to_online_tvs(e):
    beat(e)
    e.arena.sweep_feeds(force=True)
    e.socket.emit.reset_mock()
    e.arena.sweep_feeds(force=True)
    assert not emitted(e, 'device.rates.updated')
    before = get(e, '/api/kiosk/device/state')['feedVersions']
    sql(e, 'UPDATE available_games SET single_slot_price=70 WHERE id=100')
    e.arena.sweep_feeds(force=True)
    [event] = emitted(e, 'device.rates.updated', 'device_1')
    after = get(e, '/api/kiosk/device/state')['feedVersions']
    assert event['version'] == after['rates'] != before['rates'] and after['schedule'] == before['schedule']
    assert not emitted(e, 'device.promotions.updated')


def test_language_setting(e):
    assert get(e, '/api/kiosk/device/settings')['settings']['display'] == {'language': 'en'}
    put = lambda v: e.client.put('/api/vendors/1/console-devices/settings', headers=owner(e), json={'display': {'language': v}})
    assert put('hi').status_code == 200 and put('fr').json['code'] == 'invalid_language'
    assert get(e, '/api/kiosk/device/settings')['settings']['display']['language'] == 'hi'


# ----------------------------------------------------------------- call staff

def ask(e, token, **body):
    return e.client.post('/api/public/help-requests', json=dict({'token': token, 'type': 'HELP'}, **body))


def test_help_request_from_qr_to_staff_are_coming(e):
    token = qr(e, 'help')
    assert ask(e, token, type='PIZZA').json['code'] == 'invalid_help_type'
    assert ask(e, token, note='x' * 201).json['code'] == 'invalid_note'
    assert ask(e, token + 'x').json['code'] == 'invalid_qr' and ask(e, None).status_code == 400
    assert ask(e, qr(e, 'order')).json['code'] == 'invalid_qr'  # an order QR is not a help QR
    first = ask(e, token, type='CONTROLLER', note=' left  stick ')
    assert first.status_code == 201 and first.json['message'] == 'Staff have been told'
    again = ask(e, token, type='CONTROLLER')
    assert again.status_code == 200 and again.json['id'] == first.json['id'] and again.json['duplicate'] is True
    [created] = emitted(e, 'help_request.created', 'vendor_1')
    assert created['request']['note'] == 'left stick' and created['request']['station']['stationName'] == 'Lounge PS5'
    assert get(e, '/api/dashboard/help-requests?status=open', auth(vendor_token(e, 2)))['requests'] == []
    base = f"/api/dashboard/help-requests/{first.json['id']}"
    assert e.client.post(base + '/resolve', headers=auth(vendor_token(e, 2))).status_code == 404
    assert e.client.post(base + '/acknowledge', headers=auth(staff_token(e, 'staff'))).json['status'] == 'ACKNOWLEDGED'
    sent = emitted(e, 'help_request.updated', 'device_1')
    assert sent[-1]['message'] == 'Staff are coming' and sent[-1]['requestType'] == 'CONTROLLER'
    assert len(get(e, '/api/dashboard/help-requests?status=open', owner(e))['requests']) == 1
    assert e.client.post(base + '/resolve', headers=owner(e)).json['status'] == 'RESOLVED'
    count = len(emitted(e, 'help_request.updated', 'device_1'))
    e.client.post(base + '/resolve', headers=owner(e))
    assert len(emitted(e, 'help_request.updated', 'device_1')) == count
    assert get(e, '/api/dashboard/help-requests?status=open', owner(e))['requests'] == []


def test_qr_expires_is_rate_limited_and_dies_with_the_players_session(e, monkeypatch):
    row, _ = running_tv_session(e)
    token = qr(e, 'help')
    assert ask(e, token).status_code == 201
    sql(e, "UPDATE kiosk_runtime_sessions SET ended_at=now() at time zone 'utc', console_claim=NULL WHERE id=:id", id=row.id)
    assert ask(e, token, type='FOOD').status_code == 201  # just finished, nobody new yet
    sql(e, """CREATE TEMP TABLE nextplayer AS SELECT * FROM kiosk_runtime_sessions WHERE id=:id;
        UPDATE nextplayer SET id='someone-else', source_id='next', ended_at=NULL, console_claim=1;
        INSERT INTO kiosk_runtime_sessions SELECT * FROM nextplayer; DROP TABLE nextplayer""".replace(':id', "'" + row.id + "'"))
    e.db.session.expire_all()
    assert ask(e, token).json['code'] == 'qr_expired' and ask(e, token).status_code == 410
    fresh = qr(e, 'help')
    codes = [ask(e, fresh).status_code for _ in range(12)]
    assert codes[0] in (200, 201) and codes[-1] == 429
    monkeypatch.setitem(e.requests.TOKEN_SECONDS, 'help', -1)
    assert ask(e, fresh).json['code'] == 'qr_expired'
    sql(e, "UPDATE console_link_sessions SET status='closed' WHERE id=1")
    monkeypatch.setitem(e.requests.TOKEN_SECONDS, 'help', 600)
    assert ask(e, fresh).json['code'] == 'qr_expired'


# ----------------------------------------------------------------- food orders

def order(e, token, items=None, **body):
    return e.client.post('/api/public/orders', json=dict({'token': token, 'items': items or [{'itemId': 1, 'qty': 2}]}, **body))


def move(e, order_id, status, headers=None, **body):
    return e.client.patch(f'/api/dashboard/orders/{order_id}', headers=headers or owner(e), json=dict({'status': status}, **body))


def test_menu_and_order_prices_come_from_the_server(e):
    token = qr(e, 'order')
    menu = e.client.get('/api/public/menu?token=' + token).json
    assert menu['payment'] == 'PAY_AT_DESK' and [c['name'] for c in menu['categories']] == ['Snacks']
    items = {i['itemId']: i for i in menu['categories'][0]['items']}
    assert set(items) == {1, 2} and items[1]['price'] == 50 and items[1]['imageUrl'].startswith('https://')
    assert items[1]['maxQty'] == 10 and items[2]['available'] is False
    for bad in ([], 'x', [{'itemId': 1}], [{'itemId': 1, 'qty': 0}], [{'itemId': 1, 'qty': True}], [{'itemId': '1', 'qty': 1}], [{'itemId': 1, 'qty': 21}], [{'itemId': 2 ** 40, 'qty': 1}]):
        assert e.client.post('/api/public/orders', json={'token': token, 'items': bad}).json['code'] == 'invalid_items', bad
    for gone in (2, 3, 9):  # sold out, switched off, another cafe's
        assert order(e, token, [{'itemId': gone, 'qty': 1}]).json['code'] == 'item_unavailable'
    placed = order(e, token, [{'itemId': 1, 'qty': 2, 'price': 1}], total=1, requestId='phone-001')
    assert placed.status_code == 201 and placed.json['total'] == 100 and placed.json['payment'] == 'PAY_AT_DESK'
    retry = order(e, token, requestId='phone-001')
    assert retry.status_code == 200 and retry.json['id'] == placed.json['id']
    [created] = emitted(e, 'order.created', 'vendor_1')
    assert created['order']['total'] == 100 and created['order']['billing'] == 'COLLECT_AT_DESK'
    assert emitted(e, 'order.updated', 'device_1')[-1]['message'] == 'Order sent to the counter'
    assert move(e, placed.json['id'], 'ACCEPTED', auth(vendor_token(e, 2))).status_code == 404
    assert move(e, placed.json['id'], 'ACCEPTED', auth(staff_token(e, 'staff', permissions=('dashboard.view',)))).status_code == 403
    assert move(e, placed.json['id'], 'SENT').json['code'] == 'invalid_status'
    assert move(e, placed.json['id'], 'READY').json['code'] == 'invalid_status_change'
    for status in ('ACCEPTED', 'PREPARING', 'READY', 'DELIVERED'):
        assert move(e, placed.json['id'], status).json['status'] == status
        assert emitted(e, 'order.updated', 'device_1')[-1]['status'] == status
    assert e.bill == [] and get(e, '/api/dashboard/orders?status=open', owner(e))['orders'] == []


def test_accepting_a_running_bookings_order_bills_it_exactly_once(e):
    booking_session(e)
    token = qr(e, 'order')
    placed = order(e, token)
    assert placed.json['payment'] == 'ADDED_TO_BILL'
    headers = owner(e)
    done = move(e, placed.json['id'], 'ACCEPTED', headers)
    assert done.status_code == 200 and done.json['billing'] == 'BILLED'
    [(url, call)] = e.bill
    assert url == 'https://booking.invalid/api/booking/700/add-meals' and call['headers']['Authorization'] == headers['Authorization']
    assert call['json'] == {'meals': [{'menu_item_id': 1, 'quantity': 2}], 'settle_on_release': True}
    move(e, placed.json['id'], 'ACCEPTED')
    move(e, placed.json['id'], 'PREPARING')
    assert len(e.bill) == 1
    assert move(e, placed.json['id'], 'CANCELLED').json['code'] == 'order_already_billed'


def test_unclear_or_refused_billing_never_charges_twice(e):
    booking_session(e)
    token = qr(e, 'order')
    refused = order(e, token).json['id']
    e.bill_answer = lambda: types.SimpleNamespace(status_code=400, json=lambda: {'message': 'Not enough stock'})
    answer = move(e, refused, 'ACCEPTED')
    assert answer.status_code == 409 and answer.json['code'] == 'billing_refused'
    [waiting] = get(e, '/api/dashboard/orders', owner(e))['orders']
    assert waiting['status'] == 'NEW' and waiting['billing'] == 'NOT_BILLED'
    assert move(e, refused, 'CANCELLED').json['status'] == 'CANCELLED'

    def lost():
        raise e.requests.requests.ReadTimeout('no answer')
    e.bill_answer = lost
    unclear = order(e, token).json['id']
    assert move(e, unclear, 'ACCEPTED').json['billing'] == 'CHECK_BILL'
    move(e, unclear, 'DELIVERED')
    assert len(e.bill) == 2
    # The worker died while billing: a later click asks staff to check instead of charging again.
    stuck = order(e, token).json['id']
    sql(e, "UPDATE console_tv_orders SET billing='BILLING' WHERE id=:id", id=stuck)
    assert move(e, stuck, 'ACCEPTED').json['code'] == 'billing_in_progress'
    sql(e, "UPDATE console_tv_orders SET updated_at=now() - interval '5 minutes' WHERE id=:id", id=stuck)
    assert move(e, stuck, 'ACCEPTED').json['billing'] == 'CHECK_BILL' and len(e.bill) == 2


def test_price_change_and_desk_collection(e):
    row = booking_session(e)
    token = qr(e, 'order')
    first, second, third = (order(e, token).json['id'] for _ in range(3))
    sql(e, 'UPDATE extra_service_menus SET price=60 WHERE id=1')
    assert move(e, first, 'ACCEPTED').json['code'] == 'price_changed'
    assert move(e, first, 'ACCEPTED', addToBill=False).json['billing'] == 'COLLECT_AT_DESK'
    sql(e, 'UPDATE extra_service_menus SET price=50 WHERE id=1')
    end(e, row)
    assert move(e, second, 'ACCEPTED').json['billing'] == 'COLLECT_AT_DESK' and e.bill == []


def test_ordering_respects_the_cafe_setting_and_open_order_limit(e):
    token = qr(e, 'order')
    codes = [order(e, token).status_code for _ in range(6)]
    assert codes == [201] * 5 + [429]
    policy = dict(e.db.session.get(e.m.CafePaymentPolicy, 1).settings, food_ordering=False)
    sql(e, 'UPDATE cafe_payment_policies SET settings=CAST(:s AS json) WHERE vendor_id=1', s=json.dumps(policy))
    e.db.session.expire_all()
    assert e.client.post('/api/kiosk/device/order-qr', headers=TV).json['code'] == 'food_ordering_off'
    assert e.client.get('/api/public/menu?token=' + token).json['code'] == 'food_ordering_off'


def test_every_route_needs_its_own_kind_of_login(e):
    for path in ('rates', 'schedule', 'promotions', 'sessions/x/summary'):
        assert e.client.get('/api/kiosk/device/' + path).status_code == 401
        assert e.client.get('/api/kiosk/device/' + path, headers=auth('agent-other')).status_code == 403  # a PC kiosk
    for path in ('tv-devices/health', 'tv-alerts', 'help-requests', 'orders'):
        assert e.client.get('/api/dashboard/' + path).status_code == 401
        assert e.client.get('/api/dashboard/' + path, headers=TV).status_code in (401, 403)
