"""Unlocks a PC whose kiosk missed the dashboard's unlock_request.

The kiosk learns that staff started a session only from the socket event
`unlock_request`. An event sent while its socket was reconnecting (server
restart, worker recycle, Wi-Fi blip) was lost and the PC stayed locked.

Now the same event is sent again, unchanged, to the kiosk's own link room:
- when the kiosk (re)joins its socket room, and
- from its lock-screen poll (GET /api/cafe/agent/session, every 5 s), at most every 15 s,
while the booking is active, was started on this PC in the last few minutes, and the kiosk
has not yet picked it up (no runtime session enrolled from this link). A kiosk that already
runs the booking ignores the duplicate (same session key).
"""
from datetime import datetime, timedelta, timezone
import threading
import time

from flask import current_app
from sqlalchemy import text

from app.extension.extensions import db

REDELIVER_FOR = timedelta(minutes=10)
POLL_GAP_SECONDS = 15

_lock = threading.Lock()
_last_poll = {}


def live_link(vendor_id, console_id):
    """The link this PC really uses when it has more than one active link: the one the kiosk
    was seen on last (kiosk_pc_presence), else the newest. None when the PC is not linked."""
    from app.models.console_link_session import ConsoleLinkSession
    links = (ConsoleLinkSession.query.filter_by(vendor_id=vendor_id, console_id=console_id, status='active')
             .order_by(ConsoleLinkSession.id.desc()).all())
    if len(links) <= 1:
        return links[0] if links else None
    try:
        if db.engine.dialect.name == 'postgresql' and db.session.execute(
                text("SELECT to_regclass('kiosk_pc_presence')")).scalar():
            seen = dict(db.session.execute(text(
                'SELECT link_id, last_seen_at FROM kiosk_pc_presence WHERE link_id = ANY(:ids)'),
                {'ids': [link.id for link in links]}).all())
            best = max(links, key=lambda link: (seen.get(link.id) or datetime.min, link.id))
            if seen.get(best.id):
                return best
    except Exception:
        current_app.logger.exception('Live link lookup failed console=%s', console_id)
    return links[0]


def _ready():
    return db.engine.dialect.name == 'postgresql' and bool(
        db.session.execute(text("SELECT to_regclass('pc_session_commands')")).scalar())


def _picked_up(link, booking_id):
    """The kiosk on this link enrolled the booking, so it is running it."""
    try:
        from app.services.session_extensions import ready, RuntimeSession
    except ImportError:
        return False
    if not ready():
        return False
    return db.session.query(RuntimeSession.id).filter_by(
        source_kind='booking', source_id=str(booking_id), console_id=link.console_id,
        link_id=link.id, ended_at=None).first() is not None


def pending_unlock(link, now=None):
    """The unlock_request payload this kiosk should still get, or None."""
    if not _ready():
        return None
    from app.services.kiosk_runtime import booking_window
    from app.services.kiosk_security import KioskError
    from app.services.pc_commands import delivery
    now = now or datetime.now(timezone.utc)
    rows = db.session.execute(text("""
        SELECT booking_id, created_at FROM pc_session_commands
        WHERE vendor_id=:v AND console_id=:c AND action='unlock' AND state <> 'failed'
          AND created_at > :since
        ORDER BY created_at DESC LIMIT 3"""),
        {'v': link.vendor_id, 'c': link.console_id, 'since': now - timedelta(hours=12)}).mappings().all()
    for row in rows:
        try:
            window = booking_window(link.vendor_id, row['booking_id'], link.console_id)
        except (KioskError, ValueError):
            continue
        if window.get('status') != 'active':
            continue
        issued = row['created_at']
        if issued.tzinfo is None:
            issued = issued.replace(tzinfo=timezone.utc)
        try:
            started = datetime.fromisoformat(window['start_time']).astimezone(timezone.utc)
        except (KeyError, TypeError, ValueError):
            started = issued
        if now - max(issued, started) > REDELIVER_FOR:
            continue
        if _picked_up(link, row['booking_id']):
            return None
        window['delivery'] = delivery(link.vendor_id, link.console_id, int(row['booking_id']))
        window['session_ref'] = {'kind': 'booking', 'id': str(row['booking_id'])}
        return dict(window, type='unlock_request')
    return None


def redeliver_unlock(link, why, throttle=True):
    """Send a missed unlock_request again to this kiosk only. Never raises."""
    if throttle:
        now = time.monotonic()
        with _lock:
            if now - _last_poll.get(link.id, 0) < POLL_GAP_SECONDS:
                return False
            _last_poll[link.id] = now
    try:
        payload = pending_unlock(link)
        db.session.rollback()  # reads only; leave no transaction open
        if not payload:
            return False
        from app.services.websocket_service import socketio
        socketio.emit('unlock_request', payload, room=f'kiosk_link_{link.id}')
        current_app.logger.info('Unlock re-sent to PC console=%s booking=%s link=%s (%s)',
                                link.console_id, payload.get('booking_id'), link.id, why)
        return True
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Unlock re-send failed console=%s', link.console_id)
        return False
