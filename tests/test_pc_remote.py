"""PC remote management: allow-listed actions, roles, session protection, audit trail,
kiosk pull/status, inventory and the screen wall. Real PostgreSQL (CAFE_TEST_DATABASE_URL)."""
import importlib.util
from pathlib import Path
import sys

import pytest
from sqlalchemy import text

from test_cafe_wallet import env, auth, staff_token  # noqa: F401

ROOT = Path(__file__).parents[1]
PC1 = {'Authorization': 'Bearer agent-secret'}
PC2 = {'Authorization': 'Bearer agent-other'}
JPEG = b'\xff\xd8\xff\xe0' + b'0' * 2000


@pytest.fixture(autouse=True)
def postgres_only(env):
    if not env.pg:
        pytest.skip('needs CAFE_TEST_DATABASE_URL (PostgreSQL)')


@pytest.fixture
def api(env, monkeypatch):
    def load(name, path):
        spec = importlib.util.spec_from_file_location(name, ROOT / path)
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        return module
    service = load('app.services.pc_remote', 'app/services/pc_remote.py')
    monkeypatch.setattr(sys.modules['app.services'], 'pc_remote', service, raising=False)
    controller = load('app.controllers.pc_remote_controller', 'app/controllers/pc_remote_controller.py')
    env.app.register_blueprint(controller.bp_pc_remote)
    sent = []
    from app.services import websocket_service
    monkeypatch.setattr(websocket_service.socketio, 'emit', lambda event, data, **kw: sent.append((event, data, kw)))
    with env.app.app_context():
        raw = env.db.engine.raw_connection()
        try:
            for name in ('20261210_kiosk_pc_settings.sql', '20261212_pc_remote_management.sql'):
                raw.cursor().execute((ROOT / 'sql' / name).read_text()); raw.commit()
        finally:
            raw.close()
    env.sent = sent
    env.service = service
    return env


def inventory(actions, games=None, mac='AA:BB:CC:DD:EE:01'):
    return {'app_version': '1.4.0+40', 'capabilities': {'pc_commands': 1, 'actions': actions},
            'games': games or [], 'disks': [{'drive': 'C:', 'free_bytes': 50 * 2**30, 'total_bytes': 500 * 2**30}],
            'hardware': {'cpu': 'Ryzen 5 5600', 'gpu': 'RTX 3060', 'ram_gb': 16},
            'network': {'lan_ip': '192.168.1.21', 'mac': mac}}


ALL = ['send_report', 'show_message', 'restart_pc', 'update_game', 'install_game', 'cleanup_disk',
       'screen_watch', 'screenshot', 'wake_pc', 'rescan_games', 'check_game_updates', 'copy_game_lan']


def set_role(e, role):
    e.db.session.execute(text('UPDATE vendor_staff SET role=:r WHERE id=1'), {'r': role}); e.db.session.commit()


def test_before_the_migration_cafe_api_is_503_and_kiosk_reports_are_not_stored(env, monkeypatch):
    e = env
    def load(name, path):
        spec = importlib.util.spec_from_file_location(name, ROOT / path)
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module); spec.loader.exec_module(module); return module
    load('app.services.pc_remote', 'app/services/pc_remote.py')
    e.app.register_blueprint(load('app.controllers.pc_remote_controller', 'app/controllers/pc_remote_controller.py').bp_pc_remote)
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        assert client.get('/api/cafe/1/pc-fleet', headers=owner).status_code == 503
        got = client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL))
        assert got.status_code == 200 and got.json['stored'] is False
        assert client.get('/api/kiosk/commands', headers=PC1).json['items'] == []
        assert client.get('/api/kiosk/commands').status_code == 401


