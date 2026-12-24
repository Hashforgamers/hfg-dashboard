from flask import Blueprint, Response, request, jsonify, current_app
from flask_jwt_extended import jwt_required
from datetime import datetime, time, timedelta, timezone

from app.services.subscription_service import (
    get_active_subscription, 
    change_subscription, 
    provision_default_subscription, 
    get_vendor_pc_limit,
    create_subscription,
    renew_subscription,
    is_subscription_active,
    get_package_price,  # ✅ ADD THIS
    get_package_price_for_cycle,
    normalize_billing_cycle,
)
from app.services.razorpay_service import (
    create_order,
    verify_payment_signature,
    get_payment_details,
    get_order_payments,
    get_order_details,
)
from app.models.package import Package
from app.services.demo_mode import is_demo_vendor
from app.services.subscription_commerce import terms
from app.extension.extensions import db  # ✅ ADD THIS
from sqlalchemy.exc import IntegrityError


bp_subs = Blueprint('subscriptions', __name__)
IST = timezone(timedelta(hours=5, minutes=30))

ALLOWED_BILLING_CYCLES = {"monthly", "quarterly", "yearly"}

@bp_subs.before_request
def authorize_subscription():
    if request.method == 'OPTIONS': return
    from app.controllers.package_controller import _admin_authorized
    from app.services.kiosk_security import vendor_identity, bearer_token, KioskError
    admin_only = request.endpoint in {'subscriptions.change', 'subscriptions.provision_default', 'subscriptions.debug_force_expire'}
    if _admin_authorized(): return
    if admin_only: return jsonify(error='Hash administrator authorization required'),403
    try:
        identity=vendor_identity(bearer_token(), 'dashboard.view' if request.endpoint == 'subscriptions.check_subscription_status' else 'subscription.manage')
        if identity['vendor_id'] != request.view_args.get('vendor_id'): raise KioskError('vendor_mismatch',403)
    except KioskError as error:
        return jsonify(error=error.error_code),error.code



def _parse_period_datetime(value, *, end_of_day=False):
    if value in (None, ""):
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        if len(raw) == 10:
            day = datetime.fromisoformat(raw).date()
            # A plan "to 22 Jan" ends when that day ends in India, not at 5:30 AM on the 23rd.
            parsed = datetime.combine(day, time(23, 59, 59), IST) if end_of_day else datetime.combine(day, time.min)
        else:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("period_start and period_end must be valid ISO date or datetime values")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _invoice_number(subscription_id: int) -> str:
    return f"HFG-SUB-{int(subscription_id):06d}"


def _subscription_status_snapshot(sub):
    if not sub:
        return None
    return {
        "id": sub.id,
        "status": sub.status.value,
        "period_start": sub.current_period_start.isoformat() if sub.current_period_start else None,
        "period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
        "external_ref": sub.external_ref,
        "package": {
            "id": sub.package.id if sub.package else None,
            "code": terms(sub)["package_code"] if sub.package else None,
            "name": terms(sub)["package_name"] if sub.package else None,
            "pc_limit": terms(sub)["pc_limit"] if sub.package else None,
        },
    }


def _plan_notice(vendor_id, sub):
    """The dashboard polls /status to decide its lock, so a notice must never break it."""
    from app.services.subscription_commerce import plan_notice
    try:
        return plan_notice(vendor_id, sub)
    except Exception:
        current_app.logger.exception("Plan notice unavailable for vendor %s", vendor_id)
        db.session.rollback()
        return None


@bp_subs.post('/plan-choice')
def choose_to_keep_plan(vendor_id):
    """The cafe answers the "your plan is no longer sold" question by staying on it."""
    from app.services import subscription_commerce as commerce
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get('choice') != 'keep':
        return jsonify(error='choice must be "keep". To move, buy one of the current plans.'), 400
    try:
        commerce.lock_vendor(vendor_id)
        return jsonify(plan_notice=commerce.keep_plan(vendor_id))
    except ValueError as error:
        db.session.rollback()
        return jsonify(error=str(error)), 400


