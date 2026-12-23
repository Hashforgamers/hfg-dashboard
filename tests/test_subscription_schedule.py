"""Super admin: next charge date, moving it with and without autopay, and withdrawn-plan notices."""
from datetime import datetime, time, timedelta
import pytest
from test_subscription_checkout import app, auth, db, Package, Subscription
from test_subscription_commerce import commerce, preview, pay, finish
from test_subscription_autopay import Razorpay, rzp, start, reconcile, webhook, subscription
from test_plans_2027 import plans, buy
from app.controllers import subscription_commerce_controller as routes
from app.controllers.admin_subscriptions_controller import bp_admin_subscriptions
from app.models.subscription_checkout import SubscriptionCheckout
from app.models.subscription_mandate import SubscriptionMandate
from app.services import subscription_autopay as autopay
from app.services import subscription_commerce as service
from app.services import subscription_schedule as schedule

KEY = {'x-admin-key': 'schedule-test-key'}
URL = '/api/admin/subscriptions/cafes/1/schedule'


@pytest.fixture
def admin(rzp, commerce, monkeypatch):
    monkeypatch.setenv('SUPER_ADMIN_API_KEY', KEY['x-admin-key'])
    commerce.register_blueprint(bp_admin_subscriptions)
    return commerce


def get(app):
    response = app.test_client().get(URL, headers=KEY)
    assert response.status_code == 200, response.json
    return response.json['schedule']


def move(app, day, status=200):
    response = app.test_client().post(URL, headers=KEY, json={'date': str(day), 'actor': 'Asha'})
    assert response.status_code == status, response.json
    return response.json


def today():
    return service.utcnow().astimezone(schedule.IST).date()


def on_autopay(app, rzp):
    """Active autopay: first debit done today, the next in 30 days."""
    start(app, preview(app))
    now = service.utcnow(); end = now + timedelta(days=30)
    rzp.charge('sub_1', 10000, now, end); webhook(app, 'sub_1')
    return end


def approve(app, rzp, sid):
    rzp.subs[sid].update(status='authenticated', charge_at=rzp.subs[sid]['start_at'])
    assert webhook(app, sid, 'subscription.authenticated').status_code == 200


def test_needs_admin_key_and_a_plan(admin):
    client = admin.test_client()
    assert client.get(URL).status_code == 401 and client.post(URL, json={}).status_code == 401
    assert get(admin)['mode'] == 'none'
    assert 'no active plan' in move(admin, today() + timedelta(days=5), 400)['message']
    assert client.get(URL.replace('/1/', '/99/'), headers=KEY).status_code == 400


@pytest.mark.parametrize('value', ['', '2026-02-31', 'tomorrow', '2020-01-01', '2999-01-01'])
def test_rejects_bad_dates(admin, value):
    q = preview(admin); pay(admin, q); finish(admin, q)
    move(admin, value, 400)


@pytest.mark.parametrize('days', [5, 50])
def test_without_autopay_the_date_moves_at_once(admin, days):
    q = preview(admin); pay(admin, q); finish(admin, q)
    before = get(admin); assert before['mode'] == 'manual' and before['amount_paise'] == 10000
    cycle_end = service.paid_through(subscription())
    day = today() + timedelta(days=days)
    body = move(admin, day); assert body['result'] == 'changed'
    sub = subscription()
    assert schedule.ist_date(sub.current_period_end) == schedule.ist_date(service.paid_through(sub)) == day
    assert schedule.ist_date(datetime.fromisoformat(body['schedule']['next_date'])) == day
    assert service.billing_datetime(sub.commercial_terms['cycle_end']) == cycle_end  # upgrade pricing keeps its daily rate
    assert 'already' in move(admin, day, 400)['message']
    # The next renewal continues from the new date.
    assert schedule.ist_date(datetime.fromisoformat(preview(admin)['period_start'])) == day


def test_a_cafe_that_is_paying_is_not_disturbed(admin):
    q = preview(admin); pay(admin, q); finish(admin, q)
    routes.gateway.create_order.return_value = {'id': 'order_second'}
    q = preview(admin); pay(admin, q)
    assert 'paying' in move(admin, today() + timedelta(days=40), 400)['message']
    row = SubscriptionCheckout.query.filter_by(id=q['id']).one(); row.created_at = service.utcnow() - timedelta(hours=3); db.session.commit()
    routes.gateway.get_order_payments.return_value = []
    move(admin, today() + timedelta(days=40))
    assert SubscriptionCheckout.query.filter_by(id=q['id']).one().state == 'abandoned'


def test_autopay_date_changes_only_after_the_cafe_approves(admin, rzp):
    old = on_autopay(admin, rzp); day = today() + timedelta(days=45)
    body = move(admin, day); assert body['result'] == 'needs_approval'
    new = rzp.subs['sub_2']
    start_at = datetime.combine(day, time(10), schedule.IST)
    assert new['start_at'] == int(start_at.timestamp()) and 'addons' not in new
    assert new['expire_by'] <= old.timestamp() - 3600
    waiting = body['schedule']
    assert waiting['pending']['link'] == 'https://rzp.io/i/sub_2'
    assert schedule.ist_date(datetime.fromisoformat(waiting['next_date'])) == schedule.ist_date(old)  # not moved yet
    assert rzp.cancelled == []
    approve(admin, rzp, 'sub_2')
    after = get(admin)
    assert rzp.cancelled == ['sub_1'] and after['pending'] is None and after['mode'] == 'autopay'
    assert schedule.ist_date(datetime.fromisoformat(after['next_date'])) == day
    webhook(admin, 'sub_1', 'subscription.cancelled')  # Razorpay's echo must not remove the new autopay's grace
    assert service._as_utc(subscription().current_period_end) == start_at + autopay.grace()
    rzp.charge('sub_2', 10000, start_at, start_at + timedelta(days=30)); webhook(admin, 'sub_2')
    assert service.paid_through(subscription()).timestamp() == int((start_at + timedelta(days=30)).timestamp())
    assert SubscriptionCheckout.query.filter_by(state='paid').count() == 2


