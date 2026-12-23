"""Team Access changes reach people who are already signed in."""
from flask_jwt_extended import decode_token

from test_cafe_wallet import env, auth, staff_token  # noqa: F401


def save(env, role, permissions):
    client = env.app.test_client()
    owner = auth(staff_token(env, 'owner'))
    matrix = client.get('/api/vendor/1/access/role-permissions', headers=owner).json['matrix']
    matrix[role] = permissions
    assert client.put('/api/vendor/1/access/role-permissions', headers=owner, json={'matrix': matrix}).status_code == 200


def test_session_reports_current_access_and_renewal_puts_it_in_the_token(env):
    token = staff_token(env)
    client = env.app.test_client()
    before = client.get('/api/vendor/1/access/session', headers=auth(token)).json['staff']
    assert before['role'] == 'staff' and 'extras.manage' not in before['permissions']
    save(env, 'staff', ['extras.manage'])  # Front Desk off too: the person must stay signed in
    now = client.get('/api/vendor/1/access/session', headers=auth(token))
    assert now.status_code == 200 and now.json['staff']['permissions'] == ['extras.manage']
    renewed = client.post('/api/vendor/1/access/session/refresh', headers=auth(token))
    assert renewed.status_code == 200
    with env.app.app_context():
        assert decode_token(renewed.json['token'])['staff']['permissions'] == ['extras.manage']
    assert client.get('/api/vendor/2/access/session', headers=auth(token)).status_code == 403


def test_old_token_is_checked_against_current_access(env):
    from app.models.vendorStaff import VendorStaff
    with env.app.app_context():
        claims = decode_token(staff_token(env))
    save(env, 'staff', ['extras.manage'])
    with env.app.app_context():
        assert env.rbac.claims_permissions(claims, 1) == ['extras.manage']
        assert env.rbac.claims_permissions(claims, 2) == []
        env.db.session.get(VendorStaff, 1).is_active = False
        env.db.session.commit()
        assert env.rbac.claims_permissions(claims, 1) == []


def test_matrix_saved_before_pc_control_existed_keeps_managers_connected(env):
    from app.models.vendorRolePermission import VendorRolePermission as Row
    with env.app.app_context():
        env.db.session.add_all([Row(vendor_id=1, role=r, permission='gaming.manage') for r in ('owner', 'manager', 'staff')])
        env.db.session.commit()
        old = env.rbac.get_role_permissions(1)
        assert {'pc.control', 'pc.unlock'} <= set(old['manager']) and not {'pc.control', 'pc.unlock'} & set(old['staff'])
        env.rbac.set_role_permissions(1, dict(old, manager=['gaming.manage']))
        assert env.rbac.get_role_permissions(1)['manager'] == ['gaming.manage']  # turned off stays off


def test_pc_kiosk_and_ps_tv_are_granted_separately(env):
    from app.models.vendorRolePermission import VendorRolePermission as Row
    with env.app.app_context():
        # A matrix saved before the two toggles existed: they follow Manage Gaming Console.
        env.db.session.add_all([Row(vendor_id=1, role=r, permission='gaming.manage') for r in ('owner', 'manager')])
        env.db.session.commit()
        old = env.rbac.get_role_permissions(1)
        assert {'pc.kiosk', 'tv.manage'} <= set(old['manager']) and old['staff'] == []
        env.rbac.set_role_permissions(1, dict(old, staff=['pc.kiosk']))
        assert env.rbac.get_role_permissions(1)['staff'] == ['pc.kiosk']  # one without the other, no gaming.manage


def test_device_routes_use_current_access_not_the_token_list(env):
    import pytest
    from app.services.kiosk_security import KioskError, vendor_identity
    with env.app.app_context():
        token = staff_token(env)
        assert vendor_identity(token, permission='tv.manage')['vendor_id'] == 1
    save(env, 'staff', ['pc.kiosk'])
    with env.app.app_context():
        assert vendor_identity(token, permission='pc.kiosk')['vendor_id'] == 1
        with pytest.raises(KioskError):
            vendor_identity(token, permission='tv.manage')
