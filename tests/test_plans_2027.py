"""The 2027 plans: price list, shared station limit, kept old plans and moves between plans."""
from datetime import timedelta
from pathlib import Path
import pytest
from sqlalchemy import text
from test_subscription_checkout import app, auth, db, Package, Subscription, Console
from test_subscription_commerce import commerce, preview, pay, finish
from test_subscription_autopay import rzp, start, reconcile, webhook
from app.controllers import subscription_commerce_controller as routes
from app.models.console_link_session import ConsoleLinkSession
from app.services import console_tv, link_service, subscription_commerce as service
from app.services.subscription_service import get_active_subscription, get_vendor_pc_limit

ALL = set(service.FEATURES)


def plan(code, name, limit, monthly, yearly, entitlements, extra=119, **more):
    return Package(code=code, name=name, pc_limit=limit, active=True, features=dict(
        plan_version=2, shared_stations=True, price_inr=monthly, yearly_price_inr=yearly,
        extra_pc_monthly=extra, entitlements=entitlements, **more))


@pytest.fixture
def plans(commerce):
    for package in Package.query.all():
        package.features = dict(package.features, legacy=True)
    db.session.add_all([
        plan('hash_growth', 'Growth', 15, 2999, 23999, ['kiosk', 'pricing', 'staff'], sort_order=20),
        plan('hash_starter', 'Starter', 5, 1499, 11999, ['kiosk', 'pricing'], extra=149, sort_order=10),
        plan('hash_pro', 'Pro', 40, 5999, 41999, sorted(ALL), sort_order=30)])
    db.session.commit()
    return commerce


def buy(app, *args, **kwargs):
    quote = preview(app, *args, **kwargs)
    assert pay(app, quote).status_code == 200
    routes.gateway.create_order.return_value = {'id': 'order_' + quote['id']}
    row = service.SubscriptionCheckout.query.filter_by(id=quote['id']).one()
    routes.gateway.get_order_payments.return_value = [dict(id='pay_' + quote['id'], order_id=row.order_id,
        amount=quote['amount_paise'], currency='INR', status='captured')]
    done = app.test_client().post(f'/api/vendors/1/subscription/purchases/{quote["id"]}/reconcile', headers=auth(app))
    assert done.json['state'] == 'paid', done.json
    routes.gateway.get_order_payments.return_value = []
    routes.gateway.create_order.return_value = {'id': 'order_next_' + quote['id']}
    return done.json


def refused(app, code, extra=0, cycle='monthly'):
    response = app.test_client().post('/api/vendors/1/subscription/preview', headers=auth(app),
                                      json={'package_code': code, 'extra_pcs': extra, 'billing_cycle': cycle})
    assert response.status_code == 400, response.json
    return response.json['error']


def test_public_list_is_ordered_and_hides_old_plans(plans):
    rows = plans.test_client().get('/api/packages/').json['packages']
    assert [r['code'] for r in rows] == ['hash_starter', 'hash_growth', 'hash_pro']
    assert rows[0]['features']['shared_stations'] is True
    assert rows[0]['features']['entitlements'] == ['kiosk', 'pricing']


def test_cafe_on_old_plan_keeps_price_features_and_renewal(plans):
    Package.query.filter_by(code='base').one().features = {'price_inr': 100, 'extra_pc_monthly': 20, 'entitlements': ['kiosk', 'pricing']}
    db.session.commit()
    buy(plans, 'base')
    package = Package.query.filter_by(code='base').one()
    package.features = dict(package.features, legacy=True); db.session.commit()
    current = plans.test_client().get('/api/vendors/1/subscription/', headers=auth(plans)).json
    assert current['legacy_plan']['code'] == 'base'
    assert {'insights', 'marketing'} <= set(current['commercial_terms']['entitlements'])
    quote = preview(plans, 'base')
    assert quote['action'] == 'renew' and quote['amount_paise'] == 10000
    assert 'no longer sold' in refused(plans, 'pro')


def test_old_plan_can_be_renewed_for_thirty_days_after_it_ends(plans):
    package = Package.query.filter_by(code='base').one()
    now = service.utcnow()
    sub = Subscription(vendor_id=1, package_id=package.id, status='expired', unit_amount=100, currency='INR',
                       current_period_start=now - timedelta(days=40), current_period_end=now - timedelta(days=10))
    db.session.add(sub); db.session.commit()
    assert plans.test_client().get('/api/vendors/1/subscription/', headers=auth(plans)).json['legacy_plan']['code'] == 'base'
    assert preview(plans, 'base')['amount_paise'] == 10000
    sub.current_period_end = now - timedelta(days=31); db.session.commit()
    assert 'no longer sold' in refused(plans, 'base')


