"""Recurring Razorpay Subscriptions (UPI AutoPay, card or bank eMandate) for cafe plans."""
from app.extension.extensions import db


class SubscriptionMandate(db.Model):
    """One Razorpay subscription. A cafe has at most one live mandate at a time."""
    __tablename__ = 'subscription_mandates'
    id = db.Column(db.String(36), primary_key=True)
    vendor_id = db.Column(db.Integer, db.ForeignKey('vendors.id'), nullable=False, index=True)
    checkout_id = db.Column(db.String(36), db.ForeignKey('subscription_checkouts.id'), nullable=False, unique=True)
    subscription_id = db.Column(db.Integer, db.ForeignKey('subscriptions.id'))
    gateway_subscription_id = db.Column(db.String(64), nullable=False, unique=True)
    gateway_plan_id = db.Column(db.String(64), nullable=False)
    kind = db.Column(db.String(16), nullable=False)  # new | renew | upgrade
    status = db.Column(db.String(24), nullable=False, default='created', index=True)
    billing_cycle = db.Column(db.String(16), nullable=False)
    amount_paise = db.Column(db.BigInteger, nullable=False)       # recurring debit
    upfront_paise = db.Column(db.BigInteger, nullable=False, default=0)  # prorated upgrade charged at authorisation
    upfront_applied = db.Column(db.Boolean, nullable=False, default=False)
    terms = db.Column(db.JSON, nullable=False)
    start_at = db.Column(db.DateTime(timezone=True))
    current_start = db.Column(db.DateTime(timezone=True))
    current_end = db.Column(db.DateTime(timezone=True))
    charge_at = db.Column(db.DateTime(timezone=True))
    paid_count = db.Column(db.Integer, nullable=False, default=0)
    payment_method = db.Column(db.String(24))
    short_url = db.Column(db.String(255))
    last_error = db.Column(db.String(255))
    authorized_at = db.Column(db.DateTime(timezone=True))
    cancelled_at = db.Column(db.DateTime(timezone=True))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False)


class SubscriptionGatewayPlan(db.Model):
    """Razorpay plans are reused for identical cycle/amount/package combinations."""
    __tablename__ = 'subscription_gateway_plans'
    key = db.Column(db.String(160), primary_key=True)
    plan_id = db.Column(db.String(64), nullable=False, unique=True)
    billing_cycle = db.Column(db.String(16), nullable=False)
    amount_paise = db.Column(db.BigInteger, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)
