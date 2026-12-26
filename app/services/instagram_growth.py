"""What a cafe owner should do on Instagram next, and what Instagram brought in.

Joins the cafe's Instagram account (posts and their numbers) with what the cafe already has on
Hash (quiet hours, offers, tournaments, passes, food, online bookings):

  actions  the few things worth doing now, most useful first
  ideas    ready-to-post ideas with captions, built only from real offers, events and numbers
  results  taps on the cafe's Instagram booking link, online bookings and new online gamers
  patterns which kind of post and which time of day works for this account

``growth(vendor_id, days)`` reads; the ``build_*`` functions are pure so they can be tested alone.
Nothing here claims Instagram caused a booking: only link taps are known to come from Instagram.
"""
import re
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from flask import current_app
from sqlalchemy import text

from app.extension.extensions import db
from app.services import instagram_service as ig

IST = timezone(timedelta(hours=5, minutes=30))
WEEKDAYS = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')
TAP_SOURCES = ('bio', 'story', 'post', 'dm')
TAPS_PER_DAY = 5000      # per cafe: past this the count is noise, not customers
POSTS_READ = 25
CACHE_SECONDS = 300
MAX_IDEAS = 6

_cache = {}
_cache_lock = threading.Lock()


def _today():
    return datetime.now(IST).date()


# --------------------------------------------------------------------------- reading

def _rows(sql, **params):
    """Rows of an optional read. A table or column this cafe's database lacks yields None, so one
    missing migration never takes the whole page down."""
    try:
        return [dict(r) for r in db.session.execute(text(sql), params).mappings()]
    except Exception as error:  # noqa: BLE001 - reported, and the page shows the rest
        db.session.rollback()
        current_app.logger.warning('Instagram growth read skipped: %s', str(error).splitlines()[0][:200])
        return None


def record_tap(vendor_id, source, visitor):
    """Count one visitor on the cafe's Instagram link. Returns whether it was counted."""
    source = source if source in TAP_SOURCES else 'bio'
    visitor = str(visitor or '').strip().lower()
    if not re.fullmatch(r'[0-9a-f]{32}', visitor):
        return False
    done = db.session.execute(text('''
        INSERT INTO instagram_link_taps(vendor_id, tapped_on, source, visitor)
        SELECT a.vendor_id, :d, :s, :h FROM instagram_accounts a WHERE a.vendor_id=:v
          AND (SELECT count(*) FROM instagram_link_taps t WHERE t.vendor_id=:v AND t.tapped_on=:d) < :cap
        ON CONFLICT DO NOTHING'''),
        {'v': vendor_id, 'd': _today(), 's': source, 'h': visitor, 'cap': TAPS_PER_DAY})
    db.session.commit()
    return bool(done.rowcount)


def link_taps(vendor_id, days, today):
    start = today - timedelta(days=days - 1)
    rows = _rows('''SELECT tapped_on, source, count(*) AS n FROM instagram_link_taps
        WHERE vendor_id=:v AND tapped_on >= :f GROUP BY 1, 2''', v=vendor_id, f=start - timedelta(days=days))
    if rows is None:
        return None
    sources = defaultdict(int)
    total = previous = 0
    for row in rows:
        if row['tapped_on'] >= start:
            total += row['n']
            sources[row['source']] += row['n']
        else:
            previous += row['n']
    return {'total': total, 'previous': previous, 'by_source': dict(sources)}