def test_earlier_autopay_date_keeps_paid_days_until_the_debit(admin, rzp):
    old = on_autopay(admin, rzp); day = today() + timedelta(days=10)
    move(admin, day); approve(admin, rzp, 'sub_2')
    assert abs((service.paid_through(subscription()) - old).total_seconds()) < 2
    assert schedule.ist_date(datetime.fromisoformat(get(admin)['next_date'])) == day


def test_asking_again_replaces_the_link_and_withdraw_keeps_autopay(admin, rzp):
    on_autopay(admin, rzp)
    move(admin, today() + timedelta(days=45)); move(admin, today() + timedelta(days=50))
    assert rzp.cancelled == ['sub_2'] and get(admin)['pending']['link'].endswith('sub_3')
    response = admin.test_client().post(URL + '/withdraw', headers=KEY, json={})
    assert response.status_code == 200 and response.json['schedule']['pending'] is None
    assert rzp.cancelled == ['sub_2', 'sub_3'] and service.live_mandate(1).gateway_subscription_id == 'sub_1'
    assert admin.test_client().post(URL + '/withdraw', headers=KEY, json={}).status_code == 400
    # An old link approved anyway is stopped at Razorpay.
    rzp.subs['sub_3']['status'] = 'authenticated'; webhook(admin, 'sub_3')
    assert rzp.subs['sub_3']['status'] == 'cancelled' and service.live_mandate(1).gateway_subscription_id == 'sub_1'


def test_unapproved_change_ends_when_the_old_autopay_debits_or_it_expires(admin, rzp):
    old = on_autopay(admin, rzp)
    move(admin, today() + timedelta(days=45))
    rzp.charge('sub_1', 10000, old, old + timedelta(days=30)); webhook(admin, 'sub_1')
    assert rzp.cancelled == ['sub_2'] and get(admin)['pending'] is None
    move(admin, today() + timedelta(days=80))
    rzp.subs['sub_3']['status'] = 'expired'; webhook(admin, 'sub_3')
    assert get(admin)['pending'] is None and service.live_mandate(1).gateway_subscription_id == 'sub_1'
    assert service._as_utc(subscription().current_period_end) > service.paid_through(subscription())
    move(admin, today() + timedelta(days=81))


def test_autopay_refuses_dates_the_cafe_cannot_approve_in_time(admin, rzp):
    on_autopay(admin, rzp)
    move(admin, today(), 400)
    rzp.subs['sub_1']['charge_at'] = int((service.utcnow() + timedelta(minutes=90)).timestamp())
    assert 'too soon' in move(admin, today() + timedelta(days=20), 400)['message']
    rzp.subs['sub_1']['status'] = 'pending'
    assert 'retrying' in move(admin, today() + timedelta(days=20), 400)['message']


def test_razorpay_failure_moves_nothing(admin, rzp, monkeypatch):
    on_autopay(admin, rzp)
    def boom(data): raise RuntimeError('gateway secret detail')
    monkeypatch.setattr(autopay.gateway, 'create_subscription', boom)
    body = move(admin, today() + timedelta(days=45), 422)
    assert 'secret' not in body['message'] and get(admin)['pending'] is None
    assert SubscriptionMandate.query.count() == 1


# --- plans that are no longer sold ---------------------------------------------------------

def status(app):
    return app.test_client().get('/api/vendors/1/subscription/status', headers=auth(app)).json


def keep(app, choice='keep'):
    return app.test_client().post('/api/vendors/1/subscription/plan-choice', headers=auth(app), json={'choice': choice})


def test_cafe_on_an_old_plan_is_asked_once(plans):
    base = Package.query.filter_by(code='base').one(); features = dict(base.features)
    base.features = {k: v for k, v in features.items() if k != 'legacy'}; db.session.commit()
    buy(plans, 'base')
    assert status(plans)['plan_notice'] is None and keep(plans).status_code == 400
    base.features = features; db.session.commit()  # discontinued
    notice = status(plans)['plan_notice']
    assert notice['can_keep'] and not notice['kept'] and notice['recurring_paise'] == 10000 and notice['autopay'] is False
    assert keep(plans, 'other').status_code == 400
    assert keep(plans).json['plan_notice']['kept'] is True and status(plans)['plan_notice']['kept'] is True
    buy(plans, 'base')  # renewing keeps the answer
    assert status(plans)['plan_notice']['kept'] is True
    base.active = False; db.session.commit()  # withdrawn completely: ask again, keeping is not possible
    notice = status(plans)['plan_notice']
    assert notice['can_keep'] is False and notice['kept'] is False and keep(plans).status_code == 400
    buy(plans, 'hash_growth')
    assert status(plans)['plan_notice'] is None


def test_a_plan_given_to_a_date_ends_that_day_in_india(admin):
    day = today() + timedelta(days=30)
    response = admin.test_client().post('/api/vendors/1/subscription/change', headers=KEY, json={
        'package_code': 'base', 'period_start': str(today()), 'period_end': str(day), 'unit_amount': 999})
    assert response.status_code == 200, response.json
    assert response.json['period_end'][:10] == str(day)
    assert schedule.ist_date(datetime.fromisoformat(get(admin)['next_date'])) == day
