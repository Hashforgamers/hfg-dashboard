"""Cafe tournaments end to end on the real app. Set CAFE_TEST_DATABASE_URL to a disposable PostgreSQL DB."""
import os
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

URL = os.getenv('CAFE_TEST_DATABASE_URL', '')
pytestmark = pytest.mark.skipif(not URL.startswith('postgresql'), reason='needs CAFE_TEST_DATABASE_URL')
ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / 'sql/20261226_cafe_tournaments.sql'
ORGANIZERS = ROOT / 'sql/20261227_esports_organizers.sql'
PLATFORM = ROOT / 'sql/20261228_host_platform.sql'
ROLLBACK = ROOT / 'sql/20261226_cafe_tournaments_rollback.sql'
TABLES = ['users', 'events', 'teams', 'team_members', 'registrations', 'winners', 'provisional_results', 'tournament_seeds',
          'tournament_matches', 'match_participants', 'match_result_submissions', 'match_disputes', 'map_veto_actions']


def run_sql(engine, path):
    with engine.connect() as c:
        c.exec_driver_sql(path.read_text().replace('%', '%%'))
        c.commit()


@pytest.fixture(scope='module')
def world():
    schema = 'tourney_' + uuid.uuid4().hex
    base = URL.replace('postgresql://', 'postgresql+psycopg2://')
    admin = create_engine(base)
    with admin.begin() as c:
        c.execute(text(f'CREATE SCHEMA {schema}'))
    url = base + ('&' if '?' in base else '?') + f'options=-csearch_path%3D{schema}'
    saved = {k: os.environ.get(k) for k in ('DATABASE_URI', 'JWT_SECRET_KEY', 'SECRET_KEY', 'BOOKING_SOCKET_URL',
                                            'KIOSK_EXPIRY_ENABLED', 'CAFE_RECONCILER_ENABLED')}
    os.environ.update(DATABASE_URI=url, JWT_SECRET_KEY='j' * 48, SECRET_KEY='s' * 48, BOOKING_SOCKET_URL='',
                      KIOSK_EXPIRY_ENABLED='false', CAFE_RECONCILER_ENABLED='false')
    stubs = {k: v for k, v in sys.modules.items() if k == 'app' or k.startswith('app.')}
    for name in stubs:
        del sys.modules[name]
    patch = pytest.MonkeyPatch()
    import app.services.websocket_service as ws
    patch.setattr(ws, 'start_upstream_bridge', lambda *_: None)
    from app import create_app
    app = create_app()
    app.config['TESTING'] = True
    from app.extension.extensions import db
    import app.services.subscription_entitlements as plans
    patch.setattr(plans, 'require_feature', lambda *_: None)
    engine = create_engine(url)
    with app.app_context():
        meta = db.metadata
        with engine.begin() as c:
            c.execute(text('CREATE TABLE vendors(id bigint PRIMARY KEY, cafe_name text, display_name text)'))
            c.execute(text("INSERT INTO vendors VALUES (1,'One Cafe',NULL),(2,'Two Cafe',NULL)"))
        meta.create_all(engine, tables=[meta.tables[t] for t in TABLES])
    # Back to the schema production has today, then the real migration, twice.
    run_sql(engine, ROLLBACK)
    with engine.begin() as c:
        c.execute(text('ALTER TABLE teams ALTER COLUMN created_by_user SET NOT NULL'))
        c.execute(text('ALTER TABLE teams ADD CONSTRAINT teams_team_name_key UNIQUE (team_name)'))
        for n in range(1, 60):
            c.execute(text('INSERT INTO users(id,fid,name,game_username) VALUES (:i,:f,:n,:g)'),
                      {'i': n, 'f': f'f{n}', 'n': f'Player {n}', 'g': f'gamer{n}'})
    run_sql(engine, MIGRATION)
    run_sql(engine, MIGRATION)
    run_sql(engine, ORGANIZERS)
    run_sql(engine, PLATFORM)
    yield app, engine
    patch.undo()
    with app.app_context():
        db.session.remove()
        db.engine.dispose()
    engine.dispose()
    with admin.begin() as c:
        c.execute(text(f'DROP SCHEMA {schema} CASCADE'))
    admin.dispose()
    for name in [k for k in sys.modules if k == 'app' or k.startswith('app.')]:
        del sys.modules[name]
    sys.modules.update(stubs)
    for k, v in saved.items():
        os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


