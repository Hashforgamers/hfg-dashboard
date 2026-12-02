"""Razorpay Subscriptions auto-debit: real routes/models, provider calls mocked."""
from datetime import timedelta
from unittest.mock import Mock
import hashlib, hmac, json
import pytest
from test_subscription_checkout import app, auth, db, Package, Subscription
from test_subscription_commerce import commerce, preview, pay, finish
from app.controllers import subscription_commerce_controller as routes
from app.models.subscription_checkout import SubscriptionCheckout
from app.models.subscription_mandate import SubscriptionMandate
from app.models.subscription import SubscriptionStatus
from app.services import subscription_autopay as autopay
from app.services import subscription_commerce as service
from app.services.subscription_service import get_active_subscription


class Razorpay:
    """Tiny in-memory stand-in for the Razorpay Subscriptions API."""
    def __init__(self):
        self.plans = []; self.subs = {}; self.invoices = {}; self.payments = {}; self.cancelled = []

    def create_plan(self, period, interval, amount, name, notes=None):
        self.plans.append(dict(period=period, interval=interval, amount=amount, name=name))
        return {'id': f'plan_{len(self.plans)}'}

    def create_subscription(self, data):
        sid = f'sub_{len(self.subs) + 1}'
        self.subs[sid] = dict(data, id=sid, status='created', short_url='https://rzp.io/i/' + sid)
        self.invoices[sid] = []
        return dict(self.subs[sid])

    def fetch_subscription(self, sid):
        return dict(self.subs[sid])

    def cancel_subscription(self, sid, at_cycle_end=False):
        self.subs[sid]['status'] = 'cancelled'; self.cancelled.append(sid)
        return dict(self.subs[sid])

    def get_subscription_invoices(self, sid):
        return list(self.invoices[sid])

    def get_payment_details(self, pid):
        return dict(self.payments[pid])

    def charge(self, sid, amount, start=None, end=None, status='active'):
        pid = f'pay_{sid}_{len(self.invoices[sid]) + 1}'
        self.payments[pid] = dict(id=pid, amount=amount, currency='INR', status='captured')
        self.invoices[sid].append(dict(id='inv_' + pid, payment_id=pid, status='paid', amount=amount,
                                       billing_start=int(start.timestamp()) if start else None,
                                       billing_end=int(end.timestamp()) if end else None,
                                       created_at=len(self.invoices[sid])))
        sub = self.subs[sid]; sub['status'] = status
        if end:
            sub['current_start'] = int(start.timestamp()); sub['current_end'] = int(end.timestamp())
            sub['charge_at'] = int(end.timestamp()); sub['paid_count'] = sub.get('paid_count', 0) + 1
        return pid


@pytest.fixture
def rzp(commerce, monkeypatch):
    fake = Razorpay()
    for name in ('create_plan', 'create_subscription', 'fetch_subscription', 'cancel_subscription',
                 'get_subscription_invoices', 'get_payment_details'):
        monkeypatch.setattr(autopay.gateway, name, getattr(fake, name))
    return fake


def client(app):
    return app.test_client()


def start(app, quote):
    response = client(app).post(f'/api/vendors/1/subscription/purchases/{quote["id"]}/autopay', headers=auth(app))
    assert response.status_code == 200, response.json
    return response.json


def reconcile(app, quote):
    response = client(app).post(f'/api/vendors/1/subscription/purchases/{quote["id"]}/reconcile', headers=auth(app))
    assert response.status_code == 200, response.json
    return response.json


def webhook(app, sid, event='subscription.charged'):
    body = json.dumps({'event': event, 'payload': {'subscription': {'entity': {'id': sid}}}}).encode()
    signature = hmac.new(b'local-webhook-secret', body, hashlib.sha256).hexdigest()
    return client(app).post('/api/subscription-payments/webhook', data=body,
                            headers={'X-Razorpay-Signature': signature, 'Content-Type': 'application/json'})


def subscription():
    return get_active_subscription(1)