def test_moving_from_old_plan_names_the_features_given_up(plans):
    package = Package.query.filter_by(code='base').one()
    package.features = {'price_inr': 100, 'entitlements': ['kiosk', 'pricing', 'tournaments']}; db.session.commit()
    buy(plans, 'base')
    quote = preview(plans, 'hash_growth')
    assert quote['action'] == 'upgrade' and quote['terms']['pc_limit'] == 15
    assert quote['dropped_features'] == ['tournaments', 'insights', 'marketing']
    assert 'dropped_features' not in quote['terms']


def test_new_plans_never_lose_features_mid_period(plans):
    buy(plans, 'hash_growth')
    db.session.add(plan('odd', 'Odd', 20, 9000, 90000, ['kiosk'])); db.session.commit()
    assert 'retain existing PCs and features' in refused(plans, 'odd')


def test_monthly_cafe_can_switch_to_yearly_from_its_renewal_date(plans):
    buy(plans, 'hash_growth')
    before = service.paid_through(get_active_subscription(1))
    quote = preview(plans, 'hash_growth', cycle='yearly')
    assert quote['action'] == 'renew' and quote['cycle_changed'] is True
    assert quote['amount_paise'] == 2399900
    assert service.billing_datetime(quote['period_start']) == before
    buy(plans, 'hash_growth', cycle='yearly')
    saved = service.terms(get_active_subscription(1))
    assert saved['billing_cycle'] == 'yearly' and saved['recurring_paise'] == 2399900
    # A later upgrade is charged at the yearly rate for the time left, not twelve times over.
    upgrade = preview(plans, 'hash_pro', cycle='yearly')
    assert 1800000 <= upgrade['amount_paise'] <= 1800000 * 1.1
    assert 'Keep the current billing cycle' in refused(plans, 'hash_growth', cycle='monthly')


def test_switch_to_yearly_replaces_monthly_autopay(rzp, plans):
    quote = preview(plans, 'hash_growth')
    first = start(plans, quote)['razorpay_subscription_id']
    now = service.utcnow()
    rzp.charge(first, 299900, now, now + timedelta(days=30)); reconcile(plans, quote)
    switch = preview(plans, 'hash_growth', cycle='yearly')
    second = start(plans, switch)['razorpay_subscription_id']
    assert rzp.subs[second]['start_at'] == int((now + timedelta(days=30)).timestamp())
    assert rzp.plans[-1]['name'] == 'Hash Growth - 15 stations (yearly)'
    assert first not in rzp.cancelled
    rzp.subs[second]['status'] = 'authenticated'; reconcile(plans, switch)
    assert first in rzp.cancelled


def link(console, kind='pc'):
    db.session.add(ConsoleLinkSession(vendor_id=1, console_id=console, session_token=f't{console}', kiosk_id=kind, status='active'))
    db.session.commit()


def test_pcs_and_tvs_share_one_limit_only_on_new_plans(plans, monkeypatch):
    monkeypatch.setattr(console_tv, 'ready', lambda: True)
    monkeypatch.setattr(console_tv, 'count_pc_links', lambda vendor: ConsoleLinkSession.query.filter_by(kiosk_id='pc', status='active').count())
    monkeypatch.setattr(console_tv, 'count_tv_links', lambda vendor: ConsoleLinkSession.query.filter_by(kiosk_id='tv', status='active').count())
    buy(plans, 'hash_starter')
    assert get_vendor_pc_limit(1) == 5
    for n in range(1, 4): link(n, 'tv')
    link(4)
    assert link_service.count_active_links(1) == 4
    link(5)
    assert link_service.create_link(1, 6)[1] == 'Plan limit reached'
    sub = get_active_subscription(1)
    sub.commercial_terms = {k: v for k, v in sub.commercial_terms.items() if k not in ('plan_version', 'shared_stations')}
    db.session.commit()
    assert link_service.count_active_links(1) == 2


def test_invoice_calls_them_stations(plans):
    quote = preview(plans, 'hash_starter')
    page = plans.test_client().get(f'/api/vendors/1/subscription/purchases/{quote["id"]}/invoice', headers=auth(plans)).data
    assert b'Stations (PCs and console TVs)' in page


def test_admin_edits_new_plan_fields(plans, monkeypatch):
    monkeypatch.setenv('SUPER_ADMIN_API_KEY', 'key')
    client = plans.test_client()
    def save(**item):
        return client.put('/api/packages/admin/catalog', headers={'x-admin-key': 'key'}, json={'models': [item]})
    base = dict(code='custom', name='Custom', pc_limit=9, monthly=1000, quarterly=2700, yearly=9000, entitlements=['kiosk'], features=[])
    done = save(**base, tagline='Hi', popular=True, shared_stations=True, sort_order=5)
    assert done.status_code == 200, done.json
    row = next(m for m in done.json['models'] if m['code'] == 'custom')
    assert (row['tagline'], row['popular'], row['shared_stations'], row['sort_order'], row['entitlements']) == ('Hi', True, True, 5, ['kiosk'])
    assert client.get('/api/packages/').json['packages'][0]['code'] == 'custom'
    assert 'cannot be more than paying monthly' in save(**dict(base, yearly=13000)).json['message']
    assert save(**base, popular='yes').status_code == 400
    # An old plan saved from an older admin page keeps its flags.
    kept = save(code='base', name='Base', pc_limit=5, monthly=100, quarterly=0, yearly=0, features=[], entitlements=['kiosk'])
    assert next(m for m in kept.json['models'] if m['code'] == 'base')['legacy'] is True