class Api:
    def __init__(self, app, vendor=1):
        from flask_jwt_extended import create_access_token
        with app.app_context():
            token = create_access_token(identity=str(vendor), additional_claims={'vendor': {'id': vendor}})
        self.client, self.headers = app.test_client(), {'Authorization': f'Bearer {token}'}

    def __call__(self, method, path, body=None, status=200):
        r = self.client.open('/api/vendor/events' + path, method=method, json=body, headers=self.headers)
        assert r.status_code == status, (method, path, r.status_code, r.get_data(as_text=True))
        return r.get_json()


@pytest.fixture
def api(world):
    return Api(world[0])


def when(hours):
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def make(api, status='published', **extra):
    body = {'title': 'Friday Cup', 'start_at': when(2), 'end_at': when(7), 'team_size': 1, 'max_team_size': 1,
            'capacity_team': 16, 'status': status, **extra}
    return api('POST', '/', body, 201)['id']


def enter(api, event, count, **extra):
    return [api('POST', f'/{event}/registrations/', {'team_name': f'P{n}', **extra}, 201) for n in range(1, count + 1)]


def detail(api, event):
    return api('GET', f'/{event}/detail')


def matches(api, event, round_number=None):
    return [m for m in detail(api, event)['matches'] if round_number in (None, m['round_number'])]


def win(api, event, match, side='a', status=200, **extra):
    return api('POST', f"/{event}/matches/{match['id']}/admin-result",
               {'winner_team_id': match[f'team_{side}_id'], **extra}, status)


@pytest.mark.parametrize('count', [2, 3, 4, 5, 6, 7, 8, 9, 13, 16])
def test_every_bracket_size_plays_to_one_champion(api, count):
    event = make(api)
    enter(api, event, count)
    api('POST', f'/{event}/bracket/generate', {}, 201)
    first = matches(api, event, 1)
    assert all(m['team_a_id'] or m['team_b_id'] for m in first), 'a first-round match has no team'
    played = 0
    while True:
        ready = [m for m in matches(api, event) if m['team_a_id'] and m['team_b_id'] and not m['winner_team_id']]
        if not ready:
            break
        if played < count - 2:
            assert detail(api, event)['standings'] == []  # nobody is champion before the final
        win(api, event, ready[0])
        played += 1
    assert played == count - 1  # knockout: every team but one loses once
    standings = detail(api, event)['standings']
    assert [s['rank'] for s in standings][:2] == [1, 2] and len(standings) == count
    if count >= 4:
        assert [s['rank'] for s in standings][2:4] == [3, 3]
    assert standings[0]['team_name'] == 'P1' and standings[1]['team_name'] == 'P2'  # top seeds meet in the final


def test_one_semi_final_does_not_crown_a_champion(api):
    event = make(api)
    enter(api, event, 4)
    api('POST', f'/{event}/bracket/generate', {}, 201)
    win(api, event, matches(api, event, 1)[0], team_a_score=13, team_b_score=7)
    final = matches(api, event, 2)[0]
    assert final['status'] == 'pending' and final['winner_team_id'] is None and final['team_b_id'] is None
    done = matches(api, event, 1)[0]
    assert (done['team_a_score'], done['team_b_score']) == (13, 7)


