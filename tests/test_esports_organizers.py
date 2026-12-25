"""Esports organizers end to end on the real app. Set CAFE_TEST_DATABASE_URL to a disposable PostgreSQL DB."""
import re
import uuid

import pytest
from sqlalchemy import text

import tests.test_cafe_tournaments as cafe
from tests.test_cafe_tournaments import ORGANIZERS, ROOT, URL, run_sql, when, world  # noqa: F401 (fixture)

pytestmark = pytest.mark.skipif(not URL.startswith('postgresql'), reason='needs CAFE_TEST_DATABASE_URL')
ROLLBACK = ROOT / 'sql/20261227_esports_organizers_rollback.sql'
PROFILE = {'name': 'Night Owls', 'contact_name': 'Asha', 'phone': '9876543210', 'city': 'Pune', 'about': 'Weekly cups',
           'games': ['bgmi'], 'discord_url': 'discord.gg/owls'}


@pytest.fixture(autouse=True)
def pushes(monkeypatch, world):
    from app.services import tournament_notify
    sent = []
    monkeypatch.setattr(tournament_notify, '_send', lambda event, messages: sent.extend(messages))
    return sent


class Host:
    """One signed-in person of an organizer."""

    def __init__(self, app, engine, email=None):
        self.app, self.engine, self.client = app, engine, app.test_client()
        self.email = email or f'{uuid.uuid4().hex[:10]}@host.test'
        self.headers = {}
        self('POST', '/auth/code', {'email': self.email})
        self.headers = {'Authorization': 'Bearer ' + self('POST', '/auth/verify', {
            'email': self.email, 'code': self.code()})['token']}

    def code(self):
        mail = [m for m in self.app.extensions['hash_mail_outbox'] if self.email in str(m['To'])][-1]
        return re.search(r'\b(\d{6})\b', mail['Subject']).group(1)

    def __call__(self, method, path, body=None, status=None):
        r = self.client.open('/api/organizer' + path, method=method, json=body, headers=self.headers)
        assert r.status_code == status if status else r.status_code < 300, (method, path, r.status_code, r.get_data(as_text=True))
        return r.get_json()

    def sql(self, statement, **values):
        with self.engine.begin() as c:
            return c.execute(text(statement), values)

    def verify(self, name=None):
        self('PATCH', '/profile', {**PROFILE, 'name': name or 'Host ' + self.email[:6]})
        self('POST', '/apply', {'accept_terms': True})
        self.sql("UPDATE organizers SET status='verified', verified_at=now() WHERE id=:i",
                 i=self('GET', '/me')['organizer']['id'])
        return self

    def make(self, **extra):
        return self('POST', '/tournaments', {
            'title': 'Owl Cup', 'game': 'bgmi', 'format': 'points_table', 'start_at': when(2), 'end_at': when(30),
            'team_size': 4, 'max_team_size': 4, 'capacity_team': 64, 'match_rules': 'Play fair', 'status': 'published',
            **extra}, 201)['id']

    def enter(self, event, count):
        return [self('POST', f'/tournaments/{event}/registrations', {'team_name': f'T{n}'}, 201)['id']
                for n in range(1, count + 1)]

    def detail(self, event):
        return self('GET', f'/tournaments/{event}')


@pytest.fixture
def host(world):
    return Host(*world).verify()


def test_sign_in_makes_one_account_and_codes_cannot_be_reused_or_guessed(world):
    host = Host(*world)
    me = host('GET', '/me')
    assert me['member']['role'] == 'owner' and me['organizer']['status'] == 'draft'
    host('POST', '/auth/verify', {'email': host.email, 'code': host.code()}, 400)
    assert host('POST', '/auth/code', {'email': host.email}, 429)['code'] == 'too_soon'
    host.sql("UPDATE organizer_login_codes SET created_at = created_at - interval '2 minutes'")
    host('POST', '/auth/code', {'email': host.email.upper()})
    code = host.code()
    for guess in range(5):
        host('POST', '/auth/verify', {'email': host.email, 'code': '000000' if code != '000000' else '111111'}, 400)
    host('POST', '/auth/verify', {'email': host.email, 'code': code}, 400)
    for bad in ('', 'a@b', 'a b@c.com', 'x@y.com,z@y.com', None):
        host('POST', '/auth/code', {'email': bad}, 400)


