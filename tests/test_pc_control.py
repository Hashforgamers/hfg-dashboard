"""Admin PC control: now playing, remote desktop sessions (signaling, roles, takeover, expiry,
audit) and file transfers. Real PostgreSQL (CAFE_TEST_DATABASE_URL)."""
import importlib.util
from datetime import datetime, timedelta
from pathlib import Path
import sys

import pytest
from sqlalchemy import text

from test_cafe_wallet import env, auth, staff_token  # noqa: F401
from test_pc_remote import PC1, PC2, inventory, set_role

ROOT = Path(__file__).parents[1]
ALL = ['send_report', 'show_message', 'screen_watch', 'close_game', 'remote_control', 'receive_file']
OFFER = 'v=0\r\no=- 1 2 IN IP4 127.0.0.1\r\ns=-\r\n'


@pytest.fixture(autouse=True)
def postgres_only(env):
    if not env.pg:
        pytest.skip('needs CAFE_TEST_DATABASE_URL (PostgreSQL)')


def _load(monkeypatch, name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def api(env, monkeypatch):
    remote = _load(monkeypatch, 'app.services.pc_remote', 'app/services/pc_remote.py')
    monkeypatch.setattr(sys.modules['app.services'], 'pc_remote', remote, raising=False)
    catalog = _load(monkeypatch, 'app.services.launcher_catalog', 'app/services/launcher_catalog.py')
    monkeypatch.setattr(sys.modules['app.services'], 'launcher_catalog', catalog, raising=False)
    control = _load(monkeypatch, 'app.services.pc_control', 'app/services/pc_control.py')
    monkeypatch.setattr(sys.modules['app.services'], 'pc_control', control, raising=False)
    controller = _load(monkeypatch, 'app.controllers.pc_remote_controller', 'app/controllers/pc_remote_controller.py')
    env.app.register_blueprint(controller.bp_pc_remote)
    sent = []
    from app.services import websocket_service
    monkeypatch.setattr(websocket_service.socketio, 'emit', lambda event, data, **kw: sent.append((event, data, kw)))
    with env.app.app_context():
        raw = env.db.engine.raw_connection()
        try:
            for name in ('20261210_kiosk_pc_settings.sql', '20261212_pc_remote_management.sql',
                         '20261214_pc_remote_control.sql', '20270102_kiosk_game_plays.sql'):
                raw.cursor().execute((ROOT / 'sql' / name).read_text()); raw.commit()
        finally:
            raw.close()
    env.sent = sent
    env.remote = remote
    env.control = control
    return env


def events(e, name, room=None):
    return [d for ev, d, kw in e.sent if ev == name and (room is None or kw.get('room') == room)]


def test_now_playing_from_kiosk_reports_and_inventory_guess(api):
    e = api
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL))
        inv2 = dict(inventory(ALL, mac='AA:BB:CC:DD:EE:02'), running_programs=['explorer.exe', 'VALORANT-Win64-Shipping.exe'])
        client.post('/api/kiosk/inventory', headers=PC2, json=inv2)
        got = client.post('/api/kiosk/activity', headers=PC1, json={
            'state': 'playing', 'game': {'store': 'steam', 'id': '730', 'name': 'Counter-Strike 2', 'exe': 'cs2.exe'},
            'foreground': {'exe': 'cs2.exe', 'title': 'Counter-Strike 2'}})
        assert got.json == {'ok': True, 'stored': True}
        pushed = events(e, 'pc.activity.updated', 'vendor_1')
        assert pushed and pushed[-1]['now_playing']['game']['name'] == 'Counter-Strike 2'
        fleet = {i['console_id']: i for i in client.get('/api/cafe/1/pc-fleet', headers=owner).json['items']}
        assert fleet[1]['now_playing']['source'] == 'kiosk' and fleet[1]['now_playing']['since']
        assert fleet[2]['now_playing']['source'] == 'inventory' and fleet[2]['now_playing']['game']['name'] == 'VALORANT'
        started = fleet[1]['now_playing']['since']
        # Same game again keeps its start time; going idle clears the game.
        client.post('/api/kiosk/activity', headers=PC1, json={'state': 'playing', 'game': {'name': 'Counter-Strike 2', 'store': 'steam'}})
        assert client.get('/api/cafe/1/pc-fleet', headers=owner).json['items'][0]['now_playing']['since'] == started
        client.post('/api/kiosk/activity', headers=PC1, json={'state': 'idle', 'game': {'name': 'ignored'}})
        np = client.get('/api/cafe/1/pc-fleet', headers=owner).json['items'][0]['now_playing']
        assert np['state'] == 'idle' and np['game'] is None
        # Stale reports don't count as "now".
        e.db.session.execute(text("UPDATE kiosk_pc_activity SET updated_at = updated_at - interval '10 minutes'"))
        e.db.session.commit()
        assert client.get('/api/cafe/1/pc-fleet', headers=owner).json['items'][0]['now_playing'] is None
        assert client.post('/api/kiosk/activity', headers=PC1, json={'state': 'hacking'}).status_code == 400
        assert client.post('/api/kiosk/activity', json={'state': 'idle'}).status_code == 401


