"""Late, early and overnight check-ins (real PostgreSQL, see test_cafe_wallet)."""
import ast
import importlib.util
import sys
import types
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import text

from test_cafe_wallet import env  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parents[1]
D = date(2026, 12, 21)
D2 = D + timedelta(days=1)


def at(hour, minute=0, day=D):
    return datetime.combine(day, time(hour, minute))


@pytest.fixture
def cafe(env, monkeypatch):
    """Hourly slots all day (id 1000+hour), PCs 1 and 2, late arrivals get full time."""
    e = env
    spec = importlib.util.spec_from_file_location('app.services.late_start', ROOT / 'app/services/late_start.py')
    late = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, late)
    spec.loader.exec_module(late)
    with e.app.app_context():
        if e.db.engine.dialect.name != 'postgresql':
            pytest.skip('PostgreSQL only')
        run = lambda sql, **kw: e.db.session.execute(text(sql), kw)
        for name, kind in [('user_id', 'integer'), ('game_id', 'integer'), ('username', 'varchar')]:
            run(f'ALTER TABLE vendor_1_dashboard ADD COLUMN {name} {kind}')
        run('ALTER TABLE bookings ADD COLUMN start_at timestamptz, ADD COLUMN end_at timestamptz, '
            'ADD COLUMN duration_minutes integer, ADD COLUMN timing_mode varchar(10)')
        run('''CREATE TABLE vendor_flex_booking_settings(vendor_id integer PRIMARY KEY, flex_enabled boolean,
            late_arrival_policy varchar, allow_past_closing boolean DEFAULT false, partial_slot_grace_minutes integer DEFAULT 0)''')
        run("INSERT INTO vendor_flex_booking_settings VALUES (1,true,'shift_if_free')")
        run('DELETE FROM vendor_1_slot')
        for hour in range(24):
            run('INSERT INTO slots VALUES(:i,100,:s,:e)', i=1000 + hour, s=time(hour), e=time((hour + 1) % 24))
            for day in (D, D2):
                run('INSERT INTO vendor_1_slot VALUES(1,:i,:d,2,true)', i=1000 + hour, d=day)
        sys.modules['app.services.flex_bookings']._columns_ready = False
        e.db.session.commit()

        def book(bid, start, end, console=1, status='current', user=1, code=None):
            # The booking holds its own slot, like the booking service does.
            run('UPDATE vendor_1_slot SET available_slot=available_slot-1 WHERE slot_id=:s AND date=:d',
                s=1000 + start.hour, d=start.date())
            run("""INSERT INTO bookings(id,user_id,game_id,slot_id,status,squad_details,access_code_id)
                VALUES(:b,:u,100,:s,'confirmed',CAST(:q AS json),:c)""", b=bid, u=user, s=1000 + start.hour, c=code,
                q='{"slot_units":1,"booked_date":"%s"%s}' % (start.date(), ',"assigned_console_ids":[%d]' % console if status == 'current' else ''))
            run("""INSERT INTO vendor_1_dashboard(console_id,book_status,book_id,date,start_time,end_time,user_id,game_id)
                VALUES(:c,:st,:b,:d,:s,:e,:u,100)""", c=console, st=status, b=bid, d=start.date(), s=start.time(), e=end.time(), u=user)
            e.db.session.commit()

        def window(bid):
            r = run('SELECT date,start_time,end_time FROM vendor_1_dashboard WHERE book_id=:b', b=bid).one()
            begin, finish = datetime.combine(r[0], r[1]), datetime.combine(r[0], r[2])
            return begin, finish + timedelta(days=finish <= begin)

        def room(hour, day=D):
            return run('SELECT available_slot FROM vendor_1_slot WHERE slot_id=:s AND date=:d', s=1000 + hour, d=day).scalar()

        yield types.SimpleNamespace(e=e, run=run, late=late, book=book, window=window, room=room)


def test_late_check_in_gets_the_full_hour_and_holds_the_next_slot(cafe):
    cafe.book(5, at(20), at(21))
    assert cafe.late.start_from(1, [5], [1], at(20, 13)) == at(21, 13)
    assert cafe.window(5) == (at(20, 13), at(21, 13))
    assert (cafe.room(20), cafe.room(21), cafe.room(22)) == (1, 1, 2)
    row = cafe.run('SELECT timing_mode,duration_minutes,squad_details FROM bookings WHERE id=5').one()
    assert row[:2] == ('flex', 60) and row[2]['late_start']['booked_end'] == at(21).isoformat()
    # Ending the session gives the extra slot back once.
    sys.modules['app.services.flex_bookings'].release_flex_holds(1, 5)
    assert cafe.room(21) == 2


def test_late_check_in_does_not_lose_the_seconds_of_its_minute(cafe):
    cafe.book(5, at(20), at(21))
    assert cafe.late.start_from(1, [5], [1], at(20) + timedelta(seconds=40)) is None  # On time.
    assert cafe.late.start_from(1, [5], [1], at(20, 13) + timedelta(seconds=28)) == at(21, 14)
    assert cafe.window(5) == (at(20, 14), at(21, 14))


