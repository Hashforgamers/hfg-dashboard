"""Instagram for cafes, through the Instagram API with Instagram Login.

Each cafe connects its own Instagram professional (business or creator) account.
Its long-lived user token is stored encrypted and never reaches the browser; every
call to Meta is made here with that cafe's own token, so a cafe can only ever see
and change its own posts, comments and messages.

Meta does not give any app the list of who follows an account. The overview shows
the follower count and the audience breakdown (city, age, gender) instead.

Environment (dashboard service):
  INSTAGRAM_APP_ID, INSTAGRAM_APP_SECRET  Instagram app ID and secret (Meta app > Instagram > API setup
                                          with Instagram login), not the Facebook app ID.
  INSTAGRAM_REDIRECT_URI                  The dashboard page Meta sends people back to, for example
                                          https://dashboard.hashforgamers.com/instagram. Must be listed as a
                                          valid OAuth redirect URI in the Meta app, character for character.
  INSTAGRAM_TOKEN_KEY                     Fernet key that encrypts stored tokens
                                          (python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())").
  INSTAGRAM_API_VERSION                   Optional, default v25.0.
"""
import json
import os
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone

import jwt
import requests
from flask import current_app
from sqlalchemy import text

from app.extension.extensions import db
from app.services.demo_mode import demo_hides_private as _demo_hides_private

GRAPH_HOST = 'https://graph.instagram.com'
AUTHORIZE_URL = 'https://www.instagram.com/oauth/authorize'
TOKEN_URL = 'https://api.instagram.com/oauth/access_token'
SCOPES = ('instagram_business_basic', 'instagram_business_manage_comments',
          'instagram_business_content_publish', 'instagram_business_manage_messages',
          'instagram_business_manage_insights')
STATE_PURPOSE = 'instagram_connect'
TIMEOUT = 20
CAPTION_LIMIT = 2200
MESSAGE_LIMIT = 1000
COMMENT_LIMIT = 300


class InstagramError(Exception):
    def __init__(self, message, status=400, code='instagram_error'):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


def _now():
    return datetime.now(timezone.utc)


def settings():
    return {
        'app_id': os.getenv('INSTAGRAM_APP_ID', '').strip(),
        'app_secret': os.getenv('INSTAGRAM_APP_SECRET', '').strip(),
        'redirect_uri': os.getenv('INSTAGRAM_REDIRECT_URI', '').strip(),
        'token_key': os.getenv('INSTAGRAM_TOKEN_KEY', '').strip(),
        'version': os.getenv('INSTAGRAM_API_VERSION', '').strip() or 'v25.0',
    }


def configured():
    c = settings()
    return all(c[k] for k in ('app_id', 'app_secret', 'redirect_uri', 'token_key'))


def _require_configured():
    if not configured():
        raise InstagramError('Instagram is not set up on Hash yet. Please contact Hash support.', 503, 'not_configured')


def _cipher():
    from cryptography.fernet import Fernet
    try:
        return Fernet(settings()['token_key'].encode())
    except (TypeError, ValueError) as error:
        raise InstagramError('Instagram token key on the server is invalid. Please contact Hash support.', 503, 'bad_key') from error


def _encrypt(token):
    return _cipher().encrypt(token.encode()).decode()


def _decrypt(value):
    from cryptography.fernet import InvalidToken
    try:
        return _cipher().decrypt(value.encode()).decode()
    except InvalidToken as error:
        raise InstagramError('Instagram needs to be connected again.', 409, 'reconnect') from error


# --------------------------------------------------------------------- Meta calls

def _meta_error(payload, status):
    error = (payload or {}).get('error') if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return InstagramError('Instagram did not respond. Please try again.', 502, 'meta_unavailable')
    code = error.get('code')
    sub = error.get('error_subcode')
    detail = str(error.get('error_user_msg') or error.get('message') or '')[:200]
    if code == 190:
        return InstagramError('Instagram access expired or was removed. Connect Instagram again.', 409, 'reconnect')
    if code == 10 and sub == 2534022:
        return InstagramError('Instagram only allows a reply within 24 hours of the customer\'s last message.', 409, 'outside_window')
    if code in (4, 17, 32, 613) or sub == 2207051:
        return InstagramError('Instagram is limiting requests right now. Please wait a few minutes and try again.', 429, 'rate_limited')
    if code == 9 or sub == 2207042:
        return InstagramError('This account has reached Instagram\'s daily posting limit. Try again tomorrow.', 429, 'publish_limit')
    if code in (10, 200, 3):
        return InstagramError('Instagram did not allow this. Reconnect Instagram and allow every permission it asks for.', 403, 'permission')
    message = detail or 'Instagram could not complete this request.'
    return InstagramError(message, 502 if status >= 500 else 400, 'meta_error')