def test_games_played_are_remembered_after_they_close(api):
    e = api
    with e.app.app_context():
        client = e.app.test_client()

        def say(state, game=None):
            body = {'state': state, **({'game': {'name': game}} if game else {})}
            assert client.post('/api/kiosk/activity', headers=PC1, json=body).json['stored']

        def plays():
            return [(r.game_name, r.ended_at is None) for r in e.db.session.execute(text(
                'SELECT game_name, ended_at FROM kiosk_game_plays ORDER BY id'))]
        say('launching', 'GTA V'); assert plays() == []
        say('playing', 'GTA V'); say('playing', 'GTA V'); assert plays() == [('GTA V', True)]
        say('playing', 'Valorant'); assert plays() == [('GTA V', False), ('Valorant', True)]
        say('idle'); assert plays() == [('GTA V', False), ('Valorant', False)]
        # A PC that went silent did not keep playing: its next report is a new stretch.
        say('playing', 'Valorant')
        e.db.session.execute(text("UPDATE kiosk_game_plays SET last_seen_at = last_seen_at - interval '10 minutes'")); e.db.session.commit()
        say('playing', 'Valorant'); assert len(plays()) == 4
        # Without the table the live status still works.
        e.db.session.execute(text('DROP TABLE kiosk_game_plays')); e.db.session.commit()
        say('playing', 'Valorant')


def test_heartbeat_advertises_control_and_pending_requests(api):
    e = api
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL))
        beat = client.get('/api/kiosk/session', headers=PC1).json
        assert 'pc_control_v1' in beat['capabilities'] and beat['remote_sessions_pending'] == 0
        client.post('/api/cafe/1/pc-remote-sessions', headers=owner, json={'console_id': 1, 'mode': 'control'})
        assert client.get('/api/kiosk/session', headers=PC1).json['remote_sessions_pending'] == 1


