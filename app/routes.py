from datetime import timezone as dt_timezone
from app.services.kiosk_security import transactional_device, vendor_assignment
from app.services.kiosk_runtime import secure_start
from flask import Blueprint, Response, request, jsonify, current_app, g
from datetime import datetime,timedelta
from typing import Dict, Any
import re
import time
import threading
import hashlib
import json
import os
import requests
from flask_jwt_extended import jwt_required
from .models.transaction import Transaction
from app.extension.extensions import db
from sqlalchemy import cast, Date, text, func
from sqlalchemy import case
from app.services.console_service import ConsoleService
from app.services import form_validation as fv

from .models.console import Console
from .models.availableGame import AvailableGame, available_game_console
from .models.booking import Booking
from .models.passModels import CafePass
from .models.passModels import PassType
from .models.passModels import UserPass
from .models.physicalAddress import PhysicalAddress
from .models.contactInfo import ContactInfo
from .models.vendorDaySlotConfig import VendorDaySlotConfig
from .models.amenity import Amenity
from app.models.vendorProfileImage import VendorProfileImage
from app.services.cloudinary_profile_service import CloudinaryProfileImageService
from app.models.website import Website 
from app.models.bankTransferDetails import BankTransferDetails, PayoutTransaction
# Add these imports with your existing model imports
from app.models.paymentMethod import PaymentMethod
from app.models.paymentVendorMap import PaymentVendorMap
from app.models.bookingExtraService import BookingExtraService
from app.models.bookingSquadMember import BookingSquadMember
from app.services.saved_gamers import saved_gamers
from app.services.squad_gamers import friend_visits, players_by_booking
from app.services.gamer_visits import bill, group_charges, play_visits, visit_day
from app.models.vendorTaxProfile import VendorTaxProfile

from .models.hardwareSpecification import HardwareSpecification
from .models.maintenanceStatus import MaintenanceStatus
from .models.priceAndCost import PriceAndCost
from .models.slot import Slot
from .models.user import User
from .models.additionalDetails import AdditionalDetails
from sqlalchemy.orm import joinedload, selectinload
from collections import defaultdict
from sqlalchemy import and_
from sqlalchemy.exc import SQLAlchemyError

from app.services.payload_formatters import format_current_slot_item
from app.services import settlement_math
 
from collections import Counter

from datetime import datetime, timedelta, date
from app.services.websocket_service import socketio, _emit_to_kiosk
from zoneinfo import ZoneInfo

from app.models.vendor import Vendor  # adjust import as per your structure
from app.models.uploadedImage import Image
from app.models.documentSubmitted import DocumentSubmitted
from app.models.timing import Timing
from app.models.openingDay import OpeningDay
from app.models.businessRegistration import BusinessRegistration
from app.models.vendorAccount import VendorAccount
from app.models.extraServiceCategory import ExtraServiceCategory
from app.models.bookingExtraService import BookingExtraService
from app.models.extraServiceMenu import ExtraServiceMenu
from app.services.extra_service_service import ExtraServiceService
from app.services import menu_photos
from app.models.console_link_session import ConsoleLinkSession
from app.services.console_catalog_service import (
    get_merged_console_catalog,
    get_vendor_console_overrides,
    legacy_console_group,
    normalize_console_slug,
    resolve_console_capabilities,
    set_vendor_console_override_active,
    upsert_vendor_console_override,
)

WEEKDAY_ORDER = ["mon","tue","wed","thu","fri","sat","sun"]
GSTIN_REGEX = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
STATE_CODE_REGEX = re.compile(r"^[0-9A-Z]{2}$")
LANDING_PAGE_CACHE_TTL_SEC = 5
_landing_page_cache = {}
_landing_page_cache_lock = threading.Lock()
LANDING_HISTORY_DAYS = 1
LANDING_UPCOMING_DAYS_AHEAD = 7
CONSOLES_CACHE_TTL_SEC = 10
_vendor_consoles_cache = {}
_vendor_consoles_cache_lock = threading.Lock()
VENDOR_PASSES_CACHE_TTL_SEC = int(os.getenv("VENDOR_PASSES_CACHE_TTL_SEC", "30"))
_vendor_passes_cache = {}
_vendor_passes_cache_lock = threading.Lock()
_vendor_exists_cache = {}
_vendor_exists_cache_lock = threading.Lock()
REQUIRED_VENDOR_DOCUMENT_TYPES = [
    "business_registration",
    "owner_identification_proof",
    "tax_identification_number",
    "bank_acc_details",
]


def _invalidate_vendor_caches(vendor_id: int):
    key = f"vendor:{int(vendor_id)}"
    with _landing_page_cache_lock:
        _landing_page_cache.pop(key, None)
    with _vendor_consoles_cache_lock:
        _vendor_consoles_cache.pop(key, None)
    with _vendor_passes_cache_lock:
        _vendor_passes_cache.pop((int(vendor_id), False), None)
        _vendor_passes_cache.pop((int(vendor_id), True), None)
    with _vendor_exists_cache_lock:
        _vendor_exists_cache.pop(int(vendor_id), None)


def _parse_bool_flag(raw_value, default=False):
    if raw_value is None:
        return bool(default)
    if isinstance(raw_value, bool):
        return raw_value
    if isinstance(raw_value, (int, float)):
        return raw_value != 0
    return str(raw_value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _vendor_exists(vendor_id: int) -> bool:
    vendor_id = int(vendor_id)
    now_ts = time.time()
    with _vendor_exists_cache_lock:
        cached = _vendor_exists_cache.get(vendor_id)
        if cached and cached.get("expires_at", 0) > now_ts:
            return bool(cached.get("exists"))

    exists_row = db.session.execute(
        text("SELECT 1 AS ok FROM vendors WHERE id = :vendor_id LIMIT 1"),
        {"vendor_id": vendor_id},
    ).fetchone()
    exists_flag = bool(exists_row)

    with _vendor_exists_cache_lock:
        _vendor_exists_cache[vendor_id] = {
            "exists": exists_flag,
            "expires_at": now_ts + 300,  # 5 min vendor existence cache
        }
    return exists_flag


def _ensure_vendor_notification_preferences_table() -> None:
    db.session.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS vendor_notification_preferences (
                vendor_id INTEGER PRIMARY KEY REFERENCES vendors(id) ON DELETE CASCADE,
                app_booking_notifications_enabled BOOLEAN NOT NULL DEFAULT TRUE,
                pay_at_cafe_enabled BOOLEAN NOT NULL DEFAULT TRUE,
                hash_wallet_enabled BOOLEAN NOT NULL DEFAULT TRUE,
                payment_gateway_enabled BOOLEAN NOT NULL DEFAULT TRUE,
                pass_enabled BOOLEAN NOT NULL DEFAULT TRUE,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
        )
    )


def _default_vendor_notification_preferences(vendor_id: int) -> Dict[str, Any]:
    return {
        "vendor_id": int(vendor_id),
        "app_booking_notifications_enabled": True,
        "pay_at_cafe_enabled": True,
        "hash_wallet_enabled": True,
        "payment_gateway_enabled": True,
        "pass_enabled": True,
    }