def test_action_flow_with_audit_and_kiosk_status(api):
    e = api
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        assert client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL)).json['stored'] is True
        fleet = client.get('/api/cafe/1/pc-fleet', headers=owner).json
        pc1 = next(i for i in fleet['items'] if i['console_id'] == 1)
        pc2 = next(i for i in fleet['items'] if i['console_id'] == 2)
        assert pc1['online'] and pc1['summary']['hardware']['gpu'] == 'RTX 3060' and not pc1['kiosk_update_needed']
        assert pc2['kiosk_update_needed'] and pc2['supports'] == ['send_report', 'rescan_games', 'close_launchers', 'clear_game_cache']

        made = client.post('/api/cafe/1/pc-commands', headers=owner, json={
            'action': 'show_message', 'console_ids': 'all', 'params': {'text': '  Closing in   10 minutes ', 'seconds': 20}})
        assert made.status_code == 201, made.json
        assert [c['console_id'] for c in made.json['commands']] == [1]
        assert made.json['skipped'][0]['console_id'] == 2 and 'latest kiosk' in made.json['skipped'][0]['reason']
        command = made.json['commands'][0]
        assert command['params'] == {'text': 'Closing in 10 minutes', 'seconds': 20} and command['requested_by'] == 'Sam'
        pushed = [d for ev, d, kw in e.sent if ev == 'kiosk.command.requested' and kw.get('room') == 'kiosk_link_1']
        assert pushed and pushed[0]['action'] == 'show_message' and pushed[0]['command_id'] == command['command_id']

        # Pull fallback marks it sent; heartbeat counts what is still unsent.
        assert client.get('/api/kiosk/session', headers=PC1).json.get('pc_commands_pending', 1) == 1
        pulled = client.get('/api/kiosk/commands', headers=PC1).json['items']
        assert [p['command_id'] for p in pulled] == [command['command_id']] and pulled[0]['status'] == 'sent'
        # Another PC cannot see or answer it.
        assert client.get('/api/kiosk/commands', headers=PC2).json['items'] == []
        assert client.post(f"/api/kiosk/commands/{command['command_id']}/status", headers=PC2,
                           json={'status': 'succeeded'}).status_code == 404
        assert client.post(f"/api/kiosk/commands/{command['command_id']}/status", headers=PC1,
                           json={'status': 'running', 'progress': 40}).json['ok'] is True
        done = client.post(f"/api/kiosk/commands/{command['command_id']}/status", headers=PC1,
                           json={'status': 'succeeded', 'message': 'Shown', 'result': {'shown_seconds': 20}})
        assert done.json == {'ok': True, 'status': 'succeeded'}
        assert client.post(f"/api/kiosk/commands/{command['command_id']}/status", headers=PC1,
                           json={'status': 'succeeded'}).json['ok'] is True  # repeat is fine
        log = client.get('/api/cafe/1/pc-commands', headers=owner).json['items']
        assert log[0]['status'] == 'succeeded' and log[0]['progress'] == 100 and log[0]['result'] == {'shown_seconds': 20}
        audit = e.db.session.execute(text("SELECT action, details FROM cafe_activity_audit WHERE action='pc.command_requested'")).mappings().all()
        assert audit and audit[0]['details']['action'] == 'show_message'

        # Nothing outside the allow-list, no shell.
        for bad in ({'action': 'run_shell', 'console_ids': [1], 'params': {'cmd': 'format c:'}},
                    {'action': 'kill_process', 'console_ids': [1], 'params': {'process': 'x & del /q *'}},
                    {'action': 'install_game', 'console_ids': [1], 'params': {'store': 'steam', 'game_id': '730;rm', 'name': 'CS2'}},
                    {'action': 'show_message', 'console_ids': [99], 'params': {'text': 'hi'}}):
            assert client.post('/api/cafe/1/pc-commands', headers=owner, json=bad).status_code in (400, 404)


def test_roles_and_running_sessions_are_protected(api, monkeypatch):
    e = api
    with e.app.app_context():
        client = e.app.test_client()
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL))
        staff = auth(staff_token(e, 'staff'))
        restart = {'action': 'restart_pc', 'console_ids': [1]}
        denied = client.post('/api/cafe/1/pc-commands', headers=staff, json=restart)
        assert denied.status_code == 403 and 'manager' in denied.json['error']
        catalog = client.get('/api/cafe/1/pc-actions', headers=staff).json
        assert {a['key']: a['allowed'] for a in catalog['actions']}['restart_pc'] is False
        set_role(e, 'manager')
        manager = auth(staff_token(e, 'manager'))
        monkeypatch.setattr(e.service, '_busy', lambda vendor_id, console_id: True)
        busy = client.post('/api/cafe/1/pc-commands', headers=manager, json=restart)
        assert busy.status_code == 409 and 'gamer is playing' in busy.json['error']
        forced = client.post('/api/cafe/1/pc-commands', headers=manager, json=dict(restart, force=True))
        assert forced.status_code == 201 and forced.json['commands'][0]['forced'] is True
        # "When idle" actions are accepted during a session; the PC waits.
        upd = client.post('/api/cafe/1/pc-commands', headers=manager, json={
            'action': 'update_game', 'console_ids': [1], 'params': {'store': 'steam', 'game_id': '730'}})
        assert upd.status_code == 201 and upd.json['commands'][0]['params']['when'] == 'idle'
        assert client.post('/api/cafe/1/pc-commands', headers=manager, json={
            'action': 'uninstall_game', 'console_ids': [1], 'params': {'store': 'steam', 'game_id': '730'}}).status_code == 403
        set_role(e, 'staff')
        assert client.post('/api/cafe/1/pc-commands', headers=staff, json={
            'action': 'send_report', 'console_ids': [1], 'force': True}).status_code == 403