def test_correcting_a_result(api):
    event = make(api)
    enter(api, event, 4)
    api('POST', f'/{event}/bracket/generate', {}, 201)
    one, two = matches(api, event, 1)
    win(api, event, one, 'a')
    win(api, event, one, 'b')  # typed wrong, nothing later played yet
    assert matches(api, event, 2)[0]['team_a_id'] == one['team_b_id']
    win(api, event, two)
    win(api, event, matches(api, event, 2)[0])
    assert win(api, event, one, 'a', 409)['code'] == 'later_result_exists'
    win(api, event, one, 'a', force=True)
    final = matches(api, event, 2)[0]
    assert final['winner_team_id'] is None and final['status'] == 'ready' and final['team_a_id'] == one['team_a_id']
    assert detail(api, event)['standings'] == []
    assert win(api, event, one, 'a', 400, team_a_score=1, team_b_score=5)['field'] == 'score'


def test_results_can_be_published_after_the_end_time(api, world):
    event = make(api)
    teams = enter(api, event, 3)
    api('POST', f'/{event}/bracket/generate', {}, 201)
    with world[1].begin() as c:  # finished 5 days ago and nobody published
        c.execute(text("UPDATE events SET start_at=now()-interval '6 day', end_at=now()-interval '5 day' WHERE id=:e"), {'e': event})
    assert api('GET', f'/{event}')['status'] == 'completed'
    ranks = [{'team_id': t['team_id'], 'rank': n} for n, t in enumerate(teams, 1)]
    api('POST', f'/{event}/results/publish', {'winners': ranks}, 201)
    got = api('GET', f'/{event}/results/winners')
    assert [w['team']['name'] for w in got] == ['P1', 'P2', 'P3'] and got[0]['team']['member_count'] == 0
    # correcting is allowed, a bad correction changes nothing
    for bad in ([{'team_id': str(uuid.uuid4()), 'rank': 1}], [{'team_id': teams[0]['team_id'], 'rank': 2}],
                [ranks[0], {**ranks[1], 'rank': 1}], [], 'x'):
        api('POST', f'/{event}/results/publish', {'winners': bad}, 400)
    assert len(api('GET', f'/{event}/results/winners')) == 3
    api('POST', f'/{event}/results/publish', {'winners': [{'team_id': teams[2]['team_id'], 'rank': 1}]}, 201)
    assert api('GET', f'/{event}/results/winners')[0]['team']['name'] == 'P3'
    api('DELETE', f'/{event}/bracket', status=409)
    api('POST', f'/{event}/registrations/', {'team_name': 'late'}, 409)


def test_overrunning_tournament_stays_live(api, world):
    event = make(api)
    with world[1].begin() as c:
        c.execute(text("UPDATE events SET start_at=now()-interval '6 hour', end_at=now()-interval '1 hour' WHERE id=:e"), {'e': event})
    assert api('GET', f'/{event}')['status'] == 'ongoing'
    enter(api, event, 2)


@pytest.mark.parametrize('body,field', [
    ({'title': ' '}, 'title'), ({'start_at': None}, 'start_at'), ({'end_at': when(1)}, 'end_at'), ({'start_at': 'soon'}, 'start_at'),
    ({'registration_fee': -1}, 'registration_fee'), ({'registration_fee': 'NaN'}, 'registration_fee'), ({'capacity_team': 1}, 'capacity_team'),
    ({'max_team_size': 0}, 'max_team_size'), ({'format': 'double'}, 'format'), ({'registration_deadline': when(9)}, 'registration_deadline'),
    ({'prize_pool': 500, 'prize_source': 'sponsor'}, 'sponsor_name'),
    ({'prize_breakdown': [{'rank': 1, 'amount': 5}, {'rank': 1, 'amount': 5}]}, 'prize_breakdown'),
    ({'sponsors': [{'name': ' '}]}, 'sponsors'), ({'sponsors': [{'name': 'A'}, {'name': 'a'}]}, 'sponsors'),
    ({'sponsors': [{'name': 'A', 'url': 'javascript:alert(1)'}]}, 'sponsors'), ({'sponsors': [{'name': 'A', 'url': 'http://[x'}]}, 'sponsors'),
    ({'sponsors': [{'name': 'A', 'logo_url': 'data://x'}]}, 'sponsors'), ({'sponsors': [{'name': str(n)} for n in range(7)]}, 'sponsors'),
    ({'sponsors': [{'name': 'A', 'presenter': True}, {'name': 'B', 'presenter': True}]}, 'sponsors')])
