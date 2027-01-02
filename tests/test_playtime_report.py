"""Play time per station and day: the pure step on sample rows, then the real queries (CAFE_TEST_DATABASE_URL)."""
import importlib.util
import json
import os
import sys
import types
import uuid
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from test_owner_analytics import oa

ROOT = Path(__file__).resolve().parents[1]
D = date(2026, 12, 12)
NOW = datetime(2026, 12, 20, 12)
IST = timedelta(hours=5, minutes=30)


def _service():
    """Load the module on its own, as test_owner_analytics does."""
    names = ('app', 'app.extension', 'app.extension.extensions', 'app.services', 'app.services.owner_analytics_reports')
    saved = {n: sys.modules.get(n) for n in names}
    if saved['app.extension.extensions'] is None:
        for n in names[:2]:
            sys.modules.setdefault(n, types.ModuleType(n))
        sys.modules[names[2]] = types.ModuleType(names[2])
        sys.modules[names[2]].db = None
        if not hasattr(sys.modules['app'], '__path__'):
            sys.modules['app'].__path__ = [str(ROOT / 'app')]
    try:
        spec = importlib.util.spec_from_file_location('playtime_under_test', ROOT / 'app/services/playtime_report.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for n, mod in saved.items():
            if mod is None:
                sys.modules.pop(n, None)


pr = _service()


def at(hour, minute=0, day=D):
    return datetime.combine(day, time(hour, minute))


def booking(id, start, end, console=1, status='completed', user=5, day=D, **details):
    return dict(book_id=id, console_id=console, user_id=user, gamer=f'G{user}', date=day, start_time=start, end_time=end,
                book_status=status, booking_status='confirmed' if status == 'current' else status, squad_details=details)


def run(start, until, ended, bookings, console=1, seen=None, user=5, metered=None, kind='booking', source=None):
    """A PC run; times are given in IST and stored in UTC."""
    return dict(console_id=console, user_id=user, gamer=f'G{user}', source_kind=kind, source_id=source or str(bookings[0]),
                booking_ids=bookings, started_at=start - IST, reserved_until=until - IST, ended_at=ended and ended - IST,
                last_seen_at=(seen or ended) - IST, metered_until=metered and metered - IST)


def report(bookings=(), runs=(), qr=(), first=D, last=D, now=NOW, bills=None):
    return pr.compute(dict(start=first, end=last, now=now, bookings=list(bookings), runs=list(runs), qr=list(qr), bills=bills, consoles=[
        dict(id=1, console_number=1, console_type='pc'), dict(id=2, console_number=2, console_type='pc'),
        dict(id=3, console_number=1, console_type='ps5')]))


def minutes(result):
    return {c['name']: c['minutes'] for c in result['consoles']}


def test_booked_time_counts_when_nothing_better_was_recorded():
    r = report([booking(1, time(10), time(11)), booking(2, time(11), time(11, 30)), booking(3, time(15), time(16), console=3)])
    assert minutes(r) == {'PC 1': 90, 'PC 2': 0, 'PS5 1': 60}
    assert (r['total_minutes'], r['total_sessions']) == (150, 2)      # two slots in a row are one session
    assert [(s['console'], s['minutes']) for s in r['sessions']] == [('PC 1', 90), ('PS5 1', 60)]


def test_bookings_that_were_not_played_are_left_out():
    rows = [booking(i, time(10), time(11), status=s) for i, s in enumerate(('upcoming', 'discarded', 'cancelled', 'no_show'))]
    assert report(rows)['total_minutes'] == 0


def test_desk_end_shortens_or_extends_the_booked_time():
    one = lambda **d: report([booking(1, time(10), time(11), **d)])['total_minutes']
    assert one(released_at='2026-12-12T10:20:00') == 20
    assert one(released_at='2026-12-12T11:45:00') == 105
    assert one(released_at='2026-12-12T19:00:00') == 60               # staff forgot to end it
    assert one(early_release={'ended_at': '2026-12-12T10:30:00'}, released_at='2026-12-12T10:40:00') == 30
    # Only the last slot of a sitting runs over, and slots after the end were not played.
    slots = [booking(1, time(10), time(11), released_at='2026-12-12T11:15:00'), booking(2, time(11), time(12), released_at='2026-12-12T11:15:00')]
    assert report(slots)['total_minutes'] == 75


def test_pc_clock_wins_over_the_booking():
    rows = [booking(1, time(10), time(11), released_at='2026-12-12T15:00:00')]
    assert report(rows, [run(at(10), at(11), at(11, 40), [1])])['total_minutes'] == 100
    assert report(rows, [run(at(10), at(11), at(10, 25), [1])])['total_minutes'] == 25
    # The PC went offline at 11:10 and staff closed it at 2 PM; then the same, but staff charged until 2 PM.
    assert report(rows, [run(at(10), at(11), at(14), [1], seen=at(11, 10))])['total_minutes'] == 75
    assert report(rows, [run(at(10), at(11), at(14), [1], seen=at(11, 10), metered=at(14))])['total_minutes'] == 240
    # A run whose booking the owner discarded is not in the list of bookings.
    assert report([], [run(at(10), at(11), at(11), [1])])['total_minutes'] == 0


def test_running_sessions_count_up_to_now():
    assert report([booking(1, time(10), time(12), status='current')], now=at(10, 45))['total_minutes'] == 45
    assert report([booking(1, time(10), time(12), status='current')], [run(at(10), at(12), None, [1], seen=at(10, 45))],
                  now=at(10, 45))['total_minutes'] == 45


def test_play_past_midnight_is_split_between_the_days():
    rows, nxt = [booking(1, time(23), time(1))], D + timedelta(days=1)
    r = report(rows, last=nxt)
    assert [(d['minutes'], d['sessions']) for d in r['days']] == [(60, 1), (60, 0)]
    assert r['consoles'][0]['days'] == [60, 60] and [s['minutes'] for s in r['sessions']] == [120]
    assert report(rows, first=nxt, last=nxt)['total_minutes'] == 60


def test_sharing_squads_and_moves():
    shared = report([booking(1, time(10), time(11), console=3), booking(2, time(10, 30), time(11, 30), console=3, user=6)])
    assert minutes(shared)['PS5 1'] == 90 and shared['total_sessions'] == 2
    squad = report([booking(1, time(10), time(11), assigned_console_ids=[1, 2])])
    assert minutes(squad) == {'PC 1': 60, 'PC 2': 60, 'PS5 1': 0}
    assert minutes(report([booking(1, time(10), time(11), assigned_console_ids=[], released_console_ids=[1, 2])]))['PC 2'] == 60
    move = {'from': 1, 'to': 2, 'at': '2026-12-12T10:20:00', 'while_playing': True}
    rows = [booking(1, time(10), time(11), console=2, station_moves=[move])]
    for runs in ([], [run(at(10), at(11), at(11), [1], console=2)]):
        assert minutes(report(rows, runs)) == {'PC 1': 20, 'PC 2': 40, 'PS5 1': 0}


def test_scan_and_play_sessions_and_unknown_stations():
    qr = [dict(id='a', console_id=1, user_id=5, gamer='A', started_at=at(10) - IST, ends_at=at(11) - IST, ended_at=at(11, 20) - IST),
          dict(id='b', console_id=2, user_id=6, gamer='B', started_at=at(10) - IST, ends_at=at(11) - IST, ended_at=at(11) - IST)]
    r = report([booking(1, time(12), time(13), console=99), booking(2, time(12), time(13), console=-1)],
               [run(at(10), at(11), at(10, 30), [], console=2, kind='self_qr', source='b')], qr)
    assert minutes(r) == {'PC 1': 80, 'PC 2': 30, 'PS5 1': 0, 'Removed stations': 60, 'Station not recorded': 60}
    assert r['total_minutes'] == sum(d['minutes'] for d in r['days']) == 230
    json.dumps(r)


def test_sessions_carry_the_player_and_their_share_of_the_bill():
    bill = lambda g, f=0.0, u=0.0: {'gaming': g, 'food': f, 'unpaid': u}
    r = report([booking(1, time(10), time(11)), booking(2, time(11), time(12)),
                booking(3, time(14), time(15), user=6, assigned_console_ids=[1, 2])],
               qr=[dict(id='a', console_id=3, user_id=7, gamer='Q', started_at=at(10) - IST, ends_at=at(11) - IST, ended_at=at(11) - IST)],
               bills={1: bill(100.0, 40.0), 2: bill(100.0, u=100.0), 3: bill(300.0)})
    got = [(s['console_id'], s['user_id'], s['bookings'], s['group'], s['bill']) for s in r['sessions']]
    assert sorted(got, key=str) == sorted([(3, 7, [], False, None), (1, 5, [1, 2], False, bill(200.0, 40.0, 100.0)),
                                           (1, 6, [3], True, bill(150.0)), (2, 6, [3], True, bill(150.0))], key=str)


def test_stations_use_the_name_the_cafe_gave_them():
    row = lambda id, number, name, type='pc': dict(id=id, console_number=number, console_type=type, model_number=name)
    r = pr.compute(dict(start=D, end=D, now=NOW, bookings=[booking(1, time(10), time(11), console=11)], runs=[], qr=[], consoles=[
        row(11, 11, 'PC10'), row(3, 3, 'PC2'), row(4, 4, ' '), row(5, 1, 'PlayStation', 'ps5'), row(6, 2, 'PlayStation', 'ps5')]))
    assert [c['name'] for c in r['consoles']] == ['PC2', 'PC 4', 'PC10', 'PlayStation (#1)', 'PlayStation (#2)']
    assert r['sessions'][0]['console'] == 'PC10'


def test_date_range():
    today = NOW.date()
    assert pr.parse_range('2026-12-01', '2027-01-30', today) == (date(2026, 12, 1), today)
    for first, last in ((None, None), ('x', '2026-12-01'), ('2026-12-02', '2026-12-01'), ('2026-12-21', '2026-12-22'), ('2026-01-01', '2026-12-01')):
        with pytest.raises(ValueError):
            pr.parse_range(first, last, today)


def test_reads_the_database(monkeypatch):
    uri = os.getenv('CAFE_TEST_DATABASE_URL')
    if not uri:
        pytest.skip('CAFE_TEST_DATABASE_URL is required')
    schema = 'playtime_' + uuid.uuid4().hex
    engine = create_engine(uri, connect_args={'options': f'-csearch_path={schema}'})
    with Session(engine) as s:
        for sql in (f'CREATE SCHEMA {schema}', 'CREATE TABLE users(id int, name text)', "INSERT INTO users VALUES(5,'Asha')",
                    'CREATE TABLE consoles(id int, vendor_id int, console_number int, console_type text, model_number text)',
                    "INSERT INTO consoles VALUES(1,1,1,'pc','Alpha'),(2,1,2,'pc',''),(9,2,9,'pc','')",
                    'CREATE TABLE bookings(id int, status text, squad_details json)'):
            s.execute(text(sql))
        fake = type('Db', (), {'session': s})
        monkeypatch.setattr(pr, 'db', fake)
        monkeypatch.setattr(oa, 'db', fake)
        monkeypatch.setitem(sys.modules, 'app.services.owner_analytics', oa)
        if 'app' not in sys.modules:
            for n in ('app', 'app.services'):
                monkeypatch.setitem(sys.modules, n, types.ModuleType(n))
        try:
            assert pr.compute(pr.load(1, D, D, NOW))['total_minutes'] == 0   # a cafe with no play tables yet
            for sql in ('''CREATE TABLE vendor_1_dashboard(book_id int, console_id int, user_id int, username text, date date,
                             start_time time, end_time time, book_status text)''',
                        'CREATE TABLE cafe_activity_audit(vendor_id int, action text, details json, id serial)',
                        '''CREATE TABLE kiosk_runtime_sessions(id text, vendor_id int, console_id int, user_id int, source_kind text, source_id text,
                             booking_ids json, started_at timestamp, reserved_until timestamp, last_seen_at timestamp, ended_at timestamp)''',
                        '''CREATE TABLE transactions(vendor_id int, booking_id int, amount float, meals_amount float, settlement_status text,
                             payment_use_case text, mode_of_payment text)''',
                        "INSERT INTO transactions VALUES(1,1,150,50,'completed','cash','cash'),(1,2,80,0,'pending','pay_at_cafe','pay_at_cafe'),(2,1,999,0,'completed','cash','cash')",
                        'CREATE TABLE kiosk_session_receipts(runtime_id text, amount bigint, method text)',
                        "INSERT INTO kiosk_session_receipts VALUES('r',3000,'cash'),('r',500,'waiver')",
                        'CREATE TABLE kiosk_extension_segments(runtime_id text, ends_at timestamp, is_overrun bool)',
                        '''CREATE TABLE cafe_play_sessions(id text, vendor_id int, console_id int, user_id int, kind text, state text,
                             started_at timestamp, ends_at timestamp, ended_at timestamp)''',
                        "INSERT INTO bookings VALUES(1,'completed','{}'),(2,'completed','{\"released_at\":\"2026-12-12T14:30:00\"}'),(3,'completed',NULL)",
                        """INSERT INTO vendor_1_dashboard VALUES(1,1,5,'','2026-12-12','10:00','11:00','completed'),
                             (2,2,5,'Dev','2026-12-12','14:00','15:00','completed'),(3,2,5,'Dev','2026-12-12','18:00','19:00','completed')""",
                        "INSERT INTO cafe_activity_audit VALUES(1,'payment.discarded','{\"booking_id\": 3}')",
                        """INSERT INTO kiosk_runtime_sessions VALUES('r',1,1,5,'booking','1','[1]','2026-12-12 04:30','2026-12-12 05:30',
                             '2026-12-12 05:30','2026-12-12 07:00')""",
                        "INSERT INTO kiosk_extension_segments VALUES('r','2026-12-12 06:00',true)",
                        """INSERT INTO cafe_play_sessions VALUES('q',1,1,5,'wallet','completed','2026-12-12 10:30','2026-12-12 11:00','2026-12-12 11:00'),
                             ('x',1,1,5,'existing_booking','completed','2026-12-12 04:30','2026-12-12 05:30','2026-12-12 05:30'),
                             ('y',2,9,5,'wallet','completed','2026-12-12 10:30','2026-12-12 11:00','2026-12-12 11:00')"""):
                s.execute(text(sql))
            r = pr.compute(pr.load(1, D, D, NOW))
            assert [(x['console'], x['gamer'], x['minutes']) for x in r['sessions']] == [
                ('Alpha', 'Asha', 90), ('PC 2', 'Dev', 30), ('Alpha', 'Asha', 30)]
            assert [x['bill'] for x in r['sessions']] == [{'gaming': 130.0, 'food': 50.0, 'unpaid': 0.0},
                                                          {'gaming': 80.0, 'food': 0.0, 'unpaid': 80.0}, None]
            # The Transactions page asks for a few bookings and scan-and-play sessions; another cafe's ('y') is not read.
            assert pr.times(pr.load_times(1, [1, 2], ['q', 'y'], NOW)) == {1: (at(10), at(11, 30)), 2: (at(14), at(14, 30)), 'q': (at(16), at(16, 30))}
            assert pr.times(pr.load_times(1, [], ['q'], NOW)) == {'q': (at(16), at(16, 30))}
            # Before the game table exists the station still shows; with it, the game does too.
            raw = pr.load_times(1, [1], ['q'], NOW)
            assert pr.stations(raw, pr.load_stations(1, raw))[1] == [{'id': 1, 'name': 'Alpha', 'games': [], 'picked_game': None}]
            s.execute(text('CREATE TABLE kiosk_game_plays(vendor_id int, console_id int, game_name text, started_at timestamp, last_seen_at timestamp)'))
            s.execute(text("""INSERT INTO kiosk_game_plays VALUES(1,1,'GTA V','2026-12-12 04:40','2026-12-12 05:40'),
                (2,1,'Other cafe','2026-12-12 04:40','2026-12-12 05:40'),(1,1,'Next gamer','2026-12-12 08:00','2026-12-12 09:00')"""))
            got = pr.stations(raw, pr.load_stations(1, raw))
            assert got[1][0]['games'] == ['GTA V'] and got['q'][0]['games'] == []
        finally:
            s.rollback()
    engine.dispose()


# --- time in and time out on the Transactions page

def in_out(bookings=(), runs=(), qr=(), now=NOW):
    return pr.times(dict(now=now, bookings=list(bookings), runs=list(runs), qr=list(qr)))


def test_time_out_is_when_play_really_stopped():
    # Booked to 18:00, ended at the desk at 18:40.
    assert in_out([booking(1, time(17), time(18), released_at='2026-12-12T18:40:00')]) == {1: (at(17), at(18, 40))}
    # The PC clock wins over the booked slot.
    assert in_out([booking(2, time(17), time(18))], [run(at(17, 5), at(18), at(18, 25), [2], metered=at(18, 25))]) == {2: (at(17, 5), at(18, 25))}


def test_still_playing_has_no_time_out_and_unplayed_bookings_have_no_times():
    live = booking(1, time(17), time(18), status='current')
    assert in_out([live, booking(2, time(20), time(21), status='upcoming', user=6)], now=at(17, 30)) == {1: (at(17), None)}


def test_slots_of_one_sitting_share_the_last_time_out():
    both = in_out([booking(1, time(23), time(23, 30)), booking(2, time(23, 30), time(0))])
    assert both == dict.fromkeys((1, 2), (at(23), datetime(2026, 12, 13)))


def test_scan_and_play_times_are_found_by_session():
    qr = dict(id='abc', console_id=1, user_id=5, gamer='G5', started_at=at(17) - IST, ends_at=at(18) - IST, ended_at=at(17, 50) - IST)
    assert in_out(qr=[qr]) == {'abc': (at(17), at(17, 50))}


# --- bookings of one visit

def visits(bookings=(), runs=()):
    return pr.visits(dict(now=NOW, bookings=list(bookings), runs=list(runs), qr=[]))


def test_an_extended_session_is_one_visit():
    assert visits([booking(7, time(17), time(18)), booking(9, time(18), time(19))]) == {7: 7, 9: 7}
    # The PC clock names both bookings.
    assert visits([booking(7, time(17), time(18)), booking(9, time(18), time(19))], [run(at(17), at(19), at(19), [7, 9])]) == {7: 7, 9: 7}
    # Staff extended it, so it is the same visit even on another station.
    assert visits([booking(7, time(17), time(18)), booking(9, time(18, 30), time(19), extends_booking_id=7)]) == {7: 7, 9: 7}


def test_other_gamers_and_later_visits_stay_apart():
    assert visits([booking(1, time(17), time(18)), booking(2, time(18), time(19), user=6), booking(3, time(20), time(21))]) == {1: 1, 2: 2, 3: 3}
    assert visits([booking(1, time(17), time(18), user=None), booking(2, time(18), time(19), user=None)]) == {1: 1, 2: 2}


# --- the station and game on a bill

CONSOLES = [dict(id=1, console_number=1, console_type='pc', model_number='Alpha'), dict(id=2, console_number=2, console_type='pc'),
            dict(id=3, console_number=1, console_type='ps5', model_number='PS5 Lounge')]


def game(name, start, end, console=1):
    return dict(console_id=console, game_name=name, started_at=start - IST, last_seen_at=end - IST)


def where(bookings=(), runs=(), qr=(), games=()):
    return pr.stations(dict(now=NOW, bookings=list(bookings), runs=list(runs), qr=list(qr)), dict(consoles=CONSOLES, games=list(games)))


def test_bill_names_the_station_and_only_the_games_of_that_visit():
    r = where([booking(1, time(17), time(18)), booking(2, time(18), time(19), user=6)], games=[
        game('GTA V', at(17), at(17, 10)), game('Valorant', at(17, 10), at(18, 30)),
        game('Dota 2', at(17, 20), at(17, 20)), game('CS2', at(17), at(18), console=2)])
    assert r == {1: [dict(id=1, name='Alpha', games=['Valorant', 'GTA V'], picked_game=None)],
                 2: [dict(id=1, name='Alpha', games=['Valorant'], picked_game=None)]}


def test_consoles_fall_back_to_the_game_staff_chose():
    r = where([booking(1, time(17), time(18), console=3, desk_pricing={'selected_game': 'FC 26'}), booking(2, time(19), time(20), console=3)])
    assert r == {1: [dict(id=3, name='PS5 Lounge', games=[], picked_game='FC 26')], 2: [dict(id=3, name='PS5 Lounge', games=[], picked_game=None)]}


def test_moved_gamer_and_group_list_every_station():
    move = [{'from': 1, 'to': 2, 'at': '2026-12-12T17:30:00', 'while_playing': True}]
    assert [s['name'] for s in where([booking(1, time(17), time(18), console=2, station_moves=move)])[1]] == ['Alpha', 'PC 2']
    assert {s['name'] for s in where([booking(1, time(17), time(18), assigned_console_ids=[1, 3])])[1]} == {'Alpha', 'PS5 Lounge'}


def test_unplayed_or_unknown_station_is_left_out():
    assert where([booking(1, time(17), time(18), status='upcoming'), booking(2, time(17), time(18), console=None)]) == {}
