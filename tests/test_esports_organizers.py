"""Esports organizers end to end on the real app. Set CAFE_TEST_DATABASE_URL to a disposable PostgreSQL DB."""
import io
import re
import uuid

from urllib.parse import urlencode

import pytest
from sqlalchemy import text

import tests.test_cafe_tournaments as cafe
from tests.test_cafe_tournaments import ORGANIZERS, PLATFORM, ROOT, URL, run_sql, when, world  # noqa: F401 (fixture)

pytestmark = pytest.mark.skipif(not URL.startswith('postgresql'), reason='needs CAFE_TEST_DATABASE_URL')
ROLLBACK = ROOT / 'sql/20261227_esports_organizers_rollback.sql'
PLATFORM_ROLLBACK = ROOT / 'sql/20261228_host_platform_rollback.sql'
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
        self.sql("UPDATE organizer_login_codes SET ip='earlier'")  # one address for the whole test run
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
        self.sql('UPDATE organizers SET fee_free=true WHERE id=:i', i=self.id)
        self.prove()
        self('POST', '/apply', {'accept_terms': True})
        self.sql("UPDATE organizers SET status='verified', verified_at=now() WHERE id=:i", i=self.id)
        return self

    @property
    def id(self):
        return self('GET', '/me')['organizer']['id']

    def upload(self, kind, number='', id_type='', data=b'%PDF-1.4 test', consent='1', status=201):
        r = self.client.post('/api/organizer/verification/documents', headers=self.headers, data={
            'file': (io.BytesIO(data), 'my paper.pdf'), 'kind': kind, 'number': number, 'id_type': id_type, 'consent': consent})
        assert r.status_code == status, r.get_data(as_text=True)
        return r.get_json()

    def prove(self):
        self.upload('pan', 'ABCDE1234F')
        return self.upload('id_proof', '1234', 'aadhaar')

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


def test_only_new_emails_count_against_a_busy_address(world):
    host = Host(*world)
    host.sql("INSERT INTO organizer_login_codes (email, code_hash, ip, expires_at) "
             "SELECT 'x' || n || '@host.test', 'x', '127.0.0.1', now() FROM generate_series(1, 30) n")
    host.sql("UPDATE organizer_login_codes SET created_at = created_at - interval '1 minute' WHERE email=:e", e=host.email)
    host('POST', '/auth/code', {'email': host.email})
    assert host('POST', '/auth/code', {'email': 'somebody.new@host.test'}, 429)['code'] == 'too_many'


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
    assert host('POST', '/tournaments', {'title': 'A', 'start_at': when(1), 'end_at': when(3)}, 403)['code'] == 'not_verified'
    host.verify('Pixel Arena')
    draft = host.make(status='draft')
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
    assert host('POST', '/tournaments', {'title': 'A', 'start_at': when(1), 'end_at': when(3), 'registration_fee': 50, 'capacity_team': 8,
                                         'match_rules': 'x', 'status': 'published'}, 400)['code'] == 'fee_not_allowed'
    event = host.make(payment_mode='online', prize_source='cafe', vendor_id=1)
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
    event = host.make(entry_approval=True)
    base, regs = f'/tournaments/{event}', host.enter(event, 3)
    host.sql("UPDATE registrations SET status='pending' WHERE event_id=:e", e=event)  # as entries from the website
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
    host.sql('UPDATE organizers SET fee_free=true WHERE id=:i', i=host.id)
    host.prove()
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
    admin('POST', f'/{oid}/decision', {'action': 'verify'}, 409)
    for doc in admin('GET', f'/{oid}')['verification']['documents']:
        admin('POST', f"/{oid}/documents/{doc['id']}", {'accept': True, 'actor': 'Ravi'})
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
    oid = admin('POST', '', {'email': email, 'name': 'Partner League', 'city': 'Delhi', 'verified': True, 'waive': 'Known partner',
                               'fee_free': True}, 201)['id']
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
    assert admin('POST', '', {'email': 'a' + email, 'name': 'Mail Works', 'verified': True, 'waive': 'x'}, 201)['email_sent'] is True
    # As in production without MAIL_SERVER: everything is saved, only the email is missing.
    monkeypatch.setitem(world[0].config, 'TESTING', False)
    monkeypatch.setitem(world[0].config, 'MAIL_SUPPRESS_SEND', False)
    monkeypatch.setitem(world[0].config, 'MAIL_SERVER', '')
    made = admin('POST', '', {'email': 'b' + email, 'name': 'Mail Fails'}, 201)
    assert made['email_sent'] is False
    done = admin('POST', f"/{made['id']}/decision", {'action': 'verify', 'waive': 'Checked by phone'})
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


