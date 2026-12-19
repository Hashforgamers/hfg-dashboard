"""Meta ads for cafes: boost Instagram posts and follow ad campaigns, through the Marketing API.

Ads cannot run on the Instagram login that the rest of the Instagram page uses: the Marketing API
only accepts a Facebook login with `ads_management`, on an ad account the person can advertise
from, and the Instagram account must be linked to a Facebook Page. So a cafe connects Meta ads
as a second, optional step on the Instagram page. Its token is stored encrypted (with the same
INSTAGRAM_TOKEN_KEY) and never reaches the browser.

Every boost is created paused, step by step (campaign, ad set, creative, ad), and switched on only
once every step worked; when a step fails, the half-made campaign is deleted, so a cafe is never
billed for something it did not see confirmed. The browser's client_id makes a retried boost
return the first one instead of creating two.

Environment (dashboard service):
  META_APP_ID, META_APP_SECRET   The Meta app's own App ID and App secret (App settings > Basic).
                                 Not the Instagram app ID/secret.
  META_LOGIN_CONFIG_ID           Optional. A Facebook Login for Business configuration ID. With a
                                 "System-user access token" configuration the token never expires.
                                 Without it the classic permission list below is requested.
  META_REDIRECT_URI              Optional, defaults to INSTAGRAM_REDIRECT_URI. Must be listed under
                                 Facebook Login > Settings > Valid OAuth Redirect URIs.
  META_API_VERSION               Optional, default v25.0.
"""
import json
import os
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import jwt
import requests
from flask import current_app
from sqlalchemy import text

from app.extension.extensions import db
from app.services import instagram_service as ig
from app.services.instagram_service import InstagramError
from app.services.demo_mode import demo_hides_private as _demo_hides_private

GRAPH_HOST = 'https://graph.facebook.com'
SCOPES = ('ads_management', 'ads_read', 'business_management', 'pages_show_list',
          'pages_read_engagement', 'instagram_basic')
STATE_PURPOSE = 'meta_ads_connect'
TIMEOUT = 25

# Goals a cafe picks from, in plain words, and what Meta needs for each.
GOALS = {
    'reach': {'objective': 'OUTCOME_AWARENESS', 'optimization_goal': 'REACH', 'destination_type': None,
              'result': 'reach', 'result_label': 'Accounts reached'},
    'engagement': {'objective': 'OUTCOME_ENGAGEMENT', 'optimization_goal': 'POST_ENGAGEMENT', 'destination_type': 'ON_POST',
                   'result': 'post_engagement', 'result_label': 'Engagements'},
    'messages': {'objective': 'OUTCOME_ENGAGEMENT', 'optimization_goal': 'CONVERSATIONS', 'destination_type': 'INSTAGRAM_DIRECT',
                 'result': 'onsite_conversion.messaging_conversation_started_7d', 'result_label': 'Chats started'},
    'website': {'objective': 'OUTCOME_TRAFFIC', 'optimization_goal': 'LINK_CLICKS', 'destination_type': 'WEBSITE',
                'result': 'link_click', 'result_label': 'Link clicks'},
}
OBJECTIVE_RESULTS = {'OUTCOME_AWARENESS': 'reach', 'OUTCOME_ENGAGEMENT': 'post_engagement', 'OUTCOME_TRAFFIC': 'link_click',
                     'OUTCOME_LEADS': 'lead', 'OUTCOME_SALES': 'offsite_conversion', 'OUTCOME_APP_PROMOTION': 'app_install'}
# Currencies Meta counts in whole units (no paise/cents) when setting budgets.
WHOLE_UNIT_CURRENCIES = {'CLP', 'COP', 'CRC', 'HUF', 'ISK', 'IDR', 'JPY', 'KRW', 'PYG', 'TWD', 'VND'}
ACCOUNT_STATUS = {1: 'active', 2: 'disabled', 3: 'unsettled', 7: 'pending_review', 8: 'pending_settlement',
                  9: 'grace_period', 100: 'pending_closure', 101: 'closed'}
LIVE_CAMPAIGN_STATES = ['ACTIVE', 'PAUSED', 'IN_PROCESS', 'WITH_ISSUES']
MAX_DAYS = 30
MAX_DAILY_BUDGET = 100000  # in major units, a guard against a typo like 50000 instead of 500


def _now():
    return datetime.now(timezone.utc)


