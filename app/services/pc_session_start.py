"""Running booking sessions whose PC may still be on its lock screen, and starting them there again.

The dashboard starts a session on the server and tells the PC to unlock. When the PC misses that,
time runs while the gamer looks at the lock screen. ``overview`` says which PCs are in that state;
``start_again`` sends the start once more. The session's time, billing and end never change.
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.extension.extensions import db
from app.services import pc_remote
from app.services.cafe_wallet_service import CafeError, audit

# A PC needs a few seconds to unlock and report in; until then it is starting, not stuck.
STARTING_FOR = timedelta(seconds=20)
# The kiosk's session timer reports in every 15 s.
REPORT_FRESH = timedelta(seconds=60)
LOCKED_STATES = ('locked', 'screensaver', 'idle')


def _running(vendor_id):
    """{console_id: booking window} of the bookings running on this cafe's PCs now."""
    from app.services.kiosk_runtime import assigned_consoles, booking_window
    from app.services.kiosk_security import KioskError
    rows = db.session.execute(text(f"""
        SELECT d.*, b.squad_details FROM VENDOR_{int(vendor_id)}_DASHBOARD d JOIN bookings b ON b.id=d.book_id
        WHERE d.book_status='current' AND b.status NOT IN ('cancelled','canceled')
        ORDER BY d.date, d.start_time, d.book_id""")).mappings().all()
    pcs, found = pc_remote._pcs(vendor_id), {}
    for row in rows:
        for console_id in assigned_consoles(row):
            if console_id not in pcs or console_id in found:
                continue
            try:
                window = booking_window(vendor_id, row['book_id'], console_id)
            except (KioskError, ValueError):
                continue
            if window['status'] == 'active':
                found[console_id] = window
    return found


def _activity(vendor_id):
    """{link_id: state} as each kiosk last reported it. It reports every change, so an old
    'locked' still means locked."""
    if not db.session.execute(text("SELECT to_regclass('kiosk_pc_activity')")).scalar():
        return {}
    return dict(db.session.execute(text('SELECT link_id, state FROM kiosk_pc_activity WHERE vendor_id=:v'),
                                   {'v': vendor_id}).all())


def _state(window, link_id, seen, activity, now):
    """playing | starting | locked | offline | unlinked | unknown (kiosk too old to say)."""
    from app.services.kiosk_unlock_redelivery import PICKED_UP_AFTER, _utc
    from app.services.session_extensions import RuntimeSession
    if link_id is None:
        return 'unlinked'
    issued = (window.get('delivery') or {}).get('created_at')
    issued = _utc(datetime.fromisoformat(issued)) if issued else None
    runtime = window.get('runtime') or {}
    if runtime:
        row = db.session.get(RuntimeSession, runtime['runtime_id'])
        reported = _utc(row.last_seen_at) if row and row.link_id == link_id and row.last_seen_at else None
        if reported and now - reported <= REPORT_FRESH and (issued is None or reported > issued + PICKED_UP_AFTER):
            return 'playing'
    if not seen or (now - _utc(seen)).total_seconds() > pc_remote.ONLINE_SECONDS:
        return 'offline'
    if issued and now - issued < STARTING_FOR:
        return 'starting'
    on_screen = activity.get(link_id)
    if on_screen is None:
        return 'unknown'
    return 'locked' if on_screen in LOCKED_STATES else 'playing'


def overview(vendor_id):
    pc_remote.require_ready()
    names, links = pc_remote._pcs(vendor_id), pc_remote._links(vendor_id)
    presence, activity = pc_remote._presence(vendor_id), _activity(vendor_id)
    now = datetime.now(timezone.utc)
    return {'items': [{'console_id': cid, 'console_name': names[cid], 'booking_id': window['booking_id'],
                       'state': _state(window, links.get(cid), presence.get(links.get(cid)), activity, now)}
                      for cid, window in sorted(_running(vendor_id).items())]}


def start_again(vendor_id, actor, console_id):
    """Send the running session's start to its PC again. Safe when the PC is already playing it."""
    pc_remote.require_ready()
    names, links = pc_remote._pcs(vendor_id), pc_remote._links(vendor_id)
    if console_id not in names:
        raise CafeError('That PC does not belong to this cafe', 404)
    name = names[console_id]
    if links.get(console_id) is None:
        raise CafeError(f'{name} is not linked to the kiosk app. Link it on the PC first.', 409)
    window = _running(vendor_id).get(console_id)
    if not window:
        from app.models.cafe_wallet import CafePlaySession
        if CafePlaySession.query.filter_by(vendor_id=vendor_id, console_id=console_id, state='active').first():
            raise CafeError(f'The gamer started this session with the QR on {name}. '
                            'If the PC is locked, use Restart kiosk app under PC Kiosk.', 409)
        raise CafeError(f'No session is running on {name}.', 409)
    from app.services.kiosk_runtime import notify_console_runtime
    from app.services.pc_commands import reissue
    if reissue(vendor_id, console_id, window['booking_id']) is None:
        raise CafeError('Starting on the PC again needs the latest server update.', 503)
    audit(vendor_id, actor, 'pc.session_start_resent', {'console_id': console_id, 'booking_id': window['booking_id']})
    db.session.commit()
    notify_console_runtime(vendor_id, [console_id], unlock_only=True)
    seen = pc_remote._presence(vendor_id).get(links[console_id])
    online = bool(seen and (pc_remote.utcnow() - seen).total_seconds() <= pc_remote.ONLINE_SECONDS)
    return {'console_id': console_id, 'console_name': name, 'booking_id': window['booking_id'], 'online': online}
