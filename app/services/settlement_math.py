"""Who collected each payment, and what Hash owes the cafe for it.

One place for the settlement rules so the Transactions report, the
Settlement Report and the downloaded workbook all agree.

Rules, taken from how hfg-booking records money:
- Hash collects online (Razorpay) payments, Hash wallet spends and passes
  bought through Hash. Hash owes the cafe that money minus the app fee.
- Everything else (cash, UPI or card at the desk, pay at cafe, monthly
  credit, cafe wallet) is collected by the cafe itself. Hash owes nothing
  for it, but the app fee on an app booking the cafe collected is still
  due to Hash, so it is taken from the next payout.
- The app fee is the only deduction Hash records today
  (Transaction.app_fee_amount, set by resolve_app_fee_amount for app
  bookings only). No gateway charge or GST on the app fee is stored.
- GST on a booking is the cafe's own tax on its sale. It is shown for the
  cafe's records and is never deducted by Hash.
"""
from __future__ import annotations

HASH_COLLECTED_USE_CASES = {"payment_gateway", "hash_wallet", "hash_global_pass"}
HASH_COLLECTED_MODES = {"payment_gateway", "gateway", "online", "hash_wallet"}
CAFE_USE_CASES = {
    "cash", "upi", "card", "pay_at_cafe", "monthly_credit", "cafe_wallet",
    "cafe_specific_pass", "free",
}
DONE_STATUSES = {"done", "settled", "completed", "paid_to_vendor", "paid"}
PENDING_STATUSES = {"pending", "due", "unpaid"}
PAYOUT_DONE_STATUSES = {"SUCCESS", "COMPLETED", "PAID", "DONE"}

METHOD_LABELS = {
    "cash": "Cash",
    "upi": "UPI",
    "card": "Card",
    "online": "Online (paid in Hash app)",
    "hash_wallet": "Hash wallet",
    "hash_pass": "Pass bought on Hash",
    "cafe_wallet": "Cafe wallet",
    "pay_at_cafe_due": "Pay at cafe (not collected yet)",
    "pay_at_cafe": "Pay at cafe (collected)",
    "monthly_credit_due": "Monthly credit (due from gamer)",
    "monthly_credit": "Monthly credit (collected)",
    "cafe_pass": "Cafe pass",
    "free": "Free / complimentary",
    "other": "Other",
}

CHANNEL_LABELS = {
    "app": "Booked in Hash app",
    "dashboard": "Booked from dashboard",
    "kiosk": "Started at cafe PC kiosk",
    "import": "Imported history",
    "cafe_wallet": "Cafe wallet desk",
}


def _norm(value) -> str:
    return str(value or "").strip().lower()


def channel_key(source_channel) -> str:
    source = _norm(source_channel)
    if source == "app":
        return "app"
    if source == "kiosk":
        return "kiosk"
    if source == "excel_import":
        return "import"
    if source == "cafe_wallet":
        return "cafe_wallet"
    return "dashboard"


def collected_by(payment_use_case, mode_of_payment) -> str:
    """'hash' when the money went to Hash, otherwise 'cafe'."""
    use_case = _norm(payment_use_case)
    if use_case in HASH_COLLECTED_USE_CASES:
        return "hash"
    if use_case in CAFE_USE_CASES:
        return "cafe"
    return "hash" if _norm(mode_of_payment) in HASH_COLLECTED_MODES else "cafe"


def method_key(payment_use_case, mode_of_payment, settlement_status=None) -> str:
    use_case = _norm(payment_use_case)
    mode = _norm(mode_of_payment)
    status = _norm(settlement_status)
    key = use_case or mode
    if key in {"payment_gateway", "gateway", "online"}:
        return "online"
    if key in {"hash_wallet", "wallet"}:
        return "hash_wallet"
    if key == "hash_global_pass":
        return "hash_pass"
    if key in {"pay_at_cafe", "monthly_credit"}:
        if status in PENDING_STATUSES or not status:
            return f"{key}_due"
        if mode in {"cash", "upi", "card"}:
            return mode
        return key
    if key in {"pass", "cafe_specific_pass", "date_pass", "hour_pass"}:
        return "cafe_pass"
    if key in {"cafe_upi"}:
        return "upi"
    if key in METHOD_LABELS:
        return key
    return "other"


