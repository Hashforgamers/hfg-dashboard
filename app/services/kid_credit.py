"""Unpaid kid-account PC time becomes a due on the kid's Gamer credit account.

Kid (cafe-managed) sessions start on the PC and are billed by the kiosk
runtime. When staff choose "End now, collect later", the PC auto-ends at time
up, or any other end leaves money owed, the kiosk keeps the due on the
session. Before this module that due only showed on the Live floor; nothing
put it on the cafe's credit book, so it was easy to forget.

``sync`` is the single entry point. Every place that changes a kid session's
remaining due (end, reprice, collect, waive, top-up repayment) calls it with
the new remaining amount; it posts only the difference to the kid's
``monthly_credit_accounts`` row (created on first due), so retries, re-ending
and repricing never double-charge.

The kiosk session stays the source of truth for collection: the Gamer credit
page collects a kid-session due through the same
``/api/cafe/<vendor>/sessions/<id>/settle`` endpoint as the floor, and that
path calls ``sync`` to post the payment here.
"""
from datetime import datetime, timedelta
import logging

from flask import current_app
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.extension.extensions import db
from app.models.kid_credit import KidSessionCreditLink, MonthlyCreditAccountMirror, MonthlyCreditLedgerMirror

SOURCE_CHANNEL = 'kiosk'
SYSTEM_ACTOR = {'id': 'system', 'name': 'Hash (auto)'}
METHOD_LABEL = {'cash': 'Cash', 'cafe_upi': 'UPI', 'upi': 'UPI', 'card': 'Card', 'topup': 'Wallet top-up'}
IST = timedelta(hours=5, minutes=30)


def _rupees(paise):
    return round(int(paise) / 100.0, 2)


def _kid(vendor_id, user_id):
    from app.models.cafe_managed_account import CafeManagedAccount
    return CafeManagedAccount.query.filter_by(vendor_id=vendor_id, user_id=user_id).first()


def _clock(value):
    return (value + IST).strftime('%I:%M %p').lstrip('0') if value else '—'


def _station(console_id, link_id=None):
    try:
        from app.models.console_link_session import ConsoleLinkSession
        from app.controllers.cafe_wallet_controller import agent_console_name
        link = db.session.get(ConsoleLinkSession, link_id) if link_id else None
        name = agent_console_name(link) if link else None
        if name:
            return name[:80]
    except Exception:
        current_app.logger.debug('Station name unavailable', exc_info=True)
    return f'PC {console_id}' if console_id else 'PC'


def describe(link):
    day = (link.started_at + IST).strftime('%d %b') if link.started_at else ''
    return (f'Kid PC session · {link.station or "PC"} · {day} {_clock(link.started_at)}–{_clock(link.ended_at)}'
            f' · ref {str(link.session_id)[:8]}')[:255]


def _account(kid, vendor_id, user_id):
    account = MonthlyCreditAccountMirror.query.filter_by(vendor_id=vendor_id, user_id=user_id) \
        .populate_existing().with_for_update().first()
    if account:
        return account, False
    guardian = f' · guardian {kid.guardian_name}' if kid.guardian_name else ''
    account = MonthlyCreditAccountMirror(
        vendor_id=vendor_id, user_id=user_id, credit_limit=0, outstanding_amount=0,
        billing_cycle_day=1, grace_days=5, is_active=True,
        customer_name=(kid.display_name or kid.username)[:255],
        phone_number=kid.guardian_phone, whatsapp_number=kid.guardian_phone,
        notes=f'Kid account{guardian}. Opened automatically for unpaid PC time.'[:255])
    db.session.add(account)
    db.session.flush()
    return account, True


def _entry(account, entry_type, amount, description, actor):
    today = datetime.utcnow().date()
    row = MonthlyCreditLedgerMirror(
        account_id=account.id, entry_type=entry_type, amount=amount, description=description[:255],
        booked_date=today, due_date=today if entry_type in ('charge', 'adjustment') else None,
        source_channel=SOURCE_CHANNEL, staff_id=str(actor.get('id') or '')[:100] or None,
        staff_name=str(actor.get('name') or '')[:255] or None)
    db.session.add(row)
    db.session.flush()
    return row


