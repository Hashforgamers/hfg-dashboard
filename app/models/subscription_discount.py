"""A price Hash agreed with one cafe, off the catalog price of a plan."""
from app.extension.extensions import db


class SubscriptionDiscount(db.Model):
    """At most one active row per cafe; older rows are the history."""
    __tablename__ = 'subscription_discounts'
    id = db.Column(db.String(36), primary_key=True)
    vendor_id = db.Column(db.Integer, db.ForeignKey('vendors.id', ondelete='CASCADE'), nullable=False, index=True)
    kind = db.Column(db.String(8), nullable=False)  # percent | fixed
    percent = db.Column(db.Numeric(5, 2))
    price_paise = db.Column(db.BigInteger)          # fixed: price of the plan itself, without extra PCs
    package_code = db.Column(db.String(80))         # percent: empty means every plan
    billing_cycle = db.Column(db.String(16))
    payments = db.Column(db.Integer)                # empty means until removed
    used_payments = db.Column(db.Integer, nullable=False, default=0)
    active = db.Column(db.Boolean, nullable=False, default=True)
    reason = db.Column(db.String(300), nullable=False)
    created_by = db.Column(db.String(120), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)
    ended_by = db.Column(db.String(120))
    ended_at = db.Column(db.DateTime(timezone=True))
    __table_args__ = (
        db.Index('uq_subscription_discounts_active', 'vendor_id', unique=True,
                 postgresql_where=db.text('active'), sqlite_where=db.text('active')),
    )
