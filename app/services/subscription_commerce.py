"""Server-priced subscription quotes, prorated upgrades and immutable invoices."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from uuid import uuid4
from dateutil.relativedelta import relativedelta
from dateutil.parser import isoparse
from app.extension.extensions import db
from app.models.package import Package
from app.models.subscription import Subscription, SubscriptionStatus
from app.models.subscription_checkout import SubscriptionCheckout
from app.models.vendor import Vendor
from app.models.console_link_session import ConsoleLinkSession
from app.services.subscription_service import get_active_subscription, _as_utc, get_package_price_for_cycle
from app.services.pricing_math import money
from app.services import subscription_discount as discounts

FEATURES = {'kiosk':'PC kiosk', 'pricing':'Console pricing', 'cafe_wallet':'Cafe wallet',
            'passes':'Passes', 'food':'Food and extras', 'analytics':'Analytics',
            'tournaments':'Tournaments', 'staff':'Staff management',
            'insights':'Owner analytics and growth coach', 'marketing':'Instagram and Meta ads'}
# Added with the 2027 plans. Plans and subscriptions from before then never listed
# them because every cafe had them, so an unversioned plan still includes both.
ADDED_FEATURES = ('insights','marketing')
PLAN_VERSION = 2
# A cafe on a retired plan can still renew it for this long after it ends.
LEGACY_RENEWAL_DAYS = 30
CYCLES = {'monthly':1, 'quarterly':3, 'yearly':12}


def utcnow():
    return datetime.now(timezone.utc)


def paise(value):
    return int((money(value)*100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def billing_datetime(value):
    """Accept PostgreSQL ISO timestamps with variable fractional precision on Python 3.9."""
    return _as_utc(isoparse(value))


def plan_version(value):
    return int((value or {}).get('plan_version') or 1)


def plan_entitlements(value):
    """Dashboard features of a catalog plan (package.features) or of purchased terms."""
    listed = (value or {}).get('entitlements')
    listed = list(FEATURES) if listed is None else list(listed)
    if plan_version(value) < PLAN_VERSION:
        listed += [key for key in ADDED_FEATURES if key not in listed]
    return listed


def station_terms(features):
    """Extra purchased terms of the 2027 plans: one station limit shared by PCs and console TVs."""
    if plan_version(features) < PLAN_VERSION: return {}
    return dict(plan_version=plan_version(features), shared_stations=bool(features.get('shared_stations')))


def included_messages(value):
    """WhatsApp messages per month in a catalog plan or in purchased terms. hfg-booking adds them to the cafe's balance."""
    return int((value or {}).get('whatsapp_messages') or 0)


def renewed_messages(saved, package):
    """A renewal keeps the number the cafe bought, or takes the plan's current one when that is higher."""
    return max(included_messages(saved), included_messages(package.features if package else None))


def station_word(value):
    return 'stations' if (value or {}).get('shared_stations') else 'PCs'


def seats_used(vendor_id, shared=False):
    """Linked PC kiosks, plus paired console TVs when the plan shares one station limit."""
    try:
        from app.services.console_tv import ready as console_tv_ready, count_pc_links, count_tv_links
        if console_tv_ready():
            return count_pc_links(vendor_id) + (count_tv_links(vendor_id) if shared else 0)
    except ImportError: pass
    return ConsoleLinkSession.query.filter_by(vendor_id=vendor_id,status='active').count()


def is_legacy(package):
    return bool((package.features or {}).get('legacy'))


def renewable_legacy(vendor_id, current=None):
    """The retired plan this cafe may keep renewing at its old price, if any."""
    sub = current or (Subscription.query.filter_by(vendor_id=vendor_id)
                      .order_by(Subscription.current_period_end.desc()).first())
    if not sub or not sub.package or not sub.package.active or not is_legacy(sub.package): return None
    if not current and _as_utc(sub.current_period_end) < utcnow()-timedelta(days=LEGACY_RENEWAL_DAYS): return None
    return sub.package


def plan_notice(vendor_id, sub):
    """What to ask a cafe whose plan is no longer sold, or None when nothing needs an answer.

    can_keep: the plan is closed to new cafes but this one may stay on it. Otherwise it is
    withdrawn and the cafe has to choose another plan before the paid period ends."""
    if not sub or not sub.package: return None
    package = sub.package
    if package.active and not is_legacy(package): return None
    if not any(not is_legacy(row) for row in Package.query.filter_by(active=True).filter(Package.code!='early_onboard')):
        return None  # nothing to move to yet
    saved = terms(sub); choice = saved.get('plan_choice') or {}
    can_keep = bool(package.active)
    mandate = live_mandate(vendor_id)
    charge = (mandate.charge_at or mandate.start_at) if mandate else None
    return dict(package_code=package.code, package_name=saved['package_name'], can_keep=can_keep,
                kept=can_keep and choice.get('choice')=='keep' and choice.get('package_code')==package.code,
                recurring_paise=int(mandate.amount_paise) if mandate else next_amount(sub),
                billing_cycle=saved.get('billing_cycle'), autopay=bool(mandate),
                renews_at=_as_utc(charge or paid_through(sub)).isoformat())