def _request(method, url, **kwargs):
    try:
        response = requests.request(method, url, timeout=TIMEOUT, **kwargs)
    except requests.RequestException as error:
        raise InstagramError('Instagram did not respond. Please try again.', 502, 'meta_unavailable') from error
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if response.status_code >= 400 or (isinstance(payload, dict) and payload.get('error')):
        if response.status_code >= 400 and isinstance(payload, dict) and payload.get('error_type'):
            # api.instagram.com OAuth errors use a flat shape.
            payload = {'error': {'message': payload.get('error_message'), 'code': payload.get('code')}}
        error = _meta_error(payload, response.status_code)
        meta = (payload or {}).get('error') if isinstance(payload, dict) else None
        try:
            # Meta's own error (never the token) so a failed connect or post can be traced in the logs.
            current_app.logger.warning('Instagram API %s %s failed: http=%s code=%s subcode=%s type=%s message=%s',
                                       method, url.split('?')[0], response.status_code,
                                       (meta or {}).get('code'), (meta or {}).get('error_subcode'),
                                       (meta or {}).get('type'), str((meta or {}).get('message') or '')[:300])
        except RuntimeError:
            pass  # outside an app context
        raise error
    return payload if payload is not None else {}


def graph(method, path, token, params=None, data=None, json_body=None):
    url = f"{GRAPH_HOST}/{settings()['version']}/{path.lstrip('/')}"
    headers = {'Authorization': f'Bearer {token}'}
    return _request(method, url, params=params, data=data, json=json_body, headers=headers)


# --------------------------------------------------------------------- connect

def connect_url(vendor_id, actor):
    _require_configured()
    c = settings()
    issued = int(time.time())
    state = jwt.encode({'purpose': STATE_PURPOSE, 'vendor_id': int(vendor_id), 'actor': actor,
                        'nonce': secrets.token_urlsafe(12), 'iat': issued, 'exp': issued + 900},
                       current_app.config['JWT_SECRET_KEY'], algorithm='HS256')
    from urllib.parse import urlencode
    query = urlencode({'client_id': c['app_id'], 'redirect_uri': c['redirect_uri'], 'response_type': 'code',
                       'scope': ','.join(SCOPES), 'state': state, 'enable_fb_login': '0', 'force_reauth': 'true'})
    return f'{AUTHORIZE_URL}?{query}'


def _check_state(state, vendor_id):
    try:
        claims = jwt.decode(state or '', current_app.config['JWT_SECRET_KEY'], algorithms=['HS256'],
                            options={'require': ['exp', 'iat']})
    except jwt.ExpiredSignatureError as error:
        raise InstagramError('The Instagram sign-in took too long. Press Connect Instagram again.', 400, 'state_expired') from error
    except jwt.InvalidTokenError as error:
        raise InstagramError('This Instagram sign-in link is not valid. Press Connect Instagram again.', 400, 'state_invalid') from error
    if claims.get('purpose') != STATE_PURPOSE or claims.get('vendor_id') != int(vendor_id):
        raise InstagramError('This Instagram sign-in was started for a different cafe. Press Connect Instagram again.', 400, 'state_mismatch')


def connect(vendor_id, actor, code, state):
    _require_configured()
    _check_state(state, vendor_id)
    code = str(code or '').strip().removesuffix('#_')
    if not code or len(code) > 2048:
        raise InstagramError('Instagram did not return a sign-in code. Press Connect Instagram again.', 400, 'code_missing')
    try:
        return _connect(vendor_id, actor, code)
    except InstagramError as error:
        if error.code == 'permission':
            # Meta lets only testers in until the Hash app is approved for every account.
            raise InstagramError('Instagram has not approved Hash for this account yet. Please contact Hash support '
                                 'with your Instagram username.', 403, 'app_not_approved') from error
        raise


def _connect(vendor_id, actor, code):
    c = settings()
    short = _request('POST', TOKEN_URL, data={'client_id': c['app_id'], 'client_secret': c['app_secret'],
                                               'grant_type': 'authorization_code', 'redirect_uri': c['redirect_uri'],
                                               'code': code})
    if isinstance(short.get('data'), list) and short['data']:
        short = short['data'][0]
    short_token = short.get('access_token')
    if not short_token:
        raise InstagramError('Instagram did not return access. Press Connect Instagram again.', 502, 'meta_error')
    granted = short.get('permissions') or ''
    if isinstance(granted, list):
        granted = ','.join(granted)
    long = _request('GET', f'{GRAPH_HOST}/access_token', params={
        'grant_type': 'ig_exchange_token', 'client_secret': c['app_secret'], 'access_token': short_token})
    token = long.get('access_token')
    expires_in = int(long.get('expires_in') or 0)
    if not token or expires_in <= 0:
        raise InstagramError('Instagram did not return long-term access. Press Connect Instagram again.', 502, 'meta_error')
    me = graph('GET', 'me', token, params={'fields': 'user_id,username'})
    ig_user_id = str(me.get('user_id') or me.get('id') or short.get('user_id') or '')
    if not ig_user_id:
        raise InstagramError('Instagram did not return the account. Press Connect Instagram again.', 502, 'meta_error')
    taken = db.session.execute(text('SELECT vendor_id FROM instagram_accounts WHERE ig_user_id=:ig AND vendor_id<>:v'),
                               {'ig': ig_user_id, 'v': vendor_id}).first()
    if taken:
        raise InstagramError('This Instagram account is already connected to another cafe on Hash. Disconnect it there first.', 409, 'in_use')
    db.session.execute(text('''
        INSERT INTO instagram_accounts(vendor_id, ig_user_id, username, token_encrypted, token_expires_at,
                                       token_refreshed_at, scopes, connected_by, connected_at, last_error)
        VALUES(:v, :ig, :u, :t, :exp, now(), :scopes, :actor, now(), NULL)
        ON CONFLICT(vendor_id) DO UPDATE SET ig_user_id=:ig, username=:u, token_encrypted=:t, token_expires_at=:exp,
            token_refreshed_at=now(), scopes=:scopes, connected_by=:actor, connected_at=now(), last_error=NULL'''),
        {'v': vendor_id, 'ig': ig_user_id, 'u': str(me.get('username') or '')[:64], 't': _encrypt(token),
         'exp': _now() + timedelta(seconds=expires_in), 'scopes': str(granted)[:500], 'actor': actor[:80]})
    db.session.commit()
    return status(vendor_id)