def settings():
    return {
        'app_id': os.getenv('META_APP_ID', '').strip(),
        'app_secret': os.getenv('META_APP_SECRET', '').strip(),
        'config_id': os.getenv('META_LOGIN_CONFIG_ID', '').strip(),
        'redirect_uri': os.getenv('META_REDIRECT_URI', '').strip() or os.getenv('INSTAGRAM_REDIRECT_URI', '').strip(),
        'version': os.getenv('META_API_VERSION', '').strip() or 'v25.0',
    }


def configured():
    c = settings()
    return bool(c['app_id'] and c['app_secret'] and c['redirect_uri'] and os.getenv('INSTAGRAM_TOKEN_KEY', '').strip())


def _require_configured():
    if not configured():
        raise InstagramError('Meta ads are not set up on Hash yet. Please contact Hash support.', 503, 'ads_not_configured')


# --------------------------------------------------------------------- Meta calls

def _error(payload, status):
    error = (payload or {}).get('error') if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return InstagramError('Meta did not respond. Please try again.', 502, 'meta_unavailable')
    code = error.get('code')
    # Ads errors carry a readable title and message meant for the advertiser: show those.
    user_msg = ' '.join(str(x) for x in (error.get('error_user_title'), error.get('error_user_msg')) if x).strip()
    if code == 190:
        return InstagramError('Meta ads access expired or was removed. Connect Meta ads again.', 409, 'ads_reconnect')
    if code in (4, 17, 32, 613, 80000, 80004, 80014):
        return InstagramError('Meta is limiting requests right now. Please wait a few minutes and try again.', 429, 'rate_limited')
    if code in (10, 200, 294) or (isinstance(code, int) and 200 <= code < 300):
        return InstagramError(user_msg or 'Meta did not allow this. Reconnect Meta ads and allow every permission it asks for, '
                              'and check you are an admin or advertiser on the ad account.', 403, 'ads_permission')
    message = user_msg or str(error.get('message') or 'Meta could not complete this request.')
    return InstagramError(message[:300], 502 if status >= 500 else 400, 'ads_error')


def _request(method, url, **kwargs):
    try:
        response = requests.request(method, url, timeout=TIMEOUT, **kwargs)
    except requests.RequestException as error:
        raise InstagramError('Meta did not respond. Please try again.', 502, 'meta_unavailable') from error
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if response.status_code >= 400 or (isinstance(payload, dict) and payload.get('error')):
        raise _error(payload, response.status_code)
    return payload if payload is not None else {}


def graph(method, path, token, params=None, data=None):
    url = f"{GRAPH_HOST}/{settings()['version']}/{path.lstrip('/')}"
    return _request(method, url, params=params, data=data, headers={'Authorization': f'Bearer {token}'})


def _form(values):
    """Marketing API form fields: nested values go as JSON strings."""
    return {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in values.items() if v is not None}


# --------------------------------------------------------------------- connect

def connect_url(vendor_id, actor):
    _require_configured()
    ig._account(vendor_id)  # Instagram first: ads boost its posts
    c = settings()
    issued = int(time.time())
    state = jwt.encode({'purpose': STATE_PURPOSE, 'vendor_id': int(vendor_id), 'actor': actor,
                        'nonce': secrets.token_urlsafe(12), 'iat': issued, 'exp': issued + 900},
                       current_app.config['JWT_SECRET_KEY'], algorithm='HS256')
    query = {'client_id': c['app_id'], 'redirect_uri': c['redirect_uri'], 'response_type': 'code', 'state': state}
    if c['config_id']:
        query['config_id'] = c['config_id']
    else:
        query['scope'] = ','.join(SCOPES)
        query['auth_type'] = 'rerequest'
    return f"https://www.facebook.com/{c['version']}/dialog/oauth?{urlencode(query)}"


def _check_state(state, vendor_id):
    try:
        claims = jwt.decode(state or '', current_app.config['JWT_SECRET_KEY'], algorithms=['HS256'],
                            options={'require': ['exp', 'iat']})
    except jwt.ExpiredSignatureError as error:
        raise InstagramError('The Meta sign-in took too long. Press Connect Meta ads again.', 400, 'state_expired') from error
    except jwt.InvalidTokenError as error:
        raise InstagramError('This Meta sign-in link is not valid. Press Connect Meta ads again.', 400, 'state_invalid') from error
    if claims.get('purpose') != STATE_PURPOSE or claims.get('vendor_id') != int(vendor_id):
        raise InstagramError('This Meta sign-in was started for a different cafe. Press Connect Meta ads again.', 400, 'state_mismatch')