def test_codes_are_limited_per_address(world):
    host = Host(*world)
    for _ in range(4):
        host.sql("UPDATE organizer_login_codes SET created_at = created_at - interval '1 minute' WHERE email=:e", e=host.email)
        host('POST', '/auth/code', {'email': host.email})
    host.sql("UPDATE organizer_login_codes SET created_at = created_at - interval '1 minute' WHERE email=:e", e=host.email)
    assert host('POST', '/auth/code', {'email': host.email}, 429)['code'] == 'too_many'


def test_cafe_and_organizer_tokens_do_not_mix(world, host):
    cafe_api = cafe.Api(world[0])
    assert host.client.get('/api/organizer/me', headers=cafe_api.headers).status_code == 401
    assert host.client.get('/api/vendor/events/', headers=host.headers).status_code in (401, 422)
    assert host.client.get('/api/organizer/me').status_code == 401
    event = host.make()
    assert cafe_api('GET', f'/{event}', status=404)
    mine = cafe.make(cafe_api)
    host('GET', f'/tournaments/{mine}', status=404)
    host('PATCH', f'/tournaments/{mine}', {'title': 'X'}, 404)


def test_other_organizers_see_and_change_nothing(world, host):
    event, other = host.make(), Host(*world).verify()
    for method, path, body in [('GET', '', None), ('PATCH', '', {'title': 'x'}), ('POST', '/cancel', {}), ('DELETE', '', None),
                               ('POST', '/duplicate', {}), ('POST', '/announcements', {'body': 'x'}),
                               ('POST', '/registrations', {'team_name': 'x'}), ('POST', '/bracket', {}),
                               ('POST', '/stages', {}), ('POST', '/winners', {'winners': []}),
                               ('PATCH', '/prizes/1', {'paid': True}), ('POST', '/check-in/open', {})]:
        other(method, f'/tournaments/{event}{path}', body, 404)
    assert other('GET', '/tournaments') == []


def test_verification_gates_publishing(world):
    host = Host(*world)
    assert host('POST', '/apply', {'accept_terms': True}, 400)['code'] == 'incomplete'
    draft = host.make(status='draft')
    assert host('PATCH', f'/tournaments/{draft}', {'status': 'published'}, 403)['code'] == 'not_verified'
    host.verify('Pixel Arena')
    me = host('GET', '/me')['organizer']
    assert me['slug'] == 'pixel-arena' and me['discord_url'] == 'https://discord.gg/owls'
    host('PATCH', f'/tournaments/{draft}', {'status': 'published'})
    assert host('PATCH', '/profile', {'name': 'Riot Games'}, 409)['code'] == 'name_locked'
    host('PATCH', '/profile', {'website_url': 'javascript:alert(1)'}, 400)
    host.sql("UPDATE organizers SET status='suspended' WHERE id=:i", i=me['id'])
    assert host('PATCH', f'/tournaments/{draft}', {'title': 'x'}, 403)['code'] == 'suspended'
    host('GET', f'/tournaments/{draft}')
    host('POST', f'/tournaments/{draft}/cancel', {'reason': 'Suspended'})
    second = Host(*world).verify('Pixel  Arena!')
    assert second('GET', '/me')['organizer']['slug'].startswith('pixel-arena-')


def test_publishing_needs_rules_and_a_free_entry_when_there_is_a_prize(host):
    assert host.make and host('POST', '/tournaments', {'title': 'A', 'start_at': when(1), 'end_at': when(3),
                                                       'capacity_team': 8, 'status': 'published'}, 400)['field'] == 'match_rules'
    fee = {'title': 'A', 'start_at': when(1), 'end_at': when(3), 'registration_fee': 50, 'prize_breakdown': [{'amount': 500}],
           'accept_fee_with_prize': True}
    assert host('POST', '/tournaments', fee, 400)['code'] == 'fee_with_prize_blocked'
    event = host.make(registration_fee=50, payment_mode='online', prize_source='cafe', vendor_id=1)
    row = host.sql('SELECT payment_mode, prize_source, vendor_id FROM events WHERE id=:i', i=event).one()
    assert tuple(row) == ('organizer', 'organizer', None)
    assert host.detail(event)['event']['points_system']['placement'][0] == 10
    host('PATCH', f'/tournaments/{event}', {'venue_type': 'venue'}, 400)
    host('PATCH', f'/tournaments/{event}', {'match_rules': ''}, 400)