def disconnect(vendor_id):
    db.session.execute(text('DELETE FROM instagram_accounts WHERE vendor_id=:v'), {'v': vendor_id})
    db.session.commit()


def _account(vendor_id, required=True):
    row = db.session.execute(text('SELECT * FROM instagram_accounts WHERE vendor_id=:v'), {'v': vendor_id}).mappings().first()
    if row is not None and _demo_hides_private():
        row = None  # public demo: read as if nothing is connected
    if not row and required:
        raise InstagramError('Connect your Instagram account first.', 409, 'not_connected')
    return row


def _refresh(row):
    token = _decrypt(row['token_encrypted'])
    refreshed = _request('GET', f'{GRAPH_HOST}/refresh_access_token',
                         params={'grant_type': 'ig_refresh_token', 'access_token': token})
    new_token = refreshed.get('access_token')
    expires_in = int(refreshed.get('expires_in') or 0)
    if not new_token or expires_in <= 0:
        raise InstagramError('Instagram did not renew access.', 502, 'meta_error')
    db.session.execute(text('''UPDATE instagram_accounts SET token_encrypted=:t, token_expires_at=:exp,
        token_refreshed_at=now(), last_error=NULL WHERE vendor_id=:v'''),
        {'t': _encrypt(new_token), 'exp': _now() + timedelta(seconds=expires_in), 'v': row['vendor_id']})
    db.session.commit()
    return new_token


def _needs_refresh(row):
    now = _now()
    return row['token_refreshed_at'] < now - timedelta(hours=24) and row['token_expires_at'] < now + timedelta(days=30)


def account_token(vendor_id):
    """The cafe's token and account, renewing the token quietly when it is due."""
    _require_configured()
    row = _account(vendor_id)
    if row['token_expires_at'] <= _now():
        raise InstagramError('Instagram access expired. Connect Instagram again.', 409, 'reconnect')
    token = _decrypt(row['token_encrypted'])
    if _needs_refresh(row):
        try:
            token = _refresh(row)
        except InstagramError as error:
            if error.code == 'reconnect':
                raise
            current_app.logger.warning('Instagram token refresh failed for vendor %s: %s', vendor_id, error.message)
    return token, row


def refresh_due_tokens(limit=200):
    """Renew tokens that would otherwise lapse. Runs inside the service every few hours
    (start_refresh_worker); `flask instagram-refresh-tokens` does the same on demand.
    Each row is claimed with SKIP LOCKED, so several web workers can run this at once."""
    done = failed = 0
    seen = [0]
    for _ in range(limit):
        row = db.session.execute(text('''SELECT * FROM instagram_accounts
            WHERE token_expires_at > now() AND token_refreshed_at < now() - interval '24 hours'
              AND token_expires_at < now() + interval '30 days' AND vendor_id <> ALL(:seen)
            ORDER BY token_expires_at LIMIT 1 FOR UPDATE SKIP LOCKED'''), {'seen': seen}).mappings().first()
        if not row:
            db.session.commit()
            break
        seen.append(row['vendor_id'])
        try:
            _refresh(row)
            done += 1
        except InstagramError as error:
            db.session.rollback()
            db.session.execute(text('UPDATE instagram_accounts SET last_error=:e WHERE vendor_id=:v'),
                               {'e': error.message[:255], 'v': row['vendor_id']})
            db.session.commit()
            failed += 1
    return {'refreshed': done, 'failed': failed}


REFRESH_EVERY_SECONDS = 6 * 3600


def start_refresh_worker(app):
    """Keep every cafe's 60-day Instagram login alive without an external cron job.
    Set INSTAGRAM_REFRESH_WORKER=false to turn it off (for example if a cron runs the command)."""
    if app.config.get('TESTING') or os.getenv('INSTAGRAM_REFRESH_WORKER', 'true').strip().lower() == 'false':
        return
    import threading

    def run():
        stop = threading.Event()
        stop.wait(120)  # let the service finish starting first
        while True:
            with app.app_context():
                try:
                    if configured():
                        result = refresh_due_tokens()
                        if result['refreshed'] or result['failed']:
                            app.logger.info('Instagram token refresh: %s', result)
                except Exception:
                    db.session.rollback()
                    app.logger.exception('Instagram token refresh failed')
                finally:
                    db.session.remove()
            stop.wait(REFRESH_EVERY_SECONDS)
    threading.Thread(target=run, name='instagram-token-refresh', daemon=True).start()


def _mark_error(vendor_id, error):
    if error.code == 'reconnect':
        db.session.rollback()
        db.session.execute(text('UPDATE instagram_accounts SET last_error=:e WHERE vendor_id=:v'),
                           {'e': error.message[:255], 'v': vendor_id})
        db.session.commit()