def test_admin_finds_every_tournament(world, admin, host, monkeypatch):
    tag = uuid.uuid4().hex[:8]
    mine = host.make(title=f'Host {tag}', prize_breakdown=[{'rank': 1, 'amount': 100}])
    draft = host.make(title=f'Draft {tag}', status='draft')
    host.enter(mine, 2)
    desk = cafe.Api(world[0])
    counter, late = (cafe.make(desk, title=f'{name} {tag}') for name in ('Cafe', 'Old'))
    host.sql("UPDATE events SET start_at=now()-interval '3 days', end_at=now()-interval '2 days' WHERE id=:e", e=late)

    def find(**q):
        return admin('GET', '/tournaments?' + urlencode({'page': 1, 'q': tag, **q}))
    everything = find()
    assert {t['id'] for t in everything['tournaments']} == {mine, counter, late} and everything['total'] == 3
    assert everything['counts'] == {'published': 2, 'ongoing': 0, 'completed': 1, 'canceled': 0}
    row = find(run_by='cafe', status='published')['tournaments'][0]
    assert (row['id'], row['vendor_id'], row['cafe_name'], row['organizer_id']) == (counter, 1, 'One Cafe', None)
    assert [t['id'] for t in find(run_by='host')['tournaments']] == [mine]
    assert [t['status'] for t in find(status='completed')['tournaments']] == ['completed']
    admin('GET', '/tournaments?page=1&status=nope', status=400)
    assert mine in {t['id'] for t in admin('GET', '/tournaments')} and counter not in {t['id'] for t in admin('GET', '/tournaments')}

    team = host.detail(mine)['registrations'][0]['team_id']
    host('POST', f'/tournaments/{mine}/winners', {'winners': [{'team_id': team, 'rank': 1}]})
    assert [t['id'] for t in find(prize='due')['tournaments']] == [mine] and find(prize='overdue')['total'] == 0
    full = admin('GET', f'/tournaments/{mine}')
    assert len(full['entries']) == 2 and full['winners'][0]['prize']['amount'] == 100 and full['winners'][0]['paid_at'] is None
    admin('GET', f'/tournaments/{draft}', status=404)

    from app.controllers import event_controller
    from app.services import tournament_notify
    told, refreshed = [], []
    monkeypatch.setattr(tournament_notify, 'canceled', lambda e: told.append(str(e.id)))
    monkeypatch.setattr(event_controller, 'tournaments_changed', lambda v, *a: refreshed.append(v))
    assert admin('POST', f'/tournaments/{counter}/visibility', {'visible': False})['visibility'] is False
    assert find(run_by='cafe', status='published')['tournaments'][0]['visibility'] is False
    admin('POST', f'/tournaments/{counter}/cancel', {}, status=400)
    for _ in range(2):
        admin('POST', f'/tournaments/{counter}/cancel', {'reason': 'Not a real event'})
    assert told == [counter] and refreshed == [1, 1]
    assert admin('GET', f'/tournaments/{counter}')['cancel_reason'] == 'Not a real event'
    admin('POST', f'/tournaments/{mine}/cancel', {'reason': 'Too late'}, status=409)
    oid = host('GET', '/me')['organizer']['id']
    admin('POST', f'/{oid}/tournaments/{counter}/visibility', {'visible': True}, status=404)


def test_admin_note_is_not_saved_with_a_refused_profile(world, admin, host):
    oid = host('GET', '/me')['organizer']['id']
    admin('PATCH', f'/{oid}', {'admin_note': 'half saved', 'name': 'x' * 5000}, status=400)
    assert admin('GET', f'/{oid}')['organizer']['admin_note'] != 'half saved'