def test_cafe_that_keeps_the_booked_end_is_untouched(cafe):
    cafe.book(5, at(20), at(21))
    for change in ("late_arrival_policy='keep_end'", "late_arrival_policy='shift_if_free', flex_enabled=false"):
        cafe.run(f'UPDATE vendor_flex_booking_settings SET {change}')
        assert cafe.late.start_from(1, [5], [1], at(20, 13)) is None
    assert cafe.window(5) == (at(20), at(21)) and cafe.room(21) == 2


def test_on_time_early_and_expired_check_ins_do_not_move(cafe):
    cafe.book(5, at(20), at(21))
    for moment in (at(19, 56), at(20), at(21), at(21, 30)):
        assert cafe.late.start_from(1, [5], [1], moment) is None


def test_next_booking_on_the_pc_caps_the_time(cafe):
    cafe.book(5, at(20), at(21))
    cafe.book(6, at(21, 5), at(22), status='upcoming', user=2)
    assert cafe.late.start_from(1, [5], [1], at(20, 13)) == at(21, 5)
    assert cafe.window(5) == (at(20, 13), at(21, 5)) and cafe.window(6)[0] == at(21, 5)


def test_next_booking_right_after_keeps_the_booked_end(cafe):
    cafe.book(5, at(20), at(21))
    cafe.book(6, at(21), at(22), status='upcoming', user=2)
    assert cafe.late.start_from(1, [5], [1], at(20, 13)) is None
    assert cafe.window(5) == (at(20), at(21))


def test_full_next_slot_and_closing_time_keep_the_booked_end(cafe):
    cafe.book(5, at(20), at(21))
    cafe.run('UPDATE vendor_1_slot SET available_slot=0,is_available=false WHERE slot_id=1021 AND date=:d', d=D)
    assert cafe.late.start_from(1, [5], [1], at(20, 13)) is None
    cafe.run('DELETE FROM vendor_1_slot WHERE slot_id>=1021 AND date=:d', d=D)
    assert cafe.late.start_from(1, [5], [1], at(20, 13)) is None
    cafe.run('UPDATE vendor_flex_booking_settings SET allow_past_closing=true')
    assert cafe.late.start_from(1, [5], [1], at(20, 13)) == at(21, 13)


def test_two_hours_from_1140pm_late_check_in_after_midnight(cafe):
    cafe.book(5, at(23, 40), at(1, 40, D2))
    cafe.run("INSERT INTO cafe_slot_reservations VALUES('flex:5',1,:d,1000,1,NULL),('flex:5',1,:d,1001,1,NULL)", d=D2)
    cafe.run('UPDATE vendor_1_slot SET available_slot=1 WHERE slot_id IN (1000,1001) AND date=:d', d=D2)
    assert cafe.late.start_from(1, [5], [1], at(0, 10, D2)) == at(2, 10, D2)
    assert cafe.window(5) == (at(0, 10, D2), at(2, 10, D2))
    assert [cafe.room(h, D2) for h in (0, 1, 2, 3)] == [1, 1, 1, 2]
    # Its own 11 PM slot is still released on the date it was booked for.
    details = cafe.run('SELECT squad_details FROM bookings WHERE id=5').scalar()
    booking = types.SimpleNamespace(id=5, slot_id=1023)
    ext = sys.modules['app.services.session_extensions']
    ext.release_base_booking(types.SimpleNamespace(vendor_id=1, console_id=1, id='r' * 36), booking, details, {1}, {1})
    assert (cafe.room(23), cafe.room(23, D2)) == (2, 2)
    assert [cafe.room(h, D2) for h in (0, 1, 2)] == [2, 2, 2]


def test_back_to_back_visit_over_midnight_moves_as_one(cafe):
    cafe.book(5, at(23), at(0, 0, D2), code=9)
    cafe.book(6, at(0, 0, D2), at(1, 0, D2), code=9)
    assert cafe.late.start_from(1, [5, 6], [1], at(23, 20)) == at(1, 20, D2)
    assert cafe.window(5) == (at(23, 20), at(0, 20, D2))
    assert cafe.window(6) == (at(0, 20, D2), at(1, 20, D2))
    assert cafe.room(1, D2) == 1


def test_squad_stops_at_the_first_booking_on_any_of_its_pcs(cafe):
    cafe.book(5, at(20), at(21))
    cafe.run('UPDATE bookings SET squad_details=CAST(:q AS json) WHERE id=5',
             q='{"slot_units":2,"assigned_console_ids":[1,2],"booked_date":"2026-12-21"}')
    cafe.book(6, at(21, 10), at(22), console=2, status='upcoming', user=2)
    cafe.run('UPDATE vendor_1_slot SET available_slot=2 WHERE slot_id=1021')
    assert cafe.late.start_from(1, [5], [1, 2], at(20, 13)) == at(21, 10)
    assert cafe.room(21) == 0