def next_amount(sub):
    """What the cafe pays for its next period if it renews by itself."""
    return discounts.charge(discounts.apply(sub.vendor_id,terms(sub)))


def keep_plan(vendor_id):
    """Record that the cafe chose to stay on a plan that is no longer sold. Caller holds the vendor lock."""
    sub = get_active_subscription(vendor_id); notice = plan_notice(vendor_id, sub)
    if not notice: raise ValueError('Your plan is still on sale. There is nothing to choose.')
    if not notice['can_keep']: raise ValueError('This plan has been withdrawn. Choose one of the current plans.')
    sub.commercial_terms = dict(terms(sub), plan_choice=dict(choice='keep', package_code=notice['package_code'], at=utcnow().isoformat()))
    db.session.commit()
    return plan_notice(vendor_id, sub)


def add_cycle(start, cycle):
    return start+relativedelta(months=CYCLES[cycle])


def terms(sub):
    if sub.commercial_terms:
        saved = dict(sub.commercial_terms)
        saved['entitlements'] = plan_entitlements(saved)
        return saved
    features = sub.package.features or {}
    return dict(package_code=sub.package.code, package_name=sub.package.name,
                pc_limit=sub.package.pc_limit, extra_pcs=0, billing_cycle='monthly',
                recurring_paise=paise(sub.unit_amount or 0), entitlements=plan_entitlements(features),
                extra_pc_monthly=features.get('extra_pc_monthly',0),
                whatsapp_messages=included_messages(features), **station_terms(features))


def paid_through(sub):
    """End of the period actually paid for. current_period_end may add an autopay retry grace."""
    saved=sub.commercial_terms or {}
    if saved.get('paid_through'):
        return billing_datetime(saved['paid_through'])
    return _as_utc(sub.current_period_end)


def live_mandate(vendor_id):
    """The Razorpay subscription that will still auto-debit this cafe, if any."""
    from app.models.subscription_mandate import SubscriptionMandate
    return (SubscriptionMandate.query.filter_by(vendor_id=vendor_id)
            .filter(SubscriptionMandate.status.in_(['authenticated','active','pending']))
            .order_by(SubscriptionMandate.created_at.desc()).first())