def test_remote_control_session_signaling_and_audit(api):
    e = api
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL))
        client.post('/api/kiosk/inventory', headers=PC2, json=inventory(['send_report'], mac='AA:BB:CC:DD:EE:02'))
        made = client.post('/api/cafe/1/pc-remote-sessions', headers=owner, json={'console_id': 1, 'mode': 'control'})
        assert made.status_code == 201, made.json
        s = made.json
        assert s['status'] == 'requested' and s['ice_servers'] and s['requested_by'] == 'Sam'
        req = events(e, 'kiosk.remote_control.requested', 'kiosk_link_1')
        assert req and req[0]['session_id'] == s['session_id'] and req[0]['mode'] == 'control' and 'controlling' in req[0]['banner']
        # Old kiosk on PC 2 can't do it.
        old = client.post('/api/cafe/1/pc-remote-sessions', headers=owner, json={'console_id': 2, 'mode': 'control'})
        assert old.status_code == 409 and 'latest kiosk' in old.json['error']

        sid = s['session_id']
        assert client.get('/api/kiosk/remote-sessions', headers=PC1).json['items'][0]['session_id'] == sid
        assert client.get('/api/kiosk/remote-sessions', headers=PC2).json['items'] == []
        offer = client.post(f'/api/cafe/1/pc-remote-sessions/{sid}/signal', headers=owner, json={'type': 'offer', 'sdp': OFFER})
        assert offer.json['ok'] is True
        relayed = events(e, 'kiosk.remote_control.signal', 'kiosk_link_1')
        assert relayed[-1]['type'] == 'offer' and relayed[-1]['sdp'] == OFFER
        assert client.post(f'/api/cafe/1/pc-remote-sessions/{sid}/signal', headers=owner,
                           json={'type': 'offer', 'sdp': 'not sdp'}).status_code == 400
        # Another PC can't answer it.
        assert client.post(f'/api/kiosk/remote-sessions/{sid}/signal', headers=PC2, json={'type': 'answer', 'sdp': OFFER}).status_code == 404
        ans = client.post(f'/api/kiosk/remote-sessions/{sid}/signal', headers=PC1, json={'type': 'answer', 'sdp': OFFER})
        assert ans.json == {'ok': True, 'status': 'active'}
        back = events(e, 'pc.remote_control.signal', 'vendor_1')
        assert back[-1]['type'] == 'answer' and back[-1]['session_id'] == sid
        cand = {'candidate': 'candidate:1 1 udp 2122260223 192.168.1.21 50000 typ host', 'sdpMid': '0', 'sdpMLineIndex': 0}
        client.post(f'/api/kiosk/remote-sessions/{sid}/signal', headers=PC1, json={'type': 'candidate', 'candidate': cand})
        assert events(e, 'pc.remote_control.signal', 'vendor_1')[-1]['candidate'] == cand
        assert client.post(f'/api/cafe/1/pc-remote-sessions/{sid}/signal', headers=owner, json={'type': 'keepalive'}).json['status'] == 'active'
        fleet = client.get('/api/cafe/1/pc-fleet', headers=owner).json['items'][0]
        assert fleet['remote_sessions'][0]['status'] == 'active'

        ended = client.post(f'/api/cafe/1/pc-remote-sessions/{sid}/end', headers=owner, json={})
        assert ended.json['status'] == 'ended' and ended.json['ended_by'] == 'Sam'
        assert events(e, 'kiosk.remote_control.ended', 'kiosk_link_1')[-1]['session_id'] == sid
        late = client.post(f'/api/kiosk/remote-sessions/{sid}/signal', headers=PC1, json={'type': 'candidate', 'candidate': cand})
        assert late.json == {'ok': False, 'stop': True, 'status': 'ended'}
        audit = e.db.session.execute(text("SELECT details FROM cafe_activity_audit WHERE action='pc.remote_session_started'")).mappings().all()
        assert audit and audit[0]['details']['mode'] == 'control'
        history = client.get('/api/cafe/1/pc-remote-sessions?console_id=1', headers=owner).json['items']
        assert history[0]['session_id'] == sid and history[0]['end_reason'].startswith('Closed by')