class Razorpay:
    """Stands in for Razorpay: orders, payments and refunds in memory."""

    def __init__(self, monkeypatch):
        from app.services import razorpay_service as real
        self.orders, self.refunds, self.broken = {}, [], False
        monkeypatch.setattr(real, 'create_order', self.create)
        monkeypatch.setattr(real, 'verify_payment_signature', lambda order, payment, signature: signature == 'good')
        monkeypatch.setattr(real, 'get_payment_details', lambda pid: self.orders['order_' + pid[4:]][0])
        monkeypatch.setattr(real, 'get_order_payments', lambda oid: self.orders[oid])
        monkeypatch.setattr(real, 'refund_payment', self.refund)

    def create(self, amount, receipt, notes=None):
        oid = 'order_' + uuid.uuid4().hex[:12]
        self.orders[oid] = []
        return {'id': oid}

    def refund(self, payment_id, amount, receipt):
        if self.broken:
            raise RuntimeError('Insufficient balance')
        self.refunds.append(payment_id)
        return {'id': 'rfnd_1'}

    def done(self, order):
        self.orders[order['order_id']] = [{'id': 'pay_' + order['order_id'][6:], 'order_id': order['order_id'], 'currency': 'INR',
                                           'amount': order['amount'], 'status': 'captured'}]
        return {'order_id': order['order_id'], 'payment_id': 'pay_' + order['order_id'][6:], 'signature': 'good'}


@pytest.fixture
def razorpay(world, monkeypatch):
    world[0].config.setdefault('RAZORPAY_KEY_ID', 'rzp_test')
    return Razorpay(monkeypatch)


def public(host, method, path, body=None, status=200):
    r = host.client.open('/api/organizer/public' + path, method=method, json=body)
    assert r.status_code == status, (path, r.status_code, r.get_data(as_text=True))
    return r.get_json()


def test_documents_and_the_verification_fee(world, admin, razorpay):
    host = Host(*world)
    host('PATCH', '/profile', {**PROFILE, 'name': 'Paper ' + host.email[:6]})
    host.upload('pan', 'ABC', status=400)
    host.upload('id_proof', '123412341234', 'aadhaar', status=400)  # never the full number
    host.upload('id_proof', '1234', 'aadhaar', consent='', status=400)
    host.upload('id_proof', '1234', 'aadhaar', data=b'<html>', status=400)
    assert host.prove()['left'] == ['fee']
    assert host('POST', '/apply', {'accept_terms': True}, 400)['field'] == 'fee'
    raw = host.sql('SELECT content, number FROM organizer_documents WHERE organizer_id=:i', i=host.id).first()
    assert b'test' not in bytes(raw[0]) and '1234' not in raw[1]
    order = host('POST', '/verification/fee', status=201)
    assert order['amount'] == 99900 and host('POST', '/verification/fee', status=201)['order_id'] == order['order_id']
    host('POST', '/payments/confirm', {**razorpay.done(order), 'signature': 'bad'}, 400)
    host('POST', '/payments/confirm', razorpay.done(order))
    host('POST', '/payments/confirm', razorpay.done(order))  # twice counts once
    assert host('GET', '/verification')['left'] == [] and len(host('GET', '/billing')) == 1
    host('POST', '/verification/fee', status=409)
    host('POST', '/apply', {'accept_terms': True})
    host.upload('pan', 'ABCDE1234F', status=409)
    detail = admin('GET', f'/{host.id}')
    docs = {d['kind']: d for d in detail['verification']['documents']}
    assert 'number' not in docs['pan']
    path = f"/{host.id}/documents/{docs['id_proof']['id']}"
    import base64
    opened = admin('POST', path + '/open')
    assert base64.b64decode(opened['content']) == b'%PDF-1.4 test' and opened['number'] == '1234'
    admin('POST', path, {'accept': False}, 400)
    admin('POST', path, {'accept': True})
    assert admin('POST', path + '/open')['content'] is None  # no copy is kept once it was checked
    assert admin('GET', '/money')['payments'][0]['organizer_id'] == host.id


def test_a_closed_browser_and_a_second_payment(world, razorpay, admin):
    host = Host(*world)
    order = host('POST', '/verification/fee', status=201)
    razorpay.done(order)
    assert host('GET', '/verification')['fee_paid_at']  # Razorpay was asked, no confirm needed
    host.sql("INSERT INTO tournament_payments (organizer_id, purpose, amount, order_id) VALUES (:i, 'verification', 999, 'order_second')", i=host.id)
    razorpay.orders['order_second'] = [{**razorpay.orders[order['order_id']][0], 'id': 'pay_second', 'order_id': 'order_second'}]
    razorpay.broken = True
    host('POST', '/payments/confirm', {'order_id': 'order_second', 'payment_id': 'pay_second', 'signature': 'good'})
    row = next(p for p in admin('GET', '/money')['payments'] if p['payment_id'] == 'pay_second')
    assert row['status'] == 'refund_due' and 'Insufficient' in row['problem'] and admin('GET')['to_do']['refunds'] >= 1
    admin('POST', f"/refunds/{row['id']}", status=409)
    razorpay.broken = False
    admin('POST', f"/refunds/{row['id']}")
    assert razorpay.refunds == ['pay_second']


