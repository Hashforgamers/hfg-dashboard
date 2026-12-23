"""Super admin: when a cafe is charged next, and moving that date.

* No autopay: nothing is debited by itself. The date is when the paid period ends, so moving
  it is a change to our own records and applies at once.
* Autopay on: Razorpay holds the date. It does not let anyone edit a UPI or bank mandate, or
  the date of a card one, so the cafe has to approve a replacement that starts on the new date.
  The old autopay keeps running until the cafe approves, and is cancelled when it does
  (subscription_autopay._supersede), so a cafe is never left without one or charged by both.
"""
from datetime import date, datetime, time, timedelta, timezone
from uuid import uuid4

from flask import current_app

from app.extension.extensions import db
from app.models.subscription import Subscription, SubscriptionStatus
from app.models.subscription_checkout import SubscriptionCheckout
from app.models.subscription_mandate import SubscriptionMandate
from app.models.vendor import Vendor
from app.services import razorpay_service as gateway
from app.services import subscription_autopay as autopay
from app.services import subscription_commerce as commerce
from app.services import subscription_discount as discounts
from app.services.subscription_service import _as_utc

IST = timezone(timedelta(hours=5, minutes=30))
MAX_DAYS = 366
CHARGE_TIME = time(10, 0)               # debits start at 10 AM IST on the chosen day
APPROVAL_MARGIN = timedelta(hours=1)    # approval closes this long before either debit
CHECKOUT_IDLE = timedelta(hours=1)      # an unpaid checkout older than this is not in use


def _iso(value):
    return _as_utc(value).isoformat() if value else None


def ist_date(value):
    return _as_utc(value).astimezone(IST).date()


def _label(value):
    day = value if type(value) is date else ist_date(value)
    return f'{day.day} {day:%b %Y}'


def open_subscription(vendor_id):
    """The cafe's open plan, even if its paid period has just run out."""
    return (Subscription.query.filter_by(vendor_id=vendor_id).filter(Subscription.status.in_(autopay.OPEN))
            .order_by(Subscription.current_period_end.desc()).first())


def pending_request(vendor_id):
    """A date change the cafe has not approved yet, as (checkout, mandate)."""
    rows = (SubscriptionCheckout.query.filter_by(vendor_id=vendor_id, state='mandate_pending')
            .order_by(SubscriptionCheckout.created_at.desc()).all())
    for row in rows:
        limit = (row.snapshot.get('reschedule') or {}).get('approve_by')
        if limit and commerce.billing_datetime(limit) > commerce.utcnow():
            return row, autopay.mandate_for_checkout(row.id)
    return None, None


def _next_charge(mandate, sub):
    return mandate.charge_at or (mandate.start_at if mandate.status == 'authenticated' else None) \
        or (commerce.paid_through(sub) if sub else None)


def view(vendor_id):
    sub = open_subscription(vendor_id)
    mandate = commerce.live_mandate(vendor_id)
    row, request = pending_request(vendor_id)
    terms = commerce.terms(sub) if sub else {}
    amount = int(mandate.amount_paise) if mandate else commerce.next_amount(sub) if sub else 0
    if mandate:
        mode, when = 'autopay', _next_charge(mandate, sub)
    elif sub:
        mode, when = 'manual' if amount else 'free', commerce.paid_through(sub)
    else:
        mode, when = 'none', None
    return dict(
        mode=mode, next_date=_iso(when), amount_paise=amount,
        plan_name=(mandate.terms.get('package_name') if mandate else terms.get('package_name')),
        billing_cycle=mandate.billing_cycle if mandate else terms.get('billing_cycle'),
        payment_method=mandate.payment_method if mandate else None,
        autopay_status=mandate.status if mandate else None,
        paid_through=_iso(commerce.paid_through(sub)) if sub else None,
        access_until=_iso(sub.current_period_end) if sub else None,
        # autopay_waiting: autopay still debits another price than the one agreed, and no approval link is out.
        discount=dict(discounts.admin_view(vendor_id), autopay_waiting=bool(
            mandate and not row and discounts.charge(_agreed_terms(vendor_id, mandate)) != int(mandate.amount_paise))),
        plan_notice=commerce.plan_notice(vendor_id, sub) if sub else None,
        pending=dict(kind=row.snapshot['reschedule'].get('kind', 'date'), date=row.snapshot['period_start'], approve_by=row.snapshot['reschedule'].get('approve_by'),
                     link=request.short_url, amount_paise=int(request.amount_paise)) if row and request else None)