def test_team_roles(world, host):
    event = host.make()
    reg = host.enter(event, 2)[0]
    friend = Host(*world)  # signed in once by accident; the empty account gives way to the invite
    member = host('POST', '/team', {'email': friend.email, 'role': 'referee'}, 201)
    host('POST', '/team', {'email': friend.email}, 409)
    assert friend.client.get('/api/organizer/me', headers=friend.headers).status_code == 401
    host.sql("UPDATE organizer_login_codes SET created_at = created_at - interval '2 minutes'")
    referee = Host(*world, email=friend.email)
    assert referee('GET', '/me')['organizer']['id'] == host('GET', '/me')['organizer']['id']
    referee('PATCH', f'/tournaments/{event}/registrations/{reg}', {'checked_in': True})
    for method, path, body in [('PATCH', f'/tournaments/{event}', {'title': 'x'}), ('POST', f'/tournaments/{event}/cancel', {}),
                               ('PATCH', f'/tournaments/{event}/registrations/{reg}', {'status': 'canceled'}),
                               ('POST', '/team', {'email': 'a@b.com'}), ('PATCH', '/profile', {'city': 'x'}),
                               ('POST', f'/tournaments/{event}/winners', {})]:
        referee(method, path, body, 403)
    owner_id = host('GET', '/me')['member']['id']
    assert host('DELETE', f'/team/{owner_id}', status=409)['code'] == 'last_owner'
    host('PATCH', f'/team/{owner_id}', {'role': 'manager'}, 409)
    host('DELETE', f"/team/{member['id']}")
    assert referee.client.get('/api/organizer/me', headers=referee.headers).status_code == 401
    established = Host(*world).verify()
    assert host('POST', '/team', {'email': established.email}, 409)['code'] == 'email_taken'
    host('POST', '/auth/sign-out-everywhere')
    host('GET', '/me', status=401)


def results(regs, kills=None):
    return {'results': [{'registration_id': r, 'placement': i, 'kills': (kills or {}).get(r, 0)}
                        for i, r in enumerate(regs, start=1)]}