def test_platform_fee_before_publishing(host, razorpay):
    host.sql('UPDATE organizers SET fee_free=false WHERE id=:i', i=host.id)
    event = host.make(status='draft')
    path = f'/tournaments/{event}'
    assert host.detail(event)['platform'] == {'fee': 599, 'paid': 0, 'due': 599}
    assert host('PATCH', path, {'status': 'published'}, 402)['code'] == 'platform_fee'
    order = host('POST', path + '/platform-fee', status=201)
    host('POST', '/payments/confirm', razorpay.done(order))
    host('PATCH', path, {'status': 'published'})
    host('PATCH', path, {'title': 'Bigger Owl Cup'})
    assert host('PATCH', path, {'capacity_team': 128}, 402)['code'] == 'platform_fee'
    host('POST', path + '/platform-fee', status=409)
    small = host.make(capacity_team=16)  # free
    assert host('PATCH', f'/tournaments/{small}', {'capacity_team': 32}, 402)['code'] == 'platform_fee'


def test_college_verified_earlier_can_still_ask_for_approval(world, admin):
    host = Host(*world)
    host('PATCH', '/profile', {**PROFILE, 'kind': 'college', 'name': 'Early College ' + host.email[:4]})
    host.sql("UPDATE organizers SET status='verified', verified_at=now() WHERE id=:i", i=host.id)
    host.upload('pan', 'ABCDE1234F', status=409)
    dean = {'name': 'Dr Rao', 'role': 'Dean', 'email': f'dean-{host.id}@earlycollege.ac.in'}
    host('POST', '/verification/committee', dean)
    token = host.sql('SELECT committee_token FROM organizers WHERE id=:i', i=host.id).scalar()
    pay = {'name': 'Early College', 'upi': 'early@sbi'}
    public(host, 'POST', f'/approval/{token}', {'accept': True, 'terms': True, 'payment': pay})
    assert not host('GET', '/me')['organizer']['can_charge']
    admin('PUT', f'/{host.id}/payment-details', {'payment': pay})
    assert host('GET', '/me')['organizer']['can_charge']
    assert host('POST', '/verification/committee', dean, 409)['code'] == 'locked'


