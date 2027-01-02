"""The floor's due covers the booking that extends a group's session (CAFE_TEST_DATABASE_URL, disposable schema)."""
import ast
import importlib.util
import os
import sys
import types
import uuid
from datetime import date, time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("follow_on_dues", ROOT / "app/services/follow_on_dues.py")
fod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fod)
DAY = date(2027, 1, 3)


def row(book, start, end, status="current", user=1, console=3, day=DAY):
    return {"book_id": book, "user_id": user, "console_id": console, "date": day,
            "start_time": time(*start), "end_time": time(*end), "book_status": status}


def test_extensions_are_followed_without_a_gap_even_past_midnight():
    eve = date(2027, 1, 2)
    rows = [row(1, (23, 0), (0, 0), day=eve), row(2, (0, 0), (0, 30), "upcoming"), row(3, (0, 30), (1, 0), "upcoming")]
    assert fod.follow_ons(rows, 1) == {2, 3}


def test_other_sessions_are_left_out():
    rows = [row(1, (12, 0), (13, 0)),
            row(2, (13, 0), (14, 0)),                         # current: already in the station's due
            row(3, (14, 30), (15, 0), "upcoming"),            # a later visit
            row(4, (14, 0), (15, 0), "upcoming", console=4),  # another station
            row(5, (14, 0), (15, 0), "upcoming", user=2)]     # the next gamer
    assert fod.follow_ons(rows, 1) == set() and fod.follow_ons(rows, 99) == set()


@pytest.fixture
def session():
    uri = os.getenv("CAFE_TEST_DATABASE_URL")
    if not uri:
        pytest.skip("CAFE_TEST_DATABASE_URL is required")
    schema = "follow_on_" + uuid.uuid4().hex
    engine = create_engine(uri, connect_args={"options": f"-csearch_path={schema}"})
    with Session(engine) as s:
        s.execute(text(f"CREATE SCHEMA {schema}"))
        s.execute(text("""CREATE TABLE vendor_1_dashboard(book_id int, user_id int, console_id int, date date,
            start_time time, end_time time, book_status text)"""))
        s.execute(text("""CREATE TABLE transactions(booking_id int, vendor_id int, amount float,
            total_with_tax float, settlement_status text)"""))
        yield s
        s.rollback()
    engine.dispose()


def test_group_extension_is_owed_on_the_floor(session, monkeypatch):
    """Booking 1516: 420 booked + 400 food on it, then 210 for the extra half hour."""
    for r in (row(1516, (0, 38), (1, 38)), row(1517, (1, 38), (2, 8), "upcoming")):
        session.execute(text("""INSERT INTO vendor_1_dashboard VALUES
            (:book_id,:user_id,:console_id,:date,:start_time,:end_time,:book_status)"""), r)
    for booking, amount, tax, status in ((1516, 820, 820, "pending"), (1517, 210, 0, "pending"), (1517, 50, 50, "completed")):
        session.execute(text("INSERT INTO transactions VALUES(:b,1,:a,:t,:s)"), {"b": booking, "a": amount, "t": tax, "s": status})
    monkeypatch.setitem(sys.modules, "app", types.ModuleType("app"))
    monkeypatch.setitem(sys.modules, "app.services", types.ModuleType("app.services"))
    monkeypatch.setitem(sys.modules, "app.services.follow_on_dues", fod)
    fn = next(n for n in ast.parse((ROOT / "app/routes.py").read_text()).body
              if isinstance(n, ast.FunctionDef) and n.name == "_apply_follow_on_dues")
    scope = {"db": SimpleNamespace(session=session), "current_app": SimpleNamespace(logger=MagicMock())}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "routes.py", "exec"), scope)
    payload = [{"id": 3, "currentBookingId": 1516, "collectibleAmount": 820.0, "hasPendingCollection": True},
               {"id": 4, "currentBookingId": None, "collectibleAmount": 0.0, "hasPendingCollection": False}]
    dues = {3: 820.0, 4: 0.0}
    scope["_apply_follow_on_dues"](1, payload, dues)
    assert payload[0]["collectibleAmount"] == 1030.0 == dues[3]
    assert payload[1]["collectibleAmount"] == 0.0 and dues[4] == 0.0
    # Once the extension is running the station's own query counts it.
    session.execute(text("UPDATE vendor_1_dashboard SET book_status='current'"))
    assert fod.follow_on_dues(session, 1, {3: 1516}) == {}
