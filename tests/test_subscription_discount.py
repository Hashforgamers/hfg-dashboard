"""Sales discounts: price at checkout, on autopay and on the invoice, and how long they last."""
from datetime import datetime, timedelta
import pytest
from test_subscription_checkout import app, auth, db, Package, Subscription
from test_subscription_commerce import commerce, preview, pay, finish
from test_subscription_autopay import Razorpay, rzp, start, webhook, subscription
from test_subscription_schedule import KEY, admin, approve, get, move, on_autopay, today
from app.controllers import subscription_commerce_controller as routes
from app.models.subscription_discount import SubscriptionDiscount
from app.models.subscription_mandate import SubscriptionMandate
from app.services import subscription_commerce as service
from app.services import subscription_schedule as schedule

URL = '/api/admin/subscriptions/cafes/1/discount'


@pytest.fixture(autouse=True)
def table(admin):
    db.metadata.create_all(db.engine, tables=[SubscriptionDiscount.__table__])


def give(app, status=200, **data):
    body = dict(dict(kind='percent', percent=20, payments=3, reason='Agreed on call', actor='Asha'), **data)
    response = app.test_client().post(URL, headers=KEY, json=body)
    assert response.status_code == status, response.json
    return response.json


def buy_once(app, number):
    routes.gateway.create_order.return_value = {'id': f'order_{number}'}
    quote = preview(app)
    assert pay(app, quote).status_code == 200
    routes.gateway.get_order_payments.return_value = [dict(id=f'pay_{number}', order_id=f'order_{number}', amount=quote['amount_paise'],
                                                           currency='INR', status='captured')]
    response = app.test_client().post(f'/api/vendors/1/subscription/purchases/{quote["id"]}/reconcile', headers=auth(app))
    assert response.status_code == 200, response.json
    return quote


def invoice(app, quote):
    return app.test_client().get(f'/api/vendors/1/subscription/purchases/{quote["id"]}/invoice', headers=auth(app)).data.decode()


def test_percent_is_charged_for_the_agreed_payments_only(admin):
    assert admin.test_client().post(URL, json={}).status_code == 401
    give(admin, payments=2)
    first = buy_once(admin, 1)
    assert (first['amount_paise'], first['list_amount_paise'], first['terms']['recurring_paise']) == (8000, 10000, 10000)
    assert 'Agreed' not in str(first) and 'Asha' not in str(first)
    page = invoice(admin, first)
    assert 'Regular price (INR)' in page and '-20.00' in page and '80.00' in page
    assert get(admin)['amount_paise'] == 8000 and get(admin)['discount']['current']['used_payments'] == 1
    assert buy_once(admin, 2)['amount_paise'] == 8000
    after = get(admin)
    assert after['amount_paise'] == 10000 and after['discount']['current'] is None
    assert after['discount']['history'][0]['created_by'] == 'Asha'
    third = buy_once(admin, 3)
    assert third['amount_paise'] == 10000 and 'Regular price' not in invoice(admin, third)
    assert 'discount' not in subscription().commercial_terms and 'discounted_paise' not in subscription().commercial_terms


def test_fixed_price_is_for_one_plan_and_keeps_extra_pcs(admin):
    give(admin, kind='fixed', percent=None, price=60, package_code='base', billing_cycle='monthly', payments=None)
    assert preview(admin)['amount_paise'] == 6000
    extra = preview(admin, extra=1)
    assert extra['list_amount_paise'] - extra['amount_paise'] == 4000
    assert 'discount' not in preview(admin, cycle='yearly')['terms']


@pytest.mark.parametrize('data', [dict(percent=0), dict(percent=96), dict(percent='x'), dict(percent=None), dict(percent='NaN'), dict(payments=0),
                                  dict(payments=1.5), dict(payments=True), dict(reason=' '), dict(kind='free'), dict(package_code='nope'), dict(billing_cycle='weekly'),
                                  dict(kind='fixed', price=50), dict(kind='fixed', price=100, package_code='base', billing_cycle='monthly'),
                                  dict(kind='fixed', price=0, package_code='base', billing_cycle='monthly')])
def test_rejects_bad_discounts(admin, data):
    give(admin, 400, **data)
    assert SubscriptionDiscount.query.count() == 0


