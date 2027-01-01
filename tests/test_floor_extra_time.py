"""getConsoles adds unpaid PC time on a booking to the station's due."""
import ast
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]


def project(monkeypatch, payload, dues):
    asked = []

    def booking_extra_dues(vendor_id, consoles):
        asked.append((vendor_id, consoles))
        if isinstance(dues, Exception):
            raise dues
        return dues
    for name in ("app", "app.services"):
        module = types.ModuleType(name)
        module.__path__ = []
        monkeypatch.setitem(sys.modules, name, module)
    engine = types.ModuleType("app.services.session_extensions")
    engine.booking_extra_dues = booking_extra_dues
    monkeypatch.setitem(sys.modules, engine.__name__, engine)
    tree = ast.parse((ROOT / "app/routes.py").read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_apply_booking_extra_time")
    scope = {"db": MagicMock(), "current_app": SimpleNamespace(logger=MagicMock())}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "routes.py", "exec"), scope)
    scope["_apply_booking_extra_time"](1, payload)
    return asked


def station(cid, booking=None, qr=None, due=0.0):
    return {"id": cid, "currentBookingId": booking, "currentQrSessionId": qr,
            "collectibleAmount": due, "hasPendingCollection": due > 0}


def test_extended_booking_owes_both_hours(monkeypatch):
    payload = [station(10, 1480, due=100.0), station(11, 1481, due=100.0), station(12)]
    asked = project(monkeypatch, payload, {10: 10000, 11: 0})
    assert asked == [(1, {10: 1480, 11: 1481})]
    assert payload[0]["collectibleAmount"] == 200.0 and payload[0]["extraTimeDue"] == 100.0
    assert payload[1] == station(11, 1481, due=100.0) and payload[2] == station(12)


def test_prepaid_booking_with_unpaid_extra_time_is_due(monkeypatch):
    payload = [station(10, 1480)]
    project(monkeypatch, payload, {10: 5000})
    assert payload[0]["collectibleAmount"] == 50.0 and payload[0]["hasPendingCollection"] is True


def test_qr_session_is_not_counted_twice(monkeypatch):
    payload = [station(10, 1480, qr="qr1", due=100.0)]
    assert project(monkeypatch, payload, {10: 10000}) == []
    assert payload[0]["collectibleAmount"] == 100.0


def test_failure_keeps_the_booking_due(monkeypatch):
    payload = [station(10, 1480, due=100.0)]
    project(monkeypatch, payload, RuntimeError("db"))
    assert payload == [station(10, 1480, due=100.0)]