def test_cancel_tells_the_pc_and_late_status_is_refused(api):
    e = api
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL))
        made = client.post('/api/cafe/1/pc-commands', headers=owner, json={
            'action': 'cleanup_disk', 'console_ids': [1], 'params': {'targets': ['temp_files', 'recycle_bin']}}).json
        cid = made['commands'][0]['command_id']
        assert client.post(f'/api/cafe/1/pc-commands/{cid}/cancel', headers=owner).json['status'] == 'cancelled'
        assert any(ev == 'kiosk.command.cancelled' and d['command_id'] == cid for ev, d, kw in e.sent)
        late = client.post(f'/api/kiosk/commands/{cid}/status', headers=PC1, json={'status': 'running'}).json
        assert late == {'ok': False, 'status': 'cancelled', 'stop': True}
        assert client.post(f'/api/cafe/1/pc-commands/{cid}/cancel', headers=owner).status_code == 409


def test_old_kiosk_gets_troubleshoot_event_and_its_report_closes_the_command(api):
    e = api
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        made = client.post('/api/cafe/1/pc-commands', headers=owner, json={'action': 'rescan_games', 'console_ids': [2]})
        assert made.status_code == 201
        cid = made.json['commands'][0]['command_id']
        legacy = [d for ev, d, kw in e.sent if ev == 'kiosk.troubleshoot.requested' and kw.get('room') == 'kiosk_link_2']
        assert legacy and legacy[0]['request_id'] == cid and legacy[0]['action'] == 'rescan_games'
        assert client.post('/api/kiosk/diagnostics', headers=PC2, json={'request_id': cid, 'kiosk_state': 'idle'}).json['stored']
        log = client.get('/api/cafe/1/pc-commands', headers=owner).json['items']
        assert log[0]['command_id'] == cid and log[0]['status'] == 'succeeded'


def test_games_inventory_grouped_with_updates(api):
    e = api
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        cs2 = {'store': 'steam', 'id': '730', 'name': 'Counter-Strike 2', 'version': '14050', 'update_available': False,
               'image_url': 'https://cdn.example/cs2.jpg'}
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL, [cs2, {
            'store': 'epic', 'id': 'Fortnite', 'name': 'Fortnite', 'update_state': 'update_available', 'version': '33.10'}]))
        client.post('/api/kiosk/inventory', headers=PC2, json=inventory(ALL, [dict(cs2, version='14049', update_available=True)],
                                                                         mac='AA:BB:CC:DD:EE:02'))
        listing = client.get('/api/cafe/1/pc-games', headers=owner).json
        assert listing['pcs_reporting'] == 2
        game = next(g for g in listing['items'] if g['game_id'] == '730')
        assert game['installed_count'] == 2 and game['update_count'] == 1 and game['mixed_versions'] is True
        fortnite = next(g for g in listing['items'] if g['game_id'] == 'Fortnite')
        assert [m['console_id'] for m in fortnite['missing_on']] == [2]
        # Copy over LAN from PC 1 to PC 2, then it shows as a job on the game.
        copy = client.post('/api/cafe/1/pc-commands', headers=owner, json={
            'action': 'copy_game_lan', 'console_ids': [2],
            'params': {'store': 'epic', 'game_id': 'Fortnite', 'name': 'Fortnite', 'source_console_id': 1}})
        assert copy.status_code == 201 and copy.json['commands'][0]['params']['source_console_name']
        assert 'lan_token' not in copy.json['commands'][0]['params']  # never shown on the dashboard
        target = [d for ev, d, kw in e.sent if ev == 'kiosk.command.requested' and kw.get('room') == 'kiosk_link_2'][-1]
        share = [d for ev, d, kw in e.sent if ev == 'kiosk.lan_share.requested' and kw.get('room') == 'kiosk_link_1'][-1]
        assert target['params']['source_lan_ip'] == '192.168.1.21' and target['params']['source_port'] == 47810
        assert target['params']['lan_token'] == share['lan_token'] and len(share['lan_token']) == 64
        assert share['target_console_id'] == 2 and share['target_lan_ip'] == '192.168.1.21' and share['game_id'] == 'Fortnite'
        assert client.get('/api/kiosk/lan-shares', headers=PC1).json['items'][0]['lan_token'] == share['lan_token']
        assert client.get('/api/kiosk/lan-shares', headers=PC2).json['items'] == []
        assert client.get('/api/kiosk/commands', headers=PC2).json['items'][0]['params']['lan_token'] == share['lan_token']
        log = client.get('/api/cafe/1/pc-commands', headers=owner).json['items']
        assert all('lan_token' not in c['params'] for c in log)
        assert client.post('/api/cafe/1/pc-commands', headers=owner, json={
            'action': 'copy_game_lan', 'console_ids': [1],
            'params': {'store': 'epic', 'game_id': 'Fortnite', 'name': 'Fortnite', 'source_console_id': 1}}).status_code == 400
        fortnite = next(g for g in client.get('/api/cafe/1/pc-games', headers=owner).json['items'] if g['game_id'] == 'Fortnite')
        assert fortnite['jobs'][0]['action'] == 'copy_game_lan'


