"""Staff decide when a PC booking session ends: alert, hold, extend, end, push the
next gamer back, and the super admin strike rules. Real PostgreSQL (CAFE_TEST_DATABASE_URL)."""
import sys
import types
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import Table, text

from test_cafe_wallet import env, auth, staff_token  # noqa: F401


def se(): return sys.modules['app.services.session_extensions']
def ed(): return sys.modules['app.services.session_end_decision']
def models(): return sys.modules['app.models.session_extension']

ACTOR = {'id': '1', 'name': 'Sam'}


@pytest.fixture(autouse=True)
def postgres_only(env):
    if not env.pg:
        pytest.skip('needs CAFE_TEST_DATABASE_URL (PostgreSQL)')


def booking_runtime(e, monkeypatch, hold=True, hold_minutes=10):
    """A checked-in booking on PC 1 for the current 30-minute slot, enrolled on the kiosk."""
    from app.services.cafe_slot_reservations import local_window
    booking_table = Table('bookings', e.db.metadata, autoload_with=e.db.engine)
    class Booking(e.db.Model): __table__ = booking_table
    mod = types.ModuleType('app.models.booking'); mod.Booking = Booking
    monkeypatch.setitem(sys.modules, mod.__name__, mod)
    for name, kind in [('user_id', 'integer'), ('game_id', 'integer'), ('username', 'varchar')]:
        e.db.session.execute(text(f'ALTER TABLE vendor_1_dashboard ADD COLUMN {name} {kind}'))
    now = datetime.utcnow(); local, _ = local_window(now, now)
    start = local.replace(minute=30 * (local.minute // 30), second=0, microsecond=0); end = start + timedelta(minutes=30)
    slot = 100 + start.hour * 2 + start.minute // 30
    e.db.session.execute(text("""INSERT INTO bookings(id,user_id,game_id,slot_id,status,squad_details)
        VALUES(999,1,100,:slot,'checked_in',CAST(:d AS json))"""), {'slot': slot, 'd': '{"assigned_console_ids":[1],"slot_units":1}'})
    e.db.session.execute(text("""INSERT INTO vendor_1_dashboard(console_id,book_status,book_id,date,start_time,end_time,user_id,game_id,username)
        VALUES(1,'current',999,:day,:start,:end,1,100,'Rahul')"""), {'day': start.date(), 'start': start.time(), 'end': end.time()})
    if hold is not None:
        e.db.session.add(models().SessionExtensionPolicy(vendor_id=1, end_hold_enabled=hold, end_hold_minutes=hold_minutes))
    e.db.session.commit()
    from app.services.slot_capacity import reserve_slot
    reserve_slot(e.db.session, 1, slot, start.date()); e.db.session.commit()
    row = se().attach(e.db.session.get(e.Link, 1), {'kind': 'booking', 'id': '999'}); e.db.session.commit()
    return row.id, row.reserved_until, end


def next_booking(e, local_end, offset_minutes, booking_id=1000, length=30, console=1):
    """Another gamer's upcoming booking on the same PC, starting offset minutes after the current one ends."""
    start = local_end + timedelta(minutes=offset_minutes); end = start + timedelta(minutes=length)
    e.db.session.execute(text("""INSERT INTO bookings(id,user_id,game_id,slot_id,status,squad_details)
        VALUES(:id,2,100,100,'confirmed',CAST(:d AS json))"""), {'id': booking_id, 'd': f'{{"assigned_console_ids":[{console}]}}'})
    e.db.session.execute(text("""INSERT INTO vendor_1_dashboard(console_id,book_status,book_id,date,start_time,end_time,user_id,game_id,username)
        VALUES(:c,'upcoming',:id,:day,:start,:end,2,100,'Asha')"""),
        {'c': console, 'id': booking_id, 'day': start.date(), 'start': start.time(), 'end': end.time()})
    e.db.session.commit()
    return start, end


def clock(monkeypatch, when):
    class Clock(datetime):
        @classmethod
        def utcnow(cls): return when
    monkeypatch.setattr(se(), 'datetime', Clock)


def get(e, rid):
    e.db.session.expire_all()
    return e.db.session.get(models().RuntimeSession, rid)


def tick(e, monkeypatch, rid, when):
    clock(monkeypatch, when)
    row = get(e, rid); row.last_seen_at = when; e.db.session.commit()
    se().tick()
    return get(e, rid)


def locked(e, rid):
    return se().lock_row(rid, vendor_id=1)


def test_alert_then_hold_is_granted_and_billed_per_second(env, monkeypatch):
    e = env
    with e.app.app_context():
        rid, boundary, _ = booking_runtime(e, monkeypatch)
        row = tick(e, monkeypatch, rid, boundary - timedelta(minutes=6))
        assert not row.end_decision
        row = tick(e, monkeypatch, rid, boundary - timedelta(minutes=4))
        snap = se().snapshot(row)['end_decision']
        assert snap['status'] == 'awaiting_staff' and snap['can_hold'] and row.reserved_until == boundary
        assert models().SessionNotice.query.filter_by(runtime_id=rid, kind='end_decision_required').count() == 1
        events = [c for c in sys.modules['app.services.websocket_service'].socketio.emit.call_args_list
                  if c.args and c.args[0] == 'session.end_decision']
        assert events and events[-1].args[1]['runtime_id'] == rid and events[-1].kwargs['room'] == 'vendor_1'
        assert events[-1].args[1]['gamer_name'] and events[-1].args[1]['console_name'] and events[-1].args[1]['can_hold']
        row = tick(e, monkeypatch, rid, boundary - timedelta(seconds=80))
        assert row.reserved_until == boundary + timedelta(minutes=10)
        assert row.status == 'staff_hold' and row.reason == 'staff_decision_pending'
        snap = se().snapshot(row)
        assert snap['end_decision']['status'] == 'hold' and snap['play_allowed']
        assert snap['extension']['reason_code'] == 'staff_decision_pending'
        part = [p for p in se().segments(row) if not p.is_overrun][0]
        assert part.credit_basis == 'pay_at_desk' and part.starts_at == boundary and part.amount > 0
        # Played three minutes of the ten-minute hold: only those are charged.
        clock(monkeypatch, boundary + timedelta(minutes=3))
        row = locked(e, rid); se().finish(row, boundary + timedelta(minutes=3)); e.db.session.commit()
        due = se().snapshot(row)['billing']['amount_due_paise']
        assert 0 < due < part.amount


def test_hold_is_clipped_to_the_next_booking(env, monkeypatch):
    e = env
    with e.app.app_context():
        rid, boundary, local_end = booking_runtime(e, monkeypatch)
        next_booking(e, local_end, 6)
        tick(e, monkeypatch, rid, boundary - timedelta(minutes=4))
        row = tick(e, monkeypatch, rid, boundary - timedelta(seconds=80))
        assert row.reserved_until == boundary + timedelta(minutes=6)
        snap = se().snapshot(row)['end_decision']
        assert snap['status'] == 'hold' and snap['next_booking_at'] == ed().stamp(boundary + timedelta(minutes=6))


def test_back_to_back_booking_gets_no_hold(env, monkeypatch):
    e = env
    with e.app.app_context():
        rid, boundary, local_end = booking_runtime(e, monkeypatch)
        next_booking(e, local_end, 0)
        row = tick(e, monkeypatch, rid, boundary - timedelta(minutes=4))
        assert se().snapshot(row)['end_decision']['can_hold'] is False
        row = tick(e, monkeypatch, rid, boundary - timedelta(seconds=80))
        assert row.reserved_until == boundary and row.status != 'staff_hold'
        assert se().snapshot(row)['end_decision']['status'] == 'awaiting_staff'
        assert not [p for p in se().segments(row) if not p.is_overrun]


def test_hold_off_keeps_the_old_behaviour(env, monkeypatch):
    e = env
    with e.app.app_context():
        rid, boundary, _ = booking_runtime(e, monkeypatch, hold=False)
        row = tick(e, monkeypatch, rid, boundary - timedelta(minutes=4))
        row = tick(e, monkeypatch, rid, boundary - timedelta(seconds=80))
        assert not row.end_decision and row.reserved_until == boundary
        assert se().snapshot(row)['end_decision']['status'] == 'none'


def test_staff_extend_turns_the_hold_into_paid_time(env, monkeypatch):
    e = env
    with e.app.app_context():
        rid, boundary, _ = booking_runtime(e, monkeypatch)
        tick(e, monkeypatch, rid, boundary - timedelta(minutes=4))
        tick(e, monkeypatch, rid, boundary - timedelta(seconds=80))
        clock(monkeypatch, boundary + timedelta(minutes=2))
        row = locked(e, rid)
        ed().staff_extend(row, {'minutes': 30, 'idempotency_key': 'staff-extend-30'}, ACTOR); e.db.session.commit()
        row = get(e, rid)
        assert row.reserved_until == boundary + timedelta(minutes=30) and row.status == 'active'
        snap = se().snapshot(row)['end_decision']
        assert snap['status'] == 'extended' and snap['extended_minutes'] == 30
        parts = [p for p in se().segments(row) if not p.is_overrun]
        assert len(parts) == 1 and parts[0].ends_at == boundary + timedelta(minutes=30)
        # Same key replays; it does not add another 30 minutes.
        ed().staff_extend(locked(e, rid), {'minutes': 30, 'idempotency_key': 'staff-extend-30'}, ACTOR); e.db.session.commit()
        assert get(e, rid).reserved_until == boundary + timedelta(minutes=30)


def test_staff_extend_before_the_end_and_conflict(env, monkeypatch):
    e = env
    with e.app.app_context():
        rid, boundary, local_end = booking_runtime(e, monkeypatch)
        next_booking(e, local_end, 10)
        tick(e, monkeypatch, rid, boundary - timedelta(minutes=4))
        clock(monkeypatch, boundary - timedelta(minutes=3))
        with pytest.raises(e.s.CafeError) as err:
            ed().staff_extend(locked(e, rid), {'minutes': 30, 'idempotency_key': 'too-long-extend'}, ACTOR)
        assert err.value.status == 409 and 'next booking' in err.value.message and 'up to 10 min' in err.value.message
        e.db.session.rollback()
        ed().staff_extend(locked(e, rid), {'minutes': 10, 'idempotency_key': 'fits-extend'}, ACTOR); e.db.session.commit()
        assert get(e, rid).reserved_until == boundary + timedelta(minutes=10)
        with pytest.raises(e.s.CafeError):
            ed().staff_extend(locked(e, rid), {'minutes': 3, 'idempotency_key': 'short-extend'}, ACTOR)


def test_staff_end_gives_one_minute_then_ends(env, monkeypatch):
    e = env
    with e.app.app_context():
        rid, boundary, _ = booking_runtime(e, monkeypatch)
        tick(e, monkeypatch, rid, boundary - timedelta(minutes=4))
        tick(e, monkeypatch, rid, boundary - timedelta(seconds=80))
        when = boundary + timedelta(minutes=1)
        clock(monkeypatch, when)
        ed().staff_end(locked(e, rid), {'idempotency_key': 'staff-end-now'}, ACTOR); e.db.session.commit()
        row = get(e, rid)
        assert row.stop_at == when + timedelta(seconds=60) and se().snapshot(row)['end_decision']['status'] == 'ending'
        assert se().snapshot(row)['play_allowed']
        row = tick(e, monkeypatch, rid, when + timedelta(seconds=65))
        assert row.ended_at == when + timedelta(seconds=60)


def test_hold_expiry_ends_the_session_at_hold_until(env, monkeypatch):
    e = env
    with e.app.app_context():
        rid, boundary, _ = booking_runtime(e, monkeypatch, hold_minutes=5)
        tick(e, monkeypatch, rid, boundary - timedelta(minutes=4))
        tick(e, monkeypatch, rid, boundary - timedelta(seconds=80))
        hold_until = boundary + timedelta(minutes=5)
        row = tick(e, monkeypatch, rid, hold_until - timedelta(seconds=30))
        assert row.ended_at is None
        row = tick(e, monkeypatch, rid, hold_until + timedelta(seconds=3))
        assert row.ended_at == hold_until and se().snapshot(row)['end_decision']['status'] == 'ending'
        assert models().SessionNotice.query.filter_by(runtime_id=rid, kind='end_decision_hold_expired').count() == 1
        assert se().snapshot(row)['billing']['amount_due_paise'] > 0


def test_gamer_stop_clears_the_decision(env, monkeypatch):
    e = env
    with e.app.app_context():
        rid, boundary, _ = booking_runtime(e, monkeypatch)
        tick(e, monkeypatch, rid, boundary - timedelta(minutes=4))
        se().stop(locked(e, rid), {'idempotency_key': 'gamer-stop-now', 'mode': 'now'}); e.db.session.commit()
        row = get(e, rid)
        assert row.ended_at and se().snapshot(row)['end_decision']['status'] == 'none'


def _delay(e, rid, minutes, key):
    return ed().delay_next(locked(e, rid), {'minutes': minutes, 'idempotency_key': key, 'reason': 'Gamer finishing a match'}, ACTOR)


def test_delay_next_shifts_booking_records_strike_and_lengthens_hold(env, monkeypatch):
    e = env
    with e.app.app_context():
        for name, kind in [('start_at', 'timestamptz'), ('end_at', 'timestamptz'), ('duration_minutes', 'integer'), ('timing_mode', 'varchar(10)')]:
            e.db.session.execute(text(f'ALTER TABLE bookings ADD COLUMN {name} {kind}'))
        e.db.session.commit()
        rid, boundary, local_end = booking_runtime(e, monkeypatch)
        start, end = next_booking(e, local_end, 5)
        tick(e, monkeypatch, rid, boundary - timedelta(minutes=4))
        row = tick(e, monkeypatch, rid, boundary - timedelta(seconds=80))
        assert row.reserved_until == boundary + timedelta(minutes=5)
        clock(monkeypatch, boundary - timedelta(seconds=60))
        info = _delay(e, rid, 10, 'delay-next-10'); e.db.session.commit()
        moved = e.db.session.execute(text('SELECT date,start_time,end_time FROM vendor_1_dashboard WHERE book_id=1000')).mappings().one()
        assert (moved['start_time'], moved['end_time']) == ((start + timedelta(minutes=10)).time(), (end + timedelta(minutes=10)).time())
        flex = e.db.session.execute(text('SELECT timing_mode,duration_minutes FROM bookings WHERE id=1000')).mappings().one()
        assert flex['timing_mode'] == 'flex' and flex['duration_minutes'] == 30  # full time kept
        strike = models().DelayStrike.query.one()
        assert strike.delayed_booking_id == 1000 and strike.minutes == 10 and strike.vendor_id == 1
        assert info['strikes']['count'] == 1 and info['strikes']['limit'] == 5
        row = get(e, rid)
        assert row.reserved_until == boundary + timedelta(minutes=10)  # hold now runs its full length
        assert se().snapshot(row)['end_decision']['next_booking_at'] == ed().stamp(boundary + timedelta(minutes=15))
        # One push per booking, and replays do not add strikes.
        _delay(e, rid, 10, 'delay-next-10'); e.db.session.commit()
        assert models().DelayStrike.query.count() == 1
        with pytest.raises(e.s.CafeError) as err:
            _delay(e, rid, 5, 'delay-next-again')
        assert err.value.status == 409 and 'already pushed' in err.value.message


def test_delay_minutes_capped_by_policy(env, monkeypatch):
    e = env
    with e.app.app_context():
        rid, boundary, local_end = booking_runtime(e, monkeypatch)
        next_booking(e, local_end, 0)
        clock(monkeypatch, boundary - timedelta(minutes=3))
        with pytest.raises(e.s.CafeError) as err:
            _delay(e, rid, 20, 'delay-too-many')
        assert err.value.status == 409 and '15' in err.value.message


def _strike(e, days_ago=1, forgiven=False, booking=5000):
    now = datetime.utcnow()
    e.db.session.add(models().DelayStrike(id=str(uuid.uuid4()), vendor_id=1, delayed_booking_id=booking, minutes=5,
                                          actor='Sam (1)', created_at=now - timedelta(days=days_ago),
                                          forgiven_at=now if forgiven else None, forgiven_by='Hash' if forgiven else None))


def test_strike_limit_blocks_and_forgiven_or_old_strikes_do_not_count(env, monkeypatch):
    e = env
    with e.app.app_context():
        rid, boundary, local_end = booking_runtime(e, monkeypatch)
        next_booking(e, local_end, 0)
        e.db.session.add(models().DelayStrikePolicy(vendor_id=0, max_strikes=2, window_days=30, max_delay_minutes=15,
                                                    max_delays_per_booking=1, action_at_limit='block_delays_and_flag'))
        _strike(e, booking=5001); _strike(e, booking=5002); e.db.session.commit()
        clock(monkeypatch, boundary - timedelta(minutes=3))
        status = ed().strike_status(1)
        assert status['blocked'] and status['flagged'] and status['count'] == 2
        with pytest.raises(e.s.CafeError) as err:
            _delay(e, rid, 5, 'delay-blocked')
        assert err.value.status == 403 and '2 of 2' in err.value.message
        e.db.session.rollback()
        # Forgive one, and age the other out of the 30-day window.
        first, second = models().DelayStrike.query.order_by(models().DelayStrike.delayed_booking_id).all()
        ed().forgive(first.id, 'Power cut at the cafe', 'Asha (Hash)')
        second.created_at = datetime.utcnow() - timedelta(days=31); e.db.session.commit()
        assert ed().strike_status(1)['count'] == 0
        _delay(e, rid, 5, 'delay-after-forgive'); e.db.session.commit()
        assert ed().strike_status(1)['count'] == 1
        with pytest.raises(e.s.CafeError):
            ed().forgive(first.id, 'again', 'Asha')


def test_cafe_override_and_owner_warning(env, monkeypatch):
    e = env
    with e.app.app_context():
        ed().save_policy(1, {'max_strikes': 3}, 'Asha'); e.db.session.commit()
        policy = ed().effective_policy(1)
        assert policy['max_strikes'] == 3 and policy['warn_at'] == 2 and policy['has_override']
        assert ed().effective_policy(2)['max_strikes'] == 5
        with pytest.raises(e.s.CafeError):
            ed().save_policy(0, {'max_strikes': 0}, 'Asha')
        with pytest.raises(e.s.CafeError):
            ed().save_policy(0, {'action_at_limit': 'ban'}, 'Asha')


def test_http_staff_actions_strikes_and_policy(env, monkeypatch):
    e = env
    with e.app.app_context():
        rid, boundary, _ = booking_runtime(e, monkeypatch, hold=None)
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        bad = client.put('/api/cafe/1/extension-policy', headers=owner, json={'self_qr_credit_mode': 'automatic',
                         'credit_limit_paise': None, 'end_hold_enabled': True, 'end_hold_minutes': 31})
        assert bad.status_code == 400
        ok = client.put('/api/cafe/1/extension-policy', headers=owner, json={'self_qr_credit_mode': 'automatic',
                        'credit_limit_paise': None, 'end_hold_enabled': True, 'end_hold_minutes': 12})
        assert ok.status_code == 200 and ok.json['end_hold_enabled'] and ok.json['end_hold_minutes'] == 12
        # Older clients that omit the new fields keep them.
        again = client.put('/api/cafe/1/extension-policy', headers=owner, json={'self_qr_credit_mode': 'automatic', 'credit_limit_paise': None})
        assert again.json['end_hold_enabled'] and again.json['end_hold_minutes'] == 12
        clock(monkeypatch, boundary - timedelta(minutes=3))
        result = client.post(f'/api/cafe/1/extensions/{rid}/staff-extend', headers=owner, json={'minutes': 15, 'idempotency_key': 'http-extend-15'})
        assert result.status_code == 200 and result.json['end_decision']['status'] == 'extended'
        assert result.json['reserved_until'] == ed().stamp(boundary + timedelta(minutes=15))
        end = client.post(f'/api/cafe/1/extensions/{rid}/staff-end', headers=owner, json={'idempotency_key': 'http-end-now'})
        assert end.status_code == 200 and end.json['end_decision']['status'] == 'ending'
        nothing = client.post(f'/api/cafe/1/extensions/{rid}/delay-next', headers=owner, json={'minutes': 5, 'idempotency_key': 'http-delay-none'})
        assert nothing.status_code == 409 and 'no upcoming booking' in nothing.json['error']
        strikes = client.get('/api/cafe/1/strikes', headers=owner)
        assert strikes.status_code == 200 and strikes.json['limit'] == 5 and strikes.json['count'] == 0


def test_super_admin_endpoints(env, monkeypatch):
    e = env
    with e.app.app_context():
        client = e.app.test_client()
        assert client.get('/api/admin/delay-strikes/policy').status_code in (401, 503)
        monkeypatch.setenv('SUPER_ADMIN_API_KEY', 'admin-key-for-tests')
        admin = {'x-admin-key': 'admin-key-for-tests'}
        assert client.get('/api/admin/delay-strikes/policy', headers={'x-admin-key': 'wrong'}).status_code == 401
        put = client.put('/api/admin/delay-strikes/policy', headers=admin, json={'max_strikes': 4, 'window_days': 14, 'actor': 'Asha'})
        assert put.status_code == 200 and put.json['global']['max_strikes'] == 4 and put.json['global']['window_days'] == 14
        cafe = client.put('/api/admin/delay-strikes/cafes/1/policy', headers=admin, json={'max_delay_minutes': 10, 'actor': 'Asha'})
        assert cafe.status_code == 200 and cafe.json['policy']['max_delay_minutes'] == 10 and cafe.json['policy']['max_strikes'] == 4
        _strike(e); e.db.session.commit()
        listing = client.get('/api/admin/delay-strikes/cafes', headers=admin)
        assert listing.status_code == 200 and listing.json['cafes'][0]['vendor_id'] == 1 and listing.json['cafes'][0]['count'] == 1
        detail = client.get('/api/admin/delay-strikes/cafes/1', headers=admin).json
        sid = detail['strikes'][0]['id']
        short = client.post(f'/api/admin/delay-strikes/strikes/{sid}/forgive', headers=admin, json={'reason': 'x'})
        assert short.status_code == 400
        forgiven = client.post(f'/api/admin/delay-strikes/strikes/{sid}/forgive', headers=admin, json={'reason': 'Gamer agreed', 'actor': 'Asha'})
        assert forgiven.status_code == 200 and forgiven.json['strike']['forgiven_by'] == 'Asha' and forgiven.json['status']['count'] == 0
        removed = client.delete('/api/admin/delay-strikes/cafes/1/policy', headers=admin)
        assert removed.status_code == 200 and removed.json['override'] is None


def test_migration_is_repeatable(env):
    e = env
    with e.app.app_context():
        from pathlib import Path
        script = (Path(__file__).parents[1] / 'sql/20261207_session_end_staff_decision.sql').read_text()
        conn = e.db.engine.raw_connection()
        try:
            conn.cursor().execute(script); conn.commit(); conn.cursor().execute(script); conn.commit()
        finally:
            conn.close()
        assert e.db.session.get(models().DelayStrikePolicy, 0).max_strikes == 5
