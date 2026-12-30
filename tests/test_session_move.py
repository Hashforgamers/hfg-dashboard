"""A gamer who is playing moves to another PC: same time, same bill, the old PC locks and the new one opens.
Real PostgreSQL (CAFE_TEST_DATABASE_URL)."""
from datetime import datetime, timedelta
import importlib.util
import json
import sys
import types

import pytest
from sqlalchemy import Table, text

from test_cafe_wallet import env, auth, staff_token  # noqa: F401
from test_pc_remote import ALL, PC1, PC2, ROOT, api, inventory, postgres_only  # noqa: F401
from test_pc_session_start import pc  # noqa: F401
from test_session_extensions import active, engine, extend

URL = '/api/cafe/1/session-moves/1'
BUILD = ALL + ['unlock_pc', 'lock_pc']


def rows(e, sql, **values):
    return e.db.session.execute(text(sql), values).mappings().all()


def run(e, sql, **values):
    e.db.session.execute(text(sql), values); e.db.session.commit()


def set_details(e, details):
    run(e, 'UPDATE bookings SET squad_details=CAST(:d AS json) WHERE id=999', d=json.dumps(details))


@pytest.fixture
def playing(pc, monkeypatch):
    """Booking 999 is being played on PC 1 (kiosk linked and online); PC 2 is on, free and linked."""
    e = pc
    for name in ('late_start', 'pc_whole_session', 'session_move'):
        spec = importlib.util.spec_from_file_location(f'app.services.{name}', ROOT / f'app/services/{name}.py')
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        monkeypatch.setattr(sys.modules['app.services'], name, module, raising=False)
        spec.loader.exec_module(module)
    raw = e.db.engine.raw_connection()
    try:
        for name in ('20261122_chain_start_guard.sql', '20261225_pc_whole_sessions.sql', '20260922_kiosk_runtime.sql'):
            raw.cursor().execute('CREATE TABLE IF NOT EXISTS access_booking_codes (id serial PRIMARY KEY, access_code varchar)')
            raw.cursor().execute((ROOT / 'sql' / name).read_text()); raw.commit()
    finally:
        raw.close()
    e.client.post('/api/kiosk/inventory', headers=PC1, json=inventory(BUILD))
    e.client.post('/api/kiosk/inventory', headers=PC2, json=inventory(BUILD))
    run(e, 'UPDATE vendor_1_console_availability SET is_available=(console_id=2)')
    e.kiosk.reset_mock(); e.sent.clear()
    return e


def move(e, to=2, url=URL):
    return e.client.post(url, headers=e.owner, json={'to_console_id': to})


def runtime(e):
    e.db.session.rollback()
    return rows(e, 'SELECT * FROM kiosk_runtime_sessions')[0]


def test_same_session_goes_on_at_the_new_pc(playing):
    e = playing
    before = runtime(e)
    got = move(e)
    assert got.status_code == 200, got.json
    assert got.json == {'from_console_id': 1, 'to_console_id': 2, 'console_name': 'PC 1', 'booking_ids': [999]}
    after = runtime(e)
    # One session, not a second one: same id, start, end; only the PC changed.
    assert len(rows(e, 'SELECT 1 FROM kiosk_runtime_sessions')) == 1
    assert {k: after[k] for k in ('id', 'started_at', 'paid_until', 'reserved_until', 'ended_at')} == \
           {k: before[k] for k in ('id', 'started_at', 'paid_until', 'reserved_until', 'ended_at')}
    assert (after['console_id'], after['link_id'], after['console_claim']) == (2, 2, 2)
    board = rows(e, 'SELECT * FROM vendor_1_dashboard')
    assert [(r['console_id'], r['book_status']) for r in board] == [(2, 'current')]
    details = rows(e, 'SELECT squad_details, status FROM bookings')[0]
    assert details['squad_details']['assigned_console_ids'] == [2] and details['status'] == 'checked_in'
    trail = details['squad_details']['station_moves'][0]
    assert (trail['from'], trail['to'], trail['by'], trail['while_playing']) == (1, 2, 'Sam', True)
    assert {r['console_id']: r['is_available'] for r in rows(e, 'SELECT * FROM vendor_1_console_availability')} == {1: True, 2: False}
    # The new PC is told to start the booking.
    unlocks = [c.args for c in e.kiosk.call_args_list if c.args[1] == 'unlock_request']
    assert [(c[0], c[2]['booking_id'], c[2]['console_id']) for c in unlocks] == [(2, 999, 2)]
    assert len(rows(e, "SELECT 1 FROM cafe_activity_audit WHERE action='session.moved'")) == 1