def test_wake_on_lan_goes_through_another_online_pc(api):
    e = api
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL))
        client.post('/api/kiosk/inventory', headers=PC2, json=inventory(ALL, mac='aa-bb-cc-dd-ee-02'))
        e.db.session.execute(text("UPDATE kiosk_pc_presence SET last_seen_at = last_seen_at - interval '1 hour' WHERE link_id=2"))
        e.db.session.commit()
        woke = client.post('/api/cafe/1/pc-commands', headers=owner, json={'action': 'wake_pc', 'console_ids': [2]})
        assert woke.status_code == 201
        command = woke.json['commands'][0]
        assert command['console_id'] == 2 and command['params']['mac'] == 'AA:BB:CC:DD:EE:02'
        relayed = [d for ev, d, kw in e.sent if ev == 'kiosk.command.requested' and kw.get('room') == 'kiosk_link_1']
        assert relayed and relayed[-1]['action'] == 'wake_pc' and relayed[-1]['params']['target_console_id'] == 2
        # The relay PC sees it in its own pull and can answer it.
        assert client.get('/api/kiosk/commands', headers=PC1).json['items'][0]['command_id'] == command['command_id']
        assert client.post(f"/api/kiosk/commands/{command['command_id']}/status", headers=PC1,
                           json={'status': 'succeeded'}).json['ok'] is True


def test_screen_is_only_accepted_while_someone_watches(api):
    e = api
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL))
        assert client.post('/api/kiosk/screen', headers=dict(PC1, **{'Content-Type': 'image/jpeg'}), data=JPEG).status_code == 409
        watch = client.post('/api/cafe/1/pc-commands', headers=owner, json={
            'action': 'screen_watch', 'console_ids': [1], 'params': {'seconds': 60, 'interval': 3}})
        assert watch.status_code == 201
        assert client.post('/api/kiosk/screen', headers=dict(PC1, **{'Content-Type': 'image/jpeg'}), data=b'GIF89a').status_code == 400
        up = client.post('/api/kiosk/screen', headers=dict(PC1, **{'Content-Type': 'image/jpeg', 'X-Image-Width': '640'}), data=JPEG)
        assert up.status_code == 200 and up.json['stored'] is True
        assert any(ev == 'pc.screen.updated' for ev, d, kw in e.sent)
        listing = client.get('/api/cafe/1/pc-screens', headers=owner).json['items']
        assert listing[0]['console_id'] == 1 and listing[0]['width'] == 640
        image = client.get('/api/cafe/1/pc-screens/1/image', headers=owner)
        assert image.status_code == 200 and image.data == JPEG and image.mimetype == 'image/jpeg'
        # Screen watches stay out of the activity log by default.
        assert client.get('/api/cafe/1/pc-commands', headers=owner).json['items'] == []
        assert client.get('/api/cafe/1/pc-screens/1/image').status_code == 401


def test_migration_is_repeatable(api):
    e = api
    with e.app.app_context():
        raw = e.db.engine.raw_connection()
        try:
            raw.cursor().execute((ROOT / 'sql' / '20261212_pc_remote_management.sql').read_text()); raw.commit()
        finally:
            raw.close()