def parse_date(value):
    try:
        day = date.fromisoformat(value) if isinstance(value, str) and len(value) == 10 else None
    except ValueError:
        day = None
    if not day:
        raise ValueError('Choose a valid date')
    today = commerce.utcnow().astimezone(IST).date()
    if day < today:
        raise ValueError('The date cannot be in the past')
    if day > today + timedelta(days=MAX_DAYS):
        raise ValueError('Choose a date within the next 12 months')
    return day


def _clear_unfinished(vendor_id):
    """No checkout may be half paid while the period moves: it was priced against the old date.

    Drops earlier date requests and stale checkouts after confirming nothing was paid. Commits,
    so the caller must take the vendor lock again."""
    rows = (SubscriptionCheckout.query.filter_by(vendor_id=vendor_id)
            .filter(SubscriptionCheckout.state.in_(['ordered', 'mandate_pending'])).all())
    for row_id in [row.id for row in rows]:
        commerce.lock_vendor(vendor_id)
        row = SubscriptionCheckout.query.filter_by(id=row_id).populate_existing().one()
        if row.state not in ('ordered', 'mandate_pending'):
            continue
        if not row.snapshot.get('reschedule') and commerce.utcnow() - _as_utc(row.created_at) < CHECKOUT_IDLE:
            raise ValueError('The cafe is paying for a plan right now. Try again after it finishes or cancels that payment.')
        if row.state == 'ordered':
            paid = next((p for p in gateway.get_order_payments(row.order_id) if p.get('status') == 'captured'), None)
            if paid:
                commerce.activate(row, paid)
                continue
        else:
            mandate = autopay.mandate_for_checkout(row.id)
            if mandate:
                autopay.sync(mandate)
                commerce.lock_vendor(vendor_id)
                row = SubscriptionCheckout.query.filter_by(id=row_id).populate_existing().one()
                if row.state != 'mandate_pending':
                    continue
        autopay.abandon(row)


def change(vendor_id, value, actor):
    """Move the next charge. Returns 'changed' or 'needs_approval'."""
    day = parse_date(value)
    commerce.lock_vendor(vendor_id)
    _clear_unfinished(vendor_id)
    commerce.lock_vendor(vendor_id)
    mandate = commerce.live_mandate(vendor_id)
    if mandate:
        autopay.sync(mandate)  # use Razorpay's own date, not our last copy
        commerce.lock_vendor(vendor_id)
        mandate = commerce.live_mandate(vendor_id)
    sub = open_subscription(vendor_id)
    if not sub:
        raise ValueError('This cafe has no active plan. Give it a plan first.')
    if mandate:
        _request_approval(vendor_id, sub, mandate, actor, day=day)
        return 'needs_approval'
    _move_period(sub, day, actor)
    return 'changed'


def _move_period(sub, day, actor):
    current = commerce.paid_through(sub)
    if ist_date(current) == day:
        raise ValueError(f'The date is already {_label(day)}')
    # The cafe keeps access for the whole of the chosen day.
    end = datetime.combine(day, time(23, 59, 59), IST).astimezone(timezone.utc)
    if end <= _as_utc(sub.current_period_start):
        raise ValueError('The date must be after the plan started')
    saved = commerce.terms(sub)
    # Upgrades are priced per day of the cycle that was bought, so its length must not change.
    saved.setdefault('cycle_start', _as_utc(sub.current_period_start).isoformat())
    saved.setdefault('cycle_end', current.isoformat())
    saved['paid_through'] = end.isoformat()
    saved['date_changed'] = dict(at=commerce.utcnow().isoformat(), previous=current.isoformat())
    sub.commercial_terms = saved
    sub.current_period_end = end
    if sub.status == SubscriptionStatus.past_due:
        sub.status = SubscriptionStatus.active
    db.session.commit()
    current_app.logger.info('Cafe %s: %s moved the plan end from %s to %s', sub.vendor_id, actor, current, end)


def _agreed_terms(vendor_id, mandate):
    """The autopay's plan at today's deal: the current discount, else the one it was approved with."""
    terms = discounts.apply(vendor_id, mandate.terms)
    if 'discount' in terms or 'discount' not in mandate.terms:
        return terms
    approved = discounts.by_terms(mandate.terms)
    return dict(mandate.terms) if approved and discounts.remaining(approved) != 0 else terms


