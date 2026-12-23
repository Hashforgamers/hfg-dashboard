"""Sales discounts: a % off or a fixed plan price for one cafe, for a number of payments.

terms['recurring_paise'] stays the catalog price everywhere, so renewals, upgrades and PC
add-ons keep comparing like with like. A discounted purchase adds terms['discounted_paise']
(what is really charged each period) and terms['discount'] (which discount, for counting).
"""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from uuid import uuid4

from flask import current_app
from sqlalchemy import inspect

from app.extension.extensions import db
from app.models.package import Package
from app.models.subscription_discount import SubscriptionDiscount

MINIMUM_PAISE = 100  # Razorpay cannot collect less than Rs 1
MAX_PAYMENTS = 60
MONTHS = {'monthly': 1, 'quarterly': 3, 'yearly': 12}
KEYS = ('discount', 'discounted_paise')


def ready():
    """Checkout must keep working if the service is deployed before the SQL is run."""
    if not current_app.extensions.get('subscription_discounts_ready'):
        current_app.extensions['subscription_discounts_ready'] = inspect(db.session.connection()).has_table('subscription_discounts')
    return current_app.extensions['subscription_discounts_ready']


def remaining(row):
    """Discounted payments left, or None when it has no end."""
    return None if row.payments is None else max(0, row.payments - row.used_payments)


def current(vendor_id):
    if not ready(): return None
    row = SubscriptionDiscount.query.filter_by(vendor_id=vendor_id, active=True).first()
    return row if row and remaining(row) != 0 else None


def by_terms(terms):
    ref = (terms or {}).get('discount') or {}
    return db.session.get(SubscriptionDiscount, ref['id']) if ref.get('id') and ready() else None


def _rupees(paise):
    return f'₹{int(paise)//100:,}' if int(paise) % 100 == 0 else f'₹{int(paise)/100:,.2f}'


def label(row):
    if row.kind == 'percent':
        return f'{format(Decimal(row.percent).normalize(), "f")}% off'
    return f'{_rupees(row.price_paise)} special price'


def charge(terms):
    """What the cafe really pays for one period on these terms."""
    return int(terms.get('discounted_paise') or terms.get('recurring_paise') or 0)


def strip(terms):
    return {key: value for key, value in terms.items() if key not in KEYS}