def test_new_plan_autopay_first_debit_activates_and_renewals_extend(rzp, commerce):
    a = commerce; q = preview(a)
    started = start(a, q)
    assert started['razorpay_subscription_id'] == 'sub_1' and started['key_id'] == 'rzp_test_local' and started['state'] == 'mandate_pending'
    assert rzp.plans[0] == dict(period='monthly', interval=1, amount=10000, name='Hash Base - 5 PCs (monthly)')
    assert 'start_at' not in rzp.subs['sub_1'] and rzp.subs['sub_1']['total_count'] == 60
    # Resuming returns the same Razorpay subscription.
    assert start(a, q)['razorpay_subscription_id'] == 'sub_1' and len(rzp.subs) == 1
    assert subscription() is None
    now = service.utcnow(); first_end = now + timedelta(days=30)
    rzp.charge('sub_1', 10000, now, first_end)
    assert webhook(a, 'sub_1', 'subscription.activated').status_code == 200
    assert webhook(a, 'sub_1').status_code == 200  # duplicate event is idempotent
    sub = subscription(); assert sub and sub.status == SubscriptionStatus.active
    assert abs((service.paid_through(sub) - first_end).total_seconds()) < 2
    assert service._as_utc(sub.current_period_end) > first_end  # retry grace while autopay is on
    paid = SubscriptionCheckout.query.filter_by(state='paid').all()
    assert len(paid) == 1 and paid[0].id == q['id']
    # Next month's debit adds a separate invoice and moves the paid-through date.
    second_end = first_end + timedelta(days=31)
    rzp.charge('sub_1', 10000, first_end, second_end)
    webhook(a, 'sub_1'); webhook(a, 'sub_1')
    sub = subscription()
    assert abs((service.paid_through(sub) - second_end).total_seconds()) < 2
    assert SubscriptionCheckout.query.filter_by(state='paid').count() == 2
    status = client(a).get('/api/vendors/1/subscription/', headers=auth(a)).json
    assert status['autopay']['status'] == 'active' and status['autopay']['live'] is True
    assert status['autopay']['next_charge_at']


def test_turning_on_autopay_for_active_plan_starts_at_renewal(rzp, commerce):
    a = commerce; q = preview(a); assert pay(a, q).status_code == 200; finish(a, q)
    sub = subscription(); end = service.paid_through(sub)
    renew = preview(a); assert renew['action'] == 'renew' and renew['period_start'] == end.isoformat()
    started = start(a, renew)
    assert rzp.subs['sub_1']['start_at'] == int(end.timestamp()) and 'addons' not in rzp.subs['sub_1']
    rzp.subs['sub_1']['status'] = 'authenticated'
    assert reconcile(a, renew)['state'] == 'mandate'
    sub = subscription(); assert service._as_utc(sub.current_period_end) == end + autopay.grace()
    # Turning autopay on twice is refused; so is a one-time renewal on top of it.
    error = client(a).post('/api/vendors/1/subscription/preview', headers=auth(a), json={'package_code': 'base'})
    assert error.status_code == 400 and 'Autopay already renews' in error.json['error']
    rzp.charge('sub_1', 10000, end, end + timedelta(days=30))
    webhook(a, 'sub_1')
    assert SubscriptionCheckout.query.get(renew['id']).state == 'paid'
    assert abs((service.paid_through(subscription()) - (end + timedelta(days=30))).total_seconds()) < 2


def test_upgrade_charges_prorated_upfront_and_cancels_old_mandate(rzp, commerce):
    a = commerce; q = preview(a); start(a, q)
    now = service.utcnow(); end = now + timedelta(days=30)
    rzp.charge('sub_1', 10000, now, end); webhook(a, 'sub_1')
    up = preview(a, 'pro'); assert up['action'] == 'upgrade' and up['amount_paise'] > 0
    # One-time payment would leave the old mandate debiting the old price.
    blocked = pay(a, up); assert blocked.status_code == 400 and 'Autopay is on' in blocked.json['error']
    start(a, up)
    new = rzp.subs['sub_2']
    assert new['addons'][0]['item']['amount'] == up['amount_paise'] and new['start_at'] == int(service.paid_through(subscription()).timestamp())
    rzp.charge('sub_2', up['amount_paise'], status='authenticated')
    webhook(a, 'sub_2', 'subscription.authenticated')
    assert 'sub_1' in rzp.cancelled and SubscriptionMandate.query.filter_by(gateway_subscription_id='sub_1').one().status == 'cancelled'
    sub = subscription(); assert service.terms(sub)['package_code'] == 'pro'
    assert SubscriptionCheckout.query.get(up['id']).state == 'paid'
    rzp.charge('sub_2', 20000, end, end + timedelta(days=30)); webhook(a, 'sub_2')
    assert abs((service.paid_through(subscription()) - (end + timedelta(days=30))).total_seconds()) < 2


