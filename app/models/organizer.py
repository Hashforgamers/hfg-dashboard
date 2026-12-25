"""An esports organizer: a community, college or company that runs its own tournaments on Hash."""
from sqlalchemy import BigInteger, Boolean, Column, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.sql import func

from app.extension.extensions import db


class Organizer(db.Model):
    __tablename__ = 'organizers'
    id = Column(BigInteger, primary_key=True)
    name = Column(String(120), default='', server_default='', nullable=False)
    slug = Column(String(80), unique=True)
    kind = Column(String(24), default='community', server_default='community', nullable=False)
    contact_name = Column(String(120))
    phone = Column(String(32))
    city = Column(String(80))
    about = Column(Text)
    logo_url = Column(Text)
    website_url = Column(Text)
    instagram_url = Column(Text)
    discord_url = Column(Text)
    youtube_url = Column(Text)
    games = Column(JSONB, default=list, server_default='[]', nullable=False)
    experience = Column(Text)
    registration_number = Column(String(40))
    # draft -> submitted -> verified | rejected; verified <-> suspended. Hash staff decide in the super admin.
    status = Column(String(16), default='draft', server_default='draft', nullable=False)
    review_note = Column(Text)  # shown to the organizer
    admin_note = Column(Text)  # only for Hash staff
    submitted_at = Column(DateTime(timezone=True))
    verified_at = Column(DateTime(timezone=True))
    reviewed_at = Column(DateTime(timezone=True))
    reviewed_by = Column(String(160))
    # A college names a faculty member, who confirms by email.
    committee_name = Column(String(120))
    committee_role = Column(String(120))
    committee_email = Column(String(254))
    committee_token = Column(String(64), unique=True)
    committee_asked_at = Column(DateTime(timezone=True))
    committee_confirmed_at = Column(DateTime(timezone=True))
    committee_terms = Column(String(16))  # version of the college terms the committee accepted
    terms = Column(String(16))  # version of the host terms the owner accepted
    terms_by = Column(String(254))
    terms_at = Column(DateTime(timezone=True))
    payment_details = Column(Text)  # encrypted, see host_secrets: where players pay a college
    payment_set_at = Column(DateTime(timezone=True))  # when Hash accepted them
    payment_set_by = Column(String(160))
    fee_free = Column(Boolean, default=False, server_default='false', nullable=False)  # pays Hash no fees
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class OrganizerMember(db.Model):
    __tablename__ = 'organizer_members'
    id = Column(BigInteger, primary_key=True)
    organizer_id = Column(BigInteger, ForeignKey('organizers.id', ondelete='CASCADE'), nullable=False, index=True)
    email = Column(String(254), nullable=False)  # lower case; unique across organizers
    name = Column(String(120))
    role = Column(String(16), default='referee', server_default='referee', nullable=False)  # owner | manager | referee | gate | finance
    session_version = Column(Integer, default=1, server_default='1', nullable=False)
    last_login_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class OrganizerLoginCode(db.Model):
    __tablename__ = 'organizer_login_codes'
    id = Column(BigInteger, primary_key=True)
    email = Column(String(254), nullable=False)
    code_hash = Column(String(64), nullable=False)
    ip = Column(String(64))
    attempts = Column(Integer, default=0, server_default='0', nullable=False)
    used_at = Column(DateTime(timezone=True))
    expires_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class OrganizerActivity(db.Model):
    __tablename__ = 'organizer_activity'
    id = Column(BigInteger, primary_key=True)
    organizer_id = Column(BigInteger, ForeignKey('organizers.id', ondelete='CASCADE'), nullable=False, index=True)
    event_id = Column(UUID(as_uuid=True), ForeignKey('events.id', ondelete='SET NULL'))
    actor = Column(String(254), nullable=False)
    action = Column(String(300), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
