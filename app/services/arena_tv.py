"""HASH Arena TV: what a paired TV shows besides the session itself.

Read-only screens built from data the cafe already keeps:

* ``rates``       desk rate cards, console pricing and pricing offers,
* ``schedule``    the station's next assigned booking and the slot capacity,
* ``promotions``  published events and their results,
* ``summary``     one finished (or running) session of this TV.

Nothing here writes a price, booking or event. A phone number, email or full
name never leaves this module: see ``first_name``.

``sweep_feeds`` compares what each online TV was last told with the current
content and sends ``device.<feed>.updated``. hfg-booking and hfg-onboard write
to the same database, and offers start and end by the clock, so comparing is
the only place that sees every change.
"""
import hashlib
import json
import re
import time as clock
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from flask import current_app
from sqlalchemy import text

from app.extension.extensions import db
from app.services import console_tv as tv
from app.services.kiosk_security import KioskError

IST = ZoneInfo('Asia/Kolkata')
FEEDS = ('rates', 'schedule', 'promotions')
RATE_MINUTES = (30, 60, 120, 180)
MAX_RATES = 12
MAX_OFFERS = 5
MAX_TOURNAMENTS = 5
MAX_LEADERS = 10
LOOKAHEAD = timedelta(hours=12)
FEED_SECONDS = 30
_last_feed_sweep = 0.0


def ready():
    """True once sql/20261223_arena_tv.sql ran."""
    if not tv.v2_ready():
        return False
    return bool(db.session.execute(text("SELECT to_regclass('console_tv_feeds')")).scalar())


def require_ready():
    if not ready():
        raise KioskError('arena_tv_migration_required', 503)


def _exists(*tables):
    return all(db.session.execute(text('SELECT to_regclass(:t)'), {'t': t}).scalar() for t in tables)


def first_name(value):
    """First name for a public screen, or None. Names typed as a phone number or email are dropped."""
    words = str(value or '').strip().split()
    if not words:
        return None
    word = words[0]
    if '@' in word or len(re.sub(r'\D', '', str(value))) >= 6 or word.lower() in ('guest', 'walk-in', 'walkin', 'unknown'):
        return None
    return word[:20]


def rupees(value):
    number = Decimal(str(value))
    return int(number) if number == number.to_integral_value() else float(round(number, 2))


def https(value):
    value = str(value or '').strip()
    return value if value.startswith('https://') else None


def _ist(day, at):
    """Naive IST date + time, as the cafe's tables store them -> UTC datetime."""
    return datetime.combine(day, at, tzinfo=IST).astimezone(timezone.utc)


def _game(console_id, vendor_id):
    row = db.session.execute(text('''SELECT ag.id, ag.game_name, ag.single_slot_price FROM available_games ag
        JOIN available_game_console ac ON ac.available_game_id=ag.id
        WHERE ac.console_id=:cid AND ag.vendor_id=:vid ORDER BY ag.id LIMIT 1'''),
        {'cid': console_id, 'vid': vendor_id}).mappings().first()
    return dict(row) if row else None


def _slots(vendor_id, game_id, now):
    """Dated slots of one console type around now: [(start, end, open)] in UTC."""
    today = now.astimezone(IST).date()
    rows = db.session.execute(text(f'''SELECT DISTINCT v.date, s.start_time, s.end_time, v.available_slot, v.is_available
        FROM VENDOR_{int(vendor_id)}_SLOT v JOIN slots s ON s.id=v.slot_id
        WHERE v.vendor_id=:vid AND s.gaming_type_id=:gid AND v.date BETWEEN :first AND :last'''),
        {'vid': vendor_id, 'gid': game_id, 'first': today - timedelta(days=1), 'last': today + timedelta(days=1)}).mappings()
    result = []
    for row in rows:
        start = _ist(row['date'], row['start_time'])
        end = _ist(row['date'], row['end_time'])
        if end <= start:
            end += timedelta(days=1)
        result.append((start, end, bool(row['is_available']) and int(row['available_slot'] or 0) > 0))
    return sorted(result)


# ---------------------------------------------------------------- rates

def _card_rates(definition, minutes_hint):
    """Displayable prices of one desk rate card for its smallest group."""
    from app.services.rate_card_pricing import card_quote
    rules = definition.get('rules') or []
    players = min((int(r['min_players']) for r in rules), default=1)
    minutes = set(RATE_MINUTES) | {minutes_hint}
    for rule in rules:
        if not int(rule.get('unit_minutes') or 0):  # fixed package: show its own length
            minutes.add(int(rule.get('max_minutes') or rule['min_minutes']))
    name = str(definition.get('name') or 'Rate')[:80]
    result = []
    for length in sorted(m for m in minutes if m):
        price = card_quote(definition, length, players)
        if price is not None:
            result.append({'name': name, 'durationMinutes': length, 'price': rupees(price), 'players': players})
    return result


