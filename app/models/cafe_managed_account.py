"""Cafe-managed gamer accounts (e.g. kids without a phone or email).

A managed account is a normal ``users`` row, so the existing cafe wallet,
ledger and PC checkout work unchanged. This table holds the cafe-scoped login
identity: a username unique within one cafe and a salted password hash. The
password is never stored in ``password_manager``, so it cannot be used on the
public Hash login and only works on PCs linked to the owning cafe.
"""
from datetime import datetime
from app.extension.extensions import db


class CafeManagedAccount(db.Model):
    __tablename__ = 'cafe_managed_accounts'
    user_id = db.Column(db.Integer, primary_key=True)
    vendor_id = db.Column(db.Integer, nullable=False, index=True)
    username = db.Column(db.String(24), nullable=False)
    # Lower-cased copy used for lookups and the per-cafe uniqueness rule.
    username_key = db.Column(db.String(24), nullable=False)
    display_name = db.Column(db.String(80), nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    must_change_password = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    password_changed_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    is_minor = db.Column(db.Boolean, nullable=False, default=True, server_default='true')
    guardian_name = db.Column(db.String(120))
    guardian_phone = db.Column(db.String(20))
    notes = db.Column(db.String(500))
    status = db.Column(db.String(16), nullable=False, default='active', server_default='active')
    failed_attempts = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    locked_until = db.Column(db.DateTime)
    last_login_at = db.Column(db.DateTime)
    created_by_id = db.Column(db.String(80), nullable=False)
    created_by_name = db.Column(db.String(120), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    __table_args__ = (
        db.UniqueConstraint('vendor_id', 'username_key', name='uq_cafe_managed_username'),
        db.CheckConstraint("status IN ('active','disabled')", name='ck_cafe_managed_status'),
    )


class CafeManagedLoginAttempt(db.Model):
    """Append-only attempt log; drives PC and username rate limits."""
    __tablename__ = 'cafe_managed_login_attempts'
    id = db.Column(db.Integer, primary_key=True)
    vendor_id = db.Column(db.Integer, nullable=False)
    link_id = db.Column(db.Integer, nullable=False)
    username_key = db.Column(db.String(64), nullable=False)
    user_id = db.Column(db.Integer)
    success = db.Column(db.Boolean, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    __table_args__ = (
        db.Index('ix_cafe_managed_attempt_user', 'vendor_id', 'username_key', 'created_at'),
        db.Index('ix_cafe_managed_attempt_link', 'link_id', 'created_at'),
    )