def call(vendor_id, method, path, params=None, data=None, json_body=None, me=False):
    from app.services.demo_mode import DEMO_MESSAGE, side_effects_blocked
    if str(method).upper() != 'GET' and side_effects_blocked(vendor_id):
        raise InstagramError(DEMO_MESSAGE, 403, 'demo_mode')
    token, row = account_token(vendor_id)
    if me:
        path = path.replace('{ig}', row['ig_user_id'])
    try:
        return graph(method, path, token, params=params, data=data, json_body=json_body)
    except InstagramError as error:
        _mark_error(vendor_id, error)
        raise


# --------------------------------------------------------------------- read

PROFILE_FIELDS = 'user_id,username,name,profile_picture_url,followers_count,follows_count,media_count,biography,website'
MEDIA_FIELDS = 'id,caption,media_type,media_product_type,media_url,thumbnail_url,permalink,timestamp,like_count,comments_count'


def status(vendor_id):
    row = _account(vendor_id, required=False)
    base = {'configured': configured(), 'connected': bool(row)}
    if not row:
        return base
    base.update(username=row['username'], connected_at=row['connected_at'].isoformat(),
                token_expires_at=row['token_expires_at'].isoformat(), last_error=row['last_error'],
                missing_scopes=missing_scopes(row))
    if not configured():
        return base
    try:
        profile = call(vendor_id, 'GET', 'me', params={'fields': PROFILE_FIELDS})
    except InstagramError as error:
        base.update(needs_reconnect=error.code == 'reconnect', error=error.message)
        return base
    if profile.get('username') and profile['username'] != row['username']:
        db.session.execute(text('UPDATE instagram_accounts SET username=:u WHERE vendor_id=:v'),
                           {'u': profile['username'][:64], 'v': vendor_id})
        db.session.commit()
    base['profile'] = {k: profile.get(k) for k in ('username', 'name', 'profile_picture_url', 'followers_count',
                                                   'follows_count', 'media_count', 'biography', 'website')}
    return base


def missing_scopes(row):
    """Permissions this version asks for that the cafe's current login did not grant
    (connected before a feature was added). Unknown when Meta did not report them."""
    granted = {s.strip() for s in str(row['scopes'] or '').split(',') if s.strip()}
    return [s for s in SCOPES if s not in granted] if granted else []


def _total(item):
    value = (item.get('total_value') or {}).get('value')
    return value if isinstance(value, (int, float)) else None


def _safe(fn):
    try:
        return fn()
    except InstagramError as error:
        if error.code in ('reconnect', 'rate_limited'):
            raise
        return None


def _window(days, back=0):
    """Meta's day window: the last `days` days, or the same length `back` periods earlier."""
    until = int(time.time()) - back * days * 86400
    return {'period': 'day', 'since': until - days * 86400, 'until': until}


def follows(vendor_id, days):
    data = call(vendor_id, 'GET', '{ig}/insights', me=True, params=dict(
        _window(days), metric='follows_and_unfollows', metric_type='total_value', breakdown='follow_type'))
    out = {}
    for item in data.get('data', []):
        for breakdown in (item.get('total_value') or {}).get('breakdowns', []):
            for result in breakdown.get('results', []):
                key = (result.get('dimension_values') or [''])[0]
                out[{'FOLLOWER': 'followed', 'NON_FOLLOWER': 'unfollowed'}.get(key, key.lower())] = result.get('value')
    return out


def insights(vendor_id, days):
    days = 7 if int(days or 7) <= 7 else 28
    window = _window(days)

    def totals(back=0):
        data = call(vendor_id, 'GET', '{ig}/insights', me=True, params=dict(
            _window(days, back), metric='reach,views,accounts_engaged,total_interactions,profile_links_taps', metric_type='total_value'))
        return {item.get('name'): _total(item) for item in data.get('data', [])}

    def reach_daily():
        data = call(vendor_id, 'GET', '{ig}/insights', me=True, params=dict(window, metric='reach', metric_type='time_series'))
        points = []
        for item in data.get('data', []):
            for value in item.get('values', []):
                points.append({'date': str(value.get('end_time', ''))[:10], 'value': value.get('value') or 0})
        return points

    def audience(kind):
        data = call(vendor_id, 'GET', '{ig}/insights', me=True, params={
            'metric': 'follower_demographics', 'period': 'lifetime', 'metric_type': 'total_value',
            'timeframe': 'this_month', 'breakdown': kind})
        rows = []
        for item in data.get('data', []):
            for breakdown in (item.get('total_value') or {}).get('breakdowns', []):
                for result in breakdown.get('results', []):
                    rows.append({'label': ', '.join(result.get('dimension_values') or []), 'value': result.get('value') or 0})
        rows.sort(key=lambda r: r['value'], reverse=True)
        return rows[:8]

    return {
        'days': days,
        'totals': _safe(totals) or {},
        'previous': _safe(lambda: totals(1)) or {},
        'follows': _safe(lambda: follows(vendor_id, days)),
        'reach_daily': _safe(reach_daily) or [],
        'audience': {kind: _safe(lambda kind=kind: audience(kind)) for kind in ('city', 'age', 'gender')},
    }


def media(vendor_id, after=None, limit=24):
    params = {'fields': MEDIA_FIELDS, 'limit': max(1, min(int(limit or 24), 50))}
    if after:
        params['after'] = str(after)[:300]
    data = call(vendor_id, 'GET', 'me/media', params=params)
    cursor = ((data.get('paging') or {}).get('cursors') or {}).get('after') if (data.get('paging') or {}).get('next') else None
    return {'items': data.get('data', []), 'next': cursor}