def test_groups_to_final_to_paid_prizes(host, pushes):
    event = host.make(prize_breakdown=[{'rank': 1, 'amount': 5000}, {'rank': 2, 'amount': 2000}])
    base = f'/tournaments/{event}'
    regs = host.enter(event, 8)
    stage = host('POST', base + '/stages', {'name': 'Qualifiers', 'group_count': 2}, 201)['id']
    host('POST', base + '/registrations', {'team_name': 'Late'}, 409)
    host('PATCH', f"{base}/registrations/{regs[0]}", {'status': 'canceled'}, 409)
    first_at = when(3)
    host('POST', f'{base}/stages/{stage}/lobbies', {'matches': 2, 'maps': ['Erangel', 'Miramar'], 'first_at': first_at,
                                                    'gap_minutes': 40, 'groups_together': False}, 201)
    groups = host.detail(event)['stages'][0]['groups']
    slots = [[t['registration_id'] for t in g['standings']] for g in groups]
    assert slots[0] == [regs[0], regs[3], regs[4], regs[7]] and slots[1] == [regs[1], regs[2], regs[5], regs[6]]
    assert [m['map_name'] for m in groups[1]['lobbies']] == ['Erangel', 'Miramar']
    times = [m['scheduled_at'] for g in groups for m in g['lobbies']]
    assert times == sorted(times) and len(set(times)) == 4
    lobby = groups[0]['lobbies'][0]['id']
    host('POST', f'{base}/lobbies/{lobby}/room', status=400)
    host('PATCH', f'{base}/lobbies/{lobby}', {'room_id': '123', 'room_password': 'pw'})
    host('POST', f'{base}/lobbies/{lobby}/room')
    host('PATCH', f'{base}/lobbies/{lobby}', {'room_id': '456'})
    assert host.detail(event)['stages'][0]['groups'][0]['lobbies'][0]['room_released_at'] is None
    bad = results(slots[0])
    bad['results'][1]['placement'] = 1
    host('PUT', f'{base}/lobbies/{lobby}/results', bad, 400)
    host('PUT', f'{base}/lobbies/{lobby}/results', results([slots[1][0]]), 400)
    assert host('POST', base + '/stages', {'registration_ids': regs[:4]}, 409)['code'] == 'stage_unfinished'
    for group, order in zip(groups, slots):
        for m in group['lobbies']:
            host('PUT', f"{base}/lobbies/{m['id']}/results", results(order, {order[1]: 6}))
    table = host.detail(event)['stages'][0]['groups'][0]['standings']
    # 6+6 kills twice beats two wins at 10 points each
    assert [(r['registration_id'], r['points'], r['rank']) for r in table[:3]] == [
        (slots[0][1], 24, 1), (slots[0][0], 20, 2), (slots[0][2], 10, 3)]
    assert host('PATCH', base, {'points_system': {'placement': [5], 'kill': 1}}, 409)['field'] == 'points_system'
    host('POST', base + '/stages', {'name': 'Final', 'registration_ids': [str(uuid.uuid4())]}, 400)
    through = [slots[0][0], slots[0][1], slots[1][0], slots[1][1]]
    final = host('POST', base + '/stages', {'name': 'Final', 'registration_ids': through}, 201)['id']
    assert host('PUT', f'{base}/lobbies/{lobby}/results', results(slots[0]), 409)['code'] == 'later_stage_exists'
    host('POST', f'{base}/stages/{final}/lobbies', {}, 201)
    last = host.detail(event)['stages'][1]['groups'][0]['lobbies'][0]['id']
    host('PUT', f'{base}/lobbies/{last}/results', results(through))
    detail = host.detail(event)
    standings = detail['standings']
    assert len(standings) == 8 and [s['rank'] for s in standings[:4]] == [1, 2, 3, 4]
    assert standings[4]['stage'] == 'Qualifiers' and standings[4]['rank'] == 5
    host('POST', base + '/winners', {'winners': [{'team_id': s['team_id'], 'rank': s['rank']} for s in standings[:3]]}, 201)
    host('PUT', f'{base}/lobbies/{last}/results', results(through), 409)
    assert host('GET', '/tournaments')[0]['attention']['prizes_due'] == 2
    host('PATCH', base + '/prizes/3', {'paid': True}, 409)
    host('PATCH', base + '/prizes/1', {'paid': True, 'reference': 'UPI 42'})
    detail = host.detail(event)
    assert detail['winners'][0]['prize_paid_at'] and detail['winners'][0]['prize']['amount'] == 5000
    assert host('POST', base + '/winners', {'winners': [{'team_id': standings[1]['team_id'], 'rank': 1}]}, 409)['code'] == 'prize_paid'
    assert any('Marked the prize for #1 as paid' == a['action'] for a in detail['activity'])


def test_ties_penalties_and_removing_a_stage(host):
    event = host.make()
    base, regs = f'/tournaments/{event}', host.enter(event, 3)
    stage = host('POST', base + '/stages', {}, 201)['id']
    host('POST', f'{base}/stages/{stage}/lobbies', {'matches': 1}, 201)
    lobby = host.detail(event)['stages'][0]['groups'][0]['lobbies'][0]['id']
    host('PUT', f'{base}/lobbies/{lobby}/results', {'results': [
        {'registration_id': regs[0], 'placement': 1, 'kills': 0, 'penalty': 5}, {'registration_id': regs[1], 'placement': 2, 'kills': 2}]})
    table = host.detail(event)['stages'][0]['groups'][0]['standings']
    assert [(t['registration_id'], t['points']) for t in table] == [(regs[1], 8), (regs[0], 5), (regs[2], 0)]
    host('PUT', f'{base}/points', {'scores': []}, 404)
    assert host('DELETE', f'{base}/stages/{stage}', status=409)['code'] == 'has_results'
    host('DELETE', f'{base}/stages/{stage}?force=1')
    host('POST', base + '/registrations', {'team_name': 'Late'}, 201)