def connect(vendor_id, actor, code, state):
    _require_configured()
    _check_state(state, vendor_id)
    code = str(code or '').strip().removesuffix('#_')
    if not code or len(code) > 2048:
        raise InstagramError('Meta did not return a sign-in code. Press Connect Meta ads again.', 400, 'code_missing')
    c = settings()
    oauth = f"{GRAPH_HOST}/{c['version']}/oauth/access_token"
    first = _request('GET', oauth, params={'client_id': c['app_id'], 'client_secret': c['app_secret'],
                                           'redirect_uri': c['redirect_uri'], 'code': code})
    token = first.get('access_token')
    if not token:
        raise InstagramError('Meta did not return access. Press Connect Meta ads again.', 502, 'ads_error')
    expires_in = first.get('expires_in')
    if expires_in and int(expires_in) < 7 * 86400:
        # A short user token: swap it for the 60-day one. (A Login for Business system-user
        # token comes back without expires_in and never expires.)
        long = _request('GET', oauth, params={'grant_type': 'fb_exchange_token', 'client_id': c['app_id'],
                                              'client_secret': c['app_secret'], 'fb_exchange_token': token})
        token = long.get('access_token') or token
        expires_in = long.get('expires_in') or expires_in
    me = graph('GET', 'me', token, params={'fields': 'id,name'})
    granted = []
    try:
        granted = [p['permission'] for p in graph('GET', 'me/permissions', token).get('data', []) if p.get('status') == 'granted']
    except InstagramError:
        pass
    expires_at = _now() + timedelta(seconds=int(expires_in)) if expires_in else None
    db.session.execute(text('''
        INSERT INTO meta_ad_connections(vendor_id, fb_user_id, fb_user_name, token_encrypted, token_expires_at, scopes,
                                        connected_by, connected_at, last_error)
        VALUES(:v, :u, :n, :t, :exp, :scopes, :actor, now(), NULL)
        ON CONFLICT(vendor_id) DO UPDATE SET fb_user_id=:u, fb_user_name=:n, token_encrypted=:t, token_expires_at=:exp,
            scopes=:scopes, connected_by=:actor, connected_at=now(), last_error=NULL'''),
        {'v': vendor_id, 'u': str(me.get('id') or '')[:64], 'n': str(me.get('name') or '')[:120], 't': ig._encrypt(token),
         'exp': expires_at, 'scopes': ','.join(granted)[:500], 'actor': actor[:80]})
    db.session.commit()
    _auto_select(vendor_id, token)
    return status(vendor_id)


def disconnect(vendor_id):
    db.session.execute(text('DELETE FROM meta_ad_connections WHERE vendor_id=:v'), {'v': vendor_id})
    db.session.commit()


def _connection(vendor_id, required=True):
    row = db.session.execute(text('SELECT * FROM meta_ad_connections WHERE vendor_id=:v'), {'v': vendor_id}).mappings().first()
    if row is not None and _demo_hides_private():
        row = None  # public demo: read as if nothing is connected
    if not row and required:
        raise InstagramError('Connect Meta ads first.', 409, 'ads_not_connected')
    return row


def _token(row):
    if row['token_expires_at'] and row['token_expires_at'] <= _now():
        raise InstagramError('Meta ads access expired. Connect Meta ads again.', 409, 'ads_reconnect')
    return ig._decrypt(row['token_encrypted'])


def _call(vendor_id, row, method, path, params=None, data=None):
    try:
        return graph(method, path, _token(row), params=params, data=data)
    except InstagramError as error:
        if error.code == 'ads_reconnect':
            db.session.rollback()
            db.session.execute(text('UPDATE meta_ad_connections SET last_error=:e WHERE vendor_id=:v'),
                               {'e': error.message[:255], 'v': vendor_id})
            db.session.commit()
        raise


AD_ACCOUNT_FIELDS = 'id,account_id,name,currency,account_status,disable_reason,min_daily_budget,funding_source,business{name}'


def _choices(token):
    accounts = graph('GET', 'me/adaccounts', token, params={'fields': AD_ACCOUNT_FIELDS, 'limit': 50}).get('data', [])
    pages = graph('GET', 'me/accounts', token, params={'fields': 'id,name,instagram_business_account{id,username}',
                                                       'limit': 100}).get('data', [])
    return accounts, pages


