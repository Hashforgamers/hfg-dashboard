"""Per-cafe PS TV settings (hash-dashboard: PS TV > TV settings).

Every paired TV of the cafe reads one settings document with its device token
(``GET /api/kiosk/device/settings``) and re-reads it when the socket says
``device.settings.updated`` or when ``settingsVersion`` in its state/heartbeat
response is newer than the one it holds. Nothing here changes how a session is
started, timed, billed or ended: the backend still decides play time, and the TV
still stops at the paid end.

* ``lock_screen``  what the TV shows while the station is locked.
* ``warnings``     countdown warnings shown over the game before the paid end.
* ``session_end``  what the TV does after it locks (put the console in standby,
                   show the extend QR, review link for the thank-you screen).
* ``idle``         screen / console power saving while nobody is playing.
* ``volume``       lock-screen volume and an optional cap while playing.
* ``maintenance``  default and maximum length of a staff maintenance unlock.
* ``staff_menu``   whether the hidden staff menu on the TV is available (opened
                   with the cafe owner PIN through the existing
                   ``POST /api/kiosk/owner-pin/validate`` with ``action: admin_settings``).
* ``display``      language of the TV's own texts.

Storage: ``console_tv_settings`` from sql/20261215_ps_tv.sql. Before that
migration runs the cafe API answers 503 and TVs get the defaults.
"""
from copy import deepcopy
import json

from sqlalchemy import text

from app.extension.extensions import db
from app.services.kiosk_security import KioskError

SCHEMA_VERSION = 1
SETTINGS_EVENT = 'device.settings.updated'
LOCK_STYLES = ('cafe_brand', 'slideshow', 'clock')
END_CONSOLE_ACTIONS = ('none', 'standby')
LANGUAGES = ('en', 'hi')
MAX_IMAGES = 10

DEFAULTS = {
    'lock_screen': {
        'style': 'cafe_brand',
        'message': '',
        'show_booking_qr': True,
        'show_rates': True,
        'image_urls': [],
    },
    'warnings': {
        'minutes_before_end': [5, 1],
        'overlay': True,
        'sound': True,
    },
    'session_end': {
        'console_action': 'none',
        'show_extend_qr': True,
        'review_url': '',
    },
    'idle': {
        'screen_off_minutes': 0,
        'console_standby_minutes': 0,
    },
    'volume': {
        'lock_screen_level': 15,
        'max_level': 100,
    },
    'maintenance': {
        'default_minutes': 15,
        'max_minutes': 120,
    },
    'staff_menu': {
        'enabled': True,
    },
    'display': {
        'language': 'en',
    },
}


def ready():
    try:
        if db.engine.dialect.name != 'postgresql':
            return False
        return bool(db.session.execute(text("SELECT to_regclass('console_tv_settings')")).scalar())
    except Exception:
        return False


def _bad(field):
    raise KioskError(f'invalid_{field}', 400)


def _bool(value, field):
    if type(value) is not bool:
        _bad(field)
    return value


def _int(value, field, low, high):
    if type(value) is not int or not low <= value <= high:
        _bad(field)
    return value


def _choice(value, field, options):
    if value not in options:
        _bad(field)
    return value


def _str(value, field, limit):
    if not isinstance(value, str) or len(value) > limit:
        _bad(field)
    return value.strip()


def _images(value):
    if not isinstance(value, list) or len(value) > MAX_IMAGES:
        _bad('image_urls')
    out = []
    for url in value:
        if not isinstance(url, str) or not url.startswith('https://') or len(url) > 500:
            _bad('image_urls')
        out.append(url)
    return out


def _review_url(value):
    value = _str(value, 'review_url', 300)
    if value and not value.startswith('https://'):
        _bad('review_url')
    return value


def _warn_minutes(value):
    if not isinstance(value, list) or len(value) > 4:
        _bad('minutes_before_end')
    out = sorted({_int(v, 'minutes_before_end', 1, 30) for v in value}, reverse=True)
    return out