def test_moving_a_team_before_the_first_match(host):
    event = host.make()
    base, regs = f'/tournaments/{event}', host.enter(event, 4)
    stage = host('POST', base + '/stages', {'group_count': 2, 'shuffle': True}, 201)['id']
    groups = host.detail(event)['stages'][0]['groups']
    team = groups[0]['standings'][0]['registration_id']
    host('PATCH', f'{base}/stages/{stage}/teams/{team}', {'group_number': 2})
    groups = host.detail(event)['stages'][0]['groups']
    assert [len(g['standings']) for g in groups] == [1, 3]
    host('PATCH', f'{base}/stages/{stage}/teams/{team}', {'group_number': 3}, 400)
    assert len(regs) == 4


def test_knockout_rooms_disputes_and_results(host, pushes):
    event = host.make(game='valorant', format='single_elimination', team_size=5, max_team_size=5)
    base = f'/tournaments/{event}'
    host.enter(event, 4)
    assert host('POST', base + '/stages', {}, 409)['code'] == 'wrong_format'
    host('POST', base + '/bracket', {}, 201)
    host('POST', base + '/bracket', {}, 400)
    host('POST', base + '/rounds/1/schedule', {'first_at': when(3), 'gap_minutes': 30, 'at_once': 1})
    m = host.detail(event)['matches']
    assert m[0]['scheduled_at'] < m[1]['scheduled_at'] and m[2]['scheduled_at'] is None
    assert 'front desk' not in m[0]['lobby_instructions'] and 'cafe' not in m[0]['lobby_instructions'].lower()
    host('PATCH', f"{base}/matches/{m[0]['id']}", {'room_id': 'ABC', 'stream_url': 'twitch.tv/owls'})
    host('POST', f"{base}/matches/{m[0]['id']}/room")
    host('POST', f"{base}/matches/{m[2]['id']}/room", status=409)
    host.sql("INSERT INTO match_disputes(id,match_id,event_id,reason,status) VALUES (gen_random_uuid(),:m,:e,'Wrong score','open')",
             m=m[0]['id'], e=event)
    assert host.detail(event)['matches'][0]['disputes'][0]['reason'] == 'Wrong score'
    assert host('GET', '/tournaments')[0]['attention']['disputes'] == 1
    assert host('GET', '/tournaments')[0]['attention']['playing'] is True
    winners = {'winners': [{'team_id': m[0]['team_a_id'], 'rank': 1}]}
    assert host('POST', base + '/winners', winners, 409)['code'] == 'open_disputes'
    for index in (0, 1, 2):
        match = host.detail(event)['matches'][index]
        host('POST', f"{base}/matches/{match['id']}/result", {'winner_team_id': match['team_a_id'], 'team_a_score': 13,
                                                              'team_b_score': 7})
    assert host.detail(event)['matches'][0]['disputes'] == []
    assert [s['rank'] for s in host.detail(event)['standings']] == [1, 2, 3, 3]
    host('POST', base + '/winners', winners, 201)


def test_entry_approval_duplicate_announce_and_draft_delete(host, pushes):
    event = host.make(entry_approval=True, registration_fee=100)
    base, regs = f'/tournaments/{event}', host.enter(event, 3)
    assert host('GET', '/tournaments')[0]['attention']['pending'] == 3
    assert host('POST', base + '/registrations/decide', {'registration_ids': regs[:2], 'accept': True})['changed'] == 2
    assert host('POST', base + '/registrations/decide', {'registration_ids': regs, 'accept': False})['changed'] == 1
    host('POST', base + '/registrations/decide', {'registration_ids': ['x'], 'accept': False}, 400)
    host('POST', base + '/announcements', {'body': 'Rooms open at 6'}, 201)
    host('POST', base + '/announcements', {'body': 'Rooms open at 6'}, 409)
    host('POST', base + '/announcements', {'body': ' '}, 400)
    copy = host('POST', base + '/duplicate', status=201)['id']
    new, old = host.detail(copy)['event'], host.detail(event)['event']
    assert new['status'] == 'draft' and new['entries_count'] == 0 and new['start_at'] > old['start_at']
    assert new['match_rules'] == old['match_rules'] and new['entry_approval'] is True
    host('DELETE', f'/tournaments/{copy}')
    host('DELETE', base, status=409)