def rates(link, now=None):
    """Prices for this TV's console type, from the same tables the desk bills with."""
    now = now or tv.utcnow()
    from app.services import console_tv_settings
    shown = console_tv_settings.read(link['vendor_id'])['settings']['lock_screen']['show_rates']
    result = {'currency': 'INR', 'showRates': shown, 'rates': [], 'offers': []}
    game = _game(link['console_id'], link['vendor_id']) if shown else None
    if not game:
        return result
    slots = _slots(link['vendor_id'], game['id'], now)
    current = next((s for s in slots if s[0] <= now < s[1]), None) or next((s for s in slots if s[0] > now), None)
    slot_minutes = int((current[1] - current[0]).total_seconds() // 60) if current else 60

    offers = []
    for row in db.session.execute(text('''SELECT offer_name, offer_description, default_price, offered_price,
            start_date, start_time, end_date, end_time FROM console_pricing_offers
            WHERE vendor_id=:vid AND available_game_id=:gid AND is_active ORDER BY offered_price, id'''),
            {'vid': link['vendor_id'], 'gid': game['id']}).mappings():
        start, end = _ist(row['start_date'], row['start_time']), _ist(row['end_date'], row['end_time'])
        if start <= now < end:
            offers.append(dict(row, start=start, end=end))

    mode, cards = 'slot', []
    if _exists('desk_rate_cards', 'desk_pricing_settings'):
        mode = db.session.execute(text('SELECT mode FROM desk_pricing_settings WHERE vendor_id=:v AND game_id=:g'),
                                  {'v': link['vendor_id'], 'g': game['id']}).scalar() or 'slot'
        cards = db.session.execute(text('''SELECT profile, definition, rates, is_active, archived FROM desk_rate_cards
            WHERE vendor_id=:v AND game_id=:g AND is_active AND NOT archived ORDER BY profile'''),
            {'v': link['vendor_id'], 'g': game['id']}).mappings().all()
    from app.services.rate_card_pricing import resolve_definition
    for card in cards:
        try:
            definition = resolve_definition(card)
            consoles = definition.get('console_ids') or []
            # In slot mode only a game's own card applies at the desk (rate_card_pricing.candidate_cards).
            if (consoles and link['console_id'] not in consoles) or (mode != 'variants' and not definition.get('game_variant')):
                continue
            result['rates'] += _card_rates(definition, slot_minutes)
        except (ValueError, KeyError, TypeError, IndexError):
            current_app.logger.warning('Arena TV skipped rate card %s of cafe %s', card['profile'], link['vendor_id'])
    if mode != 'variants' or not result['rates']:
        base = {'name': game['game_name'], 'durationMinutes': slot_minutes, 'price': rupees(game['single_slot_price']), 'players': 1}
        if offers and Decimal(str(offers[0]['offered_price'])) < Decimal(str(game['single_slot_price'])):
            best = offers[0]
            base.update(regularPrice=base['price'], price=rupees(best['offered_price']),
                        validFrom=tv.iso(best['start']), validTo=tv.iso(best['end']))
        result['rates'].insert(0, base)
    result['rates'] = result['rates'][:MAX_RATES]
    result['offers'] = [{
        'title': o['offer_name'],
        'text': o['offer_description'] or f"₹{rupees(o['offered_price'])} instead of ₹{rupees(o['default_price'])} for {slot_minutes} min",
        'endsAt': tv.iso(o['end'])} for o in offers[:MAX_OFFERS]]
    return result


# ---------------------------------------------------------------- schedule

def _bookings(link, now):
    """Bookings already placed on this station, back-to-back slots of one gamer joined."""
    from app.services.kiosk_runtime import assigned_consoles, utc_window
    today = now.astimezone(IST).date()
    rows = db.session.execute(text(f'''SELECT d.*, b.squad_details, u.name AS user_name FROM VENDOR_{int(link['vendor_id'])}_DASHBOARD d
        JOIN bookings b ON b.id=d.book_id LEFT JOIN users u ON u.id=b.user_id
        WHERE d.book_status='upcoming' AND lower(b.status) IN ('confirmed','booked','checked_in')
          AND d.date BETWEEN :first AND :last ORDER BY d.date, d.start_time, d.book_id'''),
        {'first': today - timedelta(days=1), 'last': today + timedelta(days=1)}).mappings().all()
    result = []
    for row in rows:
        row = dict(row)
        details = row['squad_details'] if isinstance(row['squad_details'], dict) else {}
        reserved = {int(c) for c in details.get('desk_console_ids') or []}
        if link['console_id'] not in assigned_consoles(dict(row, squad_details=details)) | reserved:
            continue
        try:
            start, end = utc_window(row['date'], row['start_time'], row['end_time'])
        except KioskError:
            continue
        if end <= now:
            continue
        last = result[-1] if result else None
        if last and last['end'] == start and last['user_id'] == row.get('user_id'):
            last['end'] = end
        else:
            result.append({'start': start, 'end': end, 'user_id': row.get('user_id'), 'name': row['user_name']})
    return result


def schedule(link, now=None):
    """Next booking on this station and how long a walk-in could play from now.

    App bookings get a station only at check-in. Until then they show up as slot
    capacity: once every console of this type is taken for a slot, this station
    is only free until that slot starts.
    """
    now = now or tv.utcnow()
    playing = tv.lifecycle(tv.active_runtime(link['id']), now) in ('ACTIVE', 'EXPIRING')
    upcoming = _bookings(link, now)
    booking = upcoming[0] if upcoming else None
    game = _game(link['console_id'], link['vendor_id'])
    available, until = False, None
    if game and not playing:
        cursor = None
        for start, end, is_open in _slots(link['vendor_id'], game['id'], now):
            if end <= now:
                continue
            if cursor is None:
                if start > now or not is_open:
                    break  # closed now, or every console of this type is taken
                available, cursor = True, end
            elif start == cursor and is_open:
                cursor = end
            elif start >= cursor:
                break
            if cursor >= now + LOOKAHEAD:
                break
        if available and cursor < now + LOOKAHEAD:
            until = cursor
        if available and booking:
            if booking['start'] <= now:
                available, until = False, None
            elif until is None or booking['start'] < until:
                until = booking['start']
    return {'availableNow': available, 'freeUntil': tv.iso(until),
            'nextBooking': {'startsAt': tv.iso(booking['start']), 'endsAt': tv.iso(booking['end']),
                            'displayName': first_name(booking['name'])} if booking else None}


# ---------------------------------------------------------------- promotions

def _website():
    return str(current_app.config.get('HASH_WEBSITE_URL') or 'https://www.hashforgamers.com').rstrip('/')


def promotions(link, now=None):
    """Published events of this cafe, and the standings of its latest one with results."""
    now = now or tv.utcnow()
    result = {'tournaments': [], 'leaderboardTitle': None, 'leaderboard': []}
    if not _exists('events'):
        return result
    for row in db.session.execute(text("""SELECT title, game, start_at, banner_image_url FROM events
            WHERE vendor_id=:v AND visibility AND status IN ('published','ongoing') AND end_at > :now
            ORDER BY start_at, id LIMIT :n"""), {'v': link['vendor_id'], 'now': now, 'n': MAX_TOURNAMENTS}).mappings():
        result['tournaments'].append({'title': row['title'], 'game': row['game'], 'startsAt': tv.iso(row['start_at']),
                                      'imageUrl': https(row['banner_image_url']), 'joinUrl': _website() + '/tournaments'})
    if not _exists('teams', 'tournament_matches', 'winners'):
        return result
    event = db.session.execute(text("""SELECT e.id, e.title FROM events e WHERE e.vendor_id=:v AND e.visibility
          AND e.status <> 'draft' AND e.status <> 'canceled'
          AND (EXISTS (SELECT 1 FROM winners w WHERE w.event_id=e.id)
               OR EXISTS (SELECT 1 FROM tournament_matches m WHERE m.event_id=e.id AND m.winner_team_id IS NOT NULL))
        ORDER BY e.start_at DESC, e.id LIMIT 1"""), {'v': link['vendor_id']}).mappings().first()
    if not event:
        return result
    teams = db.session.execute(text("""SELECT t.team_name, t.is_individual, w.rank,
            (SELECT count(*) FROM tournament_matches m WHERE m.event_id=t.event_id AND m.winner_team_id=t.id) AS wins
        FROM teams t LEFT JOIN winners w ON w.event_id=t.event_id AND w.team_id=t.id
        WHERE t.event_id=:e ORDER BY w.rank NULLS LAST, wins DESC, t.created_at LIMIT :n"""),
        {'e': event['id'], 'n': MAX_LEADERS}).mappings().all()
    result['leaderboardTitle'] = event['title']
    for index, row in enumerate((t for t in teams if t['rank'] or t['wins']), start=1):
        # A solo entry is saved under the player's own name.
        name = first_name(row['team_name']) if row['is_individual'] else str(row['team_name'] or '').strip()[:40]
        result['leaderboard'].append({'rank': int(row['rank'] or index), 'displayName': name or 'Player', 'score': int(row['wins'])})
    return result


# ---------------------------------------------------------------- session summary

def book_again_url(vendor_id):
    """Same address as the cafe's booking poster (hash-dashboard lib/booking-poster.ts)."""
    name = db.session.execute(text("SELECT COALESCE(NULLIF(trim(display_name), ''), cafe_name) FROM vendors WHERE id=:v"),
                              {'v': vendor_id}).scalar() or ''
    slug = re.sub(r'[^a-z0-9]+', '-', name.lower().replace('&', ' and ')).strip('-')[:70].rstrip('-')
    return f"{_website()}/book/{slug + '-' if slug else ''}{int(vendor_id)}?" + urlencode({'utm_source': 'arena_tv', 'utm_medium': 'qr'})


def summary(link, session_id, now=None):
    now = now or tv.utcnow()
    row = db.session.get(tv.runtime_model(), str(session_id)[:36])
    if row is None or row.link_id != link['id']:
        raise KioskError('session_not_found', 404)
    end = tv.aware(row.ended_at) or min(now, tv.aware(tv.play_end(row)))
    # The end the player was first given is on the first event this TV was sent.
    first = db.session.execute(text("""SELECT payload->'session'->>'expiresAt' FROM device_events
        WHERE runtime_id=:r AND link_id=:l AND direction='out' AND event_type LIKE 'session.%' ORDER BY id LIMIT 1"""),
        {'r': row.id, 'l': link['id']}).scalar()
    extended = (min(end, tv.aware(row.reserved_until)) - datetime.fromisoformat(first.replace('Z', '+00:00'))) if first else timedelta(0)
    from app.services import console_tv_settings
    review = console_tv_settings.read(link['vendor_id'])['settings']['session_end']['review_url']

    def minutes(delta):
        return max(0, round(delta.total_seconds() / 60))
    return {'sessionId': row.id, 'status': tv.lifecycle(row, now), 'startedAt': tv.iso(row.started_at), 'endedAt': tv.iso(row.ended_at),
            'minutesPlayed': minutes(end - tv.aware(row.started_at)), 'minutesExtended': minutes(extended),
            'reviewUrl': review or None, 'bookAgainUrl': book_again_url(link['vendor_id'])}


# ---------------------------------------------------------------- change notices

def _version(content):
    return hashlib.sha256(json.dumps(content, sort_keys=True, default=str).encode()).hexdigest()[:16]


def feed_versions(link):
    if not ready():
        return None
    rows = db.session.execute(text('SELECT feed, version FROM console_tv_feeds WHERE link_id=:l'), {'l': link['id']}).all()
    return dict({feed: None for feed in FEEDS}, **{feed: version for feed, version in rows})


def refresh_feeds(link):
    """Record this TV's current content; returns the events for what changed."""
    emits = []
    for feed, build in (('rates', rates), ('schedule', schedule), ('promotions', promotions)):
        try:
            with db.session.begin_nested():
                version = _version(build(link))
                changed = db.session.execute(text('''INSERT INTO console_tv_feeds (link_id, feed, version) VALUES (:l, :f, :v)
                    ON CONFLICT (link_id, feed) DO UPDATE SET version=EXCLUDED.version, updated_at=CURRENT_TIMESTAMP
                    WHERE console_tv_feeds.version <> EXCLUDED.version RETURNING 1'''),
                    {'l': link['id'], 'f': feed, 'v': version}).scalar()
        except Exception:
            current_app.logger.exception('Arena TV %s check failed link=%s', feed, link['id'])
            continue
        if changed:
            kind = f'device.{feed}.updated'
            emits.append((kind, tv.envelope(kind, link, version=version)))
    return emits


def sweep_feeds(force=False):
    """Every 30 s, for online TVs only. Safe on several workers: one row update wins."""
    global _last_feed_sweep
    if not force and clock.monotonic() - _last_feed_sweep < FEED_SECONDS:
        return
    _last_feed_sweep = clock.monotonic()
    if not ready():
        db.session.rollback()
        return
    ids = db.session.execute(text("""SELECT id FROM console_link_sessions WHERE status='active' AND device_type='CONSOLE_TV'
        AND last_heartbeat_at > CURRENT_TIMESTAMP - make_interval(secs => :s) ORDER BY id"""), {'s': tv.offline_after()}).scalars().all()
    for link_id in ids:
        link = tv.link_by_id(link_id)
        emits = refresh_feeds(link) if link else []
        db.session.commit()
        for kind, payload in emits:
            tv.send_to_device(link, kind, payload)