def test_next_slot_bought_during_a_late_session_joins_it(cafe, monkeypatch):
    """Playing 13 minutes late (N:13 past the booked end), the gamer buys the next slot in the app."""
    e, kiosk = cafe.e, sys.modules['app.services.kiosk_runtime']
    routes = types.ModuleType('app.routes')
    routes._share_chain_access_code = lambda ids: cafe.run('UPDATE bookings SET access_code_id=9 WHERE id=ANY(:i)', i=ids)
    monkeypatch.setitem(sys.modules, 'app.routes', routes)
    now = datetime.now(cafe.late.IST).replace(tzinfo=None, second=0, microsecond=0)
    cafe.run('DELETE FROM vendor_1_slot')
    for offset in range(-1, 3):
        for hour in range(24):
            cafe.run('INSERT INTO vendor_1_slot VALUES(1,:i,:d,2,true)', i=1000 + hour, d=now.date() + timedelta(days=offset))
    hour = now.replace(minute=0)
    booked = hour + timedelta(hours=1)
    cafe.book(5, hour, booked)
    moment = hour + timedelta(minutes=13)
    assert cafe.late.start_from(1, [5], [1], moment) == booked + timedelta(minutes=13)
    # The PC session and the kiosk window run to the same new end.
    ist = lambda value: value.replace(tzinfo=cafe.late.IST).astimezone(timezone.utc).replace(tzinfo=None)
    e.db.session.execute(text("UPDATE bookings SET status='checked_in' WHERE id=5"))
    if kiosk.booking_window(1, 5, 1)['status'] == 'active':  # not while this hour's first 8 minutes run
        ext = sys.modules['app.services.session_extensions']
        runtime = ext.attach(e.db.session.get(e.Link, 1), {'kind': 'booking', 'id': '5'})
        assert (runtime.started_at, runtime.reserved_until) == (ist(moment), ist(booked + timedelta(minutes=13)))
        assert datetime.fromisoformat(kiosk.booking_window(1, 5, 1)['end_time'].rstrip('Z')) == runtime.reserved_until
    else:
        runtime = None
    cafe.book(6, booked, booked + timedelta(hours=1), console=-1, status='upcoming')
    assert kiosk.adopt_follow_on_bookings(1) == {1: [6]}
    assert cafe.window(6) == (booked + timedelta(minutes=13), booked + timedelta(minutes=73))
    if runtime:
        assert runtime.reserved_until == ist(booked + timedelta(minutes=73)) and runtime.booking_ids == [5, 6]


def test_desk_early_start_unlocks_the_pc_right_away(cafe):
    now = datetime.now(cafe.late.IST).replace(tzinfo=None, second=0, microsecond=0)
    kiosk = sys.modules['app.services.kiosk_runtime']
    cafe.run('DELETE FROM vendor_1_dashboard')
    cafe.run('ALTER TABLE available_games ADD COLUMN IF NOT EXISTS game_name varchar')
    start = now + timedelta(minutes=4)
    cafe.run("INSERT INTO bookings(id,user_id,game_id,slot_id,status,squad_details) VALUES(7,1,100,1000,'checked_in','{}')")
    cafe.run("""INSERT INTO vendor_1_dashboard(console_id,book_status,book_id,date,start_time,end_time,user_id,game_id)
        VALUES(1,'current',7,:d,:s,:e,1,100)""", d=start.date(), s=start.time(), e=(start + timedelta(hours=1)).time())
    assert kiosk.booking_window(1, 7, 1)['status'] == 'active'
    later = now + timedelta(minutes=20)
    cafe.run('UPDATE vendor_1_dashboard SET date=:d,start_time=:s,end_time=:e WHERE book_id=7',
             d=later.date(), s=later.time(), e=(later + timedelta(hours=1)).time())
    assert kiosk.booking_window(1, 7, 1)['status'] == 'expired'


def test_overnight_booking_is_not_a_no_show_until_it_really_ends(cafe):
    source = (ROOT / 'app/routes.py').read_text()
    sql = next(''.join(p.value if isinstance(p, ast.Constant) else 'vendor_1_dashboard' for p in n.values)
               for n in ast.walk(ast.parse(source)) if isinstance(n, ast.JoinedStr)
               and ':now_ist' in ''.join(p.value for p in n.values if isinstance(p, ast.Constant)))
    cafe.book(5, at(23, 40), at(1, 40, D2), console=-1, status='upcoming')
    cafe.book(6, at(20), at(21), console=-1, status='upcoming')
    cafe.book(7, at(23), at(0, 0, D2), console=-1, status='upcoming')
    overdue = lambda now: sorted(cafe.run(sql, now_ist=now).scalars())
    assert overdue(at(20, 59)) == []
    assert overdue(at(23, 59)) == [6]
    assert overdue(at(0, 5, D2)) == [7]
    assert overdue(at(1, 39, D2)) == []
    assert overdue(at(1, 41, D2)) == [5]
