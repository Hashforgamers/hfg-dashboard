"""Kid (cafe-managed) session dues mirrored into the cafe's Gamer credit book.

``monthly_credit_accounts`` / ``monthly_credit_ledgers`` belong to hfg-booking
(Gamer credit page). These are minimal mirrors of the columns this service
writes; the tables already exist in the shared database.

``kid_session_credit_links`` ties one kiosk session to the credit charge it
created, so ending twice, retries and repricing never double-charge and the
Gamer credit page can say which booking/station/time a due came from.
"""
from datetime import datetime
from app.extension.extensions import db


class MonthlyCreditAccountMirror(db.Model):
    __tablename__ = 'monthly_credit_accounts'
    __table_args__ = (db.UniqueConstraint('vendor_id', 'user_id', name='uq_monthly_credit_vendor_user'),
                      {'extend_existing': True})
    id = db.Column(db.Integer, primary_key=True)
    vendor_id = db.Column(db.Integer, nullable=False, index=True)
    user_id = db.Column(db.Integer, nullable=False, index=True)
    credit_limit = db.Column(db.Float, nullable=False, default=0)
    outstanding_amount = db.Column(db.Float, nullable=False, default=0)
    billing_cycle_day = db.Column(db.Integer, nullable=False, default=1)
    grace_days = db.Column(db.Integer, nullable=False, default=5)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    notes = db.Column(db.String(255))
    customer_name = db.Column(db.String(255))
    whatsapp_number = db.Column(db.String(20))
    phone_number = db.Column(db.String(20))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class MonthlyCreditLedgerMirror(db.Model):
    __tablename__ = 'monthly_credit_ledgers'
    __table_args__ = {'extend_existing': True}
    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, nullable=False, index=True)
    transaction_id = db.Column(db.Integer)
    entry_type = db.Column(db.String(30), nullable=False)
    amount = db.Column(db.Float, nullable=False, default=0)
    description = db.Column(db.String(255))
    booked_date = db.Column(db.Date)
    due_date = db.Column(db.Date)
    source_channel = db.Column(db.String(20), nullable=False, default='app')
    staff_id = db.Column(db.String(100))
    staff_name = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class KidSessionCreditLink(db.Model):
    __tablename__ = 'kid_session_credit_links'
    id = db.Column(db.Integer, primary_key=True)
    vendor_id = db.Column(db.Integer, nullable=False, index=True)
    user_id = db.Column(db.Integer, nullable=False, index=True)
    # cafe_play_sessions.id: the session staff see on the floor and settle.
    session_id = db.Column(db.String(36), nullable=False)
    runtime_id = db.Column(db.String(36))
    account_id = db.Column(db.Integer, nullable=False, index=True)
    charge_entry_id = db.Column(db.Integer)
    console_id = db.Column(db.Integer)
    station = db.Column(db.String(80))
    started_at = db.Column(db.DateTime)
    ended_at = db.Column(db.DateTime)
    # Paise. charged = all due posted; settled = collected; reversed = waived/cancelled.
    charged_paise = db.Column(db.BigInteger, nullable=False, default=0)
    settled_paise = db.Column(db.BigInteger, nullable=False, default=0)
    reversed_paise = db.Column(db.BigInteger, nullable=False, default=0)
    status = db.Column(db.String(16), nullable=False, default='open')
    over_limit = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint('vendor_id', 'session_id', name='uq_kid_credit_session'),
                      db.CheckConstraint("status IN ('open','settled','reversed')", name='ck_kid_credit_status'))

    @property
    def open_paise(self):
        return max(0, int(self.charged_paise or 0) - int(self.settled_paise or 0) - int(self.reversed_paise or 0))
