"""Automatic renewals through Razorpay Subscriptions (UPI AutoPay, card or bank eMandate).

A purchase preview (subscription_commerce.preview) can be paid once with an order, or turned
into a Razorpay subscription here. Razorpay then debits the cafe every billing cycle and tells
us through webhooks; every captured debit extends the cafe's paid period and gets its own invoice.

* new      - no active plan: the first debit happens when the cafe authorises the mandate.
* renew    - same plan already active: the mandate starts when the paid period ends.
* upgrade  - bigger plan / more PCs: the prorated difference is charged upfront while
             authorising, the new price is debited from the current renewal date.

current_period_end = paid_through + retry grace while a mandate is live, so a cafe is not
locked during Razorpay's charge/retry window. Cancelling or a halted mandate removes the grace.
"""
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from dateutil.relativedelta import relativedelta
from flask import current_app

from app.extension.extensions import db
from app.models.subscription import Subscription, SubscriptionStatus
from app.models.subscription_checkout import SubscriptionCheckout
from app.models.subscription_mandate import SubscriptionMandate, SubscriptionGatewayPlan
from app.models.vendor import Vendor
from app.services import razorpay_service as gateway
from app.services import subscription_commerce as commerce
from app.services import subscription_discount as discounts
from app.services.subscription_service import get_active_subscription, _as_utc

LIVE = ('authenticated', 'active', 'pending')
ENDED = ('halted', 'cancelled', 'completed', 'expired')
OPEN = (SubscriptionStatus.active, SubscriptionStatus.trialing, SubscriptionStatus.past_due)
GATEWAY_PERIOD = {'monthly': ('monthly', 1), 'quarterly': ('monthly', 3), 'yearly': ('yearly', 1)}
# Five years of debits; the cafe can cancel at any time.
TOTAL_COUNT = {'monthly': 60, 'quarterly': 20, 'yearly': 5}


def utcnow():
    return commerce.utcnow()


def grace():
    hours = current_app.config.get('SUBSCRIPTION_AUTOPAY_GRACE_HOURS') or os.getenv('SUBSCRIPTION_AUTOPAY_GRACE_HOURS') or 72
    return timedelta(hours=int(hours))


def from_unix(value):
    return datetime.fromtimestamp(int(value), tz=timezone.utc) if value else None


def gateway_plan(terms):
    cycle = terms['billing_cycle']
    amount = discounts.charge(terms)
    key = f"{cycle}:{amount}:{terms['package_code']}:{terms['pc_limit']}"[:160]
    row = db.session.get(SubscriptionGatewayPlan, key)
    if row:
        return row.plan_id
    period, interval = GATEWAY_PERIOD[cycle]
    name = f"Hash {terms['package_name']} - {terms['pc_limit']} {commerce.station_word(terms)} ({cycle})"
    plan = gateway.create_plan(period, interval, amount, name,
                               notes={'package_code': terms['package_code'], 'billing_cycle': cycle})
    db.session.add(SubscriptionGatewayPlan(key=key, plan_id=plan['id'], billing_cycle=cycle,
                                           amount_paise=amount, created_at=utcnow()))
    db.session.flush()
    return plan['id']


def mandate_for_checkout(checkout_id):
    return SubscriptionMandate.query.filter_by(checkout_id=checkout_id).populate_existing().first()


def abandon(row):
    """Give up an unfinished checkout so the cafe can choose again. Caller holds the vendor lock."""
    if row.state not in ('preview', 'ordered', 'mandate_pending'):
        raise ValueError('Only an unfinished purchase can be cancelled')
    mandate = mandate_for_checkout(row.id)
    if mandate and mandate.status == 'created':
        try:
            gateway.cancel_subscription(mandate.gateway_subscription_id)
        except Exception as error:  # already expired/cancelled at Razorpay
            current_app.logger.warning('Cancel of unauthorised mandate %s failed: %s', mandate.gateway_subscription_id, error)
        mandate.status = 'cancelled'; mandate.cancelled_at = utcnow(); mandate.updated_at = utcnow()
    elif mandate and mandate.status != 'cancelled':
        raise ValueError('Autopay is already authorised for this purchase')
    row.state = 'abandoned'
    db.session.commit()
    return row


