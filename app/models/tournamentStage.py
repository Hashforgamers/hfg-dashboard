"""Lobby games such as BGMI and Free Fire: a stage has groups, and each group plays several matches (lobbies)."""
import uuid

from sqlalchemy import BigInteger, Column, DateTime, ForeignKey, Integer, Numeric, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func

from app.extension.extensions import db


def _event():
    return Column(UUID(as_uuid=True), ForeignKey('events.id', ondelete='CASCADE'), nullable=False, index=True)


class TournamentStage(db.Model):
    __tablename__ = 'tournament_stages'
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_id = _event()
    position = Column(Integer, nullable=False)
    name = Column(String(60), nullable=False)
    group_count = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    __table_args__ = (db.UniqueConstraint('event_id', 'position'),)


class StageEntry(db.Model):
    __tablename__ = 'tournament_stage_entries'
    stage_id = Column(UUID(as_uuid=True), ForeignKey('tournament_stages.id', ondelete='CASCADE'), primary_key=True)
    registration_id = Column(UUID(as_uuid=True), ForeignKey('registrations.id', ondelete='CASCADE'), primary_key=True,
                             index=True)
    group_number = Column(Integer, nullable=False)
    slot_number = Column(Integer, nullable=False)


class Lobby(db.Model):
    __tablename__ = 'tournament_lobbies'
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_id = _event()
    stage_id = Column(UUID(as_uuid=True), ForeignKey('tournament_stages.id', ondelete='CASCADE'), nullable=False)
    group_number = Column(Integer, nullable=False)
    match_number = Column(Integer, nullable=False)
    map_name = Column(String(80))
    scheduled_at = Column(DateTime(timezone=True))
    room_id = Column(String(80))
    room_password = Column(String(80))
    room_released_at = Column(DateTime(timezone=True))
    results_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    __table_args__ = (db.UniqueConstraint('stage_id', 'group_number', 'match_number'),)


class LobbyResult(db.Model):
    __tablename__ = 'tournament_lobby_results'
    lobby_id = Column(UUID(as_uuid=True), ForeignKey('tournament_lobbies.id', ondelete='CASCADE'), primary_key=True)
    registration_id = Column(UUID(as_uuid=True), ForeignKey('registrations.id', ondelete='CASCADE'), primary_key=True)
    placement = Column(Integer, nullable=False)
    kills = Column(Integer, default=0, server_default='0', nullable=False)
    penalty = Column(Numeric(8, 2), default=0, server_default='0', nullable=False)
    placement_points = Column(Numeric(8, 2), default=0, server_default='0', nullable=False)
    points = Column(Numeric(8, 2), default=0, server_default='0', nullable=False)
    __table_args__ = (db.UniqueConstraint('lobby_id', 'placement'),)


class Announcement(db.Model):
    __tablename__ = 'tournament_announcements'
    id = Column(BigInteger, primary_key=True)
    event_id = _event()
    body = Column(String(1000), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
