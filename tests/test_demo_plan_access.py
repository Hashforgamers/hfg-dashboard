"""Demo cafes (DEMO_VENDOR_IDS) stay open whatever happens to their plan."""
from datetime import timedelta

import pytest
from test_subscription_checkout import app, auth, db, Package, Subscription
from test_subscription_commerce import commerce
from app.services import subscription_commerce as service
from app.services.subscription_entitlements import require_feature
from app.services.subscription_service import get_vendor_pc_limit, is_subscription_active

URL = '/api/vendors/1/subscription/'


@pytest.fixture
def ended(commerce):
    """Cafe 1 held a plan that is no longer sold, and it ended two days ago."""
    package = Package.query.filter_by(code='base').one()
    package.features = dict(package.features, legacy=True)
    now = service.utcnow()
    db.session.add(Subscription(vendor_id=1, package_id=package.id, status='expired', unit_amount=100, currency='INR',
                                current_period_start=now - timedelta(days=32), current_period_end=now - timedelta(days=2)))
    db.session.commit()
    return commerce


def read(app, path=''):
    response = app.test_client().get(URL + path, headers=auth(app))
    assert response.status_code == 200, response.json
    return response.json


def test_demo_cafe_is_open_after_its_plan_ends(ended, monkeypatch):
    monkeypatch.setenv('DEMO_VENDOR_IDS', '1')
    status = read(ended, 'status')
    assert status['is_active'] and not status['locked'] and status['demo_access']
    assert set(status['entitlements']) == set(service.FEATURES)
    assert status['plan_notice'] is None
    current = read(ended)
    assert current['demo_access'] and current['has_active'] and current['legacy_plan'] is None
    assert all(require_feature(1, feature) is None for feature in service.FEATURES)
    assert get_vendor_pc_limit(1) > 0
    assert is_subscription_active(1) == (True, None)


def test_other_cafes_still_need_a_plan(ended, monkeypatch):
    monkeypatch.setenv('DEMO_VENDOR_IDS', '41,98')
    status = read(ended, 'status')
    assert status['locked'] and not status['demo_access'] and status['entitlements'] == []
    current = read(ended)
    assert not current['demo_access'] and not current['has_active'] and current['legacy_plan']['code'] == 'base'
    with ended.test_request_context():
        assert require_feature(1, 'pricing')[1] == 403
    assert get_vendor_pc_limit(1) == 0
