"""Bulk TV-size input used by the pricing screen's console links."""
import importlib.util
from pathlib import Path
import pytest

_spec = importlib.util.spec_from_file_location(
    "console_screen_sizes", Path(__file__).resolve().parents[1] / "app/services/console_screen_sizes.py")
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)


def test_sizes_parse_ids_and_allow_clearing():
    assert mod.parse_screen_sizes({"sizes": {"12": 55, 13: "65", "14": None, "15": ""}}) == {12: 55, 13: 65, 14: None, 15: None}


@pytest.mark.parametrize("payload", [None, {}, {"sizes": {}}, {"sizes": []}, {"sizes": {"x": 55}}, {"sizes": {"0": 55}},
                                     {"sizes": {"1": 0}}, {"sizes": {"1": 1001}}, {"sizes": {"1": True}}, {"sizes": {"1": 55.5}},
                                     {"sizes": {"1": "55 inch"}}])
def test_bad_payloads_are_refused(payload):
    with pytest.raises(ValueError):
        mod.parse_screen_sizes(payload)


def test_batch_limit():
    with pytest.raises(ValueError):
        mod.parse_screen_sizes({"sizes": {str(i): 50 for i in range(1, mod.MAX_CONSOLES + 2)}})


def test_route_and_permission_are_registered():
    root = Path(__file__).resolve().parents[1]
    assert "/vendor/<int:vendor_id>/console-screen-sizes" in (root / "app/routes.py").read_text()
    assert "console-screen-sizes" in (root / "app/middleware/rbac_guard.py").read_text()