@bp_subs.get('/')
def get_subscription(vendor_id):
    """Get current subscription status for vendor"""
    from app.services.subscription_commerce import paid_through, live_mandate, next_amount
    from app.services import subscription_discount as discounts
    from app.services import subscription_autopay

    def autopay_view(vid):
        try:
            return subscription_autopay.public(live_mandate(vid) or subscription_autopay.latest(vid))
        except Exception:  # autopay tables not migrated yet
            current_app.logger.exception("Autopay status unavailable for vendor %s", vid)
            db.session.rollback()
            return None

    from app.services.subscription_commerce import renewable_legacy
    from app.controllers.package_controller import public_package
    sub = get_active_subscription(vendor_id)
    # A retired plan is hidden from the public list; only cafes that hold it still see it.
    demo = is_demo_vendor(vendor_id)
    kept = None if demo else renewable_legacy(vendor_id, sub)
    legacy_plan = public_package(kept) if kept else None
    discount = discounts.public(discounts.current(vendor_id))
    if not sub:
        return jsonify({"status": "none", "has_active": demo, "demo_access": demo, "discount": discount, "autopay": autopay_view(vendor_id), "legacy_plan": legacy_plan}), 200
    
    is_active, _ = is_subscription_active(vendor_id)
    from app.services.subscription_commerce import terms
    purchased=terms(sub)
    from app.services.link_service import count_active_links
    linked=count_active_links(vendor_id)
    
    return jsonify({
        "status": sub.status.value,
        "has_active": is_active,
        "demo_access": demo,
        "package": {
            "id": sub.package.id,
            "code": terms(sub)["package_code"],
            "name": terms(sub)["package_name"],
            "pc_limit": purchased["pc_limit"],
            "price": float(sub.package.features.get('price_inr', 0))
        },
        "pc_limit": purchased["pc_limit"],
        "period_start": sub.current_period_start.isoformat(),
        "period_end": sub.current_period_end.isoformat(),
        "amount_paid": float(sub.unit_amount),
        "commercial_terms": purchased,
        "legacy_plan": legacy_plan,
        "active_links": linked,
        "remaining_capacity": max(0,purchased["pc_limit"]-linked),
        "paid_through": paid_through(sub).isoformat(),
        "autopay": autopay_view(vendor_id),
        "next_amount_paise": next_amount(sub),
        "discount": discount,
    }), 200


@bp_subs.get('/status')
def check_subscription_status(vendor_id):
    """Check if vendor subscription is active (for dashboard lock)"""
    is_active, sub = is_subscription_active(vendor_id)
    demo = is_demo_vendor(vendor_id)
    now_utc = datetime.utcnow()

    # Latest subscription snapshot helps debug "paid but still inactive".
    from app.models.subscription import Subscription
    latest_sub = (
        Subscription.query
        .filter(Subscription.vendor_id == vendor_id)
        .order_by(Subscription.created_at.desc())
        .first()
    )

    from app.services.subscription_commerce import FEATURES, terms
    payload = {
        "entitlements": list(FEATURES) if demo else terms(sub)["entitlements"] if sub else [],
        # Every feature this server can switch on or off, so the dashboard never locks one it does not know.
        "gated_features": list(FEATURES),
        "demo_access": demo,
        "is_active": is_active,
        "locked": not is_active,
        "message": "Subscription expired. Please renew to continue." if not is_active else "Active",
        "server_time_utc": now_utc.isoformat() + "Z",
        "active_subscription": _subscription_status_snapshot(sub),
        "latest_subscription": _subscription_status_snapshot(latest_sub),
        "plan_notice": None if demo else _plan_notice(vendor_id, sub),
    }
    return jsonify(payload), 200


@bp_subs.post('/provision-default')
def provision_default(vendor_id):
    """Provision default subscription for new vendor"""
    try:
        provision_default_subscription(vendor_id)
        return jsonify({"ok": True}), 201
    except Exception as exc:
        current_app.logger.error("Provision default subscription failed for vendor %s: %s", vendor_id, exc, exc_info=True)
        return jsonify({"ok": False, "error": "Failed to provision default subscription", "details": str(exc)}), 500


