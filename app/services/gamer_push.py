"""Phone push + in-app notification row for the gamer app (HFG-frontend).

The gamer app has no socket client, so events like ``booking.delayed`` only
reach it through FCM and the ``notifications`` table that hfg-user-onboard
serves at GET /users/notifications. Same Firebase setup as hfg-user-onboard
(services/firebase_service.py): a service-account key in FIREBASE_KEY, a file
path or the JSON itself. Tokens live in ``fcm_tokens`` (written by
hfg-user-onboard /api/users/register-fcm-token).

Nothing here may break the caller: every failure is logged and swallowed, and
the FCM send runs off the request thread.
"""
import json
import os
import threading
import uuid

from flask import current_app
from sqlalchemy import text

from app.extension.extensions import db

_app = None
_lock = threading.Lock()
APP_NAME = 'hash-dashboard-push'


def _has(table):
    return bool(db.session.execute(text('SELECT to_regclass(:t)'), {'t': table}).scalar())


def _firebase(key):
    """Initialised firebase_admin app, or None when the key/package is missing."""
    global _app
    if _app is not None:
        return _app
    if not key:
        return None
    with _lock:
        if _app is None:
            import firebase_admin
            from firebase_admin import credentials
            source = json.loads(key) if key.lstrip().startswith('{') else key
            try:
                _app = firebase_admin.get_app(APP_NAME)
            except ValueError:
                _app = firebase_admin.initialize_app(credentials.Certificate(source), name=APP_NAME)
    return _app


def _send_all(key, tokens, title, body, data, logger):
    try:
        app = _firebase(key)
        if app is None:
            return
        from firebase_admin import messaging
    except Exception:
        logger.exception('FCM setup failed; push skipped')
        return
    for token in tokens:
        try:
            messaging.send(messaging.Message(notification=messaging.Notification(title=title, body=body),
                                             data=data, token=token), app=app)
        except Exception as exc:  # one stale token must not stop the rest
            logger.warning('FCM send failed token=%s...: %s', str(token)[:12], exc)


def save_notification(user_id, kind, reference_id, title, message):
    """Row in hfg-user-onboard's notifications table; committed on its own."""
    try:
        if not _has('notifications'):
            return False
        db.session.execute(text('''INSERT INTO notifications(id,user_id,type,reference_id,title,message,is_read,created_at)
            VALUES (:id,:uid,:type,:ref,:title,:message,false,now())'''),
            {'id': str(uuid.uuid4()), 'uid': int(user_id), 'type': kind[:64], 'ref': str(reference_id)[:64],
             'title': title[:255], 'message': message})
        db.session.commit()
        return True
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Notification row failed user=%s type=%s', user_id, kind)
        return False


def push(user_id, title, body, data, background=True):
    """FCM to every device the user registered. Data values are sent as strings."""
    try:
        if not _has('fcm_tokens'):
            return 0
        tokens = [r[0] for r in db.session.execute(text('SELECT token FROM fcm_tokens WHERE user_id=:uid'),
                                                    {'uid': int(user_id)}) if r[0]]
        db.session.rollback()  # leave no read transaction open
    except Exception:
        db.session.rollback()
        current_app.logger.exception('FCM token lookup failed user=%s', user_id)
        return 0
    if not tokens:
        return 0
    key = current_app.config.get('FIREBASE_KEY') or os.getenv('FIREBASE_KEY')
    if not key:
        current_app.logger.info('FIREBASE_KEY not set; push skipped user=%s', user_id)
        return 0
    payload = {str(k): '' if v is None else str(v) for k, v in (data or {}).items()}
    logger = current_app.logger
    if background:
        threading.Thread(target=_send_all, args=(key, tokens, title, body, payload, logger),
                         name='gamer-push', daemon=True).start()
    else:
        _send_all(key, tokens, title, body, payload, logger)
    return len(tokens)