def online_bookings(vendor_id, days, today):
    """Bookings made in the Hash app or on the website, per India date, this period and the one before."""
    rows = _rows('''
        WITH t AS (
          SELECT booking_id, user_id, source_channel, id,
                 ((booking_date + COALESCE(booking_time, time '00:00')) + interval '5 hours 30 minutes')::date AS day
          FROM transactions WHERE vendor_id=:v AND booking_date >= :f)
        SELECT day, count(DISTINCT booking_id) AS bookings FROM t
        WHERE source_channel='app' AND booking_id IS NOT NULL GROUP BY day''',
        v=vendor_id, f=today - timedelta(days=2 * days + 1))
    new = _rows('''
        SELECT day, count(*) AS gamers FROM (
          SELECT DISTINCT ON (user_id) user_id, source_channel,
                 ((booking_date + COALESCE(booking_time, time '00:00')) + interval '5 hours 30 minutes')::date AS day
          FROM transactions WHERE vendor_id=:v AND user_id IS NOT NULL
          ORDER BY user_id, booking_date, booking_time, id) first
        WHERE source_channel='app' AND day >= :f GROUP BY day''',
        v=vendor_id, f=today - timedelta(days=2 * days))
    if rows is None or new is None:
        return None
    start = today - timedelta(days=days - 1)
    before = start - timedelta(days=days)

    def split(items, key):
        current = sum(r[key] for r in items if start <= r['day'] <= today)
        return current, sum(r[key] for r in items if before <= r['day'] < start)
    booked, booked_before = split(rows, 'bookings')
    gamers, gamers_before = split(new, 'gamers')
    return {'bookings': booked, 'bookings_previous': booked_before, 'new_gamers': gamers,
            'new_gamers_previous': gamers_before, 'by_day': {r['day']: r['bookings'] for r in rows}}


def cafe_facts(vendor_id, today):
    """Real things this cafe could post about. Missing ones are simply absent."""
    now = datetime.now(IST).replace(tzinfo=None)
    vendor = (_rows("SELECT COALESCE(NULLIF(trim(display_name), ''), cafe_name) AS name FROM vendors WHERE id=:v", v=vendor_id) or [{}])[0]
    facts = {'name': vendor.get('name') or 'our cafe'}
    facts['tournament'] = next(iter(_rows('''
        SELECT id::text AS id, title, game, start_at, prize_pool, registration_fee FROM events
        WHERE vendor_id=:v AND visibility AND status='published' AND start_at > now() AND start_at < now() + interval '30 days'
          AND (registration_deadline IS NULL OR registration_deadline > now())
        ORDER BY start_at LIMIT 1''', v=vendor_id) or []), None)
    facts['offer'] = next(iter(_rows('''
        SELECT o.id, o.offer_name AS name, g.game_name AS console, o.default_price, o.offered_price,
               o.start_date, o.start_time, o.end_date, o.end_time
        FROM console_pricing_offers o JOIN available_games g ON g.id = o.available_game_id
        WHERE o.vendor_id=:v AND o.is_active AND o.offered_price < o.default_price
          AND o.end_date + o.end_time > :now AND o.start_date <= :soon
        ORDER BY (o.default_price - o.offered_price) / NULLIF(o.default_price, 0) DESC, o.start_date LIMIT 1''',
        v=vendor_id, now=now, soon=today + timedelta(days=7)) or []), None)
    facts['app_offer'] = next(iter(_rows('''
        SELECT id, name, percent_off, ends_at FROM app_booking_offers
        WHERE vendor_id=:v AND ended_at IS NULL AND starts_at <= :now AND ends_at > :now
        ORDER BY percent_off DESC LIMIT 1''', v=vendor_id, now=now) or []), None)
    facts['pass'] = next(iter(_rows('''
        SELECT id, name, price, days_valid, pass_mode, total_hours FROM cafe_passes
        WHERE vendor_id=:v AND is_active AND price > 0 ORDER BY id DESC LIMIT 1''', v=vendor_id) or []), None)
    try:
        from app.services import owner_analytics
        facts.update(habits(owner_analytics.analytics(vendor_id, 30)))
    except Exception:  # noqa: BLE001 - the ideas that need it are left out
        db.session.rollback()
        current_app.logger.exception('Instagram growth could not read cafe analytics')
    return facts


MIN_SESSIONS = 10  # below this "quiet" or "most played" would be a guess