@bp_subs.post('/change')
def change(vendor_id):
    """Change subscription package (admin use)"""
    try:
        data = request.get_json(silent=True) or {}
        pkg = (data.get('package_code') or '').strip().lower()
        if not pkg:
            return jsonify({"ok": False, "error": "package_code is required"}), 400
        immediate = data.get('immediate', True)
        if isinstance(immediate, str):
            immediate = immediate.strip().lower() not in {"0", "false", "no", "off"}
        unit_amount = data.get('unit_amount', 0)
        period_start = _parse_period_datetime(data.get('period_start'))
        period_end = _parse_period_datetime(data.get('period_end'), end_of_day=True)
        external_ref = (data.get('external_ref') or data.get('changed_by') or data.get('sent_by') or 'super_admin_dashboard')
        res = change_subscription(
            vendor_id,
            pkg,
            immediate=immediate,
            unit_amount=unit_amount,
            period_start=period_start,
            period_end=period_end,
            external_ref=str(external_ref).strip()[:64],
        )
        is_active, active_sub = is_subscription_active(vendor_id)
        return jsonify({
            "ok": True,
            "new_package": res.package.code,
            "period_start": res.current_period_start.isoformat(),
            "period_end": res.current_period_end.isoformat(),
            "external_ref": res.external_ref,
            "is_active": is_active,
            "locked": not is_active,
            "active_subscription": _subscription_status_snapshot(active_sub),
        }), 200
    except ValueError as ve:
        return jsonify({"ok": False, "error": str(ve)}), 400
    except Exception as exc:
        current_app.logger.error("Subscription change failed for vendor %s: %s", vendor_id, exc, exc_info=True)
        return jsonify({"ok": False, "error": "Failed to change subscription", "details": str(exc)}), 500


@bp_subs.get('/limit')
def get_limit(vendor_id):
    """Get PC limit for vendor"""
    return jsonify({"pc_limit": get_vendor_pc_limit(vendor_id)}), 200


# 🆕 RAZORPAY PAYMENT ENDPOINTS

@bp_subs.post('/create-order')
def create_payment_order(vendor_id):
    """Create Razorpay order for subscription purchase"""
    return jsonify(error='Review an invoice preview before paying', preview_url=f'/api/vendors/{vendor_id}/subscription/preview'), 409


