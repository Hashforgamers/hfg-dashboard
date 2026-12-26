"""The Instagram growth page: next steps, post ideas, link taps and online bookings.

The rules are pure functions; the database parts use the same PostgreSQL fixture as test_instagram.
"""
import os
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).parent))
from test_instagram import connect, env, owner, staff  # noqa: E402,F401

pytestmark = pytest.mark.skipif(not os.getenv('CAFE_TEST_DATABASE_URL', '').startswith('postgresql'),
                                reason='Instagram tables need PostgreSQL (set CAFE_TEST_DATABASE_URL)')
TODAY = date(2026, 12, 27)  # a Sunday
HASH = 'a' * 32


def media(days_ago, reach, kind='IMAGE', hour=12, **extra):
    when = datetime(2026, 12, 27, hour, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))) - timedelta(days=days_ago)
    return dict({'id': f'{days_ago}{kind}{hour}', 'media_type': kind, 'media_product_type': 'REELS' if kind == 'VIDEO' else 'FEED',
                 'timestamp': when.strftime('%Y-%m-%dT%H:%M:%S%z'), 'metrics': {'reach': reach}}, **extra)


def ids(items):
    return [i['id'] for i in items]


def test_steps_for_a_quiet_account(env):
    g = env.growth
    patterns = g.build_patterns([media(9, 100)], {}, TODAY)
    assert patterns['days_since_post'] == 9 and patterns['best_format'] is None and patterns['top_post'] is None
    steps = g.build_actions({}, patterns, None, False, {}, {'followed': 6, 'unfollowed': 14})
    assert ids(steps) == ['bio_link', 'post_gap', 'story', 'followers']


def test_nothing_is_suggested_once_it_is_done(env):
    g = env.growth
    patterns = g.build_patterns([media(1, 100)], {}, TODAY)
    assert g.build_actions({'website': 'https://dashboard.hashforgamers.com/ig/7'}, patterns, None, True, {}) == []
    # A tap from the bio proves the link is there even if Instagram does not show it to us.
    assert g.build_actions({}, patterns, {'by_source': {'bio': 1}}, True, {}) == []
    # Unknown story state (Instagram did not answer) is not "no story".
    assert 'story' not in ids(g.build_actions({}, patterns, None, None, {}))


def test_patterns_need_enough_posts(env):
    g = env.growth
    few = [media(1, 900, 'VIDEO'), media(2, 100), media(3, 100), media(4, 100)]
    assert g.build_patterns(few, {}, TODAY)['best_format'] is None
    posts = [media(d, 300, 'VIDEO', 19) for d in (1, 2, 3)] + [media(d, 100, 'IMAGE', 11) for d in (4, 5, 6)]
    found = g.build_patterns(posts, {}, TODAY)
    assert found['best_format'] == {'format': 'reel', 'other': 'photo', 'times': 3.0}
    assert found['best_time']['basis'] == 'posts' and found['best_time']['label'] == '6 PM to 9 PM'
    fallback = g.build_patterns(few, {'peak': {'weekday': 5, 'hour': 20}}, TODAY)['best_time']
    assert fallback['basis'] == 'cafe' and fallback['label'] == '5 PM to 7 PM'


def test_standout_post_is_offered_for_a_boost(env):
    g = env.growth
    patterns = g.build_patterns([media(2, 1000), media(3, 100), media(4, 100)], {}, TODAY)
    step = next(s for s in g.build_actions({}, patterns, None, True, {}) if s['id'] == 'boost_top')
    assert step['post']['reach'] == 1000 and '2.5x' in step['title']