def _request_approval(vendor_id, sub, mandate, actor, day=None, start_at=None):
    """Ask the cafe to approve autopay again from a new day, or at a new price from start_at."""
    now = commerce.utcnow()
    if mandate.status == 'pending':
        raise ValueError('The last automatic debit failed and Razorpay is retrying it. Change the date after it is paid.')
    old_charge = _as_utc(_next_charge(mandate, sub))
    if day and ist_date(old_charge) == day:
        raise ValueError(f'The next deduction is already on {_label(day)}')
    if day:
        start_at = datetime.combine(day, CHARGE_TIME, IST).astimezone(timezone.utc)
    start_at = start_at or old_charge
    approve_by = min(start_at, old_charge) - APPROVAL_MARGIN
    if approve_by - now < APPROVAL_MARGIN:
        if day and start_at <= old_charge:
            raise ValueError('Choose a later date. The cafe needs time to approve it before the deduction.')
        raise ValueError(f'The next deduction is on {_label(old_charge)}, too soon for the cafe to approve a change. '
                         'Change the date after it, or turn off autopay.')
    terms = _agreed_terms(vendor_id, mandate)
    amount = discounts.charge(terms)
    end = commerce.add_cycle(start_at, mandate.billing_cycle)
    terms.update(cycle_start=start_at.isoformat(), cycle_end=end.isoformat(), billing_cycle=mandate.billing_cycle)
    vendor = db.session.get(Vendor, vendor_id)
    package_id = db.session.get(SubscriptionCheckout, mandate.checkout_id).package_id
    row = SubscriptionCheckout(
        id=str(uuid4()), vendor_id=vendor_id, package_id=package_id, state='preview', created_at=now, expires_at=approve_by,
        snapshot=dict(terms=terms, action='renew', cycle_changed=False, dropped_features=[],
                      amount_paise=amount, list_amount_paise=int(terms['recurring_paise']), currency='INR',
                      period_start=start_at.isoformat(), period_end=end.isoformat(),
                      base_subscription_id=sub.id, base_period_end=_as_utc(sub.current_period_end).isoformat(),
                      base_paid_through=commerce.paid_through(sub).isoformat(),
                      customer=dict(vendor_id=vendor_id, cafe_name=vendor.cafe_name if vendor else ''),
                      description=(f'Next deduction moved from {_label(old_charge)} to {_label(day)}' if day else 'New autopay price agreed with Hash'),
                      tax_note='Total payable as configured by Hash. No separate tax breakdown is applied.',
                      reschedule=dict(kind='date' if ist_date(start_at) != ist_date(old_charge) else 'price', from_date=old_charge.isoformat(), approve_by=approve_by.isoformat())))
    db.session.add(row)
    db.session.flush()
    autopay.start(row)
    current_app.logger.info('Cafe %s: %s asked to move the next debit from %s to %s', vendor_id, actor, old_charge, start_at)


def offer_price(vendor_id, actor):
    """Autopay keeps its old price until the cafe approves the discounted one. Asks for that.

    Returns False when there is nothing to approve."""
    commerce.lock_vendor(vendor_id)
    row, _ = pending_request(vendor_id)
    start_at = commerce.billing_datetime(row.snapshot['period_start']) if row else None  # keep a date already being asked for
    _clear_unfinished(vendor_id)
    commerce.lock_vendor(vendor_id)
    mandate = commerce.live_mandate(vendor_id)
    if mandate:
        autopay.sync(mandate)
        commerce.lock_vendor(vendor_id)
        mandate = commerce.live_mandate(vendor_id)
    sub = open_subscription(vendor_id)
    if start_at and mandate and sub and ist_date(start_at) == ist_date(_as_utc(_next_charge(mandate, sub))):
        start_at = None  # only the price was being asked for
    if not mandate or not sub or (not start_at and discounts.charge(_agreed_terms(vendor_id, mandate)) == int(mandate.amount_paise)):
        db.session.rollback()
        return False
    _request_approval(vendor_id, sub, mandate, actor, start_at=start_at)
    return True


def withdraw(vendor_id):
    """Drop a date request the cafe has not approved. The current autopay is untouched."""
    commerce.lock_vendor(vendor_id)
    row, mandate = pending_request(vendor_id)
    if not row:
        raise ValueError('There is no date change waiting for approval')
    autopay.sync(mandate)
    commerce.lock_vendor(vendor_id)
    row, _ = pending_request(vendor_id)
    if not row:
        raise ValueError('The cafe has just approved this change')
    autopay.abandon(row)