@bp_subs.post('/verify-payment')
def verify_and_activate(vendor_id):
    """
    Verify Razorpay payment signature and activate subscription
    
    Request body:
    {
        "razorpay_order_id": "order_xxx",
        "razorpay_payment_id": "pay_xxx",
        "razorpay_signature": "signature_xxx",
        "package_code": "base",
        "action": "new" | "renew"
    }
    """
    try:
        data = request.get_json(silent=True) or {}
        
        order_id = data.get('razorpay_order_id')
        payment_id = data.get('razorpay_payment_id')
        signature = data.get('razorpay_signature')
        package_code = data.get('package_code')
        action = data.get('action', 'new')
        requested_cycle = normalize_billing_cycle(data.get('billing_cycle'))
        
        # Validate required fields
        if not all([order_id, payment_id, signature, package_code]):
            return jsonify({
                "error": "Missing required fields",
                "required": ["razorpay_order_id", "razorpay_payment_id", "razorpay_signature", "package_code"]
            }), 400
        
        # Verify payment signature.
        # Polling fallback uses a sentinel signature and verifies by order linkage + captured status.
        current_app.logger.info(f"Verifying payment for vendor {vendor_id}")
        if signature == "polled_payment":
            current_app.logger.info("Using polled payment verification path for vendor %s", vendor_id)
        else:
            is_valid = verify_payment_signature(order_id, payment_id, signature)
            if not is_valid:
                current_app.logger.error(f"Invalid payment signature for vendor {vendor_id}")
                return jsonify({
                    "error": "Payment verification failed",
                    "message": "Invalid payment signature. Please contact support."
                }), 400

        # Resolve billing-cycle + package from trusted order notes (source of truth).
        order_details = get_order_details(order_id)
        order_notes = order_details.get("notes", {}) if isinstance(order_details, dict) else {}
        if not isinstance(order_notes, dict):
            return jsonify({"error": "Invalid payment order metadata"}), 400
        if str(order_notes.get("vendor_id") or "") != str(vendor_id):
            return jsonify({"error": "Payment order belongs to another cafe"}), 400
        noted_action = str(order_notes.get("action") or "new")
        if noted_action not in {"new", "renew"}:
            return jsonify({"error": "Invalid payment order action"}), 400
        action = noted_action
        noted_package = str(order_notes.get("package_code") or "").strip().lower()
        noted_cycle = normalize_billing_cycle(order_notes.get("billing_cycle") or requested_cycle)
        if not noted_package or noted_package != str(package_code).strip().lower():
            return jsonify({
                "error": "Package mismatch",
                "message": "Package in payment order does not match request package."
            }), 400
        billing_cycle = noted_cycle if noted_cycle in ALLOWED_BILLING_CYCLES else "monthly"

        package = Package.query.filter_by(code=package_code, active=True).first()
        if not package:
            return jsonify({"error": "Invalid package code"}), 404

        expected_amount = get_package_price_for_cycle(package, billing_cycle)

        # Get payment details from Razorpay
        payment_details = get_payment_details(payment_id)
        amount_paid = payment_details['amount'] / 100  # Convert paise to rupees
        payment_status = payment_details.get('status')
        payment_order_id = payment_details.get('order_id')

        if payment_order_id != order_id:
            return jsonify({
                "error": "Payment does not match order",
                "message": "Order/payment mismatch detected"
            }), 400
        
        if payment_details.get("currency") != "INR" or order_details.get("currency") != "INR":
            return jsonify({"error": "Payment currency mismatch"}), 400

        if payment_status != 'captured':
            return jsonify({
                "error": "Payment not completed",
                "message": f"Payment status: {payment_status}"
            }), 400

        if int(payment_details["amount"]) != round(expected_amount * 100) or int(order_details.get("amount", -1)) != int(payment_details["amount"]):
            return jsonify({
                "error": "Amount mismatch",
                "message": f"Expected ₹{expected_amount:.2f} for {billing_cycle} plan but received ₹{float(amount_paid):.2f}"
            }), 400
        
        # Create or renew subscription
        if action == 'renew':
            subscription = renew_subscription(
                vendor_id=vendor_id,
                payment_amount=amount_paid,
                external_ref=payment_id,
                billing_cycle=billing_cycle,
            )
            message = "Subscription renewed successfully!"
        else:
            subscription = create_subscription(
                vendor_id=vendor_id,
                package_code=package_code,
                payment_amount=amount_paid,
                external_ref=payment_id,
                billing_cycle=billing_cycle,
            )
            message = "Subscription activated successfully!"
        
        current_app.logger.info(f"Subscription activated for vendor {vendor_id}: {subscription.id}")
        
        return jsonify({
            "success": True,
            "message": message,
            "subscription": {
                "id": subscription.id,
                "package_code": subscription.package.code,
                "package_name": subscription.package.name,
                "status": subscription.status.value,
                "pc_limit": subscription.package.pc_limit,
                "period_start": subscription.current_period_start.isoformat(),
                "period_end": subscription.current_period_end.isoformat(),
                "amount_paid": float(subscription.unit_amount),
                "billing_cycle": billing_cycle,
                "payment_id": payment_id
            }
        }), 200
        
    except ValueError as ve:
        current_app.logger.error(f"ValueError during payment verification: {str(ve)}")
        return jsonify({"error": str(ve)}), 400
    except IntegrityError as ie:
        db.session.rollback()
        # Idempotent fallback for concurrent duplicate verification requests.
        from app.models.subscription import Subscription
        existing = (Subscription.query
                    .filter_by(vendor_id=vendor_id, external_ref=payment_id)
                    .order_by(Subscription.created_at.desc())
                    .first())
        if existing:
            return jsonify({
                "success": True,
                "message": "Subscription already activated for this payment.",
                "subscription": {
                    "id": existing.id,
                    "package_code": existing.package.code,
                    "package_name": existing.package.name,
                    "status": existing.status.value,
                    "pc_limit": existing.package.pc_limit,
                    "period_start": existing.current_period_start.isoformat(),
                    "period_end": existing.current_period_end.isoformat(),
                    "amount_paid": float(existing.unit_amount),
                    "billing_cycle": billing_cycle,
                    "payment_id": payment_id
                }
            }), 200

        current_app.logger.error(f"IntegrityError during payment verification for vendor {vendor_id}: {str(ie)}")
        return jsonify({
            "error": "Payment verification failed",
            "message": "A conflicting subscription record exists. Please retry once.",
            "details": str(ie)
        }), 409
    except Exception as e:
        current_app.logger.error(f"Payment verification failed for vendor {vendor_id}: {str(e)}")
        payload = {
            "error": "Payment verification failed",
            "message": "An error occurred while processing your payment. Please contact support.",
        }
        if current_app.debug:
            payload["details"] = str(e)
        return jsonify(payload), 500