def with_row(row, terms):
    """These terms at the discounted price, or at the catalog price if it does not apply."""
    clean = strip(terms)
    full = int(clean.get('recurring_paise') or 0)
    if not row or full <= MINIMUM_PAISE: return clean
    if row.package_code and row.package_code != clean.get('package_code'): return clean
    if row.billing_cycle and row.billing_cycle != clean.get('billing_cycle'): return clean
    if row.kind == 'percent':
        price = int((Decimal(full)*(100-Decimal(row.percent))/100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    else:
        extra = Decimal(str(clean.get('extra_pc_monthly') or 0))*100*int(clean.get('extra_pcs') or 0)*MONTHS[clean['billing_cycle']]
        price = int(row.price_paise)+int(extra)
    price = max(MINIMUM_PAISE, price)
    if price >= full: return clean  # the catalog became cheaper than the deal
    return dict(clean, discounted_paise=price,
                discount=dict(id=row.id, label=label(row), payments_left=remaining(row)))


def apply(vendor_id, terms):
    return with_row(current(vendor_id), terms)


def scale(amount, terms):
    """Discount part of a period (an upgrade charge) by the same share as a full one."""
    if not terms.get('discounted_paise'): return amount
    return int((Decimal(amount)*terms['discounted_paise']/terms['recurring_paise']).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def consume(terms):
    """One discounted period was paid. Caller holds the vendor lock and commits with the payment."""
    row = by_terms(terms)
    if not row: return
    row.used_payments += 1
    if row.active and remaining(row) == 0:
        row.active = False; row.ended_by = 'All discounted payments used'; row.ended_at = _now()


def _now():
    from app.services.subscription_commerce import utcnow
    return utcnow()


def parse(data):
    kind = data.get('kind')
    code = str(data.get('package_code') or '').strip() or None
    cycle = data.get('billing_cycle') or None
    reason = str(data.get('reason') or '').strip()
    payments = data.get('payments')
    if len(reason) < 3: raise ValueError('Write a short reason, for example who agreed the price')
    if payments is not None and (type(payments) is not int or not 1 <= payments <= MAX_PAYMENTS):
        raise ValueError(f'Payments must be a whole number from 1 to {MAX_PAYMENTS}, or no end')
    if cycle and cycle not in MONTHS: raise ValueError('Choose monthly, quarterly or yearly')
    package = None
    if code:
        package = Package.query.filter_by(code=code, active=True).first()
        if not package: raise ValueError('Plan is unavailable')
    values = dict(kind=kind, package_code=code, billing_cycle=cycle, payments=payments, reason=reason[:300], percent=None, price_paise=None)
    try:
        if kind == 'percent':
            values['percent'] = Decimal(str(data.get('percent')))
            if not values['percent'].is_finite() or not 1 <= values['percent'] <= 95 or values['percent'] != round(values['percent'], 2):
                raise ValueError('The discount must be from 1% to 95%')
        elif kind == 'fixed':
            price = Decimal(str(data.get('price')))
            if not price.is_finite() or price != round(price, 2) or price < 1: raise ValueError('Enter a price of at least ₹1')
            values['price_paise'] = int(price*100)
            if not package or not cycle: raise ValueError('A fixed price needs a plan and a billing period')
            from app.services.subscription_commerce import paise
            from app.services.subscription_service import get_package_price_for_cycle
            full = paise(get_package_price_for_cycle(package, cycle))
            if values['price_paise'] >= full: raise ValueError(f'The fixed price must be lower than the plan price of {_rupees(full)}')
        else:
            raise ValueError('Choose a % off or a fixed price')
    except InvalidOperation:
        raise ValueError('Enter a number')
    return values


def _end(vendor_id, actor):
    row = SubscriptionDiscount.query.filter_by(vendor_id=vendor_id, active=True).first()
    if row:
        row.active = False; row.ended_by = actor; row.ended_at = _now()
        db.session.flush()
    return row


def _need_table():
    if not ready(): raise ValueError('Discounts are not set up yet. Run sql/20261224_subscription_discounts.sql first.')


def give(vendor_id, data, actor):
    """Replaces any earlier discount. Caller holds the vendor lock."""
    _need_table()
    values = parse(data)
    _end(vendor_id, actor)
    row = SubscriptionDiscount(id=str(uuid4()), vendor_id=vendor_id, used_payments=0, active=True,
                               created_by=actor, created_at=_now(), **values)
    db.session.add(row)
    db.session.commit()
    return row


def remove(vendor_id, actor):
    _need_table()
    if not _end(vendor_id, actor): raise ValueError('This cafe has no discount')
    db.session.commit()


def public(row):
    """For the cafe: no staff names or reasons."""
    if not row: return None
    return dict(label=label(row), kind=row.kind, package_code=row.package_code, billing_cycle=row.billing_cycle, payments_left=remaining(row))


def admin_view(vendor_id):
    if not ready(): return dict(ready=False, current=None, history=[])
    rows = (SubscriptionDiscount.query.filter_by(vendor_id=vendor_id)
            .order_by(SubscriptionDiscount.created_at.desc()).limit(20).all())
    live = current(vendor_id)
    def one(row):
        return dict(public(row), id=row.id, payments=row.payments, used_payments=row.used_payments, reason=row.reason,
                    created_by=row.created_by, created_at=row.created_at.isoformat(),
                    ended_by=row.ended_by, ended_at=row.ended_at.isoformat() if row.ended_at else None)
    return dict(ready=True, current=one(live) if live else None, history=[one(row) for row in rows if not live or row.id != live.id])