def sync(qr, remaining_paise, actor=None, method=None, runtime=None, reason=None):
    """Make the kid's credit book match ``remaining_paise`` still owed on ``qr``.

    ``qr`` is the ``cafe_play_sessions`` row. ``method`` says how a drop in the
    due was cleared: a collection method posts a payment; ``waiver`` (or
    ``None``, e.g. a cancelled session) posts a reversal adjustment. Returns the
    link row, or None for non-kid sessions and zero dues that never had one.
    """
    if qr is None:
        return None
    remaining = max(0, int(remaining_paise or 0))
    actor = actor or SYSTEM_ACTOR
    link = KidSessionCreditLink.query.filter_by(vendor_id=qr.vendor_id, session_id=qr.id) \
        .populate_existing().with_for_update().first()
    if link is None:
        if remaining <= 0:
            return None
        kid = _kid(qr.vendor_id, qr.user_id)
        if kid is None:
            return None
        account, _ = _account(kid, qr.vendor_id, qr.user_id)
        link = KidSessionCreditLink(
            vendor_id=qr.vendor_id, user_id=qr.user_id, session_id=qr.id,
            runtime_id=getattr(runtime, 'id', None), account_id=account.id, console_id=qr.console_id,
            station=_station(qr.console_id, qr.link_id), started_at=qr.started_at,
            ended_at=qr.ended_at or getattr(runtime, 'ended_at', None),
            charged_paise=0, settled_paise=0, reversed_paise=0, status='open')
        db.session.add(link)
        db.session.flush()
    else:
        account = MonthlyCreditAccountMirror.query.filter_by(id=link.account_id) \
            .populate_existing().with_for_update().first()
        if account is None:  # Account removed on the Gamer credit page: start a fresh one.
            kid = _kid(qr.vendor_id, qr.user_id)
            if kid is None:
                return link
            account, _ = _account(kid, qr.vendor_id, qr.user_id)
            link.account_id = account.id
        link.ended_at = link.ended_at or qr.ended_at or getattr(runtime, 'ended_at', None)
    delta = remaining - link.open_paise
    if delta == 0:
        return link
    if delta > 0:
        entry = _entry(account, 'charge', _rupees(delta),
                       describe(link) if not link.charged_paise else f'Extra time repriced · {describe(link)}', actor)
        link.charge_entry_id = link.charge_entry_id or entry.id
        link.charged_paise += delta
        account.outstanding_amount = round(float(account.outstanding_amount or 0) + _rupees(delta), 2)
    else:
        cleared = -delta
        if method and method != 'waiver':
            label = METHOD_LABEL.get(method, str(method).replace('_', ' ').title())
            _entry(account, 'payment', _rupees(cleared), f'Collected ({label}) · {describe(link)}', actor)
            link.settled_paise += cleared
        else:
            why = f' · {reason.strip()}' if reason and reason.strip() else ''
            _entry(account, 'adjustment', -_rupees(cleared),
                   f'{"Waived" if method == "waiver" else "Reversed"}{why} · {describe(link)}', actor)
            link.reversed_paise += cleared
        account.outstanding_amount = round(max(0.0, float(account.outstanding_amount or 0) - _rupees(cleared)), 2)
    if link.open_paise == 0:
        link.status = 'settled' if link.settled_paise else 'reversed' if link.reversed_paise else 'open'
    else:
        link.status = 'open'
    # Recorded even when it breaks the limit: ending a session is never blocked; staff see the flag.
    link.over_limit = float(account.outstanding_amount or 0) > float(account.credit_limit or 0) + 0.004
    account.updated_at = datetime.utcnow()
    link.updated_at = datetime.utcnow()
    _queue(qr.vendor_id, qr.user_id)
    return link


def sync_safely(qr, remaining_paise, **kwargs):
    """Best effort for end paths: a credit-book failure must never keep a PC locked
    or a session running. The savepoint keeps the session change itself."""
    try:
        with db.session.begin_nested():
            return sync(qr, remaining_paise, **kwargs)
    except Exception:
        current_app.logger.exception('Kid credit sync failed session=%s', getattr(qr, 'id', None))
        return None


# ------------------------------------------------------------------ reads

def serialize(link):
    def stamp(v):
        return v.isoformat() + 'Z' if v else None
    return dict(session_id=link.session_id, runtime_id=link.runtime_id, account_id=link.account_id,
                console_id=link.console_id, station=link.station, started_at=stamp(link.started_at),
                ended_at=stamp(link.ended_at), charged_paise=int(link.charged_paise or 0),
                settled_paise=int(link.settled_paise or 0), reversed_paise=int(link.reversed_paise or 0),
                open_paise=link.open_paise, status=link.status, over_limit=bool(link.over_limit),
                description=describe(link), created_at=stamp(link.created_at))


def dues_by_user(vendor_id, user_ids):
    ids = [int(u) for u in user_ids or []]
    out = {u: 0 for u in ids}
    if not ids:
        return out
    for link in KidSessionCreditLink.query.filter(KidSessionCreditLink.vendor_id == vendor_id,
                                                 KidSessionCreditLink.user_id.in_(ids),
                                                 KidSessionCreditLink.status == 'open').all():
        out[link.user_id] = out.get(link.user_id, 0) + link.open_paise
    return out


def history(vendor_id, user_id, limit=100):
    links = KidSessionCreditLink.query.filter_by(vendor_id=vendor_id, user_id=user_id) \
        .order_by(KidSessionCreditLink.created_at.desc()).limit(limit).all()
    account = MonthlyCreditAccountMirror.query.filter_by(vendor_id=vendor_id, user_id=user_id).first()
    open_paise = sum(link.open_paise for link in links if link.status == 'open')
    return dict(user_id=user_id, open_paise=open_paise,
                credit_account=dict(id=account.id, credit_limit=float(account.credit_limit or 0),
                                    outstanding_amount=float(account.outstanding_amount or 0),
                                    over_limit=float(account.outstanding_amount or 0) > float(account.credit_limit or 0) + 0.004)
                if account else None,
                items=[serialize(link) for link in links])


# ------------------------------------------------------------------ realtime

def _queue(vendor_id, user_id):
    db.session.info.setdefault('kid_credit_notify', set()).add((int(vendor_id), int(user_id)))


_INSTALLED = False


def install():
    """Tell open dashboards the Gamer credit book changed, after the commit lands."""
    global _INSTALLED
    if _INSTALLED:
        return

    @event.listens_for(Session, 'after_commit')
    def _emit(session):
        pending = session.info.pop('kid_credit_notify', None)
        if not pending:
            return
        try:
            from app.services.websocket_service import socketio
            for vendor_id, user_id in pending:
                socketio.emit('gamers_credit_updated', {'user_id': user_id, 'vendor_id': vendor_id,
                                                        'vendorId': vendor_id, 'source': 'kid_session'},
                              room=f'vendor_{vendor_id}')
        except Exception:
            logging.getLogger(__name__).debug('gamers_credit_updated emit failed', exc_info=True)

    @event.listens_for(Session, 'after_rollback')
    def _drop(session):
        session.info.pop('kid_credit_notify', None)

    _INSTALLED = True


install()