def _coerce_bool(raw: Any, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return raw != 0
    return str(raw).strip().lower() in {"1", "true", "yes", "y", "on"}


def _ensure_bank_details_audit_table() -> None:
    db.session.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS bank_details_audit (
                id BIGSERIAL PRIMARY KEY,
                vendor_id INTEGER NOT NULL REFERENCES vendors(id) ON DELETE CASCADE,
                bank_details_id INTEGER NULL REFERENCES bank_transfer_details(id) ON DELETE SET NULL,
                change_type VARCHAR(20) NOT NULL DEFAULT 'updated',
                payment_mode VARCHAR(20) NULL,
                account_holder_name VARCHAR(120) NULL,
                bank_name VARCHAR(120) NULL,
                account_number_masked VARCHAR(64) NULL,
                ifsc_code VARCHAR(20) NULL,
                upi_id_masked VARCHAR(120) NULL,
                verification_status VARCHAR(20) NULL,
                is_verified BOOLEAN NULL,
                changed_by_staff_id VARCHAR(64) NULL,
                changed_by_name VARCHAR(120) NULL,
                changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                verified_by_name VARCHAR(120) NULL,
                verified_at TIMESTAMPTZ NULL
            );
            CREATE INDEX IF NOT EXISTS idx_bank_details_audit_vendor_changed_at
            ON bank_details_audit(vendor_id, changed_at DESC);
            """
        )
    )


def _mask_upi_id(upi_id):
    if not upi_id:
        return None
    upi_id = str(upi_id)
    if len(upi_id) <= 4:
        return '****'
    return '****' + upi_id[4:]


def _mask_account_number(account_number):
    if not account_number:
        return None
    account_number = str(account_number)
    if len(account_number) <= 4:
        return account_number
    return 'X' * (len(account_number) - 4) + account_number[-4:]

dashboard_service = Blueprint("dashboard_service", __name__)
IST = ZoneInfo("Asia/Kolkata")
LIFECYCLE_ORDER = {
    "upcoming": 1,
    "current": 2,
    "completed": 3,
    "discarded": 3,
    "no_show": 3,
    "cancelled": 3,
    "canceled": 3,
    "rejected": 3,
}

KIOSK_GRACE_MIN = 30


def _resolve_console_group_from_name(console_name: str, vendor_id: int = None) -> str:
    capabilities = resolve_console_capabilities(vendor_id=vendor_id, raw_console=console_name)
    return legacy_console_group(capabilities.get("slug") or console_name, capabilities=capabilities)


def _booking_start_eligibility(slot_date, start_time, end_time):
    """
    Rules:
    - Current IST time may be up to five minutes before scheduled start.
    - Scheduled end remains unchanged, including overnight sessions.
    """
    now_ist = datetime.now(IST).replace(tzinfo=None)
    if not slot_date or not start_time or not end_time:
        return False, "Booking schedule is incomplete."

    slot_day = slot_date if isinstance(slot_date, date) else None
    if slot_day is None:
        return False, "Booking schedule is incomplete."

    start_dt = datetime.combine(slot_day, start_time)
    end_dt = datetime.combine(slot_day, end_time)
    if end_dt <= start_dt:
        end_dt = end_dt + timedelta(days=1)

    if now_ist < start_dt - timedelta(minutes=5):
        return False, "Session can be started up to 5 minutes before its scheduled time."
    if now_ist > end_dt:
        return False, "Slot end time has passed. Cannot start session."
    return True, ""


def _build_session_identifier(booking_id, slot_date, start_time, end_time):
    raw = f"{booking_id}|{slot_date}|{start_time}|{end_time}"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]
    return f"sess-{booking_id}-{digest}"


def _normalize_lifecycle(book_status: str, row_date, start_time=None, end_time=None):
    """A clock boundary never completes a started session."""
    status = str(book_status or "upcoming").strip().lower()
    if status not in LIFECYCLE_ORDER:
        status = "upcoming"
    return status


def _normalize_status_key(value):
    return str(value or "").strip().lower().replace("-", "_").replace(" ", "_")


def _derive_booking_outcome(lifecycle_status: str, booking_record_status: str):
    normalized_lifecycle = _normalize_status_key(lifecycle_status)
    normalized_record = _normalize_status_key(booking_record_status)
    candidates = [normalized_record, normalized_lifecycle]

    if any(
        item in {"no_show", "noshow", "discarded", "absent", "missed"}
        for item in candidates
    ):
        return "no_show", "No Show", "No Show"

    not_played_reason_map = {
        "cancelled": "Cancelled",
        "canceled": "Cancelled",
        "rejected": "Rejected",
        "verification_failed": "Payment Failed",
        "payment_failed": "Payment Failed",
        "failed": "Failed",
        "expired": "Expired",
        "void": "Voided",
        "declined": "Declined",
        "refunded": "Refunded",
        "not_played": "Not Played",
    }
    for item in candidates:
        if item in not_played_reason_map:
            return "not_played", "Not Played", not_played_reason_map[item]

    # Default terminal outcome for historical sessions.
    return "played", "Played", "Completed"

def _meal_sale_label(items):
    parts = [f"{int(i.get('quantity') or 1)}× {i.get('name')}" for i in (items or []) if isinstance(i, dict)]
    text_ = ", ".join(parts[:4]) + (f" +{len(parts) - 4} more" if len(parts) > 4 else "")
    return f"Food & drinks only · {text_}" if text_ else "Food & drinks only"


def _meal_return_label(items):
    parts = [f"{int(i.get('quantity') or 1)}× {i.get('name')}" for i in (items or []) if isinstance(i, dict)]
    text_ = ", ".join(parts[:4]) + (f" +{len(parts) - 4} more" if len(parts) > 4 else "")
    return f"Food return · {text_}" if text_ else "Food return"


def _label_meal_returns(rows):
    """Name refunds for returned food and drinks (hfg-booking meal_returns)."""
    refunds = {row["id"]: row for row, _checkout, _game in rows if row.get("bookingType") == "meal_return"}
    if not refunds:
        return
    items = {}
    try:
        if db.session.execute(text("SELECT to_regclass('meal_returns')")).scalar():
            for tx_id, name, qty in db.session.execute(
                text("SELECT refund_transaction_id, item_name, quantity FROM meal_returns "
                     "WHERE refund_transaction_id = ANY(:ids) ORDER BY id"),
                {"ids": list(refunds)},
            ).all():
                items.setdefault(tx_id, []).append({"name": name, "quantity": qty})
    except Exception:
        db.session.rollback()
        current_app.logger.warning("transactionReport: could not load meal return items")
    for tx_id, row in refunds.items():
        row["label"] = _meal_return_label(items.get(tx_id))


def _returned_quantities(line_ids):
    """{booking_extra_services.id: returned_quantity}; empty before hfg-booking's 20261221_meal_returns.sql."""
    if not line_ids:
        return {}
    try:
        with db.session.begin_nested():
            return {int(i): int(q or 0) for i, q in db.session.execute(
                text("SELECT id, returned_quantity FROM booking_extra_services WHERE id = ANY(:ids)"),
                {"ids": [int(i) for i in line_ids]},
            ).all()}
    except Exception:
        return {}


def _label_meal_sales(rows):
    """Name desk food sales (no gaming session) and list what was sold."""
    _label_meal_returns(rows)
    sales = {row["id"]: row for row, _checkout, _game in rows if row.get("bookingType") == "meals_only"}
    if not sales:
        return
    items = {}
    try:
        if db.session.execute(text("SELECT to_regclass('desk_meal_sales')")).scalar():
            items = dict(db.session.execute(
                text("SELECT transaction_id, items FROM desk_meal_sales WHERE transaction_id = ANY(:ids)"),
                {"ids": list(sales)},
            ).all())
    except Exception:
        db.session.rollback()
        current_app.logger.warning("transactionReport: could not load desk meal sale items")
    for tx_id, row in sales.items():
        row["label"] = _meal_sale_label(items.get(tx_id))


def _attach_staff_family(vendor_id, rows):
    """Name the employee and their family member on every charge of a staff family booking.

    hfg-booking writes staff_family_bookings (20261224_staff_family.sql)."""
    if not db.session.execute(text("SELECT to_regclass('staff_family_bookings')")).scalar():
        return
    families = {f["booking_id"]: f for f in db.session.execute(text(
        "SELECT booking_id, staff_id, staff_name, staff_role, member_name, relation "
        "FROM staff_family_bookings WHERE vendor_id=:v"), {"v": vendor_id}).mappings()}
    for row, _, _ in rows:
        family = families.get(row["bookingId"])
        if family:
            row["staffFamily"] = {
                "staffId": family["staff_id"], "staffName": family["staff_name"], "staffRole": family["staff_role"],
                "memberName": family["member_name"], "relation": family["relation"],
            }


def _group_checkout_transactions(rows):
    """Combine slot charges from the same checkout for the report."""
    from math import fsum

    money_fields = (
        "amount", "originalAmount", "discountedAmount", "baseAmount", "mealsAmount",
        "controllerAmount", "waiveOffAmount", "appFeeAmount", "netAmount", "taxableAmount",
        "cgstAmount", "sgstAmount", "igstAmount", "totalWithTax", "hashOwesCafe",
    )
    group_fields = (
        "userId", "slotDate", "playDate", "bookingType", "modeOfPayment", "paymentUseCase",
        "settlementStatus", "sourceChannel", "staffId", "gstRate",
    )
    groups = {}
    for row, checkout_id, game_id in rows:
        if checkout_id is not None and row["bookingType"] in {"direct", "pay_at_cafe"}:
            key = (checkout_id, game_id, *(row[field] for field in group_fields))
        else:
            key = (None, row["id"])
        groups.setdefault(key, []).append(row)

    result = []
    for charges in groups.values():
        booking_ids = {charge["bookingId"] for charge in charges}
        if len(charges) == 1 or len(booking_ids) != len(charges):
            result.extend(charges)
            continue
        summary = dict(charges[0], bookingId=min(booking_ids),
                       transactionIds=[tx_id for charge in charges for tx_id in charge["transactionIds"]])
        for field in money_fields:
            summary[field] = round(fsum(float(charge[field] or 0) for charge in charges), 2)
        played = [charge for charge in charges if charge.get("playStart")]
        if played:
            ends = [charge["playEnd"] for charge in played]
            summary["playStart"] = min(charge["playStart"] for charge in played)
            summary["playEnd"] = max(ends) if all(ends) else None
        # Each slot of the checkout may have been played on its own station.
        stations = {}
        for station in (station for charge in charges for station in charge.get("stations") or []):
            known = stations.setdefault(station["id"], dict(station))
            known["games"] = list(dict.fromkeys(known["games"] + station["games"]))
            known["picked_game"] = known["picked_game"] or station["picked_game"]
        if stations:
            summary["stations"] = list(stations.values())
        result.append(summary)
    return result


def _split_of(txn):
    """The payment this row was split from: hfg-booking stores each way of paying as its own row."""
    root = str(getattr(txn, "reference_id", None) or "").partition("split:")
    return int(root[2]) if not root[0] and root[1] and root[2].isdigit() else None


def _settlement_fields(amount, app_fee, use_case, mode, status, source):
    """Who collected the money and what Hash owes for it (see settlement_math)."""
    settled = settlement_math.settle_row(amount, app_fee, use_case, mode, status, source)
    return {
        "channel": settled["channel"], "paymentMethod": settled["method"],
        "paymentMethodLabel": settled["methodLabel"], "collectedBy": settled["collectedBy"],
        "hashOwesCafe": settled["hashOwesCafe"],
    }


def _transaction_local_stamp(txn):
    """Transactions store UTC date/time; Excel history imports store cafe-local time."""
    if not txn.booking_date:
        return None
    moment = datetime.combine(txn.booking_date, txn.booking_time or datetime.min.time())
    if str(txn.source_channel or "") == "excel_import":
        return moment
    # India has kept a fixed UTC+05:30 with no daylight saving since 1945;
    # plain addition is the same answer as a zone lookup and far cheaper per row.
    return moment + timedelta(hours=5, minutes=30)


# Desk money held in the cafe wallet ledger (top-ups, extra-time and food
# collections, refunds). Wallet spend is not listed: it was already counted
# when the money came in as a top-up.
CAFE_LEDGER_REPORT_KINDS = {
    "topup": ("wallet_topup", "Wallet top-up"),
    "session_collection": ("extra_time_collection", "Extra time collected"),
    "food_collection": ("food_collection", "Food collected"),
    "refund": ("wallet_refund", "Wallet refund"),
}


def _cafe_wallet_report_rows(vendor_id, from_date, to_date):
    try:
        from app.models.cafe_wallet import CafeLedger, replaced_entry
    except ImportError:
        return []
    if not db.session.execute(text("SELECT to_regclass('cafe_wallet_ledger')")).scalar():
        return []
    start = datetime.combine(from_date, datetime.min.time()).replace(tzinfo=IST).astimezone(dt_timezone.utc).replace(tzinfo=None)
    end = datetime.combine(to_date + timedelta(days=1), datetime.min.time()).replace(tzinfo=IST).astimezone(dt_timezone.utc).replace(tzinfo=None)
    entries = (
        db.session.query(CafeLedger, User.name)
        .outerjoin(User, User.id == CafeLedger.user_id)
        .filter(CafeLedger.vendor_id == vendor_id, CafeLedger.kind.in_(list(CAFE_LEDGER_REPORT_KINDS)),
                CafeLedger.amount != 0, CafeLedger.created_at >= start, CafeLedger.created_at < end, ~replaced_entry())
        .order_by(CafeLedger.created_at.desc())
        .all()
    )
    rows = []
    for entry, user_name in entries:
        local = entry.created_at.replace(tzinfo=dt_timezone.utc).astimezone(IST).replace(tzinfo=None)
        amount = round(int(entry.amount) / 100.0, 2)
        booking_type, label = CAFE_LEDGER_REPORT_KINDS[entry.kind]
        rows.append({
            "id": f"wallet-{entry.id}", "bookingId": None, "source": "cafe_wallet", "label": label,
            "slotDate": local.strftime("%Y-%m-%d"), "playDate": local.strftime("%Y-%m-%d"),
            "slotTime": local.strftime("%I:%M %p"), "_sortStamp": local.strftime("%H:%M:%S"),
            "userName": user_name or f"Gamer {entry.user_id}", "userId": entry.user_id,
            "amount": amount, "originalAmount": amount, "discountedAmount": 0.0,
            "modeOfPayment": entry.method or "cafe_wallet", "paymentUseCase": "cafe_wallet",
            "bookingType": booking_type, "settlementStatus": "completed",
            "bookedOn": local.strftime("%Y-%m-%d"), "sourceChannel": "cafe_wallet",
            "staffId": entry.actor_id, "staffName": entry.actor_name, "staffRole": None,
            "baseAmount": amount, "mealsAmount": 0.0, "controllerAmount": 0.0, "waiveOffAmount": 0.0,
            "appFeeAmount": 0.0, "netAmount": amount, "taxableAmount": amount, "gstRate": 0.0,
            "cgstAmount": 0.0, "sgstAmount": 0.0, "igstAmount": 0.0, "totalWithTax": amount,
            "reason": entry.reason, "_shiftId": getattr(entry, "shift_id", None),
            "_sessionId": getattr(entry, "session_id", None) if entry.kind == "session_collection" else None,
            **_settlement_fields(amount, 0.0, entry.method or "cafe_wallet", entry.method, "completed", "cafe_wallet"),
            "walletKind": entry.kind,
            # What Edit payment changes: extra time the desk took by cash, UPI or card.
            "collectionId": entry.id if entry.kind == "session_collection" and entry.method in ("cash", "cafe_upi", "upi", "card") else None,
        })
    return rows


def _attach_play_times(vendor_id, rows):
    """When the gamer of each row started and stopped playing ("playStart", "playEnd"; cafe-local time),
    and "visitId": the first booking of the visit, shared by a session and the bookings that extended it,
    and "stations": where they played and which games.

    "playEnd" is None while they still play; rows without play (food, top-ups) get neither."""
    keys = {}
    for row in rows:
        # Extra time taken at the desk names its booking, or its scan-and-play session.
        session = str(row.get("_sessionId") or "")
        keys[row["id"]] = row.get("bookingId") or (int(session) if session.isdigit() else session or None)
    wanted = set(keys.values()) - {None}
    if not wanted:
        return
    try:
        from app.services import playtime_report
        now = datetime.utcnow() + playtime_report.IST_OFFSET
        raw = playtime_report.load_times(
            vendor_id, [k for k in wanted if isinstance(k, int)], [k for k in wanted if isinstance(k, str)], now)
        found, visits = playtime_report.times(raw), playtime_report.visits(raw)
    except Exception as exc:
        # The money report must still open without them.
        db.session.rollback()
        current_app.logger.warning("Play times skipped vendor=%s error=%s", vendor_id, exc)
        return
    try:
        stations = playtime_report.stations(raw, playtime_report.load_stations(vendor_id, raw))
    except Exception as exc:
        db.session.rollback()
        current_app.logger.warning("Stations skipped vendor=%s error=%s", vendor_id, exc)
        stations = {}
    for row in rows:
        if keys[row["id"]] in found:
            start, end = found[keys[row["id"]]]
            row["playStart"] = start.isoformat(timespec="minutes")
            row["playEnd"] = end.isoformat(timespec="minutes") if end else None
        if keys[row["id"]] in visits:
            row["visitId"] = visits[keys[row["id"]]]
        if keys[row["id"]] in stations:
            row["stations"] = stations[keys[row["id"]]]


def _attach_shift_names(vendor_id, from_date, to_date, report):
    """Name the drawer shift of each row ("shiftStaff", "shiftId") for reports and CSV downloads."""
    try:
        from app.services.cafe_shift_service import shift_windows
        if not db.session.execute(text("SELECT to_regclass('cafe_staff_shifts')")).scalar():
            return
        start = datetime.combine(from_date - timedelta(days=1), datetime.min.time())
        end = datetime.combine(to_date + timedelta(days=2), datetime.min.time())
        windows = shift_windows(vendor_id, start, end)
    except Exception as exc:
        db.session.rollback()
        current_app.logger.warning("Shift attribution skipped vendor=%s error=%s", vendor_id, exc)
        return
    from app.services.cafe_shift_service import shift_at
    names = {shift_id: staff for _, _, shift_id, staff in windows}
    for row in report:
        shift_id = row.get("_shiftId")
        if shift_id:
            row["shiftId"], row["shiftStaff"] = shift_id, names.get(shift_id)
            continue
        match = shift_at(windows, row.get("_recordedAt"))
        row["shiftId"], row["shiftStaff"] = (match[0], match[1]) if match else (None, None)


# The longest range one report request may cover. A wider range is refused
# with a clear message instead of tying up the worker.
TRANSACTION_REPORT_MAX_DAYS = 400

_TRANSACTION_REPORT_COLUMNS = (
    Transaction.id, Transaction.booking_id, Transaction.user_id, Transaction.user_name,
    Transaction.booking_date, Transaction.booking_time, Transaction.booked_date,
    Transaction.amount, Transaction.original_amount, Transaction.discounted_amount,
    Transaction.mode_of_payment, Transaction.payment_use_case, Transaction.booking_type,
    Transaction.settlement_status, Transaction.source_channel,
    Transaction.initiated_by_staff_id, Transaction.initiated_by_staff_name,
    Transaction.initiated_by_staff_role,
    Transaction.base_amount, Transaction.meals_amount, Transaction.controller_amount,
    Transaction.waive_off_amount, Transaction.app_fee_amount,
    Transaction.taxable_amount, Transaction.gst_rate, Transaction.cgst_amount,
    Transaction.sgst_amount, Transaction.igst_amount, Transaction.total_with_tax,
    Transaction.created_at,
)


def _transaction_report_row(txn, user_name):
    """One report row. txn is a plain column row, not an ORM object."""
    local_stamp = _transaction_local_stamp(txn)
    base_amount = float(txn.base_amount or 0)
    meals_amount = float(txn.meals_amount or 0)
    controller_amount = float(txn.controller_amount or 0)
    waive_off_amount = float(txn.waive_off_amount or 0)
    gst_rate = float(txn.gst_rate or 0)
    amount = float(txn.amount or 0)

    taxable_amount = float(txn.taxable_amount or 0)
    if taxable_amount <= 0:
        derived_taxable = base_amount + meals_amount + controller_amount - waive_off_amount
        taxable_amount = round(derived_taxable if derived_taxable > 0 else amount, 2)

    cgst_amount = float(txn.cgst_amount or 0)
    sgst_amount = float(txn.sgst_amount or 0)
    igst_amount = float(txn.igst_amount or 0)
    total_tax_amount = cgst_amount + sgst_amount + igst_amount

    if total_tax_amount <= 0 and gst_rate > 0 and taxable_amount > 0:
        estimated_tax = round((taxable_amount * gst_rate) / 100.0, 2)
        if igst_amount > 0:
            igst_amount = estimated_tax
        else:
            cgst_amount = round(estimated_tax / 2.0, 2)
            sgst_amount = round(estimated_tax - cgst_amount, 2)
        total_tax_amount = cgst_amount + sgst_amount + igst_amount

    total_with_tax = float(txn.total_with_tax or 0)
    if total_with_tax <= 0:
        total_with_tax = round(taxable_amount + total_tax_amount, 2)
        if total_with_tax <= 0:
            total_with_tax = amount
    app_fee_amount = float(txn.app_fee_amount or 0)

    if local_stamp is not None:
        stamp_date = local_stamp.date().isoformat()
        stamp_time = local_stamp.strftime("%I:%M %p")
        sort_stamp = local_stamp.time().isoformat(timespec="seconds")
    else:
        stamp_date = stamp_time = None
        sort_stamp = ""

    return {
        "id": txn.id,
        "transactionIds": [txn.id],  # what Edit payment changes; a grouped charge lists all of them
        "splitOf": _split_of(txn),
        "bookingId": txn.booking_id,
        "slotDate": stamp_date,
        "playDate": txn.booked_date.isoformat() if txn.booked_date else None,
        "slotTime": stamp_time,
        "_sortStamp": sort_stamp,
        "userName": user_name or txn.user_name,
        "amount": txn.amount,
        "originalAmount": txn.original_amount,
        "discountedAmount": txn.discounted_amount,
        "modeOfPayment": txn.mode_of_payment,
        "paymentUseCase": txn.payment_use_case,
        "bookingType": txn.booking_type,
        "settlementStatus": txn.settlement_status,
        "userId": txn.user_id,
        "bookedOn": stamp_date,
        "sourceChannel": txn.source_channel,
        "staffId": txn.initiated_by_staff_id,
        "staffName": txn.initiated_by_staff_name,
        "staffRole": txn.initiated_by_staff_role,
        "baseAmount": base_amount,
        "mealsAmount": meals_amount,
        "controllerAmount": controller_amount,
        "waiveOffAmount": waive_off_amount,
        "appFeeAmount": app_fee_amount,
        "netAmount": round(amount - app_fee_amount, 2),
        "taxableAmount": taxable_amount,
        "gstRate": gst_rate,
        "cgstAmount": cgst_amount,
        "sgstAmount": sgst_amount,
        "igstAmount": igst_amount,
        "totalWithTax": total_with_tax,
        **_settlement_fields(txn.amount, app_fee_amount, txn.payment_use_case,
                             txn.mode_of_payment, txn.settlement_status, txn.source_channel),
        "_recordedAt": txn.created_at,
    }


@dashboard_service.route('/transactionReport/<int:vendor_id>/<string:to_date>/<string:from_date>', methods=['GET'])
def get_transaction_report(to_date, from_date, vendor_id):
    try:
        to_date = datetime.strptime(to_date, "%Y%m%d").date()
        if not from_date or from_date.lower() == "null":
            from_date = datetime.utcnow().date()
        else:
            from_date = datetime.strptime(from_date, "%Y%m%d").date()
    except ValueError:
        return jsonify({"error": "Dates must be YYYYMMDD"}), 400
    if from_date > to_date:
        from_date, to_date = to_date, from_date
    if (to_date - from_date).days > TRANSACTION_REPORT_MAX_DAYS:
        return jsonify({"error": f"Choose a range of at most {TRANSACTION_REPORT_MAX_DAYS} days"}), 400

    try:
        # Rows are stamped in UTC; the cafe reads its day in IST. Fetch one
        # extra UTC day so 00:00-05:30 IST payments land on the right date.
        # Plain column rows: building ORM objects was most of the request time.
        rows = (
            db.session.query(*_TRANSACTION_REPORT_COLUMNS, User.name.label("joined_user_name"),
                             Booking.access_code_id, Booking.game_id)
            .select_from(Transaction)
            .outerjoin(Booking, Booking.id == Transaction.booking_id)
            .outerjoin(User, User.id == Transaction.user_id)
            .filter(
                Transaction.vendor_id == vendor_id,
                Transaction.booking_date.between(from_date - timedelta(days=1), to_date),
            )
            .order_by(
                Transaction.booking_date.desc(),
                Transaction.booking_time.desc(),
                Transaction.id.desc(),
            )
            .all()
        )

        result = []
        for txn in rows:
            row = _transaction_report_row(txn, txn.joined_user_name)
            if row["slotDate"] is not None and not (from_date.isoformat() <= row["slotDate"] <= to_date.isoformat()):
                continue
            result.append((row, txn.access_code_id, txn.game_id))

        _label_meal_sales(result)
        _attach_staff_family(vendor_id, result)
        wallet_rows = _cafe_wallet_report_rows(vendor_id, from_date, to_date)
        _attach_play_times(vendor_id, [row for row, _, _ in result] + wallet_rows)
        report = _group_checkout_transactions(result) + wallet_rows
        _attach_shift_names(vendor_id, from_date, to_date, report)
        report.sort(key=lambda row: (row.get("slotDate") or "", row.get("_sortStamp") or ""), reverse=True)
        for row in report:
            row.pop("_sortStamp", None)
            row.pop("_recordedAt", None)
            row.pop("_shiftId", None)
            row.pop("_sessionId", None)
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("transaction_report_failed vendor_id=%s", vendor_id)
        return jsonify({"error": str(e)}), 500

    # Same array as before. The ETag lets the page's minute poll get a tiny 304
    # when nothing changed; the browser still revalidates every time.
    response = current_app.response_class(
        json.dumps(report, separators=(",", ":"), default=str), mimetype="application/json")
    response.set_etag(hashlib.sha1(response.get_data()).hexdigest(), weak=True)
    response.headers["Cache-Control"] = "private, no-cache"
    return response.make_conditional(request)


@dashboard_service.route('/vendor/<int:vendor_id>/tax-profile', methods=['GET', 'PUT'])
def vendor_tax_profile(vendor_id):
    try:
        profile = VendorTaxProfile.query.filter_by(vendor_id=vendor_id).first()

        if request.method == 'GET':
            if not profile:
                return jsonify({
                    "success": True,
                    "profile": {
                        "vendor_id": vendor_id,
                        "gst_registered": False,
                        "gst_enabled": False,
                        "gst_rate": 18.0,
                        "tax_inclusive": False
                    }
                }), 200
            return jsonify({"success": True, "profile": profile.to_dict()}), 200

        body = request.get_json(silent=True) or {}
        if not profile:
            profile = VendorTaxProfile(vendor_id=vendor_id)
            db.session.add(profile)

        gst_registered = bool(body.get("gst_registered", profile.gst_registered))
        gst_enabled = bool(body.get("gst_enabled", profile.gst_enabled))
        tax_inclusive = bool(body.get("tax_inclusive", profile.tax_inclusive))
        gst_rate = float(body.get("gst_rate", profile.gst_rate or 18.0))

        gstin_raw = body.get("gstin", profile.gstin)
        gstin = str(gstin_raw).strip().upper() if gstin_raw else None

        state_code_raw = body.get("state_code", profile.state_code)
        state_code = str(state_code_raw).strip().upper() if state_code_raw else None

        place_raw = body.get("place_of_supply_state_code", profile.place_of_supply_state_code)
        place_code = str(place_raw).strip().upper() if place_raw else None

        if gst_rate < 0 or gst_rate > 100:
            return jsonify({"success": False, "error": "gst_rate must be between 0 and 100"}), 400

        if gst_registered and not gstin:
            return jsonify({"success": False, "error": "gstin is required when gst_registered is true"}), 400

        if gstin and not GSTIN_REGEX.match(gstin):
            return jsonify({"success": False, "error": "Invalid GSTIN format"}), 400

        if state_code and not STATE_CODE_REGEX.match(state_code):
            return jsonify({"success": False, "error": "state_code must be exactly 2 alphanumeric characters"}), 400

        if place_code and not STATE_CODE_REGEX.match(place_code):
            return jsonify({"success": False, "error": "place_of_supply_state_code must be exactly 2 alphanumeric characters"}), 400

        profile.gst_registered = gst_registered
        profile.gstin = gstin
        profile.legal_name = body.get("legal_name", profile.legal_name)
        profile.state_code = state_code
        profile.place_of_supply_state_code = place_code
        profile.gst_enabled = gst_enabled
        profile.gst_rate = gst_rate
        profile.tax_inclusive = tax_inclusive

        db.session.commit()
        try:
            socketio.emit("pricing_updated", {"vendor_id": vendor_id}, room=f"vendor_{vendor_id}")
        except Exception:
            current_app.logger.warning("pricing_updated emit failed for vendor %s", vendor_id)
        return jsonify({"success": True, "profile": profile.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({"success": False, "error": str(e)}), 500

@dashboard_service.route('/db-check', methods=['GET'])
def check_db_connection():
    try:
        # Try executing a simple query
        db.session.execute(text("SELECT 1"))
        return jsonify({"status": "success", "message": "Database connection is working!"}), 200
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@dashboard_service.route('/addConsole', methods=['POST'])
def add_console():
    try:
        data = request.get_json()
        if not data:
            return jsonify({"error": "Invalid input data"}), 400

        response, status = ConsoleService.add_console(data)
        if status < 400:
            vendor_id = data.get("vendorId") or data.get("vendor_id") or data.get("vendorID")
            if vendor_id is not None:
                try:
                    _invalidate_vendor_caches(int(vendor_id))
                except Exception:
                    pass
        return jsonify(response), status

    except Exception as e:
        return jsonify({"error": str(e)}), 500

@dashboard_service.route("/console/<int:console_id>", methods=["GET"])
def get_console(console_id):
    result, status_code = ConsoleService.get_console_details(console_id)
    return jsonify(result), status_code

@dashboard_service.route("/vendor/<int:vendor_id>/console-pricing", methods=["GET"])
def get_console_pricing(vendor_id):
    try:
        def _legacy_aliases(slug: str):
            normalized = normalize_console_slug(slug)
            if normalized == "playstation":
                return {"playstation", "ps5", "ps"}
            if normalized == "vr_headset":
                return {"vr_headset", "vr"}
            if normalized == "pc":
                return {"pc"}
            if normalized == "xbox":
                return {"xbox"}
            return {normalized}

        available_games = AvailableGame.query.filter_by(vendor_id=vendor_id).all()

        if not available_games:
            return jsonify({"message": "No games found for this vendor"}), 404

        pricing_data = {}
        for game in available_games:
            normalized_key = normalize_console_slug(game.game_name)
            if not normalized_key:
                continue
            price = float(game.single_slot_price or 0)
            for key in _legacy_aliases(normalized_key):
                pricing_data[key] = price

        return jsonify(pricing_data), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500

@dashboard_service.route("/vendor/<int:vendor_id>/console-pricing", methods=["POST"])
def update_console_pricing(vendor_id):
    try:
        from app.services.pricing_math import money
        Vendor.query.filter_by(id=vendor_id).with_for_update().first()
        data = request.get_json()
        if not isinstance(data, dict) or not data:
            return jsonify({"error": "No data provided"}), 400

        updated_prices = {}
        for key, value in data.items():
            normalized = normalize_console_slug(key)
            if not normalized:
                continue
            try:
                price = money(value, maximum=10000)
                if price != price.to_integral_value():
                    raise ValueError('Base slot prices use whole rupees')
                if normalized in updated_prices and updated_prices[normalized] != int(price):
                    return jsonify(error=f'Conflicting aliases for {normalized}'), 400
                updated_prices[normalized] = int(price)
            except (TypeError, ValueError):
                return jsonify({"error": f"Invalid price for {key}"}), 400

        if not updated_prices:
            return jsonify({"error": "No valid console pricing fields provided"}), 400

        updated_count = 0
        games = AvailableGame.query.filter_by(vendor_id=vendor_id).all()
        known = {normalize_console_slug(game.game_name) for game in games}
        if set(updated_prices) - known:
            return jsonify(error='One or more console types are not configured for this cafe'), 400
        for game in games:
            normalized_game = normalize_console_slug(game.game_name)
            if normalized_game and normalized_game in updated_prices:
                game.single_slot_price = updated_prices[normalized_game]
                updated_count += 1

        db.session.commit()
        try:
            socketio.emit("pricing_updated", {"vendor_id": vendor_id}, room=f"vendor_{vendor_id}")
        except Exception:
            current_app.logger.warning("pricing_updated emit failed for vendor %s", vendor_id)
        return jsonify({"success": True, "message": f"{updated_count} pricing records updated."}), 200

    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500

def _iso_utc(value):
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).astimezone(dt_timezone.utc)
    except (TypeError, ValueError):
        return None


def _apply_kiosk_session_projection(payload, booking_dues):
    """Self-QR / kiosk sessions (cafe wallet, kid accounts, owner credit) on the floor.

    The SQL above only knows the session's original end, so it prorates every
    minute since then as overtime, even when the PC runtime extended the session
    from the wallet or stopped metering. Use the same snapshot the Live sessions
    list and the kiosk use for the due amount and the paid window."""
    ids = [item.get("currentQrSessionId") for item in payload if item.get("currentQrSessionId")]
    if not ids:
        return
    try:
        from app.services.cafe_continuation_service import floor_projection
        live = floor_projection(ids)
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Kiosk session projection failed")
        return
    for item in payload:
        info = live.get(item.get("currentQrSessionId"))
        if not info:
            continue
        due = round(float(booking_dues.get(item["id"]) or 0.0) + info["payment_due"] / 100, 2)
        item["collectibleAmount"] = due
        item["hasPendingCollection"] = due > 0
        item["currentQrSessionKind"] = info["kind"]
        start, end = _iso_utc(info["started_at"]), _iso_utc(info["ends_at"])
        # Additive: exact UTC window of the kiosk session (no date is sent for it otherwise).
        item["currentSessionStartAt"] = start.isoformat().replace('+00:00', 'Z') if start else None
        item["currentSessionEndAt"] = end.isoformat().replace('+00:00', 'Z') if end else None
        if not item.get("currentBookingId"):
            if start:
                item["currentStartTime"] = start.astimezone(IST).strftime('%I:%M %p')
                item["currentDate"] = start.astimezone(IST).date().isoformat()
            if end:
                item["currentEndTime"] = end.astimezone(IST).strftime('%I:%M %p')


def _apply_follow_on_dues(vendor_id, payload, booking_dues):
    """Add what is unpaid on the bookings that extend a running session. A group's
    extension stays 'upcoming', so the SQL above (current bookings only) misses it
    while the bill and End session count it."""
    items = {item["id"]: item for item in payload if item.get("currentBookingId")}
    if not items:
        return
    try:
        from app.services.follow_on_dues import follow_on_dues
        dues = follow_on_dues(db.session, vendor_id, {cid: int(item["currentBookingId"]) for cid, item in items.items()})
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Extension dues failed vendor=%s", vendor_id)
        return
    for cid, due in dues.items():
        item = items[cid]
        item["collectibleAmount"] = round(float(item["collectibleAmount"] or 0) + due, 2)
        item["hasPendingCollection"] = True
        booking_dues[cid] = float(booking_dues.get(cid) or 0) + due


def _apply_booking_extra_time(vendor_id, payload):
    """Add PC time a booking still owes at the desk (time added from the PC or the
    session-ending card, and overtime). It is billed on the PC run, not as a booking
    transaction, so the SQL above misses it while End session does charge it."""
    # A QR session's due already comes from its PC run (_apply_kiosk_session_projection).
    items = {item["id"]: item for item in payload if item.get("currentBookingId") and not item.get("currentQrSessionId")}
    if not items:
        return
    try:
        from app.services.session_extensions import booking_extra_dues
        dues = booking_extra_dues(vendor_id, {cid: item["currentBookingId"] for cid, item in items.items()})
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Booking extra time dues failed vendor=%s", vendor_id)
        return
    for cid, paise in dues.items():
        if paise > 0:
            item = items[cid]
            item["extraTimeDue"] = round(paise / 100, 2)
            item["collectibleAmount"] = round(float(item["collectibleAmount"] or 0) + paise / 100, 2)
            item["hasPendingCollection"] = True


@dashboard_service.route('/getConsoles/vendor/<int:vendor_id>', methods=['GET'])
def get_consoles(vendor_id):
    started_at = time.perf_counter()
    cache_key = f"vendor:{vendor_id}"
    now_ts = time.time()

    with _vendor_consoles_cache_lock:
        cached_entry = _vendor_consoles_cache.get(cache_key)
    if cached_entry and cached_entry["expires_at"] > now_ts:
        response = jsonify(cached_entry["payload"])
        response.headers["X-Cache"] = "HIT"
        response.headers["X-Response-Time-ms"] = f"{(time.perf_counter() - started_at) * 1000:.2f}"
        return response, 200

    try:
        # A busy flag with no live session behind it (booking closed elsewhere)
        # must not keep the station "Occupied" until someone presses Release.
        try:
            from app.services.kiosk_runtime import heal_console_availability
            from app.services.kiosk_security import vendor_lock
            if db.engine.dialect.name == 'postgresql':
                vendor_lock(vendor_id)
                if heal_console_availability(vendor_id):
                    _invalidate_vendor_caches(int(vendor_id))
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Stale console heal failed vendor=%s", vendor_id)
        availability_table = f"VENDOR_{vendor_id}_CONSOLE_AVAILABILITY"
        booking_table = f"VENDOR_{vendor_id}_DASHBOARD"
        from app.services.station_map import map_columns_ready
        map_columns = "c.map_x, c.map_y," if map_columns_ready(db.session) else "NULL AS map_x, NULL AS map_y,"
        sql_query = text(f"""
            SELECT
                c.id,
                {map_columns}
                c.console_type,
                c.model_number,
                c.console_number,
                c.brand,
                hs.processor_type,
                hs.graphics_card,
                hs.ram_size,
                hs.storage_capacity,
                hs.console_model_type,
                hs.screen_size_inches,
                ms.available_status,
                ca_agg.is_available_int,
                COALESCE(cur.game_id, ca_agg.occupied_game_id, ca_agg.any_game_id) AS game_id,
                qr.id AS current_qr_session_id,
                qr.user_id AS qr_user_id,
                qr.gamer_name AS qr_username,
                qr.local_start AS qr_start_time,
                qr.local_end AS qr_end_time,
                qr.payment_due AS qr_payment_due,
                cur.book_id AS current_booking_id,
                cur.user_id AS current_user_id,
                cur.username AS current_username,
                cur.start_time AS current_start_time,
                cur.end_time AS current_end_time,
                cur.date AS current_date,
                cur.squad_details AS current_squad_details,
                due.pending_due,
                link.link_session_id,
                link.kiosk_id
            FROM consoles c
            LEFT JOIN hardware_specifications hs ON hs.console_id = c.id
            LEFT JOIN maintenance_status ms ON ms.console_id = c.id
            LEFT JOIN LATERAL (
                SELECT
                    MIN(CASE WHEN ca.is_available THEN 1 ELSE 0 END) AS is_available_int,
                    MIN(ca.game_id) FILTER (WHERE ca.is_available = FALSE) AS occupied_game_id,
                    MIN(ca.game_id) AS any_game_id
                FROM {availability_table} ca
                WHERE ca.vendor_id = :vendor_id
                  AND ca.console_id = c.id
            ) ca_agg ON TRUE
            LEFT JOIN LATERAL (
                SELECT
                    b.book_id,
                    b.user_id,
                    b.username,
                    b.start_time,
                    b.end_time,
                    b.date,
                    b.game_id,
                    bk.squad_details
                FROM {booking_table} b
                LEFT JOIN bookings bk ON bk.id = b.book_id
                WHERE b.book_status = 'current'
                  AND (
                    b.console_id = c.id
                    OR EXISTS (
                        SELECT 1
                        FROM jsonb_array_elements_text(
                            CASE
                                WHEN bk.squad_details IS NOT NULL
                                     AND jsonb_typeof(bk.squad_details::jsonb -> 'assigned_console_ids') = 'array'
                                THEN bk.squad_details::jsonb -> 'assigned_console_ids'
                                ELSE '[]'::jsonb
                            END
                        ) AS assigned(cid)
                        WHERE assigned.cid ~ '^[0-9]+$'
                          AND assigned.cid::int = c.id
                    )
                  )
                ORDER BY b.date DESC, b.start_time DESC
                LIMIT 1
            ) cur ON TRUE
            LEFT JOIN LATERAL (
                SELECT COALESCE(SUM(
                    CASE
                        WHEN t.total_with_tax IS NOT NULL AND t.total_with_tax > 0 THEN t.total_with_tax
                        ELSE t.amount
                    END
                ), 0.0) AS pending_due
                FROM transactions t
                WHERE (
                    t.booking_id = cur.book_id
                    -- A back-to-back visit (2:00-3:00 + 3:00-4:00) is one session
                    -- on this station: what is due covers every booking in it.
                    OR t.booking_id IN (
                        SELECT vis.book_id FROM {booking_table} vis
                        WHERE vis.book_status = 'current'
                          AND vis.console_id = c.id
                          AND vis.user_id = cur.user_id
                          AND vis.game_id = cur.game_id
                    )
                  )
                  AND t.vendor_id = :vendor_id
                  AND t.settlement_status = 'pending'
            ) due ON TRUE
            LEFT JOIN LATERAL (
                SELECT cls.id AS link_session_id, cls.kiosk_id
                FROM console_link_sessions cls
                WHERE cls.vendor_id = :vendor_id
                  AND cls.console_id = c.id
                  AND cls.status = 'active'
                ORDER BY cls.started_at DESC
                LIMIT 1
            ) link ON TRUE
            LEFT JOIN LATERAL (
                SELECT ps.id,ps.user_id,u.name AS gamer_name,
                    (ps.started_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Kolkata')::time AS local_start,
                    (ps.ends_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Kolkata')::time AS local_end,
                    CASE WHEN ps.settled_at IS NULL THEN
                        (CASE WHEN ps.kind='owner_credit' THEN ps.amount ELSE 0 END)
                        + ceil(ps.amount * ceil(GREATEST(extract(epoch FROM (timezone('UTC',now())-ps.ends_at)),0)/60) / NULLIF(ps.minutes,0))
                        ELSE 0 END AS payment_due
                FROM cafe_play_sessions ps LEFT JOIN users u ON u.id=ps.user_id
                WHERE ps.vendor_id=:vendor_id AND ps.console_id=c.id
                  AND (ps.state='active'
                    OR (ps.state='reserved' AND ps.deadline>timezone('UTC',now())))
                ORDER BY ps.created_at DESC LIMIT 1
            ) qr ON TRUE
            WHERE c.vendor_id = :vendor_id
              AND EXISTS (
                SELECT 1
                FROM available_game_console agc
                JOIN available_games ag ON ag.id = agc.available_game_id
                WHERE ag.vendor_id = :vendor_id
                  AND agc.console_id = c.id
              )
            ORDER BY c.id
        """)

        rows = db.session.execute(sql_query, {"vendor_id": vendor_id}).fetchall()
        payload = []
        booking_dues = {}
        for row in rows:
            capabilities = resolve_console_capabilities(vendor_id=vendor_id, raw_console=row.console_type)
            normalized_slug = str(capabilities.get("slug") or normalize_console_slug(row.console_type) or "unknown")
            console_group = legacy_console_group(normalized_slug, capabilities=capabilities)
            is_pc = console_group == "pc"
            raw_maintenance = str(row.available_status or "").strip().lower()
            is_maintenance = raw_maintenance in {"under maintenance", "maintenance"}
            is_available = bool(int(row.is_available_int or 0) == 1) if row.is_available_int is not None else True
            has_live_booking = (not is_available) or bool(row.current_booking_id or row.current_qr_session_id)
            occupancy_state = "maintenance" if is_maintenance else ("occupied" if has_live_booking else "free")
            booking_due = float(row.pending_due or 0.0)
            pending_due = round(booking_due + float(row.qr_payment_due or 0)/100, 2)
            display_username = row.current_username or row.qr_username
            squad_details = row.current_squad_details if isinstance(row.current_squad_details, dict) else {}
            member_console_map = (
                squad_details.get("member_console_map")
                if isinstance(squad_details.get("member_console_map"), list)
                else []
            )
            if row.current_booking_id and member_console_map:
                for mapped in member_console_map:
                    try:
                        mapped_console_id = int(mapped.get("console_id"))
                    except Exception:
                        continue
                    if mapped_console_id == int(row.id):
                        mapped_name = str(mapped.get("member_name") or "").strip()
                        if mapped_name:
                            display_username = mapped_name
                        break
            payload.append({
                "id": row.id,
                "type": normalized_slug,
                "console_slug": normalized_slug,
                "console_display_name": capabilities.get("display_name") or row.console_type,
                "console_family": capabilities.get("family") or "other",
                "console_input_mode": capabilities.get("input_mode") or "controller",
                "supports_multiplayer": bool(capabilities.get("supports_multiplayer")),
                "default_capacity": int(capabilities.get("default_capacity") or 1),
                "controller_policy": capabilities.get("controller_policy") or "none",
                "name": row.model_number,
                "number": row.console_number,
                "icon": capabilities.get("icon") or "Monitor",
                "brand": row.brand,
                "processor": row.processor_type if is_pc and row.processor_type else None,
                "gpu": row.graphics_card if is_pc and row.graphics_card else None,
                "ram": row.ram_size if is_pc and row.ram_size else None,
                "storage": row.storage_capacity if row.storage_capacity else None,
                "status": occupancy_state == "free",
                "statusLabel": "Under Maintenance" if is_maintenance else ("Occupied" if has_live_booking else "Free"),
                "occupancyState": occupancy_state,
                "gameId": row.game_id,
                "currentBookingId": row.current_booking_id,
                "currentQrSessionId": row.current_qr_session_id,
                "currentUserId": row.current_user_id or row.qr_user_id,
                "currentUsername": display_username,
                "currentStartTime": (row.current_start_time or row.qr_start_time).strftime('%I:%M %p') if (row.current_start_time or row.qr_start_time) else None,
                "currentEndTime": (row.current_end_time or row.qr_end_time).strftime('%I:%M %p') if (row.current_end_time or row.qr_end_time) else None,
                "currentDate": row.current_date.isoformat() if row.current_date else None,
                "collectibleAmount": pending_due,
                "hasPendingCollection": pending_due > 0,
                "consoleModelType": row.console_model_type if row.console_model_type else None,
                "screenSizeInches": row.screen_size_inches,
                "kioskLinked": bool(row.link_session_id) if row.link_session_id is not None else False,
                "kioskId": row.kiosk_id,
                "kioskLinkSessionId": row.link_session_id,
                # Additive: floor-map cell, null when the station is auto-placed.
                "mapX": row.map_x,
                "mapY": row.map_y,
            })
            booking_dues[row.id] = booking_due

        _apply_follow_on_dues(vendor_id, payload, booking_dues)
        _apply_kiosk_session_projection(payload, booking_dues)
        _apply_booking_extra_time(vendor_id, payload)

        with _vendor_consoles_cache_lock:
            _vendor_consoles_cache[cache_key] = {
                "payload": payload,
                "expires_at": time.time() + CONSOLES_CACHE_TTL_SEC,
            }

        response = jsonify(payload)
        response.headers["X-Cache"] = "MISS"
        response.headers["X-Response-Time-ms"] = f"{(time.perf_counter() - started_at) * 1000:.2f}"
        return response, 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@dashboard_service.route('/vendor/<int:vendor_id>/station-map', methods=['GET'])
def get_station_map(vendor_id):
    from app.services.station_map import NOT_MIGRATED_ERROR, load_layout, schema_ready
    try:
        return jsonify(success=True, **load_layout(db.session, vendor_id)), 200
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("Station map read failed vendor=%s", vendor_id)
        if not schema_ready(db.session):
            return jsonify(success=False, error=NOT_MIGRATED_ERROR, code="station_map_not_migrated"), 503
        return jsonify(success=False, error="Station map is unavailable"), 503


@dashboard_service.route('/vendor/<int:vendor_id>/station-map', methods=['PUT'])
def save_station_map(vendor_id):
    """Bulk-save station cells (and optionally zone labels) for one cafe."""
    from app.services.station_map import NOT_MIGRATED_ERROR, StationMapError, save_layout, schema_ready
    try:
        layout = save_layout(db.session, vendor_id, request.get_json(silent=True))
        db.session.commit()
    except StationMapError as error:
        db.session.rollback()
        return jsonify(success=False, error=str(error)), 400
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("Station map save failed vendor=%s", vendor_id)
        if not schema_ready(db.session):
            return jsonify(success=False, error=NOT_MIGRATED_ERROR, code="station_map_not_migrated"), 503
        return jsonify(success=False, error="Could not save the station map"), 500
    _invalidate_vendor_caches(vendor_id)
    try:
        # Additive event: other open dashboards reload the map.
        socketio.emit("station_map_updated", {"vendor_id": int(vendor_id)}, room=f"vendor_{int(vendor_id)}")
    except Exception:
        current_app.logger.warning("station_map_updated emit failed for vendor %s", vendor_id)
    return jsonify(success=True, **layout), 200


@dashboard_service.route('/console-types', methods=['GET'])
@dashboard_service.route('/console-types/vendor/<int:vendor_id>', methods=['GET'])
def get_console_types(vendor_id=None):
    include_inactive = str(request.args.get("include_inactive", "false")).strip().lower() == "true"
    query_vendor_id = request.args.get("vendor_id", type=int)
    resolved_vendor_id = int(vendor_id or query_vendor_id) if (vendor_id or query_vendor_id) else None
    return jsonify(
        {
            "vendor_id": resolved_vendor_id,
            "console_types": get_merged_console_catalog(
                vendor_id=resolved_vendor_id,
                include_inactive=include_inactive,
            ),
        }
    ), 200


@dashboard_service.route('/console-types/vendor/<int:vendor_id>/overrides', methods=['GET'])
def get_console_type_overrides(vendor_id):
    include_inactive = str(request.args.get("include_inactive", "false")).strip().lower() == "true"
    return jsonify(
        {
            "vendor_id": int(vendor_id),
            "overrides": get_vendor_console_overrides(vendor_id=vendor_id, include_inactive=include_inactive),
            "console_types": get_merged_console_catalog(vendor_id=vendor_id, include_inactive=include_inactive),
        }
    ), 200


@dashboard_service.route('/console-types/vendor/<int:vendor_id>/overrides', methods=['POST'])
def create_or_update_console_type_override(vendor_id):
    payload = request.get_json(silent=True) or {}
    try:
        row = upsert_vendor_console_override(vendor_id=vendor_id, payload=payload)
        db.session.commit()
        _invalidate_vendor_caches(vendor_id)
        return jsonify(
            {
                "success": True,
                "vendor_id": int(vendor_id),
                "override": row,
                "console_types": get_merged_console_catalog(vendor_id=vendor_id),
            }
        ), 200
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception as exc:
        db.session.rollback()
        return jsonify({"success": False, "message": f"Failed to save override: {exc}"}), 500


@dashboard_service.route('/console-types/vendor/<int:vendor_id>/overrides/<string:slug>', methods=['DELETE'])
def deactivate_console_type_override(vendor_id, slug):
    try:
        row = set_vendor_console_override_active(vendor_id=vendor_id, slug=slug, is_active=False)
        if row is None:
            return jsonify({"success": False, "message": "Override not found"}), 404
        db.session.commit()
        _invalidate_vendor_caches(vendor_id)
        return jsonify(
            {
                "success": True,
                "vendor_id": int(vendor_id),
                "override": row,
                "console_types": get_merged_console_catalog(vendor_id=vendor_id),
            }
        ), 200
    except Exception as exc:
        db.session.rollback()
        return jsonify({"success": False, "message": f"Failed to delete override: {exc}"}), 500

@dashboard_service.route('/console/<int:vendor_id>/<int:console_id>', methods=['DELETE'])
def delete_console(vendor_id, console_id):
    """Delete one station in a single transaction: a refused delete changes nothing.

    Frees the station's kiosk licence (its link is closed with the station) so
    a re-added PC can be linked again.
    """
    from sqlalchemy.exc import IntegrityError
    from app.services.console_removal import ConsoleRemovalError, blocking_table, release_console_references
    try:
        console = Console.query.filter_by(id=console_id, vendor_id=vendor_id).with_for_update().first()
        if not console:
            return jsonify({"error": "Console not found"}), 404

        closed_links = release_console_references(db.session, vendor_id, console_id)

        # Fetch the associated available_game_id
        available_game_entry = db.session.execute(
            available_game_console.select().where(available_game_console.c.console_id == console_id)
        ).fetchone()
        available_game_id = available_game_entry[0] if available_game_entry else None

        # Delete related entries from dependent tables (if cascade is not applied)
        if console.hardware_specifications:
            db.session.delete(console.hardware_specifications)
        if console.maintenance_status:
            db.session.delete(console.maintenance_status)
        if console.price_and_cost:
            db.session.delete(console.price_and_cost)
        if console.additional_details:
            db.session.delete(console.additional_details)

        # Remove Console Associations from available_game_console
        db.session.execute(
            available_game_console.delete().where(available_game_console.c.console_id == console_id)
        )

        # Update slots associated with the available_game_id
        if available_game_id:
            slots_to_update = Slot.query.filter_by(gaming_type_id=available_game_id).all()
            for slot in slots_to_update:
                if slot.available_slot > 0:
                    slot.available_slot -= 1  # Decrement available_slot
                if slot.available_slot == 0:  # If no available slots, mark as unavailable
                    slot.is_available = False
                db.session.add(slot)

            available_game = AvailableGame.query.get(available_game_id)
            if available_game and available_game.total_slot > 0:
                available_game.total_slot -= 1

            db.session.flush()

            remaining_mapping_count = (
                db.session.query(available_game_console.c.console_id)
                .filter(available_game_console.c.available_game_id == available_game_id)
                .count()
            )

            # Update the standard table VENDOR_{vendor_id}_SLOT
            table_name = f"VENDOR_{vendor_id}_SLOT"
            update_query = text(f"""
                UPDATE {table_name}
                SET available_slot = GREATEST(COALESCE(available_slot, 0) - 1, 0),
                    is_available = CASE
                        WHEN GREATEST(COALESCE(available_slot, 0) - 1, 0) > 0 THEN TRUE
                        ELSE FALSE
                    END
                WHERE slot_id IN (
                    SELECT id FROM slots WHERE gaming_type_id = :available_game_id
                );
            """)
            db.session.execute(update_query, {"available_game_id": available_game_id})

            # If this was the last console for this game type, remove stale slot templates/rows
            # so re-adding the type starts from current day-wise configuration only.
            if remaining_mapping_count == 0:
                stale_slot_ids = [
                    int(row[0])
                    for row in db.session.query(Slot.id)
                    .filter(Slot.gaming_type_id == available_game_id)
                    .all()
                ]
                if stale_slot_ids:
                    referenced_slot_ids = {
                        int(row[0])
                        for row in db.session.query(Booking.slot_id)
                        .filter(Booking.slot_id.in_(stale_slot_ids))
                        .distinct()
                        .all()
                    }
                    deletable_slot_ids = [
                        sid for sid in stale_slot_ids if sid not in referenced_slot_ids
                    ]
                else:
                    deletable_slot_ids = []

                # Always clear vendor date-slot rows for this game type when count reaches zero.
                # (Safe: dynamic table has no FK to bookings.)
                if stale_slot_ids:
                    db.session.execute(
                        text(f"""
                            DELETE FROM {table_name}
                            WHERE slot_id IN (SELECT unnest(:slot_ids))
                        """),
                        {"slot_ids": stale_slot_ids},
                    )

                if deletable_slot_ids:
                    Slot.query.filter(
                        Slot.gaming_type_id == available_game_id,
                        Slot.id.in_(deletable_slot_ids),
                    ).delete(synchronize_session=False)

        # ✅ Remove Console from the dynamic VENDOR_{vendor_id}_CONSOLE_AVAILABILITY table
        availability_table = f"VENDOR_{vendor_id}_CONSOLE_AVAILABILITY"
        delete_availability_query = text(f"""
            DELETE FROM {availability_table}
            WHERE console_id = :console_id
        """)
        db.session.execute(delete_availability_query, {"console_id": console_id})

        # Delete Console
        db.session.delete(console)

        # Commit all changes at once
        db.session.commit()
        _invalidate_vendor_caches(vendor_id)
        if closed_links:
            current_app.logger.info("Console %s deleted: closed kiosk links %s vendor=%s", console_id, closed_links, vendor_id)

        return jsonify({"message": "Console deleted successfully, availability updated",
                        "kiosk_links_closed": len(closed_links)}), 200

    except ConsoleRemovalError as e:
        db.session.rollback()
        return jsonify({"error": str(e), "code": e.code}), e.status
    except IntegrityError as e:
        db.session.rollback()
        table = blocking_table(e)
        current_app.logger.warning("Console %s delete blocked by %s vendor=%s: %s", console_id, table, vendor_id, e)
        return jsonify({"error": "This station still has records that need it" + (f" ({table})" if table else "")
                        + ". Nothing was changed.", "code": "console_referenced"}), 409
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error: {str(e)}")
        return jsonify({"error": str(e)}), 500

@dashboard_service.route('/vendor/<int:vendor_id>/console-screen-sizes', methods=['PUT'])
def update_console_screen_sizes(vendor_id):
    """Set TV sizes for several consoles at once; other hardware fields are untouched."""
    from app.services.console_screen_sizes import parse_screen_sizes
    try:
        sizes = parse_screen_sizes(request.get_json(silent=True))
    except ValueError as error:
        return jsonify(success=False, error=str(error)), 400
    try:
        consoles = (
            Console.query
            .options(joinedload(Console.hardware_specifications))
            .filter(Console.vendor_id == vendor_id, Console.id.in_(list(sizes.keys())))
            .all()
        )
        if len(consoles) != len(sizes):
            return jsonify(success=False, error="One or more consoles are not at this cafe."), 404
        for console in consoles:
            spec = console.hardware_specifications
            if spec is None:
                spec = HardwareSpecification(console_id=console.id)
                db.session.add(spec)
            spec.screen_size_inches = sizes[console.id]
        db.session.commit()
        _invalidate_vendor_caches(vendor_id)
        return jsonify(success=True, updated={str(cid): size for cid, size in sizes.items()}), 200
    except Exception as error:
        db.session.rollback()
        current_app.logger.error("console screen sizes vendor=%s failed: %s", vendor_id, error)
        return jsonify(success=False, error="Could not save TV sizes."), 500

@dashboard_service.route('/vendor/<int:vendor_id>/consoles/<int:console_id>/out-of-service', methods=['PUT'])
def set_console_out_of_service(vendor_id, console_id):
    """Take one station out of service, or put it back."""
    from app.services.station_service import StationServiceError, set_out_of_service
    try:
        result = set_out_of_service(db.session, vendor_id, console_id, request.get_json(silent=True))
        db.session.commit()
    except StationServiceError as error:
        db.session.rollback()
        return jsonify(success=False, error=str(error)), error.status
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("out of service change failed vendor=%s console=%s", vendor_id, console_id)
        return jsonify(success=False, error="Could not save this station."), 500
    _invalidate_vendor_caches(vendor_id)
    return jsonify(success=True, **result), 200


@dashboard_service.route('/console/update/vendor/<int:vendor_id>', methods=['PUT'])
def update_console(vendor_id):
    started_at = time.perf_counter()
    try:
        data = request.get_json(silent=True) or {}
        console_id_raw = data.get("consoleId")
        console_details = data.get("consoleDetails") or {}

        try:
            console_id = int(console_id_raw)
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid consoleId"}), 400

        if not console_id or not console_details:
            return jsonify({"error": "Missing required fields"}), 400

        # Scoped fetch with eager-loaded relations to avoid lazy-load round-trips.
        console = (
            Console.query
            .options(
                joinedload(Console.hardware_specifications),
                joinedload(Console.maintenance_status),
            )
            .filter(Console.id == console_id, Console.vendor_id == vendor_id)
            .first()
        )
        if not console:
            return jsonify({"error": "Console not found"}), 404

        brand = console_details.get("brand")
        if brand is not None:
            console.brand = brand
        previous_name = console.model_number
        console_name = console_details.get("name")
        if console_name is None:
            # Backward/alternate key support
            console_name = console_details.get("modelNumber")
        if console_name is not None:
            clean_name = str(console_name).strip()
            if clean_name:
                console.model_number = clean_name

        if "screenSizeInches" in console_details:
            try:
                screen_size = ConsoleService.normalize_screen_size(console_details["screenSizeInches"])
            except ValueError as error:
                db.session.rollback()
                return jsonify(error=str(error)), 400
        else:
            screen_size = console.hardware_specifications.screen_size_inches if console.hardware_specifications else None

        # Fetch or create hardware relation.
        hardware_spec = console.hardware_specifications
        if hardware_spec is None:
            hardware_spec = HardwareSpecification(console_id=console.id)
            db.session.add(hardware_spec)

        normalized_hw = ConsoleService.normalize_hardware_spec(
            console.console_type,
            {
                "processorType": console_details.get("processor"),
                "graphicsCard": console_details.get("gpu"),
                "ramSize": console_details.get("ram"),
                "storageCapacity": console_details.get("storage"),
                "connectivity": console_details.get("connectivity"),
                "consoleModelType": console_details.get("consoleModelType"),
            },
        )
        hardware_spec.processor_type = normalized_hw.get("processorType")
        hardware_spec.graphics_card = normalized_hw.get("graphicsCard")
        hardware_spec.ram_size = normalized_hw.get("ramSize")
        hardware_spec.storage_capacity = normalized_hw.get("storageCapacity")
        hardware_spec.connectivity = normalized_hw.get("connectivity")
        hardware_spec.console_model_type = normalized_hw.get("consoleModelType")
        hardware_spec.screen_size_inches = screen_size

        maintenance = console.maintenance_status
        status_value = console_details.get("status")
        if status_value is not None:
            console_table_name = f"VENDOR_{vendor_id}_CONSOLE_AVAILABILITY"
            normalized_status = str(status_value).strip().lower()
            if isinstance(status_value, bool):
                target_is_available = bool(status_value)
                normalized_status = "available" if target_is_available else "in use"
            else:
                target_is_available = normalized_status in {"available", "true", "1", "yes"}

            if maintenance:
                if normalized_status in {"under maintenance", "maintenance"}:
                    maintenance.available_status = "Under Maintenance"
                    target_is_available = False
                elif target_is_available:
                    maintenance.available_status = "Available"
                else:
                    maintenance.available_status = "In Use"

            sql_update_status = text(f"""
                UPDATE {console_table_name}
                SET is_available = :is_available
                WHERE vendor_id = :vendor_id AND console_id = :console_id
            """)
            db.session.execute(
                sql_update_status,
                {
                    "is_available": target_is_available,
                    "vendor_id": vendor_id,
                    "console_id": console_id,
                },
            )

        new_name = console.model_number
        db.session.commit()
        _invalidate_vendor_caches(vendor_id)
        if new_name != previous_name:
            # The kiosk shows this name too: tell it now instead of at its next heartbeat.
            try:
                from app.services import pc_remote
                pc_remote.announce_rename(vendor_id, console_id, new_name)
            except Exception:
                db.session.rollback()
                current_app.logger.exception("station rename notice failed vendor=%s console=%s", vendor_id, console_id)
        response = jsonify({"message": "Console updated successfully"})
        response.headers["X-Response-Time-ms"] = f"{(time.perf_counter() - started_at) * 1000:.2f}"
        return response, 200

    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500

@dashboard_service.route('/getAllDevice/consoleTypeId/<gameid>/vendor/<vendor_id>', methods=['GET'])
def get_device_for_console_type(gameid, vendor_id):
    try:
        # ✅ Define the dynamic console availability table name
        console_table_name = f"VENDOR_{vendor_id}_CONSOLE_AVAILABILITY"
        booking_table_name = f"VENDOR_{vendor_id}_DASHBOARD"
        vendor_id_int = int(vendor_id)
        game_id_int = int(gameid)

        requested_game = AvailableGame.query.filter_by(id=game_id_int).first()
        requested_group = _resolve_console_group_from_name(
            requested_game.game_name if requested_game else "",
            vendor_id=vendor_id,
        )

        # Keep availability rows aligned with all consoles that belong to
        # the requested capability group (not only legacy "pc").
        if requested_group and requested_group != "unknown":
            vendor_console_rows = (
                db.session.query(Console.id, Console.console_type)
                .filter(Console.vendor_id == vendor_id_int)
                .all()
            )
            matched_console_ids = []
            for row in vendor_console_rows:
                group = _resolve_console_group_from_name(
                    str(row.console_type or ""),
                    vendor_id=vendor_id_int,
                )
                if group == requested_group:
                    matched_console_ids.append(int(row.id))

            if matched_console_ids:
                existing_for_game = db.session.execute(
                    text(f"""
                        SELECT console_id
                        FROM {console_table_name}
                        WHERE game_id = :game_id
                          AND console_id = ANY(:console_ids)
                    """),
                    {"game_id": game_id_int, "console_ids": matched_console_ids},
                ).fetchall()
                existing_ids = {int(r.console_id) for r in existing_for_game if r and r.console_id is not None}
                missing_ids = [cid for cid in matched_console_ids if cid not in existing_ids]

                for cid in missing_ids:
                    any_busy_row = db.session.execute(
                        text(f"""
                            SELECT 1
                            FROM {console_table_name}
                            WHERE console_id = :console_id
                              AND is_available = FALSE
                            LIMIT 1
                        """),
                        {"console_id": cid},
                    ).fetchone()
                    inferred_available = False if any_busy_row else True
                    db.session.execute(
                        text(f"""
                            INSERT INTO {console_table_name} (vendor_id, console_id, game_id, is_available)
                            VALUES (:vendor_id, :console_id, :game_id, :is_available)
                        """),
                        {
                            "vendor_id": vendor_id_int,
                            "console_id": cid,
                            "game_id": game_id_int,
                            "is_available": inferred_available,
                        },
                    )
                if missing_ids:
                    db.session.commit()
                    _invalidate_vendor_caches(vendor_id_int)

        # Reconcile stale availability flags: if a console has no current session,
        # mark all its availability rows as available.
        stale_rows = db.session.execute(
            text(f"""
                SELECT DISTINCT ca.console_id
                FROM {console_table_name} ca
                WHERE ca.game_id = :game_id
                  AND ca.is_available = FALSE
                  AND NOT EXISTS (
                      SELECT 1
                      FROM {booking_table_name} b
                      WHERE b.console_id = ca.console_id
                        AND b.book_status = 'current'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM maintenance_status ms
                      WHERE ms.console_id = ca.console_id
                        AND lower(COALESCE(ms.available_status, '')) LIKE '%maintenance%'
                  )
            """),
            {"game_id": game_id_int},
        ).fetchall()
        stale_console_ids = [int(r.console_id) for r in stale_rows if r and r.console_id is not None]
        if stale_console_ids:
            db.session.execute(
                text(f"""
                    UPDATE {console_table_name}
                    SET is_available = TRUE
                    WHERE console_id = ANY(:console_ids)
                """),
                {"console_ids": stale_console_ids},
            )
            db.session.commit()
            _invalidate_vendor_caches(vendor_id_int)

        # ✅ SQL query to fetch console details
        sql_query = text(f"""
            SELECT
                ca.console_id,
                c.model_number,
                c.brand,
                MIN(CASE WHEN ca_all.is_available AND NOT EXISTS (
                    SELECT 1 FROM maintenance_status ms
                    WHERE ms.console_id = ca_all.console_id
                      AND lower(COALESCE(ms.available_status, '')) LIKE '%maintenance%'
                ) THEN 1 ELSE 0 END) AS is_available_int,
                :game_id AS game_id
            FROM {console_table_name} ca
            JOIN consoles c ON ca.console_id = c.id
            JOIN {console_table_name} ca_all ON ca_all.console_id = ca.console_id
            WHERE ca.game_id = :game_id
            GROUP BY ca.console_id, c.model_number, c.brand
        """)

        # ✅ Execute the query
        result = db.session.execute(sql_query, {"game_id": game_id_int}).fetchall()

        # ✅ Format the response
        devices = []
        # Every row is for the requested console type, so one lookup is enough.
        game = AvailableGame.query.filter_by(id=game_id_int).first() if result else None
        for row in result:
            devices.append({
                "consoleId": row.console_id,
                "consoleModelNumber": row.model_number,
                "brand": row.brand,
                "is_available": bool(int(row.is_available_int or 0) == 1),
                "consoleTypeName": game.game_name if game else "Unknown",  # If game exists, use game_name
                "consolePrice": game.single_slot_price
            })

        return jsonify(devices), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500

@dashboard_service.route('/updateDeviceStatus/consoleTypeId/<gameid>/console/<console_id>/bookingId/<booking_id>/vendor/<vendor_id>', methods=['POST'])
@transactional_device
def update_console_status(gameid, console_id, booking_id, vendor_id):
    try:
        body = request.get_json(silent=True) or {}
        requested_additional_console_ids = body.get("additional_console_ids") or []
        if requested_additional_console_ids and not isinstance(requested_additional_console_ids, list):
            return jsonify({"error": "additional_console_ids must be a list"}), 400

        current_app.logger.debug(
            "Starting update_console_status | gameid=%s console_id=%s booking_id=%s vendor_id=%s",
            gameid, console_id, booking_id, vendor_id
        )

        console_table_name = f"VENDOR_{vendor_id}_CONSOLE_AVAILABILITY"
        booking_table_name = f"VENDOR_{vendor_id}_DASHBOARD"
        current_app.logger.debug("Resolved table names: %s, %s", console_table_name, booking_table_name)

        # Validate booking start eligibility before occupying console.
        sql_booking_for_start = text(f"""
            SELECT date, start_time, end_time, book_status
            FROM {booking_table_name}
            WHERE book_id = :booking_id AND game_id = :game_id
        """)
        booking_row = db.session.execute(sql_booking_for_start, {
            "booking_id": booking_id,
            "game_id": gameid
        }).fetchone()
        if not booking_row:
            return jsonify({"error": "Booking not found"}), 404
        if booking_row.book_status != "upcoming":
            return jsonify({"error": "Only upcoming bookings can be started"}), 400

        allowed, reason = _booking_start_eligibility(booking_row.date, booking_row.start_time, booking_row.end_time)
        if not allowed:
            return jsonify({"error": reason}), 400

        booking_detail = Booking.query.filter_by(id=int(booking_id)).first()
        squad_details = booking_detail.squad_details if booking_detail and isinstance(booking_detail.squad_details, dict) else {}

        game = AvailableGame.query.filter_by(id=int(gameid)).first()
        console_group = _resolve_console_group_from_name(
            game.game_name if game else "",
            vendor_id=vendor_id,
        )
        is_pc_squad = bool(
            console_group == "pc"
            and bool(squad_details.get("enabled"))
            and int(squad_details.get("player_count") or 1) > 1
        )
        required_console_count = int(squad_details.get("player_count") or 1) if is_pc_squad else 1

        selected_console_ids = [int(console_id)]
        for raw_id in requested_additional_console_ids:
            try:
                cid = int(raw_id)
            except (TypeError, ValueError):
                continue
            if cid not in selected_console_ids:
                selected_console_ids.append(cid)

        if is_pc_squad and len(selected_console_ids) < required_console_count:
            return jsonify({
                "error": f"PC squad booking requires {required_console_count} consoles. "
                         f"Selected {len(selected_console_ids)}."
            }), 400
        if is_pc_squad and len(selected_console_ids) > required_console_count:
            selected_console_ids = selected_console_ids[:required_console_count]

        reserved_ids = squad_details.get("desk_console_ids") or []
        if reserved_ids and set(selected_console_ids) != set(reserved_ids):
            return jsonify({"error": "Start this session on its reserved consoles. Change the booking to use a different variant."}), 409

        from app.services.station_service import refusal
        out_of_service = refusal(db.session, selected_console_ids)
        if out_of_service:
            return jsonify({"error": out_of_service}), 409

        # Free only flags with no live owner. The old check looked at desk
        # bookings alone and could take a PC from an active QR/kiosk session.
        from app.services.kiosk_runtime import heal_console_availability
        from app.services.kiosk_security import vendor_lock
        if db.engine.dialect.name == 'postgresql':
            vendor_lock(int(vendor_id))
        heal_console_availability(int(vendor_id))
        for selected_console_id in selected_console_ids:
            sql_check_availability = text(f"""
                SELECT MIN(CASE WHEN is_available THEN 1 ELSE 0 END) AS is_available_int
                FROM {console_table_name}
                WHERE console_id = :console_id
            """)
            result = db.session.execute(sql_check_availability, {
                "console_id": selected_console_id,
            }).fetchone()
            current_app.logger.debug("Console availability query result: %s", result)

            if not result or result.is_available_int is None:
                current_app.logger.warning("Console not found in availability table")
                return jsonify({"error": f"Console {selected_console_id} not found in availability table"}), 404

            if int(result.is_available_int) != 1:
                current_app.logger.warning("Console already in use | console_id=%s", selected_console_id)
                return jsonify({"error": f"Console {selected_console_id} is already in use"}), 400

        for selected_console_id in selected_console_ids:
            sql_update_status = text(f"""
                UPDATE {console_table_name}
                SET is_available = FALSE
                WHERE console_id = :console_id
            """)
            db.session.execute(sql_update_status, {
                "console_id": selected_console_id,
            })
        current_app.logger.debug("Updated console statuses to occupied: %s", selected_console_ids)

        # Update booking status
        sql_update_booking_status = text(f"""
            UPDATE {booking_table_name}
            SET book_status = 'current', console_id = :console_id
            WHERE book_id = :booking_id AND game_id = :game_id AND book_status = 'upcoming'
        """)
        upd_res = db.session.execute(sql_update_booking_status, {
            "console_id": console_id,
            "game_id": gameid,
            "booking_id": booking_id
        })
        current_app.logger.debug("Booking update executed | rowcount=%s", getattr(upd_res, "rowcount", None))
        if getattr(upd_res, "rowcount", 0) != 1:
            db.session.rollback()
            return jsonify({"error": "Booking is no longer eligible to start"}), 400

        db.session.execute(
            text("UPDATE bookings SET status = 'checked_in' WHERE id = :booking_id AND status IN ('confirmed','pending_verified','pending_acceptance','checked_in')"),
            {"booking_id": booking_id}
        )

        assigned_console_labels = []
        member_console_map = []
        if selected_console_ids:
            label_rows = (
                db.session.query(Console.id, Console.console_number, Console.model_number)
                .filter(Console.id.in_(selected_console_ids))
                .all()
            )
            label_map = {}
            for lr in label_rows:
                preferred = str(lr.console_number or "").strip() or str(lr.model_number or "").strip()
                label_map[int(lr.id)] = preferred or f"Console-{int(lr.id)}"
            assigned_console_labels = [label_map.get(int(cid), f"Console-{int(cid)}") for cid in selected_console_ids]
            if is_pc_squad:
                squad_members = (
                    BookingSquadMember.query
                    .filter(BookingSquadMember.booking_id == int(booking_id))
                    .order_by(BookingSquadMember.member_position.asc())
                    .all()
                )
                for idx, member in enumerate(squad_members):
                    if idx >= len(selected_console_ids):
                        break
                    cid = int(selected_console_ids[idx])
                    member_console_map.append({
                        "member_position": int(member.member_position),
                        "member_user_id": int(member.member_user_id) if member.member_user_id else None,
                        "member_name": member.name_snapshot,
                        "console_id": cid,
                        "console_label": label_map.get(cid, f"Console-{cid}")
                    })

        if booking_detail:
            updated_squad_details = dict(squad_details) if isinstance(squad_details, dict) else {}
            if is_pc_squad:
                updated_squad_details["assigned_console_ids"] = selected_console_ids
            else:
                updated_squad_details["assigned_console_ids"] = [int(console_id)]
            if assigned_console_labels:
                updated_squad_details["assigned_console_labels"] = assigned_console_labels
            if member_console_map:
                updated_squad_details["member_console_map"] = member_console_map
            updated_squad_details["assigned_at"] = datetime.utcnow().isoformat()
            booking_detail.squad_details = updated_squad_details

        db.session.flush()
        # Back-to-back next slots of this gamer run on in this same session
        # (one check-in for 2:00-3:00 + 3:00-4:00), not a second check-in at 3:00.
        joined_booking_ids = []
        if not is_pc_squad:
            from app.services.kiosk_runtime import join_after_start
            joined_booking_ids = join_after_start(int(vendor_id), [int(console_id)])
            if joined_booking_ids:
                db.session.flush()
                _publish_joined_after_commit(int(vendor_id), {int(console_id): joined_booking_ids})
        # Late check-in: full booked time from now when the cafe's Session Timing allows it.
        from app.services.late_start import start_from
        start_from(int(vendor_id), [int(booking_id), *joined_booking_ids], selected_console_ids)
        current_app.logger.debug("DB commit successful")
        _invalidate_vendor_caches(int(vendor_id))

        # ======= Fetch and emit slot update =======
        if getattr(upd_res, "rowcount", None) is None or upd_res.rowcount != 0:
            sql_fetch_booking = text(f"""
                SELECT
                    COALESCE(b.username, u.name) AS username,
                    b.user_id,
                    uc.email AS customer_email,
                    uc.phone AS customer_phone,
                    b.start_time,
                    b.end_time,
                    b.date,
                    b.book_id,
                    b.game_id,
                    b.game_name,
                    b.console_id,
                    b.status,
                    b.book_status,
                    ag.single_slot_price,
                    d.slot_id,
                    d.squad_details,
                    c.model_number AS console_name,
                    c.console_number AS console_number
                FROM {booking_table_name} b
                JOIN available_games ag ON b.game_id = ag.id
                JOIN bookings d ON b.book_id = d.id
                LEFT JOIN users u ON b.user_id = u.id
                LEFT JOIN contact_info uc
                  ON uc.parent_id = b.user_id
                 AND uc.parent_type = 'user'
                LEFT JOIN consoles c ON c.id = b.console_id
                WHERE b.book_id = :booking_id AND b.game_id = :game_id
            """)
            b_row = db.session.execute(sql_fetch_booking, {
                "booking_id": booking_id,
                "game_id": gameid
            }).mappings().fetchone()
            current_app.logger.debug("Fetched booking row: %s", dict(b_row) if b_row else None)

            if b_row and b_row.get("book_status") == "current":
                squad_members = (
                    BookingSquadMember.query
                    .filter(BookingSquadMember.booking_id == int(b_row["book_id"]))
                    .order_by(BookingSquadMember.member_position.asc())
                    .all()
                )
                squad_member_payload = [
                    {
                        "id": int(member.id),
                        "member_user_id": int(member.member_user_id) if member.member_user_id else None,
                        "member_position": int(member.member_position),
                        "is_captain": bool(member.is_captain),
                        "name": member.name_snapshot,
                        "phone": member.phone_snapshot,
                    }
                    for member in squad_members
                ]
                squad_details = b_row.get("squad_details") if isinstance(b_row.get("squad_details"), dict) else {}
                current_item = format_current_slot_item(row={
                    "slot_id": b_row["slot_id"],
                    "book_id": b_row["book_id"],
                    "vendor_id": int(vendor_id),
                    "start_time": b_row["start_time"],
                    "end_time": b_row["end_time"],
                    "status": b_row["status"],
                    "console_id": b_row["console_id"],
                    "username": b_row["username"],
                    "user_id": b_row["user_id"],
                    "customer_email": b_row.get("customer_email"),
                    "customer_phone": b_row.get("customer_phone"),
                    "game_id": b_row["game_id"],
                    "date": b_row["date"],
                    "single_slot_price": b_row["single_slot_price"],
                    "console_name": b_row.get("console_name"),
                    "console_number": b_row.get("console_number"),
                    "squad_enabled": bool(squad_details.get("enabled")) or len(squad_member_payload) > 1,
                    "squad_player_count": int(
                        squad_details.get("player_count")
                        or squad_details.get("playerCount")
                        or (len(squad_member_payload) if squad_member_payload else 1)
                    ),
                    "squad_members": squad_member_payload,
                    "squad_details": squad_details,
                })
                room = f"vendor_{int(vendor_id)}"
                socketio.emit("current_slot", current_item, room=room)
                current_app.logger.debug("Emitted current_slot event to room=%s | data=%s", room, current_item)

                sql_remaining = text(f"""
                    SELECT COUNT(*) AS remaining
                    FROM {console_table_name}
                    WHERE game_id = :game_id AND is_available = TRUE
                """)
                rem_row = db.session.execute(sql_remaining, {"game_id": gameid}).fetchone()
                remaining = int(rem_row.remaining) if rem_row and rem_row.remaining is not None else None
                current_app.logger.debug("Remaining consoles available for game_id=%s: %s", gameid, remaining)

                socketio.emit("console_availability", {
                    "vendorId": int(vendor_id),
                    "game_id": int(gameid),
                    "console_id": int(console_id),
                    "is_available": False,
                    "remaining_available_for_game": remaining
                }, room=room)
                current_app.logger.debug("Emitted console_availability event to room=%s", room)
                for sid in selected_console_ids:
                    if int(sid) == int(console_id):
                        continue
                    socketio.emit("console_availability", {
                        "vendorId": int(vendor_id),
                        "game_id": int(gameid),
                        "console_id": int(sid),
                        "is_available": False,
                        "remaining_available_for_game": remaining
                    }, room=room)
        # ======= END =======

        current_app.logger.debug("Successfully completed update_console_status")
        return jsonify({
            "message": "Console status and booking status updated successfully!",
            "assigned_console_ids": selected_console_ids,
            "assigned_console_labels": assigned_console_labels,
            "member_console_map": member_console_map,
            "required_console_count": required_console_count,
            "is_pc_squad": is_pc_squad,
            "joined_booking_ids": joined_booking_ids,
        }), 200

    except Exception as e:
        db.session.rollback()
        current_app.logger.error("Failed update_console_status | error=%s", str(e))
        return jsonify({"error": str(e)}), 500

def _publish_joined_after_commit(vendor_id, joined):
    """The start handlers commit in their decorator: signal dashboards only
    after that, so a refresh cannot read the pre-commit state."""
    from flask import after_this_request

    @after_this_request
    def _publish(response):
        if response.status_code < 400:
            try:
                from app.services.kiosk_runtime import publish_joined
                publish_joined(vendor_id, joined)
            except Exception:
                current_app.logger.warning("Could not publish joined bookings vendor=%s", vendor_id, exc_info=True)
        return response


_ACCESS_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _share_chain_access_code(booking_ids):
    """Give back-to-back bookings of one gamer the same access code.

    The console guard (cafe_guard_assignment) lets one PC hold several
    'current' bookings only when they share an access code. A pay-at-cafe
    slot booked or accepted separately has none, so starting 2:00 + 2:30
    from the ticket failed with "Console already has a booking during this
    interval". Bookings that already carry a different code are left alone.
    """
    import secrets
    ids = sorted({int(b) for b in booking_ids or []})
    if len(ids) < 2:
        return None
    rows = db.session.execute(text("""
        SELECT id, user_id, game_id, access_code_id FROM bookings
        WHERE id = ANY(:ids) ORDER BY id FOR UPDATE
    """), {"ids": ids}).fetchall()
    if len(rows) < 2 or len({(r.user_id, r.game_id) for r in rows}) != 1:
        return None
    missing = [int(r.id) for r in rows if r.access_code_id is None]
    if not missing:
        return None
    code_id = next((int(r.access_code_id) for r in rows if r.access_code_id is not None), None)
    for _ in range(5):
        if code_id is not None:
            break
        code = "".join(secrets.choice(_ACCESS_CODE_ALPHABET) for _ in range(6))
        try:
            with db.session.begin_nested():
                code_id = db.session.execute(text("""
                    INSERT INTO access_booking_codes (access_code, created_at)
                    VALUES (:code, timezone('UTC', now())) RETURNING id
                """), {"code": code}).scalar()
        except Exception:
            code_id = None  # code collision; try another
    if code_id is None:
        return None
    db.session.execute(text("UPDATE bookings SET access_code_id = :cid WHERE id = ANY(:ids)"),
                       {"cid": code_id, "ids": missing})
    return code_id


def _assign_console_to_multiple_bookings_core(console_id, additional_console_ids, game_id, booking_ids, vendor_id):
    # Dynamic table names
    console_table_name = f"VENDOR_{vendor_id}_CONSOLE_AVAILABILITY"
    booking_table_name = f"VENDOR_{vendor_id}_DASHBOARD"

    # Validate all bookings before occupying console.
    sql_bookings_for_start = text(f"""
        SELECT book_id, date, start_time, end_time, book_status, user_id
        FROM {booking_table_name}
        WHERE book_id = ANY(:booking_ids) AND game_id = :game_id
    """)
    booking_rows = db.session.execute(sql_bookings_for_start, {
        "booking_ids": booking_ids,
        "game_id": game_id
    }).fetchall()
    if len(booking_rows) != len(booking_ids):
        return {"error": "One or more bookings were not found"}, 404

    invalid_status = [r.book_id for r in booking_rows if r.book_status != "upcoming"]
    if invalid_status:
        return {"error": f"Bookings not in upcoming state: {invalid_status}"}, 400

    def _coerce_date_val(value):
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        text = str(value).strip()
        if not text:
            return None
        try:
            return datetime.strptime(text, "%Y-%m-%d").date()
        except ValueError:
            return None

    def _coerce_time_val(value):
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.time()
        if hasattr(value, "strftime") and not isinstance(value, str):
            try:
                return value
            except Exception:
                pass
        text = str(value).strip()
        if not text:
            return None
        for fmt in ("%H:%M:%S", "%H:%M", "%I:%M %p", "%I:%M%p"):
            try:
                return datetime.strptime(text, fmt).time()
            except ValueError:
                continue
        return None

    normalized_rows = []
    not_eligible = []
    for r in booking_rows:
        slot_day = _coerce_date_val(r.date)
        start_time = _coerce_time_val(r.start_time)
        end_time = _coerce_time_val(r.end_time)
        allowed, reason = _booking_start_eligibility(slot_day, start_time, end_time)
        if not allowed:
            not_eligible.append({"booking_id": r.book_id, "reason": reason})
        normalized_rows.append({
            "row": r,
            "date": slot_day,
            "start_time": start_time,
            "end_time": end_time,
        })

    # Allow continuation slots when the first slot is eligible and all bookings
    # belong to the same user on the same date.
    if not_eligible and len(normalized_rows) > 1:
        try:
            rows = [r for r in normalized_rows if r["date"] and r["start_time"] and r["end_time"]]
            if rows:
                rows.sort(key=lambda x: (x["date"], x["start_time"]))
                first = rows[0]
                first_allowed, _ = _booking_start_eligibility(first["date"], first["start_time"], first["end_time"])
                same_user = len({int(r["row"].user_id) for r in rows if r["row"].user_id is not None}) == 1

                def _span(r):
                    begin = datetime.combine(r["date"], r["start_time"])
                    finish = datetime.combine(r["date"], r["end_time"])
                    return begin, finish + timedelta(days=1) if finish <= begin else finish

                # Back-to-back slots form one session, also past midnight.
                spans = [_span(r) for r in rows]
                back_to_back = all(spans[i][0] <= spans[i - 1][1] for i in range(1, len(spans)))
                if first_allowed and same_user and back_to_back:
                    not_eligible = []
        except Exception:
            pass

    if not_eligible:
        return {"error": "Some bookings are not eligible to start", "details": not_eligible}, 400

    first_booking = Booking.query.filter_by(id=int(booking_ids[0])).first()
    first_squad = first_booking.squad_details if first_booking and isinstance(first_booking.squad_details, dict) else {}
    game = AvailableGame.query.filter_by(id=int(game_id)).first()
    console_group = _resolve_console_group_from_name(
        game.game_name if game else "",
        vendor_id=vendor_id,
    )
    is_pc_squad = bool(
        console_group == "pc"
        and bool(first_squad.get("enabled"))
        and int(first_squad.get("player_count") or 1) > 1
    )
    required_console_count = int(first_squad.get("player_count") or 1) if is_pc_squad else 1
    selected_console_ids = [int(console_id)]
    for raw_id in additional_console_ids or []:
        try:
            cid = int(raw_id)
        except (TypeError, ValueError):
            continue
        if cid not in selected_console_ids:
            selected_console_ids.append(cid)
    if is_pc_squad and len(selected_console_ids) < required_console_count:
        return {"error": f"PC squad booking requires {required_console_count} consoles"}, 400
    if is_pc_squad and len(selected_console_ids) > required_console_count:
        selected_console_ids = selected_console_ids[:required_console_count]

    for bid in booking_ids:
        item = Booking.query.filter_by(id=int(bid)).first()
        reserved_ids = (item.squad_details or {}).get("desk_console_ids", []) if item else []
        if reserved_ids and set(selected_console_ids) != set(reserved_ids):
            return {"error": "These bookings must start on their reserved consoles. Start different console assignments separately."}, 409

    from app.services.station_service import refusal
    out_of_service = refusal(db.session, selected_console_ids)
    if out_of_service:
        return {"error": out_of_service}, 409

    for selected_console_id in selected_console_ids:
        stale_current = db.session.execute(
            text(f"""
                SELECT 1
                FROM {booking_table_name}
                WHERE console_id = :console_id
                  AND book_status = 'current'
                LIMIT 1
            """),
            {"console_id": selected_console_id},
        ).fetchone()
        if not stale_current:
            db.session.execute(
                text(f"""
                    UPDATE {console_table_name}
                    SET is_available = TRUE
                    WHERE console_id = :console_id
                """),
                {"console_id": selected_console_id},
            )

        sql_check_availability = text(f"""
            SELECT MIN(CASE WHEN is_available THEN 1 ELSE 0 END) AS is_available_int
            FROM {console_table_name}
            WHERE console_id = :console_id
        """)

        result = db.session.execute(sql_check_availability, {
            "console_id": selected_console_id,
        }).fetchone()

        if not result or result.is_available_int is None:
            return {"error": f"Console {selected_console_id} not found"}, 404

        if int(result.is_available_int) != 1:
            return {"error": f"Console {selected_console_id} is already in use"}, 400

    for selected_console_id in selected_console_ids:
        sql_update_console_status = text(f"""
            UPDATE {console_table_name}
            SET is_available = FALSE
            WHERE console_id = :console_id
        """)

        db.session.execute(sql_update_console_status, {
            "console_id": selected_console_id,
        })

    _share_chain_access_code(booking_ids)
    # ✅ Update multiple bookings to status 'current' and assign the console
    sql_update_bookings = text(f"""
        UPDATE {booking_table_name}
        SET book_status = 'current', console_id = :console_id
        WHERE book_id = ANY(:booking_ids) AND game_id = :game_id AND book_status = 'upcoming'
    """)

    upd_multi = db.session.execute(sql_update_bookings, {
        "console_id": console_id,
        "game_id": game_id,
        "booking_ids": booking_ids
    })
    if getattr(upd_multi, "rowcount", 0) != len(booking_ids):
        db.session.rollback()
        return {"error": "One or more bookings are no longer eligible to start"}, 400

    db.session.execute(
        text("UPDATE bookings SET status = 'checked_in' WHERE id = ANY(:booking_ids) AND status IN ('confirmed','pending_verified','pending_acceptance','checked_in')"),
        {"booking_ids": booking_ids}
    )

    assigned_console_labels = []
    if selected_console_ids:
        label_rows = (
            db.session.query(Console.id, Console.console_number, Console.model_number)
            .filter(Console.id.in_(selected_console_ids))
            .all()
        )
        label_map = {}
        for lr in label_rows:
            preferred = str(lr.console_number or "").strip() or str(lr.model_number or "").strip()
            label_map[int(lr.id)] = preferred or f"Console-{int(lr.id)}"
        assigned_console_labels = [label_map.get(int(cid), f"Console-{int(cid)}") for cid in selected_console_ids]

    booking_models = Booking.query.filter(Booking.id.in_(booking_ids)).all()
    for booking_model in booking_models:
        current_squad = booking_model.squad_details if isinstance(booking_model.squad_details, dict) else {}
        updated_squad = dict(current_squad)
        updated_squad["assigned_console_ids"] = selected_console_ids if is_pc_squad else [int(console_id)]
        if assigned_console_labels:
            updated_squad["assigned_console_labels"] = assigned_console_labels
        if is_pc_squad:
            members = (
                BookingSquadMember.query
                .filter(BookingSquadMember.booking_id == int(booking_model.id))
                .order_by(BookingSquadMember.member_position.asc())
                .all()
            )
            member_console_map = []
            for idx, member in enumerate(members):
                if idx >= len(selected_console_ids):
                    break
                cid = int(selected_console_ids[idx])
                member_console_map.append({
                    "member_position": int(member.member_position),
                    "member_user_id": int(member.member_user_id) if member.member_user_id else None,
                    "member_name": member.name_snapshot,
                    "console_id": cid,
                    "console_label": label_map.get(cid, f"Console-{cid}")
                })
            if member_console_map:
                updated_squad["member_console_map"] = member_console_map
        updated_squad["assigned_at"] = datetime.utcnow().isoformat()
        booking_model.squad_details = updated_squad

    db.session.flush()
    joined_booking_ids = []
    if not is_pc_squad:
        # A further back-to-back slot (bought later) joins the same session too.
        from app.services.kiosk_runtime import join_after_start
        joined_booking_ids = join_after_start(int(vendor_id), [int(console_id)])
        if joined_booking_ids:
            db.session.flush()
            _publish_joined_after_commit(int(vendor_id), {int(console_id): joined_booking_ids})
    # Late check-in: full booked time from now when the cafe's Session Timing allows it.
    from app.services.late_start import start_from
    start_from(int(vendor_id), [*booking_ids, *joined_booking_ids], selected_console_ids)
    _invalidate_vendor_caches(int(vendor_id))

    return {
        "message": "Console assigned to multiple bookings successfully.",
        "assigned_console_ids": selected_console_ids,
        "assigned_console_labels": assigned_console_labels,
        "required_console_count": required_console_count,
        "is_pc_squad": is_pc_squad,
        "joined_booking_ids": joined_booking_ids,
    }, 200


@dashboard_service.route('/assignConsoleToMultipleBookings', methods=['POST'])
@vendor_assignment
def assign_console_to_multiple_bookings():
    try:
        data = request.get_json() or {}
        console_id = data.get('console_id')
        additional_console_ids = data.get('additional_console_ids') or []
        game_id = data.get('game_id')
        booking_ids = data.get('booking_ids')  # List[int]
        vendor_id = data.get('vendor_id')

        if not all([console_id, game_id, booking_ids, vendor_id]):
            return jsonify({"error": "Missing required fields"}), 400

        if not isinstance(booking_ids, list) or not all(isinstance(bid, int) for bid in booking_ids):
            return jsonify({"error": "booking_ids must be a list of integers"}), 400
        if additional_console_ids and not isinstance(additional_console_ids, list):
            return jsonify({"error": "additional_console_ids must be a list"}), 400

        payload, status = _assign_console_to_multiple_bookings_core(
            console_id=console_id,
            additional_console_ids=additional_console_ids,
            game_id=game_id,
            booking_ids=booking_ids,
            vendor_id=vendor_id,
        )
        return jsonify(payload), status

    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500


@dashboard_service.route('/kiosk/start-session', methods=['POST'])
@secure_start
def kiosk_start_session():
    """
    Start a session from kiosk using either booking_id (scan) or access_code.
    Resolves continuation slots, assigns console(s), and emits unlock event.
    """
    try:
        data = request.get_json(silent=True) or {}
        booking_id = data.get("booking_id")
        access_code = data.get("access_code") or data.get("accessCode")
        console_id = data.get("console_id")
        game_id = data.get("game_id")
        vendor_id = data.get("vendor_id")
        additional_console_ids = data.get("additional_console_ids") or []

        if not console_id:
            return jsonify({"error": "console_id is required"}), 400
        if not booking_id and not access_code:
            return jsonify({"error": "booking_id or access_code is required"}), 400

        # Resolve booking_id via access code when needed
        if not booking_id and access_code:
            row = db.session.execute(
                text("""
                    SELECT b.id AS booking_id, b.user_id, b.game_id, ag.vendor_id
                    FROM access_booking_codes a
                    JOIN bookings b ON b.access_code_id = a.id
                    JOIN available_games ag ON ag.id = b.game_id
                    WHERE a.access_code = :code
                    LIMIT 1
                """),
                {"code": access_code}
            ).mappings().first()
            if not row:
                return jsonify({"error": "Invalid access code"}), 404
            booking_id = int(row["booking_id"])
            if not game_id:
                game_id = int(row["game_id"])
            if not vendor_id:
                vendor_id = int(row["vendor_id"])

        # Resolve booking/game/vendor if missing
        if booking_id and (not game_id or not vendor_id):
            row = db.session.execute(
                text("""
                    SELECT b.id AS booking_id, b.user_id, b.game_id, ag.vendor_id
                    FROM bookings b
                    JOIN available_games ag ON ag.id = b.game_id
                    WHERE b.id = :bid
                    LIMIT 1
                """),
                {"bid": booking_id}
            ).mappings().first()
            if not row:
                return jsonify({"error": "Booking not found"}), 404
            if not game_id:
                game_id = int(row["game_id"])
            if not vendor_id:
                vendor_id = int(row["vendor_id"])

        if not vendor_id or not game_id:
            return jsonify({"error": "vendor_id and game_id are required"}), 400

        booking_table_name = f"VENDOR_{vendor_id}_DASHBOARD"
        console_table_name = f"VENDOR_{vendor_id}_CONSOLE_AVAILABILITY"

        target_row = db.session.execute(
            text(f"""
                SELECT book_id, user_id, date, start_time, end_time, book_status
                FROM {booking_table_name}
                WHERE book_id = :bid AND game_id = :game_id
                LIMIT 1
            """),
            {"bid": booking_id, "game_id": game_id}
        ).fetchone()

        if not target_row:
            return jsonify({"error": "Booking not found in dashboard records"}), 404

        user_id = int(target_row.user_id) if target_row.user_id is not None else None
        slot_date = target_row.date

        # Pull all same-user bookings for the same date + game
        booking_rows = db.session.execute(
            text(f"""
                SELECT book_id, user_id, date, start_time, end_time, book_status
                FROM {booking_table_name}
                WHERE user_id = :user_id
                  AND game_id = :game_id
                  AND date = :slot_date
                  AND book_status IN ('upcoming','current')
                  AND (:code_id IS NULL OR book_id IN (SELECT id FROM bookings WHERE access_code_id=:code_id))
                  AND (console_id IS NULL OR console_id<=0 OR console_id=:console_id)
                  -- A follow-on slot the cafe has not accepted yet is not started (or
                  -- later closed and billed) with this session.
                  AND (book_id = :bid OR book_id IN (SELECT id FROM bookings WHERE status IN ('confirmed','checked_in')))
                ORDER BY start_time ASC
            """),
            {"user_id": user_id, "game_id": game_id, "slot_date": slot_date, "code_id": g.kiosk_access_code_id, "console_id": int(console_id), "bid": int(booking_id)}
        ).fetchall()

        if not booking_rows:
            booking_rows = [target_row]

        def _to_dt(slot_day, tval):
            return datetime.combine(slot_day, tval)

        # Build consecutive groups
        groups = []
        current = []
        for row in booking_rows:
            if not row.start_time or not row.end_time or not row.date:
                continue
            if not current:
                current = [row]
                continue
            prev = current[-1]
            prev_end = _to_dt(prev.date, prev.end_time)
            curr_start = _to_dt(row.date, row.start_time)
            if prev_end <= _to_dt(prev.date, prev.start_time):
                prev_end += timedelta(days=1)
            gap_minutes = (curr_start - prev_end).total_seconds() / 60.0
            if abs(gap_minutes) < 1:
                current.append(row)
            else:
                groups.append(current)
                current = [row]
        if current:
            groups.append(current)

        target_group = None
        active_group = None
        now_ist = datetime.now(IST).replace(tzinfo=None)

        for group in groups:
            ids = {int(r.book_id) for r in group}
            if int(booking_id) in ids:
                target_group = group
            group_start = _to_dt(group[0].date, group[0].start_time)
            group_end = _to_dt(group[-1].date, group[-1].end_time)
            if group_end <= group_start:
                group_end += timedelta(days=1)
            if group_start <= now_ist <= (group_end + timedelta(minutes=KIOSK_GRACE_MIN)):
                active_group = group

        chosen_group = target_group or active_group
        if active_group and target_group:
            if {int(r.book_id) for r in active_group} & {int(r.book_id) for r in target_group}:
                chosen_group = active_group

        if not chosen_group:
            return jsonify({"error": "No valid consecutive booking window found"}), 400

        chosen_ids = [int(r.book_id) for r in chosen_group]
        merged_start = _to_dt(chosen_group[0].date, chosen_group[0].start_time)
        merged_end = _to_dt(chosen_group[-1].date, chosen_group[-1].end_time)
        if merged_end <= merged_start:
            merged_end += timedelta(days=1)

        def _emit_current_for_bookings(selected_booking_ids, selected_console_ids):
            try:
                room = f"vendor_{int(vendor_id)}"
                for bid in selected_booking_ids:
                    sql_fetch_booking = text(f"""
                        SELECT
                            COALESCE(b.username, u.name) AS username,
                            b.user_id,
                            uc.email AS customer_email,
                            uc.phone AS customer_phone,
                            b.start_time,
                            b.end_time,
                            b.date,
                            b.book_id,
                            b.game_id,
                            b.game_name,
                            b.console_id,
                            b.status,
                            b.book_status,
                            ag.single_slot_price,
                            d.slot_id,
                            d.squad_details,
                            c.model_number AS console_name,
                            c.console_number AS console_number
                        FROM {booking_table_name} b
                        JOIN available_games ag ON b.game_id = ag.id
                        JOIN bookings d ON b.book_id = d.id
                        LEFT JOIN users u ON b.user_id = u.id
                        LEFT JOIN contact_info uc
                          ON uc.parent_id = b.user_id
                         AND uc.parent_type = 'user'
                        LEFT JOIN consoles c ON c.id = b.console_id
                        WHERE b.book_id = :booking_id AND b.game_id = :game_id
                    """)
                    b_row = db.session.execute(sql_fetch_booking, {
                        "booking_id": bid,
                        "game_id": game_id
                    }).mappings().fetchone()

                    if not b_row or b_row.get("book_status") != "current":
                        continue

                    squad_members = (
                        BookingSquadMember.query
                        .filter(BookingSquadMember.booking_id == int(b_row["book_id"]))
                        .order_by(BookingSquadMember.member_position.asc())
                        .all()
                    )
                    squad_member_payload = [
                        {
                            "id": int(member.id),
                            "member_user_id": int(member.member_user_id) if member.member_user_id else None,
                            "member_position": int(member.member_position),
                            "is_captain": bool(member.is_captain),
                            "name": member.name_snapshot,
                            "phone": member.phone_snapshot,
                        }
                        for member in squad_members
                    ]
                    squad_details = b_row.get("squad_details") if isinstance(b_row.get("squad_details"), dict) else {}
                    current_item = format_current_slot_item(row={
                        "slot_id": b_row["slot_id"],
                        "book_id": b_row["book_id"],
                        "vendor_id": int(vendor_id),
                        "start_time": b_row["start_time"],
                        "end_time": b_row["end_time"],
                        "status": b_row["status"],
                        "console_id": b_row["console_id"],
                        "username": b_row["username"],
                        "user_id": b_row["user_id"],
                        "customer_email": b_row.get("customer_email"),
                        "customer_phone": b_row.get("customer_phone"),
                        "game_id": b_row["game_id"],
                        "date": b_row["date"],
                        "single_slot_price": b_row["single_slot_price"],
                        "console_name": b_row.get("console_name"),
                        "console_number": b_row.get("console_number"),
                        "squad_enabled": bool(squad_details.get("enabled")) or len(squad_member_payload) > 1,
                        "squad_player_count": int(
                            squad_details.get("player_count")
                            or squad_details.get("playerCount")
                            or (len(squad_member_payload) if squad_member_payload else 1)
                        ),
                        "squad_members": squad_member_payload,
                        "squad_details": squad_details,
                    })
                    socketio.emit("current_slot", current_item, room=room)

                if selected_console_ids:
                    sql_remaining = text(f"""
                        SELECT COUNT(*) AS remaining
                        FROM {console_table_name}
                        WHERE game_id = :game_id AND is_available = TRUE
                    """)
                    rem_row = db.session.execute(sql_remaining, {"game_id": game_id}).fetchone()
                    remaining = int(rem_row.remaining) if rem_row and rem_row.remaining is not None else None
                    for cid in selected_console_ids:
                        socketio.emit("console_availability", {
                            "vendorId": int(vendor_id),
                            "game_id": int(game_id),
                            "console_id": int(cid),
                            "is_available": False,
                            "remaining_available_for_game": remaining
                        }, room=room)
            except Exception:
                current_app.logger.exception("Failed emitting current_slot from kiosk_start_session")

        if any(str(r.book_status).lower() == "current" for r in chosen_group):
            _share_chain_access_code([int(r.book_id) for r in chosen_group])
            # If part of the same contiguous group has crossed its own start_time,
            # promote it to current so continuation stays consistent everywhere.
            promoted_ids = []
            for row in chosen_group:
                if str(row.book_status).lower() != "upcoming":
                    continue
                row_start_dt = _to_dt(row.date, row.start_time)
                if now_ist < (row_start_dt - timedelta(seconds=15)):
                    continue
                update_res = db.session.execute(
                    text(f"""
                        UPDATE {booking_table_name}
                        SET book_status = 'current', console_id = :console_id
                        WHERE book_id = :booking_id
                          AND game_id = :game_id
                          AND book_status = 'upcoming'
                    """),
                    {
                        "console_id": int(console_id),
                        "booking_id": int(row.book_id),
                        "game_id": int(game_id),
                    }
                )
                if int(update_res.rowcount or 0) > 0:
                    promoted_ids.append(int(row.book_id))
                    db.session.execute(
                        text("""
                            UPDATE bookings
                            SET status = 'checked_in'
                            WHERE id = :booking_id
                              AND status IN ('pending', 'confirmed')
                        """),
                        {"booking_id": int(row.book_id)}
                    )
            if promoted_ids:
                db.session.execute(
                    text(f"""
                        UPDATE {console_table_name}
                        SET is_available = FALSE
                        WHERE console_id = :console_id
                          AND game_id = :game_id
                    """),
                    {"console_id": int(console_id), "game_id": int(game_id)}
                )
                db.session.flush()

            # Idempotent: already started, just re-emit unlock
            _emit_to_kiosk(
                kiosk_id=int(console_id),
                event="unlock_request",
                data={
                    "type": "unlock_request",
                    "console_id": int(console_id),
                    "data": {
                        "booking_id": int(booking_id),
                        "start_time": merged_start.replace(tzinfo=IST).astimezone(dt_timezone.utc).isoformat(),
                        "end_time": merged_end.replace(tzinfo=IST).astimezone(dt_timezone.utc).isoformat(),
                    },
                },
            )
            g.kiosk_after_commit.append(lambda: _emit_current_for_bookings(chosen_ids, [int(console_id)]))
            return jsonify({
                "message": "Session already started; unlock re-sent",
                "booking_ids": chosen_ids,
                "promoted_booking_ids": promoted_ids,
            }), 200

        payload, status = _assign_console_to_multiple_bookings_core(
            console_id=console_id,
            additional_console_ids=additional_console_ids,
            game_id=game_id,
            booking_ids=chosen_ids,
            vendor_id=vendor_id,
        )
        if status != 200:
            return jsonify(payload), status

        # Enrich unlock payload
        booking = Booking.query.filter_by(id=int(booking_id)).first()
        game = AvailableGame.query.filter_by(id=int(game_id)).first()
        user = User.query.filter_by(id=int(user_id)).first() if user_id else None
        vendor = Vendor.query.filter_by(id=int(vendor_id)).first()

        _emit_to_kiosk(
            kiosk_id=int(console_id),
            event="unlock_request",
            data={
                "type": "unlock_request",
                "console_id": int(console_id),
                "data": {
                    "booking_id": int(booking_id),
                    "start_time": merged_start.replace(tzinfo=IST).astimezone(dt_timezone.utc).isoformat(),
                    "end_time": merged_end.replace(tzinfo=IST).astimezone(dt_timezone.utc).isoformat(),
                    "user_id": user.id if user else None,
                    "user_name": user.name if user else None,
                    "vendor_id": vendor.id if vendor else None,
                    "vendor_name": vendor.cafe_name if vendor else None,
                    "game_id": game.id if game else None,
                    "game_name": game.game_name if game else None,
                },
            },
        )

        selected_console_ids = payload.get("assigned_console_ids") if isinstance(payload, dict) else None
        if not selected_console_ids:
            selected_console_ids = [int(console_id)]
        g.kiosk_after_commit.append(lambda: _emit_current_for_bookings(chosen_ids, selected_console_ids))

        return jsonify({
            "message": "Session started and kiosk unlocked",
            "booking_ids": chosen_ids,
            "merged_start": merged_start.isoformat(),
            "merged_end": merged_end.isoformat(),
            "assign": payload,
            "unlock": {
                "booking_id": int(booking_id),
                "console_id": int(console_id),
                "start_time": merged_start.replace(tzinfo=IST).astimezone(dt_timezone.utc).isoformat(),
                "end_time": merged_end.replace(tzinfo=IST).astimezone(dt_timezone.utc).isoformat(),
                "user_id": user.id if user else None,
                "user_name": user.name if user else None,
                "vendor_id": vendor.id if vendor else None,
                "vendor_name": vendor.cafe_name if vendor else None,
                "game_id": game.id if game else None,
                "game_name": game.game_name if game else None,
            },
        }), 200

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("kiosk_start_session failed")
        return jsonify({"error": str(e)}), 500

@dashboard_service.route('/kiosk/unlink', methods=['POST'])
def kiosk_unlink():
    from app.services.kiosk_security import linked_identity, KioskError, positive_id
    data = request.get_json(silent=True) or {}
    token = data.get("session_token")
    if token is None:
        # A PS TV unlinks with its bearer and no body; PC kiosks send session_token.
        from app.services.kiosk_security import bearer_token
        try:
            from app.services import console_tv
            if console_tv.ready() and console_tv.device_link(bearer_token()):
                token = bearer_token()
        except (ImportError, KioskError):
            pass
    identity = linked_identity(token)
    for field in ("console_id", "vendor_id"):
        if data.get(field) is not None and positive_id(data[field]) != identity[field]:
            raise KioskError(field + "_mismatch", 403)
    if data.get("kiosk_id") is not None and str(data["kiosk_id"]) != identity["kiosk_id"]:
        raise KioskError("kiosk_id_mismatch", 403)
    db.session.execute(text("UPDATE console_link_sessions SET status='closed', ended_at=now(), close_reason='kiosk' WHERE id=:id AND status='active'"), {"id": identity["id"]})
    db.session.commit()
    _invalidate_vendor_caches(identity["vendor_id"])
    return jsonify({"status": "success", "closed": 1, "console_id": identity["console_id"]}), 200


@dashboard_service.route('/releaseDevice/consoleTypeId/<gameid>/console/<console_id>/vendor/<vendor_id>', methods=['POST'])
@transactional_device
def release_console(gameid, console_id, vendor_id):
    try:
        # ✅ Define the dynamic console availability table name
        console_table_name = f"VENDOR_{vendor_id}_CONSOLE_AVAILABILITY"
        booking_table_name = f"VENDOR_{vendor_id}_DASHBOARD"

        # ✅ Check if the console exists in the table
        sql_check_console = text(f"""
            SELECT MIN(CASE WHEN is_available THEN 1 ELSE 0 END) AS is_available_int
            FROM {console_table_name}
            WHERE console_id = :console_id
        """)

        result = db.session.execute(sql_check_console, {
            "console_id": console_id,
        }).fetchone()

        if not result or result.is_available_int is None:
            return jsonify({"error": "Console not found in the availability table"}), 404

        is_available = int(result.is_available_int) == 1

        if is_available:
            # Self-heal stale dashboard linkage if console is already free but
            # booking table still has dangling 'current' rows.
            healed = db.session.execute(
                text(f"""
                    UPDATE {booking_table_name}
                    SET book_status = 'completed'
                    WHERE console_id = :console_id
                      AND book_status = 'current'
                    RETURNING book_id
                """),
                {"console_id": console_id}
            ).fetchall()

            if healed:
                healed_ids = [int(r[0]) for r in healed if r and r[0] is not None]
                if healed_ids:
                    db.session.execute(
                        text("UPDATE bookings SET status = 'completed' WHERE id = ANY(:booking_ids)"),
                        {"booking_ids": healed_ids}
                    )
                    db.session.flush()
                    _invalidate_vendor_caches(int(vendor_id))
                    return jsonify({"message": "Console already free; stale session link cleaned."}), 200

            return jsonify({"message": "Console is already available"}), 200

        # ✅ Update the status to TRUE (available)
        sql_update_status = text(f"""
            UPDATE {console_table_name}
            SET is_available = TRUE
            WHERE console_id = :console_id
        """)

        db.session.execute(sql_update_status, {
            "console_id": console_id,
        })

        # For PC squad sessions, a single booking may own multiple consoles.
        # Releasing one console should only partially end session until all assigned
        # consoles are released.
        active_rows = db.session.execute(
            text(f"""
                SELECT DISTINCT book_id
                FROM {booking_table_name}
                WHERE game_id = :game_id AND book_status = 'current'
            """),
            {"game_id": gameid}
        ).fetchall()
        active_booking_ids = [int(r.book_id) for r in active_rows if r and r.book_id is not None]

        partial_release = False
        completed_booking_ids = []
        matched_pc_squad_booking_id = None

        if active_booking_ids:
            booking_models = Booking.query.filter(Booking.id.in_(active_booking_ids)).all()
            for booking_model in booking_models:
                details = booking_model.squad_details if isinstance(booking_model.squad_details, dict) else {}
                assigned_ids = details.get("assigned_console_ids") if isinstance(details.get("assigned_console_ids"), list) else []
                normalized_assigned = []
                for cid in assigned_ids:
                    try:
                        normalized_assigned.append(int(cid))
                    except (TypeError, ValueError):
                        continue
                is_pc_squad = bool(
                    str(details.get("console_group") or "").lower() == "pc"
                    and len(normalized_assigned) > 0
                    and (details.get("enabled") is True or int(details.get("player_count") or details.get("playerCount") or 1) > 1)
                )
                if not is_pc_squad:
                    continue
                if int(console_id) not in normalized_assigned:
                    continue

                matched_pc_squad_booking_id = int(booking_model.id)
                remaining_ids = [cid for cid in normalized_assigned if cid != int(console_id)]
                released_ids = details.get("released_console_ids") if isinstance(details.get("released_console_ids"), list) else []
                normalized_released = []
                for rid in released_ids:
                    try:
                        normalized_released.append(int(rid))
                    except (TypeError, ValueError):
                        continue
                if int(console_id) not in normalized_released:
                    normalized_released.append(int(console_id))

                updated = dict(details)
                updated["assigned_console_ids"] = remaining_ids
                updated["released_console_ids"] = normalized_released
                booking_model.squad_details = updated

                if remaining_ids:
                    partial_release = True
                    db.session.execute(
                        text(f"""
                            UPDATE {booking_table_name}
                            SET console_id = :next_console_id
                            WHERE book_id = :booking_id
                              AND game_id = :game_id
                              AND book_status = 'current'
                        """),
                        {
                            "next_console_id": int(remaining_ids[0]),
                            "booking_id": int(booking_model.id),
                            "game_id": gameid,
                        }
                    )
                else:
                    db.session.execute(
                        text(f"""
                            UPDATE {booking_table_name}
                            SET book_status = 'completed'
                            WHERE book_id = :booking_id
                              AND game_id = :game_id
                              AND book_status = 'current'
                        """),
                        {"booking_id": int(booking_model.id), "game_id": gameid}
                    )
                    booking_model.status = "completed"
                    completed_booking_ids.append(int(booking_model.id))
                break

        if not matched_pc_squad_booking_id:
            # ✅ Move lifecycle one-way: current -> completed only
            sql_update_booking_status = text(f"""
                UPDATE {booking_table_name}
                SET book_status = 'completed'
                WHERE console_id = :console_id AND game_id = :game_id AND book_status = 'current'
                RETURNING book_id
            """)

            upd_release = db.session.execute(sql_update_booking_status, {
                "console_id": console_id,
                "game_id": gameid
            }).fetchall()
            if not upd_release:
                # Console was occupied in availability but no current dashboard row matched.
                # Keep console released and return a self-healed response instead of rolling back.
                db.session.flush()
                _invalidate_vendor_caches(int(vendor_id))
                return jsonify({
                    "message": "Console released from stale occupied state; no active current session row found."
                }), 200
            completed_booking_ids = [int(r.book_id) for r in upd_release if r and r.book_id is not None]

            if completed_booking_ids:
                db.session.execute(
                    text("""
                        UPDATE bookings
                        SET status = 'completed'
                        WHERE id = ANY(:booking_ids)
                    """),
                    {"booking_ids": completed_booking_ids}
                )

        # Keep when play ended, so a gamer who pays later is billed only for
        # the time played (the booking service reads released_at).
        if completed_booking_ids:
            released_at = datetime.now(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None, microsecond=0).isoformat()
            for released in Booking.query.filter(Booking.id.in_(completed_booking_ids)).all():
                details = dict(released.squad_details) if isinstance(released.squad_details, dict) else {}
                details.setdefault("released_at", released_at)
                released.squad_details = details

        # Commit the changes
        db.session.flush()
        _invalidate_vendor_caches(int(vendor_id))
        # ADDED: Calculate remaining available consoles after release
        sql_remaining = text(f"""
            SELECT COUNT(*) AS remaining
            FROM {console_table_name}
            WHERE game_id = :game_id AND is_available = TRUE
        """)
        rem_row = db.session.execute(sql_remaining, {"game_id": gameid}).fetchone()
        remaining = int(rem_row.remaining) if rem_row and rem_row.remaining is not None else None
        current_app.logger.debug("Remaining consoles available for game_id=%s: %s", gameid, remaining)
        
        #  ADDED: Emit console_availability event (same as session start but with is_available: True)
        room = f"vendor_{int(vendor_id)}"
        socketio.emit("console_availability", {
            "vendorId": int(vendor_id),
            "game_id": int(gameid),
            "console_id": int(console_id),
            "is_available": True,  #  Console is now AVAILABLE (opposite of session start)
            "remaining_available_for_game": remaining
        }, room=room)
        current_app.logger.debug("Emitted console_availability event to room=%s - console now available", room)
        

        if partial_release:
            return jsonify({
                "message": "Console released for squad member. Session remains active for remaining consoles.",
                "partial_release": True,
                "booking_id": matched_pc_squad_booking_id,
            }), 200

        return jsonify({
            "message": "Console released successfully!",
            "partial_release": False,
            "completed_booking_ids": completed_booking_ids,
        }), 200

    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500

@dashboard_service.route('/getAllDevice/vendor/<int:vendor_id>', methods=['GET'])
def get_all_device_for_vendor(vendor_id):
    try:
        console_table_name = f"VENDOR_{vendor_id}_CONSOLE_AVAILABILITY"

        sql_query = text(f"""
            SELECT ca.console_id, c.model_number, c.brand, ca.is_available, ca.game_id
            FROM {console_table_name} ca
            JOIN consoles c ON ca.console_id = c.id
            WHERE ca.vendor_id = :vendor_id
        """)

        result = db.session.execute(sql_query, {"vendor_id": vendor_id}).fetchall()
        game_ids = {row.game_id for row in result if row.game_id is not None}
        games = (
            AvailableGame.query
            .filter(AvailableGame.id.in_(game_ids))
            .all()
            if game_ids else []
        )
        game_lookup = {game.id: game for game in games}

        devices = []
        for row in result:
            game = game_lookup.get(row.game_id)

            devices.append({
                "consoleId": row.console_id,
                "consoleModelNumber": row.model_number,
                "brand": row.brand,
                "is_available": row.is_available,
                "consoleTypeName": game.game_name if game else "Unknown",
                "console_type_id": row.game_id,
                "consolePrice": game.single_slot_price if game else None
            })

        return jsonify(devices), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500

@dashboard_service.route('/getLandingPage/vendor/<int:vendor_id>', methods=['GET'])
def get_landing_page_vendor(vendor_id):
    """Fetches vendor dashboard data including stats, booking stats, upcoming bookings, and current slots."""
    started_at = time.perf_counter()
    cache_key = f"vendor:{vendor_id}"
    now_ts = time.time()

    with _landing_page_cache_lock:
        cached_entry = _landing_page_cache.get(cache_key)
    if cached_entry and cached_entry["expires_at"] > now_ts:
        response = jsonify(cached_entry["payload"])
        response.headers["X-Cache"] = "HIT"
        response.headers["X-Response-Time-ms"] = f"{(time.perf_counter() - started_at) * 1000:.2f}"
        return response, 200

    try:
        table_name = f"VENDOR_{vendor_id}_DASHBOARD"
        availability_table = f"VENDOR_{vendor_id}_CONSOLE_AVAILABILITY"
        today = datetime.utcnow().date()
        now_ist_dt = datetime.now(IST).replace(tzinfo=None)
        today_ist = now_ist_dt.date()
        # Optional history controls:
        # - history_date=YYYY-MM-DD (exact date)
        # - history_days=N (rolling window, capped)
        history_days = LANDING_HISTORY_DAYS
        history_days_raw = request.args.get("history_days")
        if history_days_raw:
            try:
                history_days = max(0, min(60, int(history_days_raw)))
            except (TypeError, ValueError):
                history_days = LANDING_HISTORY_DAYS

        history_date_raw = (request.args.get("history_date") or "").strip()
        exact_history_date = None
        if history_date_raw:
            try:
                exact_history_date = datetime.strptime(history_date_raw, "%Y-%m-%d").date()
            except ValueError:
                exact_history_date = None

        if exact_history_date is not None:
            history_from_date = exact_history_date
            history_to_date = exact_history_date
        else:
            history_from_date = today_ist - timedelta(days=history_days)
            history_to_date = today_ist + timedelta(days=LANDING_UPCOMING_DAYS_AHEAD)

        terminal_booking_statuses = (
            "completed",
            "cancelled",
            "canceled",
            "rejected",
            "discarded",
            "no_show",
            "verification_failed",
        )

        # Completion is an explicit lifecycle transition, never inferred from
        # occupancy or the scheduled end time during a dashboard read.

        # Keep dashboard lifecycle aligned with canonical bookings.status for no-show states.
        db.session.execute(
            text(f"""
                UPDATE {table_name} b
                SET book_status = 'discarded'
                FROM bookings d
                WHERE d.id = b.book_id
                  AND LOWER(COALESCE(d.status, '')) IN ('discarded', 'no_show')
                  AND b.book_status <> 'discarded'
            """),
            {},
        )
        db.session.commit()

        # Keep dashboard lifecycle aligned with canonical bookings.status for terminal states.
        db.session.execute(
            text(f"""
                UPDATE {table_name} b
                SET book_status = 'completed'
                FROM bookings d
                WHERE d.id = b.book_id
                  AND LOWER(COALESCE(d.status, '')) IN (
                      'completed', 'cancelled', 'canceled', 'rejected', 'verification_failed'
                  )
                  AND b.book_status <> 'completed'
            """),
            {},
        )
        db.session.commit()
        # The sync above closes bookings without freeing their PCs; free them now.
        try:
            from app.services.kiosk_runtime import heal_console_availability
            from app.services.kiosk_security import vendor_lock
            if db.engine.dialect.name == 'postgresql':
                vendor_lock(vendor_id)
                if heal_console_availability(vendor_id):
                    _invalidate_vendor_caches(int(vendor_id))
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Stale console heal failed vendor=%s", vendor_id)

        # Self-heal overdue upcoming rows as "discarded" (no-show), not completed.
        overdue_upcoming_rows = db.session.execute(
            text(f"""
                UPDATE {table_name} b
                SET book_status = 'discarded'
                WHERE b.book_status = 'upcoming'
                  -- By the real end: an 11:40 PM - 1:40 AM booking is still on after midnight.
                  AND b.date + b.end_time
                      + CASE WHEN b.end_time <= b.start_time THEN interval '1 day' ELSE interval '0 day' END
                      < :now_ist
                RETURNING b.book_id
            """),
            {"now_ist": now_ist_dt},
        ).fetchall()
        if overdue_upcoming_rows:
            discarded_ids = [int(r[0]) for r in overdue_upcoming_rows if r and r[0] is not None]
            if discarded_ids:
                db.session.execute(
                    text("""
                        UPDATE bookings
                        SET status = 'no_show'
                        WHERE id = ANY(:booking_ids)
                          AND LOWER(COALESCE(status, '')) NOT IN
                              ('completed', 'cancelled', 'canceled', 'rejected', 'discarded', 'no_show', 'verification_failed')
                    """),
                    {"booking_ids": discarded_ids},
                )
                db.session.commit()

        # Vendor-scoped transaction summary in one query.
        transaction_summary = (
            db.session.query(
                func.coalesce(
                    func.sum(case((Transaction.booked_date == today, Transaction.amount), else_=0.0)),
                    0.0
                ).label("today_earnings"),
                func.coalesce(
                    func.sum(case((Transaction.booked_date == today, 1), else_=0)),
                    0
                ).label("today_bookings"),
                func.coalesce(
                    func.sum(case((Transaction.settlement_status == 'pending', Transaction.amount), else_=0.0)),
                    0.0
                ).label("pending_amount"),
                func.coalesce(
                    func.sum(case((Transaction.booked_date == today, Transaction.app_fee_amount), else_=0.0)),
                    0.0
                ).label("today_app_fees"),
                func.coalesce(
                    func.sum(case((Transaction.settlement_status == 'pending', Transaction.app_fee_amount), else_=0.0)),
                    0.0
                ).label("pending_app_fees"),
            )
            .filter(Transaction.vendor_id == vendor_id)
            .one()
        )

        today_earnings = float(transaction_summary.today_earnings or 0)
        today_bookings = int(transaction_summary.today_bookings or 0)
        pending_amount = float(transaction_summary.pending_amount or 0)
        today_app_fees = float(transaction_summary.today_app_fees or 0)
        pending_app_fees = float(transaction_summary.pending_app_fees or 0)
        from app.services.session_extensions import ready as extensions_ready, financial_totals
        if extensions_ready():
            extension_totals=financial_totals(vendor_id,today)
            today_earnings+=extension_totals['earned_paise']/100
            pending_amount+=extension_totals['pending_paise']/100
        cleared_amount = today_earnings - pending_amount
        net_earnings = max(today_earnings - today_app_fees, 0.0)
        net_pending_amount = max(pending_amount - pending_app_fees, 0.0)
        net_cleared_amount = max(net_earnings - net_pending_amount, 0.0)

        # Played-but-unpaid bookings (pay at cafe, pay after the session, a
        # cancelled QR) must stay collectable after the session is closed.
        # Credit-account charges are collected on the monthly statement instead.
        awaiting_payment_ids = [int(r[0]) for r in db.session.execute(text("""
            SELECT t.booking_id
            FROM transactions t
            JOIN bookings d ON d.id = t.booking_id
            WHERE t.vendor_id = :vendor_id
              AND t.settlement_status = 'pending'
              AND LOWER(COALESCE(d.status, '')) = 'completed'
              AND LOWER(COALESCE(t.mode_of_payment, '')) NOT IN ('monthly_credit', 'credit')
              AND t.booked_date >= :since
            GROUP BY t.booking_id
            HAVING SUM(CASE WHEN COALESCE(t.total_with_tax, 0) > 0 THEN t.total_with_tax
                            ELSE COALESCE(t.amount, 0) END) > 0.01
            ORDER BY MAX(t.booked_date) DESC
            LIMIT 50
        """), {"vendor_id": vendor_id, "since": today_ist - timedelta(days=30)}).fetchall()]
        # PC extra time is billed by the kiosk runtime, not by a transaction, so a
        # prepaid booking ended at the PC can still owe money: keep it here too.
        from app.services.session_extensions import unpaid_ended_bookings
        unpaid_runtimes = unpaid_ended_bookings(
            vendor_id, datetime.utcnow() - timedelta(days=30), awaiting_payment_ids)
        awaiting_payment_ids += [bid for bid in unpaid_runtimes if bid not in set(awaiting_payment_ids)]
        awaiting_payment_set = set(awaiting_payment_ids)

        # Fetch bookings from vendor-specific dashboard table (single query).
        sql_fetch_bookings = text(f"""
            SELECT 
                COALESCE(b.username, u.name) AS username, 
                b.user_id, 
                uc.email AS customer_email,
                uc.phone AS customer_phone,
                b.start_time, 
                b.end_time, 
                b.date, 
                b.book_id, 
                b.game_id, 
                b.game_name, 
                b.console_id, 
                b.status, 
                b.book_status,
                ag.single_slot_price,
                d.slot_id,
                d.squad_details,
                access.access_code AS gamer_access_code,
                d.status AS canonical_booking_status,
                ca.is_available AS console_is_available,
                c.model_number AS console_name,
                c.brand AS console_brand,
                c.console_number AS console_number,
                c.console_type AS console_type
            FROM {table_name} b
            JOIN available_games ag ON b.game_id = ag.id
            JOIN bookings d ON b.book_id = d.id
            LEFT JOIN access_booking_codes access ON access.id = d.access_code_id
            LEFT JOIN users u ON b.user_id = u.id
            LEFT JOIN contact_info uc
              ON uc.parent_id = b.user_id
             AND uc.parent_type = 'user'
            LEFT JOIN {availability_table} ca
              ON ca.vendor_id = :vendor_id
             AND ca.console_id = b.console_id
             AND ca.game_id = b.game_id
            LEFT JOIN consoles c ON c.id = b.console_id
            WHERE (b.date BETWEEN :history_from_date AND :history_to_date)
               OR (b.book_status = 'current' AND d.status NOT IN ('completed', 'cancelled', 'canceled', 'no_show', 'discarded'))
               OR b.book_id = ANY(CAST(:awaiting_payment_ids AS int[]))
            ORDER BY b.date ASC, b.start_time ASC, b.book_id ASC
        """)
        result = db.session.execute(
            sql_fetch_bookings,
            {
                "vendor_id": vendor_id,
                "history_from_date": history_from_date,
                "history_to_date": history_to_date,
                "awaiting_payment_ids": awaiting_payment_ids,
            },
        ).fetchall()

        upcoming_bookings = []
        current_slots = []
        history_bookings = []

        booking_ids = [row.book_id for row in result]
        assigned_console_labels: Dict[int, str] = {}
        payment_states = {}
        if booking_ids:
            for booking_id, status in db.session.query(Transaction.booking_id, Transaction.settlement_status).filter(
                Transaction.vendor_id == vendor_id, Transaction.booking_id.in_(booking_ids),
                Transaction.amount > 0,
            ).distinct():
                payment_states.setdefault(booking_id, set()).add(str(status or "").lower())

        if booking_ids:
            meals_lookup = set(
                r[0] for r in db.session.query(BookingExtraService.booking_id)
                .filter(BookingExtraService.booking_id.in_(booking_ids))
                .distinct()
                .all()
            )
            assigned_console_ids = set()
            for r in result:
                details = r.squad_details if isinstance(r.squad_details, dict) else {}
                ids = details.get("assigned_console_ids")
                if isinstance(ids, list):
                    for cid in ids:
                        try:
                            assigned_console_ids.add(int(cid))
                        except (TypeError, ValueError):
                            continue
            if assigned_console_ids:
                console_rows = (
                    db.session.query(Console.id, Console.console_number, Console.model_number, Console.brand)
                    .filter(Console.id.in_(assigned_console_ids))
                    .all()
                )
                for console_row in console_rows:
                    model_label = str(console_row.model_number or "").strip()
                    number_label = str(console_row.console_number or "").strip()
                    if model_label:
                        assigned_console_labels[int(console_row.id)] = model_label
                    elif number_label:
                        assigned_console_labels[int(console_row.id)] = f"Console {number_label}"
                    else:
                        assigned_console_labels[int(console_row.id)] = f"Console-{console_row.id}"
            squad_member_rows = (
                BookingSquadMember.query
                .filter(BookingSquadMember.booking_id.in_(booking_ids))
                .order_by(BookingSquadMember.booking_id.asc(), BookingSquadMember.member_position.asc())
                .all()
            )
            squad_members_by_booking = defaultdict(list)
            for member in squad_member_rows:
                squad_members_by_booking[int(member.booking_id)].append({
                    "id": int(member.id),
                    "member_user_id": int(member.member_user_id) if member.member_user_id else None,
                    "member_position": int(member.member_position),
                    "is_captain": bool(member.is_captain),
                    "name": member.name_snapshot,
                    "phone": member.phone_snapshot,
                })
        else:
            meals_lookup = set()
            squad_members_by_booking = defaultdict(list)
        
        managed_by_booking={}
        from app.services.flex_bookings import flex_windows
        flex_by_booking = flex_windows([row.book_id for row in result])
        from app.services.session_extensions import ready as extensions_ready, RuntimeSession, snapshot as extension_snapshot
        if extensions_ready():
            # Keep a recently ended kiosk run attached: its clock stopped at the PC,
            # so check out must not price "extra time" from the scheduled end.
            from sqlalchemy import or_ as _or
            for runtime in RuntimeSession.query.filter_by(vendor_id=vendor_id,source_kind='booking').filter(
                    _or(RuntimeSession.ended_at.is_(None),
                        RuntimeSession.ended_at >= datetime.utcnow() - timedelta(hours=12))
                    ).order_by(RuntimeSession.started_at.asc()).all():
                for bid in runtime.booking_ids:
                    managed_by_booking.setdefault(int(bid),{})[str(runtime.console_id)]=extension_snapshot(runtime)

        for row in result:
            has_meals = row.book_id in meals_lookup
            is_console_occupied = bool(row.console_id is not None and row.console_is_available is False)

            lifecycle_status = _normalize_lifecycle(
                row.book_status,
                row.date,
                row.start_time,
                row.end_time,
            )
            # Occupied current sessions must remain live even if scheduled end passed (extra-time play).
            if str(row.book_status or "").strip().lower() == "current" and is_console_occupied:
                lifecycle_status = "current"
            session_identifier = _build_session_identifier(row.book_id, row.date, row.start_time, row.end_time)
            lifecycle_step = LIFECYCLE_ORDER.get(lifecycle_status, 1)
            booking_record_status = str(getattr(row, "canonical_booking_status", "") or "").strip().lower()
            outcome_key, outcome_label, outcome_reason = _derive_booking_outcome(
                lifecycle_status=lifecycle_status,
                booking_record_status=booking_record_status,
            )
            squad_details = row.squad_details if isinstance(row.squad_details, dict) else {}
            squad_members = squad_members_by_booking.get(int(row.book_id), [])
            squad_enabled = bool(squad_details.get("enabled")) or len(squad_members) > 1
            squad_player_count = int(
                squad_details.get("player_count")
                or squad_details.get("playerCount")
                or (len(squad_members) if squad_members else 1)
            )
            assigned_ids = squad_details.get("assigned_console_ids") if isinstance(squad_details.get("assigned_console_ids"), list) else []
            assigned_label_list = []
            for assigned_id in assigned_ids:
                try:
                    parsed_id = int(assigned_id)
                except (TypeError, ValueError):
                    continue
                if parsed_id in assigned_console_labels:
                    assigned_label_list.append(assigned_console_labels[parsed_id])
                else:
                    assigned_label_list.append(f"Console-{parsed_id}")
            if assigned_label_list:
                squad_details = dict(squad_details)
                squad_details["assigned_console_labels"] = assigned_label_list
            squad_member_names = [m.get("name") for m in squad_members if m.get("name")]

            statuses = payment_states.get(row.book_id, set())
            settlement = ("pending" if statuses & {"pending", "unpaid", "due"} else
                          "completed" if statuses and statuses <= {"completed", "settled", "paid", "done"} else None)
            booking_data = {
                "settlement_status": settlement,
                "slotId": row.slot_id,
                "bookingId": row.book_id,
                "access_code": row.gamer_access_code if booking_record_status not in terminal_booking_statuses else None,
                "username": row.username,
                "userId":row.user_id,
                "customer_email": row.customer_email,
                "customer_phone": row.customer_phone,
                "game": row.game_name,
                "consoleType": row.console_name or f"Console-{row.console_id}",
                "consoleId": row.console_id,
                "consoleName": row.console_name,
                "consoleBrand": row.console_brand,
                "consoleNumber": row.console_number,
                "consoleCategory": row.console_type,
                "time": f"{row.start_time.strftime('%I:%M %p')} - {row.end_time.strftime('%I:%M %p')}",
                "status": "Confirmed" if row.status != 'pending_verified' else "Pending",
                "game_id":row.game_id,
                "date":row.date,
                "slot_price": row.single_slot_price,
                "hasMeals": has_meals,
                "lifecycleStatus": lifecycle_status,
                "lifecycleStep": lifecycle_step,
                "sessionIdentifier": session_identifier,
                "bookingRecordStatus": booking_record_status,
                "sessionOutcome": outcome_key,
                "sessionOutcomeLabel": outcome_label,
                "sessionOutcomeReason": outcome_reason,
                "squadEnabled": squad_enabled,
                "squadPlayerCount": max(1, squad_player_count),
                "squadMembers": squad_members,
                "squadMemberNames": squad_member_names,
                "squadDetails": squad_details,
            }
            
            slot_data = {
                "slotId": row.slot_id,
                "bookId" : row.book_id,
                "startTime": row.start_time.strftime('%I:%M %p'),
                "endTime": row.end_time.strftime('%I:%M %p'),
                "status": "Booked" if row.status != 'pending_verified' else "Available",
                "consoleType": row.console_name or (f"HASH{row.console_id}" if row.console_id is not None else "Console"),
                "consoleId": row.console_id,
                "consoleName": row.console_name,
                "consoleBrand": row.console_brand,
                "consoleNumber": str(row.console_number or row.console_id),
                "consoleCode": row.console_number,
                "consoleCategory": row.console_type,
                "username": row.username,
                "userId":row.user_id,
                "customer_email": row.customer_email,
                "customer_phone": row.customer_phone,
                "game_id":row.game_id,
                "date":row.date,
                "slot_price": row.single_slot_price,
                "hasMeals": has_meals,
                "lifecycleStatus": lifecycle_status,
                "lifecycleStep": lifecycle_step,
                "sessionIdentifier": session_identifier,
                "bookingRecordStatus": booking_record_status,
                "sessionOutcome": outcome_key,
                "sessionOutcomeLabel": outcome_label,
                "sessionOutcomeReason": outcome_reason,
                "squadEnabled": squad_enabled,
                "squadPlayerCount": max(1, squad_player_count),
                "squadMembers": squad_members,
                "squadMemberNames": squad_member_names,
                "squadDetails": squad_details,
            }

            flex_window = flex_by_booking.get(int(row.book_id))
            if flex_window:
                # Additive keys only; times above already come from the flex window on the dashboard row.
                booking_data.update(flex_window)
                slot_data.update(flex_window)
            runtime_by_console=managed_by_booking.get(int(row.book_id),{})
            managed=runtime_by_console.get(str(row.console_id))
            slot_data['runtimeByConsole']=runtime_by_console
            if managed:
                slot_data['runtime']=managed
                finish=datetime.fromisoformat(managed['reserved_until'].replace('Z','+00:00')).astimezone(ZoneInfo('Asia/Kolkata'))
                slot_data['endTime']=finish.strftime('%I:%M %p')

            is_terminal = booking_record_status in terminal_booking_statuses

            if is_terminal and booking_record_status == "completed" and int(row.book_id) in awaiting_payment_set:
                # Session is over and the PC is free; only the bill is left.
                slot_data["awaitingPayment"] = True
                owed = unpaid_runtimes.get(int(row.book_id))
                if owed:
                    # The bill opens on the PC run that is still unpaid. A squad's
                    # other unpaid PCs follow once this one is collected.
                    slot_data["runtime"] = extension_snapshot(owed[0])
                current_slots.append(slot_data)
                if history_from_date <= row.date <= history_to_date:
                    history_bookings.append(booking_data)
            elif is_terminal:
                history_bookings.append(booking_data)
            elif lifecycle_status == "upcoming":
                upcoming_bookings.append(booking_data)
            elif lifecycle_status == "current":
                current_slots.append(slot_data)
            else:
                history_bookings.append(booking_data)

        # Vendor-scoped booking stats in one aggregate query.
        booking_summary = (
            db.session.query(
                func.count(Booking.id).label("total_bookings"),
                func.coalesce(func.sum(case((Booking.status == 'completed', 1), else_=0)), 0).label("completed_bookings"),
                func.coalesce(func.sum(case((Booking.status == 'cancelled', 1), else_=0)), 0).label("cancelled_bookings"),
                func.coalesce(func.sum(case((Booking.status == 'rescheduled', 1), else_=0)), 0).label("rescheduled_bookings"),
            )
            .join(AvailableGame, Booking.game_id == AvailableGame.id)
            .filter(AvailableGame.vendor_id == vendor_id)
            .one()
        )

        total_bookings = int(booking_summary.total_bookings or 0)
        completed_bookings = int(booking_summary.completed_bookings or 0)
        cancelled_bookings = int(booking_summary.cancelled_bookings or 0)
        rescheduled_bookings = int(booking_summary.rescheduled_bookings or 0)

        # Average duration from vendor slots (instead of a fixed synthetic value).
        avg_slot_minutes = (
            db.session.query(
                func.avg(
                    case(
                        (Slot.end_time > Slot.start_time, func.extract('epoch', Slot.end_time) - func.extract('epoch', Slot.start_time)),
                        else_=(func.extract('epoch', Slot.end_time) + 86400 - func.extract('epoch', Slot.start_time))
                    )
                )
            )
            .join(AvailableGame, Slot.gaming_type_id == AvailableGame.id)
            .filter(AvailableGame.vendor_id == vendor_id)
            .scalar()
        )
        average_booking_duration = f"{round((float(avg_slot_minutes or 1800) / 60.0))} min"

        # Peak booking hours from this vendor only.
        peak_hours = (
            db.session.query(func.to_char(Transaction.booking_time, 'HH24'), func.count(Transaction.id))
            .filter(Transaction.vendor_id == vendor_id)
            .group_by(func.to_char(Transaction.booking_time, 'HH24'))
            .order_by(func.count(Transaction.id).desc())
            .limit(3)
            .all()
        )
        peak_booking_hours = [f"{int(hour)}:00 - {int(hour)+1}:00" for hour, _ in peak_hours]

        payload = {
            "vendorId":vendor_id,
            "stats": {
                "todayEarnings": today_earnings,
                "todayEarningsChange": -12,  # Placeholder value
                "todayBookings": today_bookings,
                "todayBookingsChange": 8,  # Placeholder value
                "pendingAmount": pending_amount,
                "clearedAmount": cleared_amount,
                "todayAppFees": today_app_fees,
                "pendingAppFees": pending_app_fees,
                "netEarnings": net_earnings,
                "netPendingAmount": net_pending_amount,
                "netClearedAmount": net_cleared_amount
            },
            "bookingStats": {
                "totalBookings": total_bookings,
                "completedBookings": completed_bookings,
                "cancelledBookings": cancelled_bookings,
                "rescheduledBookings": rescheduled_bookings,
                "averageBookingDuration": average_booking_duration,
                "peakBookingHours": peak_booking_hours
            },
            "upcomingBookings": upcoming_bookings,
            "currentSlots": current_slots,
            "historyBookings": history_bookings,
        }

        with _landing_page_cache_lock:
            _landing_page_cache[cache_key] = {
                "payload": payload,
                "expires_at": time.time() + LANDING_PAGE_CACHE_TTL_SEC,
            }

        response = jsonify(payload)
        response.headers["X-Cache"] = "MISS"
        response.headers["X-Response-Time-ms"] = f"{(time.perf_counter() - started_at) * 1000:.2f}"
        return response, 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500

def to_24h(s: str) -> str:
    if not s:
        return ""
    try:
        return datetime.strptime(s, "%I:%M %p").strftime("%H:%M")
    except Exception:
        return s  # assume already "HH:MM"

def coerce_duration(value):
    """Force duration to a single int or None."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        if not value:
            return None
        return int(value[0])
    return int(value)

@dashboard_service.route('/vendor/<int:vendor_id>/dashboard', methods=['GET'])
def get_vendor_dashboard(vendor_id):
    # 1) Load vendor and related objects
    vendor = (
        db.session.query(Vendor)
        .options(
            joinedload(Vendor.physical_address),
            joinedload(Vendor.contact_info),
            joinedload(Vendor.business_registration),
            joinedload(Vendor.timing),            # not used for hours
            joinedload(Vendor.opening_days),
            joinedload(Vendor.images),
            joinedload(Vendor.documents),
            joinedload(Vendor.available_games)
        )
        .filter_by(id=vendor_id)
        .first()
    )
    vendor = db.session.query(Vendor).options(
        joinedload(Vendor.physical_address),
        joinedload(Vendor.contact_info),
        joinedload(Vendor.business_registration),
        joinedload(Vendor.timing),
        joinedload(Vendor.opening_days),
        joinedload(Vendor.images),
        joinedload(Vendor.documents),
        joinedload(Vendor.profile_image)
    ).filter_by(id=vendor_id).first()

    if not vendor:
        return jsonify({"error": "Vendor not found"}), 404
    
    profile_image_url = vendor.profile_image.image_url if vendor.profile_image else None

    # 2) Load per-day vendor config (preferred if present)
    config_rows = db.session.execute(
        text("""
            SELECT day, opening_time, closing_time, slot_duration
            FROM vendor_day_slot_config
            WHERE vendor_id = :vendor_id
        """),
        {"vendor_id": vendor_id}
    ).fetchall()

    config_map = {}
    for r in (config_rows or []):
        dkey = (r.day or "").strip().lower()
        config_map[dkey[:3]] = {
            "open": to_24h(r.opening_time),
            "close": to_24h(r.closing_time),
            "duration": coerce_duration(r.slot_duration)
        }

    # 3) Fallback inference from Slot table (used only where config is missing)
    all_slots = (
        db.session.query(Slot)
        .join(AvailableGame, AvailableGame.id == Slot.gaming_type_id)
        .filter(AvailableGame.vendor_id == vendor_id)
        .all()
    )

    def infer_hours_and_duration(slots):
        if not slots:
            return None, None, None

        starts, ends, durations_min = [], [], []

        for s in slots:
            if not (s.start_time and s.end_time):
                continue
            starts.append(s.start_time)
            ends.append(s.end_time)

            dt_start = datetime.combine(date.today(), s.start_time)
            dt_end = datetime.combine(date.today(), s.end_time)
            if dt_end <= dt_start:
                dt_end += timedelta(days=1)
            dur_min = int((dt_end - dt_start).total_seconds() // 60)
            if dur_min > 0:
                durations_min.append(dur_min)

        if not starts or not ends:
            return None, None, None

        opening_24 = min(starts).strftime("%H:%M")
        closing_24 = max(ends).strftime("%H:%M")

        duration_value = None
        if durations_min:
            cnt = Counter(durations_min)
            duration_value = cnt.most_common(1)[0][0]  # mode as a single int

        return opening_24, closing_24, duration_value

    fallback_open, fallback_close, fallback_duration = infer_hours_and_duration(all_slots)

    # 4) Build operatingHours in a consistent weekday order or using vendor.opening_days
    opening_days_list = WEEKDAY_ORDER
    opening_day_enabled_map = {}
    for od in (vendor.opening_days or []):
        raw = (od.day or "").strip().lower()
        key = raw if raw in WEEKDAY_ORDER else raw[:3]
        if key:
            opening_day_enabled_map[key] = bool(od.is_open)

    operating_hours = []
    for day_key in opening_days_list:
        dkey = (day_key or "").strip().lower()
        if dkey not in WEEKDAY_ORDER:
            dkey = dkey[:3] if dkey else ""

        cfg = config_map.get(dkey)
        if cfg:
            open_str = cfg["open"] or ""
            close_str = cfg["close"] or ""
            duration_int = coerce_duration(cfg["duration"])
        else:
            open_str = fallback_open or ""
            close_str = fallback_close or ""
            duration_int = coerce_duration(fallback_duration)

        operating_hours.append({
            "day": dkey,
            "open": open_str,
            "close": close_str,
            "slotDurationMinutes": duration_int,  # always int or None
            "isEnabled": opening_day_enabled_map.get(dkey, not bool(vendor.opening_days)),
            "is24Hours": bool(open_str and close_str and open_str == close_str),
        })

    # 5) Images
    avatar = ""
    if vendor.images:
       first_img = vendor.images[0]
       avatar = getattr(first_img, "path", None) or getattr(first_img, "url", "") or ""


    gallery_images = []
    if vendor.images:
       for img in vendor.images:
           image_url = getattr(img, "path", None) or getattr(img, "url", "") or ""
           gallery_images.append({
               "id": img.id,
               "url": image_url,
               "public_id": img.public_id,
               "uploaded_at": img.uploaded_at.isoformat() if img.uploaded_at else None
        })

    # 6) Construct response
    existing_docs_by_type = {}
    for doc in (vendor.documents or []):
        doc_type = str(doc.document_type or "").strip().lower()
        if doc_type and doc_type not in existing_docs_by_type:
            existing_docs_by_type[doc_type] = doc

    normalized_docs = []
    for doc_type in REQUIRED_VENDOR_DOCUMENT_TYPES:
        doc = existing_docs_by_type.get(doc_type)
        if doc:
            # Backward/forward compatible URL + public id resolution:
            # - hfg-onboard usually stores document URLs in `file_path`
            # - some services may expose `document_url`/`public_id`
            doc_url = (
                getattr(doc, "document_url", None)
                or getattr(doc, "file_path", None)
                or getattr(doc, "url", None)
            )
            doc_public_id = getattr(doc, "public_id", None)
            normalized_docs.append({
                "id": doc.id,
                "name": doc_type.replace("_", " ").title(),
                "document_type": doc_type,
                "status": (doc.status or "unverified"),
                "expiry": None,
                "uploadedAt": doc.uploaded_at.isoformat() if doc.uploaded_at else None,
                "documentUrl": doc_url,
                "publicId": doc_public_id,
                "previewKind": _document_preview_kind(doc_url),
            })
        else:
            normalized_docs.append({
                "id": None,
                "name": doc_type.replace("_", " ").title(),
                "document_type": doc_type,
                "status": "missing",
                "expiry": None,
                "uploadedAt": None,
                "documentUrl": None,
                "publicId": None,
            })

    document_alerts = []
    for doc in normalized_docs:
        doc_status = str(doc.get("status") or "").lower()
        if doc_status == "rejected":
            document_alerts.append({
                "type": "rejected",
                "title": "Document Rejected",
                "message": f"{doc['name']} was rejected by Hash verification team. Please upload again.",
            })
        elif doc_status == "verified":
            document_alerts.append({
                "type": "verified",
                "title": "Document Verified",
                "message": f"{doc['name']} was verified by Hash verification team.",
            })

    low_stock_alerts = []
    try:
        low_stock_result, _ = ExtraServiceService.get_low_stock_alerts(vendor_id)
        if low_stock_result.get("success"):
            low_stock_alerts = low_stock_result.get("alerts", [])
    except Exception:
        low_stock_alerts = []

    payload = {
        "navigation": [
            {"icon": "User", "label": "Profile"},
            {"icon": "Building2", "label": "Business Details"},
            {"icon": "Wallet", "label": "Billing"},
            {"icon": "FileCheck", "label": "Verified Documents"},
        ],
        "cafeProfile": {
            "name": vendor.public_name,
            "displayName": vendor.display_name or "",
            "avatar": avatar,
            "membershipStatus": "Premium Member",
            "avatar": vendor.images[0].path if vendor.images else "",
            "profileImage": profile_image_url,  
            "membershipStatus": "Premium Member",  # hardcoded; change if needed
             "website": vendor.website.url if vendor.website else "",
            "email": vendor.contact_info.email if vendor.contact_info else "",
        },
        "cafeGallery": {
            "images": gallery_images  # Now returns objects instead of just URLs
        },
        "businessDetails": {
            "businessName": vendor.cafe_name,
            "displayName": vendor.display_name or "",
            "businessType": "Gaming Cafe",
            "phone": vendor.contact_info.phone if vendor.contact_info else "",
            "website": vendor.website.url if vendor.website else "",
            "address": vendor.physical_address.addressLine1 if vendor.physical_address else "",
            "latitude": vendor.physical_address.latitude if vendor.physical_address else None,
            "longitude": vendor.physical_address.longitude if vendor.physical_address else None
        },
        "operatingHours": operating_hours,
        "billingDetails": {
            "plan": "Premium Plan",
            "price": "$49/month, billed annually",
            "status": "Active",
            "metrics": {
                "monthlyViews": "150k",
                "ordersPerMonth": "2.5k",
                "uptime": "99.9%"
            },
            "paymentMethod": "•••• •••• •••• 4242"
        },
        "verifiedDocuments": normalized_docs,
        "documentAlerts": document_alerts,
        "lowStockAlerts": low_stock_alerts,
    }

    response = jsonify(payload)
    response.headers["Cache-Control"] = "private, no-store, max-age=0"
    return response, 200


def _document_preview_kind(url):
    """pdf | image | file: which viewer the dashboard preview panel should use."""
    path = (url or "").split("?", 1)[0].lower()
    ext = path.rsplit(".", 1)[-1] if "." in path.rsplit("/", 1)[-1] else ""
    if ext == "pdf":
        return "pdf"
    if ext in {"jpg", "jpeg", "png", "webp", "gif"} or ("/image/upload/" in path and not ext):
        return "image"
    return "file" if url else "none"


# Uploads go to Cloudinary through hfg-onboard, which can take a while on a cold start.
DOCUMENT_PROXY_TIMEOUT = 60


def _owner_auth_headers():
    """Pass the owner's login through: hfg-onboard checks it is this cafe's owner."""
    auth = request.headers.get("Authorization", "")
    return {"Authorization": auth} if auth.startswith("Bearer ") else {}


@dashboard_service.route('/vendor/<int:vendor_id>/documents/<int:document_id>/file', methods=['GET'])
def vendor_document_file(vendor_id, document_id):
    """Proxy the owner's uploaded file for the dashboard preview panel."""
    onboard_base = os.getenv("VENDOR_ONBOARD_URL", "https://hfg-onboard.onrender.com").rstrip("/")
    target_url = f"{onboard_base}/api/vendor/{int(vendor_id)}/documents/{int(document_id)}/file"
    params = {"download": "1"} if request.args.get("download") == "1" else None
    try:
        upstream = requests.get(target_url, headers=_owner_auth_headers(), params=params, timeout=DOCUMENT_PROXY_TIMEOUT)
    except requests.RequestException:
        current_app.logger.exception("vendor_document_file failed vendor_id=%s document_id=%s", vendor_id, document_id)
        return jsonify({"success": False, "message": "Could not reach the document service. Try again."}), 502
    if upstream.status_code != 200:
        try:
            payload = upstream.json()
        except Exception:
            payload = {"success": False, "message": "Could not open the document."}
        return jsonify(payload), upstream.status_code
    response = Response(upstream.content, mimetype=upstream.headers.get("Content-Type", "application/octet-stream"))
    for header in ("Content-Disposition", "Content-Length"):
        if upstream.headers.get(header):
            response.headers[header] = upstream.headers[header]
    response.headers["Cache-Control"] = "private, no-store, max-age=0"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@dashboard_service.route('/vendor/<int:vendor_id>/documents/<int:document_id>', methods=['PUT'])
def update_vendor_document(vendor_id, document_id):
    """
    Proxy document replacement to onboard service so dashboard frontend can use one API origin.
    """
    try:
        file_obj = request.files.get("document")
        if not file_obj or not file_obj.filename:
            return jsonify({"success": False, "message": "document file is required"}), 400

        onboard_base = os.getenv("VENDOR_ONBOARD_URL", "https://hfg-onboard.onrender.com").rstrip("/")
        target_url = f"{onboard_base}/api/vendor/{int(vendor_id)}/documents/{int(document_id)}"

        response = requests.put(
            target_url,
            files={
                "document": (
                    file_obj.filename,
                    file_obj.stream,
                    file_obj.mimetype or "application/octet-stream",
                )
            },
            headers=_owner_auth_headers(),
            timeout=DOCUMENT_PROXY_TIMEOUT,
        )
        try:
            payload = response.json()
        except Exception:
            payload = {"success": False, "message": response.text}

        return jsonify(payload), response.status_code
    except Exception as exc:
        current_app.logger.exception(
            "update_vendor_document failed vendor_id=%s document_id=%s err=%s",
            vendor_id,
            document_id,
            exc,
        )
        return jsonify({"success": False, "message": "Failed to update document"}), 500


@dashboard_service.route('/vendor/<int:vendor_id>/documents', methods=['POST'])
def upload_vendor_document_by_type(vendor_id):
    """
    Proxy missing-document upload to onboard service (by document_type).
    """
    try:
        file_obj = request.files.get("document")
        document_type = str(request.form.get("document_type") or "").strip().lower()

        if not file_obj or not file_obj.filename:
            return jsonify({"success": False, "message": "document file is required"}), 400
        if not document_type:
            return jsonify({"success": False, "message": "document_type is required"}), 400

        onboard_base = os.getenv("VENDOR_ONBOARD_URL", "https://hfg-onboard.onrender.com").rstrip("/")
        target_url = f"{onboard_base}/api/vendor/{int(vendor_id)}/documents"

        response = requests.post(
            target_url,
            data={"document_type": document_type},
            files={
                "document": (
                    file_obj.filename,
                    file_obj.stream,
                    file_obj.mimetype or "application/octet-stream",
                )
            },
            headers=_owner_auth_headers(),
            timeout=DOCUMENT_PROXY_TIMEOUT,
        )
        try:
            payload = response.json()
        except Exception:
            payload = {"success": False, "message": response.text}

        return jsonify(payload), response.status_code
    except Exception as exc:
        current_app.logger.exception(
            "upload_vendor_document_by_type failed vendor_id=%s err=%s",
            vendor_id,
            exc,
        )
        return jsonify({"success": False, "message": "Failed to upload document"}), 500

@dashboard_service.route('/vendor/<int:vendor_id>/knowYourGamer', methods=['GET'])
def get_your_gamers(vendor_id):
    try:
        transactions = Transaction.query.filter_by(vendor_id=vendor_id).all()
        saved = saved_gamers(db.session, vendor_id)
        if not transactions and not saved:
            return jsonify([])

        # Prepare sets for bulk fetch
        friends = friend_visits(db.session, vendor_id)
        user_ids = list({t.user_id for t in transactions} | {f["user_id"] for f in friends} | set(saved))
        booking_ids = list({t.booking_id for t in transactions})
        trans_ids = list({t.id for t in transactions})
        promo_table = f"VENDOR_{vendor_id}_PROMO_DETAIL"

        # Bulk fetch users and bookings
        users = {u.id: u for u in User.query.filter(User.id.in_(user_ids)).all()}
        bookings = {b.id: b for b in Booking.query.filter(Booking.id.in_(booking_ids)).all()}

        # Bulk fetch promo data
        promo_results = db.session.execute(text(f"""
            SELECT transaction_id, discount_applied
            FROM {promo_table}
            WHERE transaction_id = ANY(:ids)
        """), {"ids": trans_ids}).fetchall() if trans_ids else []

        promo_dict = {row.transaction_id: row.discount_applied for row in promo_results}

        # Start building user summary
        user_summary = {}

        def _summary_for(user_obj, visited_on):
            return user_summary.setdefault(user_obj.id, {
                "id": user_obj.id,
                "name": user_obj.name,
                "contact": user_obj.contact_info.phone if user_obj.contact_info else "N/A",
                "totalSlots": 0,
                "paidSlots": 0,
                "totalAmount": 0.0,
                "promoCodesUsed": 0,
                "discountAvailed": 0.0,
                "lastVisit": visited_on,
                "membershipTier": "Silver",
                "notes": "N/A"
            })

        # A session and the bookings that extended it are one visit.
        _, same_visit = play_visits(vendor_id, bookings)
        counted = set()
        for trans in transactions:
            user_id = trans.user_id
            booking_id = trans.booking_id
            amount = trans.amount or 0.0
            booked_date = trans.booked_date

            user_obj = users.get(user_id)
            booking = bookings.get(booking_id)

            imported_session = trans.source_channel == "excel_import" and trans.booking_type == "historical_session"
            if not user_obj or (not booking and not imported_session):
                continue

            summary = _summary_for(user_obj, booked_date)
            # Food, extra time and discounts are charges on the same booking, not more sessions.
            visit = (user_id, same_visit.get(booking_id, booking_id) or f"sale-{trans.id}")
            if visit not in counted:
                counted.add(visit)
                summary["paidSlots"] += 1
                summary["totalSlots"] += 1
            summary["totalAmount"] += amount
            summary["lastVisit"] = max(summary["lastVisit"], booked_date)

            discount = promo_dict.get(trans.id)
            if discount:
                summary["promoCodesUsed"] += 1
                summary["discountAvailed"] += float(discount)

        # Friends on someone else's booking: they played, the main gamer's bill has the money.
        for friend in friends:
            user_obj = users.get(friend["user_id"])
            if user_obj and friend["booking_id"] in bookings:
                summary = _summary_for(user_obj, friend["visited_on"])
                visit = (friend["user_id"], same_visit.get(friend["booking_id"], friend["booking_id"]))
                if visit not in counted:
                    counted.add(visit)
                    summary["totalSlots"] += 1
                summary["lastVisit"] = max(summary["lastVisit"], friend["visited_on"])

        # Saved at the Front Desk and not played yet: no visits, no money.
        for user_id, details in saved.items():
            if user_id in users and user_id not in user_summary:
                summary = _summary_for(users[user_id], None)
                summary["contact"] = details["phone"] or summary["contact"]
                summary["addedOn"] = details["added_on"].isoformat() if details["added_on"] else None

        # Final formatting
        result = []
        for user in user_summary.values():
            total_amount = user["totalAmount"]
            total_slots = user["totalSlots"]
            discount = user["discountAvailed"]
            net = total_amount - discount

            paid_slots = user.pop("paidSlots")
            user["averagePerSlot"] = round(total_amount / paid_slots) if paid_slots else 0
            user["netRevenue"] = round(net)
            user["totalAmount"] = round(total_amount, 2)

            if total_slots > 10:
                user["membershipTier"] = "Platinum"
            elif total_slots > 5:
                user["membershipTier"] = "Gold"

            result.append(user)

        return jsonify(result), 200

    except Exception as e:
        current_app.logger.error(f"Error generating Know Your Gamer: {e}")
        return jsonify({"message": "Internal server error", "error": str(e)}), 500

@dashboard_service.route('/vendor/<int:vendor_id>/knowYourGamer/<int:user_id>', methods=['GET'])
def get_gamer_profile(vendor_id, user_id):
    """One gamer's profile and full booking/play history at this cafe."""
    try:
        user_obj = User.query.get(user_id)
        if not user_obj:
            return jsonify({"message": "Gamer not found"}), 404

        transactions = (
            Transaction.query
            .filter(Transaction.vendor_id == vendor_id, Transaction.user_id == user_id)
            .order_by(Transaction.booked_date.desc(), Transaction.booking_time.desc(), Transaction.id.desc())
            .all()
        )
        friend_rows = friend_visits(db.session, vendor_id, user_id)
        saved = saved_gamers(db.session, vendor_id, user_id).get(user_id)
        if not transactions and not friend_rows and not saved:
            return jsonify({"message": "This gamer has no history at this cafe"}), 404

        booking_ids = list({t.booking_id for t in transactions if t.booking_id} | {f["booking_id"] for f in friend_rows})
        players = players_by_booking(db.session, booking_ids)
        bookings = {b.id: b for b in Booking.query.filter(Booking.id.in_(booking_ids)).all()} if booking_ids else {}
        slot_ids = {b.slot_id for b in bookings.values() if b.slot_id}
        slots = {s.id: s for s in Slot.query.filter(Slot.id.in_(slot_ids)).all()} if slot_ids else {}
        game_ids = {b.game_id for b in bookings.values() if b.game_id}
        games = {g.id: g for g in AvailableGame.query.filter(AvailableGame.id.in_(game_ids)).all()} if game_ids else {}

        promo_dict = {}
        try:
            promo_rows = db.session.execute(text(f"""
                SELECT transaction_id, discount_applied
                FROM VENDOR_{vendor_id}_PROMO_DETAIL
                WHERE transaction_id = ANY(:ids)
            """), {"ids": [t.id for t in transactions]}).fetchall()
            promo_dict = {row.transaction_id: float(row.discount_applied or 0) for row in promo_rows}
        except Exception:
            db.session.rollback()

        def _fmt_time(value):
            return value.strftime("%H:%M") if value else None

        def _played_with(booking_id):
            return [p["name"] for p in players.get(booking_id, []) if p["user_id"] != user_id]

        def _slot_minutes(slot):
            if not (slot and slot.start_time and slot.end_time):
                return None
            start_dt = datetime.combine(date.today(), slot.start_time)
            end_dt = datetime.combine(date.today(), slot.end_time)
            if end_dt <= start_dt:
                end_dt += timedelta(days=1)
            return round((end_dt - start_dt).total_seconds() / 60)

        # One line per visit: food, extra time and discounts are charges on it, and so is a booking
        # that extended it. They are not more sessions.
        times, same_visit = play_visits(vendor_id, bookings)
        history = []
        total_amount = total_discount = total_minutes = 0.0
        sessions = paid_sessions = 0
        visit_days = set()
        game_counts = {}

        def _played(booking_ids, day):
            """What a history line says about the play itself, from its bookings in the order played."""
            own = [bookings[b] for b in booking_ids if b in bookings]
            own_slots = [slots[b.slot_id] for b in own if b.slot_id in slots]
            game = next((games[b.game_id] for b in own if b.game_id in games), None)
            spans = [times[b.id] for b in own if b.id in times]
            check_in = min(start for start, _ in spans) if spans else None
            check_out = max(end for _, end in spans) if spans and all(end for _, end in spans) else None
            statuses = [b.status for b in own]
            return {
                "booking_id": booking_ids[0] if booking_ids else None,
                "booking_ids": booking_ids,
                "date": day.isoformat() if day else None,
                "start_time": _fmt_time(own_slots[0].start_time) if own_slots else None,
                "end_time": _fmt_time(own_slots[-1].end_time) if own_slots else None,
                "duration_minutes": sum(_slot_minutes(s) or 0 for s in own_slots) or None,
                "check_in": _fmt_time(check_in),
                "check_out": _fmt_time(check_out),
                "console_type": game.game_name if game else None,
                "status": "checked_in" if "checked_in" in statuses else statuses[0] if statuses else None,
                "played_with": list(dict.fromkeys(name for b in own for name in _played_with(b.id))),
            }

        def _count(entry, day):
            nonlocal sessions, total_minutes
            sessions += 1
            total_minutes += entry["duration_minutes"] or 0
            if entry["console_type"]:
                game_counts[entry["console_type"]] = game_counts.get(entry["console_type"], 0) + 1
            if day:
                visit_days.add(day)

        for charges in group_charges(transactions, same_visit):
            main = min(charges, key=lambda t: t.id)
            imported = main.source_channel == "excel_import"
            day = visit_day(bookings.get(main.booking_id), [t for t in charges if t.booking_id == main.booking_id])
            discount = sum(promo_dict.get(t.id, 0.0) for t in charges)
            entry = {
                "transaction_id": main.id, **_played(sorted({t.booking_id for t in charges if t.booking_id}), day),
                **bill(charges), "discount": round(discount, 2), "booking_type": main.booking_type,
                "source": main.source_channel, "joined_as_friend": False,
            }
            if main.booking_id not in bookings and imported:
                entry["status"] = "imported"
            total_amount += entry["amount"]
            total_discount += discount
            # A sale without a booking (food, a pass, credit paid back) is money, not play.
            if main.booking_id or imported:
                paid_sessions += 1
                _count(entry, day)
            elif day:
                visit_days.add(day)
            history.append(entry)

        own_visits = {same_visit.get(b, b) for h in history for b in h["booking_ids"]}
        friend_visits_by_first = {}
        for friend in friend_rows:
            if friend["booking_id"] in bookings:
                first = same_visit.get(friend["booking_id"], friend["booking_id"])
                friend_visits_by_first.setdefault(first, []).append(friend)
        for first, joined in friend_visits_by_first.items():
            if first in own_visits:
                continue  # They paid for part of this visit, so it is already listed as theirs.
            main = min(joined, key=lambda f: f["booking_id"])
            day = visit_day(bookings[main["booking_id"]], [], main["visited_on"])
            entry = {
                "transaction_id": None, **_played(sorted(f["booking_id"] for f in joined), day),
                "amount": 0, "meals_amount": 0, "extra_time_amount": 0, "discount": 0, "payment_mode": None,
                "booking_type": None, "source": None, "settlement_status": None, "staff_name": None,
                "joined_as_friend": True,
            }
            _count(entry, day)
            history.append(entry)
        # Newest play first; the same slot keeps the newest payment first.
        history.sort(key=lambda h: (h["date"] or "", h["start_time"] or ""), reverse=True)

        if sessions > 10:
            tier = "Platinum"
        elif sessions > 5:
            tier = "Gold"
        else:
            tier = "Silver"
        contact = user_obj.contact_info
        phone, email = (contact.phone, contact.email) if contact else (None, None)
        if not history and saved:
            # Not a customer yet: show only what the desk typed, not the rest of their Hash account.
            phone, email = saved["phone"], saved["email"]
        return jsonify({
            "id": user_obj.id,
            "name": user_obj.name,
            "game_username": user_obj.game_username,
            "avatar_path": user_obj.avatar_path,
            "phone": phone,
            "email": email,
            "added_on": saved["added_on"].isoformat() if saved and saved["added_on"] else None,
            "membershipTier": tier,
            "summary": {
                "sessions": sessions,
                "visits": len(visit_days),
                "total_amount": round(total_amount, 2),
                "total_discount": round(total_discount, 2),
                "net_revenue": round(total_amount - total_discount, 2),
                "average_per_session": round(total_amount / paid_sessions, 2) if paid_sessions else 0,
                "hours_played": round(total_minutes / 60, 1),
                "first_visit": min(visit_days).isoformat() if visit_days else None,
                "last_visit": max(visit_days).isoformat() if visit_days else None,
                "favourite_console": max(game_counts, key=game_counts.get) if game_counts else None,
            },
            "history": history,
        }), 200
    except Exception as e:
        current_app.logger.exception("get_gamer_profile failed vendor_id=%s user_id=%s", vendor_id, user_id)
        return jsonify({"message": "Internal server error"}), 500

@dashboard_service.route('/vendor/<int:vendor_id>/knowYourGamer/stats', methods=['GET'])
def get_your_gamers_stats(vendor_id):
    try:
        promo_table = f"VENDOR_{vendor_id}_PROMO_DETAIL"
        today = datetime.utcnow().date()
        current_start = today.replace(day=1)
        current_end_exclusive = today + timedelta(days=1)

        previous_start = (current_start - timedelta(days=1)).replace(day=1)
        days_elapsed = (today - current_start).days + 1
        previous_end_exclusive = min(previous_start + timedelta(days=days_elapsed), current_start)

        def _pct_change(current_value, previous_value):
            if previous_value == 0:
                return "+0.00%" if current_value == 0 else "+100.00%"
            pct = ((current_value - previous_value) / previous_value) * 100
            return f"+{pct:.2f}%" if pct >= 0 else f"{pct:.2f}%"

        def _avg_session_hours(period_start, period_end_exclusive):
            rows = (
                db.session.query(Slot.start_time, Slot.end_time)
                .join(Booking, Booking.slot_id == Slot.id)
                .join(AvailableGame, Slot.gaming_type_id == AvailableGame.id)
                .join(Transaction, Transaction.booking_id == Booking.id)
                .filter(
                    AvailableGame.vendor_id == vendor_id,
                    Transaction.booking_date >= period_start,
                    Transaction.booking_date < period_end_exclusive,
                )
                .all()
            )
            if not rows:
                return 0.0

            total_minutes = 0.0
            for row in rows:
                start_dt = datetime.combine(date.today(), row.start_time)
                end_dt = datetime.combine(date.today(), row.end_time)
                if end_dt <= start_dt:
                    end_dt += timedelta(days=1)
                total_minutes += (end_dt - start_dt).total_seconds() / 60.0

            return (total_minutes / len(rows)) / 60.0

        friends = friend_visits(db.session, vendor_id)
        saved = saved_gamers(db.session, vendor_id)

        def _count_gamers(start=None, end=None):
            """Payers, the friends who played with them and gamers saved at the desk, each once."""
            query = db.session.query(Transaction.user_id).filter(Transaction.vendor_id == vendor_id)
            if start:
                query = query.filter(Transaction.booking_date >= start, Transaction.booking_date < end)
            ids = {row[0] for row in query.distinct() if row[0]}
            ids |= {f["user_id"] for f in friends if not start or start <= f["booked_on"] < end}
            return len(ids | {uid for uid, s in saved.items() if not start or start <= s["added_on"] < end})

        total_gamers = _count_gamers()
        current_gamers = _count_gamers(current_start, current_end_exclusive)
        previous_gamers = _count_gamers(previous_start, previous_end_exclusive)

        average_revenue = (
            db.session.query(func.avg(Transaction.amount))
            .filter(
                Transaction.vendor_id == vendor_id,
                Transaction.booking_date >= current_start,
                Transaction.booking_date < current_end_exclusive,
            )
            .scalar()
            or 0
        )
        previous_average_revenue = (
            db.session.query(func.avg(Transaction.amount))
            .filter(
                Transaction.vendor_id == vendor_id,
                Transaction.booking_date >= previous_start,
                Transaction.booking_date < previous_end_exclusive,
            )
            .scalar()
            or 0
        )

        lifetime_premium_subq = (
            db.session.query(Transaction.user_id)
            .filter(Transaction.vendor_id == vendor_id)
            .group_by(Transaction.user_id)
            .having(func.sum(Transaction.amount) >= 1000)
            .subquery()
        )
        premium_members = db.session.query(func.count()).select_from(lifetime_premium_subq).scalar() or 0

        current_premium_subq = (
            db.session.query(Transaction.user_id)
            .filter(
                Transaction.vendor_id == vendor_id,
                Transaction.booking_date >= current_start,
                Transaction.booking_date < current_end_exclusive,
            )
            .group_by(Transaction.user_id)
            .having(func.sum(Transaction.amount) >= 1000)
            .subquery()
        )
        current_premium = db.session.query(func.count()).select_from(current_premium_subq).scalar() or 0

        previous_premium_subq = (
            db.session.query(Transaction.user_id)
            .filter(
                Transaction.vendor_id == vendor_id,
                Transaction.booking_date >= previous_start,
                Transaction.booking_date < previous_end_exclusive,
            )
            .group_by(Transaction.user_id)
            .having(func.sum(Transaction.amount) >= 1000)
            .subquery()
        )
        previous_premium = db.session.query(func.count()).select_from(previous_premium_subq).scalar() or 0

        avg_session_time = _avg_session_hours(current_start, current_end_exclusive)
        previous_avg_session_time = _avg_session_hours(previous_start, previous_end_exclusive)

        revenue_growth = _pct_change(float(average_revenue), float(previous_average_revenue))
        total_gamers_growth = _pct_change(float(current_gamers), float(previous_gamers))
        premium_members_growth = _pct_change(float(current_premium), float(previous_premium))
        session_growth = _pct_change(float(avg_session_time), float(previous_avg_session_time))

        try:
            promo_discount = db.session.execute(
                text(f"SELECT COALESCE(SUM(discount_applied), 0) FROM {promo_table}")
            ).scalar() or 0
        except Exception:
            promo_discount = 0

        available_slots = (
            db.session.query(func.sum(Slot.available_slot))
            .join(AvailableGame, Slot.gaming_type_id == AvailableGame.id)
            .filter(AvailableGame.vendor_id == vendor_id, Slot.is_available.is_(True))
            .scalar()
            or 0
        )

        return jsonify({
            "totalGamers": total_gamers,
            "averageRevenue": round(float(average_revenue), 2),
            "premiumMembers": premium_members,
            "avgSessionTime": f"{avg_session_time:.1f} hrs" if avg_session_time > 0 else "N/A",
            "revenueGrowth": revenue_growth,
            "totalGamersGrowth": total_gamers_growth,
            "premiumMembersGrowth": premium_members_growth,
            "membersGrowth": premium_members_growth,
            "sessionGrowth": session_growth,
            "promoDiscountApplied": promo_discount,
            "availableSlots": int(available_slots),
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500

@dashboard_service.route('/vendor/master', methods=['GET'])
def get_master_stats():
    from flask_jwt_extended import get_jwt, verify_jwt_in_request
    from app.services.rbac_service import claim_vendor_id, claims_permissions

    try:
        verify_jwt_in_request()
        claims = get_jwt() or {}
    except Exception:
        return jsonify({"error": "Authorization required"}), 401

    email = request.args.get("email_id", type=str)

    if not email:
        return jsonify({"error": "Missing email_id parameter"}), 400

    # Get VendorAccount by email
    vendor_account = VendorAccount.query.filter_by(email=email).first()

    if not vendor_account:
        return jsonify({"error": "No vendor account found for this email"}), 404

    # Get all vendor IDs under this VendorAccount
    vendor_ids = [vendor.id for vendor in vendor_account.vendors]

    if not vendor_ids:
        return jsonify({"error": "No vendors linked to this account"}), 404

    # Totals of every cafe on the account: only its owner, signed in at one of those cafes.
    claim_vid = claim_vendor_id(claims)
    if claim_vid not in vendor_ids or "account.manage" not in claims_permissions(claims, claim_vid):
        return jsonify({"error": "Forbidden"}), 403

    def get_date_range(period):
        today = datetime.utcnow().date()
        if period == "Weekly":
            return today - timedelta(days=7), today
        elif period == "Monthly":
            return today.replace(day=1), today
        elif period == "Yearly":
            return today.replace(month=1, day=1), today

    analytics = {}

    for period in ["Yearly", "Monthly", "Weekly"]:
        start_date, end_date = get_date_range(period)

        # Revenue & Bookings
        revenue_query = (
            db.session.query(
                Vendor.cafe_name.label("cafe"),
                func.sum(Transaction.amount).label("revenue"),
                func.count(Transaction.id).label("bookings")
            )
            .join(Vendor, Vendor.id == Transaction.vendor_id)
            .filter(Transaction.vendor_id.in_(vendor_ids))
            .filter(Transaction.booking_date.between(start_date, end_date))
            .group_by(Vendor.cafe_name)
            .all()
        )

        revenue_by_cafe = []
        bookings_by_cafe = []
        master_revenue = 0
        master_bookings = 0

        for row in revenue_query:
            revenue_by_cafe.append({"cafe": row.cafe, "revenue": float(row.revenue)})
            bookings_by_cafe.append({"cafe": row.cafe, "bookings": row.bookings})
            master_revenue += float(row.revenue)
            master_bookings += row.bookings

        revenue_by_cafe.append({"cafe": "Master Analytics", "revenue": master_revenue})
        bookings_by_cafe.append({"cafe": "Master Analytics", "bookings": master_bookings})

        # Top Games
        top_games_query = (
            db.session.query(
                Vendor.cafe_name.label("cafe"),
                AvailableGame.game_name.label("game"),
                func.count(Booking.id).label("plays")
            )
            .join(AvailableGame, AvailableGame.vendor_id == Vendor.id)
            .join(Booking, Booking.game_id == AvailableGame.id)
            .join(Transaction, Transaction.booking_id == Booking.id)
            .filter(Vendor.id.in_(vendor_ids))
            .filter(Transaction.booking_date.between(start_date, end_date))
            .group_by(Vendor.cafe_name, AvailableGame.game_name)
            .all()
        )

        games_by_cafe = defaultdict(list)
        master_game_counts = defaultdict(int)

        for row in top_games_query:
            games_by_cafe[row.cafe].append({"game": row.game, "plays": row.plays})
            master_game_counts[row.game] += row.plays

        games_by_cafe["Master Analytics"] = [
            {"game": game, "plays": plays}
            for game, plays in sorted(master_game_counts.items(), key=lambda x: -x[1])
        ]

        # Payment Modes
        payment_query = (
            db.session.query(
                Vendor.cafe_name.label("cafe"),
                Transaction.mode_of_payment.label("mode"),
                func.count(Transaction.id).label("count")
            )
            .join(Vendor, Vendor.id == Transaction.vendor_id)
            .filter(Transaction.vendor_id.in_(vendor_ids))
            .filter(Transaction.booking_date.between(start_date, end_date))
            .group_by(Vendor.cafe_name, Transaction.mode_of_payment)
            .all()
        )

        payment_modes = defaultdict(list)
        master_payments = defaultdict(int)

        for row in payment_query:
            payment_modes[row.cafe].append({"mode": row.mode, "count": row.count})
            master_payments[row.mode] += row.count

        payment_modes["Master Analytics"] = [
            {"mode": mode, "count": count}
            for mode, count in master_payments.items()
        ]

        analytics[period] = {
            "revenueByCafe": revenue_by_cafe,
            "bookingsByCafe": bookings_by_cafe,
            "topGames": dict(games_by_cafe),
            "paymentModes": dict(payment_modes),
        }

    return jsonify(analytics)

# List categories with menus for vendor
@dashboard_service.route('/vendor/<int:vendor_id>/extras/categories', methods=['GET'])
def list_categories_with_menus(vendor_id):
    categories = (
        ExtraServiceCategory.query.filter_by(vendor_id=vendor_id, is_active=True)
        .options(selectinload(ExtraServiceCategory.menus))
        .all()
    )
    result = []
    for cat in categories:
        menus = [
          {
            "id": menu.id,
            "name": menu.name,
            "price": menu.price,
            "description": menu.description,
            "is_active": menu.is_active,
          }
          for menu in cat.menus if menu.is_active
        ]
        result.append({
            "id": cat.id,
            "name": cat.name,
            "description": cat.description,
            "menus": menus
        })
    return jsonify(result), 200

# Add category
@dashboard_service.route('/vendor/<int:vendor_id>/extras/category', methods=['POST'])
def add_extra_service_category(vendor_id):
    data = request.get_json()
    name = data.get('name')
    description = data.get('description', '')

    if not name:
        return jsonify({"error": "Category name required"}), 400

    # Add the new category
    category = ExtraServiceCategory(
        vendor_id=vendor_id,
        name=name,
        description=description
    )
    db.session.add(category)
    db.session.commit()
    try:
        socketio.emit("extras_updated", {"vendor_id": vendor_id}, room=f"vendor_{vendor_id}")
    except Exception:
        current_app.logger.warning("extras_updated emit failed for vendor %s", vendor_id)

    return jsonify({
        "id": category.id,
        "name": category.name,
        "description": category.description
    }), 201

# Add menu item under category
@dashboard_service.route('/vendor/<int:vendor_id>/extras/category/<int:category_id>/menu', methods=['POST'])
def add_extra_service_menu(vendor_id, category_id):
    category = ExtraServiceCategory.query.filter_by(id=category_id, vendor_id=vendor_id, is_active=True).first_or_404()

    data = request.get_json()
    name = data.get('name')
    price = data.get('price')
    description = data.get('description', '')

    if not name or price is None:
        return jsonify({"error": "Menu name and price required"}), 400

    menu = ExtraServiceMenu(category_id=category.id, name=name, price=price, description=description)
    db.session.add(menu)
    ExtraServiceService._sync_food_amenity(vendor_id)
    db.session.commit()
    try:
        socketio.emit("extras_updated", {"vendor_id": vendor_id}, room=f"vendor_{vendor_id}")
    except Exception:
        current_app.logger.warning("extras_updated emit failed for vendor %s", vendor_id)
    return jsonify({"id": menu.id, "name": menu.name, "price": menu.price, "description": menu.description}), 201

# Update and delete endpoints similarly for categories and menus...
# Update category
@dashboard_service.route('/vendor/<int:vendor_id>/extras/category/<int:category_id>', methods=['PUT'])
def update_extra_service_category(vendor_id, category_id):
    try:
        data = request.get_json()
        category = ExtraServiceCategory.query.filter_by(id=category_id, vendor_id=vendor_id, is_active=True).first_or_404()

        name = data.get('name')
        description = data.get('description')

        if not name:
            return jsonify({"error": "Category name required"}), 400

        category.name = name
        if description is not None:
            category.description = description

        db.session.commit()
        try:
            socketio.emit("extras_updated", {"vendor_id": vendor_id}, room=f"vendor_{vendor_id}")
        except Exception:
            current_app.logger.warning("extras_updated emit failed for vendor %s", vendor_id)
        return jsonify({"id": category.id, "name": category.name, "description": category.description}), 200

    except SQLAlchemyError as e:
        db.session.rollback()
        current_app.logger.error(f"SQLAlchemy error updating category: {e}")
        return jsonify({"error": "Failed to update category"}), 500
    except Exception as e:
        current_app.logger.error(f"Error updating category: {e}")
        return jsonify({"error": "Failed to update category"}), 500

# Soft delete category (deactivate)
@dashboard_service.route('/vendor/<int:vendor_id>/extras/category/<int:category_id>', methods=['DELETE'])
def delete_extra_service_category(vendor_id, category_id):
    try:
        category = ExtraServiceCategory.query.filter_by(
            id=category_id, vendor_id=vendor_id, is_active=True
        ).first_or_404()

        # Soft delete the category
        category.is_active = False

        # Optionally, also soft delete all menus under this category
        for menu in category.menus:
            menu.is_active = False

        ExtraServiceService._sync_food_amenity(vendor_id)

        db.session.commit()
        try:
            socketio.emit("extras_updated", {"vendor_id": vendor_id}, room=f"vendor_{vendor_id}")
        except Exception:
            current_app.logger.warning("extras_updated emit failed for vendor %s", vendor_id)
        return jsonify({"message": "Category and related menus deactivated"}), 200

    except SQLAlchemyError as e:
        db.session.rollback()
        current_app.logger.error(f"SQLAlchemy error deleting category: {e}")
        return jsonify({"error": "Failed to delete category"}), 500
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error deleting category: {e}")
        return jsonify({"error": "Failed to delete category"}), 500

# Update menu item
@dashboard_service.route('/vendor/<int:vendor_id>/extras/category/<int:category_id>/menu/<int:menu_id>', methods=['PUT'])
def update_extra_service_menu(vendor_id, category_id, menu_id):
    try:
        category = ExtraServiceCategory.query.filter_by(id=category_id, vendor_id=vendor_id, is_active=True).first_or_404()
        menu = ExtraServiceMenu.query.filter_by(id=menu_id, category_id=category.id, is_active=True).first_or_404()

        data = request.get_json()
        name = data.get('name')
        price = data.get('price')
        description = data.get('description')

        if not name or price is None:
            return jsonify({"error": "Menu name and price required"}), 400

        menu.name = name
        menu.price = price
        if description is not None:
            menu.description = description

        db.session.commit()
        try:
            socketio.emit("extras_updated", {"vendor_id": vendor_id}, room=f"vendor_{vendor_id}")
        except Exception:
            current_app.logger.warning("extras_updated emit failed for vendor %s", vendor_id)
        return jsonify({"id": menu.id, "name": menu.name, "price": menu.price, "description": menu.description}), 200

    except SQLAlchemyError as e:
        db.session.rollback()
        current_app.logger.error(f"SQLAlchemy error updating menu: {e}")
        return jsonify({"error": "Failed to update menu item"}), 500
    except Exception as e:
        current_app.logger.error(f"Error updating menu: {e}")
        return jsonify({"error": "Failed to update menu item"}), 500


# Soft delete menu item
@dashboard_service.route('/vendor/<int:vendor_id>/extras/category/<int:category_id>/menu/<int:menu_id>', methods=['DELETE'])
def delete_extra_service_menu(vendor_id, category_id, menu_id):
    try:
        category = ExtraServiceCategory.query.filter_by(id=category_id, vendor_id=vendor_id, is_active=True).first_or_404()
        menu = ExtraServiceMenu.query.filter_by(id=menu_id, category_id=category.id, is_active=True).first_or_404()

        menu.is_active = False
        ExtraServiceService._sync_food_amenity(vendor_id)
        db.session.commit()
        try:
            socketio.emit("extras_updated", {"vendor_id": vendor_id}, room=f"vendor_{vendor_id}")
        except Exception:
            current_app.logger.warning("extras_updated emit failed for vendor %s", vendor_id)
        return jsonify({"message": "Menu item deactivated"}), 200

    except SQLAlchemyError as e:
        db.session.rollback()
        current_app.logger.error(f"SQLAlchemy error deleting menu: {e}")
        return jsonify({"error": "Failed to delete menu item"}), 500
    except Exception as e:
        current_app.logger.error(f"Error deleting menu: {e}")
        return jsonify({"error": "Failed to delete menu item"}), 500

# List all passes for this cafe
#@dashboard_service.route("/vendor/<int:vendor_id>/passes", methods=["GET"])
#def list_cafe_passes(vendor_id):
 #   passes = CafePass.query.filter_by(vendor_id=vendor_id, is_active=True).all()
  #  return jsonify([
   #     {
    #        "id": p.id,
     #       "name": p.name,
      #      "price": p.price,
       #     "days_valid": p.days_valid,
     #       "description": p.description,
     #       "pass_type": p.pass_type.name
     #   } for p in passes
   # ])"""

# Add a new cafe pass
#@dashboard_service.route("/vendor/<int:vendor_id>/passes", methods=["POST"])
#def create_cafe_pass(vendor_id):
 #   data = request.json
  #  name = data["name"]
   # price = data["price"]
    #days_valid = data["days_valid"]
    #pass_type_id = data["pass_type_id"]   # links to PassType (daily/monthly/...)
#    description = data.get("description", "")

 #   cafe_pass = CafePass(
#        vendor_id=vendor_id,
 #        name=name,
  #      price=price,
   #     days_valid=days_valid,
  #      pass_type_id=pass_type_id,
  #      description=description
   # )
   # db.session.add(cafe_pass)
   # db.session.commit()
  #  return jsonify({"message": "Pass created"}), 200

# Edit, delete, deactivate similar to your current pattern
@dashboard_service.route('/pass_types', methods=['GET'])
def list_pass_types():
    pass_types = PassType.query.filter_by(is_global=False).all()
    result = [{
        'id': pt.id,
        'name': pt.name,
        'description': pt.description
    } for pt in pass_types]
    return jsonify(result), 200

@dashboard_service.route('/pass_types', methods=['POST'])
def add_pass_type():
    from app.controllers.delay_strikes_controller import require_admin_key
    refusal = require_admin_key()
    if refusal:
        return refusal

    data = request.get_json()

    if not data:
        return jsonify({'error': 'No input data provided'}), 400

    name = data.get('name')
    description = data.get('description')
    is_global = data.get('is_global', False)  # Default to False for vendor/cafe pass

    if not name:
        return jsonify({'error': 'Name is required'}), 400

    # ✅ Correct duplicate check
    existing_pass_type = PassType.query.filter_by(name=name, is_global=is_global).first()
    if existing_pass_type:
        return jsonify({'error': 'PassType with this name already exists'}), 409

    try:
        new_pass_type = PassType(
            name=name,
            description=description,
            is_global=is_global
        )
        db.session.add(new_pass_type)
        db.session.commit()

        return jsonify({
            'message': 'PassType created successfully',
            'pass_type': {
                'id': new_pass_type.id,
                'name': new_pass_type.name,
                'description': new_pass_type.description,
                'is_global': new_pass_type.is_global
            }
        }), 201

    except Exception as e:
        db.session.rollback()
        return jsonify({'error': 'An error occurred', 'details': str(e)}), 500

#dashboard_service.route("/vendor/<int:vendor_id>/passes/<int:pass_id>", methods=["DELETE"])
#def deactivate_cafe_pass(vendor_id, pass_id):
 #   try:
  #      cafe_pass = CafePass.query.filter_by(id=pass_id, vendor_id=vendor_id, is_active=True).first_or_404()
   #     cafe_pass.is_active = False
    #    db.session.commit()
     #   return jsonify({"message": "Pass deactivated successfully"}), 200
    #except Exception as e:
     #   current_app.logger.error(f"Error deactivating pass {pass_id} for vendor {vendor_id}: {e}")
      #  return jsonify({"error": "Failed to deactivate pass"}), 500

# Add these routes to your dashboard_service blueprint

@dashboard_service.route('/vendor/<int:vendor_id>/extra-services', methods=['GET'])
def get_extra_services(vendor_id):
    """Get all categories and menu items (?include_hidden=1 adds each category's hidden_menus)"""
    try:
        include_hidden = request.args.get('include_hidden') == '1'
        result, status_code = ExtraServiceService.get_categories_with_menus(vendor_id, include_hidden)
        return jsonify(result), status_code
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@dashboard_service.route('/vendor/<int:vendor_id>/extra-services/photo-suggestions', methods=['GET'])
@jwt_required()  # searches count against our limits on the photo sites
def get_menu_photo_suggestions(vendor_id):
    """Photos to pick from for a menu item name (?name=Sprite)."""
    return jsonify({"success": True, "photos": menu_photos.suggest(request.args.get('name'))}), 200

@dashboard_service.route('/vendor/<int:vendor_id>/extra-services/category', methods=['POST'])
def create_category(vendor_id):
    """Create new service category"""
    try:
        data = request.get_json()
        result, status_code = ExtraServiceService.create_category(vendor_id, data)
        return jsonify(result), status_code
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@dashboard_service.route('/vendor/<int:vendor_id>/extra-services/category/<int:category_id>/menu', methods=['POST'])
def create_menu_item(vendor_id, category_id):
    """Create menu item with optional image"""
    try:
        # Handle multipart form data for image upload
        if request.content_type and request.content_type.startswith('multipart/form-data'):
            data = {
                'name': request.form.get('name'),
                'price': request.form.get('price'),
                'description': request.form.get('description', ''),
                'stock_quantity': request.form.get('stock_quantity'),
                'stock_unit': request.form.get('stock_unit'),
                'low_stock_threshold': request.form.get('low_stock_threshold'),
                'photo_url': request.form.get('photo_url'),
            }
            image_file = request.files.get('image')
        else:
            data = request.get_json()
            image_file = None

        result, status_code = ExtraServiceService.create_menu_item(vendor_id, category_id, data, image_file)
        return jsonify(result), status_code
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@dashboard_service.route('/vendor/<int:vendor_id>/extra-services/category/<int:category_id>', methods=['DELETE'])
def delete_category(vendor_id, category_id):
    """Delete category"""
    try:
        result, status_code = ExtraServiceService.delete_category(vendor_id, category_id)
        return jsonify(result), status_code
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@dashboard_service.route('/vendor/<int:vendor_id>/extra-services/category/<int:category_id>/menu/<int:menu_id>', methods=['DELETE'])
def delete_menu_item(vendor_id, category_id, menu_id):
    """Delete menu item"""
    try:
        result, status_code = ExtraServiceService.delete_menu_item(vendor_id, category_id, menu_id)
        return jsonify(result), status_code
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@dashboard_service.route('/vendor/<int:vendor_id>/extra-services/category/<int:category_id>/menu/<int:menu_id>', methods=['PUT', 'PATCH'])
def update_menu_item(vendor_id, category_id, menu_id):
    """Edit a menu item. Accepts JSON or multipart form data (with an optional new image)."""
    try:
        image_file = None
        if request.content_type and request.content_type.startswith('multipart/form-data'):
            data = {
                key: request.form.get(key)
                for key in ('name', 'price', 'description', 'stock_quantity', 'stock_unit', 'low_stock_threshold', 'remove_image', 'photo_url')
                if key in request.form
            }
            image_file = request.files.get('image')
        else:
            data = request.get_json(silent=True) or {}

        result, status_code = ExtraServiceService.update_menu_item(vendor_id, category_id, menu_id, data, image_file)
        if status_code == 200:
            try:
                socketio.emit("extras_updated", {"vendor_id": vendor_id}, room=f"vendor_{vendor_id}")
            except Exception:
                current_app.logger.warning("extras_updated emit failed for vendor %s", vendor_id)
        return jsonify(result), status_code
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@dashboard_service.route('/vendor/<int:vendor_id>/extra-services/category/<int:category_id>/menu/<int:menu_id>/inventory', methods=['PATCH'])
def update_menu_inventory(vendor_id, category_id, menu_id):
    """Set/increment/decrement stock for a menu item."""
    try:
        payload = request.get_json(silent=True) or {}
        result, status_code = ExtraServiceService.update_menu_inventory(vendor_id, category_id, menu_id, payload)
        return jsonify(result), status_code
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@dashboard_service.route('/vendor/<int:vendor_id>/extra-services/category/<int:category_id>/menu/<int:menu_id>/status', methods=['PATCH'])
def update_menu_item_status(vendor_id, category_id, menu_id):
    """Activate/deactivate extra service menu item."""
    try:
        payload = request.get_json(silent=True) or {}
        if "is_active" not in payload:
            return jsonify({"success": False, "error": "is_active is required"}), 400
        result, status_code = ExtraServiceService.update_menu_item_status(
            vendor_id, category_id, menu_id, bool(payload.get("is_active"))
        )
        return jsonify(result), status_code
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@dashboard_service.route('/vendor/<int:vendor_id>/extra-services/low-stock-alerts', methods=['GET'])
def get_extra_services_low_stock_alerts(vendor_id):
    """Return low-stock alerts for extra service menu items."""
    try:
        result, status_code = ExtraServiceService.get_low_stock_alerts(vendor_id)
        return jsonify(result), status_code
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@dashboard_service.route('/admin/hash_pass', methods=['POST'])
def create_hash_pass():
    from app.controllers.delay_strikes_controller import require_admin_key
    refusal = require_admin_key()
    if refusal:
        return refusal

    data = request.get_json()
    name = data.get('name')
    price = data.get('price')
    days_valid = data.get('days_valid')
    description = data.get('description', '')
    pass_type_id = data.get('pass_type_id')  # Optional - can auto-fetch

    # Find global PassType, or require pass_type_id
    pass_type = None
    if pass_type_id:
        pass_type = PassType.query.filter_by(id=pass_type_id, is_global=True).first()
    else:
        # You may choose to create a default "Hash Pass" type if not found
        pass_type = PassType.query.filter_by(is_global=True).first()

    if not pass_type:
        return jsonify({"error": "Global PassType (is_global=True) required. Please create it first."}), 400

    if not name or price is None or days_valid is None:
        return jsonify({"error": "name, price, and days_valid are required fields."}), 400

    # Create Hash Pass (vendor_id=None!)
    try:
        hash_pass = CafePass(
            vendor_id=None,
            name=name,
            price=price,
            days_valid=days_valid,
            description=description,
            pass_type_id=pass_type.id,
            is_active=True
        )
        db.session.add(hash_pass)
        db.session.commit()
        return jsonify({
            "message": "Hash Pass created successfully",
            "pass": {
                "id": hash_pass.id,
                "name": hash_pass.name,
                "price": hash_pass.price,
                "days_valid": hash_pass.days_valid,
                "description": hash_pass.description,
                "pass_type_id": hash_pass.pass_type_id,
                "vendor_id": hash_pass.vendor_id
            }
        }), 201
    except SQLAlchemyError as e:
        db.session.rollback()
        current_app.logger.error(f"Hash Pass creation failed: {e}")
        return jsonify({"error": "Failed to create Hash Pass"}), 500
    
# Profile image upload route
@dashboard_service.route('/vendor/<int:vendor_id>/update-profile-image', methods=['POST'])
def update_profile_image(vendor_id):
    """
    Upload profile image to Cloudinary and update VendorProfileImage table.
    Creates record if it doesn't exist.
    """
    try:
        # Validate request
        if 'profileImage' not in request.files:
            return jsonify({
                "success": False, 
                "message": "No profileImage file provided"
            }), 400

        profile_image = request.files['profileImage']
        
        if profile_image.filename == '':
            return jsonify({
                "success": False, 
                "message": "No file selected"
            }), 400

        # Validate file type
        allowed_extensions = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
        if not ('.' in profile_image.filename and 
                profile_image.filename.rsplit('.', 1)[1].lower() in allowed_extensions):
            return jsonify({
                "success": False, 
                "message": "Invalid file type. Please upload an image file."
            }), 400

        # Check if vendor exists
        vendor = Vendor.query.get(vendor_id)
        if not vendor:
            return jsonify({
                "success": False, 
                "message": "Vendor not found"
            }), 404

        # Upload to Cloudinary using the service
        upload_result = CloudinaryProfileImageService.upload_profile_image(
            profile_image, 
            vendor_id
        )

        if not upload_result['success']:
            return jsonify({
                "success": False,
                "message": f"Failed to upload image: {upload_result['error']}"
            }), 500

        # Get or create VendorProfileImage record
        vendor_profile_image = VendorProfileImage.query.filter_by(vendor_id=vendor_id).first()
        if vendor_profile_image:
            # Update existing record
            vendor_profile_image.image_url = upload_result['url']
            vendor_profile_image.public_id = upload_result['public_id']
            vendor_profile_image.uploaded_at = datetime.utcnow()
        else:
            # Create new record
            vendor_profile_image = VendorProfileImage(
                vendor_id=vendor_id,
                image_url=upload_result['url'],
                public_id=upload_result['public_id']
            )
            db.session.add(vendor_profile_image)

        db.session.commit()

        current_app.logger.info(f"Profile image updated for vendor {vendor_id}: {upload_result['url']}")

        return jsonify({
            "success": True,
            "message": "Profile image updated successfully",
            "profileImage": {
                "url": upload_result['url'],
                "public_id": upload_result['public_id']
            }
        }), 200

    except Exception as e:
        current_app.logger.error(f"Error updating profile image for vendor {vendor_id}: {str(e)}")
        db.session.rollback()
        return jsonify({
            "success": False, 
            "message": "An error occurred while updating profile image"
        }), 500

# Get vendor profile image
@dashboard_service.route('/vendor/<int:vendor_id>/profile-image', methods=['GET'])
def get_vendor_profile_image(vendor_id):
    """Get vendor profile image information"""
    try:
        vendor_profile_image = VendorProfileImage.query.filter_by(vendor_id=vendor_id).first()
        
        if not vendor_profile_image:
            return jsonify({
                "success": False,
                "message": "Profile image not found"
            }), 404

        return jsonify({
            "success": True,
            "profileImage": {
                "id": vendor_profile_image.id,
                "vendor_id": vendor_profile_image.vendor_id,
                "url": vendor_profile_image.image_url,
                "public_id": vendor_profile_image.public_id,
                "uploaded_at": vendor_profile_image.uploaded_at.isoformat()
            }
        }), 200

    except Exception as e:
        current_app.logger.error(f"Error fetching profile image for vendor {vendor_id}: {str(e)}")
        return jsonify({
            "success": False,
            "message": "Failed to fetch profile image"
        }), 500

# Delete profile image
@dashboard_service.route('/vendor/<int:vendor_id>/delete-profile-image', methods=['DELETE'])
def delete_vendor_profile_image(vendor_id):
    """Delete vendor's profile image"""
    try:
        vendor_profile_image = VendorProfileImage.query.filter_by(vendor_id=vendor_id).first()
        
        if not vendor_profile_image:
            return jsonify({
                "success": False, 
                "message": "Profile image not found"
            }), 404

        # Delete from Cloudinary if exists
        if vendor_profile_image.public_id:
            delete_result = CloudinaryProfileImageService.delete_profile_image(
                vendor_profile_image.public_id
            )
            
            if not delete_result['success']:
                current_app.logger.warning(f"Failed to delete image from Cloudinary: {delete_result['error']}")

        # Delete from database
        db.session.delete(vendor_profile_image)
        db.session.commit()

        return jsonify({
            "success": True,
            "message": "Profile image deleted successfully"
        }), 200

    except Exception as e:
        current_app.logger.error(f"Error deleting profile image for vendor {vendor_id}: {str(e)}")
        db.session.rollback()
        return jsonify({
            "success": False, 
            "message": "An error occurred while deleting profile image"
        }), 500
        
   # update business details

@dashboard_service.route('/vendor/<int:vendor_id>/business-details', methods=['PATCH'])
def update_business_details(vendor_id):
    """Update vendor business details including website, phone, email, and address"""
    try:
        data = request.get_json(silent=True)
        if not data or not isinstance(data, dict):
            return jsonify({'success': False, 'message': 'Invalid or missing JSON payload'}), 400

        vendor = Vendor.query.get(vendor_id)
        if not vendor:
            return jsonify({'success': False, 'message': 'Vendor not found'}), 404

        # Reject junk before anything is written (same rules as the Settings form).
        try:
            if data.get("phone"):
                fv.phone_or_landline(data.get("phone"), label="Phone")
            if data.get("email"):
                fv.email(data.get("email"))
            if data.get("website"):
                fv.website(data.get("website"))
            if data.get("address"):
                fv.text(data.get("address"), label="Address", min_len=10, max_len=300)
            if data.get("businessName"):
                fv.name(data.get("businessName"), label="Business name", max_len=120)
            if data.get("pincode"):
                if not re.match(r"^[1-9]\d{5}$", str(data.get("pincode")).strip()):
                    raise fv.FieldInvalid("PIN code must be 6 digits")
        except fv.FieldInvalid as err:
            return jsonify(success=False, message=str(err)), 400

        # Public branding is independent of the registered business name.
        if "displayName" in data:
            raw_name = data["displayName"]
            if raw_name is not None and not isinstance(raw_name, str):
                return jsonify(success=False, message="Display name must be text"), 400
            display_name = " ".join((raw_name or "").split())
            if len(display_name) > 120 or any(ord(char) < 32 for char in display_name):
                return jsonify(success=False, message="Display name must be at most 120 characters without control characters"), 400
            vendor.display_name = display_name or None

        # --- Cafe/Business Name ---
        business_name = data.get("businessName")
        if business_name:
            vendor.cafe_name = business_name.strip()

        # --- Contact Info (Phone & Email) ---
        phone = data.get("phone")
        email = data.get("email")
        if phone or email:
            contact_info = vendor.contact_info
            if not contact_info:
                contact_info = ContactInfo(
                    parent_id=vendor.id,
                    parent_type='vendor'
                )
                db.session.add(contact_info)
                vendor.contact_info = contact_info

            if phone:
                contact_info.phone = phone.strip()
            if email:
                contact_info.email = email.strip()

        # --- Website ---
        website_url = data.get("website")
        if website_url:
            website = vendor.website
            if not website:
                website = Website(vendor_id=vendor.id)
                db.session.add(website)
                vendor.website = website

            website.url = website_url.strip()

        # --- Physical Address ---
        address_line1 = data.get("address")
        if address_line1:
            physical_address = vendor.physical_address
            if not physical_address:
                physical_address = PhysicalAddress(
                    parent_id=vendor.id,        # ✅ correct field
                    parent_type="vendor",       # ✅ required for polymorphic link
                    address_type="business",    # you can adjust type if needed
                    addressLine1=address_line1.strip(),
                    pincode=data.get("pincode", ""),
                    state=data.get("state", ""),
                    country=data.get("country", "India")
                )
                db.session.add(physical_address)
                vendor.physical_address = physical_address
            else:
                physical_address.addressLine1 = address_line1.strip()
                if "pincode" in data:
                    physical_address.pincode = data["pincode"]
                if "state" in data:
                    physical_address.state = data["state"]
                if "country" in data:
                    physical_address.country = data["country"]

        # --- Map location (fixes coordinates captured wrongly at onboarding) ---
        if "latitude" in data or "longitude" in data:
            try:
                lat = float(data.get("latitude"))
                lng = float(data.get("longitude"))
            except (TypeError, ValueError):
                return jsonify(success=False, message="Send both latitude and longitude as numbers"), 400
            if not (-90 <= lat <= 90 and -180 <= lng <= 180) or (lat == 0 and lng == 0):
                return jsonify(success=False, message="Those coordinates are not a valid location"), 400
            if not vendor.physical_address:
                return jsonify(success=False, message="Add the cafe address before setting its map location"), 400
            vendor.physical_address.latitude = f"{lat:.6f}"
            vendor.physical_address.longitude = f"{lng:.6f}"

        db.session.commit()
        _invalidate_vendor_caches(vendor_id)

        # ✅ Return updated vendor data
        return jsonify({
            'success': True,
            'message': 'Business details updated successfully',
            'data': {
                'vendorId': vendor.id,
                'businessName': vendor.cafe_name,
                'displayName': vendor.display_name or '',
                'publicName': vendor.public_name,
                'phone': vendor.contact_info.phone if vendor.contact_info else None,
                'email': vendor.contact_info.email if vendor.contact_info else None,
                'website': vendor.website.url if vendor.website else None,
                'address': {
                    'line1': vendor.physical_address.addressLine1 if vendor.physical_address else None,
                    'pincode': vendor.physical_address.pincode if vendor.physical_address else None,
                    'state': vendor.physical_address.state if vendor.physical_address else None,
                    'country': vendor.physical_address.country if vendor.physical_address else None,
                    'latitude': vendor.physical_address.latitude if vendor.physical_address else None,
                    'longitude': vendor.physical_address.longitude if vendor.physical_address else None
                } if vendor.physical_address else None
            }
        }), 200

    except SQLAlchemyError as db_err:
        db.session.rollback()
        current_app.logger.error(f"Database error updating business details: {db_err}")
        return jsonify({'success': False, 'message': 'Database error occurred'}), 500

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception(f"Unexpected error updating business details: {e}")
        return jsonify({'success': False, 'message': 'Internal server error'}), 500

# Get bank details for vendor
@dashboard_service.route('/vendor/<int:vendor_id>/bank-details', methods=['GET'])
def get_bank_details(vendor_id):
    """Get vendor's bank transfer details"""
    try:
        bank_details = BankTransferDetails.query.filter_by(vendor_id=vendor_id).first()
        
        if not bank_details:
            return jsonify({
                "success": False,
                "message": "No bank details found"
            }), 404
        
        return jsonify({
            "success": True,
            "bankDetails": {
                "id": bank_details.id,
                "accountHolderName": bank_details.account_holder_name,
                "bankName": bank_details.bank_name,
                "accountNumber": _mask_account_number(bank_details.account_number),
                "fullAccountNumber": bank_details.account_number,
                "ifscCode": bank_details.ifsc_code,
                "upiId": _mask_upi_id(bank_details.upi_id),
                "fullUpiId": bank_details.upi_id,
                "isVerified": bank_details.is_verified,
                "verificationStatus": bank_details.verification_status,
                "createdAt": bank_details.created_at.isoformat() if bank_details.created_at else None,
                "updatedAt": bank_details.updated_at.isoformat() if bank_details.updated_at else None
            }
        }), 200
        
    except Exception as e:
        current_app.logger.error(f"Error fetching bank details for vendor {vendor_id}: {str(e)}")
        return jsonify({
            "success": False,
            "message": "Failed to fetch bank details"
        }), 500


@dashboard_service.route('/vendor/<int:vendor_id>/bank-details/history', methods=['GET'])
def get_bank_details_history(vendor_id):
    """Get historized changes for vendor bank/UPI details."""
    try:
        _ensure_bank_details_audit_table()
        db.session.commit()

        limit = max(1, min(100, int(request.args.get("limit", 25))))
        rows = db.session.execute(
            text(
                """
                SELECT
                    id,
                    vendor_id,
                    bank_details_id,
                    change_type,
                    payment_mode,
                    account_holder_name,
                    bank_name,
                    account_number_masked,
                    ifsc_code,
                    upi_id_masked,
                    verification_status,
                    is_verified,
                    changed_by_staff_id,
                    changed_by_name,
                    changed_at,
                    verified_by_name,
                    verified_at
                FROM bank_details_audit
                WHERE vendor_id = :vendor_id
                ORDER BY changed_at DESC, id DESC
                LIMIT :limit
                """
            ),
            {"vendor_id": int(vendor_id), "limit": int(limit)},
        ).mappings().all()

        history = []
        for row in rows:
            history.append({
                "id": row["id"],
                "change_type": row["change_type"],
                "payment_mode": row["payment_mode"],
                "account_holder_name": row["account_holder_name"],
                "bank_name": row["bank_name"],
                "account_number_masked": row["account_number_masked"],
                "ifsc_code": row["ifsc_code"],
                "upi_id_masked": row["upi_id_masked"],
                "verification_status": row["verification_status"],
                "is_verified": bool(row["is_verified"]) if row["is_verified"] is not None else None,
                "changed_by_staff_id": row["changed_by_staff_id"],
                "changed_by_name": row["changed_by_name"],
                "changed_at": row["changed_at"].isoformat() if row["changed_at"] else None,
                "verified_by_name": row["verified_by_name"],
                "verified_at": row["verified_at"].isoformat() if row["verified_at"] else None,
            })

        return jsonify({"success": True, "history": history}), 200
    except Exception as e:
        current_app.logger.error(f"Error fetching bank details history for vendor {vendor_id}: {str(e)}")
        return jsonify({"success": False, "message": "Failed to fetch bank detail history"}), 500

# Add or update bank details
@dashboard_service.route('/vendor/<int:vendor_id>/bank-details', methods=['POST', 'PUT'])
def add_or_update_bank_details(vendor_id):
    """Add or update vendor's bank transfer details"""
    try:
        data = request.get_json()
        if not data:
            return jsonify({"error": "No input data provided"}), 400
        
        # Check if vendor exists
        vendor = Vendor.query.get(vendor_id)
        if not vendor:
            return jsonify({"error": "Vendor not found"}), 404
        
        # Determine if this is bank account or UPI based on provided data
        is_bank_account = bool(data.get('accountHolderName') or data.get('bankName') or 
                              data.get('accountNumber') or data.get('ifscCode'))
        is_upi_only = bool(data.get('upiId')) and not is_bank_account
        
        # Conditional validation based on payment method
        if is_bank_account:
            # Validate required bank fields
            required_bank_fields = ['accountHolderName', 'bankName', 'accountNumber', 'ifscCode']
            for field in required_bank_fields:
                if field not in data or not str(data[field]).strip():
                    return jsonify({"error": f"{field} is required for bank account"}), 400
            
            # Validate IFSC code format
            ifsc_code = str(data['ifscCode']).upper().strip()
            if len(ifsc_code) != 11:
                return jsonify({"error": "IFSC code must be 11 characters"}), 400
        elif is_upi_only:
            # Validate UPI ID
            if not data.get('upiId') or not str(data['upiId']).strip():
                return jsonify({"error": "UPI ID is required for UPI payment method"}), 400
        else:
            return jsonify({"error": "Please provide either bank account details or UPI ID"}), 400
        
        _ensure_bank_details_audit_table()

        changed_by_name = (
            str(data.get("changed_by_name") or request.headers.get("X-Staff-Name") or "").strip() or None
        )
        changed_by_staff_id = (
            str(data.get("changed_by_staff_id") or request.headers.get("X-Staff-Id") or "").strip() or None
        )
        verified_by_name = (
            str(data.get("verified_by_name") or request.headers.get("X-Verified-By") or "").strip() or None
        )

        # Get or create bank details
        bank_details = BankTransferDetails.query.filter_by(vendor_id=vendor_id).first()
        
        was_verified = bool(bank_details.is_verified) if bank_details else False
        was_verification_status = str(bank_details.verification_status) if bank_details and bank_details.verification_status else None

        if bank_details:
            # Update existing record
            if is_bank_account:
                bank_details.account_holder_name = str(data['accountHolderName']).strip()
                bank_details.bank_name = str(data['bankName']).strip()
                bank_details.account_number = str(data['accountNumber']).strip()
                bank_details.ifsc_code = str(data['ifscCode']).upper().strip()
                bank_details.upi_id = str(data.get('upiId', '')).strip() if data.get('upiId') else None
            else:  # UPI only
                # Clear bank fields for UPI-only setup
                bank_details.account_holder_name = None
                bank_details.bank_name = None
                bank_details.account_number = None
                bank_details.ifsc_code = None
                bank_details.upi_id = str(data['upiId']).strip()
            
            # Reset verification when details change
            bank_details.is_verified = False
            bank_details.verification_status = 'PENDING'
            action = "updated"
        else:
            # Create new record
            if is_bank_account:
                bank_details = BankTransferDetails(
                    vendor_id=vendor_id,
                    account_holder_name=str(data['accountHolderName']).strip(),
                    bank_name=str(data['bankName']).strip(),
                    account_number=str(data['accountNumber']).strip(),
                    ifsc_code=str(data['ifscCode']).upper().strip(),
                    upi_id=str(data.get('upiId', '')).strip() if data.get('upiId') else None
                )
            else:  # UPI only
                bank_details = BankTransferDetails(
                    vendor_id=vendor_id,
                    account_holder_name=None,
                    bank_name=None,
                    account_number=None,
                    ifsc_code=None,
                    upi_id=str(data['upiId']).strip()
                )
            
            db.session.add(bank_details)
            action = "added"
        
        db.session.flush()
        verified_at = datetime.utcnow() if bank_details.is_verified and bank_details.verification_status == "VERIFIED" else None
        if was_verification_status != "VERIFIED" and bank_details.verification_status == "VERIFIED":
            verified_at = datetime.utcnow()
        if was_verified and bank_details.verification_status != "VERIFIED":
            verified_at = None

        db.session.execute(
            text(
                """
                INSERT INTO bank_details_audit (
                    vendor_id,
                    bank_details_id,
                    change_type,
                    payment_mode,
                    account_holder_name,
                    bank_name,
                    account_number_masked,
                    ifsc_code,
                    upi_id_masked,
                    verification_status,
                    is_verified,
                    changed_by_staff_id,
                    changed_by_name,
                    changed_at,
                    verified_by_name,
                    verified_at
                )
                VALUES (
                    :vendor_id,
                    :bank_details_id,
                    :change_type,
                    :payment_mode,
                    :account_holder_name,
                    :bank_name,
                    :account_number_masked,
                    :ifsc_code,
                    :upi_id_masked,
                    :verification_status,
                    :is_verified,
                    :changed_by_staff_id,
                    :changed_by_name,
                    now(),
                    :verified_by_name,
                    :verified_at
                )
                """
            ),
            {
                "vendor_id": int(vendor_id),
                "bank_details_id": int(bank_details.id),
                "change_type": action,
                "payment_mode": (
                    "upi"
                    if bank_details.upi_id and not bank_details.account_number
                    else "bank+upi"
                    if bank_details.upi_id and bank_details.account_number
                    else "bank"
                    if bank_details.account_number
                    else None
                ),
                "account_holder_name": bank_details.account_holder_name,
                "bank_name": bank_details.bank_name,
                "account_number_masked": _mask_account_number(bank_details.account_number),
                "ifsc_code": bank_details.ifsc_code,
                "upi_id_masked": _mask_upi_id(bank_details.upi_id),
                "verification_status": bank_details.verification_status,
                "is_verified": bool(bank_details.is_verified),
                "changed_by_staff_id": changed_by_staff_id,
                "changed_by_name": changed_by_name,
                "verified_by_name": verified_by_name if bank_details.verification_status == "VERIFIED" else None,
                "verified_at": verified_at,
            },
        )

        db.session.commit()
        
        return jsonify({
            "success": True,
            "message": f"Payment details {action} successfully",
            "bankDetails": {
                "id": bank_details.id,
                "accountHolderName": bank_details.account_holder_name,
                "bankName": bank_details.bank_name,
                "accountNumber": bank_details.get_masked_account_number() if bank_details.account_number else None,
                "fullAccountNumber": bank_details.account_number,
                "ifscCode": bank_details.ifsc_code,
                "upiId": bank_details.get_masked_upi_id() if bank_details.upi_id else None,
                "fullUpiId": bank_details.upi_id,
                "isVerified": bank_details.is_verified,
                "verificationStatus": bank_details.verification_status
            }
        }), 200
        
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error updating bank details for vendor {vendor_id}: {str(e)}")
        return jsonify({
            "success": False,
            "message": "Failed to update payment details"
        }), 500

# Get payout history
@dashboard_service.route('/vendor/<int:vendor_id>/payouts', methods=['GET'])
def get_payout_history(vendor_id):
    """Get vendor's payout transaction history"""
    try:
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 10, type=int)
        
        # Query payouts with pagination
        payouts_query = PayoutTransaction.query.filter_by(vendor_id=vendor_id)\
            .order_by(PayoutTransaction.payout_date.desc())
        
        total_payouts = payouts_query.count()
        payouts = payouts_query.offset((page - 1) * per_page).limit(per_page).all()
        
        return jsonify({
            "success": True,
            "payouts": [{
                "id": payout.id,
                "amount": float(payout.amount),
                "transferMode": payout.transfer_mode,
                "utrNumber": payout.utr_number,
                "payoutDate": payout.payout_date.isoformat() if payout.payout_date else None,
                "status": payout.status,
                "remarks": payout.remarks,
                "createdAt": payout.created_at.isoformat() if payout.created_at else None
            } for payout in payouts],
            "pagination": {
                "page": page,
                "per_page": per_page,
                "total": total_payouts,
                "total_pages": (total_payouts + per_page - 1) // per_page
            }
        }), 200
        
    except Exception as e:
        current_app.logger.error(f"Error fetching payouts for vendor {vendor_id}: {str(e)}")
        return jsonify({
            "success": False,
            "message": "Failed to fetch payout history"
        }), 500


@dashboard_service.route('/vendor/<int:vendor_id>/notification-preferences', methods=['GET'])
def get_vendor_notification_preferences(vendor_id: int):
    try:
        vendor = Vendor.query.get(vendor_id)
        if not vendor:
            return jsonify({"success": False, "message": "Vendor not found"}), 404

        _ensure_vendor_notification_preferences_table()
        row = db.session.execute(
            text(
                """
                SELECT vendor_id,
                       app_booking_notifications_enabled,
                       pay_at_cafe_enabled,
                       hash_wallet_enabled,
                       payment_gateway_enabled,
                       pass_enabled
                FROM vendor_notification_preferences
                WHERE vendor_id = :vendor_id
                """
            ),
            {"vendor_id": int(vendor_id)},
        ).mappings().first()

        if not row:
            prefs = _default_vendor_notification_preferences(vendor_id)
            db.session.execute(
                text(
                    """
                    INSERT INTO vendor_notification_preferences (
                        vendor_id,
                        app_booking_notifications_enabled,
                        pay_at_cafe_enabled,
                        hash_wallet_enabled,
                        payment_gateway_enabled,
                        pass_enabled
                    ) VALUES (
                        :vendor_id,
                        :app_booking_notifications_enabled,
                        :pay_at_cafe_enabled,
                        :hash_wallet_enabled,
                        :payment_gateway_enabled,
                        :pass_enabled
                    )
                    """
                ),
                prefs,
            )
            db.session.commit()
            row = prefs

        return jsonify({"success": True, "preferences": dict(row)}), 200
    except Exception as exc:
        db.session.rollback()
        current_app.logger.error("Failed to fetch notification preferences vendor=%s error=%s", vendor_id, exc)
        return jsonify({"success": False, "message": "Failed to fetch notification preferences"}), 500


@dashboard_service.route('/vendor/<int:vendor_id>/notification-preferences', methods=['PUT'])
def upsert_vendor_notification_preferences(vendor_id: int):
    payload = request.get_json(silent=True) or {}
    try:
        vendor = Vendor.query.get(vendor_id)
        if not vendor:
            return jsonify({"success": False, "message": "Vendor not found"}), 404

        _ensure_vendor_notification_preferences_table()

        app_enabled = _coerce_bool(payload.get("app_booking_notifications_enabled"), True)
        pay_at_cafe_enabled = _coerce_bool(payload.get("pay_at_cafe_enabled"), app_enabled)
        hash_wallet_enabled = _coerce_bool(payload.get("hash_wallet_enabled"), app_enabled)
        payment_gateway_enabled = _coerce_bool(payload.get("payment_gateway_enabled"), app_enabled)
        pass_enabled = _coerce_bool(payload.get("pass_enabled"), app_enabled)

        db.session.execute(
            text(
                """
                INSERT INTO vendor_notification_preferences (
                    vendor_id,
                    app_booking_notifications_enabled,
                    pay_at_cafe_enabled,
                    hash_wallet_enabled,
                    payment_gateway_enabled,
                    pass_enabled,
                    updated_at
                ) VALUES (
                    :vendor_id,
                    :app_booking_notifications_enabled,
                    :pay_at_cafe_enabled,
                    :hash_wallet_enabled,
                    :payment_gateway_enabled,
                    :pass_enabled,
                    now()
                )
                ON CONFLICT (vendor_id) DO UPDATE SET
                    app_booking_notifications_enabled = EXCLUDED.app_booking_notifications_enabled,
                    pay_at_cafe_enabled = EXCLUDED.pay_at_cafe_enabled,
                    hash_wallet_enabled = EXCLUDED.hash_wallet_enabled,
                    payment_gateway_enabled = EXCLUDED.payment_gateway_enabled,
                    pass_enabled = EXCLUDED.pass_enabled,
                    updated_at = now()
                """
            ),
            {
                "vendor_id": int(vendor_id),
                "app_booking_notifications_enabled": app_enabled,
                "pay_at_cafe_enabled": pay_at_cafe_enabled,
                "hash_wallet_enabled": hash_wallet_enabled,
                "payment_gateway_enabled": payment_gateway_enabled,
                "pass_enabled": pass_enabled,
            },
        )
        db.session.commit()

        return jsonify({
            "success": True,
            "message": "Notification preferences updated",
            "preferences": {
                "vendor_id": int(vendor_id),
                "app_booking_notifications_enabled": app_enabled,
                "pay_at_cafe_enabled": pay_at_cafe_enabled,
                "hash_wallet_enabled": hash_wallet_enabled,
                "payment_gateway_enabled": payment_gateway_enabled,
                "pass_enabled": pass_enabled,
            },
        }), 200
    except Exception as exc:
        db.session.rollback()
        current_app.logger.error("Failed to save notification preferences vendor=%s error=%s", vendor_id, exc)
        return jsonify({"success": False, "message": "Failed to save notification preferences"}), 500


@dashboard_service.route('/vendor/<int:vendor_id>/settlements/summary', methods=['GET'])
def get_vendor_settlement_summary(vendor_id: int):
    """Date-wise settlement in cafe-local (IST) days, same rows as the Transactions report.

    Paid by Hash comes from payouts Hash actually made (payout_transactions),
    not from the booking's settlement_status: a "completed" cash booking was
    paid to the cafe by the gamer, never by Hash.
    """
    sm = settlement_math
    try:
        vendor = Vendor.query.get(vendor_id)
        if not vendor:
            return jsonify({"success": False, "message": "Vendor not found"}), 404

        from_date_raw = (request.args.get("from") or "").strip()
        to_date_raw = (request.args.get("to") or "").strip()

        def _parse_or_default(raw: str, default_date: date) -> date:
            if not raw:
                return default_date
            return datetime.fromisoformat(raw).date()

        today = datetime.now(IST).date()
        from_date = _parse_or_default(from_date_raw, today.replace(day=1))
        to_date = _parse_or_default(to_date_raw, today)
        if from_date > to_date:
            return jsonify({"success": False, "message": "from date cannot be after to date"}), 400

        columns = (
            Transaction.booking_date, Transaction.booking_time, Transaction.source_channel,
            Transaction.amount, Transaction.app_fee_amount, Transaction.payment_use_case,
            Transaction.mode_of_payment, Transaction.settlement_status,
        )
        # Everything stamped two or more UTC days before the range is before it
        # in IST too, so the opening balance is summed in the database by
        # payment kind instead of reading the cafe's whole history row by row.
        # What Hash owes is linear in amount and app fee for a given kind.
        window_start = from_date - timedelta(days=1)
        opening_groups = (
            db.session.query(
                Transaction.payment_use_case, Transaction.mode_of_payment,
                Transaction.settlement_status, Transaction.source_channel,
                func.coalesce(func.sum(Transaction.amount), 0),
                func.coalesce(func.sum(Transaction.app_fee_amount), 0),
            )
            .filter(Transaction.vendor_id == vendor_id, Transaction.booking_date < window_start)
            .group_by(
                Transaction.payment_use_case, Transaction.mode_of_payment,
                Transaction.settlement_status, Transaction.source_channel,
            )
            .all()
        )
        opening_balance = 0.0
        for use_case, mode, status, source, amount_sum, fee_sum in opening_groups:
            opening_balance += sm.settle_row(amount_sum, fee_sum, use_case, mode, status, source)["hashOwesCafe"]

        tx_rows = (
            db.session.query(*columns)
            .filter(
                Transaction.vendor_id == vendor_id,
                Transaction.booking_date >= window_start,
                Transaction.booking_date <= to_date,
            )
            .all()
        )

        days: Dict[str, Dict[str, Any]] = {}
        for tx in tx_rows:
            stamp = _transaction_local_stamp(tx)
            if stamp is None or stamp.date() > to_date:
                continue
            settled = sm.settle_row(tx.amount, tx.app_fee_amount, tx.payment_use_case,
                                    tx.mode_of_payment, tx.settlement_status, tx.source_channel)
            if stamp.date() < from_date:
                opening_balance += settled["hashOwesCafe"]
                continue
            day_key = stamp.date().isoformat()
            day = days.setdefault(day_key, sm.empty_day(day_key))
            sm.add_transaction(day, settled, tx.amount, tx.app_fee_amount)

        payouts = PayoutTransaction.query.filter(PayoutTransaction.vendor_id == vendor_id).all()
        payout_rows = []
        for payout in payouts:
            if str(payout.status or "").upper() not in sm.PAYOUT_DONE_STATUSES:
                continue
            moment = payout.payout_date or payout.created_at
            if moment is None:
                continue
            if moment.tzinfo is not None:
                moment = moment.astimezone(IST)
            paid_on = moment.date()
            if paid_on > to_date:
                continue
            amount = float(payout.amount or 0)
            if paid_on < from_date:
                opening_balance -= amount
                continue
            day_key = paid_on.isoformat()
            days.setdefault(day_key, sm.empty_day(day_key))["paid_by_hash_amount"] += amount
            payout_rows.append({
                "id": payout.id, "date": day_key, "amount": round(amount, 2),
                "transfer_mode": payout.transfer_mode, "utr_number": payout.utr_number,
                "remarks": payout.remarks,
            })

        daily_rows = sm.finish_days(list(days.values()), opening_balance)
        totals = sm.totals_for(daily_rows, opening_balance)

        return jsonify({
            "success": True,
            "vendor_id": int(vendor_id),
            "from": from_date.isoformat(),
            "to": to_date.isoformat(),
            "totals": totals,
            "rows": daily_rows,
            "payouts": sorted(payout_rows, key=lambda r: r["date"]),
        }), 200
    except ValueError:
        return jsonify({"success": False, "message": "Invalid date format. Use YYYY-MM-DD"}), 400
    except Exception as exc:
        current_app.logger.error("Failed to build settlement summary vendor=%s error=%s", vendor_id, exc)
        return jsonify({"success": False, "message": "Failed to fetch settlement summary"}), 500

# Create a new payout (for testing or admin use)
@dashboard_service.route('/vendor/<int:vendor_id>/payouts', methods=['POST'])
def create_payout(vendor_id):
    """Create a new payout transaction"""
    try:
        data = request.get_json()
        if not data:
            return jsonify({"error": "No input data provided"}), 400
        
        # Validate required fields
        if 'amount' not in data or 'transferMode' not in data:
            return jsonify({"error": "Amount and transferMode are required"}), 400
        
        amount = float(data['amount'])
        if amount <= 0:
            return jsonify({"error": "Amount must be greater than 0"}), 400
        
        transfer_mode = data['transferMode'].upper()
        if transfer_mode not in ['BANK', 'UPI']:
            return jsonify({"error": "Transfer mode must be BANK or UPI"}), 400
        
        # Check if vendor exists
        vendor = Vendor.query.get(vendor_id)
        if not vendor:
            return jsonify({"error": "Vendor not found"}), 404
        
        # Create new payout
        payout = PayoutTransaction(
            vendor_id=vendor_id,
            amount=amount,
            transfer_mode=transfer_mode,
            utr_number=data.get('utrNumber'),
            status=data.get('status', 'PENDING'),
            remarks=data.get('remarks')
        )
        
        db.session.add(payout)
        db.session.commit()
        
        return jsonify({
            "success": True,
            "message": "Payout created successfully",
            "payout": {
                "id": payout.id,
                "amount": float(payout.amount),
                "transferMode": payout.transfer_mode,
                "status": payout.status
            }
        }), 201
        
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error creating payout for vendor {vendor_id}: {str(e)}")
        return jsonify({
            "success": False,
            "message": "Failed to create payout"
        }), 500
        
        
        
PAYMENT_METHOD_DEFINITIONS = {
    "hash_wallet": {"display_name": "Hash Wallet", "description": "Accept the gamer's global Hash balance.", "aliases": {"hash wallet", "wallet", "global wallet", "hash global wallet"}},
    "cafe_wallet": {"display_name": "Cafe Wallet", "description": "Accept this cafe's balance. Top-ups are collected at the cafe desk.", "aliases": {"cafe wallet", "cafe specific wallet"}},
    "payment_gateway": {"display_name": "Payment Gateway", "description": "Accept verified online payments.", "aliases": {"payment gateway", "gateway", "online"}},
    "pay_at_cafe": {
        "display_name": "Pay in Cafe",
        "description": "Customers can pay directly at your cafe (cash/card/UPI).",
        "aliases": {"pay_at_cafe", "pay at cafe", "pay in cafe", "pay_in_cafe"},
    },
    "hash_global_pass": {
        "display_name": "Hash Global Pass",
        "description": "Accept Hash global pass payments across partnered cafes.",
        "aliases": {"hash_global_pass", "hash global pass", "hash", "hash pass"},
    },
    "cafe_specific_pass": {
        "display_name": "Cafe Specific Pass",
        "description": "Accept passes issued for this cafe.",
        "aliases": {"cafe_specific_pass", "cafe specific pass", "vendor pass"},
    },
}


def _normalize_payment_method_name(name):
    if not name:
        return None
    cleaned = str(name).strip().lower().replace("-", " ").replace("_", " ")
    for key, meta in PAYMENT_METHOD_DEFINITIONS.items():
        if cleaned == key.replace("_", " ") or cleaned in meta["aliases"]:
            return key
    return None


def _ensure_payment_method_catalog():
    from sqlalchemy.dialects.postgresql import insert
    for key in PAYMENT_METHOD_DEFINITIONS:
        db.session.execute(insert(PaymentMethod).values(method_name=key).on_conflict_do_nothing(index_elements=['method_name']))


def _method_ids_for_canonical(canonical_name):
    methods = PaymentMethod.query.all()
    return [
        method.pay_method_id
        for method in methods
        if _normalize_payment_method_name(method.method_name) == canonical_name
    ]


def _set_vendor_payment_method_state(vendor_id, canonical_name, enabled):
    method_ids = _method_ids_for_canonical(canonical_name)
    if not method_ids:
        return False

    existing_rows = PaymentVendorMap.query.filter(
        PaymentVendorMap.vendor_id == vendor_id,
        PaymentVendorMap.pay_method_id.in_(method_ids),
    ).all()
    canonical_method = PaymentMethod.query.filter_by(method_name=canonical_name).first()
    keep = next((row for row in existing_rows if enabled and canonical_method and row.pay_method_id == canonical_method.pay_method_id), None)
    for row in existing_rows:
        if row is not keep:
            db.session.delete(row)
    db.session.flush()
    if enabled and keep is None:
        db.session.add(PaymentVendorMap(vendor_id=vendor_id, pay_method_id=canonical_method.pay_method_id))
    changed = bool(existing_rows) != enabled or len(existing_rows) > 1

    return changed


def _sync_cafe_specific_pass_payment_method(vendor_id):
    # Cafe acceptance is an explicit choice; catalog edits must not override it.
    return False


def _build_payment_method_response(vendor_id):
    _ensure_payment_method_catalog()
    methods = PaymentMethod.query.all()
    enabled_ids = {
        row.pay_method_id
        for row in PaymentVendorMap.query.filter_by(vendor_id=vendor_id).all()
    }

    rows = []
    for method in methods:
        canonical = _normalize_payment_method_name(method.method_name)
        if canonical not in PAYMENT_METHOD_DEFINITIONS:
            continue
        rows.append(
            {
                "pay_method_id": method.pay_method_id,
                "canonical_name": canonical,
                "is_enabled": method.pay_method_id in enabled_ids,
            }
        )

    by_canonical = {}
    for row in rows:
        canonical = row["canonical_name"]
        existing = by_canonical.get(canonical)
        if existing is None or (
            row["is_enabled"] and not existing["is_enabled"]
        ) or (row["is_enabled"] == existing["is_enabled"] and row["pay_method_id"] < existing["pay_method_id"]):
            by_canonical[canonical] = row

    response_rows = []
    for canonical_name in PAYMENT_METHOD_DEFINITIONS:
        row = by_canonical.get(canonical_name)
        if row is None:
            canonical_method = PaymentMethod.query.filter_by(method_name=canonical_name).first()
            if canonical_method is None:
                continue
            row = {
                "pay_method_id": canonical_method.pay_method_id,
                "canonical_name": canonical_name,
                "is_enabled": False,
            }
        meta = PAYMENT_METHOD_DEFINITIONS[canonical_name]
        response_rows.append(
            {
                "pay_method_id": row["pay_method_id"],
                "method_name": canonical_name,
                "display_name": meta["display_name"],
                "description": meta["description"],
                "is_enabled": row["is_enabled"],
                "is_auto_managed": False,
            }
        )
    return response_rows


@dashboard_service.route('/vendor/<int:vendor_id>/paymentMethods', methods=['GET'])
def get_all_payment_methods_for_vendor(vendor_id):
    """Get supported payment methods and vendor enablement state."""
    try:
        vendor = Vendor.query.get(vendor_id)
        if not vendor:
            return jsonify({'success': False, 'error': 'Vendor not found'}), 404

        _ensure_payment_method_catalog()
        db.session.commit()

        methods_data = _build_payment_method_response(vendor_id)
        enabled_count = sum(1 for method in methods_data if method.get("is_enabled"))

        response = jsonify({
            'success': True,
            'vendor_id': vendor_id,
            'payment_methods': methods_data,
            'enabled_payment_methods': [method['method_name'] for method in methods_data if method['is_enabled']],
            'total_available_methods': len(methods_data),
            'vendor_enabled_methods': enabled_count,
        })
        response.headers['Cache-Control'] = 'no-store'
        return response, 200
    except Exception as e:
        current_app.logger.error(f"Error fetching payment methods for vendor {vendor_id}: {str(e)}")
        return jsonify({'success': False, 'error': str(e)}), 500


@dashboard_service.route('/vendor/<int:vendor_id>/paymentMethods/toggle', methods=['POST'])
def toggle_payment_method_for_vendor(vendor_id):
    """Toggle manually managed payment methods for vendor."""
    try:
        from flask_jwt_extended import verify_jwt_in_request
        from app.controllers.cafe_wallet_controller import staff_actor
        verify_jwt_in_request()
        staff_actor(vendor_id, 'account.manage')
        data = request.get_json() or {}
        if not isinstance(data, dict):
            return jsonify(success=False, error='A JSON object is required'), 400
        pay_method_id = data.get('pay_method_id')
        if pay_method_id is None:
            return jsonify({'success': False, 'error': 'pay_method_id is required'}), 400

        vendor = Vendor.query.filter_by(id=vendor_id).with_for_update().first()
        if not vendor:
            return jsonify({'success': False, 'error': 'Vendor not found'}), 404

        payment_method = PaymentMethod.query.get(pay_method_id)
        if not payment_method:
            return jsonify({'success': False, 'error': 'Payment method not found'}), 404

        canonical_name = _normalize_payment_method_name(payment_method.method_name)
        if canonical_name not in PAYMENT_METHOD_DEFINITIONS:
            return jsonify({'success': False, 'error': 'Unsupported payment method'}), 400

        _ensure_payment_method_catalog()
        selected_ids = _method_ids_for_canonical(canonical_name)
        current_enabled = PaymentVendorMap.query.filter(
            PaymentVendorMap.vendor_id == vendor_id,
            PaymentVendorMap.pay_method_id.in_(selected_ids),
        ).first() is not None

        next_enabled = data.get('is_enabled', not current_enabled)
        if type(next_enabled) is not bool:
            return jsonify(success=False, error='is_enabled must be boolean'), 400
        _set_vendor_payment_method_state(vendor_id, canonical_name, next_enabled)
        _sync_cafe_specific_pass_payment_method(vendor_id)
        db.session.commit()

        meta = PAYMENT_METHOD_DEFINITIONS[canonical_name]
        action = 'enabled' if next_enabled else 'disabled'
        canonical_method = PaymentMethod.query.filter_by(method_name=canonical_name).first()

        return jsonify({
            'success': True,
            'message': f'{meta["display_name"]} {action} successfully',
            'data': {
                'vendor_id': vendor_id,
                'pay_method_id': canonical_method.pay_method_id if canonical_method else pay_method_id,
                'method_name': canonical_name,
                'display_name': meta["display_name"],
                'is_enabled': next_enabled,
                'action': action
            }
        }), 200
    except Exception as e:
        from app.services.cafe_wallet_service import CafeError
        if isinstance(e, CafeError):
            db.session.rollback()
            return jsonify(success=False, error=e.message), e.status
        from flask_jwt_extended.exceptions import JWTExtendedException
        from jwt import InvalidTokenError
        if isinstance(e, (JWTExtendedException, InvalidTokenError)):
            return jsonify(success=False, error='Unlock your staff session again'), 401
        db.session.rollback()
        current_app.logger.error(f"Error toggling payment method for vendor {vendor_id}: {str(e)}")
        return jsonify({'success': False, 'error': str(e)}), 500


@dashboard_service.route('/vendor/<int:vendor_id>/payment-methods/stats', methods=['GET'])
def get_payment_method_stats(vendor_id):
    """Get payment method usage statistics for vendor."""
    try:
        methods = _build_payment_method_response(vendor_id)
        tx_rows = db.session.query(
            Transaction.mode_of_payment,
            Transaction.payment_use_case,
            func.count(Transaction.id).label('count'),
            func.sum(Transaction.amount).label('total_amount')
        ).filter(Transaction.vendor_id == vendor_id).group_by(Transaction.mode_of_payment, Transaction.payment_use_case).all()

        tx_count_by_mode = {}
        tx_amount_by_mode = {}
        for row in tx_rows:
            mode = _normalize_payment_method_name(row.payment_use_case) or _normalize_payment_method_name(row.mode_of_payment)
            if mode is None and str(row.mode_of_payment).lower() in {'cash', 'card', 'upi'}:
                mode = 'pay_at_cafe'
            if mode:
                tx_count_by_mode[mode] = tx_count_by_mode.get(mode, 0) + int(row.count or 0)
                tx_amount_by_mode[mode] = tx_amount_by_mode.get(mode, 0) + float(row.total_amount or 0)

        stats = []
        for method in methods:
            mode_key = method["method_name"]
            usage_count = tx_count_by_mode.get(mode_key, 0)
            total_revenue = tx_amount_by_mode.get(mode_key, 0.0)

            stats.append({
                'pay_method_id': method["pay_method_id"],
                'method_name': method["method_name"],
                'display_name': method["display_name"],
                'usage_count': usage_count,
                'total_revenue': total_revenue,
                'is_enabled': method["is_enabled"],
            })

        return jsonify({
            'success': True,
            'vendor_id': vendor_id,
            'payment_method_stats': stats,
            'total_enabled_methods': sum(1 for method in stats if method.get("is_enabled")),
        }), 200
    except Exception as e:
        current_app.logger.error(f"Error fetching payment method stats for vendor {vendor_id}: {str(e)}")
        return jsonify({'error': str(e)}), 500

@dashboard_service.route('/booking/<int:booking_id>/details', methods=['GET'])
def get_booking_details(booking_id):
    """Get detailed booking information including extra services/meals"""
    try:
        from app.models.bookingSquadMember import BookingSquadMember

        # Get the booking
        booking = Booking.query.filter_by(id=booking_id).first()
        
        if not booking:
            return jsonify({"success": False, "error": "Booking not found"}), 404

        from app.middleware.rbac_guard import refuse_other_cafes
        game = db.session.get(AvailableGame, booking.game_id)
        refusal = refuse_other_cafes(game.vendor_id if game else None)
        if refusal:
            return refusal
        
        # Get user details
        user = User.query.filter_by(id=booking.user_id).first()
        
        # Get extra services for this booking
        extra_services = []
        booking_extra_services = BookingExtraService.query.filter_by(booking_id=booking_id).all()
        squad_members = (
            BookingSquadMember.query
            .filter_by(booking_id=booking_id)
            .order_by(BookingSquadMember.member_position.asc())
            .all()
        )
        
        returned = _returned_quantities([extra.id for extra in booking_extra_services])
        for extra in booking_extra_services:
            # Get menu item details
            menu_item = ExtraServiceMenu.query.filter_by(id=extra.menu_item_id).first()
            if menu_item:
                # Get category details
                category = ExtraServiceCategory.query.filter_by(id=menu_item.category_id).first()
                
                extra_detail = {
                    "id": extra.id,
                    "menu_item_id": extra.menu_item_id,
                    "menu_item_name": menu_item.name,
                    "category_name": category.name if category else "Unknown",
                    "quantity": extra.quantity,
                    "unit_price": float(extra.unit_price),
                    "total_price": float(extra.total_price),
                    # quantity/total_price are what was kept; this many were handed back.
                    "returned_quantity": returned.get(extra.id, 0),
                }
                extra_services.append(extra_detail)
        
        # Prepare response
        result = {
            "booking": {
                "id": booking.id,
                "user_id": booking.user_id,
                "username": user.name if user else "Unknown",
                "game_id": booking.game_id,
                "slot_id": booking.slot_id,
                "status": booking.status,
                "squad_details": booking.squad_details or {},
                "squad_members": [
                    {
                        "id": member.id,
                        "member_user_id": member.member_user_id,
                        "member_position": member.member_position,
                        "is_captain": member.is_captain,
                        "name": member.name_snapshot,
                        "name_snapshot": member.name_snapshot,
                        "phone": member.phone_snapshot,
                        "phone_snapshot": member.phone_snapshot,
                    }
                    for member in squad_members
                ],
               
                "extra_services": extra_services
            }
        }
        
        return jsonify({
            "success": True,
            **result
        }), 200
        
    except Exception as e:
        current_app.logger.error(f"Error fetching booking details for booking_id {booking_id}: {str(e)}")
        return jsonify({"success": False, "error": str(e)}), 500


# app/routes.py - Pass Management Routes

@dashboard_service.route('/vendor/<int:vendor_id>/passes', methods=['GET'])
def get_vendor_passes(vendor_id):
    """Get vendor passes grouped for frontend (hour/date based)."""
    try:
        include_inactive = _parse_bool_flag(request.args.get("include_inactive"), default=False)
        cache_key = (int(vendor_id), bool(include_inactive))
        now_ts = time.time()

        with _vendor_passes_cache_lock:
            cached = _vendor_passes_cache.get(cache_key)
            if cached and cached.get("expires_at", 0) > now_ts:
                return jsonify(cached["payload"]), 200

        if not _vendor_exists(vendor_id):
            return jsonify({'success': False, 'error': 'Vendor not found'}), 404

        rows = db.session.execute(
            text(
                """
                SELECT
                    cp.id,
                    cp.vendor_id,
                    cp.pass_type_id,
                    cp.name,
                    cp.price,
                    cp.description,
                    cp.is_active,
                    cp.pass_mode,
                    cp.days_valid,
                    cp.total_hours,
                    cp.hour_calculation_mode,
                    cp.hours_per_slot,
                    pt.name AS pass_type
                FROM cafe_passes cp
                LEFT JOIN pass_types pt ON pt.id = cp.pass_type_id
                WHERE cp.vendor_id = :vendor_id
                  AND (:include_inactive = TRUE OR cp.is_active = TRUE)
                ORDER BY cp.id DESC
                """
            ),
            {"vendor_id": int(vendor_id), "include_inactive": bool(include_inactive)},
        ).fetchall()

        serialized_passes = []
        for row in rows:
            m = getattr(row, "_mapping", row)
            serialized_passes.append({
                "id": int(m["id"]),
                "vendor_id": int(m["vendor_id"]) if m["vendor_id"] is not None else None,
                "pass_type_id": int(m["pass_type_id"]) if m["pass_type_id"] is not None else None,
                "name": m["name"],
                "price": float(m["price"]) if m["price"] is not None else None,
                "description": m["description"],
                "is_active": bool(m["is_active"]),
                "pass_mode": m["pass_mode"],
                "days_valid": int(m["days_valid"]) if m["days_valid"] is not None else None,
                "total_hours": float(m["total_hours"]) if m["total_hours"] is not None else None,
                "hour_calculation_mode": m["hour_calculation_mode"],
                "hours_per_slot": float(m["hours_per_slot"]) if m["hours_per_slot"] is not None else None,
                "pass_type": m["pass_type"],
            })

        hour_based_passes = [p for p in serialized_passes if str(p.get("pass_mode") or "").strip().lower() == "hour_based"]
        date_based_passes = [p for p in serialized_passes if str(p.get("pass_mode") or "").strip().lower() != "hour_based"]

        payload = {
            'success': True,
            'vendor_id': vendor_id,
            'include_inactive': include_inactive,
            'hour_based_passes': hour_based_passes,
            'date_based_passes': date_based_passes,
            'passes': serialized_passes,
            'all_passes': serialized_passes,  # backward compatible alias
            'counts': {
                'hour_based': len(hour_based_passes),
                'date_based': len(date_based_passes),
                'total': len(serialized_passes),
            },
        }

        with _vendor_passes_cache_lock:
            _vendor_passes_cache[cache_key] = {
                "payload": payload,
                "expires_at": now_ts + max(VENDOR_PASSES_CACHE_TTL_SEC, 1),
            }

        return jsonify(payload), 200
    except Exception as e:
        current_app.logger.error(f"Error fetching passes for vendor {vendor_id}: {str(e)}")
        return jsonify({'success': False, 'error': str(e)}), 500


@dashboard_service.route('/vendor/<int:vendor_id>/passes/by-mode', methods=['GET'])
def get_vendor_passes_by_mode(vendor_id):
    """Backward-compatible alias of /vendor/<vendor_id>/passes."""
    return get_vendor_passes(vendor_id)


def _normalize_pass_type_id(value):
    """Accept an optional integer ID, including blank form selections."""
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        if not value.isascii() or not value.isdecimal():
            raise ValueError('pass_type_id must be a positive integer or blank')
        value = int(value)
    if type(value) is not int or not 1 <= value <= 2147483647:
        raise ValueError('pass_type_id must be a positive integer or blank')
    return value


def _pass_field_problem(data, hour_based):
    """The first invalid pass field in data (only the keys present), or None. Same rules as the dashboard form."""
    try:
        if 'name' in data:
            fv.name(data.get('name'), label='Pass name', max_len=80)
        if 'price' in data:
            fv.money(data.get('price'), label='Price', allow_zero=False)
        if 'days_valid' in data:
            fv.whole(data.get('days_valid'), label='Validity (days)', minimum=1, maximum=3650)
        if 'description' in data and data.get('description') is not None:
            fv.text(data.get('description'), label='Description', max_len=300)
        if hour_based and 'total_hours' in data:
            hours = fv.money(data.get('total_hours'), label='Total hours', allow_zero=False, maximum=fv.Decimal('2000'))
            if hours is None:
                raise fv.FieldInvalid('Total hours is required')
    except fv.FieldInvalid as err:
        return str(err)
    return None


@dashboard_service.route('/vendor/<int:vendor_id>/passes', methods=['POST'])  # ✅ FIXED: Removed /create
def create_vendor_pass(vendor_id):
    """Create new pass (date-based or hour-based)"""
    try:
        from app.models.passModels import CafePass, PassType
        
        data = request.get_json(silent=True) or {}
        
        # Validate required fields for BOTH types
        required = ['name', 'price', 'pass_mode', 'days_valid']  # ✅ days_valid required for both
        if not all(k in data for k in required):
            return jsonify({'error': 'Missing required fields: name, price, pass_mode, days_valid'}), 400
        
        pass_mode = data['pass_mode']
        if pass_mode not in ['date_based', 'hour_based']:
            return jsonify({'error': 'Invalid pass_mode. Must be date_based or hour_based'}), 400
        problem = _pass_field_problem(data, pass_mode == 'hour_based')
        if problem:
            return jsonify({'error': problem}), 400
        
        # Validate hour-based specific fields
        hour_calculation_mode = None
        if pass_mode == 'hour_based':
            # Keep backward compatibility: if frontend/client does not send mode, default to actual_duration.
            if 'total_hours' not in data:
                return jsonify({'error': 'total_hours required for hour_based pass'}), 400

            hour_calculation_mode = data.get('hour_calculation_mode') or 'actual_duration'
            if hour_calculation_mode not in ['actual_duration', 'vendor_config']:
                return jsonify({'error': 'hour_calculation_mode must be actual_duration or vendor_config'}), 400

            if hour_calculation_mode == 'vendor_config' and 'hours_per_slot' not in data:
                return jsonify({'error': 'hours_per_slot required when hour_calculation_mode is vendor_config'}), 400
        
        # Create pass
        new_pass = CafePass(
            vendor_id=vendor_id,
            pass_type_id=_normalize_pass_type_id(data.get('pass_type_id')),
            name=data['name'],
            price=float(data['price']),
            description=data.get('description'),
            pc_only=data.get('pc_only') is True,
            pass_mode=pass_mode,
            days_valid=int(data['days_valid']),  # ✅ Always required
            total_hours=float(data['total_hours']) if data.get('total_hours') else None,
            hour_calculation_mode=hour_calculation_mode,
            hours_per_slot=float(data['hours_per_slot']) if data.get('hours_per_slot') else None,
            is_active=True
        )
        
        db.session.add(new_pass)
        db.session.flush()
        _sync_cafe_specific_pass_payment_method(vendor_id)
        db.session.commit()
        _invalidate_vendor_caches(vendor_id)
        try:
            socketio.emit("passes_updated", {"vendor_id": vendor_id}, room=f"vendor_{vendor_id}")
        except Exception:
            current_app.logger.warning("passes_updated emit failed for vendor %s", vendor_id)
        
        current_app.logger.info(f"Pass created: {new_pass.name} (ID: {new_pass.id}) for vendor {vendor_id}")
        
        return jsonify({
            'success': True,
            'message': 'Pass created successfully',
            'pass': new_pass.to_dict()
        }), 201
        
    except ValueError as ve:
        db.session.rollback()
        return jsonify({'error': f'Invalid data format: {str(ve)}'}), 400
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error creating pass for vendor {vendor_id}: {str(e)}")
        return jsonify({'error': f'Failed to create pass: {str(e)}'}), 500


@dashboard_service.route('/vendor/<int:vendor_id>/passes/<int:pass_id>', methods=['PUT'])
def update_vendor_pass(vendor_id, pass_id):
    """Update existing pass"""
    try:
        from app.models.passModels import CafePass
        
        cafe_pass = CafePass.query.filter_by(id=pass_id, vendor_id=vendor_id).first()
        if not cafe_pass:
            return jsonify({'error': 'Pass not found'}), 404
        
        data = request.get_json(silent=True) or {}
        problem = _pass_field_problem(data, cafe_pass.pass_mode == 'hour_based')
        if problem:
            return jsonify({'error': problem}), 400
        
        # Update common fields
        if 'name' in data:
            cafe_pass.name = " ".join(str(data['name']).split())
        if 'price' in data:
            cafe_pass.price = float(data['price'])
        if 'description' in data:
            cafe_pass.description = data['description']
        if 'is_active' in data:
            cafe_pass.is_active = bool(data['is_active'])
        if 'days_valid' in data:  # ✅ Can update for both types
            cafe_pass.days_valid = int(data['days_valid'])
        if 'pass_type_id' in data:
            cafe_pass.pass_type_id = _normalize_pass_type_id(data['pass_type_id'])
        
        # Mode-specific updates
        if cafe_pass.pass_mode == 'hour_based':
            # Backfill for older records that were created before hour_calculation_mode enforcement.
            if not cafe_pass.hour_calculation_mode:
                cafe_pass.hour_calculation_mode = 'actual_duration'
            if 'total_hours' in data:
                cafe_pass.total_hours = float(data['total_hours'])
            if 'hour_calculation_mode' in data:
                if data['hour_calculation_mode'] not in ['actual_duration', 'vendor_config']:
                    return jsonify({'error': 'Invalid hour_calculation_mode'}), 400
                cafe_pass.hour_calculation_mode = data['hour_calculation_mode']
            if 'hours_per_slot' in data:
                cafe_pass.hours_per_slot = float(data['hours_per_slot']) if data['hours_per_slot'] else None
        
        db.session.flush()
        _sync_cafe_specific_pass_payment_method(vendor_id)
        db.session.commit()
        _invalidate_vendor_caches(vendor_id)
        try:
            socketio.emit("passes_updated", {"vendor_id": vendor_id}, room=f"vendor_{vendor_id}")
        except Exception:
            current_app.logger.warning("passes_updated emit failed for vendor %s", vendor_id)
        
        current_app.logger.info(f"Pass updated: {cafe_pass.name} (ID: {pass_id})")
        
        return jsonify({
            'success': True,
            'message': 'Pass updated successfully',
            'pass': cafe_pass.to_dict()
        }), 200
        
    except ValueError as ve:
        db.session.rollback()
        return jsonify({'error': f'Invalid data format: {str(ve)}'}), 400
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error updating pass {pass_id}: {str(e)}")
        return jsonify({'error': f'Failed to update pass: {str(e)}'}), 500


@dashboard_service.route('/vendor/<int:vendor_id>/passes/<int:pass_id>', methods=['DELETE'])
def delete_vendor_pass(vendor_id, pass_id):
    """Deactivate a pass (soft delete)"""
    try:
        from app.models.passModels import CafePass
        
        cafe_pass = CafePass.query.filter_by(id=pass_id, vendor_id=vendor_id).first()
        if not cafe_pass:
            return jsonify({'error': 'Pass not found'}), 404
        
        cafe_pass.is_active = False
        db.session.flush()
        _sync_cafe_specific_pass_payment_method(vendor_id)
        db.session.commit()
        _invalidate_vendor_caches(vendor_id)
        try:
            socketio.emit("passes_updated", {"vendor_id": vendor_id}, room=f"vendor_{vendor_id}")
        except Exception:
            current_app.logger.warning("passes_updated emit failed for vendor %s", vendor_id)
        
        current_app.logger.info(f"Pass deactivated: {cafe_pass.name} (ID: {pass_id})")
        
        return jsonify({
            'success': True,
            'message': 'Pass deactivated successfully'
        }), 200
        
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error deactivating pass {pass_id}: {str(e)}")
        return jsonify({'error': f'Failed to deactivate pass: {str(e)}'}), 500
