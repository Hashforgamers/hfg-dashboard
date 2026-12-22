from datetime import datetime, timedelta
import secrets
from app.extension.extensions import db
from app.models.console_link_session import ConsoleLinkSession
from app.models.console import Console
from .subscription_service import get_active_subscription, get_vendor_pc_limit

def count_active_links(vendor_id):
    """Seats in use. Paired console TVs count only on plans with one shared station limit."""
    from app.services.subscription_commerce import seats_used, terms
    sub = get_active_subscription(vendor_id)
    return seats_used(vendor_id, bool(sub and terms(sub).get('shared_stations')))

def pc_is_linked(console_id):
    return db.session.query(ConsoleLinkSession.id).filter_by(
        console_id=console_id, status='active'
    ).first() is not None

def list_vendor_pcs(vendor_id):
    from app.services.kiosk_pc_settings import leftover_console_ids
    hidden = leftover_console_ids(vendor_id)  # half-deleted PCs must not be offered to a kiosk
    pcs = Console.query.filter_by(vendor_id=vendor_id, console_type='pc').order_by(Console.console_number.asc()).all()
    return [pc for pc in pcs if pc.id not in hidden]

def create_link(vendor_id, console_id, kiosk_id=None):
    with db.session.begin_nested():
        from app.models.vendor import Vendor
        Vendor.query.filter_by(id=vendor_id).with_for_update().one()
        limit = get_vendor_pc_limit(vendor_id)
        active = count_active_links(vendor_id)
        if active >= limit:
            return None, "Plan limit reached"

        console = Console.query.filter_by(id=console_id, vendor_id=vendor_id, console_type='pc').with_for_update().first()
        if not console:
            return None, "Console not found"
        if pc_is_linked(console_id):
            return None, "Console already linked"

        token = secrets.token_urlsafe(24)
        sess = ConsoleLinkSession(
            vendor_id=vendor_id, console_id=console_id,
            started_at=datetime.utcnow(), status='active',
            session_token=token, kiosk_id=kiosk_id
        )
        db.session.add(sess)
    db.session.commit()
    return sess, None

def close_link(session_id=None, console_id=None, vendor_id=None, reason=None):
    q = ConsoleLinkSession.query.filter_by(status='active')
    if session_id:
        q = q.filter_by(id=session_id)
    if console_id:
        q = q.filter_by(console_id=console_id)
    if vendor_id:
        q = q.filter_by(vendor_id=vendor_id)
    sess = q.first()
    if not sess:
        return 0
    from app.models.vendor import Vendor
    Vendor.query.filter_by(id=sess.vendor_id).with_for_update().one()
    Console.query.filter_by(id=sess.console_id).with_for_update().one()
    sess = q.populate_existing().with_for_update().first()
    if not sess:
        return 0
    from app.models.cafe_wallet import CafePlaySession
    if CafePlaySession.query.filter_by(link_id=sess.id).filter(CafePlaySession.state.in_(['reserved', 'active'])).first():
        return 0
    sess.status = 'closed'
    sess.ended_at = datetime.utcnow()
    sess.close_reason = reason
    db.session.commit()
    return 1