def _account_out(item):
    status_code = item.get('account_status')
    return {'id': item.get('id'), 'name': item.get('name') or item.get('account_id'), 'currency': item.get('currency'),
            'status': ACCOUNT_STATUS.get(status_code, 'unknown'), 'min_daily_budget': _major(item.get('min_daily_budget'), item.get('currency')),
            'has_payment_method': bool(item.get('funding_source')), 'business': (item.get('business') or {}).get('name')}


def _page_out(item):
    linked = item.get('instagram_business_account') or {}
    return {'id': item.get('id'), 'name': item.get('name'), 'instagram_id': linked.get('id'), 'instagram_username': linked.get('username')}


def _save_selection(vendor_id, account, page):
    db.session.execute(text('''UPDATE meta_ad_connections SET ad_account_id=:a, ad_account_name=:an, currency=:c,
        page_id=:p, page_name=:pn, ig_user_id=:ig WHERE vendor_id=:v'''),
        {'a': account and account['id'], 'an': account and str(account.get('name') or '')[:120],
         'c': account and account.get('currency'), 'p': page and page['id'], 'pn': page and str(page.get('name') or '')[:120],
         'ig': page and (page.get('instagram_business_account') or {}).get('id'), 'v': vendor_id})
    db.session.commit()


def _auto_select(vendor_id, token):
    """Pick the Page linked to the cafe's connected Instagram, and the ad account when there is only one."""
    accounts, pages = _choices(token)
    igrow = ig._account(vendor_id, required=False)
    own = igrow and igrow['ig_user_id']
    page = next((p for p in pages if (p.get('instagram_business_account') or {}).get('id') == own), None)
    active = [a for a in accounts if a.get('account_status') == 1]
    account = active[0] if len(active) == 1 else (accounts[0] if len(accounts) == 1 else None)
    _save_selection(vendor_id, account, page)


def save_settings(vendor_id, ad_account_id, page_id):
    row = _connection(vendor_id)
    accounts, pages = _choices(_token(row))
    account = next((a for a in accounts if a.get('id') == str(ad_account_id or '')), None)
    page = next((p for p in pages if p.get('id') == str(page_id or '')), None)
    if ad_account_id and not account:
        raise InstagramError('That ad account is not available to this Meta login.', 400, 'bad_ad_account')
    if page_id and not page:
        raise InstagramError('That Facebook Page is not available to this Meta login.', 400, 'bad_page')
    _save_selection(vendor_id, account, page)
    return status(vendor_id)


def status(vendor_id):
    row = _connection(vendor_id, required=False)
    out = {'configured': configured(), 'connected': bool(row)}
    if not row:
        return out
    igrow = ig._account(vendor_id, required=False)
    granted = {s for s in (row['scopes'] or '').split(',') if s}
    out.update(user_name=row['fb_user_name'], connected_at=row['connected_at'].isoformat(),
               token_expires_at=row['token_expires_at'] and row['token_expires_at'].isoformat(),
               missing_scopes=[s for s in SCOPES if granted and s not in granted], last_error=row['last_error'])
    try:
        accounts, pages = _choices(_token(row))
    except InstagramError as error:
        out.update(needs_reconnect=error.code == 'ads_reconnect', error=error.message, ready=False, issues=[error.message])
        return out
    account = next((a for a in accounts if a.get('id') == row['ad_account_id']), None)
    page = next((p for p in pages if p.get('id') == row['page_id']), None)
    out['ad_accounts'] = [_account_out(a) for a in accounts]
    out['pages'] = [_page_out(p) for p in pages]
    out['ad_account'] = account and _account_out(account)
    out['page'] = page and _page_out(page)
    issues = []
    if not accounts:
        issues.append('This Meta login has no ad account. Create one in Meta Business Suite (Settings > Ad accounts), then reconnect.')
    elif not account:
        issues.append('Choose the ad account to pay for boosts.')
    elif account.get('account_status') != 1:
        issues.append(f"The ad account is {ACCOUNT_STATUS.get(account.get('account_status'), 'not active').replace('_', ' ')}. Fix it in Meta Ads Manager.")
    elif not account.get('funding_source'):
        issues.append('Add a payment method to the ad account in Meta (Billing & payments) before boosting.')
    if not page:
        issues.append('Choose the Facebook Page linked to your Instagram.' if pages else
                      'Link your Instagram to a Facebook Page (Meta Business Suite > Settings > Instagram accounts), then reconnect.')
    elif igrow and (page.get('instagram_business_account') or {}).get('id') != igrow['ig_user_id']:
        issues.append(f"The Page {page.get('name')} is not linked to @{igrow['username']}. Link them in Meta Business Suite, or pick the right Page.")
    out['issues'] = issues
    out['ready'] = not issues
    return out


