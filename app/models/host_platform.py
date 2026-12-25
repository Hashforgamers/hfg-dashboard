"""Host platform (sql/20261228_host_platform.sql): documents, fees to Hash, passes, disputes and sponsors."""
import uuid

from sqlalchemy import BigInteger, Boolean, Column, DateTime, ForeignKey, Integer, LargeBinary, Numeric, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.sql import func

from app.extension.extensions import db


def _id():
    return Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)


def _time(**kwargs):
    return Column(DateTime(timezone=True), **kwargs)


def _created():
    return _time(server_default=func.now(), nullable=False)


def _organizer():
    return Column(BigInteger, ForeignKey('organizers.id', ondelete='CASCADE'), nullable=False)


def _ref(target, **kwargs):
    return Column(UUID(as_uuid=True), ForeignKey(target), **kwargs)


class TournamentSettings(db.Model):
    __tablename__ = 'tournament_settings'
    id = Column(Integer, primary_key=True, default=1)
    data = Column(JSONB, default=dict, server_default='{}', nullable=False)
    updated_by = Column(String(160))
    updated_at = _time(server_default=func.now(), onupdate=func.now(), nullable=False)


class OrganizerDocument(db.Model):
    __tablename__ = 'organizer_documents'
    id = _id()
    organizer_id = _organizer()
    kind = Column(String(24), nullable=False)  # pan | id_proof | committee_letter
    id_type = Column(String(24))
    number = Column(Text)  # encrypted
    file_name = Column(String(160))
    mime = Column(String(40))
    content = Column(LargeBinary)  # encrypted
    status = Column(String(16), default='waiting', nullable=False)  # waiting | accepted | rejected
    note = Column(String(500))
    reviewed_by = Column(String(160))
    reviewed_at = _time()
    created_at = _created()


class TournamentSponsor(db.Model):
    __tablename__ = 'tournament_sponsors'
    id = _id()
    organizer_id = _organizer()
    event_id = _ref('events.id', nullable=False)
    name = Column(String(80), nullable=False)
    presenter = Column(Boolean, default=False, nullable=False)
    logo_url = Column(Text)
    website_url = Column(Text)
    contact_name = Column(String(120))
    email = Column(String(254))
    phone = Column(String(32))
    amount = Column(Numeric(12, 2), default=0, nullable=False)
    promises = Column(JSONB, default=list, nullable=False)  # [{text, done}]
    note = Column(String(500))
    status = Column(String(16), default='talking', nullable=False)  # talking | agreed | paid | declined
    token = Column(UUID(as_uuid=True), default=uuid.uuid4, nullable=False)
    created_at = _created()


class TournamentPayment(db.Model):
    """What a host pays Hash."""
    __tablename__ = 'tournament_payments'
    id = _id()
    organizer_id = _organizer()
    event_id = _ref('events.id')
    purpose = Column(String(16), nullable=False)  # verification | platform
    description = Column(String(200))
    amount = Column(Numeric(12, 2), nullable=False)
    status = Column(String(16), default='created', nullable=False)  # created | paid | refund_due | refunded
    order_id = Column(String(64), nullable=False, unique=True)
    payment_id = Column(String(64), unique=True)
    refund_id = Column(String(64))
    problem = Column(String(300))
    checked_at = _time()
    paid_at = _time()
    refunded_at = _time()
    created_at = _created()


class TournamentPass(db.Model):
    __tablename__ = 'tournament_passes'
    id = _id()
    registration_id = _ref('registrations.id', nullable=False)
    user_id = Column(BigInteger)
    name = Column(String(120), nullable=False)
    token = Column(String(32), default=lambda: uuid.uuid4().hex, nullable=False, unique=True)
    checked_in_at = _time()
    checked_in_by = Column(String(254))
    created_at = _created()


class TournamentDispute(db.Model):
    __tablename__ = 'tournament_disputes'
    id = _id()
    organizer_id = _organizer()
    event_id = _ref('events.id', nullable=False)
    registration_id = _ref('registrations.id', nullable=False)
    topic = Column(String(16), nullable=False)
    body = Column(String(1500), nullable=False)
    proof_url = Column(Text)
    status = Column(String(16), default='open', nullable=False)  # open | decided | escalated | closed
    decision = Column(String(1500))
    decided_by = Column(String(254))
    decided_at = _time()
    appeal = Column(String(1500))
    escalated_at = _time()
    final_decision = Column(String(1500))
    closed_by = Column(String(160))
    closed_at = _time()
    created_at = _created()