def start(row):
    """Create (or resume) the Razorpay subscription for an accepted preview. Caller holds the vendor lock."""
    mandate = mandate_for_checkout(row.id)
    if mandate:
        if mandate.status == 'created' and row.state == 'mandate_pending':
            return mandate
        raise ValueError('Autopay was already set up for this purchase')
    if row.state != 'preview':
        raise ValueError('This purchase can no longer be paid. Review a fresh preview.')
    if _as_utc(row.expires_at) <= utcnow():
        raise ValueError('Preview expired; review a fresh preview')
    current = commerce.check_base(row)
    pending = (SubscriptionCheckout.query.filter_by(vendor_id=row.vendor_id)
               .filter(SubscriptionCheckout.state.in_(['ordered', 'mandate_pending']))
               .filter(SubscriptionCheckout.id != row.id).first())
    if pending:
        raise ValueError('A payment is pending. Finish or cancel it before starting another purchase.')
    snapshot = row.snapshot
    terms = snapshot['terms']
    action = snapshot['action']
    if action not in ('new', 'renew', 'upgrade'):
        raise ValueError('Autopay is not available for this purchase')
    if discounts.charge(terms) < 100:
        raise ValueError('Autopay is only available for paid plans')
    if action != 'new' and not current:
        raise ValueError('Subscription changed since this preview. Generate a new preview.')
    count = TOTAL_COUNT[terms['billing_cycle']]
    discount = discounts.by_terms(terms)
    if discount and discounts.remaining(discount) is not None:
        # Razorpay cannot raise the price by itself, so autopay ends with the discount.
        left = discounts.remaining(discount)
        if left < 1:
            raise ValueError('This discount has ended. Review a fresh preview.')
        if left == 1 and not commerce.live_mandate(row.vendor_id):
            raise ValueError('This discount is for one payment. Pay once, then turn on autopay at the regular price.')
        count = min(count, left)
    now = utcnow()
    cycle = terms['billing_cycle']
    payload = {
        'plan_id': gateway_plan(terms),
        'total_count': count,
        'quantity': 1,
        'customer_notify': 1,
        'notes': {'purpose': 'subscription_autopay', 'checkout_id': row.id, 'vendor_id': str(row.vendor_id)},
    }
    start_at = None
    upfront = 0
    if action != 'new':
        # Debits continue from the end of the period already paid for.
        start_at = max(commerce.paid_through(current), now + timedelta(minutes=30))
        if snapshot.get('reschedule'):
            # Hash moved the date (subscription_schedule): start there, and close the approval
            # before the current autopay debits so the cafe can never pay twice.
            start_at = commerce.billing_datetime(snapshot['period_start'])
            payload['expire_by'] = int(commerce.billing_datetime(snapshot['reschedule']['approve_by']).timestamp())
        payload['start_at'] = int(start_at.timestamp())
        if action == 'upgrade':
            upfront = int(snapshot['amount_paise'])
            payload['addons'] = [{'item': {'name': 'Prorated upgrade until renewal', 'amount': upfront, 'currency': 'INR'}}]
    created = gateway.create_subscription(payload)
    mandate = SubscriptionMandate(
        id=str(uuid4()), vendor_id=row.vendor_id, checkout_id=row.id,
        subscription_id=current.id if current else None,
        gateway_subscription_id=created['id'], gateway_plan_id=payload['plan_id'],
        kind=action, status=created.get('status') or 'created', billing_cycle=cycle,
        amount_paise=discounts.charge(terms), upfront_paise=upfront, terms=terms,
        start_at=start_at, short_url=created.get('short_url'), created_at=now, updated_at=now)
    db.session.add(mandate)
    row.state = 'mandate_pending'
    db.session.commit()
    return mandate


def _receipt(mandate, sub, payment, period_start, period_end, description, error=None):
    now = utcnow()
    vendor = db.session.get(Vendor, mandate.vendor_id)
    snapshot = dict(terms=mandate.terms, action='autopay_renewal', amount_paise=int(payment['amount']), currency='INR',
                    list_amount_paise=int(mandate.terms.get('recurring_paise') or payment['amount']),
                    period_start=period_start.isoformat(), period_end=period_end.isoformat(),
                    base_subscription_id=sub.id if sub else None, base_period_end=None,
                    customer=dict(vendor_id=mandate.vendor_id, cafe_name=vendor.cafe_name if vendor else ''),
                    description=description, autopay_id=mandate.gateway_subscription_id,
                    tax_note='Total payable as configured by Hash. No separate tax breakdown is applied.')
    if error:
        snapshot['activation_error'] = error
    row = SubscriptionCheckout(id=str(uuid4()), vendor_id=mandate.vendor_id, package_id=_package_id(mandate),
                               subscription_id=sub.id if sub and not error else None, payment_id=payment['id'],
                               state='paid_unapplied' if error else 'paid', snapshot=snapshot,
                               created_at=now, expires_at=now, paid_at=now)
    db.session.add(row)
    return row