def _ready(vendor_id):
    row = _connection(vendor_id)
    current = status(vendor_id)
    if current.get('needs_reconnect'):
        raise InstagramError(current['error'], 409, 'ads_reconnect')
    if not current.get('ready'):
        raise InstagramError((current.get('issues') or ['Finish setting up Meta ads first.'])[0], 409, 'ads_not_ready')
    return row, current


# --------------------------------------------------------------------- money

def _factor(currency):
    return 1 if (currency or '').upper() in WHOLE_UNIT_CURRENCIES else 100


def _major(value, currency):
    try:
        return round(int(value) / _factor(currency), 2)
    except (TypeError, ValueError):
        return None


def _minor(value, currency):
    return int(round(float(value) * _factor(currency)))


# --------------------------------------------------------------------- campaigns

def _action(actions, name):
    for item in actions or []:
        if item.get('action_type') == name:
            try:
                return float(item.get('value') or 0)
            except ValueError:
                return 0
    return None


def _insight_out(item, result_key=None, result_label=None):
    item = item or {}
    num = lambda k: float(item[k]) if item.get(k) not in (None, '') else None  # noqa: E731
    out = {'spend': num('spend'), 'reach': num('reach'), 'impressions': num('impressions'), 'clicks': num('clicks'),
           'ctr': num('ctr'), 'cpm': num('cpm'), 'cpc': num('cpc'), 'frequency': num('frequency')}
    if result_key:
        value = out['reach'] if result_key == 'reach' else _action(item.get('actions'), result_key)
        out['results'] = value
        out['result_label'] = result_label
        out['cost_per_result'] = round(out['spend'] / value, 2) if value and out['spend'] else None
    return out


INSIGHT_FIELDS = 'spend,reach,impressions,clicks,ctr,cpm,cpc,frequency,actions'


def campaigns(vendor_id, days=7):
    days = 7 if int(days or 7) <= 7 else (30 if int(days) <= 30 else 90)
    preset = {7: 'last_7d', 30: 'last_30d', 90: 'last_90d'}[days]
    row = _connection(vendor_id)
    if not row['ad_account_id']:
        raise InstagramError('Choose the ad account first.', 409, 'ads_not_ready')
    act = row['ad_account_id']
    currency = row['currency']
    data = _call(vendor_id, row, 'GET', f'{act}/campaigns', params={
        'fields': (f'id,name,objective,status,effective_status,daily_budget,lifetime_budget,start_time,stop_time,created_time,'
                   f'insights.date_preset({preset}){{{INSIGHT_FIELDS}}},'
                   'adsets.limit(1){daily_budget,lifetime_budget,end_time,start_time},'
                   'ads.limit(3){effective_status,ad_review_feedback}'),
        'effective_status': json.dumps(LIVE_CAMPAIGN_STATES), 'limit': 50})
    boosts = {r['campaign_id']: r for r in db.session.execute(text(
        "SELECT * FROM meta_boosts WHERE vendor_id=:v AND campaign_id IS NOT NULL"), {'v': vendor_id}).mappings().all()}
    items = []
    for c in data.get('data', []):
        adset = ((c.get('adsets') or {}).get('data') or [{}])[0]
        ads = (c.get('ads') or {}).get('data') or []
        boost = boosts.get(c.get('id'))
        goal = GOALS.get(boost['goal']) if boost else None
        result_key = goal['result'] if goal else OBJECTIVE_RESULTS.get(c.get('objective'))
        label = goal['result_label'] if goal else None
        insight = ((c.get('insights') or {}).get('data') or [None])[0]
        review = [a for a in ads if a.get('effective_status') in ('DISAPPROVED', 'PENDING_REVIEW', 'WITH_ISSUES')]
        feedback = next((a.get('ad_review_feedback') for a in review if a.get('ad_review_feedback')), None)
        items.append({
            'id': c.get('id'), 'name': c.get('name'), 'objective': c.get('objective'), 'status': c.get('status'),
            'effective_status': c.get('effective_status'),
            'review': review[0].get('effective_status') if review else None,
            'review_feedback': _feedback_text(feedback),
            'daily_budget': _major(c.get('daily_budget') or adset.get('daily_budget'), currency),
            'lifetime_budget': _major(c.get('lifetime_budget') or adset.get('lifetime_budget'), currency),
            'start_time': c.get('start_time') or adset.get('start_time'), 'stop_time': c.get('stop_time') or adset.get('end_time'),
            'created_time': c.get('created_time'),
            'insights': _insight_out(insight, result_key, label),
            'boost': boost and {'media_id': boost['media_id'], 'goal': boost['goal'], 'thumbnail': boost['thumbnail'],
                                'caption': boost['caption'], 'permalink': boost['permalink'], 'created_by': boost['created_by']},
        })
    totals = _call(vendor_id, row, 'GET', f'{act}/insights', params={'fields': INSIGHT_FIELDS, 'date_preset': preset}).get('data') or [None]
    daily = _call(vendor_id, row, 'GET', f'{act}/insights', params={
        'fields': 'spend,reach,clicks', 'date_preset': preset, 'time_increment': 1, 'limit': 100}).get('data', [])
    return {'days': days, 'currency': currency, 'totals': _insight_out(totals[0]),
            'daily': [{'date': d.get('date_start'), 'spend': float(d.get('spend') or 0), 'reach': float(d.get('reach') or 0),
                       'clicks': float(d.get('clicks') or 0)} for d in daily],
            'items': items}


