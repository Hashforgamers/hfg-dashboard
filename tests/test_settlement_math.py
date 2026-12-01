"""Settlement rules: who collected the money and what Hash owes the cafe."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("settlement_math", ROOT / "app/services/settlement_math.py")
sm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sm)


def settle(amount, fee, use_case, mode, status="completed", source="dashboard"):
    return sm.settle_row(amount, fee, use_case, mode, status, source)


def test_cash_at_desk_is_never_paid_by_hash():
    row = settle(15, 0, "cash", "cash")
    assert row["collectedBy"] == "cafe"
    assert row["hashOwesCafe"] == 0
    day = sm.empty_day("2026-12-01")
    sm.add_transaction(day, row, 15, 0)
    [day] = sm.finish_days([day], 0)
    totals = sm.totals_for([day], 0)
    assert totals["paid_by_hash_amount"] == 0
    assert totals["pending_amount"] == 0
    assert totals["collected_by_cafe_amount"] == 15


def test_online_app_booking_hash_owes_amount_minus_app_fee():
    row = settle(500, 10, "payment_gateway", "payment_gateway", source="app")
    assert row["collectedBy"] == "hash"
    assert row["channel"] == "app"
    assert row["method"] == "online"
    assert row["hashOwesCafe"] == 490


def test_app_fee_on_pay_at_cafe_is_recovered_from_payout():
    row = settle(300, 6, "pay_at_cafe", "pay_at_cafe", status="pending", source="app")
    assert row["collectedBy"] == "cafe"
    assert row["method"] == "pay_at_cafe_due"
    assert row["dueFromGamer"] == 300
    assert row["hashOwesCafe"] == -6


def test_collected_pay_at_cafe_reports_the_real_method():
    assert settle(300, 6, "pay_at_cafe", "upi", status="completed", source="app")["method"] == "upi"


def test_hash_wallet_and_cafe_wallet_go_to_different_holders():
    assert settle(100, 2, "hash_wallet", "wallet", source="app")["collectedBy"] == "hash"
    assert settle(100, 0, "cafe_wallet", "cafe_wallet")["collectedBy"] == "cafe"


def test_unknown_use_case_falls_back_to_mode():
    assert sm.collected_by(None, "online") == "hash"
    assert sm.collected_by(None, "cash") == "cafe"


def test_payouts_reduce_running_balance_and_opening_balance_carries():
    d1 = sm.empty_day("2026-12-01")
    sm.add_transaction(d1, settle(1000, 20, "payment_gateway", "payment_gateway", source="app"), 1000, 20)
    d2 = sm.empty_day("2026-12-02")
    d2["paid_by_hash_amount"] = 900.0
    rows = sm.finish_days([d1, d2], opening_balance=100)
    assert [r["date"] for r in rows] == ["2026-12-02", "2026-12-01"]
    assert rows[1]["pending_amount"] == 1080
    assert rows[0]["pending_amount"] == 180
    totals = sm.totals_for(rows, 100)
    assert totals["hash_payable_amount"] == 980
    assert totals["pending_amount"] == pytest.approx(180)


def test_refund_on_online_booking_reduces_what_hash_owes():
    assert settle(-200, 0, "payment_gateway", "payment_gateway", source="app")["hashOwesCafe"] == -200
