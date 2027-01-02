"""How long each station was played, day by day, for any dates the owner picks.

Counts time actually played, not time booked:

* a PC or console TV run uses the clock Hash kept for it (``kiosk_runtime_sessions``),
  so extra time and early ends are included
* a session ended at the desk stops when staff ended it (``released_at`` / early release)
* only when neither was recorded does the booked end count

``load`` reads the database; ``compute`` is pure, so it can be tested without Postgres.
Dates and times are cafe-local (IST). Play past midnight counts on the day it was played.
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, datetime, time, timedelta

from sqlalchemy import text

from app.extension.extensions import db
from app.services.owner_analytics_reports import is_dead, nice_type, station_names

IST_OFFSET = timedelta(hours=5, minutes=30)
MAX_DAYS = 92
# Same rules as billing: a PC that went offline stops counting 5 minutes after it was last seen, and a
# session "ended" more than 3 hours late at the desk was forgotten, not played.
OFFLINE_GRACE = timedelta(minutes=5)
FORGOTTEN_AFTER = timedelta(hours=3)
# Slots of one sitting follow on from each other.
SAME_SITTING = timedelta(minutes=10)


def parse_range(first, last, today):
    """(start, end) dates from the query, or ValueError with words for the owner."""
    try:
        start, end = date.fromisoformat(str(first)), date.fromisoformat(str(last))
    except ValueError:
        raise ValueError('Choose a start date and an end date')
    if start > end:
        raise ValueError('The start date must be before the end date')
    if start > today:
        raise ValueError('Choose dates up to today')
    end = min(end, today)
    if (end - start).days >= MAX_DAYS:
        raise ValueError(f'Choose {MAX_DAYS} days or less')
    return start, end


# --------------------------------------------------------------------------- loading

def _rows(sql, **params):
    return [dict(r) for r in db.session.execute(text(sql), params).mappings()]


def _exists(table):
    return bool(db.session.execute(text('SELECT to_regclass(:t)'), {'t': table}).scalar())


_BOOKINGS = """
    SELECT d.book_id, d.console_id, d.user_id, d.date, d.start_time, d.end_time, d.book_status,
           COALESCE(NULLIF(d.username, ''), u.name) AS gamer, b.status AS booking_status, b.squad_details
    FROM {} d LEFT JOIN bookings b ON b.id = d.book_id LEFT JOIN users u ON u.id = d.user_id"""
_RUNS = """
    SELECT r.id, r.console_id, r.user_id, u.name AS gamer, r.source_kind, r.source_id, r.booking_ids,
           r.started_at, r.reserved_until, r.last_seen_at, r.ended_at,
           (SELECT MAX(s.ends_at) FROM kiosk_extension_segments s WHERE s.runtime_id = r.id AND s.is_overrun) AS metered_until
    FROM kiosk_runtime_sessions r LEFT JOIN users u ON u.id = r.user_id
    WHERE r.vendor_id = :v"""
_QR = """
    SELECT p.id, p.console_id, p.user_id, u.name AS gamer, p.started_at, p.ends_at, p.ended_at
    FROM cafe_play_sessions p LEFT JOIN users u ON u.id = p.user_id
    WHERE p.vendor_id = :v AND p.kind <> 'existing_booking' AND p.state NOT IN ('reserved', 'failed')"""


def load(vendor_id, start, end, now):
    from app.services.owner_analytics import _discarded_bookings
    vendor_id = int(vendor_id)
    # One day earlier too: that night's play may run past midnight into the first day.
    first = start - timedelta(days=1)
    utc = {'f': datetime.combine(first, time.min) - IST_OFFSET,
           't': datetime.combine(end + timedelta(days=1), time.min) - IST_OFFSET}
    bookings, runs, qr = [], [], []
    dash = f'vendor_{vendor_id}_dashboard'
    if _exists(dash):
        bookings = _rows(_BOOKINGS.format(dash) + """
            WHERE d.date BETWEEN :f AND :t AND NOT (COALESCE(d.book_id, 0) = ANY(CAST(:gone AS int[])))
            """, f=first, t=end, gone=_discarded_bookings(vendor_id))
    if _exists('kiosk_runtime_sessions'):
        runs = _rows(_RUNS + ' AND r.started_at >= :f AND r.started_at < :t', v=vendor_id, **utc)
    if _exists('cafe_play_sessions'):
        qr = _rows(_QR + ' AND p.started_at >= :f AND p.started_at < :t', v=vendor_id, **utc)
    consoles = _rows('SELECT id, console_number, console_type, model_number FROM consoles WHERE vendor_id = :v', v=vendor_id)
    return {'start': start, 'end': end, 'now': now, 'consoles': consoles, 'bookings': bookings, 'runs': runs, 'qr': qr,
            'bills': _bills(vendor_id, bookings, runs)}


def _bills(vendor_id, bookings, runs):
    """{booking_id: {gaming, food, unpaid}} in rupees. Unpaid is what the desk still has to collect, as on the Money tab."""
    bills = defaultdict(lambda: {'gaming': 0.0, 'food': 0.0, 'unpaid': 0.0})
    ids = [b['book_id'] for b in bookings if b['book_id']]
    if ids:
        for r in _rows("""
                SELECT booking_id, SUM(amount - COALESCE(meals_amount, 0)) AS gaming, SUM(COALESCE(meals_amount, 0)) AS food,
                       SUM(amount) FILTER (WHERE amount > 0 AND lower(COALESCE(settlement_status, '')) IN ('pending', 'unpaid', 'due')
                         AND lower(COALESCE(payment_use_case, '')) NOT IN ('monthly_credit', 'payment_gateway', 'hash_wallet', 'hash_global_pass')
                         AND lower(COALESCE(mode_of_payment, '')) NOT IN ('payment_gateway', 'gateway', 'online', 'hash_wallet')) AS unpaid
                FROM transactions WHERE vendor_id = :v AND booking_id = ANY(:ids) GROUP BY booking_id
                """, v=vendor_id, ids=ids):
            bills[r['booking_id']] = {k: float(r[k] or 0) for k in ('gaming', 'food', 'unpaid')}
    # PC extra time paid at the desk is not a booking transaction; time moved to the booking's bill already is.
    first = {r['id']: next(iter(_run_bookings(r)), None) for r in runs}
    if runs and _exists('kiosk_session_receipts'):
        for r in _rows("""
                SELECT runtime_id, SUM(amount) AS paise FROM kiosk_session_receipts
                WHERE runtime_id = ANY(:ids) AND method NOT IN ('waiver', 'booking_bill') GROUP BY runtime_id
                """, ids=list(first)):
            if first[r['runtime_id']]:
                bills[first[r['runtime_id']]]['gaming'] += float(r['paise'] or 0) / 100
    return dict(bills)


# --------------------------------------------------------------------------- compute

def _json(value, kind):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    return value if isinstance(value, kind) else kind()


def _ids(values):
    return [int(v) for v in values if str(v).isdigit() and int(v) > 0] if isinstance(values, list) else []


def _moment(value):
    """An ISO stamp as naive IST, or None."""
    try:
        stamp = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is None else (stamp - stamp.utcoffset() + IST_OFFSET).replace(tzinfo=None)


def _local(value):
    return value + IST_OFFSET if value else None


def _by_station(console_id, start, end, moves):
    """[(console_id, start, end)]: a gamer moved to another station played on both."""
    pieces = []
    for move in sorted((m for m in moves if m['at']), key=lambda m: m['at'], reverse=True):
        if move['to'] == console_id and move['from'] and start < move['at'] < end:
            pieces.append((console_id, move['at'], end))
            console_id, end = move['from'], move['at']
    return pieces + [(console_id, start, end)]


def _run_bookings(run):
    if run['source_kind'] != 'booking':
        return []
    own = [int(run['source_id'])] if str(run['source_id']).isdigit() else []
    return list(dict.fromkeys(own + _ids(_json(run.get('booking_ids'), list))))


def _played(raw):
    """Every stretch of play as (console_id or None, start, end, user_id, gamer, booking ids)."""
    now, out = raw['now'], []
    details = {b['book_id']: _json(b.get('squad_details'), dict) for b in raw['bookings']}
    known = {b['book_id']: b for b in raw['bookings']}
    moves = {bid: [{'from': m.get('from'), 'to': m.get('to'), 'at': _moment(m.get('at'))}
                   for m in d.get('station_moves') or [] if isinstance(m, dict) and m.get('while_playing')]
             for bid, d in details.items()}

    def add(console_id, start, end, row, path=(), bids=()):
        end = min(end, now)
        if end > start:
            for cid, a, b in _by_station(console_id, start, end, path):
                out.append((cid, a, b, row.get('user_id'), row.get('gamer'), list(bids)))

    timed, timed_qr = set(), set()   # what a PC run already covers
    for run in raw['runs']:
        bids = _run_bookings(run)
        timed.update((bid, run['console_id']) for bid in bids)
        if run['source_kind'] != 'booking':
            timed_qr.add(str(run['source_id']))
        elif not any(b in known and not _skip(known[b]) for b in bids):
            continue   # discarded by the owner, cancelled, or never a booking of these days
        # Billing trusts the PC clock the same way: past the paid time only while the PC was reporting,
        # or for as long as staff confirmed and charged.
        seen = run.get('last_seen_at')
        latest = max(filter(None, (run['reserved_until'], seen and seen + OFFLINE_GRACE, run.get('metered_until'))))
        end = min(run['ended_at'] or latest, latest)
        add(run['console_id'], _local(run['started_at']), _local(end), run, next((moves[b] for b in bids if moves.get(b)), ()), bids)

    for p in raw['qr']:
        if str(p['id']) in timed_qr or not p['ends_at']:
            continue
        end = p['ended_at'] or raw['now'] - IST_OFFSET
        add(p['console_id'], _local(p['started_at']), _local(p['ends_at'] if end > p['ends_at'] + FORGOTTEN_AFTER else end), p)

    # Bookings no PC timed: put the slots of one sitting together first, then find when it ended.
    sittings = {}
    for b in sorted((b for b in raw['bookings'] if not _skip(b) and b['date'] and b['start_time'] and b['end_time']),
                    key=lambda b: (b['date'], b['start_time'], b['book_id'] or 0)):
        d = details[b['book_id']]
        start, end = datetime.combine(b['date'], b['start_time']), datetime.combine(b['date'], b['end_time'])
        end += timedelta(days=1) if end <= start else timedelta()
        # A squad plays on several stations at once; ending one takes it off the assigned list.
        stations = set(_ids(d.get('assigned_console_ids')) + _ids(d.get('released_console_ids')) + _ids([b['console_id']]))
        early = d.get('early_release') if isinstance(d.get('early_release'), dict) else {}
        ended = _moment(early.get('ended_at')) or _moment(d.get('released_at'))
        for cid in stations or {None}:
            if (b['book_id'], cid) in timed:
                continue
            chain = sittings.setdefault((cid, b['user_id'], b['gamer']), [])
            last = chain[-1] if chain else None
            if last and timedelta(0) <= start - last['end'] <= SAME_SITTING:
                last['bids'].append(b['book_id'])
                last.update(end=end, ended=ended or last['ended'], live=b['book_status'] == 'current', moves=last['moves'] + moves[b['book_id']])
            else:
                chain.append({'start': start, 'end': end, 'ended': ended, 'live': b['book_status'] == 'current',
                              'moves': list(moves[b['book_id']]), 'row': b, 'bids': [b['book_id']]})
    for (cid, _user, _gamer), chain in sittings.items():
        for s in chain:
            end = s['ended'] or (now if s['live'] else s['end'])
            add(cid, s['start'], s['end'] if end > s['end'] + FORGOTTEN_AFTER else end, s['row'], s['moves'], s['bids'])
    return out


def _skip(booking):
    return (str(booking.get('book_status') or '').lower() in ('upcoming', 'discarded', 'cancelled', 'canceled')
            or is_dead(booking.get('booking_status')))


def _union(spans):
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def compute(raw):
    start, end = raw['start'], raw['end']
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    opens, closes = datetime.combine(start, time.min), datetime.combine(end + timedelta(days=1), time.min)
    names = {c['id']: c for c in raw['consoles']}
    labels = station_names(raw['consoles'])

    spans, log = defaultdict(list), []
    for cid, a, b, user, gamer, bids in _played(raw):
        # Play that began the night before counts from midnight.
        a, b = max(a, opens), min(b, closes)
        if b > a:
            cid = None if cid is None else cid if cid in names else 0
            spans[cid].append((a, b))
            log.append({'console_id': cid, 'start': a, 'end': b, 'user_id': user, 'gamer': gamer, 'bookings': bids})

    # Chained bookings and PC runs of one gamer that follow on are one session.
    sessions, latest = [], {}
    for item in sorted(log, key=lambda s: s['start']):
        key = (item['console_id'], item['user_id'], item['gamer'])
        last = latest.get(key)
        if last and item['start'] - last['end'] <= SAME_SITTING:
            last['end'] = max(last['end'], item['end'])
            last['bookings'] = list(dict.fromkeys(last['bookings'] + item['bookings']))
        else:
            latest[key] = dict(item)
            sessions.append(latest[key])

    # A group's bill is shared over its stations by time played, so any set of sessions adds up.
    parts = defaultdict(list)
    for s in sessions:
        s['seconds'], s['bill'], s['group'] = (s['end'] - s['start']).total_seconds(), None, False
        for bid in s['bookings']:
            parts[bid].append(s)
    for bid, bill in (raw.get('bills') or {}).items():
        whole = sum(s['seconds'] for s in parts[bid])
        for s in parts[bid]:
            s['bill'] = s['bill'] or {'gaming': 0.0, 'food': 0.0, 'unpaid': 0.0}
            for key, amount in bill.items():
                s['bill'][key] += amount * s['seconds'] / whole
    for on in parts.values():
        for s in on:
            s['group'] = s['group'] or len({x['console_id'] for x in on}) > 1

    def label(cid):
        if cid in labels:
            return labels[cid]
        return 'Station not recorded' if cid is None else 'Removed stations'

    consoles = []
    for cid in list(labels) + [c for c in (0, None) if c in spans]:
        # Two gamers sharing one station still fill one station. Without a known station, add them up.
        seconds = dict.fromkeys(days, 0.0)
        for a, b in (_union(spans[cid]) if cid else spans[cid]):
            while a < b:
                midnight = datetime.combine(a.date() + timedelta(days=1), time.min)
                seconds[a.date()] += (min(b, midnight) - a).total_seconds()
                a = midnight
        by_day = [round(seconds[d] / 60) for d in days]
        consoles.append({'id': cid, 'name': label(cid), 'type': nice_type(names[cid].get('console_type')) if cid in names else None,
                         'minutes': sum(by_day), 'sessions': sum(1 for s in sessions if s['console_id'] == cid), 'days': by_day})

    return {
        'from': start.isoformat(), 'to': end.isoformat(),
        'total_minutes': sum(c['minutes'] for c in consoles), 'total_sessions': len(sessions),
        'days': [{'date': d.isoformat(), 'minutes': sum(c['days'][i] for c in consoles),
                  'sessions': sum(1 for s in sessions if s['start'].date() == d)} for i, d in enumerate(days)],
        'consoles': consoles,
        # Who played, so every total above can be opened. `bill` is null when no booking bill exists (scan and play).
        'sessions': [{'console_id': s['console_id'], 'user_id': s['user_id'], 'bookings': s['bookings'], 'group': s['group'],
                      'bill': s['bill'] and {k: round(v, 2) for k, v in s['bill'].items()},
                      'console': label(s['console_id']), 'gamer': s['gamer'] or 'Gamer', 'start': s['start'].isoformat(timespec='minutes'),
                      'end': s['end'].isoformat(timespec='minutes'), 'minutes': round(s['seconds'] / 60)}
                     for s in sessions],
    }


def report(vendor_id, first, last):
    now = (datetime.utcnow() + IST_OFFSET).replace(microsecond=0)
    start, end = parse_range(first, last, now.date())
    return {**compute(load(vendor_id, start, end, now)), 'generated_at': now.isoformat()}


# --------------------------------------------------------------------------- time in and time out of a bill

def load_times(vendor_id, booking_ids, session_ids, now):
    """Only the rows behind these bookings and scan-and-play sessions, for `times`."""
    vendor_id = int(vendor_id)
    bookings, runs, qr = [], [], []
    dash = f'vendor_{vendor_id}_dashboard'
    if booking_ids and _exists(dash):
        bookings = _rows(_BOOKINGS.format(dash) + ' WHERE d.book_id = ANY(:ids)', ids=list(booking_ids))
    has_runs = _exists('kiosk_runtime_sessions')
    days = [b['date'] for b in bookings if b['date']]
    if days and has_runs:
        runs = _rows(_RUNS + " AND r.source_kind = 'booking' AND r.started_at >= :f AND r.started_at < :t", v=vendor_id,
                     f=datetime.combine(min(days) - timedelta(days=1), time.min), t=datetime.combine(max(days) + timedelta(days=2), time.min))
    if session_ids:
        ids = list(session_ids)
        if has_runs:
            runs += _rows(_RUNS + " AND r.source_kind <> 'booking' AND r.source_id = ANY(:ids)", v=vendor_id, ids=ids)
        if _exists('cafe_play_sessions'):
            qr = _rows(_QR + ' AND p.id = ANY(:ids)', v=vendor_id, ids=ids)
    return {'now': now, 'bookings': bookings, 'runs': runs, 'qr': qr}


def _spans(raw):
    """{booking id or scan-and-play session id: [(console_id or None, start, end)]}"""
    spans = defaultdict(list)
    booked = [r for r in raw['runs'] if r['source_kind'] == 'booking']
    for cid, start, end, _user, _gamer, bids in _played({**raw, 'runs': booked, 'qr': []}):
        for bid in bids:
            spans[bid].append((cid, start, end))
    for key in {str(r['source_id']) for r in raw['runs'] if r['source_kind'] != 'booking'} | {str(p['id']) for p in raw['qr']}:
        own = {'now': raw['now'], 'bookings': [], 'runs': [r for r in raw['runs'] if r['source_kind'] != 'booking' and str(r['source_id']) == key],
               'qr': [p for p in raw['qr'] if str(p['id']) == key]}
        spans[key] = [(cid, start, end) for cid, start, end, *_ in _played(own)]
    return {key: played for key, played in spans.items() if played}


def times(raw):
    """{booking id or scan-and-play session id: (time in, time out)}; time out is None while still playing."""
    out = {}
    for key, played in _spans(raw).items():
        # A group is in from its first player to its last one out.
        end = max(b for _, _, b in played)
        out[key] = (min(a for _, a, _ in played), None if end >= raw['now'] else end)
    return out


# A game opened and closed again at once was not played.
GAME_COUNTS_AFTER = timedelta(minutes=1)


def load_stations(vendor_id, raw):
    """The cafe's station names, and the games its PCs reported while these bookings played, for `stations`."""
    consoles = _rows('SELECT id, console_number, console_type, model_number FROM consoles WHERE vendor_id = :v', v=int(vendor_id))
    spans = [span for played in _spans(raw).values() for span in played if span[0]]
    games = []
    if spans and _exists('kiosk_game_plays'):
        games = _rows("""
            SELECT console_id, game_name, started_at, last_seen_at FROM kiosk_game_plays
            WHERE vendor_id = :v AND console_id = ANY(:c) AND started_at < :t AND last_seen_at > :f ORDER BY started_at
            """, v=int(vendor_id), c=sorted({cid for cid, _, _ in spans}),
            f=min(a for _, a, _ in spans) - IST_OFFSET, t=max(b for _, _, b in spans) - IST_OFFSET)
    return {'consoles': consoles, 'games': games}


