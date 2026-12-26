"""What a cafe tells gamers about itself: a short text and its social accounts.

Owners paste a link or type a username; one clean https link on the platform's own site is
stored, so the website and the Hash app can open it without checking it again.
"""
import json
import re
from urllib.parse import parse_qs, urlparse

from sqlalchemy import text

from app.extension.extensions import db
from app.services.form_validation import FieldInvalid, indian_mobile

ABOUT_MAX = 400
LABELS = {'instagram': 'Instagram', 'whatsapp': 'WhatsApp', 'youtube': 'YouTube', 'facebook': 'Facebook',
          'discord': 'Discord', 'x': 'X', 'google': 'Google Maps'}
_HANDLE = {'instagram': r'[A-Za-z0-9._]{1,30}', 'youtube': r'[\w.\-·]{3,30}', 'facebook': r'[A-Za-z0-9.]{3,80}',
           'x': r'[A-Za-z0-9_]{1,15}'}
_PROFILE = {'instagram': 'https://www.instagram.com/{}', 'youtube': 'https://www.youtube.com/@{}',
            'facebook': 'https://www.facebook.com/{}', 'x': 'https://x.com/{}'}
# First path parts that are pages of the platform, not somebody's account.
_NOT_ACCOUNTS = {'instagram': {'p', 'reel', 'reels', 'stories', 'explore', 'accounts', 'tv', 'direct'},
                 'x': {'home', 'i', 'intent', 'share', 'search', 'explore', 'hashtag'},
                 'facebook': {'sharer', 'share.php', 'sharer.php', 'login', 'watch', 'events', 'marketplace', 'story.php', 'photo.php', 'photo'}}
_ID = re.compile(r'[A-Za-z0-9_-]{4,64}')


def _parse(raw):
    """(host without www./m., path parts, query) when the text is a link, else None."""
    if not re.match(r'^(https?://|[\w-]+(\.[\w-]+)+/)', raw, re.I):
        return None
    try:
        url = urlparse(raw if re.match(r'^https?://', raw, re.I) else f'https://{raw}')
        host = re.sub(r'^(www|m|mobile|web)\.', '', (url.hostname or '').lower())
    except ValueError:
        return '', [], {}
    return host, [part for part in url.path.split('/') if part], parse_qs(url.query)


def _account(platform, link, raw, hosts):
    if link:
        host, parts, _ = link
        if host not in hosts or not parts or parts[0].lower() in _NOT_ACCOUNTS.get(platform, ()):
            return None
        raw = parts[0]
    handle = raw.lstrip('@').strip()
    return _PROFILE[platform].format(handle) if re.fullmatch(_HANDLE[platform], handle) else None


def _instagram(link, raw):
    return _account('instagram', link, raw, {'instagram.com', 'instagr.am'})


def _x(link, raw):
    return _account('x', link, raw, {'x.com', 'twitter.com'})


def _facebook(link, raw):
    if link and link[0] in {'facebook.com', 'fb.com'} and link[1]:
        _, parts, query = link
        page = (query.get('id') or [''])[0]
        if parts[0] == 'profile.php':
            return f'https://www.facebook.com/profile.php?id={page}' if page.isdigit() else None
        if parts[0] in {'groups', 'share'} and len(parts) > 1 and all(re.fullmatch(r'[\w.-]{1,80}', p) for p in parts[1:3]):
            return 'https://www.facebook.com/' + '/'.join(parts[:3])
        if parts[0] == 'p' and len(parts) > 1 and re.fullmatch(r'[\w.%-]{1,120}', parts[1]):
            return f'https://www.facebook.com/p/{parts[1]}'
    return _account('facebook', link, raw, {'facebook.com', 'fb.com'})


def _youtube(link, raw):
    if link:
        host, parts, _ = link
        if host != 'youtube.com' or not parts:
            return None
        if parts[0] in {'channel', 'c', 'user'} and len(parts) > 1 and re.fullmatch(r'[\w.-]{1,64}', parts[1]):
            return f'https://www.youtube.com/{parts[0]}/{parts[1]}'
        if not parts[0].startswith('@'):
            return None
    return _account('youtube', link, raw, {'youtube.com'})


def _whatsapp(link, raw):
    """A number to chat with, a group invite or a channel."""
    if link:
        host, parts, query = link
        if host == 'chat.whatsapp.com' and parts and _ID.fullmatch(parts[-1]):
            return f'https://chat.whatsapp.com/{parts[-1]}'
        if host == 'whatsapp.com' and len(parts) > 1 and parts[0] == 'channel' and _ID.fullmatch(parts[1]):
            return f'https://whatsapp.com/channel/{parts[1]}'
        if host == 'wa.me' and parts:
            raw = parts[0]
        elif host == 'api.whatsapp.com':
            raw = (query.get('phone') or [''])[0]
        else:
            return None
        raw = raw if raw.startswith('+') else f'+{raw}'
    try:
        number = indian_mobile(raw)
    except FieldInvalid:
        return None
    return f"https://wa.me/91{re.sub(r'[^0-9]', '', number)[-10:]}" if number else None