def test_new_autopay_uses_the_price_and_ends_with_the_discount(admin, rzp):
    give(admin, payments=2)
    start(admin, preview(admin))
    assert rzp.plans[-1]['amount'] == 8000 and rzp.subs['sub_1']['total_count'] == 2
    now = service.utcnow(); end = now + timedelta(days=30)
    rzp.charge('sub_1', 8000, now, end); webhook(admin, 'sub_1'); webhook(admin, 'sub_1')
    assert get(admin)['discount']['current']['used_payments'] == 1
    rzp.charge('sub_1', 8000, end, end + timedelta(days=30), status='completed'); webhook(admin, 'sub_1')
    after = get(admin)
    assert after['mode'] == 'manual' and after['amount_paise'] == 10000 and after['discount']['current'] is None
    status = admin.test_client().get('/api/vendors/1/subscription/', headers=auth(admin)).json
    assert 'regular price' in status['autopay']['message'] and status['next_amount_paise'] == 10000 and status['discount'] is None
    start(admin, preview(admin))
    assert rzp.plans[-1]['amount'] == 10000 and rzp.subs['sub_2']['total_count'] == 60


def test_one_discounted_payment_is_paid_once(admin, rzp):
    give(admin, payments=1)
    quote = preview(admin); assert quote['terms']['discount']['autopay'] is False
    response = admin.test_client().post(f'/api/vendors/1/subscription/purchases/{quote["id"]}/autopay', headers=auth(admin))
    assert response.status_code == 400 and 'Pay once' in str(response.json) and rzp.subs == {}


def test_running_autopay_changes_price_after_approval(admin, rzp):
    old = on_autopay(admin, rzp)
    body = give(admin)
    assert body['result'] == 'needs_approval' and body['schedule']['amount_paise'] == 10000
    pending = body['schedule']['pending']
    assert pending['kind'] == 'price' and pending['amount_paise'] == 8000
    assert rzp.subs['sub_2']['start_at'] == int(old.timestamp()) and rzp.subs['sub_2']['total_count'] == 3
    assert admin.test_client().post(URL + '/remove', headers=KEY, json={}).status_code == 400  # link still out
    approve(admin, rzp, 'sub_2')
    assert rzp.cancelled == ['sub_1'] and get(admin)['amount_paise'] == 8000
    rzp.charge('sub_2', 8000, old, old + timedelta(days=30)); webhook(admin, 'sub_2')
    assert get(admin)['discount']['current']['payments_left'] == 2
    # Removing it later leaves the approved autopay alone, also when its date moves.
    assert admin.test_client().post(URL + '/remove', headers=KEY, json={'actor': 'Ravi'}).status_code == 200
    assert get(admin)['amount_paise'] == 8000 and get(admin)['discount']['history'][0]['ended_by'] == 'Ravi'
    assert move(admin, today() + timedelta(days=80))['schedule']['pending']['amount_paise'] == 8000
    assert rzp.subs['sub_3']['total_count'] == 2


def test_a_date_already_asked_for_is_kept(admin, rzp):
    on_autopay(admin, rzp); day = today() + timedelta(days=45)
    move(admin, day)
    pending = give(admin)['schedule']['pending']
    assert schedule.ist_date(datetime.fromisoformat(pending['date'])) == day and pending['amount_paise'] == 8000
    give(admin, percent=50)
    assert get(admin)['pending']['amount_paise'] == 5000 and SubscriptionDiscount.query.filter_by(active=True).count() == 1


def test_saved_even_if_the_link_cannot_be_made(admin, rzp, monkeypatch):
    on_autopay(admin, rzp)
    real = schedule.autopay.gateway.create_subscription
    monkeypatch.setattr(schedule.autopay.gateway, 'create_subscription', lambda data: (_ for _ in ()).throw(RuntimeError('down')))
    body = give(admin)
    assert body['result'] == 'saved' and 'Razorpay' in body['note'] and body['schedule']['discount']['current']
    assert body['schedule']['pending'] is None and body['schedule']['discount']['autopay_waiting'] is True
    monkeypatch.setattr(schedule.autopay.gateway, 'create_subscription', real)
    response = admin.test_client().post(URL + '/approval', headers=KEY, json={})
    assert response.json['result'] == 'needs_approval' and get(admin)['discount']['autopay_waiting'] is False


def test_upgrade_gets_the_same_share_off_and_uses_no_payment(admin):
    buy_once(admin, 1); give(admin)
    quote = preview(admin, extra=1)
    assert quote['action'] == 'upgrade' and abs(quote['amount_paise'] - quote['list_amount_paise'] * 0.8) <= 1
    routes.gateway.create_order.return_value = {'id': 'order_new'}
    pay(admin, quote); finish(admin, quote)
    assert get(admin)['discount']['current']['used_payments'] == 0
    assert subscription().commercial_terms['recurring_paise'] == quote['terms']['recurring_paise']


def test_checkout_works_before_the_sql_is_run(admin):
    SubscriptionDiscount.__table__.drop(db.engine)
    admin.extensions.pop('subscription_discounts_ready', None)
    assert preview(admin)['amount_paise'] == 10000 and get(admin)['discount']['ready'] is False
    assert 'sql/' in give(admin, 400)['message']