def _feedback_text(feedback):
    if not isinstance(feedback, dict):
        return None
    parts = []
    for value in feedback.values():
        if isinstance(value, dict):
            parts.extend(str(v) for v in value.values())
        elif value:
            parts.append(str(value))
    return ' '.join(parts)[:300] or None


def set_campaign_status(vendor_id, campaign_id, wanted):
    wanted = str(wanted or '').upper()
    if wanted not in ('ACTIVE', 'PAUSED'):
        raise InstagramError('Choose run or pause.', 400, 'bad_status')
    campaign_id = str(campaign_id or '')
    if not campaign_id.isdigit() or len(campaign_id) > 40:
        raise InstagramError('Unknown campaign.', 404, 'not_found')
    row = _connection(vendor_id)
    owner = _call(vendor_id, row, 'GET', campaign_id, params={'fields': 'account_id'})
    if f"act_{owner.get('account_id')}" != row['ad_account_id']:
        raise InstagramError('Unknown campaign.', 404, 'not_found')
    _call(vendor_id, row, 'POST', campaign_id, data={'status': wanted})
    return {'id': campaign_id, 'status': wanted}


# --------------------------------------------------------------------- boost a post

def _cafe_location(vendor_id):
    row = db.session.execute(text('''SELECT latitude, longitude, pincode, "addressLine1" AS line1, country
        FROM physical_address WHERE parent_id=:v AND parent_type='vendor' ORDER BY is_active DESC, id LIMIT 1'''),
        {'v': vendor_id}).mappings().first()
    if not row:
        return None
    try:
        lat, lng = float(row['latitude']), float(row['longitude'])
    except (TypeError, ValueError):
        lat = lng = None
    return {'latitude': lat, 'longitude': lng, 'pincode': (row['pincode'] or '').strip() or None, 'address': row['line1']}


def boost_options(vendor_id, media_id):
    media_id = ig._id(media_id)
    row, current = _ready(vendor_id)
    eligible, reason = True, None
    try:
        info = _call(vendor_id, row, 'GET', media_id, params={'fields': 'boost_eligibility_info'}).get('boost_eligibility_info') or {}
        if info.get('eligible_to_boost') is False:
            eligible, reason = False, info.get('boost_ineligible_reason') or 'Instagram does not allow this post to be boosted.'
    except InstagramError as error:
        if error.code in ('ads_reconnect', 'rate_limited'):
            raise
    location = _cafe_location(vendor_id)
    account = current['ad_account']
    return {'eligible': eligible, 'reason': reason, 'currency': account['currency'],
            'min_daily_budget': account['min_daily_budget'], 'max_days': MAX_DAYS, 'location': location,
            'goals': [{'id': k, 'result_label': v['result_label']} for k, v in GOALS.items()]}


def _client_id(value):
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError) as error:
        raise InstagramError('Refresh the page and try boosting again.', 400, 'bad_client_id') from error


