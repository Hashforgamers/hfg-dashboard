"""Front Desk staff can start and end sessions without the Gaming Stations (console setup) permission."""
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from flask import Flask

from app.services.kiosk_security import KioskError, vendor_identity

SECRET = 'test-secret-key-with-enough-length-for-hs256'


def staff_jwt(permissions):
    now = datetime.now(timezone.utc)
    return jwt.encode({'sub': '1', 'scope': 'vendor_access', 'type': 'access', 'vendor_id': 115,
                       'staff': {'permissions': permissions}, 'iat': now, 'exp': now + timedelta(minutes=5)},
                      SECRET, algorithm='HS256')


@pytest.fixture
def app(monkeypatch):
    # staff_jwt() makes up a staff member; live access is covered in test_live_staff_access.py.
    from app.services import rbac_service
    monkeypatch.setattr(rbac_service, 'claims_permissions', lambda claims, vendor_id: claims['staff']['permissions'])
    app = Flask(__name__)
    app.config['JWT_SECRET_KEY'] = SECRET
    with app.app_context():
        yield app


def test_bookings_access_is_enough_for_session_start_and_end(app):
    token = staff_jwt(['booking.manage', 'dashboard.view'])
    assert vendor_identity(token, ('gaming.manage', 'booking.manage')) == {'kind': 'vendor', 'vendor_id': 115}


def test_other_checks_still_need_their_own_permission(app):
    token = staff_jwt(['booking.manage'])
    with pytest.raises(KioskError):
        vendor_identity(token)
    with pytest.raises(KioskError):
        vendor_identity(staff_jwt(['dashboard.view']), ('gaming.manage', 'booking.manage'))
