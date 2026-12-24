"""A session runs but its PC stayed on the lock screen: the dashboard sees it and starts it again.
Real PostgreSQL (CAFE_TEST_DATABASE_URL)."""
from datetime import datetime, timedelta, timezone
import importlib.util
import sys
from unittest.mock import Mock

import pytest
from sqlalchemy import text

from test_cafe_wallet import env, auth, staff_token  # noqa: F401
from test_pc_remote import ALL, PC1, ROOT, api, inventory, postgres_only, set_role  # noqa: F401
from test_session_extensions import active, engine

URL = '/api/cafe/1/pc-session-starts'


@pytest.fixture
def pc(api, monkeypatch):
    """Booking 999 was started from the dashboard on console 1; the PC heard nothing."""
    e = api
    for name in ('pc_control', 'pc_session_start'):
        spec = importlib.util.spec_from_file_location(f'app.services.{name}', ROOT / f'app/services/{name}.py')
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        monkeypatch.setattr(sys.modules['app.services'], name, module, raising=False)
        spec.loader.exec_module(module)
    from app.services import websocket_service
    e.kiosk = websocket_service._emit_to_kiosk = Mock()
    with e.app.app_context():
        raw = e.db.engine.raw_connection()
        try:
            raw.cursor().execute((ROOT / 'sql/20261013_pc_command_ack.sql').read_text())
            raw.cursor().execute((ROOT / 'sql/20261214_pc_remote_control.sql').read_text()); raw.commit()
        finally:
            raw.close()
        from app.services.cafe_slot_reservations import local_window
        for name, kind in [('user_id', 'integer'), ('game_id', 'integer'), ('username', 'varchar')]:
            e.db.session.execute(text(f'ALTER TABLE vendor_1_dashboard ADD COLUMN {name} {kind}'))
        now = datetime.utcnow()
        local, _ = local_window(now, now)
        start = local.replace(minute=30 * (local.minute // 30), second=0, microsecond=0)
        end = start + timedelta(minutes=30)
        e.db.session.execute(text("""INSERT INTO bookings(id,user_id,game_id,slot_id,status,squad_details)
            VALUES(999,1,100,100,'checked_in',CAST(:d AS json))"""), {'d': '{"assigned_console_ids":[1],"slot_units":1}'})
        e.db.session.execute(text("""INSERT INTO vendor_1_dashboard(console_id,book_status,book_id,date,start_time,end_time,user_id,game_id,username)
            VALUES(1,'current',999,:day,:start,:end,1,100,'Test')"""), {'day': start.date(), 'start': start.time(), 'end': end.time()})
        e.db.session.commit()
        e.client = e.app.test_client()
        e.owner = auth(staff_token(e, 'owner'))
        e.client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL))
        from app.services.kiosk_runtime import notify_console_runtime
        notify_console_runtime(1, [1])
        yield e


def started_ago(e, seconds):
    e.db.session.execute(text("UPDATE pc_session_commands SET created_at=now()-make_interval(secs=>:s)"), {'s': seconds})
    e.db.session.execute(text("UPDATE kiosk_runtime_sessions SET last_seen_at=:t"), {'t': datetime.utcnow() - timedelta(seconds=seconds)})
    e.db.session.commit()


def on_screen(e, state):
    assert e.client.post('/api/kiosk/activity', headers=PC1, json={'state': state}).status_code == 200


def shown(e):
    got = e.client.get(URL, headers=e.owner)
    assert got.status_code == 200, got.json
    return {i['console_id']: i['state'] for i in got.json['items']}


def test_the_dashboard_sees_a_pc_that_stayed_locked(pc):
    e = pc
    on_screen(e, 'locked')
    assert shown(e) == {1: 'starting'}
    started_ago(e, 45)
    assert shown(e) == {1: 'locked'}
    # The report is old but nothing changed since: still locked.
    e.db.session.execute(text("UPDATE kiosk_pc_activity SET updated_at=updated_at - interval '1 hour'")); e.db.session.commit()
    assert shown(e) == {1: 'locked'}
    # The kiosk's session timer reports in: it is playing.
    assert e.client.get('/api/kiosk/session', headers=PC1).json['session']
    assert shown(e) == {1: 'playing'}