def test_college_takes_fees_on_its_own_account(world, admin, monkeypatch):
    host = Host(*world)
    host('PATCH', '/profile', {**PROFILE, 'kind': 'college', 'name': 'City College ' + host.email[:4]})
    host.sql('UPDATE organizers SET fee_free=true WHERE id=:i', i=host.id)
    host.prove()
    assert host.upload('committee_letter')['left'] == ['committee']
    person = {'name': 'Dr Rao', 'role': 'Dean', 'email': 'dean@gmail.com'}
    assert host('POST', '/verification/committee', person, 400)['code'] == 'not_official'
    dean = f'dean-{host.id}@citycollege.ac.in'
    host('POST', '/verification/committee', {**person, 'email': dean})
    host('POST', '/verification/committee', {**person, 'email': dean}, 429)
    assert any('Please confirm' in m for m in mails(world[0], dean))
    token = host.sql('SELECT committee_token FROM organizers WHERE id=:i', i=host.id).scalar()
    assert public(host, 'GET', f'/approval/{token}')['name'] == 'Dr Rao'
    public(host, 'GET', '/approval/None', status=404)
    pay = {'name': 'City College', 'upi': 'citycollege@sbi'}
    public(host, 'POST', f'/approval/{token}', {'accept': True, 'payment': pay}, 400)
    public(host, 'POST', f'/approval/{token}', {'accept': True, 'terms': True, 'payment': {**pay, 'upi': 'x'}}, 400)
    public(host, 'POST', f'/approval/{token}', {'accept': True, 'terms': True, 'payment': pay})
    host('POST', '/apply', {'accept_terms': True})
    detail = admin('GET', f'/{host.id}')
    assert detail['verification']['payment'] == {'details': pay, 'set_at': None, 'set_by': None}
    for doc in detail['verification']['documents']:
        admin('POST', f"/{host.id}/documents/{doc['id']}", {'accept': True})
    admin('POST', f'/{host.id}/decision', {'action': 'verify'})
    draft = host.make(status='draft', registration_fee=200)
    assert host('PATCH', f'/tournaments/{draft}', {'status': 'published'}, 409)['code'] == 'no_payment_details'
    admin('PUT', f'/{host.id}/payment-details', {'payment': pay, 'actor': 'Ravi'})
    host('PATCH', f'/tournaments/{draft}', {'status': 'published'})
    assert host('PATCH', f'/tournaments/{draft}', {'prize_breakdown': [{'rank': 1, 'amount': 10}]}, 400)['code'] == 'fee_with_prize_blocked'

    host('POST', f'/tournaments/{draft}/registrations', {'team_name': 'Alpha', 'contact_email': 'cap@team.test', 'players': ['Ana', 'Ben']}, 201)
    host('POST', f'/tournaments/{draft}/registrations', {'team_name': 'Beta'}, 201)
    alpha, beta = [str(r[0]) for r in host.sql(
        'SELECT r.entry_token FROM registrations r JOIN teams t ON t.id=r.team_id WHERE r.event_id=:e ORDER BY t.team_name', e=draft)]
    page = public(host, 'GET', f'/entry/{alpha}')
    assert page['pay_to'] == pay and page['fee'] == 200 and page['passes'] == []
    public(host, 'POST', f'/entry/{alpha}/paid', {'reference': 'abc'}, 400)
    assert public(host, 'POST', f'/entry/{alpha}/paid', {'reference': '4123 5678 9012'})['payment_reference'] == '412356789012'
    assert public(host, 'POST', f'/entry/{beta}/paid', {'reference': '412356789012'}, 409)['code'] == 'used'
    other = host.sql("SELECT entry_token FROM registrations WHERE event_id<>:e ORDER BY id LIMIT 1", e=draft).scalar()
    if other:  # the number is refused in another tournament too
        host.sql("UPDATE registrations SET payment_reference='999988887777' WHERE entry_token=:t", t=other)
        assert public(host, 'POST', f'/entry/{beta}/paid', {'reference': '999988887777'}, 409)['code'] == 'used'
    reg = next(r for r in host.detail(draft)['registrations'] if r['team_name'] == 'Alpha')
    assert reg['payment_reference'] == '412356789012' and reg['payment_status'] == 'pending'
    host('PATCH', f"/tournaments/{draft}/registrations/{reg['id']}/payment", {'payment_status': 'paid'})
    page = public(host, 'GET', f'/entry/{alpha}')
    assert page['pay_to'] is None and page['status'] == 'confirmed' and [p['name'] for p in page['passes']] == ['Ana', 'Ben']
    assert any('You are in' in m for m in mails(world[0], 'cap@team.test'))


def test_gate_passes_and_roles(world, host):
    event = host.make(venue_type='venue', venue='Main hall')
    other = host.make()
    host('POST', f'/tournaments/{event}/registrations', {'team_name': 'Alpha', 'players': ['Ana', 'Ben']}, 201)
    email = f'gate-{uuid.uuid4().hex[:6]}@host.test'
    host('POST', '/team', {'email': email, 'role': 'gate'}, 201)
    gate = Host(*world, email=email)
    for path in ('', '/billing'):
        gate('GET', path and path or f'/tournaments/{event}', status=403)
    board = gate('GET', f'/tournaments/{event}/gate')
    assert board['players'] == 2 and board['inside'] == 0
    code = board['teams'][0]['players'][0]['code']
    token = host.sql('SELECT token FROM tournament_passes WHERE token LIKE :c', c=code.lower() + '%').scalar()
    first = gate('POST', f'/tournaments/{event}/gate/scan', {'code': f'https://x.test/pass/{token}'})
    assert (first['result'], first['player']['name'], first['inside'], first['of']) == ('in', 'Ana', 1, 2)
    assert gate('POST', f'/tournaments/{event}/gate/scan', {'code': code})['result'] == 'used'
    assert gate('POST', f'/tournaments/{event}/gate/scan', {'code': 'hello'}, 404)['code'] == 'not_a_pass'
    assert gate('POST', f'/tournaments/{other}/gate/scan', {'code': token}, 404)['code'] == 'wrong_event'
    assert host.detail(event)['registrations'][0]['checked_in_at']
    gate('DELETE', f"/tournaments/{event}/gate/{first['player']['id']}")
    assert host.detail(event)['registrations'][0]['checked_in_at'] is None
    assert public(host, 'GET', f'/pass/{token}')['valid'] is True
    reg = host.detail(event)['registrations'][0]['id']
    host('PATCH', f'/tournaments/{event}/registrations/{reg}', {'status': 'canceled'})
    assert public(host, 'GET', f'/pass/{token}')['valid'] is False
    assert gate('POST', f'/tournaments/{event}/gate/scan', {'code': token}, 409)['code'] == 'entry_canceled'

    finance = f'money-{uuid.uuid4().hex[:6]}@host.test'
    host('POST', '/team', {'email': finance, 'role': 'finance'}, 201)
    finance = Host(*world, email=finance)
    finance('GET', '/billing')
    finance('PATCH', f'/tournaments/{event}', {'title': 'x'}, 403)
    finance('POST', f'/tournaments/{event}/gate/scan', {'code': token}, 403)


