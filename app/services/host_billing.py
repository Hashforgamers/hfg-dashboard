"""What hosts pay Hash through Razorpay: the verification fee, and a platform fee per tournament before it is published.

Entry fees, sponsors and prizes never pass through here. Players pay a college directly and hosts pay their own prizes, so
Hash only sells software. The platform fee is a fixed price by size and never a share of what players pay.
"""
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from flask import current_app
from sqlalchemy import func, text

from app.extension.extensions import db
from app.models.event import Event
from app.models.host_platform import TournamentPayment
from app.models.organizer import Organizer
from app.services import host_settings, razorpay_service as razorpay
from app.services.event_service import EventError
from app.services.tournament_entries import _now


def paise(amount):
    return int((Decimal(str(amount or 0)) * 100).to_integral_value(ROUND_HALF_UP))


# ─── Platform fee ─────────────────────────────────────────────────────────────

def platform_fee(organizer, event):
    if organizer.fee_free:
        return Decimal(0)
    bands = host_settings.get()["platform_fees"]
    band = next((b for b in bands if b["teams"] >= (event.capacity_team or 0)), bands[-1])
    return Decimal(str(band["paid" if event.registration_fee else "free"]))


def platform_paid(event_id):
    if not event_id:
        return Decimal(0)
    return Decimal(db.session.query(func.coalesce(func.sum(TournamentPayment.amount), 0)).filter_by(
        event_id=event_id, purpose="platform", status="paid").scalar())


def platform_due(organizer, event, covered=0):
    """``covered``: a published tournament keeps the price it was published with."""
    return max(Decimal(0), platform_fee(organizer, event) - max(platform_paid(event.id), Decimal(covered)))


def platform_payload(organizer, event):
    return {"fee": float(platform_fee(organizer, event)), "paid": float(platform_paid(event.id)),
            "due": float(platform_due(organizer, event)) if event.status == "draft" else 0}


def start_platform(organizer, event):
    check_open_orders(event_id=event.id)
    due = platform_due(organizer, event)
    if event.status != "draft" or not due:
        raise EventError("There is nothing to pay for this tournament", code="already_paid", status=409)
    return start("platform", due, organizer, event, f"Platform fee: {event.title}")


# ─── Razorpay ─────────────────────────────────────────────────────────────────

def start(purpose, amount, organizer, event=None, description=None):
    """An order for the browser to pay. Asking again reuses an unpaid order of the same amount."""
    same = dict(purpose=purpose, organizer_id=organizer.id, event_id=event.id if event else None)
    row = (TournamentPayment.query.filter_by(**same, status="created", amount=amount)
           .filter(TournamentPayment.created_at > _now() - timedelta(hours=12))
           .order_by(TournamentPayment.created_at.desc()).first())
    if not row:
        try:
            order = razorpay.create_order(amount, receipt=f"host_{purpose}_{_now():%y%m%d%H%M%S}",
                                          notes={"kind": "tournament_host", "purpose": purpose, "organizer_id": str(organizer.id)})
        except Exception:
            current_app.logger.exception("host order failed purpose=%s", purpose)
            raise EventError("The payment could not be started. Try again in a minute.", None, "payment_unavailable", 502)
        row = TournamentPayment(**same, amount=amount, description=(description or "")[:200], order_id=order["id"])
        db.session.add(row)
        db.session.commit()
    return {"order_id": row.order_id, "amount": paise(row.amount), "currency": "INR", "description": row.description,
            "key": current_app.config["RAZORPAY_KEY_ID"], "name": "Hash For Gamers"}


def confirm(organizer, order_id, payment_id, signature):
    """The browser says the payment went through. Only Razorpay's own record counts."""
    row = TournamentPayment.query.filter_by(order_id=str(order_id or ""), organizer_id=organizer.id).first()
    if not row or not razorpay.verify_payment_signature(row.order_id, str(payment_id or ""), str(signature or "")):
        raise EventError("This payment could not be checked", code="bad_payment")
    try:
        payment = razorpay.get_payment_details(str(payment_id))
    except Exception:
        current_app.logger.exception("host payment lookup failed order=%s", row.order_id)
        raise EventError("Razorpay is slow to answer. Your payment is safe and will show here in a few minutes.",
                         code="payment_pending", status=502)
    return settle(row, payment)