def test_rename_station_and_windows_name(api):
    e = api
    with e.app.app_context():
        e.db.session.execute(text('ALTER TABLE consoles ADD COLUMN IF NOT EXISTS model_number varchar(50)'))
        e.db.session.commit()
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL + ['rename_pc']))
        got = client.put('/api/cafe/1/pc-fleet/1/name', headers=owner, json={'name': '  PC   08 VIP ', 'windows_name': True})
        assert got.status_code == 200, got.json
        assert got.json['console_name'] == 'PC 08 VIP' and got.json['previous_name'] == 'PC 1'
        assert got.json['windows']['commands'][0]['params'] == {'name': 'PC-08-VIP', 'when': 'idle'}
        renamed = [d for ev, d, kw in e.sent if ev == 'kiosk.station.renamed' and kw.get('room') == 'kiosk_link_1']
        assert renamed and renamed[0]['console_name'] == 'PC 08 VIP'
        # Edit Console sends the same notice.
        e.sent.clear()
        e.service.announce_rename(1, 1, 'PC 10')
        assert [(ev, d['console_name'], kw.get('room')) for ev, d, kw in e.sent] == [
            ('kiosk.station.renamed', 'PC 10', 'kiosk_link_1'), ('pc.inventory.updated', 'PC 10', 'vendor_1')]
        fleet = client.get('/api/cafe/1/pc-fleet', headers=owner).json
        assert next(i for i in fleet['items'] if i['console_id'] == 1)['console_name'] == 'PC 08 VIP'
        assert client.get('/api/kiosk/session', headers=PC1).json.get('console_name', 'PC 08 VIP') == 'PC 08 VIP'
        staff = auth(staff_token(e, 'staff'))
        assert client.put('/api/cafe/1/pc-fleet/1/name', headers=staff, json={'name': 'X', 'windows_name': True}).status_code == 403
        assert client.put('/api/cafe/1/pc-fleet/1/name', headers=staff, json={'name': 'Front row 1'}).status_code == 200
        assert client.put('/api/cafe/1/pc-fleet/1/name', headers=owner, json={'name': ' '}).status_code == 400
        assert client.put('/api/cafe/1/pc-fleet/9/name', headers=owner, json={'name': 'x'}).status_code == 404
        for bad in ('12345', 'a b', 'TOO-LONG-NAME-123'):
            assert client.post('/api/cafe/1/pc-commands', headers=owner, json={
                'action': 'rename_pc', 'console_ids': [1], 'params': {'name': bad}}).status_code == 400
        assert e.service.windows_name('08') == 'PC-08' and e.service.windows_name('Gaming PC #12 (VIP)') == 'Gaming-PC-12-VI'


def test_fleet_hides_stale_links_and_uses_the_live_link(api):
    e = api
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        # PC 1 reports through its link 1, then an extra active link 3 appears for it (never seen);
        # PC 2 gets a newer unseen link 4; link 5 points at a console that no longer exists.
        assert client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL)).json['stored'] is True
        e.db.session.execute(text("""INSERT INTO console_link_sessions (id, vendor_id, console_id, status, session_token)
            VALUES (3, 1, 1, 'active', 'agent-stale'), (4, 1, 2, 'active', 'agent-newer'),
                   (5, 1, 99, 'active', 'agent-ghost')"""))
        e.db.session.commit()
        assert e.service._links(1) == {1: 1, 2: 4, 99: 5}
        fleet = client.get('/api/cafe/1/pc-fleet', headers=owner).json['items']
        assert [pc['console_id'] for pc in fleet] == [1, 2]
        pc1 = fleet[0]
        assert pc1['online'] and pc1['summary']['hardware']['gpu'] == 'RTX 3060'
        # The live link wins once it is seen; nothing was closed or deleted.
        e.db.session.execute(text("""INSERT INTO kiosk_pc_presence (link_id, vendor_id, console_id, last_seen_at)
            VALUES (3, 1, 1, now() AT TIME ZONE 'utc' + interval '1 minute')"""))
        e.db.session.commit()
        assert e.service._links(1)[1] == 3
        assert e.db.session.execute(text(
            "SELECT count(*) FROM console_link_sessions WHERE status='active'")).scalar() == 5


def test_half_deleted_pc_is_a_leftover_not_a_pc(api):
    e = api
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        assert client.get('/api/cafe/1/pc-fleet', headers=owner).json['leftovers'] == []
        e.db.session.execute(text('DELETE FROM available_game_console WHERE console_id=2'))
        e.db.session.commit()
        got = client.get('/api/cafe/1/pc-fleet', headers=owner).json
        assert [pc['console_id'] for pc in got['items']] == [1]
        assert [(pc['console_id'], pc['linked']) for pc in got['leftovers']] == [(2, True)]