def test_bad_input_names_the_field(api, body, field):
    base = {'title': 'Cup', 'start_at': when(2), 'end_at': when(7), 'status': 'published'}
    assert api('POST', '/', {**base, **body}, 400)['field'] == field


def test_fee_with_prize_is_the_cafes_choice(api, monkeypatch):
    both = {'registration_fee': 200, 'prize_breakdown': [{'rank': 1, 'amount': 3000}, {'rank': 2, 'label': '5 free hours'}]}
    base = {'title': 'Cup', 'start_at': when(2), 'end_at': when(7), **both}
    assert api('POST', '/', base, 409)['code'] == 'fee_with_prize_ack_required'
    event = api('POST', '/', {**base, 'accept_fee_with_prize': True}, 201)['id']
    got = api('GET', f'/{event}')
    assert got['prize_pool'] == 3000 and got['fee_prize_ack_at'] and got['payment_mode'] == 'at_cafe'
    api('PATCH', f'/{event}', {'title': 'Renamed'})
    free = make(api, prize_pool=1000)
    assert api('PATCH', f'/{free}', {'registration_fee': 50}, 409)['code'] == 'fee_with_prize_ack_required'
    make(api, registration_fee=100)  # a fee alone needs nothing
    monkeypatch.setenv('TOURNAMENT_FEE_WITH_PRIZE', 'block')
    assert api('POST', '/', {**base, 'accept_fee_with_prize': True}, 400)['code'] == 'fee_with_prize_blocked'


def test_sponsors_are_saved_with_the_presenting_brand_first(api):
    event = make(api, sponsors=[{'name': 'Local  Pizza'}, {'name': 'Big Mouse', 'url': 'bigmouse.in/cup', 'presenter': True,
                                                           'logo_url': 'https://cdn.example/x.png', 'extra': 1}])
    assert api('GET', f'/{event}')['sponsors'] == [
        {'name': 'Big Mouse', 'logo_url': 'https://cdn.example/x.png', 'url': 'https://bigmouse.in/cup', 'presenter': True},
        {'name': 'Local Pizza', 'logo_url': '', 'url': '', 'presenter': False}]
    enter(api, event, 2)
    api('PATCH', f'/{event}', {'sponsors': []})  # a brand can change after teams entered
    assert api('GET', f'/{event}')['sponsors'] == []


def test_patch_cannot_move_a_tournament_to_another_cafe(api):
    event = make(api)
    api('PATCH', f'/{event}', {'vendor_id': 2, 'id': str(uuid.uuid4()), 'created_at': when(-99), 'title': 'New'})
    assert api('GET', f'/{event}')['title'] == 'New'


def test_another_cafe_sees_and_changes_nothing(api, world):
    event = make(api)
    entry = enter(api, event, 2)[0]
    api('POST', f'/{event}/bracket/generate', {}, 201)
    match = matches(api, event)[0]
    other = Api(world[0], 2)
    for method, path, body in [('GET', '', None), ('GET', '/detail', None), ('PATCH', '', {'title': 'x'}), ('POST', '/cancel', {}),
                               ('DELETE', '', None), ('PUT', '/points', {'scores': []}), ('GET', '/registrations/', None),
                               ('POST', '/registrations/', {'team_name': 'x'}), ('PATCH', f"/registrations/{entry['id']}", {'checked_in': True}),
                               ('PATCH', f"/registrations/{entry['id']}/payment", {'payment_status': 'paid'}), ('GET', '/teams/', None),
                               ('GET', '/results/winners', None), ('POST', '/results/publish', {'winners': []}),
                               ('POST', '/bracket/generate', {}), ('DELETE', '/bracket', None), ('GET', '/matches', None),
                               ('POST', f"/matches/{match['id']}/admin-result", {'winner_team_id': match['team_a_id']})]:
        other(method, f'/{event}{path}', body, 404)