def test_the_old_pc_locks_and_keeps_no_bill(playing):
    e = playing
    first = e.client.get('/api/kiosk/session', headers=PC1).json['session']
    e.sent.clear()
    assert move(e).status_code == 200
    told = [d for ev, d, kw in e.sent if ev == 'session.updated' and kw.get('to') == 'cafe-agent:1']
    assert len(told) == 1
    for shown in (told[0]['snapshot'], e.client.get('/api/kiosk/session', headers=PC1).json['session']):
        # What the kiosk checks before it locks: its own runtime, not older than what it has, play over.
        assert shown['runtime_id'] == first['runtime_id'] and shown['event_sequence'] >= first['event_sequence']
        assert shown['play_allowed'] is False and shown['ended_at'] and shown['billing']['amount_due_paise'] == 0
        assert shown['extension']['rolling_enabled'] is False
    # Nothing starts there again, and its End button can't end the session on the new PC.
    assert e.client.get('/api/cafe/agent/session', headers=PC1).json is None
    stop = e.client.post('/api/kiosk/session/stop', headers=PC1, json={
        'runtime_id': first['runtime_id'], 'mode': 'now', 'revision': 99, 'idempotency_key': 'old-pc-stops-1'})
    assert stop.status_code == 404
    assert runtime(e)['ended_at'] is None
    # The new PC plays the same runtime.
    now = e.client.get('/api/kiosk/session', headers=PC2).json['session']
    assert now['runtime_id'] == first['runtime_id'] and now['play_allowed'] and now['reserved_until'] == first['reserved_until']
    quote = e.client.post('/api/kiosk/session/extension/quote', headers=PC2, json={'session_ref': {'kind': 'booking', 'id': '999'}})
    assert quote.status_code == 200 and quote.json['runtime_id'] == first['runtime_id'], quote.json


def test_extra_time_already_added_moves_along(playing, monkeypatch):
    e = playing
    table = Table('bookings', e.db.metadata, autoload_with=e.db.engine)
    class Booking(e.db.Model): __table__ = table
    module = types.ModuleType('app.models.booking'); module.Booking = Booking
    monkeypatch.setitem(sys.modules, module.__name__, module)
    from app.models.session_extension import RuntimeSession
    row = RuntimeSession.query.one()
    extend(e, row)
    before = e.client.get('/api/kiosk/session', headers=PC1).json['session']
    assert move(e).status_code == 200
    after = e.client.get('/api/kiosk/session', headers=PC2).json['session']
    assert after['billing']['has_extension'] and after['reserved_until'] == before['reserved_until']
    assert len(rows(e, 'SELECT 1 FROM kiosk_extension_segments')) == 1
    c = engine(); c.finish(c.lock_row(before['runtime_id'])); e.db.session.commit()
    assert {r['console_id']: r['is_available'] for r in rows(e, 'SELECT * FROM vendor_1_console_availability')} == {1: True, 2: True}
    assert rows(e, 'SELECT book_status FROM vendor_1_dashboard')[0]['book_status'] == 'completed'


def test_there_and_back(playing):
    e = playing
    assert move(e).status_code == 200
    e.client.post('/api/kiosk/inventory', headers=PC1, json=inventory(BUILD))
    first = rows(e, "SELECT id FROM pc_session_commands WHERE console_id=1 AND action='unlock'")[0]['id']
    got = move(e, 1, '/api/cafe/1/session-moves/2')
    assert got.status_code == 200, got.json
    assert runtime(e)['console_id'] == 1
    assert rows(e, "SELECT id FROM pc_session_commands WHERE console_id=1 AND action='unlock'")[0]['id'] != first
    assert e.client.get('/api/kiosk/session', headers=PC1).json['session']['play_allowed'] is True
    assert e.client.get('/api/kiosk/session', headers=PC2).json['session']['play_allowed'] is False


