"""Whole PC sessions: the PC is unlocked only while its session runs and is locked again whatever happens.
Real PostgreSQL (CAFE_TEST_DATABASE_URL)."""
from datetime import datetime, timedelta
import importlib.util
import json
import sys

import pytest
from sqlalchemy import text

from test_cafe_wallet import env, auth, staff_token  # noqa: F401
from test_pc_remote import ALL, PC1, ROOT, api, inventory, postgres_only, set_role  # noqa: F401
from test_session_extensions import active, engine

BUILD = ALL + ['unlock_pc', 'lock_pc']
URL = '/api/cafe/1/pc-whole-sessions'


@pytest.fixture
def whole(api, monkeypatch):
    e = api
    spec = importlib.util.spec_from_file_location('app.services.pc_whole_session', ROOT / 'app/services/pc_whole_session.py')
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    monkeypatch.setattr(sys.modules['app.services'], 'pc_whole_session', module, raising=False)
    spec.loader.exec_module(module)
    with e.app.app_context():
        raw = e.db.engine.raw_connection()
        try:
            for _ in range(2):  # repeatable
                raw.cursor().execute((ROOT / 'sql/20261225_pc_whole_sessions.sql').read_text()); raw.commit()
        finally:
            raw.close()
        e.client = e.app.test_client()
        e.owner = auth(staff_token(e, 'owner'))
        e.client.post('/api/kiosk/inventory', headers=PC1, json=inventory(BUILD))
        e.whole = module
        yield e


def commands(e, *actions):
    return e.db.session.execute(text(
        'SELECT * FROM pc_remote_commands WHERE action = ANY(:a) ORDER BY created_at'), {'a': list(actions)}).mappings().all()


def pc_says(e, command, status='succeeded', message=None):
    got = e.client.post(f"/api/kiosk/commands/{command['id']}/status", headers=PC1, json={'status': status, 'message': message})
    assert got.status_code == 200, got.json


def state(e):
    return e.db.session.execute(text('SELECT * FROM pc_whole_sessions ORDER BY created_at DESC LIMIT 1')).mappings().first()


def offline(e, seconds=600):
    e.db.session.execute(text('UPDATE kiosk_pc_presence SET last_seen_at=:t'), {'t': datetime.utcnow() - timedelta(seconds=seconds)})
    e.db.session.commit()


def opened(e):
    runtime, _qr = active(e)
    assert e.client.post(URL, headers=e.owner, json={'console_ids': [1]}).status_code == 201
    pc_says(e, commands(e, 'unlock_pc')[0])
    return runtime


def test_switch_a_running_session_and_lock_when_it_ends(whole):
    e = whole
    runtime, _qr = active(e)
    made = e.client.post(URL, headers=e.owner, json={'console_ids': [1]})
    assert made.status_code == 201 and made.json['items'][0]['state'] == 'open', made.json
    unlock = commands(e, 'unlock_pc')
    assert len(unlock) == 1 and unlock[0]['requested_by'] == 'Sam'
    assert unlock[0]['params'] == {'for_session': made.json['items'][0]['id']}
    assert [d['action'] for ev, d, kw in e.sent if ev == 'kiosk.command.requested' and kw.get('room') == 'kiosk_link_1'] == ['unlock_pc', 'show_message']
    # Asking twice changes nothing.
    assert e.client.post(URL, headers=e.owner, json={'console_ids': [1]}).json['items'][0]['id'] == made.json['items'][0]['id']
    pc_says(e, unlock[0])
    e.whole.sweep(); e.whole.sweep()
    assert not commands(e, 'lock_pc') and len(commands(e, 'unlock_pc')) == 1
    engine().finish(engine().lock_row(runtime.id)); e.db.session.commit()
    e.whole.sweep()
    lock = commands(e, 'lock_pc')
    assert len(lock) == 1 and state(e)['state'] == 'locking'
    pc_says(e, lock[0]); e.whole.sweep()
    assert state(e)['state'] == 'done'
    assert e.client.get(URL, headers=e.owner).json['items'] == []


def test_lock_is_repeated_until_the_pc_confirms_even_after_being_offline(whole):
    e = whole
    runtime = opened(e)
    offline(e)
    engine().finish(engine().lock_row(runtime.id)); e.db.session.commit()
    e.whole.sweep()
    assert state(e)['state'] == 'locking' and not commands(e, 'lock_pc')
    offline(e, 0); e.whole.sweep()
    pc_says(e, commands(e, 'lock_pc')[0], 'failed', 'The kiosk app restarted'); e.whole.sweep()
    assert len(commands(e, 'lock_pc')) == 2
    e.db.session.execute(text("UPDATE pc_remote_commands SET expires_at=:t WHERE status IN ('queued','sent')"),
                         {'t': datetime.utcnow() - timedelta(minutes=1)}); e.db.session.commit()
    e.whole.sweep()
    assert len(commands(e, 'lock_pc')) == 3 and state(e)['state'] == 'locking'
    pc_says(e, commands(e, 'lock_pc')[2]); e.whole.sweep()
    assert state(e)['state'] == 'done'


def test_an_unlock_the_pc_never_got_is_withdrawn_when_the_session_ends(whole):
    e = whole
    runtime, _qr = active(e)
    e.client.post(URL, headers=e.owner, json={'console_ids': [1]})
    engine().finish(engine().lock_row(runtime.id)); e.db.session.commit()
    e.whole.sweep()
    assert commands(e, 'unlock_pc')[0]['status'] == 'cancelled'
    assert [c['action'] for c in e.client.get('/api/kiosk/commands', headers=PC1).json['items']
            if c['action'] != 'show_message'] == ['lock_pc']