def check_open_orders(**target):
    """Finds payments whose browser closed before ``confirm``. Asks Razorpay at most every 20 seconds per order."""
    rows = (TournamentPayment.query.filter_by(status="created", **target)
            .filter(TournamentPayment.created_at > _now() - timedelta(days=2)).limit(5).all())
    for row in rows:
        if row.checked_at and row.checked_at > _now() - timedelta(seconds=20):
            continue
        row.checked_at = _now()
        db.session.commit()
        try:
            for payment in razorpay.get_order_payments(row.order_id):
                if payment.get("status") in {"captured", "authorized"}:
                    settle(row, payment)
        except EventError:
            db.session.rollback()
        except Exception:
            db.session.rollback()
            current_app.logger.exception("host order check failed order=%s", row.order_id)
            return


def settle(row, payment):
    """Counts one captured payment, once. A second payment for the same thing goes back."""
    if payment.get("order_id") != row.order_id or int(payment.get("amount") or 0) != paise(row.amount) \
            or payment.get("currency") != "INR":
        raise EventError("The payment does not match the amount", code="amount_mismatch")
    if payment.get("status") == "authorized":
        payment = razorpay.get_razorpay_client().payment.capture(payment["id"], paise(row.amount), {"currency": "INR"})
    if payment.get("status") != "captured":
        raise EventError("The payment did not go through. You were not charged.", code="payment_failed", status=409)
    organizer = Organizer.query.filter_by(id=row.organizer_id).with_for_update().one()
    row = TournamentPayment.query.filter_by(id=row.id).populate_existing().with_for_update().one()
    extra = False
    if row.status == "created":
        if row.purpose == "verification":
            extra = TournamentPayment.query.filter_by(organizer_id=organizer.id, purpose="verification",
                                                      status="paid").first() is not None
        else:
            event = db.session.get(Event, row.event_id) if row.event_id else None
            extra = event is None or not platform_due(organizer, event)
        row.status, row.payment_id = "refund_due" if extra else "paid", payment["id"]
        row.paid_at, row.problem = _now(), None
    db.session.commit()
    return refund(row) if extra else row


def refund(row):
    """Sends the whole payment back. It stays ``refund_due`` until Razorpay accepted it, so it can be tried again."""
    row = TournamentPayment.query.filter_by(id=row.id).populate_existing().with_for_update().one()
    if row.status not in {"paid", "refund_due"}:
        raise EventError("This payment was already sent back", code="refunded", status=409)
    row.status = "refund_due"
    try:
        done = razorpay.refund_payment(row.payment_id, paise(row.amount), f"host_{row.id.hex[:24]}")
        row.status, row.refund_id, row.refunded_at, row.problem = "refunded", done["id"], _now(), None
    except Exception as error:
        current_app.logger.exception("host refund failed payment=%s", row.payment_id)
        row.problem = (str(error) or "Razorpay did not accept the refund")[:300]
    db.session.commit()
    return row


# ─── For people ───────────────────────────────────────────────────────────────

def payload(row, organizer=None):
    return {"id": str(row.id), "purpose": row.purpose, "description": row.description, "amount": float(row.amount),
            "status": row.status, "payment_id": row.payment_id, "problem": row.problem,
            "paid_at": row.paid_at.isoformat() if row.paid_at else None,
            **({"organizer_id": organizer.id, "organizer": organizer.name} if organizer else {})}


def of_host(organizer_id):
    return [payload(r) for r in TournamentPayment.query.filter(
        TournamentPayment.organizer_id == organizer_id, TournamentPayment.status != "created")
        .order_by(TournamentPayment.paid_at.desc()).limit(200)]


def for_hash():
    """What Hash earned from hosts, for the super admin."""
    month = func.to_char(func.timezone("Asia/Kolkata", TournamentPayment.paid_at), "YYYY-MM").label("month")
    months = (db.session.query(month, TournamentPayment.purpose, func.sum(TournamentPayment.amount), func.count())
              .filter(TournamentPayment.status == "paid").group_by(text("1"), TournamentPayment.purpose)
              .order_by(text("1 DESC")).limit(24))
    rows = (db.session.query(TournamentPayment, Organizer).join(Organizer, Organizer.id == TournamentPayment.organizer_id)
            .filter(TournamentPayment.status != "created")
            .order_by((TournamentPayment.status == "refund_due").desc(), TournamentPayment.paid_at.desc()).limit(300))
    return {"months": [{"month": m, "purpose": p, "amount": float(a), "count": n} for m, p, a, n in months],
            "payments": [payload(r, o) for r, o in rows]}


def refunds_due():
    return TournamentPayment.query.filter_by(status="refund_due").count()