COMMENT_FIELDS = 'id,text,username,timestamp,like_count,hidden,replies{id,text,username,timestamp,hidden}'


def comments(vendor_id, media_id):
    token, row = account_token(vendor_id)
    try:
        data = graph('GET', f'{_id(media_id)}/comments', token, params={'fields': COMMENT_FIELDS, 'limit': 50})
    except InstagramError as error:
        _mark_error(vendor_id, error)
        raise
    return [_comment(item, row['username']) for item in data.get('data', [])]


def _comment(item, own_username):
    replies = (item.get('replies') or {}).get('data', [])
    replies.sort(key=lambda r: r.get('timestamp') or '')
    return {'id': item.get('id'), 'text': item.get('text') or '', 'username': item.get('username') or '',
            'timestamp': item.get('timestamp'), 'like_count': item.get('like_count') or 0,
            'hidden': bool(item.get('hidden')), 'replies': replies,
            'answered': any((r.get('username') or '').lower() == (own_username or '').lower() for r in replies),
            'own': (item.get('username') or '').lower() == (own_username or '').lower()}


def recent_comments(vendor_id, posts=12):
    """Newest comments across the latest posts, newest first, for one inbox-style list."""
    token, row = account_token(vendor_id)
    try:
        recent = graph('GET', 'me/media', token, params={'fields': 'id,caption,media_type,media_url,thumbnail_url,permalink,timestamp,comments_count',
                                                          'limit': max(1, min(int(posts), 25))}).get('data', [])
        items = []
        for post in recent:
            if not post.get('comments_count'):
                continue
            data = graph('GET', f"{post['id']}/comments", token, params={'fields': COMMENT_FIELDS, 'limit': 50})
            summary = {'id': post['id'], 'caption': (post.get('caption') or '')[:120], 'permalink': post.get('permalink'),
                       'thumbnail': post.get('thumbnail_url') or post.get('media_url'), 'media_type': post.get('media_type')}
            for item in data.get('data', []):
                comment = _comment(item, row['username'])
                if comment['own']:
                    continue
                comment['media'] = summary
                items.append(comment)
    except InstagramError as error:
        _mark_error(vendor_id, error)
        raise
    items.sort(key=lambda c: c.get('timestamp') or '', reverse=True)
    return items[:150]


def _id(value):
    value = str(value or '').strip()
    if not value.isdigit() or len(value) > 40:
        raise InstagramError('Unknown Instagram item.', 404, 'not_found')
    return value


def _text(value, limit, label):
    value = str(value or '').strip()
    if not value:
        raise InstagramError(f'Write a {label} first.', 400, 'empty')
    if len(value) > limit:
        raise InstagramError(f'Keep the {label} under {limit} characters.', 400, 'too_long')
    return value


def reply_comment(vendor_id, comment_id, message):
    message = _text(message, COMMENT_LIMIT, 'reply')
    return call(vendor_id, 'POST', f'{_id(comment_id)}/replies', data={'message': message})


def hide_comment(vendor_id, comment_id, hide):
    call(vendor_id, 'POST', _id(comment_id), data={'hide': 'true' if hide else 'false'})
    return {'id': comment_id, 'hidden': bool(hide)}


def delete_comment(vendor_id, comment_id):
    call(vendor_id, 'DELETE', _id(comment_id))
    return {'id': comment_id, 'deleted': True}


# --------------------------------------------------------------------- messages

def conversations(vendor_id):
    token, row = account_token(vendor_id)
    try:
        data = graph('GET', 'me/conversations', token, params={
            'platform': 'instagram', 'limit': 25,
            'fields': 'id,updated_time,participants,messages.limit(1){id,message,from,created_time}'})
    except InstagramError as error:
        _mark_error(vendor_id, error)
        raise
    own = row['ig_user_id']
    items = []
    for conv in data.get('data', []):
        people = (conv.get('participants') or {}).get('data', [])
        other = next((p for p in people if str(p.get('id')) != own and (p.get('username') or '').lower() != (row['username'] or '').lower()), None) or {}
        last = ((conv.get('messages') or {}).get('data') or [{}])[0]
        items.append({'id': conv.get('id'), 'updated_time': conv.get('updated_time'),
                      'customer': {'id': other.get('id'), 'username': other.get('username')},
                      'last_message': {'text': last.get('message') or '', 'created_time': last.get('created_time'),
                                       'from_cafe': str((last.get('from') or {}).get('id')) == own} if last else None})
    return items