def test_upload_accepts_only_pictures(host, monkeypatch):
    import io
    from app.services.cloudinary_event_service import CloudinaryEventImageService as Images
    monkeypatch.setattr(Images, 'upload_event_banner', staticmethod(
        lambda *a, **k: {'success': True, 'url': 'https://res.cloudinary.com/x.png', 'public_id': k['owner']}))

    def send(data):
        return host.client.post('/api/organizer/upload', data={'image': (io.BytesIO(data), 'a.png')}, headers=host.headers)
    assert send(b'<svg onload=alert(1)>').status_code == 400
    assert send(b'\x89PNG' + b'0' * (5 * 1024 * 1024)).status_code == 400
    assert send(b'\x89PNG0000').get_json()['public_id'] == 'organizer'


class Admin:
    def __init__(self, app):
        self.client = app.test_client()

    def __call__(self, method, path='', body=None, status=None, key='a' * 40):
        r = self.client.open('/api/admin/organizers' + path, method=method, json=body, headers={'x-admin-key': key})
        assert r.status_code == status if status else r.status_code < 300, (method, path, r.status_code, r.get_data(as_text=True))
        return r.get_json().get('data')


@pytest.fixture
def admin(world, monkeypatch):
    monkeypatch.setenv('SUPER_ADMIN_API_KEY', 'a' * 40)
    return Admin(world[0])


def mails(app, to):
    import time
    time.sleep(.3)  # status emails go out in the background
    return [m['Subject'] for m in app.extensions['hash_mail_outbox'] if to in str(m['To'])]


def test_admin_needs_the_key(world, admin):
    admin('GET', status=401, key='wrong')
    host = Host(*world)
    assert host.client.get('/api/admin/organizers', headers=host.headers).status_code == 401


def test_admin_reviews_an_application(world, admin):
    host = Host(*world)
    host('PATCH', '/profile', {**PROFILE, 'name': 'Reviewed ' + host.email[:6]})
    host('POST', '/apply', {'accept_terms': True})
    oid = host('GET', '/me')['organizer']['id']
    row = next(o for o in admin('GET', '?status=submitted')['organizers'] if o['id'] == oid)
    assert row['owner_email'] == host.email and row['phone'] == '9876543210'
    assert [o['id'] for o in admin('GET', f'?q={host.email}')['organizers']] == [oid]
    assert admin('GET', '?q=%25_')['organizers'] == []
    admin('POST', f'/{oid}/decision', {'action': 'reject'}, 400)
    admin('POST', f'/{oid}/decision', {'action': 'suspend', 'note': 'x'}, 409)
    admin('POST', f'/{oid}/decision', {'action': 'reject', 'note': 'Add your Instagram', 'actor': 'Ravi'})
    me = host('GET', '/me')['organizer']
    assert me['status'] == 'rejected' and me['review_note'] == 'Add your Instagram' and 'admin_note' not in me
    host('POST', '/apply', {'accept_terms': True})
    admin('PATCH', f'/{oid}', {'admin_note': 'Met at Pune event'})
    admin('POST', f'/{oid}/decision', {'action': 'verify', 'actor': 'Ravi'})
    event = host.make()
    admin('POST', f'/{oid}/decision', {'action': 'suspend', 'note': 'Unpaid prizes'})
    host('POST', f'/tournaments/{event}/announcements', {'body': 'hi'}, 403)
    admin('POST', f'/{oid}/decision', {'action': 'restore'})
    host('POST', f'/tournaments/{event}/announcements', {'body': 'hi'}, 201)
    detail = admin('GET', f'/{oid}')
    assert detail['organizer']['admin_note'] == 'Met at Pune event' and detail['organizer']['reviewed_by'] == 'Hash admin'
    assert detail['tournaments'][0]['id'] == event and 'Verified the account' in [a['action'] for a in detail['activity']]
    subjects = mails(world[0], host.email)
    assert any('is now verified' in s for s in subjects) and any('suspended' in s for s in subjects)