def test_chosen_at_start_waits_for_that_booking_to_run_on_the_pc(whole):
    e = whole
    e.db.session.execute(text("INSERT INTO bookings(id,user_id,game_id,slot_id,status,squad_details) VALUES(999,1,100,100,'checked_in','{}')"))
    e.db.session.commit()
    made = e.client.post(URL, headers=e.owner, json={'console_ids': [1], 'booking_ids': [999]})
    assert made.json['items'][0]['state'] == 'waiting', made.json
    e.whole.sweep()
    # Somebody else's session on that PC is not handed over.
    runtime, _qr = active(e)
    e.whole.sweep(); assert not commands(e, 'unlock_pc')
    runtime.source_kind = 'booking'; runtime.source_id = '999'; runtime.booking_ids = [999]; e.db.session.commit()
    e.whole.sweep()
    assert state(e)['attached_at'] and not commands(e, 'unlock_pc')  # the kiosk is still opening its session screen
    e.db.session.execute(text('UPDATE pc_whole_sessions SET attached_at=:t'), {'t': datetime.utcnow() - timedelta(seconds=7)}); e.db.session.commit()
    e.whole.sweep()
    assert len(commands(e, 'unlock_pc')) == 1 and state(e)['state'] == 'open'


def test_a_booking_that_never_runs_never_unlocks(whole):
    e = whole
    e.db.session.execute(text("INSERT INTO bookings(id,user_id,game_id,slot_id,status) VALUES(999,1,100,100,'checked_in')")); e.db.session.commit()
    e.client.post(URL, headers=e.owner, json={'console_ids': [1], 'booking_ids': [999]})
    e.db.session.execute(text("UPDATE bookings SET status='cancelled' WHERE id=999")); e.db.session.commit()
    e.whole.sweep()
    assert state(e)['state'] == 'done' and not commands(e, 'unlock_pc', 'lock_pc')


def test_back_to_the_kiosk_and_the_next_hand_over_waits_for_that_lock(whole):
    e = whole
    opened(e)
    assert e.client.post(f'{URL}/1/end', headers=e.owner).json['state'] == 'locking'
    assert e.client.post(f'{URL}/1/end', headers=e.owner).status_code == 409
    again = e.client.post(URL, headers=e.owner, json={'console_ids': [1]})
    assert again.json['items'][0]['state'] == 'waiting' and len(commands(e, 'unlock_pc')) == 1
    pc_says(e, commands(e, 'lock_pc')[0]); e.whole.sweep(); e.whole.sweep()
    assert len(commands(e, 'unlock_pc')) == 2 and state(e)['state'] == 'open'


def test_lock_pc_from_the_pcs_page_ends_the_hand_over(whole):
    e = whole
    opened(e)
    e.client.post('/api/cafe/1/pc-commands', headers=e.owner, json={'action': 'lock_pc', 'console_ids': [1]})
    pc_says(e, commands(e, 'lock_pc')[0]); e.whole.sweep()
    assert state(e)['state'] == 'done' and len(commands(e, 'unlock_pc')) == 1


def test_time_left_is_shown_once_per_step(whole):
    e = whole
    runtime = opened(e)
    def left(minutes):
        runtime.reserved_until = datetime.utcnow() + timedelta(minutes=minutes); e.db.session.commit()
        e.whole.sweep(); e.whole.sweep()
        return [json.loads(json.dumps(c['params']))['text'] for c in commands(e, 'show_message')][1:]
    assert left(30) == []
    assert len(left(9)) == 1 and '9 min left' in left(9)[0]
    assert len(left(4)) == 2
    assert len(left(40)) == 2  # time added
    assert len(left(9)) == 3
    runtime.rolling = True
    assert len(left(1)) == 3  # time adds itself


def test_only_pcs_and_roles_that_can(whole, monkeypatch):
    e = whole
    active(e)
    staff = auth(staff_token(e, 'staff'))
    assert e.client.post(URL, headers=staff, json={'console_ids': [1]}).status_code == 403
    assert e.client.get(URL, headers=staff).status_code == 403
    assert e.client.post(URL, headers=e.owner, json={'console_ids': [99]}).status_code == 404
    assert e.client.post(URL, headers=e.owner, json={'console_ids': ['1']}).status_code == 400
    pcs = {p['console_id']: p['problem'] for p in e.client.get(URL, headers=e.owner).json['pcs']}
    assert pcs[1] is None and 'latest kiosk' in pcs[2]
    offline(e)
    refused = e.client.post(URL, headers=e.owner, json={'console_ids': [1]})
    assert refused.status_code == 409 and 'offline' in refused.json['error']
    offline(e, 0)
    e.client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL))
    assert 'latest kiosk' in e.client.post(URL, headers=e.owner, json={'console_ids': [1]}).json['error']


def test_no_session_no_hand_over_and_503_before_the_migration(whole):
    e = whole
    assert 'No session' in e.client.post(URL, headers=e.owner, json={'console_ids': [1]}).json['error']
    e.db.session.execute(text('DROP TABLE pc_whole_sessions')); e.db.session.commit()
    assert e.client.get(URL, headers=e.owner).status_code == 503
    e.whole.sweep()