def _package_id(mandate):
    return db.session.get(SubscriptionCheckout, mandate.checkout_id).package_id


def _extend(sub, mandate, period_start, period_end):
    saved = discounts.strip(commerce.terms(sub))
    paid = max(commerce.paid_through(sub), period_end)
    messages = commerce.renewed_messages(saved, sub.package)
    saved.update(mandate.terms)
    saved['whatsapp_messages'] = max(messages, commerce.included_messages(mandate.terms))
    saved['paid_through'] = paid.isoformat()
    saved['cycle_start'] = period_start.isoformat()
    saved['cycle_end'] = paid.isoformat()
    sub.commercial_terms = saved
    sub.current_period_end = paid + grace()
    sub.status = SubscriptionStatus.active
    sub.cancel_at_period_end = False


def apply_charge(mandate, payment, period_start, period_end):
    """Record one captured recurring debit. Idempotent by payment id; caller holds the vendor lock."""
    now = utcnow()
    checkout = db.session.get(SubscriptionCheckout, mandate.checkout_id)
    if int(payment['amount']) != int(mandate.amount_paise):
        _receipt(mandate, None, payment, period_start, period_end, 'Automatic renewal',
                 error='Debited amount does not match the autopay plan; Hash will review it')
        return
    sub = db.session.get(Subscription, mandate.subscription_id) if mandate.subscription_id else None
    if sub is None:
        # First debit of a brand-new plan.
        for old in Subscription.query.filter_by(vendor_id=mandate.vendor_id).filter(Subscription.status.in_(OPEN)).all():
            old.status = SubscriptionStatus.expired; old.canceled_at = now
            if old.current_period_end > now: old.current_period_end = now
        db.session.flush()
        sub = Subscription(vendor_id=mandate.vendor_id, package_id=checkout.package_id, status=SubscriptionStatus.active,
                           current_period_start=min(period_start, now), current_period_end=period_end,
                           unit_amount=int(payment['amount']) / 100, currency='INR',
                           external_ref=mandate.gateway_subscription_id,
                           commercial_terms=dict(mandate.terms, paid_through=period_end.isoformat(),
                                                 cycle_start=period_start.isoformat(), cycle_end=period_end.isoformat()))
        db.session.add(sub); db.session.flush()
        mandate.subscription_id = sub.id
    else:
        other = (Subscription.query.filter_by(vendor_id=mandate.vendor_id).filter(Subscription.status.in_(OPEN))
                 .filter(Subscription.id != sub.id).first())
        if other:
            _receipt(mandate, sub, payment, period_start, period_end, 'Automatic renewal',
                     error='The plan was changed by Hash while autopay was on; Hash will review this debit')
            return
    _extend(sub, mandate, period_start, period_end)
    discounts.consume(mandate.terms)
    sub.unit_amount = int(payment['amount']) / 100
    if checkout.state in ('mandate_pending', 'mandate') and mandate.kind in ('new', 'renew'):
        # The purchase the cafe reviewed becomes the invoice for its first debit.
        checkout.state = 'paid'; checkout.payment_id = payment['id']; checkout.paid_at = now
        checkout.subscription_id = sub.id
        checkout.snapshot = dict(checkout.snapshot, period_start=period_start.isoformat(), period_end=period_end.isoformat(),
                                 description='First automatic debit; renews every cycle until cancelled',
                                 autopay_id=mandate.gateway_subscription_id)
    else:
        _receipt(mandate, sub, payment, period_start, period_end, 'Automatic renewal (autopay)')


def apply_upfront(mandate, payment):
    checkout = db.session.get(SubscriptionCheckout, mandate.checkout_id)
    result = commerce.activate(checkout, payment, order_bound=False)
    mandate.upfront_applied = True
    if result.state == 'paid':
        mandate.subscription_id = result.subscription_id