def test_roles_busy_pc_takeover_refusal_and_expiry(api, monkeypatch):
    e = api
    with e.app.app_context():
        client = e.app.test_client()
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL))
        staff = auth(staff_token(e, 'staff'))
        denied = client.post('/api/cafe/1/pc-remote-sessions', headers=staff, json={'console_id': 1, 'mode': 'control'})
        assert denied.status_code == 403 and 'Team Access' in denied.json['error']
        view = client.post('/api/cafe/1/pc-remote-sessions', headers=staff, json={'console_id': 1, 'mode': 'view'})
        assert view.status_code == 201
        set_role(e, 'manager'); manager = auth(staff_token(e, 'manager'))
        monkeypatch.setattr(e.remote, '_busy', lambda vendor_id, console_id: True)
        busy = client.post('/api/cafe/1/pc-remote-sessions', headers=manager, json={'console_id': 1, 'mode': 'control'})
        assert busy.status_code == 409 and 'gamer is playing' in busy.json['error']
        first = client.post('/api/cafe/1/pc-remote-sessions', headers=manager, json={'console_id': 1, 'mode': 'control', 'force': True})
        assert first.status_code == 201 and first.json['forced'] is True
        # Someone else connecting needs takeover; the same person reconnecting just replaces it.
        e.db.session.execute(text("UPDATE pc_remote_sessions SET requested_by_id='other', requested_by='Asha' WHERE id=:id"),
                             {'id': first.json['session_id']}); e.db.session.commit()
        clash = client.post('/api/cafe/1/pc-remote-sessions', headers=manager, json={'console_id': 1, 'mode': 'control', 'force': True})
        assert clash.status_code == 409 and 'Asha is already connected' in clash.json['error']
        took = client.post('/api/cafe/1/pc-remote-sessions', headers=manager,
                           json={'console_id': 1, 'mode': 'control', 'force': True, 'takeover': True})
        assert took.status_code == 201
        assert any(d['session_id'] == first.json['session_id'] for d in events(e, 'kiosk.remote_control.ended', 'kiosk_link_1'))
        # Someone else's session can't be driven; the PC can refuse.
        e.db.session.execute(text("UPDATE pc_remote_sessions SET requested_by_id='other' WHERE id=:id"),
                             {'id': took.json['session_id']}); e.db.session.commit()
        assert client.post(f"/api/cafe/1/pc-remote-sessions/{took.json['session_id']}/signal", headers=manager,
                           json={'type': 'keepalive'}).status_code == 403
        refused = client.post(f"/api/kiosk/remote-sessions/{took.json['session_id']}/signal", headers=PC1,
                              json={'type': 'refused', 'message': 'Remote control is turned off on this PC'})
        assert refused.json['status'] == 'ended'
        row = e.db.session.execute(text('SELECT status, end_reason FROM pc_remote_sessions WHERE id=:id'),
                                   {'id': took.json['session_id']}).mappings().first()
        assert row['status'] == 'refused' and 'turned off' in row['end_reason']
        # Unanswered requests expire; silent active sessions end.
        e.db.session.execute(text("UPDATE pc_remote_sessions SET expires_at=now() - interval '1 hour', last_seen_at=now() - interval '1 hour'"))
        e.db.session.execute(text("UPDATE pc_remote_sessions SET status='active' WHERE id=:id"), {'id': view.json['session_id']})
        e.db.session.commit()
        listing = client.get('/api/cafe/1/pc-remote-sessions?active=1', headers=manager).json['items']
        assert listing == []
        statuses = {r['id'].__str__(): r['status'] for r in e.db.session.execute(text('SELECT id, status FROM pc_remote_sessions')).mappings()}
        assert statuses[view.json['session_id']] == 'ended'