def _discord(link, raw):
    if link:
        host, parts, _ = link
        if host == 'discord.gg' and parts:
            raw = parts[0]
        elif host in {'discord.com', 'discordapp.com'} and len(parts) > 1 and parts[0] == 'invite':
            raw = parts[1]
        else:
            return None
    return f'https://discord.gg/{raw}' if re.fullmatch(r'[A-Za-z0-9-]{2,64}', raw) else None


def _google(link, raw):
    if not link:
        return None
    host, parts, _ = link
    known = (host in {'maps.app.goo.gl', 'g.page', 'maps.google.com', 'maps.google.co.in'}
             or host in {'google.com', 'google.co.in', 'goo.gl'} and parts[:1] == ['maps']
             or host == 'share.google')
    if not known or not (parts or 'cid=' in raw) or re.search(r'[\s<>"\'\\]', raw):
        return None
    return re.sub(r'^(https?://)?', 'https://', raw, count=1, flags=re.I)


_CLEAN = {'instagram': _instagram, 'whatsapp': _whatsapp, 'youtube': _youtube, 'facebook': _facebook,
          'discord': _discord, 'x': _x, 'google': _google}
_HINT = {'instagram': 'your username or profile link', 'whatsapp': 'a 10-digit number, a group link or a channel link',
         'youtube': 'your @handle or channel link', 'facebook': 'your page name or page link',
         'discord': 'your server invite link', 'x': 'your username or profile link',
         'google': 'the Share link of your cafe on Google Maps'}


def clean_link(platform, value):
    """The link to store, or '' to remove it."""
    if value is not None and not isinstance(value, str):
        raise FieldInvalid(f'{LABELS[platform]}: enter {_HINT[platform]}')
    raw = (value or '').strip()
    if not raw:
        return ''
    link = _CLEAN[platform](_parse(raw), raw) if len(raw) <= 500 else None
    if not link:
        raise FieldInvalid(f'{LABELS[platform]}: enter {_HINT[platform]}')
    return link


def clean_about(value):
    if value is not None and not isinstance(value, str):
        raise FieldInvalid('About must be text')
    about = re.sub(r'\n{3,}', '\n\n', re.sub(r'[^\S\n]+', ' ', (value or '').replace('\r\n', '\n'))).strip()
    if len(about) > ABOUT_MAX:
        raise FieldInvalid(f'About must be at most {ABOUT_MAX} characters')
    if re.search(r'[\x00-\x09\x0b-\x1f<>]', about):
        raise FieldInvalid('About has characters that are not allowed')
    return about


def _has(table):
    return bool(db.session.execute(text('SELECT to_regclass(:t)'), {'t': table}).scalar())


def load(vendor_id):
    row = db.session.execute(text('SELECT about, social_links FROM cafe_public_profiles WHERE vendor_id=:v'),
                             {'v': vendor_id}).mappings().first() if _has('cafe_public_profiles') else None
    links = {k: v for k, v in ((row or {}).get('social_links') or {}).items() if k in LABELS and v}
    suggested = {}
    # The account connected on the Instagram page fills the field in; the owner still has to save it.
    if 'instagram' not in links and _has('instagram_accounts'):
        name = db.session.execute(text('SELECT username FROM instagram_accounts WHERE vendor_id=:v'), {'v': vendor_id}).scalar()
        if name:
            suggested['instagram'] = _PROFILE['instagram'].format(name)
    return {'about': (row or {}).get('about') or '', 'social_links': links, 'suggested': suggested}


def save(vendor_id, data):
    """Changes only what is sent. An empty value removes that link."""
    sent = data.get('social_links', {})
    if not isinstance(sent, dict) or set(sent) - set(LABELS):
        raise FieldInvalid('Unknown social account')
    if 'about' not in data and not sent:
        raise FieldInvalid('Nothing to save')
    cleaned = {platform: clean_link(platform, value) for platform, value in sent.items()}
    about = clean_about(data['about']) if 'about' in data else None
    db.session.execute(text("""
        INSERT INTO cafe_public_profiles(vendor_id, about, social_links)
        VALUES (:v, COALESCE(:about, ''), CAST(:links AS jsonb))
        ON CONFLICT (vendor_id) DO UPDATE SET
          about = COALESCE(:about, cafe_public_profiles.about),
          social_links = (cafe_public_profiles.social_links || CAST(:links AS jsonb)) - CAST(:gone AS text[]),
          updated_at = now()"""),
        {'v': vendor_id, 'about': about, 'links': json.dumps({k: v for k, v in cleaned.items() if v}),
         'gone': [k for k, v in cleaned.items() if not v]})
    db.session.commit()
    return load(vendor_id)