def test_offline_and_older_kiosks(pc):
    e = pc
    started_ago(e, 45)
    assert shown(e) == {1: 'unknown'}
    e.db.session.execute(text('UPDATE kiosk_pc_presence SET last_seen_at=:t'), {'t': datetime.utcnow() - timedelta(minutes=5)}); e.db.session.commit()
    assert shown(e) == {1: 'offline'}


def test_start_on_pc_long_after_the_start(pc):
    e = pc
    on_screen(e, 'locked')
    started_ago(e, 40 * 60)
    from app.services import kiosk_unlock_redelivery as redelivery
    link = e.db.session.get(e.Link, 1)
    later = datetime.now(timezone.utc) + timedelta(minutes=40)  # past any slot start in this half hour
    assert redelivery.pending_unlock(link, now=later) is None  # the automatic retry gives up
    before = e.db.session.execute(text('SELECT id FROM pc_session_commands')).scalar()
    booked = e.db.session.execute(text('SELECT started_at, paid_until, reserved_until FROM kiosk_runtime_sessions')).all()
    e.kiosk.reset_mock()

    got = e.client.post(f'{URL}/1', headers=e.owner, json={})
    assert got.status_code == 200 and got.json['booking_id'] == 999 and got.json['online'] is True, got.json
    console, event, data = e.kiosk.call_args.args
    assert (console, event, data['booking_id']) == (1, 'unlock_request', 999)
    assert e.db.session.execute(text('SELECT id FROM pc_session_commands')).scalar() != before
    # A PC whose socket is down gets it from its next lock-screen poll.
    redelivery._last_poll.clear()
    reply = e.client.get('/api/cafe/agent/session', headers=PC1).json
    assert reply['state'] == 'active' and reply['booking_ids'] == [999]
    # Time and billing are untouched.
    assert e.db.session.execute(text('SELECT started_at, paid_until, reserved_until FROM kiosk_runtime_sessions')).all() == booked
    assert e.db.session.execute(text("SELECT count(*) FROM cafe_activity_audit WHERE action='pc.session_start_resent'")).scalar() == 1


def test_only_a_running_session_on_this_cafes_pc(pc):
    e = pc
    assert e.client.post(f'{URL}/2', headers=e.owner, json={}).status_code == 409
    assert e.client.post(f'{URL}/777', headers=e.owner, json={}).status_code == 404
    assert e.client.post(f'{URL}/1', json={}).status_code == 401
    # The session ended.
    e.db.session.execute(text("UPDATE vendor_1_dashboard SET book_status='completed'"))
    e.db.session.execute(text("UPDATE kiosk_runtime_sessions SET ended_at=:t, console_claim=NULL"), {'t': datetime.utcnow()})
    e.db.session.commit()
    e.kiosk.reset_mock()
    got = e.client.post(f'{URL}/1', headers=e.owner, json={})
    assert got.status_code == 409 and 'No session is running' in got.json['error']
    assert not e.kiosk.called


def test_a_stale_session_holding_the_pc_does_not_stop_the_unlock(pc, monkeypatch):
    e = pc
    from app.services import kiosk_runtime
    e.db.session.execute(text('TRUNCATE kiosk_runtime_sessions CASCADE')); e.db.session.commit()
    def held(*_):
        raise e.s.CafeError('This console already has an enrolled session', 409)
    monkeypatch.setattr(engine(), 'attach', held)
    e.kiosk.reset_mock()
    kiosk_runtime.notify_console_runtime(1, [1])
    assert e.kiosk.call_args.args[:2] == (1, 'unlock_request')