def conversation(vendor_id, conversation_id):
    conversation_id = str(conversation_id or '').strip()
    if not conversation_id or len(conversation_id) > 200 or '/' in conversation_id or '?' in conversation_id:
        raise InstagramError('Unknown conversation.', 404, 'not_found')
    token, row = account_token(vendor_id)
    try:
        data = graph('GET', conversation_id, token, params={
            'fields': 'participants,messages.limit(20){id,message,from,created_time}'})
    except InstagramError as error:
        _mark_error(vendor_id, error)
        raise
    own = row['ig_user_id']
    people = (data.get('participants') or {}).get('data', [])
    other = next((p for p in people if str(p.get('id')) != own and (p.get('username') or '').lower() != (row['username'] or '').lower()), None) or {}
    messages = []
    last_inbound = None
    for item in reversed((data.get('messages') or {}).get('data', [])):
        from_cafe = str((item.get('from') or {}).get('id')) == own
        messages.append({'id': item.get('id'), 'text': item.get('message') or '', 'created_time': item.get('created_time'),
                         'from_cafe': from_cafe})
        if not from_cafe:
            last_inbound = item.get('created_time')
    can_reply = False
    if last_inbound:
        try:
            when = datetime.strptime(last_inbound, '%Y-%m-%dT%H:%M:%S%z')
            can_reply = _now() - when < timedelta(hours=24)
        except ValueError:
            can_reply = True
    return {'id': conversation_id, 'customer': {'id': other.get('id'), 'username': other.get('username')},
            'messages': messages, 'can_reply': can_reply, 'last_customer_message_at': last_inbound}


def send_message(vendor_id, recipient_id, message):
    recipient_id = _id(recipient_id)
    message = _text(message, MESSAGE_LIMIT, 'message')
    if len(message.encode('utf-8')) > MESSAGE_LIMIT:
        raise InstagramError('This message is too long for Instagram. Shorten it a little.', 400, 'too_long')
    return call(vendor_id, 'POST', 'me/messages', json_body={'recipient': {'id': recipient_id}, 'message': {'text': message}})


# --------------------------------------------------------------------- publishing

IMAGE_TYPES = {'image/jpeg', 'image/png', 'image/webp', 'image/heic', 'image/heif'}
VIDEO_TYPES = {'video/mp4', 'video/quicktime'}
IMAGE_MAX = 8 * 1024 * 1024
VIDEO_MAX = 100 * 1024 * 1024


def _file_size(storage):
    stream = storage.stream
    position = stream.tell()
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(position)
    return size


def check_files(kind, files):
    if kind not in ('image', 'carousel', 'reel', 'story'):
        raise InstagramError('Choose a photo, carousel, reel or story.', 400, 'bad_kind')
    files = [f for f in files if f and f.filename]
    wanted = {'image': (1, 1), 'carousel': (2, 10), 'reel': (1, 1), 'story': (1, 1)}[kind]
    if not wanted[0] <= len(files) <= wanted[1]:
        raise InstagramError({'image': 'Add one photo.', 'carousel': 'Add 2 to 10 photos for a carousel.',
                              'reel': 'Add one video for a reel.', 'story': 'Add one photo or video for the story.'}[kind],
                             400, 'bad_files')
    for f in files:
        mimetype = (f.mimetype or '').lower()
        size = _file_size(f)
        if kind == 'reel' or (kind == 'story' and mimetype in VIDEO_TYPES):
            if mimetype not in VIDEO_TYPES:
                raise InstagramError('Videos must be MP4 or MOV.', 400, 'bad_type')
            if size > VIDEO_MAX:
                raise InstagramError('Keep the video under 100 MB.', 400, 'too_big')
        else:
            if mimetype not in IMAGE_TYPES:
                raise InstagramError('Stories must be a photo (JPG, PNG, WEBP, HEIC) or a video (MP4, MOV).' if kind == 'story'
                                     else 'Photos must be JPG, PNG, WEBP or HEIC.', 400, 'bad_type')
            if size > IMAGE_MAX:
                raise InstagramError('Keep each photo under 8 MB.', 400, 'too_big')
    return files


def _upload(vendor_id, storage, video):
    """Host the file on Cloudinary so Instagram can fetch it from a public URL."""
    import cloudinary
    import cloudinary.uploader
    cfg = current_app.config
    if not all(cfg.get(k) for k in ('CLOUDINARY_CLOUD_NAME', 'CLOUDINARY_API_KEY', 'CLOUDINARY_API_SECRET')):
        raise InstagramError('Uploads are not set up on Hash yet. Please contact Hash support.', 503, 'no_uploads')
    cloudinary.config(cloud_name=cfg['CLOUDINARY_CLOUD_NAME'], api_key=cfg['CLOUDINARY_API_KEY'],
                      api_secret=cfg['CLOUDINARY_API_SECRET'], secure=True)
    options = {'folder': f'INSTAGRAM_POSTS/vendor_{int(vendor_id)}', 'public_id': uuid.uuid4().hex,
               'overwrite': False, 'resource_type': 'video' if video else 'image'}
    # Instagram accepts JPEG photos and MP4 (H.264/AAC) reels only.
    if video:
        options.update(format='mp4', eager=[{'video_codec': 'h264', 'audio_codec': 'aac', 'format': 'mp4'}])
    else:
        options.update(format='jpg', transformation=[{'width': 1440, 'crop': 'limit', 'quality': 'auto:good'}])
    try:
        result = cloudinary.uploader.upload(storage.stream, **options)
    except Exception as error:  # cloudinary raises its own error types
        current_app.logger.warning('Instagram upload failed for vendor %s: %s', vendor_id, error)
        raise InstagramError('The file could not be uploaded. Please try again.', 502, 'upload_failed') from error
    if video:
        eager = (result.get('eager') or [{}])[0]
        return eager.get('secure_url') or result['secure_url']
    return result['secure_url']


def _is_video(kind, storage):
    return kind == 'reel' or (kind == 'story' and (storage.mimetype or '').lower() in VIDEO_TYPES)