def test_file_transfer_is_registered_checked_and_reported(api):
    e = api
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL))
        sid = client.post('/api/cafe/1/pc-remote-sessions', headers=owner, json={'console_id': 1, 'mode': 'files'}).json['session_id']
        early = client.post('/api/cafe/1/pc-file-transfers', headers=owner, json={'session_id': sid, 'name': 'a.zip', 'size_bytes': 10})
        assert early.status_code == 409  # not connected yet
        client.post(f'/api/kiosk/remote-sessions/{sid}/signal', headers=PC1, json={'type': 'answer', 'sdp': OFFER})
        for bad in ({'name': '..\\..\\Windows\\evil.dll', 'size_bytes': 1}, {'name': 'CON', 'size_bytes': 1},
                    {'name': 'ok.zip', 'size_bytes': -1}, {'name': 'ok.zip', 'size_bytes': 1, 'dest': 'C:\\Windows'},
                    {'name': 'ok.zip', 'size_bytes': 1, 'sha256': 'xyz'},
                    {'name': 'ok.zip', 'size_bytes': 1, 'subfolder': 'a/../b'}):
            assert client.post('/api/cafe/1/pc-file-transfers', headers=owner, json=dict(bad, session_id=sid)).status_code == 400, bad
        sha = 'a' * 64
        made = client.post('/api/cafe/1/pc-file-transfers', headers=owner, json={
            'session_id': sid, 'name': 'Valorant config.zip', 'size_bytes': 2048, 'sha256': sha, 'dest': 'desktop',
            'subfolder': 'Hash/Configs'})
        assert made.status_code == 201, made.json
        t = made.json
        assert t['status'] == 'pending' and t['subfolder'] == 'Hash\\Configs'
        tid = t['transfer_id']
        assert client.get(f'/api/kiosk/file-transfers/{tid}', headers=PC2).status_code == 404
        meta = client.get(f'/api/kiosk/file-transfers/{tid}', headers=PC1).json
        assert meta['sha256'] == sha and meta['session_active'] is True and meta['dest'] == 'desktop'
        client.post(f'/api/kiosk/file-transfers/{tid}/status', headers=PC1, json={'status': 'receiving', 'bytes_done': 1024})
        done = client.post(f'/api/kiosk/file-transfers/{tid}/status', headers=PC1, json={
            'status': 'saved', 'bytes_done': 2048, 'saved_path': r'C:\Users\Gamer\Desktop\Hash\Configs\Valorant config.zip'})
        assert done.json == {'ok': True, 'status': 'saved'}
        assert events(e, 'pc.file_transfer.updated', 'vendor_1')[-1]['transfer']['status'] == 'saved'
        listing = client.get(f'/api/cafe/1/pc-file-transfers?session_id={sid}', headers=owner).json['items']
        assert listing[0]['saved_path'].endswith('Valorant config.zip') and listing[0]['finished_at']
        # A pending transfer is cancelled when the session ends.
        t2 = client.post('/api/cafe/1/pc-file-transfers', headers=owner, json={'session_id': sid, 'name': 'b.txt', 'size_bytes': 3}).json
        client.post(f'/api/cafe/1/pc-remote-sessions/{sid}/end', headers=owner, json={})
        assert client.get(f"/api/kiosk/file-transfers/{t2['transfer_id']}", headers=PC1).json['status'] == 'cancelled'
        audit = e.db.session.execute(text("SELECT details FROM cafe_activity_audit WHERE action='pc.file_sent'")).mappings().all()
        assert len(audit) == 2
        set_role(e, 'staff')
        assert client.post('/api/cafe/1/pc-file-transfers', headers=auth(staff_token(e, 'staff')),
                           json={'session_id': sid, 'name': 'c.txt', 'size_bytes': 1}).status_code == 403


def test_install_from_other_launchers_and_close_game(api):
    e = api
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL + ['install_game']))
        riot = client.get('/api/cafe/1/pc-games/catalog?store=riot&q=val', headers=owner).json
        assert riot == {'items': [{'store': 'riot', 'game_id': 'valorant', 'name': 'VALORANT', 'image_url': None}],
                        'elsewhere': []}
        made = client.post('/api/cafe/1/pc-commands', headers=owner, json={
            'action': 'install_game', 'console_ids': [1], 'params': {'store': 'riot', 'game_id': 'valorant', 'name': 'VALORANT'}})
        assert made.status_code == 201 and made.json['commands'][0]['params']['store'] == 'riot'
        close = client.post('/api/cafe/1/pc-commands', headers=owner, json={'action': 'close_game', 'console_ids': [1]})
        assert close.status_code == 201


def test_before_the_migration_control_routes_are_503(env, monkeypatch):
    e = env
    remote = _load(monkeypatch, 'app.services.pc_remote', 'app/services/pc_remote.py')
    monkeypatch.setattr(sys.modules['app.services'], 'pc_remote', remote, raising=False)
    control = _load(monkeypatch, 'app.services.pc_control', 'app/services/pc_control.py')
    monkeypatch.setattr(sys.modules['app.services'], 'pc_control', control, raising=False)
    e.app.register_blueprint(_load(monkeypatch, 'app.controllers.pc_remote_controller',
                                   'app/controllers/pc_remote_controller.py').bp_pc_remote)
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        assert client.post('/api/cafe/1/pc-remote-sessions', headers=owner, json={'console_id': 1}).status_code == 503
        assert client.post('/api/kiosk/activity', headers=PC1, json={'state': 'idle'}).json == {'ok': True, 'stored': False}
        assert client.get('/api/kiosk/remote-sessions', headers=PC1).json == {'items': []}
        assert 'pc_control_v1' not in client.get('/api/kiosk/session', headers=PC1).json['capabilities']


