"""Transactional outbox: SMTP retries never undo an owner-approval request."""
from datetime import datetime, timedelta
from flask import current_app
from app.extension.extensions import db
from app.models.cafe_wallet import CafeOwnerEmail, CafeContinuation, CafePlaySession


def send_owner_email(recipient, request, session):
    """Renders super admin template cafe.continuation_approval (see hash_mail)."""
    from app.services.hash_mail import money, send_template
    from app.services.demo_mode import side_effects_blocked
    if side_effects_blocked(getattr(session, 'vendor_id', None)):
        return  # public demo cafes never email anyone
    cfg=current_app.config
    if not cfg.get('MAIL_SERVER') or not cfg.get('MAIL_DEFAULT_SENDER'):
        raise RuntimeError('Owner email transport is not configured')
    if not recipient or '\n' in recipient or '\r' in recipient:
        raise RuntimeError('Owner email is missing or invalid')
    send_template('cafe.continuation_approval', [recipient], {
        'console_id': session.console_id,
        'gamer_id': request.user_id,
        'minutes': request.minutes,
        'amount': money(request.amount / 100),
        'expires_at': request.expires_at.strftime('%d %b %Y, %H:%M UTC'),
        'dashboard_url': cfg.get('HASH_DASHBOARD_URL') or 'https://dashboard.hashforgamers.com',
    }, raise_errors=True)


def dispatch_owner_emails():
    # SKIP LOCKED permits multiple reconcilers. A bounded SMTP timeout prevents
    # a broken provider holding financial/session locks (this transaction owns none).
    now=datetime.utcnow()
    rows=CafeOwnerEmail.query.filter(CafeOwnerEmail.sent_at.is_(None),
        CafeOwnerEmail.next_attempt_at<=now,CafeOwnerEmail.attempts<8).order_by(
        CafeOwnerEmail.next_attempt_at).limit(5).with_for_update(skip_locked=True).all()
    for row in rows:
        request=db.session.get(CafeContinuation,row.request_id)
        if not request or request.state!='pending' or request.expires_at<=now:
            row.last_error='Request no longer pending';row.attempts=8
            continue
        try:
            send_owner_email(row.recipient,request,db.session.get(CafePlaySession,request.parent_id))
            row.sent_at=datetime.utcnow();row.last_error=None
        except Exception:
            row.last_error='Email delivery failed; verify owner email and SMTP configuration'
            current_app.logger.warning('Owner email failed request=%s',row.request_id)
        row.attempts+=1;row.next_attempt_at=datetime.utcnow()+timedelta(seconds=min(300,15*2**row.attempts))
    db.session.commit()