def _caption(value):
    caption = str(value or '').strip()
    if len(caption) > CAPTION_LIMIT:
        raise InstagramError(f'Keep the caption under {CAPTION_LIMIT} characters.', 400, 'too_long')
    if caption.count('#') > 30:
        raise InstagramError('Instagram allows up to 30 hashtags in a caption.', 400, 'too_many_tags')
    return caption


def _client_id(value):
    if not value:
        return str(uuid.uuid4())
    try:
        return str(uuid.UUID(str(value)))
    except ValueError as error:
        raise InstagramError('Refresh the page and try posting again.', 400, 'bad_client_id') from error


def create_post(vendor_id, actor, kind, caption, files, client_id=None):
    """Upload the files and record the post; publishing happens in advance_post, which the
    dashboard polls. The request stays short, and the browser's client_id makes a retry of the
    same post return the first one instead of posting twice."""
    post_id = _client_id(client_id)
    existing = db.session.execute(text('SELECT * FROM instagram_posts WHERE id=:id'), {'id': post_id}).mappings().first()
    if existing:
        if existing['vendor_id'] != vendor_id:
            raise InstagramError('Refresh the page and try posting again.', 409, 'bad_client_id')
        return _post_out(existing)
    caption = '' if kind == 'story' else _caption(caption)
    files = check_files(kind, files)
    account_token(vendor_id)
    urls = [_upload(vendor_id, f, _is_video(kind, f)) for f in files]
    db.session.execute(text('''INSERT INTO instagram_posts(id, vendor_id, kind, caption, media_urls, status, created_by)
        VALUES(:id, :v, :k, :c, CAST(:urls AS jsonb), 'uploaded', :actor) ON CONFLICT(id) DO NOTHING'''),
        {'id': post_id, 'v': vendor_id, 'k': kind, 'c': caption, 'urls': json.dumps(urls), 'actor': actor[:80]})
    db.session.commit()
    return _post_out(_post_row(vendor_id, post_id))


def _post_row(vendor_id, post_id, lock=False):
    try:
        post_id = str(uuid.UUID(str(post_id)))
    except ValueError as error:
        raise InstagramError('Unknown post.', 404, 'not_found') from error
    query = 'SELECT * FROM instagram_posts WHERE id=:id AND vendor_id=:v' + (' FOR UPDATE' if lock else '')
    row = db.session.execute(text(query), {'id': post_id, 'v': vendor_id}).mappings().first()
    if not row:
        raise InstagramError('Unknown post.', 404, 'not_found')
    return row


def _post_out(row):
    # 'uploaded' (files hosted, Instagram not asked yet) is still "processing" to the dashboard.
    status = 'processing' if row['status'] == 'uploaded' else row['status']
    return {'id': row['id'], 'kind': row['kind'], 'status': status, 'media_id': row['media_id'],
            'permalink': row['permalink'], 'error': row['error'], 'created_at': row['created_at'].isoformat()}


RETRYABLE = ('meta_unavailable', 'rate_limited')


def _set_post(post_id, **values):
    sets = ', '.join(f'{key}=:{key}' for key in values)
    db.session.execute(text(f'UPDATE instagram_posts SET {sets}, updated_at=now() WHERE id=:id'), dict(values, id=post_id))
    db.session.commit()


def _create_container(token, ig, kind, caption, urls):
    if kind == 'image':
        return graph('POST', f'{ig}/media', token, data={'image_url': urls[0], 'caption': caption})['id']
    if kind == 'reel':
        return graph('POST', f'{ig}/media', token, data={'media_type': 'REELS', 'video_url': urls[0],
                                                          'caption': caption, 'share_to_feed': 'true'})['id']
    if kind == 'story':
        # Stories take no caption. Videos were stored as .mp4 by _upload.
        source = 'video_url' if urls[0].lower().endswith('.mp4') else 'image_url'
        return graph('POST', f'{ig}/media', token, data={'media_type': 'STORIES', source: urls[0]})['id']
    children = [graph('POST', f'{ig}/media', token, data={'image_url': url, 'is_carousel_item': 'true'})['id'] for url in urls]
    return graph('POST', f'{ig}/media', token, data={'media_type': 'CAROUSEL', 'children': ','.join(children),
                                                      'caption': caption})['id']


def advance_post(vendor_id, post_id):
    """Move a post one step: ask Instagram to fetch the files, then publish once it has processed
    them. Safe to call repeatedly and from several tabs: the row lock lets one caller act at a time,
    and a container is never published twice."""
    row = _post_row(vendor_id, post_id)
    if row['status'] in ('published', 'failed'):
        return _post_out(row)
    token, account = account_token(vendor_id)
    row = _post_row(vendor_id, post_id, lock=True)
    post_id = row['id']
    try:
        if row['status'] == 'uploaded':
            container = _create_container(token, account['ig_user_id'], row['kind'], row['caption'], row['media_urls'] or [])
            _set_post(post_id, container_id=str(container), status='processing')
        elif row['status'] == 'processing':
            state = graph('GET', row['container_id'], token, params={'fields': 'status_code,status'})
            code = state.get('status_code')
            if code in ('ERROR', 'EXPIRED'):
                _set_post(post_id, status='failed', error=('Instagram could not process this file. ' + str(state.get('status') or ''))[:255])
            elif code == 'PUBLISHED':
                # Published by an earlier call whose reply was lost: never publish again.
                _set_post(post_id, status='published', error=None)
            elif code == 'FINISHED':
                published = graph('POST', f"{account['ig_user_id']}/media_publish", token, data={'creation_id': row['container_id']})
                _set_post(post_id, status='published', media_id=str(published['id']), error=None)
            else:
                db.session.commit()
        else:
            db.session.commit()
    except InstagramError as error:
        db.session.rollback()
        if error.code not in RETRYABLE:
            _set_post(post_id, status='failed', error=error.message[:255])
            _mark_error(vendor_id, error)
    row = _post_row(vendor_id, post_id)
    if row['status'] == 'published' and not row['permalink']:
        try:
            media_id = row['media_id']
            if not media_id:
                latest = graph('GET', 'me/media', token, params={'fields': 'id,permalink', 'limit': 1}).get('data') or [{}]
                media_id, link = latest[0].get('id'), latest[0].get('permalink')
            else:
                link = graph('GET', media_id, token, params={'fields': 'permalink'}).get('permalink')
            if link:
                _set_post(post_id, media_id=media_id and str(media_id), permalink=link[:255])
                row = _post_row(vendor_id, post_id)
        except InstagramError:
            db.session.rollback()  # the post is live; the link is only a convenience
    return _post_out(row)