def _int(value, low, high, label):
    try:
        value = int(value)
    except (TypeError, ValueError) as error:
        raise InstagramError(f'Enter the {label}.', 400, 'bad_value') from error
    if not low <= value <= high:
        raise InstagramError(f'Keep the {label} between {low} and {high}.', 400, 'bad_value')
    return value


def _targeting(vendor_id, body):
    audience = body.get('audience') if isinstance(body.get('audience'), dict) else {}
    radius = _int(audience.get('radius_km', 5), 1, 80, 'distance')
    age_min = _int(audience.get('age_min', 18), 18, 65, 'youngest age')
    age_max = _int(audience.get('age_max', 45), age_min, 65, 'oldest age')
    gender = str(audience.get('gender') or 'all')
    location = _cafe_location(vendor_id)
    if location and location['latitude'] is not None:
        geo = {'custom_locations': [{'latitude': location['latitude'], 'longitude': location['longitude'],
                                     'radius': radius, 'distance_unit': 'kilometer'}]}
    elif location and location['pincode']:
        geo = {'zips': [{'key': f"IN:{location['pincode']}"}]}
    else:
        raise InstagramError('Add your cafe\'s location in Settings first, so the ad reaches people nearby.', 409, 'no_location')
    platforms = ['instagram', 'facebook'] if body.get('placements') == 'instagram_facebook' else ['instagram']
    targeting = {'geo_locations': geo, 'age_min': age_min, 'age_max': age_max, 'publisher_platforms': platforms,
                 'instagram_positions': ['stream', 'story', 'explore', 'reels'],
                 'targeting_automation': {'advantage_audience': 0}}
    if 'facebook' in platforms:
        targeting['facebook_positions'] = ['feed', 'story', 'facebook_reels']
    if gender in ('men', 'women'):
        targeting['genders'] = [1 if gender == 'men' else 2]
    return targeting, {'radius_km': radius, 'age_min': age_min, 'age_max': age_max, 'gender': gender, 'placements': platforms}


def _website(value):
    value = str(value or '').strip()
    if not value.startswith('https://') or len(value) > 500 or ' ' in value:
        raise InstagramError('Enter a booking link that starts with https://', 400, 'bad_link')
    return value


def _boost_row(vendor_id, boost_id):
    return db.session.execute(text('SELECT * FROM meta_boosts WHERE id=:id AND vendor_id=:v'),
                              {'id': boost_id, 'v': vendor_id}).mappings().first()


def _boost_out(row):
    return {'id': row['id'], 'status': row['status'], 'media_id': row['media_id'], 'goal': row['goal'],
            'daily_budget': _major(row['daily_budget'], row['currency']), 'days': row['days'], 'currency': row['currency'],
            'campaign_id': row['campaign_id'], 'error': row['error'], 'created_at': row['created_at'].isoformat()}


def _set_boost(boost_id, **values):
    sets = ', '.join(f'{key}=:{key}' for key in values)
    db.session.execute(text(f'UPDATE meta_boosts SET {sets}, updated_at=now() WHERE id=:id'), dict(values, id=boost_id))
    db.session.commit()