def preview(vendor_id, data):
    if not isinstance(data,dict): raise ValueError('Supply a JSON object')
    cycle = data.get('billing_cycle','monthly')
    if cycle not in CYCLES: raise ValueError('Choose monthly, quarterly or yearly')
    extra = data.get('extra_pcs',0)
    if type(extra) is not int or not 0 <= extra <= 10000: raise ValueError('Extra PCs must be a whole number from 0 to 10000')
    vendor = db.session.get(Vendor,vendor_id)
    if not vendor: raise ValueError('Cafe not found')
    package = Package.query.filter_by(code=data.get('package_code'),active=True).first()
    if not package: raise ValueError('Plan is unavailable')
    now = utcnow(); current = get_active_subscription(vendor_id)
    if is_legacy(package):
        allowed = renewable_legacy(vendor_id, current)
        if not allowed or allowed.id != package.id: raise ValueError('This plan is no longer sold. Choose one of the current plans.')
    f=package.features or {}; extra_price=money(f.get('extra_pc_monthly',0))
    if extra and extra_price <= 0: raise ValueError('This plan does not offer additional PCs; choose a larger plan')
    recurring = paise(get_package_price_for_cycle(package,cycle)) + paise(extra_price)*extra*CYCLES[cycle]
    target = dict(package_code=package.code,package_name=package.name,pc_limit=package.pc_limit+extra,
                  extra_pcs=extra,billing_cycle=cycle,recurring_paise=recurring,
                  extra_pc_monthly=float(extra_price),entitlements=plan_entitlements(f),
                  whatsapp_messages=included_messages(f),**station_terms(f))
    if data.get('action') == 'add_pcs':
        if not current: raise ValueError('An active subscription is required to add PCs')
        old = terms(current)
        if package.code != old['package_code']: raise ValueError('Add PCs to your current package')
        if extra < 1: raise ValueError('Choose at least one additional PC')
        if 'kiosk' not in old['entitlements']: raise ValueError('Your current plan does not include kiosk access')
        cycle = old['billing_cycle']
        if cycle not in CYCLES: raise ValueError('Invalid existing billing cycle')
        # Preserve purchased capacity, features and base price even if the catalog changed.
        recurring = old['recurring_paise'] + paise(extra_price)*extra*CYCLES[cycle]
        target = dict(discounts.strip(old), pc_limit=old['pc_limit']+extra,
                      extra_pcs=old.get('extra_pcs',0)+extra,
                      recurring_paise=recurring, extra_pc_monthly=float(extra_price))
    if target['pc_limit']>10000: raise ValueError('Total PC capacity cannot exceed 10000')
    if extra and 'kiosk' not in target['entitlements']: raise ValueError('Additional PCs require the kiosk feature')
    # Console TVs take a seat only on plans that share one station limit.
    active_links=seats_used(vendor_id,target.get('shared_stations'))
    if target['pc_limit'] < active_links:
        if target.get('shared_stations'):
            raise ValueError(f"You have {active_links} PCs and console TVs linked, but this plan covers {target['pc_limit']}. Add extra stations or choose a larger plan.")
        raise ValueError('Unlink PCs above the new plan limit before changing plans')
    if active_links and 'kiosk' not in target['entitlements']: raise ValueError('Unlink kiosks before selecting a plan without kiosk access')
    action='new'; charge=recurring; dropped=[]; start=now; end=now+relativedelta(months=CYCLES[cycle])
    if current:
        old=terms(current)
        same_plan = (old['package_code']==package.code and old.get('extra_pcs',0)==extra
                     and old['pc_limit']==target['pc_limit'] and set(old['entitlements'])==set(target['entitlements']))
        # Same plan, longer billing: the longer period starts when the paid one ends.
        longer = same_plan and CYCLES[cycle] > CYCLES.get(old['billing_cycle'],1)
        if longer:
            action='renew'; start=paid_through(current); end=start+relativedelta(months=CYCLES[cycle])
        elif same_plan and old['recurring_paise']==recurring:
            if cycle != old['billing_cycle']: raise ValueError('Keep the current billing cycle until this subscription expires')
            if live_mandate(vendor_id): raise ValueError('Autopay already renews this plan automatically')
            action='renew'; start=paid_through(current); end=start+relativedelta(months=CYCLES[cycle])
        else:
            action='upgrade'
            if cycle != old['billing_cycle']: raise ValueError('Keep the current billing cycle for a prorated upgrade')
            dropped = [key for key in old['entitlements'] if key not in target['entitlements']]
            # Older plans included every feature. Moving to a 2027 plan may give some up, and the
            # preview lists them; PC capacity can still never shrink mid-period.
            moving = plan_version(old) < PLAN_VERSION <= plan_version(target)
            if target['pc_limit'] < old['pc_limit'] or (dropped and not moving):
                raise ValueError('Mid-period changes must retain existing PCs and features; contact Hash for a downgrade')
            difference=recurring-old['recurring_paise']
            if difference <= 0: raise ValueError('Select a higher-priced plan or add PCs for an upgrade')
            end=paid_through(current)
            period_start=billing_datetime(old['cycle_start']) if old.get('cycle_start') else _as_utc(current.current_period_start)
            cycle_end=billing_datetime(old['cycle_end']) if old.get('cycle_end') else end
            duration=Decimal(str((cycle_end-period_start).total_seconds()))
            if duration <= 0: raise ValueError('Invalid existing billing period; contact Hash support')
            remaining=Decimal(str((end-now).total_seconds()))
            charge=int((Decimal(difference)*remaining/duration).quantize(Decimal('1'),rounding=ROUND_HALF_UP))
            # Razorpay cannot collect less than Rs 1.
            charge=max(charge,100)
            target['cycle_start']=period_start.isoformat()
            target['cycle_end']=cycle_end.isoformat()
    target.setdefault('cycle_start',start.isoformat())
    target.setdefault('cycle_end',end.isoformat())
    # Everything above compares catalog prices; a sales discount only changes what is charged.
    target=discounts.apply(vendor_id,target); full_charge=charge
    if target.get('discounted_paise'):
        charge=max(discounts.scale(charge,target),100)
        # A plan at one price cannot debit a different one later, so a single discounted payment is
        # paid once and autopay is turned on afterwards at the normal price.
        target['discount']['autopay']=target['discount']['payments_left']!=1 or live_mandate(vendor_id) is not None
    snapshot=dict(terms=target,action=action,list_amount_paise=full_charge,cycle_changed=bool(current and action=='renew' and cycle!=terms(current)['billing_cycle']),
                  dropped_features=dropped,amount_paise=charge,currency='INR',
                  period_start=start.isoformat(),period_end=end.isoformat(),base_subscription_id=current.id if current else None,
                  base_period_end=current.current_period_end.isoformat() if current else None,
                  base_paid_through=paid_through(current).isoformat() if current else None,
                  customer=dict(vendor_id=vendor_id,cafe_name=vendor.cafe_name),
                  description='Prorated difference; existing renewal date retained' if action=='upgrade' else 'Full billing period',
                  tax_note='Total payable as configured by Hash. No separate tax breakdown is applied.')
    checkout=SubscriptionCheckout(id=str(uuid4()),vendor_id=vendor_id,package_id=package.id,snapshot=snapshot,
        state='preview',created_at=now,expires_at=now+timedelta(minutes=15))
    db.session.add(checkout);db.session.commit()
    return checkout