def test_admin_onboards_a_partner(world, admin):
    email = f'{uuid.uuid4().hex[:8]}@partner.test'
    admin('POST', '', {'email': email}, 400)
    oid = admin('POST', '', {'email': email, 'name': 'Partner League', 'city': 'Delhi', 'verified': True}, 201)['id']
    assert admin('POST', '', {'email': email, 'name': 'Again'}, 409) is None
    host = Host(*world, email=email)
    me = host('GET', '/me')
    assert me['organizer']['id'] == oid and me['organizer']['status'] == 'verified' and me['member']['role'] == 'owner'
    event = host.make()
    admin('PATCH', f'/{oid}', {'name': 'Partner League India'})
    assert host('GET', '/me')['organizer']['name'] == 'Partner League India'
    member = admin('POST', f'/{oid}/team', {'email': 'x' + email, 'role': 'manager'}, 201)['id']
    admin('PATCH', f'/{oid}/team/{member}', {'role': 'owner'})
    admin('DELETE', f"/{oid}/team/{me['member']['id']}")
    admin('DELETE', f'/{oid}/team/{member}', status=409)
    admin('DELETE', f'/{oid}', status=409)
    assert event in [t['id'] for t in admin('GET', '/tournaments')]
    admin('POST', f'/{oid}/tournaments/{event}/visibility', {'visible': False})
    admin('POST', f'/{oid}/tournaments/{event}/cancel', {}, 400)
    admin('POST', f'/{oid}/tournaments/{event}/cancel', {'reason': 'Fake sponsor'})
    row = admin('GET', f'/{oid}')['tournaments'][0]
    assert row['status'] == 'canceled' and row['visibility'] is False
    draft = admin('POST', '', {'email': 'd' + email, 'name': 'Draft Host'}, 201)
    assert draft['status'] == 'draft'
    admin('DELETE', f"/{draft['id']}")


def test_admin_hears_when_an_email_was_not_sent(world, admin, monkeypatch):
    email = f'{uuid.uuid4().hex[:8]}@partner.test'
    assert admin('POST', '', {'email': 'a' + email, 'name': 'Mail Works', 'verified': True}, 201)['email_sent'] is True
    # As in production without MAIL_SERVER: everything is saved, only the email is missing.
    monkeypatch.setitem(world[0].config, 'TESTING', False)
    monkeypatch.setitem(world[0].config, 'MAIL_SUPPRESS_SEND', False)
    monkeypatch.setitem(world[0].config, 'MAIL_SERVER', '')
    made = admin('POST', '', {'email': 'b' + email, 'name': 'Mail Fails'}, 201)
    assert made['email_sent'] is False
    done = admin('POST', f"/{made['id']}/decision", {'action': 'verify'})
    assert done['status'] == 'verified' and done['email_sent'] is False
    assert admin('POST', f"/{made['id']}/team", {'email': 'c' + email, 'role': 'manager'}, 201)['email_sent'] is False


def test_admin_sees_unpaid_prizes(world, admin, host):
    event = host.make(prize_breakdown=[{'rank': 1, 'amount': 100}])
    host.enter(event, 2)
    team = host.detail(event)['registrations'][0]['team_id']
    host('POST', f'/tournaments/{event}/winners', {'winners': [{'team_id': team, 'rank': 1}]})
    host.sql("UPDATE winners SET published_at = now() - interval '9 days' WHERE event_id=:e", e=event)
    oid = host('GET', '/me')['organizer']['id']
    row = next(o for o in admin('GET')['organizers'] if o['id'] == oid)
    assert row['prizes_due'] == 1 and row['prizes_overdue'] == 1
    host('PATCH', f'/tournaments/{event}/prizes/1', {'paid': True})
    assert admin('GET', f'/{oid}')['tournaments'][0]['prizes_due'] == 0


def test_migration_runs_twice_and_rolls_back(world):
    app, engine = world
    run_sql(engine, ORGANIZERS)
    host = Host(app, engine).verify()
    cafe_event = cafe.make(cafe.Api(app))
    host.make()
    with pytest.raises(Exception, match='ck_events_one_host'):
        host.sql('UPDATE events SET organizer_id=1 WHERE id=:i', i=cafe_event)
    run_sql(engine, ROLLBACK)
    run_sql(engine, ROLLBACK)
    assert host.sql('SELECT count(*) FROM events WHERE id=:i', i=cafe_event).scalar() == 1
    run_sql(engine, ORGANIZERS)
    assert cafe.Api(app)('GET', f'/{cafe_event}')['title'] == 'Friday Cup'