def habits(result):
    """Quiet block, busiest hour, most played setup and best-selling snack from owner analytics."""
    from app.services.owner_analytics import _peak_and_quiet, _quiet_block
    out = {}
    played = sum(t.get('sessions') or 0 for t in result.get('console_types') or [])
    if played >= MIN_SESSIONS:
        quiet = _quiet_block(result, length=3, min_start=10, max_start=20)
        if quiet:
            out['quiet'] = {'weekday': quiet[1], 'start': quiet[2], 'end': quiet[3], 'busy_pct': round(quiet[0])}
        peak, _ = _peak_and_quiet(result)
        if peak and peak[0] > 0:
            out['peak'] = {'weekday': peak[1], 'hour': peak[2]}
        top = max(result['console_types'], key=lambda t: t.get('sessions') or 0)
        if top.get('name') and top['name'] != 'Other':
            out['top_setup'] = {'name': top['name'], 'sessions': top['sessions']}
    items = (result.get('fnb') or {}).get('top_items') or []
    if items and (items[0].get('qty') or 0) >= 5:
        out['snack'] = {'name': items[0]['name'], 'qty': items[0]['qty']}
    return out


def _cached(key, read):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
    if hit and hit[0] > now:
        return hit[1]
    value = read()
    with _cache_lock:
        if len(_cache) > 500:
            _cache.clear()
        _cache[key] = (now + CACHE_SECONDS, value)
    return value


# --------------------------------------------------------------------------- patterns

def _when(stamp):
    try:
        return datetime.strptime(str(stamp), '%Y-%m-%dT%H:%M:%S%z').astimezone(IST)
    except (TypeError, ValueError):
        return None


def _format(post):
    if post.get('media_product_type') == 'REELS' or post.get('media_type') == 'VIDEO':
        return 'reel'
    return 'carousel' if post.get('media_type') == 'CAROUSEL_ALBUM' else 'photo'


def hour_label(hour):
    hour = int(hour) % 24
    return f"{hour % 12 or 12} {'AM' if hour < 12 else 'PM'}"