def create_boost(vendor_id, actor, body):
    boost_id = _client_id(body.get('client_id'))
    existing = db.session.execute(text('SELECT * FROM meta_boosts WHERE id=:id'), {'id': boost_id}).mappings().first()
    if existing:
        if existing['vendor_id'] != vendor_id:
            raise InstagramError('Refresh the page and try boosting again.', 409, 'bad_client_id')
        return _boost_out(existing)
    media_id = ig._id(body.get('media_id'))
    goal_id = str(body.get('goal') or '')
    if goal_id not in GOALS:
        raise InstagramError('Choose what the boost should get you.', 400, 'bad_goal')
    goal = GOALS[goal_id]
    days = _int(body.get('days'), 1, MAX_DAYS, 'number of days')
    row, current = _ready(vendor_id)
    account, page = current['ad_account'], current['page']
    currency = account['currency']
    try:
        daily_major = float(body.get('daily_budget'))
    except (TypeError, ValueError) as error:
        raise InstagramError('Enter a daily budget.', 400, 'bad_budget') from error
    minimum = account.get('min_daily_budget') or 0
    if daily_major < minimum or daily_major <= 0:
        raise InstagramError(f'Meta needs at least {currency} {minimum:g} a day for this ad account.', 400, 'budget_too_low')
    if daily_major > MAX_DAILY_BUDGET:
        raise InstagramError(f'Keep the daily budget under {currency} {MAX_DAILY_BUDGET:,}.', 400, 'budget_too_high')
    daily = _minor(daily_major, currency)
    targeting, audience = _targeting(vendor_id, body)
    website = _website(body.get('website_url')) if goal_id == 'website' else None
    media = ig.call(vendor_id, 'GET', media_id, params={'fields': 'id,caption,media_type,media_url,thumbnail_url,permalink'})
    caption = (media.get('caption') or '').strip()
    thumbnail = media.get('thumbnail_url') or media.get('media_url')

    db.session.execute(text('''INSERT INTO meta_boosts(id, vendor_id, media_id, goal, daily_budget, days, currency, audience,
            caption, thumbnail, permalink, status, created_by)
        VALUES(:id, :v, :m, :g, :b, :d, :c, CAST(:a AS jsonb), :cap, :th, :pl, 'creating', :actor) ON CONFLICT(id) DO NOTHING'''),
        {'id': boost_id, 'v': vendor_id, 'm': media_id, 'g': goal_id, 'b': daily, 'd': days, 'c': currency,
         'a': json.dumps(audience), 'cap': caption[:200], 'th': (thumbnail or '')[:1000] or None,
         'pl': (media.get('permalink') or '')[:255] or None, 'actor': actor[:80]})
    db.session.commit()

    act = row['ad_account_id']
    label = (caption.splitlines()[0][:40] if caption else f'post {media_id}')
    name = f"Hash boost · {label} · {_now().strftime('%d %b %Y')}"
    campaign_id = None
    try:
        # 1. Campaign, paused until everything below exists.
        campaign_id = _call(vendor_id, row, 'POST', f'{act}/campaigns', data=_form({
            'name': name, 'objective': goal['objective'], 'status': 'PAUSED', 'special_ad_categories': [],
            'is_adset_budget_sharing_enabled': 'false'}))['id']
        _set_boost(boost_id, campaign_id=str(campaign_id))
        # 2. Ad set: who sees it, for how long, at what daily budget.
        start = _now() + timedelta(minutes=5)
        adset = {'name': f'{name} · audience', 'campaign_id': campaign_id, 'daily_budget': daily,
                 'billing_event': 'IMPRESSIONS', 'optimization_goal': goal['optimization_goal'],
                 'bid_strategy': 'LOWEST_COST_WITHOUT_CAP', 'targeting': targeting, 'status': 'ACTIVE',
                 'start_time': start.isoformat(), 'end_time': (start + timedelta(days=days)).isoformat(),
                 'destination_type': goal['destination_type']}
        if goal_id == 'messages':
            adset['promoted_object'] = {'page_id': page['id']}
        adset_id = _call(vendor_id, row, 'POST', f'{act}/adsets', data=_form(adset))['id']
        # 3. Creative: the existing Instagram post itself, so its likes and comments carry over.
        creative = {'name': f'{name} · post', 'object_id': page['id'], 'instagram_user_id': page['instagram_id'],
                    'source_instagram_media_id': media_id}
        if goal_id == 'messages':
            creative['call_to_action'] = {'type': 'INSTAGRAM_MESSAGE', 'value': {'link': 'https://www.instagram.com'}}
        elif goal_id == 'website':
            creative['call_to_action'] = {'type': 'BOOK_NOW', 'value': {'link': website}}
        creative_id = _call(vendor_id, row, 'POST', f'{act}/adcreatives', data=_form(creative))['id']
        # 4. Ad, then switch the campaign on.
        ad_id = _call(vendor_id, row, 'POST', f'{act}/ads', data=_form({
            'name': f'{name} · ad', 'adset_id': adset_id, 'creative': {'creative_id': creative_id}, 'status': 'ACTIVE'}))['id']
        _call(vendor_id, row, 'POST', str(campaign_id), data={'status': 'ACTIVE'})
        _set_boost(boost_id, adset_id=str(adset_id), creative_id=str(creative_id), ad_id=str(ad_id), status='active', error=None)
    except InstagramError as error:
        db.session.rollback()
        if campaign_id:
            try:
                _call(vendor_id, row, 'DELETE', str(campaign_id))
            except InstagramError:
                current_app.logger.warning('Could not delete half-made boost campaign %s for vendor %s', campaign_id, vendor_id)
        _set_boost(boost_id, status='failed', error=error.message[:255])
        raise
    return _boost_out(_boost_row(vendor_id, boost_id))