def recent_posts(vendor_id):
    rows = db.session.execute(text('''SELECT * FROM instagram_posts WHERE vendor_id=:v
        ORDER BY created_at DESC LIMIT 10'''), {'v': vendor_id}).mappings().all()
    return [_post_out(r) for r in rows]


def publishing_quota(vendor_id):
    data = call(vendor_id, 'GET', '{ig}/content_publishing_limit', me=True, params={'fields': 'quota_usage,config'})
    item = (data.get('data') or [{}])[0]
    return {'used': item.get('quota_usage'), 'total': (item.get('config') or {}).get('quota_total')}



# --------------------------------------------------------------------- stories and post insights

# What Instagram reports per kind of media (Instagram Media Insights reference). `impressions`
# and the old video metrics are gone for new media; `views` replaced them.
MEDIA_METRICS = {
    'FEED': ('reach', 'views', 'likes', 'comments', 'saved', 'shares', 'total_interactions', 'profile_visits', 'follows'),
    'REELS': ('reach', 'views', 'likes', 'comments', 'saved', 'shares', 'total_interactions', 'ig_reels_avg_watch_time'),
    'STORY': ('reach', 'views', 'replies', 'shares', 'total_interactions', 'profile_visits', 'follows', 'navigation'),
}
BASIC_METRICS = ('reach', 'views', 'total_interactions')
STORY_FIELDS = 'id,media_type,media_product_type,media_url,thumbnail_url,permalink,timestamp'


def _metric_values(payload):
    out = {}
    for item in payload.get('data', []):
        value = _total(item)
        if value is None:
            values = item.get('values') or []
            value = values[0].get('value') if values and isinstance(values[0].get('value'), (int, float)) else None
        out[item.get('name')] = value
    return out


def _media_insights(token, media_id, product_type):
    """One media's numbers. Falls back to the basic set when Instagram refuses a metric for this
    media (older posts, carousels), and to None when it has no numbers at all (a story with fewer
    than 5 views, or one older than 24 hours)."""
    metrics = MEDIA_METRICS.get(product_type or 'FEED', MEDIA_METRICS['FEED'])
    for wanted in (metrics, BASIC_METRICS):
        try:
            return _metric_values(graph('GET', f'{media_id}/insights', token, params={'metric': ','.join(wanted)}))
        except InstagramError as error:
            if error.code in ('reconnect', 'rate_limited'):
                raise
    return None


def media_insights(vendor_id, media_id):
    media_id = _id(media_id)
    token, _ = account_token(vendor_id)
    try:
        info = graph('GET', media_id, token, params={'fields': 'id,media_type,media_product_type,timestamp'})
        product = info.get('media_product_type') or 'FEED'
        return {'id': media_id, 'media_product_type': product, 'metrics': _media_insights(token, media_id, product)}
    except InstagramError as error:
        _mark_error(vendor_id, error)
        raise


def _many_insights(token, items):
    """Insights for several media at once; each is a separate Meta call, so run a few in parallel."""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda m: _safe(lambda: _media_insights(token, m['id'], m.get('media_product_type'))), items))
    for item, metrics in zip(items, results):
        item['metrics'] = metrics
    return items


def stories(vendor_id):
    """Stories live right now (the last 24 hours), each with its views, replies and taps."""
    token, row = account_token(vendor_id)
    try:
        data = graph('GET', f"{row['ig_user_id']}/stories", token, params={'fields': STORY_FIELDS, 'limit': 50})
        items = [dict(item, media_product_type='STORY') for item in data.get('data', [])]
        items.sort(key=lambda s: s.get('timestamp') or '', reverse=True)
        return _many_insights(token, items)
    except InstagramError as error:
        _mark_error(vendor_id, error)
        raise


def content_performance(vendor_id, limit=12):
    """The latest posts with reach, views, saves and shares, so the cafe can see what works."""
    token, _ = account_token(vendor_id)
    try:
        data = graph('GET', 'me/media', token, params={'fields': MEDIA_FIELDS, 'limit': max(1, min(int(limit or 12), 25))})
        return _many_insights(token, data.get('data', []))
    except InstagramError as error:
        _mark_error(vendor_id, error)
        raise
