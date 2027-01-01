"""Owner analytics: the pure compute step over synthetic cafe data."""
import importlib.util
import sys
import types
from datetime import date, datetime, time, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _service():
    """Load the module on its own: stub the db import only while it loads."""
    names = ('app', 'app.extension', 'app.extension.extensions', 'app.services', 'app.services.owner_analytics_reports')
    saved = {n: sys.modules.get(n) for n in names}
    if saved['app.extension.extensions'] is None:
        for n in names[:2]:
            sys.modules.setdefault(n, types.ModuleType(n))
        stub = types.ModuleType(names[2])
        stub.db = None
        sys.modules[names[2]] = stub
        if not hasattr(sys.modules['app'], '__path__'):
            sys.modules['app'].__path__ = [str(ROOT / 'app')]
    try:
        spec = importlib.util.spec_from_file_location('owner_analytics_under_test', ROOT / 'app/services/owner_analytics.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for n, mod in saved.items():
            if mod is None:
                sys.modules.pop(n, None)


oa = _service()
TODAY = date(2026, 12, 12)


def _raw(days=30):
    start = TODAY - timedelta(days=days - 1)
    prev_start = start - timedelta(days=days)
    txns, sessions, history = [], [], []
    tid = 0
    # Gamer 1: regular, plays PC 1 every Saturday evening; buys food.
    # Gamer 2: first-timer this period, never came back.
    # Gamer 3: lapsed regular (5 visits, last 40 days ago).
    for i in range(days):
        day = start + timedelta(days=i)
        if day.weekday() == 5:
            tid += 1
            # 18:30 IST == 13:00 UTC
            txns.append(dict(id=tid, user_id=1, booking_id=tid, booking_date=day, booking_time=time(13, 0), amount=300.0,
                             meals_amount=80.0, source_channel='app', mode_of_payment='upi', booking_type='booking', game_id=10))
            sessions.append(dict(book_id=tid, console_id=100, game_id=10, user_id=1, date=day, start_time=time(18, 0),
                                 end_time=time(21, 0), book_status='completed', booking_status='completed'))
    tid += 1
    txns.append(dict(id=tid, user_id=2, booking_id=tid, booking_date=TODAY - timedelta(days=10), booking_time=time(6, 0),
                     amount=150.0, meals_amount=0, source_channel='dashboard', mode_of_payment='cash', booking_type='booking', game_id=11))
    sessions.append(dict(book_id=tid, console_id=101, game_id=11, user_id=2, date=TODAY - timedelta(days=10), start_time=time(11, 30),
                         end_time=time(12, 30), book_status='completed', booking_status='completed'))
    # cancelled session must be ignored
    sessions.append(dict(book_id=999, console_id=101, game_id=11, user_id=2, date=TODAY - timedelta(days=9), start_time=time(11, 0),
                         end_time=time(15, 0), book_status='completed', booking_status='cancelled'))
    # previous period: gamer 1 spent less
    txns.append(dict(id=5000, user_id=1, booking_id=5000, booking_date=prev_start + timedelta(days=3), booking_time=time(13, 0),
                     amount=200.0, meals_amount=0, source_channel='app', mode_of_payment='upi', booking_type='booking', game_id=10))
    history = [
        dict(user_id=1, first_date=prev_start - timedelta(days=60), last_date=TODAY - timedelta(days=1), visit_days=8, lifetime=2600),
        dict(user_id=2, first_date=TODAY - timedelta(days=10), last_date=TODAY - timedelta(days=10), visit_days=1, lifetime=150),
        dict(user_id=3, first_date=TODAY - timedelta(days=200), last_date=TODAY - timedelta(days=40), visit_days=5, lifetime=1800),
    ]
    ledger = [dict(kind='food_collection', amount=5000, created_at=datetime.combine(TODAY - timedelta(days=2), time(10, 0)), user_id=1)]
    return dict(
        today=TODAY, days=days, start=start, end=TODAY, prev_start=prev_start, txns=txns, history=history,
        first_channel={1: 'app', 2: 'dashboard', 3: 'app'}, ledger=ledger,
        consoles=[dict(id=100, console_number=1, console_type='pc', model_number='RTX'),
                  dict(id=101, console_number=1, console_type='ps5', model_number='PS5'),
                  dict(id=102, console_number=2, console_type='ps5', model_number='PS5')],
        games={10: 'PC', 11: 'PS5'}, game_prices=[{'id': 10, 'name': 'PC', 'price': 100.0}, {'id': 11, 'name': 'PS5', 'price': 150.0}],
        sessions=sessions,
        food=[dict(name='Cold coffee', date=TODAY - timedelta(days=3), qty=2, revenue=160.0)],
        opening='10:00 AM', closing='11:00 PM',
        users={1: {'name': 'Aarav', 'phone': '9000000001'}, 2: {'name': 'Kabir', 'phone': None}, 3: {'name': 'Riya', 'phone': '9000000003'}},
        reviews={'total': 4, 'average': 4.5, 'recent': 1}, active_passes=0, active_offers=0,
    )


def test_kpis_revenue_gamers_and_retention():
    result = oa.compute(_raw())
    k = result['kpis']
    saturdays = sum(1 for i in range(30) if (TODAY - timedelta(days=29 - i)).weekday() == 5)
    assert k['revenue'] == saturdays * 300 + 150 + 50          # ledger food collection counted
    assert k['fnb_revenue'] == saturdays * 80 + 50
    assert k['revenue_change'] is not None and k['revenue_change'] > 0
    assert k['new_gamers'] == 1 and k['returning_gamers'] == 1
    assert k['lapsed_regulars'] == 1
    assert result['gamers']['lapsed'][0]['name'] == 'Riya'
    assert k['repeat_rate'] == 0.0                              # gamer 2 never came back
    assert result['gamers']['acquisition'] == [{'channel': 'Walk-in (desk)', 'gamers': 1}]
    assert k['fnb_attach_rate'] > 50


def test_utilization_heatmap_and_stations():
    result = oa.compute(_raw())
    pc = next(s for s in result['stations'] if s['id'] == 100)
    saturdays = sum(1 for i in range(30) if (TODAY - timedelta(days=29 - i)).weekday() == 5)
    assert pc['hours'] == 3 * saturdays and pc['sessions'] == saturdays
    idle = next(s for s in result['stations'] if s['id'] == 102)
    assert idle['sessions'] == 0
    sat = result['heatmap'][5]['hours']
    assert sat[18] == 33 and sat[20] == 33                      # 1 of 3 stations busy every Saturday 6-9 PM
    assert sat[3] is None                                       # closed at 3 AM
    # cancelled 4h session is ignored
    ps5 = next(s for s in result['stations'] if s['id'] == 101)
    assert ps5['hours'] == 1.0


def test_insights_and_plays_are_data_backed():
    result = oa.compute(_raw())
    titles = [i['title'] for i in result['insights']]
    assert any('no sessions' in t for t in titles)
    assert any("t come back" in t for t in titles)
    plays = {p['id']: p for p in result['plays']}
    assert 'win-back' in plays and 'Riya' in plays['win-back']['why']
    assert 'happy-hour' not in plays                            # cafe is nearly empty: get new gamers first
    assert any('busy overall' in t for t in titles)
    assert plays['passes']['score'] >= 45 if 'passes' in plays else True
    assert result['plays'] == sorted(result['plays'], key=lambda p: -p['score'])


def test_page_insights_hide_money_from_staff():
    result = oa.compute(_raw())
    owner = oa.page_insights(result, 'dashboard', True, limit=10)
    staff = oa.page_insights(result, 'dashboard', False, limit=10)
    assert any(i['owner_only'] for i in owner)
    assert not any(i['owner_only'] for i in staff)
    assert oa.page_insights(result, 'unknown-page', True) == []
    gaming = oa.page_insights(result, 'gaming', False, limit=10)
    assert all(i['href'] != '/gaming' for i in gaming)


def test_empty_cafe_does_not_crash():
    raw = _raw()
    for key in ('txns', 'history', 'ledger', 'sessions', 'food', 'consoles'):
        raw[key] = []
    raw.update(users={}, reviews=None, opening=None, closing=None, first_channel={})
    result = oa.compute(raw)
    assert result['kpis']['revenue'] == 0 and result['kpis']['utilization'] == 0
    assert isinstance(result['plays'], list) and result['plays']


def test_clock_parsing_and_open_hours():
    assert oa.parse_clock('10:00 AM') == 10 and oa.parse_clock('11 pm') == 23 and oa.parse_clock('12:00 AM') == 0
    assert oa.parse_clock('22:30') == 22.5 and oa.parse_clock('nonsense') is None
    hours, length = oa.open_hours('6:00 PM', '2:00 AM')
    assert length == 8 and 23 in hours and 1 in hours and 3 not in hours
    assert oa.open_hours(None, None)[1] == 24


def test_busy_cafe_gets_happy_hour_for_its_quiet_window():
    raw = _raw()
    for i in range(30):
        day = TODAY - timedelta(days=29 - i)
        for console in (100, 101, 102):
            raw['sessions'].append(dict(book_id=10000 + i * 10 + console, console_id=console, game_id=11, user_id=1, date=day,
                                        start_time=time(14, 0), end_time=time(23, 0), book_status='completed', booking_status='completed'))
    result = oa.compute(raw)
    plays = {p['id']: p for p in result['plays']}
    assert 'happy-hour' in plays and plays['happy-hour']['cta']['href'] == '/console-pricing'
    assert '10 AM' in plays['happy-hour']['title']                # mornings are the empty window
    assert 'peak-pricing' in plays


def test_time_typed_opening_hours_serialise_to_json():
    """Production stores timing.opening_time as TIME: the payload must still be plain JSON."""
    import json
    from decimal import Decimal
    raw = _raw()
    raw.update(opening=time(10, 0), closing=time(23, 0), active_passes=Decimal('2'))
    result = oa.to_json_safe(oa.compute(raw))
    json.dumps(result)
    assert result['opening_hours'] == {'opening': '10:00 AM', 'closing': '11:00 PM', 'hours_per_day': 13.0}
    assert oa.parse_clock(time(21, 30)) == 21.5
    assert oa.to_json_safe({'d': date(2026, 1, 2), 't': time(9, 5), 'n': Decimal('1.5')}) == {'d': '2026-01-02', 't': '09:05:00', 'n': 1.5}


def test_plays_and_insights_carry_ready_to_create_offers_and_passes():
    raw = _raw()
    for i in range(30):
        day = TODAY - timedelta(days=29 - i)
        for console in (100, 101, 102):
            raw['sessions'].append(dict(book_id=20000 + i * 10 + console, console_id=console, game_id=11, user_id=1, date=day,
                                        start_time=time(14, 0), end_time=time(23, 0), book_status='completed', booking_status='completed'))
    result = oa.compute(raw)
    plays = {p['id']: p for p in result['plays']}
    offer = plays['happy-hour']['action']
    assert offer['type'] == 'offer' and offer['schedule'] == 'weekly'
    assert offer['start'] == '10:00' and offer['end'] == '13:00' and offer['weeks'] == 4 and offer['discount_pct'] == 20
    assert {c['id'] for c in offer['consoles']} == {10, 11} and all(c['selected'] for c in offer['consoles'])
    assert len(offer['name']) <= 100
    squad = plays['bring-a-friend']['action']
    assert squad and int(squad['start'][:2]) >= 17
    # quiet-window insight carries the same one-click offer
    quiet_tip = next(i for i in result['insights'] if 'quiet' in i['title'] or 'offers' in i['title'])
    assert quiet_tip['action']['type'] == 'offer'
    # every play has an action key (None when nothing can be created)
    assert all('action' in p for p in result['plays'])


def test_pass_action_priced_below_regular_spend():
    raw = _raw()
    # make gamer 2 and 3 regulars too so the passes play shows
    for uid in (4, 5):
        raw['history'].append(dict(user_id=uid, first_date=TODAY - timedelta(days=90), last_date=TODAY, visit_days=6, lifetime=900))
        raw['txns'].append(dict(id=7000 + uid, user_id=uid, booking_id=None, booking_date=TODAY - timedelta(days=2), booking_time=time(10, 0),
                                amount=600.0, meals_amount=0, source_channel='app', mode_of_payment='upi', booking_type='booking', game_id=10))
    result = oa.compute(raw)
    action = oa.pass_action(result)
    assert action['type'] == 'pass' and action['pass_mode'] == 'date_based' and action['days_valid'] == 30
    assert action['price'] % 50 == 0 and action['price'] >= 300
    assert action['price'] < result['gamers']['regular_monthly_spend']


def test_no_console_prices_means_no_offer_action():
    raw = _raw()
    raw['game_prices'] = []
    result = oa.compute(raw)
    assert all((p['action'] or {}).get('type') != 'offer' for p in result['plays'])


# ------------------------------------------------------------------ the deeper reports

def _day(back):
    return TODAY - timedelta(days=back)


def test_slots_of_one_sitting_are_one_session():
    raw = _raw()
    # Gamer 2 books 14:00-16:00 as four half-hour slots, then comes back at 20:00; gamer 1 plays next door.
    slots = [(time(14, 0), time(14, 30)), (time(14, 30), time(15, 0)), (time(15, 0), time(15, 30)), (time(15, 30), time(16, 0)),
             (time(20, 0), time(21, 0))]
    raw['sessions'] = [dict(book_id=i, console_id=101, game_id=11, user_id=2, date=_day(3), start_time=a, end_time=b,
                            book_status='completed', booking_status='completed') for i, (a, b) in enumerate(slots)]
    raw['sessions'].append(dict(book_id=9, console_id=102, game_id=11, user_id=1, date=_day(3), start_time=time(15, 0),
                                end_time=time(16, 0), book_status='completed', booking_status='completed'))
    result = oa.compute(raw)
    assert result['kpis']['sessions'] == 3 and result['kpis']['avg_session_hours'] == 1.3
    assert next(s for s in result['stations'] if s['id'] == 101)['sessions'] == 2
    assert next(t for t in result['console_types'] if t['name'] == 'PS5')['sessions'] == 3
    assert {b['bucket']: b['sessions'] for b in result['session_lengths']} == {'Up to 1 h': 2, '1–2 h': 1, '2–3 h': 0, 'Over 3 h': 0}


def test_session_across_midnight_is_one_session():
    rows = [dict(book_id=1, user_id=5, console_id=1, game_id=1, date=_day(2), start_time=time(23, 0), end_time=time(0, 0)),
            dict(book_id=2, user_id=5, console_id=1, game_id=1, date=_day(1), start_time=time(0, 0), end_time=time(1, 0))]
    merged = oa.reports.merge_sessions(rows)
    assert len(merged) == 1 and merged[0]['hours'] == 2


def test_earnings_land_on_the_station_and_hour_that_was_played():
    result = oa.compute(_raw())
    saturdays = sum(1 for i in range(30) if _day(29 - i).weekday() == 5)
    pc = next(s for s in result['stations'] if s['id'] == 100)
    assert pc['revenue'] == 220 * saturdays                       # food is not the station's
    assert pc['per_hour'] == round(220 / 3)
    sat = result['heatmap'][5]
    assert sat['money'][18] == sat['money'][20] == round(220 / 3) and sat['money'][14] == 0 and sat['money'][3] is None
    top = result['hours']['busiest'][0]
    assert top['day'] == 'Saturday' and top['window'] == '6 PM–9 PM' and top['revenue'] == 220


def test_drivers_add_up_to_the_change_in_sales():
    result = oa.compute(_raw())
    d = result['drivers']
    assert d['total'] == result['kpis']['revenue'] - 200
    assert d['from_visits'] + d['from_spend'] == d['total']
    assert sum(p['change'] for p in d['parts']) == d['total']
    raw = _raw()
    raw['txns'] = [t for t in raw['txns'] if t['booking_date'] >= raw['start']]
    assert oa.compute(raw)['drivers'] is None                     # nothing to compare with


def test_pulse_compares_with_the_same_weekday_by_now():
    # Every day of 9 weeks earns 100 at 11 AM and 300 at 8 PM; it is now 3 PM.
    trend = {}
    for back in range(1, 64):
        trend[(_day(back), 11)], trend[(_day(back), 20)] = 100, 300
    trend[(TODAY, 12)] = 150
    p = oa.reports.pulse(trend, TODAY, 15.0)
    assert p['today'] == {'weekday': 'Saturday', 'revenue': 150, 'usual_by_now': 100, 'usual_total': 400, 'yesterday': 400}
    assert p['week']['revenue'] == 5 * 400 + 150 and p['week']['last_week_same_point'] == 6 * 400
    # December: 11 past days, today (at least its usual 400) and 19 days still to come.
    assert p['month']['revenue'] == 11 * 400 + 150 and p['month']['forecast'] == 31 * 400
    assert p['weeks'][-1]['current'] and p['best_day']['revenue'] == 400


def test_pulse_stays_quiet_for_a_new_cafe():
    p = oa.reports.pulse({(TODAY, 12): 90, (_day(2), 12): 50}, TODAY, 13.0)
    assert p['today']['usual_by_now'] is None and p['month']['forecast'] is None and len(p['weeks']) == 1
    empty = oa.reports.pulse({}, TODAY, 13.0)
    assert empty['best_day'] is None and empty['weeks'] == [] and empty['month']['change'] is None


def test_money_to_collect_leaks_and_staff():
    raw = _raw()
    base = dict(booking_time=time(8, 0), meals_amount=0, source_channel='app', mode_of_payment='pay_at_cafe', booking_type='booking', game_id=10)
    raw['txns'] += [
        # a two-slot booking that never showed up: one lost booking worth 200
        dict(base, id=901, user_id=2, booking_id=901, booking_date=_day(4), booked_date=_day(4), amount=0, original_amount=100, booking_status='no_show'),
        dict(base, id=902, user_id=2, booking_id=902, booking_date=_day(4), booked_date=_day(4), amount=0, original_amount=100, booking_status='no_show'),
        # paid, then cancelled and refunded
        dict(base, id=903, user_id=1, booking_id=903, booking_date=_day(5), booked_date=_day(5), amount=300, original_amount=300, booking_status='cancelled'),
        dict(base, id=904, user_id=1, booking_id=903, booking_date=_day(5), booked_date=_day(5), amount=-300, original_amount=-300, booking_type='refund', booking_status='cancelled'),
        dict(base, id=905, user_id=1, booking_id=905, booking_date=_day(6), booked_date=_day(6), amount=150, original_amount=200, discounted_amount=50,
             staff_name='Meera', source_channel='dashboard', booking_status='completed'),
    ]
    raw['dues'] = [dict(user_id=3, name='x', amount=120.0, since=_day(6)), dict(user_id=None, name='Walk in', amount=80.0, since=_day(1))]
    raw['credit'] = [dict(user_id=1, name=None, phone=None, amount=500.0)]
    before = oa.compute(_raw())['kpis']
    result = oa.compute(raw)
    money = result['money']
    assert money['lost'] == {'no_show': {'bookings': 1, 'value': 200}, 'cancelled': {'bookings': 1, 'value': 300}}
    assert money['discounts']['total'] == 50
    assert money['staff'] == [{'name': 'Meera', 'sales': 150, 'bills': 1, 'food': 0, 'discount': 50, 'avg_bill': 150}]
    owed = money['to_collect']
    assert (owed['total'], owed['bills'], owed['credit'], owed['gamers']) == (700, 200, 500, 3)
    assert owed['list'][0] == {'user_id': 1, 'name': 'Aarav', 'phone': '9000000001', 'amount': 500, 'days': None, 'kind': 'credit'}
    assert result['kpis']['visits'] == before['visits'] + 1        # no-shows and cancellations are not visits
    tip = next(i for i in result['insights'] if 'still to collect' in i['title'])
    assert tip['owner_only'] and tip not in oa.page_insights(result, 'dashboard', False, limit=20)


def test_retention_by_month_and_who_to_message():
    log = [dict(user_id=1, day=date(2026, 10, 3)), dict(user_id=1, day=date(2026, 10, 9)), dict(user_id=1, day=date(2026, 11, 2)),
           dict(user_id=2, day=date(2026, 10, 20)), dict(user_id=3, day=date(2026, 12, 2))]
    history = [dict(user_id=u, first_date=f, last_date=l, visit_days=n, lifetime=100)
               for u, f, l, n in ((1, date(2026, 10, 3), date(2026, 11, 2), 3), (2, date(2026, 10, 20), date(2026, 10, 20), 1),
                                  (3, date(2026, 12, 2), date(2026, 12, 2), 1))]
    rows = oa.reports.cohorts(history, log, TODAY)
    assert rows == [{'month': 'Oct 2026', 'gamers': 2, 'returned': [50, 0, None, None, None], 'partial_index': 1},
                    {'month': 'Dec 2026', 'gamers': 1, 'returned': [None] * 5, 'partial_index': None}]
    groups = {s['key']: s['gamers'] for s in oa.reports.segments(history, TODAY, {1})}
    assert groups == {'regular': 0, 'new': 1, 'occasional': 0, 'slipping': 1, 'once': 1, 'gone': 0}
    people, total = oa.reports.first_timers(history, {3: {'name': 'Riya', 'phone': '9'}}, TODAY)
    assert total == 1 and people[0]['name'] == 'Riya' and people[0]['days_away'] == 10


def test_station_names_read_like_words():
    nice = oa.reports.nice_type
    assert [nice(n) for n in ('pc', 'ps5', 'racing_rig', 'xbox', 'vr_headset', 'Private Room', 'PS5 Pro', None)] == \
        ['PC', 'PS5', 'Racing Rig', 'Xbox', 'VR Headset', 'Private Room', 'PS5 Pro', '']


def test_daily_sales_compare_with_the_same_weekday():
    raw = _raw()
    raw['trend'] = {(_day(28), 12): 70, (_day(28), 18): 30}
    assert oa.compute(raw)['series'][-1]['previous'] == 100 and oa.compute(raw)['series'][0]['previous'] == 0
    raw = _raw(90)
    raw['trend'] = {(_day(1), 12): 70}
    assert oa.compute(raw)['series'][-1]['previous'] is None


def test_a_cafe_that_just_started_is_not_averaged_over_weeks_it_was_not_open():
    """7 days of play must read the same whether the owner looks at 7, 30 or 90 days."""
    def result(days, earlier=()):
        raw = _raw(days)
        row = lambda day, i: dict(book_id=900 + i, console_id=100, game_id=10, user_id=1, date=day, start_time=time(18, 0),
                                  end_time=time(21, 0), book_status='completed', booking_status='completed')
        raw['sessions'] = [row(d, i) for i, d in enumerate([TODAY - timedelta(days=i) for i in range(7)] + list(earlier))]
        return oa.compute(raw)
    week, month, quarter = result(7), result(30), result(90)
    assert week['kpis']['utilization'] == month['kpis']['utilization'] == quarter['kpis']['utilization'] > 0
    assert week['heatmap'] and [r['hours'] for r in week['heatmap']] == [r['hours'] for r in month['heatmap']]
    assert month['hours']['busiest']
    # Older play means the quiet weeks in between are real.
    assert result(30, [TODAY - timedelta(days=45)])['kpis']['utilization'] < month['kpis']['utilization']