@bp_subs.get('/history')
def get_subscription_history(vendor_id):
    """Get subscription history for vendor"""
    from app.models.subscription import Subscription
    
    subscriptions = (Subscription.query
                     .filter_by(vendor_id=vendor_id)
                     .order_by(Subscription.created_at.desc())
                     .all())
    
    return jsonify({
        "subscriptions": [
            {
                "id": sub.id,
                "package": {
                    "code": terms(sub)["package_code"],
                    "name": terms(sub)["package_name"],
                    "pc_limit": terms(sub)["pc_limit"]
                },
                "status": sub.status.value,
                "period_start": sub.current_period_start.isoformat(),
                "period_end": sub.current_period_end.isoformat(),
                "amount_paid": float(sub.unit_amount),
                "payment_ref": sub.external_ref,
                "created_at": sub.created_at.isoformat(),
                "invoice_number": _invoice_number(sub.id),
                "invoice_url": f"/api/vendors/{vendor_id}/subscription/history/{sub.id}/invoice",
            }
            for sub in subscriptions
        ]
    }), 200


@bp_subs.get('/history/<int:subscription_id>/invoice')
def get_subscription_invoice(vendor_id: int, subscription_id: int):
    """Render a print-ready invoice for a subscription purchase."""
    from app.models.subscription import Subscription
    from html import escape

    sub = (
        Subscription.query
        .filter(Subscription.vendor_id == vendor_id, Subscription.id == subscription_id)
        .first()
    )
    if not sub:
        return jsonify({"error": "Invoice not found"}), 404

    from app.models.subscription_checkout import SubscriptionCheckout
    receipt=SubscriptionCheckout.query.filter_by(subscription_id=sub.id,state='paid').order_by(SubscriptionCheckout.paid_at.desc()).first()
    if receipt:
        from app.controllers.subscription_commerce_controller import invoice
        return invoice(vendor_id,receipt.id)
    billing_cycle = (sub.package.features or {}).get("billing_cycle", "custom")
    invoice_number = _invoice_number(sub.id)
    invoice_date = sub.created_at.strftime("%d %b %Y") if sub.created_at else "-"
    period_start = sub.current_period_start.strftime("%d %b %Y") if sub.current_period_start else "-"
    period_end = sub.current_period_end.strftime("%d %b %Y") if sub.current_period_end else "-"
    amount_paid = float(sub.unit_amount or 0)
    payment_ref = sub.external_ref or "N/A"

    html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Invoice {invoice_number}</title>
  <style>
    body {{ font-family: Arial, sans-serif; margin: 0; background: #f3f4f6; color: #111827; }}
    .wrap {{ max-width: 860px; margin: 24px auto; background: #fff; border: 1px solid #e5e7eb; border-radius: 12px; overflow: hidden; }}
    .head {{ background: #0f172a; color: #fff; padding: 20px 24px; }}
    .head h1 {{ margin: 0; font-size: 22px; }}
    .head p {{ margin: 6px 0 0 0; font-size: 13px; color: #cbd5e1; }}
    .grid {{ display: grid; grid-template-columns: repeat(2, minmax(0,1fr)); gap: 12px; padding: 20px 24px; }}
    .card {{ border: 1px solid #e5e7eb; border-radius: 10px; padding: 12px 14px; }}
    .label {{ font-size: 12px; color: #6b7280; text-transform: uppercase; letter-spacing: .05em; }}
    .value {{ margin-top: 4px; font-size: 14px; color: #111827; font-weight: 600; }}
    .total {{ margin: 0 24px 20px; border: 1px solid #d1fae5; background: #ecfdf5; border-radius: 10px; padding: 14px; }}
    .total strong {{ font-size: 24px; }}
    .foot {{ margin: 0 24px 24px; font-size: 12px; color: #6b7280; }}
    @media print {{ body {{ background: #fff; }} .wrap {{ margin: 0; border: 0; border-radius: 0; }} }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="head">
      <h1>Hash For Gamers - Subscription Invoice</h1>
      <p>Invoice #{invoice_number}</p>
    </div>
    <div class="grid">
      <div class="card"><div class="label">Vendor ID</div><div class="value">{vendor_id}</div></div>
      <div class="card"><div class="label">Invoice Date</div><div class="value">{invoice_date}</div></div>
      <div class="card"><div class="label">Plan</div><div class="value">{escape(terms(sub)["package_name"])}</div></div>
      <div class="card"><div class="label">Status</div><div class="value">{sub.status.value}</div></div>
      <div class="card"><div class="label">Billing Cycle</div><div class="value">{escape(str(billing_cycle))}</div></div>
      <div class="card"><div class="label">Payment Reference</div><div class="value">{escape(payment_ref)}</div></div>
      <div class="card"><div class="label">Period Start</div><div class="value">{period_start}</div></div>
      <div class="card"><div class="label">Period End</div><div class="value">{period_end}</div></div>
    </div>
    <div class="total">
      <div class="label">Total Paid</div>
      <strong>₹{amount_paid:.2f}</strong>
    </div>
    <div class="foot">
      This is a system-generated invoice for record keeping. For disputes contact support@hashforgamers.co.in.
    </div>
  </div>
</body>
</html>"""

    return Response(html, mimetype="text/html")


# 🔥 TEMPORARY DEBUG ENDPOINT - REMOVE IN PRODUCTION!
@bp_subs.post('/debug/force-expire')
def debug_force_expire(vendor_id):
    """Force expire subscription for testing - REMOVE IN PRODUCTION"""
    if not current_app.config.get("ENABLE_DEBUG_SUBSCRIPTION_ENDPOINTS", False):
        return jsonify({"error": "Not found"}), 404

    from datetime import timezone
    
    sub = get_active_subscription(vendor_id)
    if sub:
        sub.current_period_end = datetime(2026, 2, 7, tzinfo=timezone.utc)
        db.session.commit()  # ✅ Now db is imported
        current_app.logger.info(f"Debug: Force expired subscription for vendor {vendor_id}")
        return jsonify({"ok": True, "message": f"Subscription {sub.id} expired"})
    
    return jsonify({"error": "No active subscription"}), 404


@bp_subs.get('/check-payment/<order_id>')
def check_payment_status(vendor_id, order_id):
    """
    Check if a payment has been made for an order
    Used for QR code payments where callback might not fire
    """
    try:
        from app.services.razorpay_service import get_order_details
        
        current_app.logger.info(f"Checking payment status for order: {order_id}")
        
        # Get order details from Razorpay
        order = get_order_details(order_id)
        notes = order.get("notes") or {}
        if not isinstance(notes, dict) or str(notes.get("vendor_id") or "") != str(vendor_id):
            return jsonify({"error": "Payment order belongs to another cafe"}), 400

        current_app.logger.info(f"Order status: {order.get('status')}")
        
        # Check if order is paid
        if order.get('status') == 'paid':
            # Get attached payments and pick captured one.
            payment_id = None
            payments = get_order_payments(order_id)
            for p in payments:
                if p.get("status") == "captured":
                    payment_id = p.get("id")
                    break
            
            if payment_id:
                current_app.logger.info(f"Payment found: {payment_id}")
                
                return jsonify({
                    "paid": True,
                    "order_id": order_id,
                    "payment_id": payment_id,
                    "amount": order.get('amount', 0) / 100
                }), 200
        
        return jsonify({
            "paid": False,
            "order_id": order_id,
            "status": order.get('status')
        }), 200
        
    except Exception as e:
        current_app.logger.error(f"Error checking payment status: {str(e)}")
        payload = {
            "error": "Failed to check payment status",
        }
        if current_app.debug:
            payload["details"] = str(e)
        return jsonify(payload), 500