def test_ideas_use_only_real_facts(env):
    g = env.growth
    plain = g.build_ideas({'name': 'Vortex'}, TODAY)
    assert ids(plain)[0] == 'festive-1-1' and not [i for i in plain if '₹' in ' '.join(i['captions'])]
    facts = {'name': 'Vortex', 'offer': {'id': 4, 'name': 'x', 'console': 'pc', 'default_price': 100, 'offered_price': 60,
                                         'start_date': TODAY, 'start_time': time(10), 'end_date': TODAY + timedelta(days=3), 'end_time': time(22)},
             'tournament': {'id': 'e1', 'title': 'Valorant Night', 'game': 'Valorant', 'prize_pool': 5000, 'registration_fee': 0,
                            'start_at': datetime(2026, 12, 30, 12, 30, tzinfo=timezone.utc)},
             'quiet': {'weekday': 1, 'start': 14, 'end': 17, 'busy_pct': 4}, 'top_setup': {'name': 'ps5', 'sessions': 20}}
    ideas = g.build_ideas(facts, TODAY)
    assert ids(ideas)[0] == 'tournament-e1' and ideas[0]['why'] == 'Starts in 3 days' and len(ideas) <= g.MAX_IDEAS
    assert ideas[0]['art']['subline'] == 'Wed, 30 Dec, 6 PM' and '₹5,000 prize pool. Free entry.' in ideas[0]['captions'][0]
    offer = next(i for i in ideas if i['id'] == 'offer-4')
    assert offer['art'] == {'headline': 'PC at ₹60', 'subline': 'Until 30 Dec', 'badge': 'Usually ₹100',
                            'footer': 'Book from the link in our bio'}
    # An offer already covers quiet hours, so it is not suggested again as a step.
    assert 'quiet_offer' not in ids(g.build_actions({}, g.build_patterns([], {}, TODAY), None, True, facts))
    for idea in g.build_ideas(facts, TODAY) + plain:
        assert all(c.count('#') <= 5 for c in idea['captions'])
        assert (idea['art'] is None) == (idea['format'] == 'reel') and (idea['format'] != 'reel' or idea['shots'])


def test_one_day_offer_shows_its_hours(env):
    day = TODAY + timedelta(days=2)
    offer = {'id': 1, 'name': 'x', 'console': 'xbox', 'default_price': 100, 'offered_price': 80, 'start_date': day,
             'start_time': time(10), 'end_date': day, 'end_time': time(13, 30)}
    idea = next(i for i in env.growth.build_ideas({'offer': offer}, TODAY) if i['id'] == 'offer-1')
    assert idea['art']['subline'] == '29 Dec, 10 AM to 1:30 PM' and idea['why'] == 'This offer starts soon'


def test_post_days_wait_for_enough_bookings(env):
    g = env.growth
    posts = [media(d, 100) for d in (3, 6, 9, 12)]
    busy = {'by_day': {TODAY - timedelta(days=d): (4 if d in (2, 3, 5, 6, 8, 9, 11, 12) else 1) for d in range(1, 29)}}
    assert g.build_post_days(posts, busy, TODAY) == {'with_post': 4.0, 'without': 1.0, 'days_with_post': 8, 'days_without': 20}
    assert g.build_post_days(posts, {'by_day': {TODAY - timedelta(days=3): 6}}, TODAY) is None
    assert g.build_post_days(posts, None, TODAY) is None


def tap(env, vendor_id=1, visitor=HASH, source='bio'):
    return env.client.post(f'/api/public/instagram-link/{vendor_id}/taps', json={'visitor': visitor, 'source': source}).status_code


def count(env):
    return env.db.session.execute(text('SELECT count(*) FROM instagram_link_taps')).scalar()


def test_taps_count_each_visitor_once_a_day(env):
    assert tap(env) == 204 and count(env) == 0  # no Instagram connected, nothing to count
    connect(env)
    assert [tap(env), tap(env), tap(env, source='story'), tap(env, visitor='b' * 32), tap(env, visitor='1.2.3.4'), tap(env, 99)] == [204] * 6
    assert count(env) == 3
    env.db.session.execute(text("UPDATE instagram_link_taps SET tapped_on = tapped_on - 8 WHERE visitor = :b"), {'b': 'b' * 32})
    env.db.session.commit()
    assert env.growth.link_taps(1, 7, env.growth._today()) == {'total': 2, 'previous': 1, 'by_source': {'bio': 1, 'story': 1}}
    env.growth.TAPS_PER_DAY = 2
    tap(env, visitor='c' * 32)
    assert count(env) == 3