VALIDATORS = {
    'lock_screen': {
        'style': lambda v: _choice(v, 'lock_style', LOCK_STYLES),
        'message': lambda v: _str(v, 'lock_message', 140),
        'show_booking_qr': lambda v: _bool(v, 'show_booking_qr'),
        'show_rates': lambda v: _bool(v, 'show_rates'),
        'image_urls': _images,
    },
    'warnings': {
        'minutes_before_end': _warn_minutes,
        'overlay': lambda v: _bool(v, 'warning_overlay'),
        'sound': lambda v: _bool(v, 'warning_sound'),
    },
    'session_end': {
        'console_action': lambda v: _choice(v, 'console_action', END_CONSOLE_ACTIONS),
        'show_extend_qr': lambda v: _bool(v, 'show_extend_qr'),
        'review_url': _review_url,
    },
    'idle': {
        'screen_off_minutes': lambda v: _int(v, 'screen_off_minutes', 0, 240),
        'console_standby_minutes': lambda v: _int(v, 'console_standby_minutes', 0, 240),
    },
    'volume': {
        'lock_screen_level': lambda v: _int(v, 'lock_screen_level', 0, 100),
        'max_level': lambda v: _int(v, 'max_level', 10, 100),
    },
    'maintenance': {
        'default_minutes': lambda v: _int(v, 'maintenance_default_minutes', 1, 240),
        'max_minutes': lambda v: _int(v, 'maintenance_max_minutes', 5, 240),
    },
    'staff_menu': {
        'enabled': lambda v: _bool(v, 'staff_menu_enabled'),
    },
    'display': {
        'language': lambda v: _choice(v, 'language', LANGUAGES),
    },
}


def merge(stored):
    """Defaults overlaid with what the cafe saved (unknown keys dropped)."""
    result = deepcopy(DEFAULTS)
    for section, fields in (stored or {}).items():
        if section in result and isinstance(fields, dict):
            for key, value in fields.items():
                if key in result[section]:
                    result[section][key] = value
    return result


def _row(vendor_id):
    if not ready():
        return None
    row = db.session.execute(text('SELECT settings, version, updated_at, updated_by FROM console_tv_settings WHERE vendor_id=:v'),
                             {'v': vendor_id}).mappings().first()
    return dict(row) if row else None


def version(vendor_id):
    row = _row(vendor_id)
    return row['version'] if row else 0


def read(vendor_id):
    row = _row(vendor_id)
    from app.services.console_tv import iso
    return {'schemaVersion': SCHEMA_VERSION, 'settingsVersion': row['version'] if row else 0,
            'updatedAt': iso(row['updated_at']) if row else None, 'updatedBy': row['updated_by'] if row else None,
            'settings': merge(row['settings'] if row else None), 'defaults': deepcopy(DEFAULTS)}


def validate(patch):
    if not isinstance(patch, dict):
        raise KioskError('invalid_json', 400)
    clean = {}
    for section, fields in patch.items():
        if section not in VALIDATORS:
            raise KioskError('unknown_settings_section', 400)
        if not isinstance(fields, dict):
            _bad(section)
        clean[section] = {}
        for key, value in fields.items():
            if key not in VALIDATORS[section]:
                raise KioskError('unknown_setting', 400)
            clean[section][key] = VALIDATORS[section][key](value)
    return clean


def save(vendor_id, patch, actor):
    """Partial update: only the sections/keys sent change. Returns the new document."""
    if not ready():
        raise KioskError('ps_tv_migration_required', 503)
    clean = validate((patch or {}).get('settings', patch) if isinstance(patch, dict) else patch)
    row = db.session.execute(text('SELECT settings FROM console_tv_settings WHERE vendor_id=:v FOR UPDATE'),
                             {'v': vendor_id}).mappings().first()
    current = merge(row['settings'] if row else None)
    for section, fields in clean.items():
        current[section].update(fields)
    m = current['maintenance']
    if m['default_minutes'] > m['max_minutes']:
        raise KioskError('maintenance_default_above_max', 400)
    db.session.execute(text('''INSERT INTO console_tv_settings (vendor_id, settings, version, updated_at, updated_by)
        VALUES (:v, CAST(:s AS jsonb), 1, CURRENT_TIMESTAMP, :by)
        ON CONFLICT (vendor_id) DO UPDATE SET settings=EXCLUDED.settings, version=console_tv_settings.version + 1,
          updated_at=CURRENT_TIMESTAMP, updated_by=EXCLUDED.updated_by'''),
        {'v': vendor_id, 's': json.dumps(current), 'by': (actor or {}).get('id')})
    return clean