def test_failed_debits_mark_past_due_then_halt_removes_grace(rzp, commerce):
    a = commerce; q = preview(a); start(a, q)
    now = service.utcnow(); rzp.charge('sub_1', 10000, now - timedelta(days=30), now + timedelta(hours=1)); webhook(a, 'sub_1')
    rzp.subs['sub_1']['status'] = 'pending'; webhook(a, 'sub_1', 'subscription.pending')
    sub = subscription(); assert sub.status == SubscriptionStatus.past_due
    assert 'retry' in client(a).get('/api/vendors/1/subscription/autopay', headers=auth(a)).json['autopay']['message']
    rzp.subs['sub_1']['status'] = 'halted'; webhook(a, 'sub_1', 'subscription.halted')
    sub = Subscription.query.filter_by(vendor_id=1).one()
    assert abs((service._as_utc(sub.current_period_end) - (now + timedelta(hours=1))).total_seconds()) < 2 and sub.cancel_at_period_end


def test_cancel_autopay_keeps_paid_period(rzp, commerce):
    a = commerce; q = preview(a); start(a, q)
    now = service.utcnow(); end = now + timedelta(days=30); rzp.charge('sub_1', 10000, now, end); webhook(a, 'sub_1')
    result = client(a).post('/api/vendors/1/subscription/autopay/cancel', headers=auth(a))
    assert result.status_code == 200 and result.json['autopay']['status'] == 'cancelled'
    assert rzp.cancelled == ['sub_1']
    sub = subscription(); assert abs((service._as_utc(sub.current_period_end) - end).total_seconds()) < 2
    # A late duplicate webhook does not turn autopay back on.
    webhook(a, 'sub_1'); assert SubscriptionMandate.query.one().status == 'cancelled'
    assert client(a).post('/api/vendors/1/subscription/autopay/cancel', headers=auth(a)).status_code == 400


def test_abandon_unauthorised_autopay_allows_new_choice(rzp, commerce):
    a = commerce; q = preview(a); start(a, q)
    other = preview(a, 'pro')
    blocked = client(a).post(f'/api/vendors/1/subscription/purchases/{other["id"]}/autopay', headers=auth(a))
    assert blocked.status_code == 400 and 'pending' in blocked.json['error']
    done = client(a).post(f'/api/vendors/1/subscription/purchases/{q["id"]}/cancel', headers=auth(a))
    assert done.status_code == 200 and done.json['state'] == 'abandoned' and rzp.cancelled == ['sub_1']
    assert start(a, other)['razorpay_subscription_id'] == 'sub_2'


def test_abandon_never_drops_a_captured_order(rzp, commerce):
    a = commerce; q = preview(a); assert pay(a, q).status_code == 200
    routes.gateway.get_order_payments.return_value = [dict(id='pay_x', order_id='order_new', amount=10000, currency='INR', status='captured')]
    done = client(a).post(f'/api/vendors/1/subscription/purchases/{q["id"]}/cancel', headers=auth(a))
    assert done.json['state'] == 'paid' and subscription()


def test_wrong_amount_debit_is_recorded_for_review(rzp, commerce):
    a = commerce; q = preview(a); start(a, q)
    now = service.utcnow(); rzp.charge('sub_1', 999, now, now + timedelta(days=30)); webhook(a, 'sub_1')
    assert subscription() is None
    assert SubscriptionCheckout.query.filter_by(state='paid_unapplied').count() == 1


def test_webhook_rejects_bad_signature(rzp, commerce):
    response = client(commerce).post('/api/subscription-payments/webhook', data=b'{"event":"subscription.charged"}',
                                     headers={'X-Razorpay-Signature': 'bad', 'Content-Type': 'application/json'})
    assert response.status_code == 401