def test_online_bookings_and_new_online_gamers(env):
    env.db.session.execute(text('''CREATE TABLE transactions(id serial primary key, vendor_id int, booking_id int, user_id int,
        source_channel text, booking_date date, booking_time time)'''))
    rows = [(1, 10, 5, 'app', 1, '10:00'), (1, 10, 5, 'app', 1, '10:00'),    # one booking, two payments
            (1, 11, 6, 'dashboard', 5, '10:00'), (1, 12, 6, 'app', 2, '10:00'),  # walked in first, booked online later
            (1, 13, 7, 'app', 9, '10:00'), (2, 14, 8, 'app', 1, '10:00'),
            (1, 15, 9, 'app', 7, '20:00')]                                   # 1:30 AM next day in India
    today = env.growth._today()
    for v, b, u, ch, ago, at in rows:
        env.db.session.execute(text('INSERT INTO transactions(vendor_id,booking_id,user_id,source_channel,booking_date,booking_time) VALUES(:v,:b,:u,:c,:d,:t)'),
                               {'v': v, 'b': b, 'u': u, 'c': ch, 'd': today - timedelta(days=ago), 't': at})
    env.db.session.commit()
    found = env.growth.online_bookings(1, 7, today)
    assert (found['bookings'], found['bookings_previous'], found['new_gamers'], found['new_gamers_previous']) == (3, 1, 2, 1)


def test_growth_works_before_the_new_table_exists(env):
    """The fixture has none of the cafe's other tables, like a database that is behind on migrations."""
    connect(env)
    env.db.session.execute(text('DROP TABLE instagram_link_taps'))
    env.db.session.commit()
    assert tap(env) == 204
    res = env.client.get('/api/vendors/1/instagram/growth?days=7', headers=owner())
    body = res.get_json()
    assert res.status_code == 200, body
    assert body['results'] == {'taps': None, 'bookings': None, 'post_days': None}
    assert body['ideas'] and 'bio_link' in ids(body['actions'])


def test_growth_is_private_and_kept_until_a_new_post(env):
    connect(env)
    url = '/api/vendors/1/instagram/growth'
    assert env.client.get(url).status_code == 401
    assert env.client.get(url, headers=owner(2)).status_code == 403
    assert env.client.get(url, headers=staff(permissions=('dashboard.view',))).status_code == 403
    env.client.get(url, headers=owner())
    calls = len(env.meta.calls)
    env.client.get(url, headers=owner())
    assert len(env.meta.calls) == calls
    env.growth.forget(1)
    env.client.get(url, headers=owner())
    assert len(env.meta.calls) > calls


def test_insights_compare_with_the_period_before(env):
    connect(env)
    body = env.client.get('/api/vendors/1/instagram/insights?days=7', headers=owner()).get_json()
    assert body['previous']['reach'] == 7
    windows = [c[2] for c in env.meta.calls if c[1].endswith('1789/insights') and c[2]['metric'].startswith('reach,')]
    assert windows[1]['until'] == windows[0]['since'] and windows[0]['until'] - windows[0]['since'] == 7 * 86400