def test_the_list_says_why_a_pc_cannot_take_it(playing):
    e = playing
    item = lambda: e.client.get(URL, headers=e.owner).json['items'][0]
    assert item()['console_id'] == 2 and item()['problem'] is None

    def refused(words):
        assert words in item()['problem'], item()
        got = move(e)
        assert got.status_code == 409 and words in got.json['error'], got.json
        assert runtime(e)['console_id'] == 1
        assert rows(e, 'SELECT console_id FROM vendor_1_dashboard WHERE book_id=999')[0]['console_id'] == 1

    run(e, 'UPDATE kiosk_pc_presence SET last_seen_at=:t WHERE link_id=2', t=datetime.utcnow() - timedelta(minutes=30))
    refused('Turn it on first')
    run(e, 'UPDATE kiosk_pc_presence SET last_seen_at=:t', t=datetime.utcnow())
    run(e, "UPDATE console_link_sessions SET status='revoked' WHERE id=2")
    refused('Not linked')
    run(e, "UPDATE console_link_sessions SET status='active'")
    run(e, "INSERT INTO available_games(id,vendor_id,game_name) VALUES (101,1,'pc')")
    run(e, 'UPDATE available_game_console SET available_game_id=101 WHERE console_id=2')
    refused('Different type')
    run(e, 'UPDATE available_game_console SET available_game_id=100 WHERE console_id=2')
    # Someone booked it for right now.
    run(e, "INSERT INTO bookings(id,user_id,game_id,status) VALUES(1000,2,100,'confirmed')")
    run(e, """INSERT INTO vendor_1_dashboard(console_id,book_status,book_id,date,start_time,end_time,user_id,game_id)
              SELECT 2,'upcoming',1000,date,start_time,end_time,2,100 FROM vendor_1_dashboard WHERE book_id=999""")
    refused('Booked from')
    run(e, 'DELETE FROM vendor_1_dashboard WHERE book_id=1000')
    # A rate card of other PCs.
    run(e, 'CREATE TABLE desk_rate_cards (vendor_id integer, game_id integer, profile varchar, definition json, rates json, revision integer, is_active boolean, archived boolean)')
    run(e, "INSERT INTO desk_rate_cards VALUES (1,100,'std',CAST(:d AS json),'[]',1,true,false)", d='{"console_ids":[1]}')
    set_details(e, {'assigned_console_ids': [1], 'desk_console_ids': [1], 'desk_pricing': {'profile': 'std', 'rate_name': 'Standard'}})
    refused('Not covered by Standard')
    run(e, 'UPDATE desk_rate_cards SET definition=CAST(:d AS json)', d='{"console_ids":[1,2]}')
    assert move(e).status_code == 200
    assert rows(e, 'SELECT squad_details FROM bookings WHERE id=999')[0]['squad_details']['desk_console_ids'] == [2]


def test_who_and_what(playing):
    e = playing
    assert e.client.post(URL, json={'to_console_id': 2}).status_code == 401
    assert move(e, 1).status_code == 409
    assert move(e, 777).status_code == 404
    assert move(e, '2').status_code == 400
    assert 'No session is running' in move(e, 1, '/api/cafe/1/session-moves/2').json['error']
    assert e.client.get('/api/cafe/1/session-moves/2', headers=e.owner).status_code == 409


def test_one_pc_of_a_squad(playing):
    e = playing
    run(e, 'INSERT INTO consoles(id,vendor_id,console_number) VALUES (3,1,3)')
    run(e, 'INSERT INTO available_game_console VALUES (100,3)')
    run(e, 'INSERT INTO vendor_1_console_availability VALUES (3,false)')
    set_details(e, {'enabled': True, 'player_count': 2, 'console_group': 'pc', 'assigned_console_ids': [1, 3], 'assigned_console_labels': ['1', '3'],
                    'member_console_map': [{'member_position': 1, 'console_id': 1}, {'member_position': 2, 'console_id': 3}]})
    assert move(e).status_code == 200
    details = rows(e, 'SELECT squad_details FROM bookings')[0]['squad_details']
    assert details['assigned_console_ids'] == [2, 3] and len(details['assigned_console_labels']) == 2
    assert [m['console_id'] for m in details['member_console_map']] == [2, 3]
    assert {r['console_id']: r['is_available'] for r in rows(e, 'SELECT * FROM vendor_1_console_availability')} == {1: True, 2: False, 3: False}