def stations(raw, extra):
    """{booking id or scan-and-play session id: [{id, name, games, picked_game}]}: where they played, and what.

    `games` is what the PC reported, longest first. Consoles and older kiosk apps report nothing; then
    `picked_game` is the game staff chose for its price, if they chose one."""
    names = station_names(extra['consoles'])
    picked = {b['book_id']: str(_json(_json(b.get('squad_details'), dict).get('desk_pricing'), dict).get('selected_game') or '').strip()
              for b in raw['bookings']}
    reported = defaultdict(list)
    for g in extra['games']:
        reported[g['console_id']].append((g['game_name'], _local(g['started_at']), _local(g['last_seen_at'])))
    out = {}
    for key, played in _spans(raw).items():
        found = {}
        for cid, start, end in sorted(played, key=lambda span: span[1]):
            if cid is None:
                continue
            games = found.setdefault(cid, defaultdict(timedelta))
            for name, a, b in reported[cid]:
                games[name] += max(min(b, end) - max(a, start), timedelta())
        if found:
            out[key] = [{'id': cid, 'name': names.get(cid, 'Removed station'),
                         'games': [n for n, spent in sorted(games.items(), key=lambda g: -g[1]) if spent >= GAME_COUNTS_AFTER],
                         'picked_game': picked.get(key) or None} for cid, games in found.items()]
    return out


def visits(raw):
    """{booking id: first booking id of the same visit} for every booking that was played.

    Extending a session, or buying the next slot while playing, makes a second booking; the gamer still
    came once. Bookings of one gamer's sitting belong together, and so does one that says it extends another."""
    first = {}

    def root(bid):
        while first[bid] != bid:
            bid = first[bid]
        return bid

    def join(bids):
        for bid in bids:
            first.setdefault(bid, bid)
        roots = sorted({root(bid) for bid in bids})
        for other in roots[1:]:
            first[other] = roots[0]

    for _cid, _start, _end, user, _gamer, bids in _played(raw):
        # Without an account two customers in a row on one station look the same, so they stay apart.
        for group in ([bids] if user else [[b] for b in bids]):
            join(group)
    for b in raw['bookings']:
        details = _json(b.get('squad_details'), dict)
        for link in _ids([details.get('extends_booking_id'), details.get('joined_session_of')]):
            if link in first and b['book_id'] in first:
                join([link, b['book_id']])
    return {bid: root(bid) for bid in first}