def test_facts_come_from_the_cafes_own_offers_events_and_passes(env):
    """Column names and types follow the live tables (Event, ConsolePricingOffer, CafePass, app_booking_offers)."""
    now = datetime.now(env.growth.IST).replace(tzinfo=None)
    env.db.session.execute(text('''
        ALTER TABLE vendors ADD cafe_name varchar(255), ADD display_name varchar(120);
        UPDATE vendors SET cafe_name='Vortex Pvt Ltd', display_name=' Vortex ' WHERE id=1;
        CREATE TABLE events(id uuid primary key default gen_random_uuid(), vendor_id bigint, title varchar(200), game varchar(64), start_at timestamptz,
          registration_deadline timestamptz, registration_fee numeric(10,2), prize_pool numeric(12,2), status varchar(24), visibility boolean);
        INSERT INTO events(vendor_id,title,game,start_at,registration_fee,prize_pool,status,visibility) VALUES
          (1,'Draft','x',now()+interval '1 day',0,0,'draft',true), (1,'Hidden','x',now()+interval '1 day',0,0,'published',false),
          (2,'Other cafe','x',now()+interval '1 day',0,0,'published',true), (1,'Open Cup','valorant',now()+interval '3 days',50,1000,'published',true);
        CREATE TABLE available_games(id serial primary key, vendor_id int, game_name varchar(50));
        INSERT INTO available_games(vendor_id,game_name) VALUES (1,'pc');
        CREATE TABLE console_pricing_offers(id serial primary key, vendor_id int, available_game_id int, default_price numeric(10,2), offered_price numeric(10,2),
          start_date date, start_time time, end_date date, end_time time, offer_name varchar(100), is_active boolean);
        CREATE TABLE app_booking_offers(id bigserial primary key, vendor_id int, name varchar(60), percent_off int, starts_at timestamp, ends_at timestamp, ended_at timestamptz);
        CREATE TABLE cafe_passes(id serial primary key, vendor_id int, name varchar(100), price float, is_active boolean, days_valid int, pass_mode varchar(20), total_hours numeric(10,2));
        INSERT INTO cafe_passes(vendor_id,name,price,is_active,days_valid,pass_mode) VALUES (1,'Monthly',999,true,30,'date_based'),(1,'Old',1,false,30,'date_based')'''))
    add = "INSERT INTO console_pricing_offers(vendor_id,available_game_id,default_price,offered_price,start_date,start_time,end_date,end_time,offer_name,is_active) VALUES(1,1,100,:p,:a,'00:00',:b,'23:59',:n,:on)"
    for name, price, start, end, on in (('Ended', 10, -5, -1, True), ('Off', 10, -1, 3, False), ('Far', 10, 20, 25, True), ('Live', 60, -1, 3, True)):
        env.db.session.execute(text(add), {'n': name, 'p': price, 'on': on, 'a': now.date() + timedelta(days=start), 'b': now.date() + timedelta(days=end)})
    env.db.session.execute(text("INSERT INTO app_booking_offers(vendor_id,name,percent_off,starts_at,ends_at) VALUES (1,'App',30,:a,:b)"),
                           {'a': now - timedelta(hours=1), 'b': now + timedelta(days=2)})
    env.db.session.commit()
    facts = env.growth.cafe_facts(1, now.date())
    assert facts['name'] == 'Vortex' and facts['tournament']['title'] == 'Open Cup' and facts['offer']['name'] == 'Live'
    assert facts['app_offer']['percent_off'] == 30 and facts['pass']['name'] == 'Monthly'
    ideas = env.growth.build_ideas(facts, TODAY)
    assert any('PC at ₹60 instead of ₹100' in c for i in ideas for c in i['captions'])


def test_habits_need_enough_sessions(env, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location('app.services.owner_analytics', Path(__file__).resolve().parents[1] / 'app/services/owner_analytics.py')
    real = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real)
    monkeypatch.setitem(sys.modules, 'app.services.owner_analytics', real)
    hours = [None] * 10 + [40] * 14
    heat = [{'day': d, 'hours': list(hours)} for d in real.WEEKDAYS]
    heat[1]['hours'][14:17] = [2, 3, 4]
    heat[5]['hours'][20] = 90
    result = {'heatmap': heat, 'console_types': [{'name': 'pc', 'sessions': 12}], 'fnb': {'top_items': [{'name': 'Maggi', 'qty': 9}]}}
    assert env.growth.habits(result) == {'quiet': {'weekday': 1, 'start': 14, 'end': 17, 'busy_pct': 3}, 'peak': {'weekday': 5, 'hour': 20},
                                         'top_setup': {'name': 'pc', 'sessions': 12}, 'snack': {'name': 'Maggi', 'qty': 9}}
    result['console_types'][0]['sessions'] = 3
    assert env.growth.habits(result) == {'snack': {'name': 'Maggi', 'qty': 9}}