def public_quote(row):
    return dict(id=row.id,state=row.state,expires_at=_as_utc(row.expires_at).isoformat(),
                order_id=row.order_id,payment_id=row.payment_id,subscription_id=row.subscription_id,
                invoice_number=('HFG-SUB-'+row.id.upper()) if row.paid_at else None,
                paid_at=_as_utc(row.paid_at).isoformat() if row.paid_at else None,
                created_at=_as_utc(row.created_at).isoformat() if row.created_at else None,**row.snapshot)


def lock_vendor(vendor_id):
    return Vendor.query.filter_by(id=vendor_id).with_for_update().one()


def check_base(row):
    current=get_active_subscription(row.vendor_id)
    expected=row.snapshot['base_subscription_id']
    if (current.id if current else None) != expected:
        raise ValueError('Subscription changed since this preview. Generate a new preview.')
    if current and paid_through(current).isoformat()!=row.snapshot.get('base_paid_through',row.snapshot['base_period_end']) \
            and current.current_period_end.isoformat()!=row.snapshot['base_period_end']:
        raise ValueError('Subscription period changed. Generate a new preview.')
    return current


def activate(row, payment=None, order_bound=True):
    """Caller holds vendor lock; activation, receipt and invoice commit together.

    order_bound=False is used for an autopay upfront charge, which belongs to a Razorpay
    subscription rather than an order; the caller has already matched it to this purchase."""
    if row.state in {'paid','paid_unapplied'}: return row
    if payment:
        if (order_bound and payment.get('order_id')!=row.order_id) or payment.get('status')!='captured' or payment.get('currency')!='INR' or payment.get('amount')!=row.snapshot['amount_paise']:
            raise ValueError('Payment is not a captured payment for this order and amount')
        if SubscriptionCheckout.query.filter_by(payment_id=payment['id']).filter(SubscriptionCheckout.id!=row.id).first():
            raise ValueError('Payment already used')
    elif row.snapshot['amount_paise'] != 0: raise ValueError('Payment required')
    now=utcnow()
    try:
        current=check_base(row)
        if billing_datetime(row.snapshot['period_end'])<=now:
            raise ValueError('The purchased period has ended before activation')
    except ValueError as error:
        if not payment: raise
        row.payment_id=payment['id'];row.paid_at=now;row.state='paid_unapplied'
        row.snapshot=dict(row.snapshot,activation_error=str(error))
        db.session.commit()
        return row
    target=row.snapshot['terms']; action=row.snapshot['action']
    if action=='renew' and current:
        # Extend the current entitlement; the invoice separately records the purchased future period.
        sub=current;sub.current_period_end=billing_datetime(row.snapshot['period_end'])
        saved=discounts.strip(terms(sub));saved.update({key:target[key] for key in discounts.KEYS if key in target});saved.setdefault('cycle_start',_as_utc(sub.current_period_start).isoformat());saved.setdefault('cycle_end',row.snapshot['base_period_end']);saved['recurring_paise']=target['recurring_paise'];saved['billing_cycle']=target['billing_cycle'];saved['paid_through']=row.snapshot['period_end']
        saved['whatsapp_messages']=max(included_messages(saved),included_messages(target))
        if row.snapshot.get('cycle_changed'):
            # Later upgrades are prorated over the new, longer cycle.
            saved['cycle_start']=row.snapshot['period_start'];saved['cycle_end']=row.snapshot['period_end']
        # Keep cycle_start for upgrades until the prepaid period begins.
        sub.commercial_terms=saved
    else:
        for old in Subscription.query.filter_by(vendor_id=row.vendor_id).filter(Subscription.status.in_([SubscriptionStatus.active,SubscriptionStatus.trialing,SubscriptionStatus.past_due])).all():
            old.status=SubscriptionStatus.expired;old.canceled_at=now
        db.session.flush()
        sub=Subscription(vendor_id=row.vendor_id,package_id=row.package_id,status=SubscriptionStatus.active,
            current_period_start=now,current_period_end=billing_datetime(row.snapshot['period_end']),
            unit_amount=Decimal(row.snapshot['amount_paise'])/100,currency='INR',
            external_ref=payment['id'] if payment else 'free:'+row.id,commercial_terms=target)
        db.session.add(sub);db.session.flush()
    if action!='upgrade': discounts.consume(target)  # an upgrade pays for part of a period, not a whole one
    row.subscription_id=sub.id;row.payment_id=payment['id'] if payment else None;row.paid_at=now;row.state='paid'
    db.session.commit()
    return row