def test_walk_in_entries(api):
    event = make(api, team_size=5, max_team_size=5, capacity_team=3, registration_fee=500)
    one = api('POST', f'/{event}/registrations/', {'team_name': ' Team  Alpha ', 'contact_name': 'Asha', 'contact_phone': '98765 43210',
                                                   'players': ['A', 'B', ' ']}, 201)
    assert one['status'] == 'pending'
    assert api('POST', f'/{event}/registrations/', {'team_name': 'team alpha'}, 409)['code'] == 'name_taken'
    assert api('POST', f'/{event}/registrations/', {'team_name': 'B', 'contact_phone': '12'}, 400)['field'] == 'contact_phone'
    assert api('POST', f'/{event}/registrations/', {'team_name': 'B', 'players': list('abcdef')}, 400)['field'] == 'players'
    api('POST', f'/{event}/registrations/', {'team_name': 'B', 'paid': True, 'checked_in': True}, 201)
    api('POST', f'/{event}/registrations/', {'team_name': 'C', 'paid': True}, 201)
    assert api('POST', f'/{event}/registrations/', {'team_name': 'D'}, 409)['code'] == 'full'
    row = next(r for r in detail(api, event)['registrations'] if r['id'] == one['id'])
    assert (row['team_name'], row['players'], row['source']) == ('Team Alpha', ['A', 'B'], 'walk_in')
    # the same name works in another tournament
    api('POST', f'/{make(api)}/registrations/', {'team_name': 'Team Alpha'}, 201)
    # unpaid team is not drawn; after payment it is
    api('POST', f'/{event}/bracket/generate', {}, 201)
    assert len(matches(api, event)) == 1
    api('PATCH', f"/{event}/registrations/{one['id']}/payment", {'payment_status': 'paid'})
    api('POST', f'/{event}/bracket/generate', {'force': True}, 201)
    assert len(matches(api, event)) == 3
    assert api('PATCH', f"/{event}/registrations/{one['id']}", {'status': 'canceled'}, 409)['code'] == 'has_bracket'
    api('DELETE', f'/{event}/bracket')
    api('PATCH', f"/{event}/registrations/{one['id']}", {'status': 'canceled'})
    api('POST', f'/{event}/registrations/', {'team_name': 'D'}, 201)
    assert api('PATCH', f"/{event}/registrations/{one['id']}", {'status': 'confirmed'}, 409)['code'] == 'full'
    assert api('PATCH', f'/{event}', {'registration_fee': 0}, 409)['code'] == 'has_entries'
    assert api('PATCH', f'/{event}', {'capacity_team': 2}, 409)['code'] == 'has_entries'


def test_check_in(api):
    event = make(api)
    rows = enter(api, event, 4)
    api('POST', f'/{event}/check-in/open')
    assert 'checked-in' in api('POST', f'/{event}/bracket/generate', {'require_check_in': True}, 400)['error']
    for row in rows[:3]:
        api('PATCH', f"/{event}/registrations/{row['id']}", {'checked_in': True})
    api('PATCH', f"/{event}/registrations/{rows[2]['id']}", {'checked_in': False})
    api('POST', f'/{event}/check-in/close')
    api('POST', f'/{event}/check-in/open')
    assert detail(api, event)['event']['check_in_ends_at'] is None
    api('POST', f'/{event}/bracket/generate', {'require_check_in': True}, 201)
    assert len(matches(api, event)) == 1


def test_points_table(api, world):
    event = make(api, format='points_table')
    rows = enter(api, event, 4)
    api('POST', f'/{event}/bracket/generate', {}, 400)
    scores = [{'registration_id': r['id'], 'points': p} for r, p in zip(rows, (10, 32.5, 10, ''))]
    got = api('PUT', f'/{event}/points', {'scores': scores})['standings']
    assert [(s['team_name'], s['rank']) for s in got] == [('P2', 1), ('P1', 2), ('P3', 2)]
    with world[1].connect() as c:
        assert c.execute(text('SELECT count(*) FROM provisional_results WHERE event_id=:e'), {'e': event}).scalar() == 3
    for bad in ('x', 'NaN', '1e99'):
        api('PUT', f'/{event}/points', {'scores': [{'registration_id': rows[0]['id'], 'points': bad}]}, 400)
    api('PUT', f'/{event}/points', {'scores': [{'registration_id': str(uuid.uuid4()), 'points': 1}]}, 400)


