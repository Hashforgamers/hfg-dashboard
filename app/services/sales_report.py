"""Every sale, and every food or extra item sold, behind the totals in Analytics.

The same rows and rules as ``owner_analytics``, so opening a total lists lines that add up to it:
cafe-local (IST) days, discarded bills left out, refunds and returns as negative lines.
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, datetime, time, timedelta

from sqlalchemy import text

from app.services import owner_analytics as oa, owner_analytics_reports as reports
from app.services.owner_analytics import IST_OFFSET
from app.services.playtime_report import parse_range


def _rows(sql, **params):
    return [dict(r) for r in oa.db.session.execute(text(sql), params).mappings()]


def _items(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    return [i for i in value if isinstance(i, dict) and i.get('name')] if isinstance(value, list) else []


def item_lines(vendor_id: int, first: date, last: date) -> list[dict]:
    """One line per item on a bill, at the price charged for it before any discount on the whole bill."""
    vendor_id = int(vendor_id)
    dash, lines = f'vendor_{vendor_id}_dashboard', []
    has_dash = oa._exists(dash)
    period = {'v': vendor_id, 'f': first, 't': last}
    utc = {'v': vendor_id, 'f': datetime.combine(first, time.min) - IST_OFFSET,
           't': datetime.combine(last + timedelta(days=1), time.min) - IST_OFFSET}

    if has_dash:
        # A booking can sit on the board more than once; its food was sold once.
        for r in _rows(f"""
                SELECT m.name, c.name AS category, e.quantity AS qty, e.total_price AS revenue, e.booking_id,
                       d.date, d.start_time AS time, d.user_id, d.username AS gamer, d.console_id
                FROM booking_extra_services e
                JOIN extra_service_menus m ON m.id = e.menu_item_id
                LEFT JOIN extra_service_categories c ON c.id = m.category_id
                JOIN (SELECT DISTINCT ON (book_id) book_id, date, start_time, user_id, username, console_id
                      FROM {dash} WHERE date BETWEEN :f AND :t ORDER BY book_id, date, start_time) d ON d.book_id = e.booking_id
                LEFT JOIN bookings b ON b.id = e.booking_id
                WHERE NOT (d.book_id = ANY(CAST(:gone AS int[])))
                  AND NOT (lower(COALESCE(b.status, '')) = ANY(CAST(:dead AS text[])))
                """, f=first, t=last, gone=oa._discarded_bookings(vendor_id), dead=sorted(reports.DEAD_BOOKING_STATES)):
            lines.append({**r, 'source': 'session'})

    for s in oa._optional("""
            SELECT items, user_id, customer_name AS gamer, staff_name AS staff, created_at AT TIME ZONE 'Asia/Kolkata' AS at
            FROM desk_meal_sales WHERE vendor_id = :v AND CAST(created_at AT TIME ZONE 'Asia/Kolkata' AS date) BETWEEN :f AND :t
            """, period, 'desk_meal_sales'):
        for i in _items(s['items']):
            lines.append({'name': i['name'], 'qty': i.get('quantity'), 'revenue': i.get('total_price'), 'date': s['at'].date(),
                          'time': s['at'].time(), 'user_id': s['user_id'], 'gamer': s['gamer'], 'staff': s['staff'], 'source': 'desk'})

    # Orders gamers place themselves count once the cafe has taken the money.
    for o in oa._optional("""
            SELECT o.items, o.user_id, u.name AS gamer, l.actor_name AS staff, l.created_at
            FROM cafe_wallet_ledger l JOIN cafe_food_orders o ON l.idempotency_key = 'food:' || o.id
            LEFT JOIN users u ON u.id = o.user_id
            WHERE l.vendor_id = :v AND o.vendor_id = :v AND l.kind = 'food_collection' AND l.created_at >= :f AND l.created_at < :t
            """, utc, 'cafe_wallet_ledger', 'cafe_food_orders'):
        at = o['created_at'] + IST_OFFSET
        for i in _items(o['items']):
            qty = int(i.get('quantity') or 0)
            lines.append({'name': i['name'], 'qty': qty, 'revenue': qty * float(i.get('unit_amount') or 0) / 100, 'date': at.date(),
                          'time': at.time(), 'user_id': o['user_id'], 'gamer': o['gamer'], 'staff': o['staff'], 'source': 'order'})

    returns = oa._optional("""
            SELECT r.item_name AS name, -r.quantity AS qty, -(r.bill_reduced + r.refunded) AS revenue, r.booking_id, r.staff_name AS staff,
                   s.user_id, s.customer_name AS gamer, r.created_at AT TIME ZONE 'Asia/Kolkata' AS at
            FROM meal_returns r LEFT JOIN desk_meal_sales s ON s.id = r.meal_sale_id
            WHERE r.vendor_id = :v AND CAST(r.created_at AT TIME ZONE 'Asia/Kolkata' AS date) BETWEEN :f AND :t
            """, period, 'meal_returns', 'desk_meal_sales')
    who = {}
    booked = [r['booking_id'] for r in returns if r['booking_id']]
    if booked and has_dash:
        who = {r['book_id']: r for r in _rows(f'SELECT book_id, user_id, username FROM {dash} WHERE book_id = ANY(:ids)', ids=booked)}
    for r in returns:
        at, booking = r.pop('at'), who.get(r['booking_id'])
        if booking:
            r.update(user_id=booking['user_id'], gamer=booking['username'])
        lines.append({**r, 'date': at.date(), 'time': at.time(), 'source': 'return'})

    for line in lines:
        line['qty'], line['revenue'] = int(line['qty'] or 0), float(line['revenue'] or 0)
    return lines


def load(vendor_id, start, end):
    vendor_id, before = int(vendor_id), start - timedelta(days=(end - start).days + 1)
    sales = _rows("""
        SELECT t.id, t.user_id, t.user_name AS gamer, t.booking_id, t.booking_date, t.booking_time, t.amount, t.meals_amount,
               t.original_amount, t.discounted_amount, t.mode_of_payment, t.payment_use_case, t.settlement_status, t.booking_type,
               t.source_channel, t.initiated_by_staff_name AS staff, b.game_id, b.status AS booking_status
        FROM transactions t LEFT JOIN bookings b ON b.id = t.booking_id
        WHERE t.vendor_id = :v AND t.booking_date BETWEEN :f AND :t
        """, v=vendor_id, f=start - timedelta(days=1), t=end + timedelta(days=1))
    ledger = oa._optional("""
        SELECT l.id, l.kind, l.amount, l.created_at, l.user_id, u.name AS gamer, l.actor_id, l.actor_name, l.method
        FROM cafe_wallet_ledger l LEFT JOIN users u ON u.id = l.user_id
        WHERE l.vendor_id = :v AND l.kind IN ('session_collection', 'food_collection') AND l.amount <> 0
          AND NOT (l.kind = 'session_collection' AND (l.reversal_of IS NOT NULL
                   OR EXISTS (SELECT 1 FROM cafe_wallet_ledger undo WHERE undo.reversal_of = l.id)))
          AND l.created_at >= :f AND l.created_at < :t
        """, {'v': vendor_id, 'f': datetime.combine(start, time.min) - IST_OFFSET,
              't': datetime.combine(end + timedelta(days=1), time.min) - IST_OFFSET}, 'cafe_wallet_ledger')
    gamers = sorted({s['user_id'] for s in sales if s['user_id']})
    first_visits = {r['user_id']: r['day'] for r in _rows(f"""
        SELECT t.user_id, MIN(CAST({oa._LOCAL_STAMP} AS date)) AS day
        FROM transactions t LEFT JOIN bookings b ON b.id = t.booking_id
        WHERE t.vendor_id = :v AND t.user_id = ANY(:ids) AND NOT (lower(COALESCE(b.status, '')) = ANY(CAST(:dead AS text[])))
        GROUP BY t.user_id
        """, v=vendor_id, ids=gamers, dead=sorted(reports.DEAD_BOOKING_STATES))} if gamers else {}
    return {
        'start': start, 'end': end, 'first_visits': first_visits, 'sales': sales, 'ledger': ledger, 'items': item_lines(vendor_id, before, end),
        'games': {r['id']: r['game_name'] for r in _rows('SELECT id, game_name FROM available_games WHERE vendor_id = :v', v=vendor_id)},
        'consoles': _rows('SELECT id, console_number, console_type, model_number FROM consoles WHERE vendor_id = :v', v=vendor_id),
        'menu': oa._optional("""
            SELECT m.name, c.name AS category, m.price, m.stock_quantity AS stock, m.stock_unit AS unit, m.low_stock_threshold AS low
            FROM extra_service_menus m JOIN extra_service_categories c ON c.id = m.category_id
            WHERE c.vendor_id = :v AND m.is_active AND c.is_active ORDER BY c.name, m.name
            """, {'v': vendor_id}, 'extra_service_menus', 'extra_service_categories'),
    }


def _sale(t, games):
    at = oa._local_stamp(t)
    amount, dead = float(t['amount'] or 0), reports.is_dead(t['booking_status'])
    food = max(0.0, min(float(t['meals_amount'] or 0), amount)) if amount > 0 else 0.0
    off, game = max(0.0, float(t['discounted_amount'] or 0)), games.get(t['game_id']) or 'Other'
    lost = reports.lost_bucket(t['booking_status'], t['booking_type'])
    return {
        'id': f"t{t['id']}", 'date': at.date(), 'time': at.strftime('%H:%M'), 'user_id': t['user_id'], 'gamer': t['gamer'] or 'Gamer',
        'amount': amount, 'gaming': amount - food, 'food': food, 'discount': 0.0 if dead or amount < 0 else off,
        'method': reports.payment_key(t), 'staff': str(t['staff'] or '').strip() or None, 'channel': reports.source_label(t['source_channel']),
        'type': game, 'type_label': reports.nice_type(game), 'kind': str(t['booking_type'] or '').lower(), 'booking_id': t['booking_id'],
        'lost': lost, 'lost_value': max(amount, float(t['original_amount'] or 0) - off, 0.0) if lost else 0.0,
        'came': t['user_id'] is not None and not dead,
    }


def _collection(entry):
    at, amount = entry['created_at'] + IST_OFFSET, float(entry['amount'] or 0) / 100
    food = entry['kind'] == 'food_collection'
    return {
        'id': f"l{entry['id']}", 'date': at.date(), 'time': at.strftime('%H:%M'), 'user_id': entry['user_id'], 'gamer': entry['gamer'] or 'Gamer',
        'amount': amount, 'gaming': 0.0 if food else amount, 'food': amount if food else 0.0, 'discount': 0.0,
        'method': reports.ledger_method(entry), 'staff': reports.ledger_staff(entry), 'channel': None,
        'type': None if food else reports.SCAN_AND_PLAY, 'type_label': None if food else reports.SCAN_AND_PLAY,
        'kind': entry['kind'], 'booking_id': None, 'lost': None, 'lost_value': 0.0, 'came': False,
    }


def compute(raw):
    start, end = raw['start'], raw['end']
    sales = [_sale(t, raw['games']) for t in raw['sales'] if t['booking_date']] + [_collection(e) for e in raw['ledger']]
    sales = sorted((s for s in sales if start <= s['date'] <= end), key=lambda s: (s['date'], s['time'], s['id']), reverse=True)

    for s in sales:
        # Their first ever visit to this cafe falls in these dates.
        s['first_time'] = s['came'] and raw['first_visits'].get(s['user_id'], start) >= start

    categories = {str(m['name']).strip().lower(): m['category'] for m in raw['menu']}
    stations, items, before = reports.station_names(raw['consoles']), [], defaultdict(lambda: {'qty': 0, 'revenue': 0.0})
    for i in raw['items']:
        if i['date'] < start:
            before[i['name']]['qty'] += i['qty']
            before[i['name']]['revenue'] += i['revenue']
        elif i['date'] <= end:
            items.append({'name': i['name'], 'category': i.get('category') or categories.get(str(i['name']).strip().lower()) or 'Other',
                          'qty': i['qty'], 'revenue': i['revenue'], 'date': i['date'], 'time': i['time'].strftime('%H:%M') if i.get('time') else None,
                          'user_id': i.get('user_id'), 'gamer': i.get('gamer') or 'Gamer', 'station': stations.get(i.get('console_id')),
                          'staff': i.get('staff'), 'source': i['source'], 'booking_id': i.get('booking_id')})
    items.sort(key=lambda i: (i['date'], i['time'] or ''), reverse=True)

    visits = {(s['user_id'], s['date']) for s in sales if s['came']}
    ate = {(s['user_id'], s['date']) for s in sales if s['food'] > 0} & visits
    return oa.to_json_safe({
        'from': start, 'to': end, 'total': sum(s['amount'] for s in sales), 'food': sum(s['food'] for s in sales),
        'visits': len(visits), 'visits_with_food': len(ate),
        'sales': sales, 'items': items, 'before': before, 'menu': raw['menu'],
    })


def report(vendor_id, first, last):
    now = (datetime.utcnow() + IST_OFFSET).replace(microsecond=0)
    start, end = parse_range(first, last, now.date())
    return {**compute(load(vendor_id, start, end)), 'generated_at': now.isoformat()}