def test_dispute_complaint_and_prize(world, host, admin):
    event = host.make(prize_breakdown=[{'rank': 1, 'amount': 5000}])
    path = f'/tournaments/{event}'
    host.enter(event, 2)
    regs = {r['team_name']: r for r in host.detail(event)['registrations']}
    token = {n: str(host.sql('SELECT entry_token FROM registrations WHERE id=:i', i=r['id']).scalar()) for n, r in regs.items()}
    entry = f"/entry/{token['T1']}"
    public(host, 'POST', entry + '/disputes', {'topic': 'result', 'body': 'no'}, 400)
    page = public(host, 'POST', entry + '/disputes', {'topic': 'cheating', 'body': 'T2 used an aim bot', 'proof_url': 'youtu.be/x'}, 201)
    did = page['disputes'][0]['id']
    winners = {'winners': [{'team_id': regs['T1']['team_id'], 'rank': 1}]}
    assert host('POST', path + '/winners', winners, 409)['code'] == 'open_disputes'
    public(host, 'POST', f'{entry}/disputes/{did}/escalate', {'reason': 'too early'}, 409)
    host('POST', f'{path}/disputes/{did}', {'decision': 'We checked the recording. No cheat.'})
    host('POST', f'{path}/disputes/{did}', {'decision': 'Changed my mind'}, 409)
    public(host, 'POST', f"/entry/{token['T2']}/disputes/{did}/escalate", {'reason': 'not mine'}, 404)
    public(host, 'POST', f'{entry}/disputes/{did}/escalate', {'reason': 'They did not look'})
    assert admin('GET', '/disputes')[0]['appeal'] == 'They did not look'
    # Hash answers once; the team gets an email, and the team and the host both see the answer.
    host.sql("UPDATE registrations SET contact_email='t1@teams.test' WHERE id=:i", i=regs['T1']['id'])
    waiting = admin('GET')['to_do']['disputes']
    admin('POST', f'/disputes/{did}', {'decision': 'No'}, status=400)
    admin('POST', f'/disputes/{did}', {'decision': 'The host followed its rules.', 'actor': 'Asha'})
    admin('POST', f'/disputes/{did}', {'decision': 'A second answer'}, status=409)
    assert admin('GET')['to_do']['disputes'] == waiting - 1 and did not in {d['id'] for d in admin('GET', '/disputes')}
    done = admin('GET', '/disputes?status=closed')[0]
    assert (done['id'], done['final_decision'], done['closed_by']) == (did, 'The host followed its rules.', 'Asha')
    assert mails(world[0], 't1@teams.test') == ['Hash answered your complaint']
    assert public(host, 'GET', entry)['disputes'][0]['final_decision'] == 'The host followed its rules.'
    seen = next(d for d in host.detail(event)['disputes'] if d['id'] == did)
    assert (seen['status'], seen['final_decision']) == ('closed', 'The host followed its rules.')
    host('POST', path + '/winners', winners, 201)
    prize = public(host, 'GET', entry)['prize']
    assert prize['amount'] == 5000 and prize['send_to'] is None and public(host, 'GET', f"/entry/{token['T2']}")['prize'] is None
    public(host, 'PUT', entry + '/prize', {'received': True}, 409)
    public(host, 'PUT', entry + '/prize', {'name': 'Ana', 'upi': 'ana@okaxis'})
    assert host.detail(event)['winners'][0]['send_to'] == {'name': 'Ana', 'upi': 'ana@okaxis'}
    host.sql("UPDATE winners SET published_at = now() - interval '9 days' WHERE event_id=:e", e=event)
    public(host, 'POST', entry + '/disputes', {'topic': 'result', 'body': 'Count again'}, 409)
    public(host, 'POST', entry + '/disputes', {'topic': 'prize', 'body': 'Not paid yet'}, 201)
    assert host('POST', '/tournaments', {'title': 'Next', 'start_at': when(5), 'end_at': when(9), 'match_rules': 'x', 'capacity_team': 8,
                                         'status': 'published'}, 409)['code'] == 'prizes_overdue'
    host('PATCH', path + '/prizes/1', {'paid': True, 'reference': 'UTR1'})
    public(host, 'PUT', entry + '/prize', {'name': 'Eve', 'upi': 'eve@okaxis'}, 409)
    assert public(host, 'PUT', entry + '/prize', {'received': True})['prize']['confirmed_at']
    host.make()


