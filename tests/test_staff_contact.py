"""Team Access: new employees carry a phone or email, so two people with the same name can be told apart."""
from datetime import datetime, timedelta

from flask_jwt_extended import create_access_token, decode_token

from test_subscription_commerce import commerce  # noqa: F401
from test_subscription_checkout import app, db  # noqa: F401
from test_owner_security import security  # noqa: F401


def _headers():
    from app.models.cafe_wallet import CafeStaffSession
    token = create_access_token(
        identity='owner-1',
        additional_claims={'scope': 'vendor_access', 'vendor_id': 1, 'staff': {'id': 'owner-1', 'role': 'owner', 'name': 'Owner', 'permissions': ['staff.manage']}},
    )
    db.session.add(CafeStaffSession(jti=decode_token(token)['jti'], vendor_id=1, actor_id='owner-1', actor_name='Owner', expires_at=datetime.utcnow() + timedelta(minutes=10)))
    db.session.commit()
    return {'Authorization': 'Bearer ' + token}


def _create(client, headers, **body):
    return client.post('/api/vendor/1/access/staff', json={'role': 'staff', **body}, headers=headers)


def test_create_requires_phone_or_email(security):
    client, headers = security.test_client(), _headers()
    response = _create(client, headers, name='Akash')
    assert response.status_code == 400
    assert response.get_json()['error'] == 'phone or email is required'


def test_two_employees_with_same_name_are_allowed_when_contacts_differ(security):
    client, headers = security.test_client(), _headers()
    first = _create(client, headers, name='Akash', phone='98123 45678')
    second = _create(client, headers, name='Akash', email='Akash.K@Example.com')
    assert first.status_code == 201 and second.status_code == 201
    assert first.get_json()['phone'] == '9812345678'
    assert second.get_json()['email'] == 'akash.k@example.com'

    listed = client.get('/api/vendor/1/access/staff', headers=headers).get_json()
    assert [(s['name'], s['phone'], s['email']) for s in listed] == [
        ('Akash', '9812345678', None),
        ('Akash', None, 'akash.k@example.com'),
    ]


def test_phone_and_email_are_unique_per_cafe(security):
    client, headers = security.test_client(), _headers()
    assert _create(client, headers, name='Akash', phone='9812345678', email='a@example.com').status_code == 201
    clash_phone = _create(client, headers, name='Ravi', phone='98123-45678')
    assert clash_phone.status_code == 409
    assert clash_phone.get_json()['error'] == 'Akash already uses this phone'
    assert _create(client, headers, name='Ravi', email='A@Example.com').status_code == 409


def test_invalid_contact_is_rejected(security):
    client, headers = security.test_client(), _headers()
    assert _create(client, headers, name='Akash', phone='12345').get_json()['error'] == 'phone must be a valid 10-digit Indian mobile number'
    assert _create(client, headers, name='Akash', phone='98547586558998555').status_code == 400
    assert _create(client, headers, name='Akash', phone='9999999999').status_code == 400
    assert _create(client, headers, name='12345', phone='9812345678').get_json()['error'] == 'name must contain letters and no special characters like < >'
    assert _create(client, headers, name='Akash', email='not-an-email').get_json()['error'] == 'email is not valid'


def test_contact_can_be_added_to_an_existing_employee_and_not_cleared(security):
    from app.models.vendorStaff import VendorStaff
    from werkzeug.security import generate_password_hash
    legacy = VendorStaff(vendor_id=1, name='Old Timer', role='staff', pin_code='1111', pin_hash=generate_password_hash('1111'))
    db.session.add(legacy)
    db.session.commit()
    client, headers = security.test_client(), _headers()

    # Existing employees without a contact can still be edited in other ways.
    assert client.patch(f'/api/vendor/1/access/staff/{legacy.id}', json={'role': 'manager'}, headers=headers).status_code == 200

    response = client.patch(f'/api/vendor/1/access/staff/{legacy.id}', json={'phone': '9000000001', 'email': ''}, headers=headers)
    assert response.status_code == 200
    assert response.get_json()['phone'] == '9000000001'

    cleared = client.patch(f'/api/vendor/1/access/staff/{legacy.id}', json={'phone': ''}, headers=headers)
    assert cleared.status_code == 400