def _supersede(mandate):
    """Once a new mandate is authorised, older ones must never debit again."""
    for old in (SubscriptionMandate.query.filter_by(vendor_id=mandate.vendor_id)
                .filter(SubscriptionMandate.id != mandate.id)
                .filter(SubscriptionMandate.status.in_(('created',) + LIVE)).all()):
        try:
            gateway.cancel_subscription(old.gateway_subscription_id)
        except Exception as error:
            current_app.logger.error('Could not cancel superseded mandate %s: %s', old.gateway_subscription_id, error)
            old.last_error = 'Cancel at Razorpay failed; cancel it from the Razorpay dashboard'
        old.status = 'cancelled'; old.cancelled_at = utcnow(); old.updated_at = utcnow()
        old_checkout = db.session.get(SubscriptionCheckout, old.checkout_id)
        if old_checkout and old_checkout.state in ('mandate_pending', 'mandate'):
            old_checkout.state = 'abandoned'


def _drop_reschedules(mandate):
    """The current autopay has debited, so a date change nobody approved is out of date."""
    rows = SubscriptionCheckout.query.filter_by(vendor_id=mandate.vendor_id, state='mandate_pending').all()
    for row in rows:
        other = mandate_for_checkout(row.id)
        if not row.snapshot.get('reschedule') or not other or other.id == mandate.id:
            continue
        try:
            gateway.cancel_subscription(other.gateway_subscription_id)
        except Exception as error:  # usually already expired at Razorpay
            current_app.logger.warning('Cancel of outdated date change %s failed: %s', other.gateway_subscription_id, error)
        other.status = 'cancelled'; other.cancelled_at = utcnow(); other.updated_at = utcnow()
        row.state = 'abandoned'


def _stop_access_extension(mandate):
    live = commerce.live_mandate(mandate.vendor_id)
    if live and live.id != mandate.id and live.subscription_id == mandate.subscription_id:
        return  # replaced by another autopay on the same plan, which keeps the access
    sub = db.session.get(Subscription, mandate.subscription_id) if mandate.subscription_id else None
    if not sub or sub.status not in OPEN:
        return
    now = utcnow()
    paid = commerce.paid_through(sub)
    sub.current_period_end = paid if paid > now else now
    sub.cancel_at_period_end = True


def _apply_reschedule(mandate):
    """The cafe approved a later date: keep its access until the debit on that date."""
    checkout = db.session.get(SubscriptionCheckout, mandate.checkout_id)
    sub = db.session.get(Subscription, mandate.subscription_id) if mandate.subscription_id else None
    if not checkout or not checkout.snapshot.get('reschedule') or not sub or sub.status not in OPEN:
        return
    start_at = _as_utc(mandate.start_at)
    if start_at > commerce.paid_through(sub):
        sub.commercial_terms = dict(commerce.terms(sub), paid_through=start_at.isoformat())


def sync(mandate, entity=None):
    """Pull the Razorpay subscription and its paid invoices, then apply them. Caller holds the vendor lock."""
    entity = entity or gateway.fetch_subscription(mandate.gateway_subscription_id)
    previous = mandate.status
    status = entity.get('status') or previous
    if previous == 'cancelled' and status in ('created',) + LIVE:
        if status in LIVE:
            # Our cancel never reached Razorpay and the cafe approved the old link since.
            gateway.cancel_subscription(mandate.gateway_subscription_id)
        status = 'cancelled'  # we cancelled locally; Razorpay will catch up
    now = utcnow()
    mandate.status = status
    mandate.current_start = from_unix(entity.get('current_start')) or mandate.current_start
    mandate.current_end = from_unix(entity.get('current_end')) or mandate.current_end
    mandate.charge_at = from_unix(entity.get('charge_at'))
    mandate.paid_count = int(entity.get('paid_count') or 0)
    mandate.payment_method = entity.get('payment_method') or mandate.payment_method
    mandate.updated_at = now
    if status in LIVE + ('halted', 'completed') and not mandate.authorized_at:
        mandate.authorized_at = now
        _supersede(mandate)
        _apply_reschedule(mandate)
    checkout = db.session.get(SubscriptionCheckout, mandate.checkout_id)

    if status != 'created':
        invoices = sorted(gateway.get_subscription_invoices(mandate.gateway_subscription_id),
                          key=lambda item: item.get('created_at') or 0)
        for invoice in invoices:
            payment_id = invoice.get('payment_id')
            if invoice.get('status') != 'paid' or not payment_id:
                continue
            if SubscriptionCheckout.query.filter_by(payment_id=payment_id).first():
                continue
            payment = gateway.get_payment_details(payment_id)
            if payment.get('status') != 'captured' or payment.get('currency') != 'INR':
                continue
            if mandate.kind == 'upgrade' and not mandate.upfront_applied and int(payment['amount']) == int(mandate.upfront_paise):
                apply_upfront(mandate, payment)
                db.session.flush()
                continue
            period_start = from_unix(invoice.get('billing_start')) or mandate.current_start or now
            period_end = from_unix(invoice.get('billing_end')) or mandate.current_end \
                or period_start + relativedelta(months=commerce.CYCLES[mandate.billing_cycle])
            apply_charge(mandate, payment, period_start, period_end)
            _drop_reschedules(mandate)
            db.session.flush()

    sub = db.session.get(Subscription, mandate.subscription_id) if mandate.subscription_id else None
    if status in LIVE and sub and sub.status in OPEN:
        # Keep access through Razorpay's debit and retry window.
        wanted = commerce.paid_through(sub) + grace()
        if _as_utc(sub.current_period_end) < wanted:
            sub.current_period_end = wanted
        saved = commerce.terms(sub)
        saved.setdefault('paid_through', commerce.paid_through(sub).isoformat())
        sub.commercial_terms = saved
        sub.status = SubscriptionStatus.past_due if status == 'pending' else SubscriptionStatus.active
        sub.cancel_at_period_end = False
    if status in ENDED:
        _stop_access_extension(mandate)
    if checkout and checkout.state == 'mandate_pending' and status in ('expired', 'cancelled'):
        checkout.state = 'abandoned'  # never authorised; do not block the next purchase
    if checkout and checkout.state == 'mandate_pending' and status in LIVE:
        checkout.state = 'mandate'  # authorised; first debit / upgrade charge recorded separately
    if status == 'pending':
        mandate.last_error = 'The last automatic debit failed. Razorpay will retry it.'
    elif status == 'halted':
        mandate.last_error = 'Automatic debits stopped after repeated failures.'
    elif status == 'completed' and mandate.terms.get('discount'):
        mandate.last_error = 'Your discounted payments are complete, so autopay has ended. Turn it on again to renew at the regular price.'
    elif status in ('active', 'authenticated'):
        mandate.last_error = None
    db.session.commit()
    return mandate