def test_an_idle_kiosk_polling_the_lock_screen_stays_online(api):
    # An idle PC at the lock screen never posts activity or a session heartbeat: it polls
    # /api/cafe/agent/session (5 s), /api/cafe/agent/qr and /api/kiosk/lan-shares (60 s).
    # Each of those must keep it Online, or the PC Kiosk page shows it Offline after 90 s.
    e = api
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        assert client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL)).json['stored'] is True

        def age_presence():
            e.db.session.execute(text("UPDATE kiosk_pc_presence SET last_seen_at = last_seen_at - interval '1 hour'"))
            e.db.session.commit()
            pc1 = client.get('/api/cafe/1/pc-fleet', headers=owner).json['items'][0]
            assert pc1['console_id'] == 1 and pc1['online'] is False

        for poll in (lambda: client.get('/api/cafe/agent/session', headers=PC1),
                     lambda: client.post('/api/cafe/agent/qr', headers=PC1),
                     lambda: client.get('/api/kiosk/lan-shares', headers=PC1),
                     lambda: client.get('/api/kiosk/commands', headers=PC1)):
            age_presence()
            assert poll().status_code == 200
            pc1 = client.get('/api/cafe/1/pc-fleet', headers=owner).json['items'][0]
            assert pc1['online'] is True
        # A rejected token proves nothing.
        age_presence()
        assert client.get('/api/cafe/agent/session', headers={'Authorization': 'Bearer nope'}).status_code == 401
        assert client.get('/api/cafe/1/pc-fleet', headers=owner).json['items'][0]['online'] is False


def test_dashboard_session_attaches_to_the_live_link_not_a_stale_one(api):
    e = api
    with e.app.app_context():
        from app.services.kiosk_unlock_redelivery import live_link
        assert live_link(1, 1).id == 1
        e.db.session.execute(text("""INSERT INTO console_link_sessions (id, vendor_id, console_id, status, session_token)
            VALUES (3, 1, 1, 'active', 'agent-stale'), (4, 1, 2, 'active', 'agent-newer')"""))
        e.db.session.commit()
        assert live_link(1, 1).id == 3  # nobody seen yet: the newest
        client = e.app.test_client()
        assert client.get('/api/kiosk/lan-shares', headers=PC1).status_code == 200  # the kiosk on link 1 polls
        assert live_link(1, 1).id == 1 and live_link(1, 2).id == 4 and live_link(1, 99) is None


def test_lan_heartbeat_tells_asleep_from_lost_server_link(api):
    e = api
    with e.app.app_context():
        raw = e.db.engine.raw_connection()
        try:
            raw.cursor().execute((ROOT / 'sql' / '20261215_kiosk_lan_presence.sql').read_text()); raw.commit()
        finally:
            raw.close()
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        # PC 1 heard PC 2 on the LAN 5 s ago; itself, a PC of another cafe and junk are ignored.
        got = client.post('/api/kiosk/lan-peers', headers=PC1, json={'peers': [
            {'console_id': 2, 'age_seconds': 5}, {'console_id': 1}, {'console_id': 999},
            {'console_id': '2'}, {'console_id': 2, 'age_seconds': 9999}, 'x']})
        assert got.status_code == 200 and got.json == {'ok': True, 'stored': True, 'accepted': 1}
        assert client.post('/api/kiosk/lan-peers', headers=PC1, json={'peers': 'nope'}).status_code == 400
        assert client.post('/api/kiosk/lan-peers', json={'peers': []}).status_code == 401
        fleet = {pc['console_id']: pc for pc in client.get('/api/cafe/1/pc-fleet', headers=owner).json['items']}
        assert fleet[1]['online'] is True  # reporting proves the reporter is on
        assert fleet[2]['online'] is False and fleet[2]['lan_online'] is True and fleet[2]['lan_seen_by'] == 1
        # An older report never moves the time back.
        client.post('/api/kiosk/lan-peers', headers=PC1, json={'peers': [{'console_id': 2, 'age_seconds': 100}]})
        e.db.session.execute(text("UPDATE kiosk_pc_lan_presence SET seen_at = seen_at - interval '10 minutes'"))
        e.db.session.commit()
        fleet = {pc['console_id']: pc for pc in client.get('/api/cafe/1/pc-fleet', headers=owner).json['items']}
        assert fleet[2]['lan_online'] is False and fleet[2]['lan_seen_at']


def test_fleet_shows_game_downloads_and_the_last_result(api):
    e = api
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL))
        made = client.post('/api/cafe/1/pc-commands', headers=owner, json={
            'action': 'install_game', 'console_ids': [1], 'params': {'store': 'steam', 'game_id': '730', 'name': 'Counter-Strike 2'}})
        assert made.status_code == 201, made.json
        cid = made.json['commands'][0]['command_id']
        pc = client.get('/api/cafe/1/pc-fleet', headers=owner).json['items'][0]
        assert pc['downloads'][0]['name'] == 'Counter-Strike 2' and pc['downloads'][0]['state'] == 'waiting'
        assert pc['last_download'] is None
        assert client.post(f'/api/kiosk/commands/{cid}/status', headers=PC1,
                           json={'status': 'running', 'progress': 42, 'message': 'Downloading 42%'}).status_code == 200
        d = client.get('/api/cafe/1/pc-fleet', headers=owner).json['items'][0]['downloads'][0]
        assert d['state'] == 'downloading' and d['progress'] == 42 and d['store'] == 'steam' and d['message'] == 'Downloading 42%'
        assert client.post(f'/api/kiosk/commands/{cid}/status', headers=PC1, json={
            'status': 'failed', 'message': "The Steam account on this PC doesn't own Counter-Strike 2"}).status_code == 200
        pc = client.get('/api/cafe/1/pc-fleet', headers=owner).json['items'][0]
        assert pc['downloads'] == []
        assert pc['last_download']['state'] == 'failed' and 'own' in pc['last_download']['message']


