"""Deleting a station frees its kiosk licence and clears rows that would block the delete."""
import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("console_removal", ROOT / "app/services/console_removal.py")
removal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(removal)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    with Session(engine) as s:
        for sql in (
            "CREATE TABLE console_link_sessions (id INTEGER PRIMARY KEY, vendor_id INTEGER, console_id INTEGER, "
            "status TEXT, ended_at TIMESTAMP, close_reason TEXT)",
            "CREATE TABLE kiosk_code_redemptions (access_code_id INTEGER PRIMARY KEY, console_id INTEGER, booking_id INTEGER)",
            "CREATE TABLE vendor_games (id INTEGER PRIMARY KEY, console_id INTEGER)",
            "CREATE TABLE cafe_play_sessions (id INTEGER PRIMARY KEY, console_id INTEGER, state TEXT)",
            "INSERT INTO console_link_sessions VALUES (1, 5, 10, 'active', NULL, NULL), (2, 5, 11, 'active', NULL, NULL)",
            "INSERT INTO kiosk_code_redemptions VALUES (100, 10, 7), (101, 11, 8)",
            "INSERT INTO vendor_games VALUES (1, 10), (2, 11)",
        ):
            s.execute(text(sql))
        yield s


def count(s, sql):
    return s.execute(text(sql)).scalar()


def test_frees_the_licence_and_clears_blocking_rows(session):
    assert removal.release_console_references(session, 5, 10) == [1]
    assert count(session, "SELECT count(*) FROM console_link_sessions WHERE status='active'") == 1
    assert count(session, "SELECT count(*) FROM console_link_sessions WHERE console_id=10") == 0
    assert count(session, "SELECT count(*) FROM kiosk_code_redemptions WHERE console_id=10") == 0
    assert count(session, "SELECT count(*) FROM vendor_games WHERE console_id=10") == 0
    # Other stations keep theirs.
    assert count(session, "SELECT count(*) FROM kiosk_code_redemptions") == 1
    assert count(session, "SELECT count(*) FROM vendor_games") == 1


def test_refuses_while_a_session_runs(session):
    session.execute(text("INSERT INTO cafe_play_sessions VALUES (1, 10, 'active')"))
    with pytest.raises(removal.ConsoleRemovalError):
        removal.release_console_references(session, 5, 10)
    assert count(session, "SELECT count(*) FROM console_link_sessions WHERE console_id=10 AND status='active'") == 1


def test_missing_tables_are_skipped():
    engine = create_engine("sqlite://")
    with Session(engine) as s:
        assert removal.release_console_references(s, 5, 10) == []