def test_plan_migration_is_rerunnable_and_reversible(commerce):
    if db.engine.dialect.name != 'postgresql': pytest.skip('PostgreSQL only')
    root = Path(__file__).parents[1] / 'sql'
    def run(name):
        db.session.commit()
        raw = db.engine.raw_connection()
        try: raw.cursor().execute((root / name).read_text()); raw.commit()
        finally: raw.close()
        db.session.expire_all()
    codes = lambda: [r['code'] for r in commerce.test_client().get('/api/packages/').json['packages']]
    run('20261222_plans_2027.sql')
    assert codes() == ['hash_starter', 'hash_growth', 'hash_pro']
    starter = Package.query.filter_by(code='hash_starter').one()
    starter.features = dict(starter.features, price_inr=1600)
    db.session.add(Package(code='later', name='Later', pc_limit=1, active=True, features={'price_inr': 10})); db.session.commit()
    run('20261222_plans_2027.sql')
    assert Package.query.filter_by(code='hash_starter').one().features['price_inr'] == 1600
    assert 'later' in codes()
    for package in Package.query.filter(Package.code.like('hash_%')):
        f = package.features
        assert set(f['entitlements']) <= ALL and f['yearly_price_inr'] < f['price_inr'] * 12 and f['quarterly_price_inr'] < f['price_inr'] * 3
    run('20261222_plans_2027_rollback.sql')
    assert codes() == ['base', 'pro', 'later']


@pytest.mark.parametrize('path,method,ok', [
    ('/api/cafe/1/insights?page=analytics', 'GET', False), ('/api/vendors/1/instagram/posts', 'POST', False),
    ('/api/vendors/1/instagram', 'DELETE', True), ('/api/transactionReport/1', 'GET', False)])
def test_new_feature_gates(plans, path, method, ok):
    from app.services.subscription_entitlements import enforce_entitlements
    buy(plans, 'hash_starter')
    with plans.test_request_context(path, method=method):
        result = enforce_entitlements()
        assert (result is None) if ok else result[1] == 403


def test_plan_messages_are_saved_bought_and_raised_on_renewal(plans, rzp, monkeypatch):
    monkeypatch.setenv('SUPER_ADMIN_API_KEY', 'key')
    base = dict(code='hash_starter', name='Starter', pc_limit=5, monthly=1499, quarterly=3999, yearly=11999,
                extra_pc_monthly=149, entitlements=['kiosk', 'pricing'], features=[])
    def save(**more):
        return plans.test_client().put('/api/packages/admin/catalog', headers={'x-admin-key': 'key'}, json={'models': [dict(base, **more)]})
    for bad in (-1, 1.5, '100', True, 100001):
        assert save(whatsapp_messages=bad).status_code == 400
    done = save(whatsapp_messages=100)
    assert next(m for m in done.json['models'] if m['code'] == 'hash_starter')['whatsapp_messages'] == 100
    # An older admin page that does not know the field keeps the saved number.
    assert next(m for m in save().json['models'] if m['code'] == 'hash_starter')['whatsapp_messages'] == 100
    bought = lambda: service.included_messages(service.terms(get_active_subscription(1)))
    buy(plans, 'hash_starter')
    assert bought() == 100
    save(whatsapp_messages=300); assert bought() == 100
    buy(plans, 'hash_starter'); assert bought() == 300
    save(whatsapp_messages=50); buy(plans, 'hash_starter'); assert bought() == 300


def test_autopay_renewal_picks_up_added_messages(plans, rzp):
    quote = preview(plans, 'hash_starter')
    sid = start(plans, quote)['razorpay_subscription_id']
    begin = service.utcnow()
    bought = lambda: service.included_messages(service.terms(get_active_subscription(1)))
    rzp.charge(sid, quote['amount_paise'], begin, begin + timedelta(days=30))
    webhook(plans, sid)
    assert bought() == 0
    package = Package.query.filter_by(code='hash_starter').one()
    package.features = dict(package.features, whatsapp_messages=200); db.session.commit()
    assert bought() == 0
    rzp.charge(sid, quote['amount_paise'], begin + timedelta(days=30), begin + timedelta(days=60))
    webhook(plans, sid)
    assert bought() == 200