def test_idle_actions_always_tell_the_kiosk_to_wait(api):
    e = api
    idle = {
        'update_kiosk_app': {}, 'rename_pc': {'name': 'PC-01'}, 'cleanup_disk': {}, 'windows_update': {'mode': 'install'},
        'verify_game': {'store': 'steam', 'game_id': '730'}, 'uninstall_game': {'store': 'steam', 'game_id': '730'},
    }
    with e.app.test_client() as client:
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL + list(idle)))
        set_role(e, 'owner')
        owner = auth(staff_token(e, 'owner'))
        for action, params in idle.items():
            made = client.post('/api/cafe/1/pc-commands', headers=owner, json={
                'action': action, 'console_ids': [1], 'params': params})
            assert made.status_code == 201, made.json
            assert made.json['commands'][0]['params']['when'] == 'idle', action
        sent = client.get('/api/kiosk/commands', headers=PC1).json['items']
        assert {c['action'] for c in sent} == set(idle) and all(c['params']['when'] == 'idle' for c in sent)


def test_helper_state_uses_the_newest_real_sign(api):
    e = api
    down = "The Hash helper service isn't running. Reinstall the kiosk app."
    with e.app.app_context():
        client = e.app.test_client()
        set_role(e, 'owner')
        owner = auth(staff_token(e, 'owner'))
        actions = ALL + ['sync_time', 'update_kiosk_app']

        def report(**extra):
            assert client.post('/api/kiosk/inventory', headers=PC1, json=dict(inventory(actions), **extra)).status_code == 200

        def finish(action, status, message):
            made = client.post('/api/cafe/1/pc-commands', headers=owner, json={'action': action, 'console_ids': [1]})
            assert made.status_code == 201 and made.json['commands'], made.json
            assert client.post(f"/api/kiosk/commands/{made.json['commands'][0]['command_id']}/status", headers=PC1,
                               json={'status': status, 'message': message}).status_code == 200

        def pcs():
            return {i['console_id']: i for i in client.get('/api/cafe/1/pc-fleet', headers=owner).json['items']}

        report()
        assert pcs()[1]['helper_state'] == 'unknown'
        finish('update_kiosk_app', 'failed', "Couldn't reach the update server")
        assert pcs()[1]['helper_state'] == 'unknown'
        finish('update_kiosk_app', 'failed', down)
        assert pcs()[1]['helper_state'] == 'down' and pcs()[2]['helper_state'] == 'unknown'
        # Older kiosks say this before they ask the helper, and need no helper to say this.
        finish('restart_pc', 'succeeded', 'Restarting in 30 s')
        finish('update_kiosk_app', 'succeeded', 'Already on the latest version (1.2.34)')
        assert pcs()[1]['helper_state'] == 'down'
        finish('sync_time', 'succeeded', 'Clock synced')
        assert pcs()[1]['helper_state'] == 'ok'
        # A newer kiosk reports it itself; the newest sign wins either way.
        report(helper={'installed': True, 'running': False})
        assert pcs()[1]['helper_state'] == 'down'
        finish('update_kiosk_app', 'succeeded', 'Installing version 1.2.35; the kiosk restarts in a minute')
        assert pcs()[1]['helper_state'] == 'ok'
        report(helper='broken')
        assert pcs()[1]['helper_state'] == 'ok'


def test_a_helper_that_answers_again_drops_the_old_problem(api, monkeypatch):
    from app.services import kiosk_pc_settings
    e = api
    problem = {'code': 'helper_missing', 'message': "The Hash helper service isn't running", 'severity': 'bad'}
    monkeypatch.setattr(kiosk_pc_settings, 'open_problems', lambda report: [problem, {'code': 'other'}])
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        for running, codes in ((False, ['helper_missing', 'other']), (True, ['other'])):
            client.post('/api/kiosk/inventory', headers=PC1, json=dict(inventory(ALL), helper={'running': running}))
            pc = next(i for i in client.get('/api/cafe/1/pc-fleet', headers=owner).json['items'] if i['console_id'] == 1)
            assert [p['code'] for p in pc['problems']] == codes