def test_life_cycle(api):
    draft = make(api, status='draft')
    api('POST', f'/{draft}/registrations/', {'team_name': 'x'}, 409)
    api('DELETE', f'/{draft}')
    api('GET', f'/{draft}', status=404)
    event = make(api)
    api('DELETE', f'/{event}', status=409)
    enter(api, event, 2)
    api('PATCH', f'/{event}', {'status': 'draft'}, 409)
    assert api('PATCH', f'/{event}', {'status': 'ongoing'})['status'] == 'ongoing'
    assert api('GET', f'/{event}')['status'] == 'ongoing'  # stays started although it was planned for later
    api('POST', f'/{event}/cancel', {'reason': 'Power cut'})
    api('POST', f'/{event}/cancel', {})
    got = api('GET', f'/{event}')
    assert got['status'] == 'canceled' and got['cancel_reason'] == 'Power cut'
    api('PATCH', f'/{event}', {'status': 'published'}, 409)
    api('POST', f'/{event}/results/publish', {'winners': []}, 409)
    api('POST', f'/{event}/bracket/generate', {}, 400)
    assert api('PATCH', f'/{make(api)}', {'status': 'canceled'})['status'] == 'canceled'  # older dashboard


def test_two_desks_cannot_take_the_same_last_place(api, world):
    event = make(api, capacity_team=2)
    enter(api, event, 1)
    desks = [Api(world[0]) for _ in range(6)]

    def add(n):
        d = desks[n]
        return d.client.post(f'/api/vendor/events/{event}/registrations/', json={'team_name': f'race {n}'}, headers=d.headers).status_code
    with ThreadPoolExecutor(6) as pool:
        assert sorted(pool.map(add, range(6))) == [201] + [409] * 5


def test_two_clicks_make_one_bracket(api, world):
    event = make(api)
    enter(api, event, 6)
    desks = [Api(world[0]) for _ in range(4)]
    with ThreadPoolExecutor(4) as pool:
        codes = sorted(pool.map(lambda d: d.client.post(f'/api/vendor/events/{event}/bracket/generate', json={}, headers=d.headers).status_code, desks))
    assert codes == [201, 400, 400, 400] and len(matches(api, event)) == 7


def test_players_are_told(api, world, monkeypatch):
    from app.services import tournament_notify
    sent = []
    monkeypatch.setattr(tournament_notify, '_deliver', lambda app, messages, event_id, source: sent.extend(messages))
    event = make(api)
    rows = enter(api, event, 2)
    with world[1].begin() as c:
        c.execute(text("INSERT INTO team_members(team_id,user_id,role,joined_at) VALUES (:t,7,'captain',now())"), {'t': rows[0]['team_id']})
    api('POST', f'/{event}/bracket/generate', {}, 201)
    api('POST', f'/{event}/results/publish', {'winners': [{'team_id': rows[0]['team_id'], 'rank': 1}]}, 201)
    import time
    time.sleep(.2)
    assert [(m[0], m[1]) for m in sent] == [(7, 'Bracket is out'), (7, 'Results are out')]
    assert 'against P2' in sent[0][2] and '#1' in sent[1][2]


def test_banner_of_another_cafe_cannot_be_deleted(api):
    api('DELETE', '/delete-banner', {'public_id': 'EVENT_BANNERS/vendor_2_cup_1'}, 404)


def test_rollback_then_migrate_again(world):
    app, engine = world
    run_sql(engine, ROLLBACK)
    run_sql(engine, ROLLBACK)
    run_sql(engine, MIGRATION)