def build_patterns(posts, facts, today):
    dated = [(p, _when(p.get('timestamp'))) for p in posts]
    dated = [(p, w) for p, w in dated if w]
    dated.sort(key=lambda pair: pair[1], reverse=True)
    last = dated[0][1] if dated else None
    month = [w for _, w in dated if (today - w.date()).days < 28]
    reach = [(p, w, p['metrics']['reach']) for p, w in dated if (p.get('metrics') or {}).get('reach')]

    groups = defaultdict(list)
    for post, _, value in reach:
        groups[_format(post)].append(value)
    formats = [{'format': k, 'posts': len(v), 'avg_reach': round(sum(v) / len(v))} for k, v in groups.items()]
    formats.sort(key=lambda f: -f['avg_reach'])
    # A comparison needs a few of each kind, or one lucky post decides it.
    solid = [f for f in formats if f['posts'] >= 3]
    best_format = None
    if len(solid) >= 2 and solid[-1]['avg_reach'] and solid[0]['avg_reach'] >= 1.25 * solid[-1]['avg_reach']:
        best_format = {'format': solid[0]['format'], 'other': solid[-1]['format'],
                       'times': round(solid[0]['avg_reach'] / solid[-1]['avg_reach'], 1)}

    best_time = None
    bands = defaultdict(list)
    for _, when, value in reach:
        bands[when.hour // 3 * 3].append(value)
    solid_bands = {h: sum(v) / len(v) for h, v in bands.items() if len(v) >= 3}
    if len(solid_bands) >= 2:
        hour = max(solid_bands, key=solid_bands.get)
        best_time = {'start': hour, 'end': hour + 3, 'label': f'{hour_label(hour)} to {hour_label(hour + 3)}', 'basis': 'posts'}
    elif facts.get('peak'):
        hour = (facts['peak']['hour'] - 3) % 24
        if 9 <= hour <= 21:
            best_time = {'start': hour, 'end': hour + 2, 'label': f'{hour_label(hour)} to {hour_label(hour + 2)}', 'basis': 'cafe',
                         'peak': hour_label(facts['peak']['hour'])}

    top = max(reach, key=lambda r: r[2])[0] if len(reach) >= 3 else None
    average = sum(r[2] for r in reach) / len(reach) if reach else 0
    top_post = None
    if top and top['metrics']['reach'] >= 1.5 * average:
        top_post = {k: top.get(k) for k in ('id', 'caption', 'media_type', 'media_product_type', 'media_url', 'thumbnail_url',
                                            'permalink', 'timestamp', 'like_count', 'comments_count')}
        top_post.update(reach=top['metrics']['reach'], times=round(top['metrics']['reach'] / average, 1),
                        days_old=(today - _when(top['timestamp']).date()).days)
    return {'last_post_at': last.isoformat() if last else None,
            'days_since_post': (today - last.date()).days if last else None,
            'posts_28d': len(month), 'posts_28d_capped': len(month) >= POSTS_READ,
            'formats': formats, 'best_format': best_format, 'best_time': best_time, 'top_post': top_post}


def build_post_days(posts, online, today):
    """Online bookings on days with a post (and the day after) against the other days, last 28 days.
    None until there are enough days and bookings for the two averages to mean something."""
    if not online:
        return None
    days = [w.date() for w in (_when(p.get('timestamp')) for p in posts) if w]
    first = today - timedelta(days=28)
    if len(posts) >= POSTS_READ and days:
        first = max(first, min(days))  # older posts were not read, so earlier days are unknown
    span = [first + timedelta(days=i) for i in range((today - first).days)]  # today is not over yet
    active = {d + timedelta(days=i) for d in days for i in (0, 1)}
    with_post = [online['by_day'].get(d, 0) for d in span if d in active]
    without = [online['by_day'].get(d, 0) for d in span if d not in active]
    if len(with_post) < 5 or len(without) < 5 or sum(with_post) + sum(without) < 20:
        return None
    return {'with_post': round(sum(with_post) / len(with_post), 1), 'without': round(sum(without) / len(without), 1),
            'days_with_post': len(with_post), 'days_without': len(without)}


# --------------------------------------------------------------------------- next steps

def link_in_bio(profile, taps):
    shown = f"{profile.get('website') or ''} {profile.get('biography') or ''}".lower()
    return 'hashforgamers.com' in shown or bool(taps and taps['by_source'].get('bio'))


def build_actions(profile, patterns, taps, story_live, facts, follows=None):
    """Things to do now, most useful first. `do` tells the dashboard what the button opens."""
    out = []

    def add(key, score, title, detail, do, label, **extra):
        out.append(dict(extra, id=key, score=score, title=title, detail=detail, do=do, label=label))

    if not link_in_bio(profile, taps):
        add('bio_link', 95, 'Put your booking link in your bio',
            'People who like a post have nowhere to book yet. Copy your link, then in Instagram open Edit profile and add it under Links.',
            'copy_link', 'Copy link')
    gap = patterns['days_since_post']
    if gap is None:
        add('first_post', 90, 'Share your first post', 'Pick a ready-made idea below. The picture and caption are already done.', 'ideas', 'See ideas')
    elif gap >= 4:
        add('post_gap', 88 if gap >= 7 else 70, f'No new post for {gap} days',
            'Pick a ready-made idea below. The picture and caption are already done.', 'ideas', 'See ideas')
    top = patterns['top_post']
    if top and top['days_old'] <= 21:
        add('boost_top', 72, f"One post reached {top['times']:g}x your usual",
            f"It reached {top['reach']:,} accounts. A post that already does well is the safest one to put a small budget on.",
            'boost', 'Boost it', post=top)
    if story_live is False:
        add('story', 60, 'No story is live today',
            "Stories sit at the top of your followers' screen for 24 hours. Share a free setup, an offer or tonight's crowd.", 'story_idea', 'Make a story')
    best = patterns['best_format']
    if best:
        plural = {'reel': 'Reels', 'photo': 'Photos', 'carousel': 'Albums'}
        add('format', 50, f"{plural[best['format']]} reach {best['times']:g}x more people than {plural[best['other']].lower()}",
            f"That is the average across your latest posts. Make your next one {'an album' if best['format'] == 'carousel' else 'a ' + best['format']}.",
            'compose', 'New post', kind={'reel': 'reel', 'photo': 'image', 'carousel': 'carousel'}[best['format']])
    if follows and (follows.get('unfollowed') or 0) > (follows.get('followed') or 0) and (follows.get('unfollowed') or 0) >= 5:
        add('followers', 45, f"{follows['unfollowed']} people unfollowed and {follows.get('followed') or 0} followed this week",
            'Mix in more of your own players, setups and high scores between offers. Those are the posts people stay for.', 'ideas', 'See ideas')
    if facts.get('quiet') and not facts.get('offer'):
        q = facts['quiet']
        add('quiet_offer', 40, f"{WEEKDAYS[q['weekday']]} {hour_label(q['start'])} to {hour_label(q['end'])} is your quietest time",
            'Create an offer for it and it becomes a ready-made post here.', 'pricing', 'Create offer')
    out.sort(key=lambda a: -a['score'])
    return out


# --------------------------------------------------------------------------- post ideas

def _money(value):
    from app.services.owner_analytics import _inr
    return _inr(value)


def _clock(value):
    return value.strftime('%I:%M %p').lstrip('0').replace(':00', '')


def _day(value):
    return f"{value.day} {value.strftime('%b')}"


SETUP_NAMES = {'pc': 'PC', 'ps5': 'PS5', 'ps4': 'PS4', 'ps': 'PlayStation', 'xbox': 'Xbox', 'vr': 'VR', 'vr_headset': 'VR',
               'racing_rig': 'racing rig', 'private_room': 'private room'}


def _setup(name):
    raw = str(name or '').strip()
    return SETUP_NAMES.get(raw.lower().replace(' ', '_'), raw)


# Fixed-date days only, so nothing here goes out of date.
FESTIVE = ((1, 1, 'Happy New Year', 'New year, new high scores'), (1, 26, 'Happy Republic Day', 'Squad up today'),
           (8, 15, 'Happy Independence Day', 'Squad up today'), (12, 25, 'Merry Christmas', 'Good games to everyone'))


def _tags(*extra):
    """Up to 5: Instagram counts no more than five hashtags on a post."""
    seen = []
    for tag in list(extra) + ['gamingcafe', 'gamingindia', 'gamer']:
        tag = re.sub(r'[^a-z0-9]', '', str(tag or '').lower())
        if 2 < len(tag) <= 30 and tag not in seen:
            seen.append(tag)
    return ' '.join('#' + t for t in seen[:5])


BOOK = 'Book your slot from the link in our bio.'


def build_ideas(facts, today):
    """Ready-to-post ideas. Prices, dates and names always come from the cafe's own data."""
    name = facts.get('name') or 'our cafe'
    ideas = []

    def add(key, why, title, headline, subline, badge, captions, tags=(), format='image', shots=None, score=0, footer='Book from the link in our bio'):
        ideas.append({'id': key, 'why': why, 'title': title, 'format': format, 'score': score, 'shots': shots,
                      'art': None if format == 'reel' else {'headline': headline, 'subline': subline, 'badge': badge, 'footer': footer},
                      'captions': [f'{c}\n\n{_tags(*tags)}' for c in captions]})

    t = facts.get('tournament')
    if t:
        start = t['start_at'].astimezone(IST)
        when = f"{WEEKDAYS[start.weekday()][:3]}, {_day(start)}"
        clock = _clock(start)
        prize = f"{_money(t['prize_pool'])} prize pool" if (t.get('prize_pool') or 0) > 0 else ''
        fee = f"Entry {_money(t['registration_fee'])}" if (t.get('registration_fee') or 0) > 0 else 'Free entry'
        details = '. '.join(x for x in (f'{when} at {clock}', prize, fee) if x)
        left = (start.date() - today).days
        add(f"tournament-{t['id']}", 'Starts today' if left <= 0 else f"Starts in {left} day{'' if left == 1 else 's'}", 'Fill your tournament',
            t['title'], f'{when}, {clock}', prize or fee,
            [f"{t['title']} at {name}.\n{details}.\n\nTag the squad you're bringing, and DM us to enter.",
             f"Think your squad can win this?\n\n{t['title']}\n{details}\n\nDM us to enter."],
            (t.get('game'), 'esportsindia', 'gamingtournament'), score=100, footer='DM us to enter')

    o = facts.get('offer')
    if o:
        setup = _setup(o['console'])
        starts = o['start_date'] > today
        if o['start_date'] == o['end_date']:
            until = f"{_day(o['start_date'])}, {_clock(o['start_time'])} to {_clock(o['end_time'])}"
        else:
            until = (f"from {_day(o['start_date'])} " if starts else '') + f"until {_day(o['end_date'])}"
        now_price, old_price = _money(o['offered_price']), _money(o['default_price'])
        add(f"offer-{o['id']}", 'You have this offer running' if not starts else 'This offer starts soon', 'Tell people about your offer',
            f'{setup} at {now_price}', until[0].upper() + until[1:], f'Usually {old_price}',
            [f'{setup} at {now_price} instead of {old_price}, {until}.\n\n{BOOK}',
             f'Your sign to finally get that {setup} session in.\n{now_price} instead of {old_price}, {until}.\n\n{BOOK}'],
            (f'{setup}gaming',), score=92)

    a = facts.get('app_offer')
    if a:
        add(f"app-offer-{a['id']}", 'You have this offer running', 'Tell people about your online offer',
            f"{a['percent_off']}% off", 'When you book online', f"Until {_day(a['ends_at'])}",
            [f"{a['percent_off']}% off your slot at {name} when you book online on Hash. Until {_day(a['ends_at'])}.\n\n{BOOK}"], score=90)

    for month, day, greeting, line in FESTIVE:
        for year in (today.year, today.year + 1):
            left = (date(year, month, day) - today).days
            if 0 <= left <= 5:
                add(f'festive-{month}-{day}', 'Today' if left == 0 else f"{_day(date(year, month, day))} is {left} day{'' if left == 1 else 's'} away",
                    f'Post your {greeting} wishes',
                    greeting, line, f'From {name}',
                    [f'{greeting} from everyone at {name}.\n\nWho are you teaming up with first?'], score=95 if left <= 2 else 70, footer='')

    q = facts.get('quiet')
    if q:
        day, span = WEEKDAYS[q['weekday']], f"{hour_label(q['start'])} to {hour_label(q['end'])}"
        add('quiet', f'{day} {span} is your quietest time', f'Fill {day} {span}',
            'Less waiting. More playing.', f'{day}, {span}', 'Quiet hours',
            [f'Best time to get your favourite setup at {name}: {day}, {span}.\nLess waiting, more playing.\n\n{BOOK}',
             f'Hate waiting for a seat? Come {day}, {span}.\n\n{BOOK}'], score=65)

    if today.weekday() in (2, 3, 4, 5):
        add('weekend', 'Weekend plans are made now', 'Get weekend squads to book early',
            'Weekend squad night', 'Book before the seats go', 'Fri to Sun',
            [f"Who's in for the weekend at {name}?\nTag your squad and lock your seats early.\n\n{BOOK}",
             f'Weekend plan sorted: your squad, our setups.\n\n{BOOK}'], ('squadgoals',), score=62)

    top = facts.get('top_setup')
    if top:
        setup = _setup(top['name'])
        add('top_setup', f"Your most played setup: {top['sessions']} sessions in 30 days", f'Show off your {setup} setup', None, None, None,
            [f'The most played setup at {name} right now: {setup}.\n\nWhat would you play first?'], (f'{setup}gaming', 'gamingsetup'),
            format='reel', score=58,
            shots=[f'2 seconds: hands on the controls of the {setup}', '3 seconds: slow walk past the setup with the screen on',
                   '3 seconds: a player reacting to a win (ask them first)', 'Last 2 seconds: your sign or front door'])

    p = facts.get('pass')
    if p:
        hours = float(p.get('total_hours') or 0)
        length = f'{hours:g} hours' if p.get('pass_mode') == 'hour_based' and hours else (f"{p['days_valid']} days" if p.get('days_valid') else '')
        price = _money(p['price'])
        add(f"pass-{p['id']}", 'You sell this pass', 'Sell your pass to regulars', p['name'], length or 'For regulars', price,
            [f"Playing every week? Get the {p['name']} at {name}.\n{price}{' for ' + length if length else ''}.\n\nAsk at the desk or DM us."], score=48)

    s = facts.get('snack')
    if s:
        add('snack', f"Your best seller: {s['qty']} sold in 30 days", f"Post your {s['name']}", s['name'], 'The gamer favourite', 'Order at your seat',
            [f"Most ordered at {name} right now: {s['name']}.\n\nWhat's your gaming snack?"], ('gamingsnacks',), score=42)

    # Always useful, so a brand-new cafe has something too. They take turns by week.
    evergreen = [
        ('tour', 'Cafe tours help new gamers pick you', 'Film a 15-second cafe tour', [f'Your next gaming spot: {name}.\n\n{BOOK}'],
         ['3 seconds: walk in through the front door', '4 seconds: slow pan across all the setups', '4 seconds: close-up of a game running',
          '2 seconds: food or drinks on a desk', 'Last 2 seconds: your sign']),
        ('question', 'Questions get comments, and comments get reach', 'Ask your followers a question', [
            'Settle this in the comments: controller or keyboard and mouse?', 'One game you will never uninstall. Go.'], None),
        ('player', 'Players share posts they are in', 'Feature a player of the week', [
            f'Player of the week at {name}.\n\nThink you can beat this? Come prove it.'],
         ['Ask a regular if you can film them', '5 seconds: them playing, from behind the screen', '3 seconds: the score or win screen',
          'Last 2 seconds: them holding up a peace sign or a trophy']),
    ]
    turn = today.isocalendar()[1] % len(evergreen)
    for i, (key, why, title, captions, shots) in enumerate(evergreen[turn:] + evergreen[:turn]):
        add(f'{key}-{today.isocalendar()[1]}', why, title, 'Controller or keyboard?', 'Tell us in the comments', 'Pick a side', captions,
            format='reel' if shots else 'image', shots=shots, score=30 - i, footer='')
    ideas.sort(key=lambda i: -i['score'])
    return ideas[:MAX_IDEAS]


# --------------------------------------------------------------------------- entry point

def _story_live(vendor_id):
    """True or False, or None when Instagram did not say."""
    data = ig._safe(lambda: ig.call(vendor_id, 'GET', '{ig}/stories', me=True, params={'fields': 'id', 'limit': 1}))
    return None if data is None else bool(data.get('data'))


def _account_read(vendor_id):
    # A cafe is often opened in several tabs: keep Instagram's slow numbers for a few minutes.
    return {'posts': ig.content_performance(vendor_id, POSTS_READ),
            'profile': ig._safe(lambda: ig.call(vendor_id, 'GET', 'me', params={'fields': 'website,biography'})) or {},
            'story_live': _story_live(vendor_id), 'follows': ig._safe(lambda: ig.follows(vendor_id, 7))}


def growth(vendor_id, days):
    days = 7 if int(days or 7) <= 7 else 28
    today = _today()
    row = ig._account(vendor_id)
    account = _cached((vendor_id, row['ig_user_id']), lambda: _account_read(vendor_id))
    facts = cafe_facts(vendor_id, today)
    patterns = build_patterns(account['posts'], facts, today)
    taps = link_taps(vendor_id, days, today)
    online = online_bookings(vendor_id, days, today)
    month = online if days == 28 else online_bookings(vendor_id, 28, today)
    results = {'taps': taps, 'bookings': None, 'post_days': build_post_days(account['posts'], month, today)}
    if online:
        results['bookings'] = {k: v for k, v in online.items() if k != 'by_day'}
    return {'days': days, 'cafe_name': facts['name'], 'results': results, 'patterns': patterns,
            'actions': build_actions(account['profile'], patterns, taps, account['story_live'], facts, account['follows']),
            'ideas': build_ideas(facts, today)}


def forget(vendor_id):
    """Drop the kept numbers, for example right after a new post."""
    with _cache_lock:
        for key in [k for k in _cache if k[0] == vendor_id]:
            _cache.pop(key, None)