def settle_row(amount, app_fee, payment_use_case, mode_of_payment, settlement_status, source_channel) -> dict:
    """Settlement view of one transaction. Amounts in rupees."""
    amount = round(float(amount or 0), 2)
    app_fee = round(float(app_fee or 0), 2)
    who = collected_by(payment_use_case, mode_of_payment)
    method = method_key(payment_use_case, mode_of_payment, settlement_status)
    status = _norm(settlement_status)
    due_from_gamer = amount if who == "cafe" and method.endswith("_due") else 0.0
    return {
        "channel": channel_key(source_channel),
        "method": method,
        "methodLabel": METHOD_LABELS.get(method, "Other"),
        "collectedBy": who,
        "collectedByHash": amount if who == "hash" else 0.0,
        "collectedByCafe": amount if who == "cafe" else 0.0,
        "dueFromGamer": round(due_from_gamer, 2),
        # Positive: Hash pays the cafe. Negative: the cafe owes Hash the fee.
        "hashOwesCafe": round((amount - app_fee) if who == "hash" else -app_fee, 2),
        "isPending": status in PENDING_STATUSES,
    }


def empty_day(day_key: str) -> dict:
    return {
        "date": day_key,
        "bookings_count": 0,
        "gross_amount": 0.0,
        "app_fee_amount": 0.0,
        "net_amount": 0.0,
        "collected_by_cafe_amount": 0.0,
        "collected_by_hash_amount": 0.0,
        "app_fee_on_cafe_collected_amount": 0.0,
        "due_from_gamers_amount": 0.0,
        "hash_payable_amount": 0.0,
        "paid_by_hash_amount": 0.0,
        "pending_amount": 0.0,
        "done_count": 0,
        "pending_count": 0,
    }


def add_transaction(day: dict, settled: dict, amount, app_fee) -> None:
    amount = float(amount or 0)
    app_fee = float(app_fee or 0)
    day["bookings_count"] += 1
    day["gross_amount"] += amount
    day["app_fee_amount"] += app_fee
    day["net_amount"] += amount - app_fee
    day["collected_by_cafe_amount"] += settled["collectedByCafe"]
    day["collected_by_hash_amount"] += settled["collectedByHash"]
    if settled["collectedBy"] == "cafe":
        day["app_fee_on_cafe_collected_amount"] += app_fee
    day["due_from_gamers_amount"] += settled["dueFromGamer"]
    day["hash_payable_amount"] += settled["hashOwesCafe"]
    if settled["isPending"]:
        day["pending_count"] += 1
    else:
        day["done_count"] += 1


def finish_days(days: list[dict], opening_balance: float) -> list[dict]:
    """Round, and carry the running balance Hash still owes, oldest first.

    pending_amount on a day is what Hash still owed the cafe at the end of
    that day: opening balance + payable so far - payouts so far.
    """
    balance = float(opening_balance or 0)
    for day in sorted(days, key=lambda d: d["date"]):
        balance += day["hash_payable_amount"] - day["paid_by_hash_amount"]
        day["pending_amount"] = balance
        for key, value in list(day.items()):
            if isinstance(value, float):
                day[key] = round(value, 2)
    return sorted(days, key=lambda d: d["date"], reverse=True)


def totals_for(days: list[dict], opening_balance: float) -> dict:
    money = (
        "gross_amount", "app_fee_amount", "net_amount", "collected_by_cafe_amount",
        "collected_by_hash_amount", "app_fee_on_cafe_collected_amount",
        "due_from_gamers_amount", "hash_payable_amount", "paid_by_hash_amount",
    )
    totals = {key: round(sum(d[key] for d in days), 2) for key in money}
    totals["bookings_count"] = sum(d["bookings_count"] for d in days)
    totals["done_count"] = sum(d["done_count"] for d in days)
    totals["pending_count"] = sum(d["pending_count"] for d in days)
    totals["opening_balance"] = round(float(opening_balance or 0), 2)
    totals["pending_amount"] = round(
        totals["opening_balance"] + totals["hash_payable_amount"] - totals["paid_by_hash_amount"], 2
    )
    return totals