def test_full_access_unlock_is_opt_in_and_off_for_staff_by_default(api):
    e = api
    with e.app.app_context():
        client = e.app.test_client()
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL + ['unlock_pc', 'lock_pc']))
        set_role(e, 'manager'); manager = auth(staff_token(e, 'manager'))
        plain = client.post('/api/cafe/1/pc-remote-sessions', headers=manager, json={'console_id': 1, 'mode': 'control'}).json
        assert plain['unlock_pc'] is False
        assert events(e, 'kiosk.remote_control.requested', 'kiosk_link_1')[-1]['unlock_pc'] is False
        full = client.post('/api/cafe/1/pc-remote-sessions', headers=manager,
                           json={'console_id': 1, 'mode': 'control', 'unlock_pc': True, 'keep_unlocked': True})
        assert full.status_code == 201 and full.json['unlock_pc'] and full.json['keep_unlocked']
        req = events(e, 'kiosk.remote_control.requested', 'kiosk_link_1')[-1]
        assert req['unlock_pc'] is True and req['keep_unlocked'] is True
        for bad in ({'mode': 'view', 'unlock_pc': True}, {'mode': 'control', 'keep_unlocked': True},
                    {'mode': 'control', 'unlock_pc': 'yes'}):
            assert client.post('/api/cafe/1/pc-remote-sessions', headers=manager, json=dict(bad, console_id=1)).status_code == 400
        set_role(e, 'staff')
        staff = auth(staff_token(e, 'staff'))
        assert client.post('/api/cafe/1/pc-commands', headers=staff, json={'action': 'unlock_pc', 'console_ids': [1]}).status_code == 403
        assert client.post('/api/cafe/1/pc-commands', headers=staff, json={'action': 'lock_pc', 'console_ids': [1]}).status_code == 201


def test_owner_can_give_and_take_pc_control_per_role(api):
    e = api
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL + ['unlock_pc']))
        staff = auth(staff_token(e, 'staff'))  # signed in before the owner changes anything
        start = lambda who, **kw: client.post('/api/cafe/1/pc-remote-sessions', headers=who, json=dict({'console_id': 1, 'mode': 'control'}, **kw))
        assert client.get('/api/cafe/1/pc-fleet', headers=staff).json['catalog']['can_control'] is False
        matrix = client.get('/api/vendor/1/access/role-permissions', headers=owner).json['matrix']
        matrix['staff'].append('pc.control')
        assert client.put('/api/vendor/1/access/role-permissions', headers=owner, json={'matrix': matrix}).status_code == 200
        assert client.get('/api/cafe/1/pc-fleet', headers=staff).json['catalog']['can_control'] is True
        opened = start(staff)
        assert opened.status_code == 201
        sid = opened.json['session_id']
        client.post(f'/api/kiosk/remote-sessions/{sid}/signal', headers=PC1, json={'type': 'answer', 'sdp': OFFER})
        assert client.post('/api/cafe/1/pc-file-transfers', headers=staff,
                           json={'session_id': sid, 'name': 'c.txt', 'size_bytes': 1}).status_code == 201
        # The whole Windows desktop has its own toggle.
        command = lambda: client.post('/api/cafe/1/pc-commands', headers=staff, json={'action': 'unlock_pc', 'console_ids': [1]})
        offered = lambda: next(a['allowed'] for a in client.get('/api/cafe/1/pc-fleet', headers=staff).json['catalog']['actions']
                               if a['key'] == 'unlock_pc')
        assert start(staff, unlock_pc=True).status_code == 403 and command().status_code == 403 and offered() is False
        matrix['staff'].append('pc.unlock')
        client.put('/api/vendor/1/access/role-permissions', headers=owner, json={'matrix': matrix})
        unlocked = start(staff, unlock_pc=True)
        assert unlocked.status_code == 201 and unlocked.json['unlock_pc'] is True
        assert events(e, 'kiosk.remote_control.requested', 'kiosk_link_1')[-1]['unlock_pc'] is True
        assert command().status_code == 201 and offered() is True
        # Other manager actions stay with managers.
        assert client.post('/api/cafe/1/pc-commands', headers=staff, json={'action': 'restart_pc', 'console_ids': [1]}).status_code == 403
        # Off for managers too when the owner says so.
        matrix['manager'].remove('pc.control')
        matrix['manager'].remove('pc.unlock')
        client.put('/api/vendor/1/access/role-permissions', headers=owner, json={'matrix': matrix})
        set_role(e, 'manager')
        manager = auth(staff_token(e, 'manager'))
        assert start(manager).status_code == 403
        assert client.post('/api/cafe/1/pc-commands', headers=manager, json={'action': 'unlock_pc', 'console_ids': [1]}).status_code == 403