def test_back_to_back_bookings_move_together(playing):
    e = playing
    run(e, "INSERT INTO bookings(id,user_id,game_id,status,squad_details) VALUES(1000,1,100,'checked_in','{\"assigned_console_ids\":[1]}')")
    run(e, """INSERT INTO vendor_1_dashboard(console_id,book_status,book_id,date,start_time,end_time,user_id,game_id)
              SELECT 1,'current',1000,(date+start_time+interval '30 minutes')::date,end_time,end_time+interval '30 minutes',1,100
              FROM vendor_1_dashboard WHERE book_id=999""")
    run(e, "UPDATE kiosk_runtime_sessions SET booking_ids='[999,1000]', reserved_until=reserved_until+interval '30 minutes'")
    assert move(e).status_code == 200
    assert {r['console_id'] for r in rows(e, 'SELECT console_id FROM vendor_1_dashboard')} == {2}


def test_whole_pc_goes_along_and_the_old_one_is_locked(playing):
    e = playing
    whole = '/api/cafe/1/pc-whole-sessions'
    assert e.client.post(whole, headers=e.owner, json={'console_ids': [1]}).status_code == 201
    assert move(e).status_code == 200
    states = {r['console_id']: r['state'] for r in rows(e, 'SELECT * FROM pc_whole_sessions')}
    assert states == {1: 'locking', 2: 'waiting'}
    assert rows(e, "SELECT console_id FROM pc_remote_commands WHERE action='lock_pc'") == [{'console_id': 1}]


def test_a_failed_write_changes_nothing(playing, monkeypatch):
    e = playing
    from app.services import session_move
    def broken(*_args): raise RuntimeError('boom')
    monkeypatch.setattr(session_move, 'audit', broken)
    with pytest.raises(RuntimeError):
        with e.app.test_request_context():
            session_move.move(1, {'id': '1', 'name': 'Sam'}, 1, 2)
    e.db.session.rollback()
    assert runtime(e)['console_id'] == 1
    assert rows(e, 'SELECT console_id FROM vendor_1_dashboard')[0]['console_id'] == 1


def test_a_qr_session_moves_with_its_wallet_money(playing):
    e = playing
    run(e, "UPDATE vendor_1_dashboard SET book_status='completed'")
    run(e, "UPDATE bookings SET status='completed'")
    run(e, 'TRUNCATE kiosk_runtime_sessions CASCADE')
    run(e, 'UPDATE vendor_1_console_availability SET is_available=true')
    row, qr = active(e)
    qr_id, runtime_id = qr.id, row.id
    money = rows(e, 'SELECT balance, reserved FROM cafe_wallets WHERE user_id=1')
    e.kiosk.reset_mock()
    got = move(e)
    assert got.status_code == 200 and got.json['booking_ids'] == [], got.json
    assert rows(e, 'SELECT balance, reserved FROM cafe_wallets WHERE user_id=1') == money
    # The new PC's lock screen picks the running session up; the old PC has none.
    there = e.client.get('/api/cafe/agent/session', headers=PC2).json
    assert there['id'] == qr_id and there['state'] == 'active'
    assert e.client.get('/api/cafe/agent/session', headers=PC1).json is None
    assert e.client.get('/api/kiosk/session', headers=PC1).json['session']['play_allowed'] is False
    # This kiosk will not start the same QR session twice, so it can't come back.
    back = move(e, 1, '/api/cafe/1/session-moves/2')
    assert back.status_code == 409 and 'moved from here' in back.json['error']
    c = engine(); c.finish(c.lock_row(runtime_id)); e.db.session.commit()
    assert {r['console_id']: r['is_available'] for r in rows(e, 'SELECT * FROM vendor_1_console_availability')} == {1: True, 2: True}