# ---- wallpaper

@pytest.fixture
def wallpaper(api, monkeypatch):
    import cloudinary.uploader
    spec = importlib.util.spec_from_file_location('app.services.pc_wallpaper', ROOT / 'app/services/pc_wallpaper.py')
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, 'app.services.pc_wallpaper', module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(sys.modules['app.services'], 'pc_wallpaper', module, raising=False)
    api.app.config.update(CLOUDINARY_CLOUD_NAME='hash', CLOUDINARY_API_KEY='k', CLOUDINARY_API_SECRET='s')
    api.uploads = []

    def fake_upload(data, **options):
        api.uploads.append((data, options))
        return {'secure_url': f"https://res.cloudinary.com/hash/image/upload/v17/{options['folder']}/{options['public_id']}.jpg",
                'width': 2560, 'height': 1440}
    monkeypatch.setattr(cloudinary.uploader, 'upload', fake_upload)
    return api


def _image(data=JPEG, name='wall.jpg'):
    import io
    return {'image': (io.BytesIO(data), name)}


def test_wallpaper_upload_then_only_the_chosen_pcs_get_it(wallpaper):
    e = wallpaper
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(['set_wallpaper']))
        client.post('/api/kiosk/inventory', headers=PC2, json=inventory(['set_wallpaper']))
        up = client.post('/api/cafe/1/pc-wallpapers', headers=owner, data=_image())
        assert up.status_code == 201, up.json
        assert e.uploads[0][1]['folder'] == 'KIOSK_WALLPAPERS/vendor_1' and e.uploads[0][1]['format'] == 'jpg'
        url = up.json['image_url']
        made = client.post('/api/cafe/1/pc-commands', headers=owner, json={
            'action': 'set_wallpaper', 'console_ids': [1], 'params': {'image_url': url}})
        assert made.status_code == 201, made.json
        pushed = [(d, kw['room']) for ev, d, kw in e.sent if ev == 'kiosk.command.requested']
        assert [(d['action'], d['params'], room) for d, room in pushed] == [
            ('set_wallpaper', {'image_url': url}, 'kiosk_link_1')]
        assert client.get('/api/kiosk/commands', headers=PC1).json['items'][0]['params'] == {'image_url': url}
        assert client.get('/api/kiosk/commands', headers=PC2).json['items'] == []
        back = client.post('/api/cafe/1/pc-commands', headers=owner, json={
            'action': 'set_wallpaper', 'console_ids': [1, 2], 'params': {'reset': True}})
        assert [c['params'] for c in back.json['commands']] == [{'reset': True}] * 2


def test_wallpaper_refuses_other_links_bad_files_staff_and_old_kiosks(wallpaper):
    e = wallpaper
    mine = 'https://res.cloudinary.com/hash/image/upload/v1/KIOSK_WALLPAPERS/vendor_1/' + 'a' * 32 + '.jpg'
    with e.app.app_context():
        client = e.app.test_client(); owner = auth(staff_token(e, 'owner'))
        client.post('/api/kiosk/inventory', headers=PC1, json=inventory(ALL))
        send = lambda params: client.post('/api/cafe/1/pc-commands', headers=owner, json={
            'action': 'set_wallpaper', 'console_ids': [1], 'params': params})
        for bad in ({}, {'image_url': 'https://evil.test/x.jpg'}, {'image_url': mine.replace('vendor_1/', 'vendor_2/')},
                    {'image_url': mine.replace('/hash/', '/other/')}, {'image_url': mine + '?x=1'},
                    {'image_url': mine, 'reset': True}, {'reset': 'yes'}):
            assert send(bad).status_code == 400, bad
        old = send({'image_url': mine})  # today's kiosk doesn't list set_wallpaper
        assert old.status_code == 409 and "can't do this yet" in old.json['error']

        post = lambda **kw: client.post('/api/cafe/1/pc-wallpapers', headers=owner, **kw)
        assert post(data={}).status_code == 400
        assert post(data=_image(b'<svg onload=x>', 'x.jpg')).status_code == 400
        assert post(data=_image(JPEG + b'0' * (10 * 1024 * 1024))).status_code == 413
        assert client.post('/api/cafe/1/pc-wallpapers', data=_image()).status_code == 401
        assert e.uploads == []
        set_role(e, 'staff')
        staff = auth(staff_token(e, 'staff'))
        assert client.post('/api/cafe/1/pc-wallpapers', headers=staff, data=_image()).status_code == 403
        e.app.config['CLOUDINARY_API_KEY'] = None
        set_role(e, 'owner')
        assert post(data=_image()).status_code == 503