def test_the_screen_wall_leaves_a_pc_alone_while_a_game_is_open(api):
    e = api
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL))
        jpeg = dict(PC1, **{'Content-Type': 'image/jpeg'})

        def watch(status=201, **params):
            got = client.post('/api/cafe/1/pc-commands', headers=owner, json={
                'action': 'screen_watch', 'console_ids': [1], 'params': {'seconds': 60, **params}})
            assert got.status_code == status

        def upload():
            return client.post('/api/kiosk/screen', headers=jpeg, data=b'\xff\xd8\xff\xe0' + b'0' * 2000).status_code

        def state(value):
            assert client.post('/api/kiosk/activity', headers=PC1, json={'state': value, 'game': {'name': 'CS2'}}).json['stored']

        watch(interval=5, max_width=480)
        state('session')
        assert upload() == 200
        for value in ('launching', 'playing'):
            state(value)
            assert upload() == 409  # the kiosk stops capturing on this answer
            watch(status=409, interval=5, max_width=480)  # and a wall left open can't start it again
        # Staff opened this PC: that is on purpose and still works.
        watch(interval=5, max_width=1280)
        assert upload() == 200
        e.db.session.execute(text("DELETE FROM pc_remote_commands WHERE params->>'max_width' = '1280'")); e.db.session.commit()
        assert upload() == 409
        # The game closed, or its last report is too old to trust: the wall works again.
        e.db.session.execute(text("UPDATE kiosk_pc_activity SET updated_at = updated_at - interval '10 minutes'")); e.db.session.commit()
        assert upload() == 200
        state('playing')
        assert upload() == 409
        state('session')
        assert upload() == 200


def test_the_screen_wall_leaves_a_handed_over_pc_alone(api):
    """Games started from the Windows desktop are not reported, so the hand-over itself counts."""
    e = api
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL))
        jpeg = dict(PC1, **{'Content-Type': 'image/jpeg'})

        def watch(width):
            return client.post('/api/cafe/1/pc-commands', headers=owner, json={
                'action': 'screen_watch', 'console_ids': [1], 'params': {'seconds': 60, 'interval': 5, 'max_width': width}}).status_code

        def upload():
            return client.post('/api/kiosk/screen', headers=jpeg, data=b'\xff\xd8\xff\xe0' + b'0' * 2000).status_code

        def shown():
            return {i['console_id']: i['whole_pc'] for i in client.get('/api/cafe/1/pc-fleet', headers=owner).json['items']}[1]

        assert watch(480) == 201 and upload() == 200 and shown() is False  # also before the migration ran
        raw = e.db.engine.raw_connection()
        try:
            raw.cursor().execute((ROOT / 'sql/20261225_pc_whole_sessions.sql').read_text()); raw.commit()
        finally:
            raw.close()
        e.db.session.execute(text("""INSERT INTO pc_whole_sessions (id, vendor_id, console_id, state, created_at)
            VALUES ('11111111-1111-1111-1111-111111111111', 1, 1, 'open', now())""")); e.db.session.commit()
        assert shown() is True and upload() == 409 and watch(480) == 409
        assert watch(1280) == 201 and upload() == 200  # staff opened this PC on purpose
        e.db.session.execute(text("DELETE FROM pc_remote_commands WHERE action='screen_watch'"))
        e.db.session.execute(text("UPDATE pc_whole_sessions SET state='done'")); e.db.session.commit()
        assert shown() is False and watch(480) == 201 and upload() == 200
