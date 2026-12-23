"""Unlinking cafe devices (kiosk PCs and Hash PS TVs) from their stations.

One place for both callers: the cafe dashboard (one PC, POST /api/vendors/<id>/pcs/unlink)
and the Hash super admin console (one, several or every device of a cafe).

A device is one active console_link_sessions row. Closing it makes the device's token
stop working: a kiosk PC sees 401 on its next poll and offers "Relink this PC", a TV
gets ``device.revoked``. The station then counts as free to link again. Nothing else
about the station (bookings, prices, name) changes.

A device with a session running on it is skipped, never cut off: the session's billing
belongs to that link, so staff end the session first.
"""
from datetime import datetime, timezone

from flask import current_app
from sqlalchemy import text

from app.extension.extensions import db
from app.services import console_tv
from app.services.kiosk_security import KioskError, positive_id, vendor_lock

ONLINE_SECONDS = 90  # same as PC management
MAX_SELECTED = 500
BUSY = 'A session is running on this device. End it first, then unlink.'


def _rows(vendor_id):
    kind = 's.device_type' if console_tv.ready() else "'PC_KIOSK'"
    return db.session.execute(text(f"""
        SELECT s.id, s.vendor_id, s.console_id, s.kiosk_id, s.started_at, {kind} AS device_type,
               c.console_type, c.console_number, c.model_number
        FROM console_link_sessions s JOIN consoles c ON c.id = s.console_id
        WHERE s.vendor_id = :v AND s.status = 'active'
        ORDER BY c.console_type, c.console_number, s.id DESC"""), {'v': vendor_id}).mappings().all()


def _name(row):
    return str(row['model_number'] or '').strip() or \
        f"{console_tv.station_type(row['console_type'])} {row['console_number'] or row['console_id']}"


def _session_running(link):
    """A session on this link, in either session engine."""
    from app.services.session_extensions import ready
    if ready() and console_tv.active_runtime(link['id']):
        return True
    from app.models.cafe_wallet import CafePlaySession
    return CafePlaySession.query.filter_by(link_id=link['id']).filter(
        CafePlaySession.state.in_(['reserved', 'active'])).first() is not None


def list_devices(vendor_id):
    """Linked stations of a cafe. A station with leftover extra links is still one device."""
    vendor_id = positive_id(vendor_id)
    seen = console_tv.last_seen_times(vendor_id) if console_tv.ready() else {}
    now = datetime.now(timezone.utc)
    devices = {}
    for row in _rows(vendor_id):
        item = devices.setdefault(row['console_id'], {
            'console_id': row['console_id'], 'name': _name(row),
            'station_type': console_tv.station_type(row['console_type']),
            'device_type': row['device_type'], 'kiosk_id': row['kiosk_id'],
            'linked_at': console_tv.iso(row['started_at']), 'last_seen_at': None, 'online': False,
            'session_running': False})
        last = seen.get(row['id'])
        if last and (item['last_seen_at'] is None or console_tv.iso(last) > item['last_seen_at']):
            # The link a PC really uses is the one seen last.
            item.update(last_seen_at=console_tv.iso(last), kiosk_id=row['kiosk_id'],
                        online=(now - last).total_seconds() <= ONLINE_SECONDS)
        item['session_running'] = item['session_running'] or _session_running(row)
    return list(devices.values())


def _refresh_dashboard(link):
    try:
        from app.routes import _invalidate_vendor_caches
        _invalidate_vendor_caches(link['vendor_id'])
    except Exception:
        current_app.logger.warning('Station cache refresh failed vendor=%s', link['vendor_id'], exc_info=True)
    console_tv.notify_vendor(link, 'unlinked')


def _close_pc(link, actor, reason):
    """Close one kiosk PC link in its own commit. False when a session is running."""
    from app.models.console import Console
    from app.models.vendor import Vendor
    # Same lock order as linking and checkout, so a session can't start halfway through.
    if db.engine.dialect.name == 'postgresql':
        vendor_lock(link['vendor_id'])
    Vendor.query.filter_by(id=link['vendor_id']).with_for_update().first()
    Console.query.filter_by(id=link['console_id']).with_for_update().first()
    if _session_running(link):
        db.session.rollback()
        return False
    db.session.execute(text("""UPDATE console_link_sessions SET status = 'closed', ended_at = :now, close_reason = :reason
        WHERE id = :id AND status = 'active'"""), {'id': link['id'], 'reason': reason, 'now': datetime.now(timezone.utc)})
    console_tv.cafe_audit(link['vendor_id'], actor, 'kiosk.unlinked',
                          {'console_id': link['console_id'], 'kiosk_id': link['kiosk_id'], 'reason': reason})
    db.session.commit()
    try:
        from app.services.websocket_service import socketio
        socketio.close_room(f"kiosk_link_{link['id']}")
    except Exception:
        current_app.logger.warning('Kiosk room close failed link=%s', link['id'], exc_info=True)
    return True


def unlink(vendor_id, actor, console_ids=None, reason='manual'):
    """Unlink the chosen stations, or every linked one when ``console_ids`` is None.

    Each link commits on its own: one busy PC never blocks the rest. Returns
    {'unlinked': [...], 'skipped': [{..., 'reason'}]}; stations that are not linked
    (or belong to another cafe) are reported as skipped.
    """
    vendor_id = positive_id(vendor_id)
    wanted = None if console_ids is None else {positive_id(c) for c in console_ids}
    if wanted is not None and len(wanted) > MAX_SELECTED:
        raise KioskError('too_many_devices', 400)
    stations = {}
    for row in _rows(vendor_id):
        if wanted is None or row['console_id'] in wanted:
            stations.setdefault(row['console_id'], []).append(dict(row))
    unlinked, skipped = [], []
    for console_id, links in stations.items():
        label = {'console_id': console_id, 'name': _name(links[0])}
        try:
            # All or nothing per station, so check every leftover link before closing any.
            done = not any(_session_running(link) for link in links)
            for link in links if done else ():
                if link['device_type'] == console_tv.CONSOLE_TV:
                    console_tv.revoke(vendor_id, link['id'], actor)
                elif not _close_pc(link, actor, reason):
                    done = False
                    break
            (unlinked if done else skipped).append(label if done else dict(label, reason=BUSY))
        except KioskError as exc:
            db.session.rollback()
            if exc.error_code == 'end_session_first':
                skipped.append(dict(label, reason=BUSY))
            elif exc.error_code == 'device_not_found':  # unlinked by someone else just now
                unlinked.append(label)
            else:
                raise
        _refresh_dashboard(links[0])
    for console_id in sorted((wanted or set()) - set(stations)):
        skipped.append({'console_id': console_id, 'name': None, 'reason': 'This device is not linked.'})
    return {'unlinked': unlinked, 'skipped': skipped}