def test_sponsors(world, host):
    event = host.make()
    path = f'/tournaments/{event}/sponsors'
    row = host('POST', path, {'name': 'Volt', 'email': 'ads@volt.test', 'amount': 20000, 'presenter': True,
                              'promises': [{'text': 'Logo on the stream'}, {'text': ' '}]}, 201)
    assert row['status'] == 'talking' and len(row['promises']) == 1 and host.detail(event)['event']['sponsors'] == []
    host('POST', f"{path}/{row['id']}/send")
    assert any('Sponsoring' in m for m in mails(world[0], 'ads@volt.test'))
    offer = '/sponsor/' + row['offer_url'].rsplit('/', 1)[1]
    assert public(host, 'GET', offer)['promises'] == ['Logo on the stream']
    assert public(host, 'POST', offer, {'accept': True})['status'] == 'agreed'
    public(host, 'POST', offer, {'accept': False}, 409)
    assert host.detail(event)['event']['sponsors'][0]['name'] == 'Volt'
    host('PATCH', f"{path}/{row['id']}", {'status': 'paid', 'promises': [{'text': 'Logo on the stream', 'done': True}]})
    host('POST', path, {'name': 'Zed', 'status': 'agreed', 'presenter': True}, 400)
    host('DELETE', f"{path}/{row['id']}")
    assert host.detail(event)['event']['sponsors'] == []


def test_settings_and_registered_esports(world, host, admin):
    assert host('GET', '/me')['rules']['platform_fees'][0]['teams'] == 16
    admin('PATCH', '/settings', {'platform_fees': [{'teams': 8, 'free': 0, 'paid': 1}]}, 400)
    saved = admin('PATCH', '/settings', {'verification_fee': 499, 'esports': [{'game': 'Chess', 'certificate': 'C-1', 'valid_until': '2099-01-01'}]})
    assert saved['verification_fee'] == 499 and saved['dispute_days'] == 3
    assert host('GET', '/me')['rules']['esports'] == ['chess']
    host('POST', '/tournaments', {'title': 'A', 'game': 'chess', 'start_at': when(1), 'end_at': when(3), 'registration_fee': 50,
                                  'prize_breakdown': [{'rank': 1, 'amount': 500}]}, 201)
    admin('PATCH', '/settings', {'verification_fee': 999, 'esports': []})


def test_migration_runs_twice_and_rolls_back(world):
    app, engine = world
    run_sql(engine, ORGANIZERS)
    host = Host(app, engine).verify()
    cafe_event = cafe.make(cafe.Api(app))
    host.make()
    with pytest.raises(Exception, match='ck_events_one_host'):
        host.sql('UPDATE events SET organizer_id=1 WHERE id=:i', i=cafe_event)
    run_sql(engine, PLATFORM)
    for _ in range(2):
        run_sql(engine, PLATFORM_ROLLBACK)
    for _ in range(2):
        run_sql(engine, ROLLBACK)
    assert host.sql('SELECT count(*) FROM events WHERE id=:i', i=cafe_event).scalar() == 1
    run_sql(engine, ORGANIZERS)
    run_sql(engine, PLATFORM)
    assert cafe.Api(app)('GET', f'/{cafe_event}')['title'] == 'Friday Cup'