def cancel(vendor_id):
    """Stop future debits now. Access continues until the end of the paid period."""
    mandate = commerce.live_mandate(vendor_id)
    if not mandate:
        raise ValueError('Autopay is not on')
    gateway.cancel_subscription(mandate.gateway_subscription_id)
    mandate.status = 'cancelled'; mandate.cancelled_at = utcnow(); mandate.updated_at = utcnow()
    _stop_access_extension(mandate)
    db.session.commit()
    return mandate


def latest(vendor_id):
    return (SubscriptionMandate.query.filter_by(vendor_id=vendor_id)
            .filter(SubscriptionMandate.status != 'created')
            .order_by(SubscriptionMandate.created_at.desc()).first())


def public(mandate):
    if not mandate:
        return None
    iso = lambda value: _as_utc(value).isoformat() if value else None
    sub = db.session.get(Subscription, mandate.subscription_id) if mandate.subscription_id else None
    next_charge = mandate.charge_at or (mandate.start_at if mandate.status in ('created', 'authenticated') else None)
    return dict(id=mandate.id, checkout_id=mandate.checkout_id, gateway_subscription_id=mandate.gateway_subscription_id,
                status=mandate.status, kind=mandate.kind, live=mandate.status in LIVE,
                billing_cycle=mandate.billing_cycle, amount_paise=int(mandate.amount_paise),
                upfront_paise=int(mandate.upfront_paise or 0), package_name=mandate.terms.get('package_name'),
                pc_limit=mandate.terms.get('pc_limit'), payment_method=mandate.payment_method,
                next_charge_at=iso(next_charge) if mandate.status in LIVE + ('created',) else None,
                paid_through=commerce.paid_through(sub).isoformat() if sub else None,
                paid_count=mandate.paid_count, short_url=mandate.short_url if mandate.status == 'created' else None,
                message=mandate.last_error, authorized_at=iso(mandate.authorized_at), cancelled_at=iso(mandate.cancelled_at))


def handle_webhook(data):
    """subscription.* events. Returns True when the event was for a known mandate."""
    entity = ((data.get('payload') or {}).get('subscription') or {}).get('entity') or {}
    if not entity.get('id'):
        return False
    mandate = SubscriptionMandate.query.filter_by(gateway_subscription_id=entity['id']).first()
    if not mandate:
        return False
    commerce.lock_vendor(mandate.vendor_id)
    mandate = SubscriptionMandate.query.filter_by(id=mandate.id).populate_existing().one()
    # Always refetch: webhooks can arrive out of order.
    sync(mandate)
    return True
