"""A bill the owner discarded leaves play time and food out of analytics (CAFE_TEST_DATABASE_URL, disposable schema)."""
import json
import os
import uuid
from datetime import date, datetime, time, timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from test_owner_analytics import oa
from app.services import sales_report as sr

TODAY = date(2026, 12, 12)


@pytest.fixture
def session(monkeypatch):
    uri = os.getenv('CAFE_TEST_DATABASE_URL')
    if not uri:
        pytest.skip('CAFE_TEST_DATABASE_URL is required')
    schema = 'analytics_' + uuid.uuid4().hex
    engine = create_engine(uri, connect_args={'options': f'-csearch_path={schema}'})
    with Session(engine) as s:
        for sql in (f'CREATE SCHEMA {schema}',
                    '''CREATE TABLE transactions(id int, vendor_id int, user_id int, booking_id int, booking_date date, booking_time time,
                       amount float, meals_amount float, source_channel text, mode_of_payment text, booking_type text, booked_date date,
                       original_amount float, discounted_amount float, user_name text, initiated_by_staff_name text, settlement_status text,
                       payment_use_case text)''',
                    '''CREATE TABLE monthly_credit_accounts(vendor_id int, user_id int, customer_name text, whatsapp_number text, phone_number text,
                       outstanding_amount float, is_active bool)''',
                    '''CREATE TABLE desk_meal_sales(vendor_id int, items jsonb, created_at timestamptz, id serial, user_id int, customer_name text, staff_name text)''',
                    '''CREATE TABLE meal_returns(vendor_id int, item_name text, quantity int, bill_reduced int, refunded int, created_at timestamptz,
                       booking_id int, meal_sale_id int, staff_name text)''',
                    'CREATE TABLE cafe_passes(id int, vendor_id int, name text, is_active bool)',
                    'CREATE TABLE user_passes(user_id int, cafe_pass_id int, valid_to date, is_active bool)',
                    '''CREATE TABLE cafe_wallet_ledger(vendor_id int, user_id int, kind text, amount bigint, created_at timestamp,
                       actor_id text, actor_name text, method text, idempotency_key text, id serial, reversal_of int)''',
                    'CREATE TABLE bookings(id int, game_id int, status text)',
                    'CREATE TABLE consoles(id int, vendor_id int, console_number int, console_type text, model_number text)',
                    'CREATE TABLE available_games(id int, vendor_id int, game_name text, single_slot_price float)',
                    '''CREATE TABLE vendor_1_dashboard(book_id int, console_id int, game_id int, user_id int, date date, start_time time,
                       end_time time, book_status text, username text)''',
                    'CREATE TABLE booking_extra_services(booking_id int, menu_item_id int, quantity int, total_price float)',
                    '''CREATE TABLE extra_service_menus(id int, name text, category_id int, price float, stock_quantity int, stock_unit text,
                       low_stock_threshold int, is_active bool)''',
                    'CREATE TABLE extra_service_categories(id int, vendor_id int, name text, is_active bool)',
                    'CREATE TABLE cafe_food_orders(id text, vendor_id int, user_id int, items json)',
                    'CREATE TABLE vendors(id int, timing_id int)', 'CREATE TABLE timing(id int, opening_time time, closing_time time)',
                    'CREATE TABLE users(id int, name text)', 'CREATE TABLE contact_info(parent_id int, parent_type text, phone text)',
                    'CREATE TABLE cafe_activity_audit(vendor_id int, action text, details json, id serial)',
                    "INSERT INTO extra_service_categories VALUES(1,1,'Drinks',true)",
                    "INSERT INTO extra_service_menus VALUES(1,'Coke',1,40,12,'cans',5,true)"):
            s.execute(text(sql))
        for b in (1, 2):
            s.execute(text("INSERT INTO bookings VALUES(:b,10,'completed')"), {'b': b})
            s.execute(text("INSERT INTO vendor_1_dashboard VALUES(:b,100,10,5,:d,:a,:e,'completed')"), {'b': b, 'd': TODAY, 'a': time(10 + b), 'e': time(11 + b)})
            s.execute(text('INSERT INTO booking_extra_services VALUES(:b,1,2,80)'), {'b': b})
        s.commit()
        monkeypatch.setattr(oa, 'db', type('Db', (), {'session': s}))
        monkeypatch.setattr(sr, 'oa', oa)
        yield s
        s.rollback(); s.execute(text(f'DROP SCHEMA {schema} CASCADE')); s.commit()
    engine.dispose()


def test_discarded_booking_is_left_out(session):
    raw = oa.load(1, 30, TODAY)
    assert len(raw['sessions']) == 2 and sum(f['qty'] for f in raw['food']) == 4
    session.execute(text("INSERT INTO cafe_activity_audit VALUES(1,'payment.discarded','{\"booking_id\": 1}'),(1,'payment.discarded','{\"booking_id\": null}'),"
                         "(1,'payment.edited','{\"booking_id\": 2}'),(2,'payment.discarded','{\"booking_id\": 2}')"))
    raw = oa.load(1, 30, TODAY)
    assert [r['book_id'] for r in raw['sessions']] == [2] and sum(f['qty'] for f in raw['food']) == 2
    # Added back by the owner: counted again, until it is discarded once more.
    session.execute(text("INSERT INTO cafe_activity_audit VALUES(2,'payment.restored','{\"discard_id\": 1}')"))
    assert len(oa.load(1, 30, TODAY)['sessions']) == 1  # another cafe's record
    session.execute(text("INSERT INTO cafe_activity_audit VALUES(1,'payment.restored','{\"discard_id\": 1}')"))
    raw = oa.load(1, 30, TODAY)
    assert len(raw['sessions']) == 2 and sum(f['qty'] for f in raw['food']) == 4
    session.execute(text("INSERT INTO cafe_activity_audit VALUES(1,'payment.discarded','{\"booking_id\": 1}')"))
    assert len(oa.load(1, 30, TODAY)['sessions']) == 1


def _txn(session, id, status='completed', amount=100, day=TODAY - timedelta(days=2), at=time(10), use='cash', mode='cash', user=5, booking=None, source='dashboard'):
    session.execute(text("""INSERT INTO transactions(id, vendor_id, user_id, booking_id, booking_date, booking_time, amount, meals_amount,
        source_channel, mode_of_payment, booking_type, booked_date, original_amount, discounted_amount, user_name, settlement_status, payment_use_case)
        VALUES(:id, 1, :u, :b, :d, :t, :a, 0, :src, :m, 'booking', :d, :a, 0, 'Asha', :s, :use)"""),
        {'id': id, 'u': user, 'b': booking, 'd': day, 't': at, 'a': amount, 'm': mode, 's': status, 'use': use, 'src': source})


def test_reports_read_the_database(session):
    session.execute(text("INSERT INTO bookings VALUES(3,10,'no_show')"))
    _txn(session, 1, at=time(20))                                              # 1:30 AM the next day in India
    _txn(session, 2, status='pending', use='pay_at_cafe', mode='pay_at_cafe', amount=150)  # unpaid bill
    _txn(session, 3, status='pending', use='pay_at_cafe', mode='pay_at_cafe', day=TODAY)   # still playing today
    _txn(session, 4, status='pending', use='monthly_credit', mode='monthly_credit')        # counted as credit below
    _txn(session, 5, status='pending', use='payment_gateway', mode='online', source='app') # Hash collects this
    _txn(session, 6, status='pending', use='pay_at_cafe', mode='pay_at_cafe', booking=3)   # never came
    _txn(session, 7, at=time(20), source='excel_import')                       # imported rows are already local time
    session.execute(text("INSERT INTO monthly_credit_accounts VALUES(1,5,'Asha','','98',400,true),(1,6,'Old','','97',90,false),(2,5,'Other','','',70,true)"))
    session.execute(text('INSERT INTO desk_meal_sales VALUES(1,CAST(:i AS jsonb),:t)'),
                    {'i': json.dumps([{'name': 'Coke', 'quantity': 3, 'total_price': 120.0}]), 't': datetime(2026, 12, 11, 12)})
    session.execute(text("INSERT INTO meal_returns VALUES(1,'Coke',1,0,40,:t)"), {'t': datetime(2026, 12, 11, 13)})
    session.execute(text("INSERT INTO cafe_passes VALUES(1,1,'Monthly',true),(2,2,'Other cafe',true)"))
    session.execute(text("INSERT INTO user_passes VALUES(5,1,:soon,true),(5,1,:later,true),(5,2,:soon,true)"),
                    {'soon': TODAY + timedelta(days=3), 'later': TODAY + timedelta(days=20)})
    session.execute(text("INSERT INTO cafe_wallet_ledger VALUES(1,5,'food_collection',5000,:t,'s1','Meera')"), {'t': datetime(2026, 12, 11, 19)})
    raw = oa.load(1, 30, TODAY)
    two, one = TODAY - timedelta(days=2), TODAY - timedelta(days=1)
    assert raw['trend'][(one, 1)] == 100 and raw['trend'][(two, 20)] == 100
    assert raw['trend'][(TODAY, 0)] == 50                                      # 12:30 AM on the 12th in India
    assert {v['day'] for v in raw['visit_log']} == {two, one, TODAY}
    assert [(d['name'], d['amount'], d['since']) for d in raw['dues']] == [('Asha', 150, two)]
    assert [(c['name'], c['phone'], c['amount']) for c in raw['credit']] == [('Asha', '98', 400)]
    assert [(p['pass_name'], p['valid_to']) for p in raw['passes_ending']] == [('Monthly', TODAY + timedelta(days=3))]
    result = oa.to_json_safe(oa.compute(raw))
    coke = next(i for i in result['fnb']['top_items'] if i['name'] == 'Coke')
    assert coke['qty'] == 4 + 3 - 1 and coke['revenue'] == 160 + 120 - 40
    assert result['money']['to_collect']['total'] == 550
    json.dumps(result)


def test_missing_optional_tables_do_not_break_the_page(session):
    for table in ('monthly_credit_accounts', 'desk_meal_sales', 'meal_returns', 'user_passes'):
        session.execute(text(f'DROP TABLE {table}'))
    _txn(session, 1)
    raw = oa.load(1, 30, TODAY)
    assert raw['credit'] == raw['passes_ending'] == [] and len(raw['food']) == 2 and raw['visit_log']
    assert oa.compute(raw)['kpis']['revenue'] == 100


def test_sales_report_adds_up_to_the_page(session):
    """Every total on the page can be opened: the lines behind it add up to it."""
    at = datetime(2026, 12, 11, 12)   # 5:30 PM in India
    session.execute(text("INSERT INTO bookings VALUES(3,10,'no_show'),(4,10,'cancelled')"))
    session.execute(text("INSERT INTO available_games VALUES(10,1,'pc',100)"))
    session.execute(text("INSERT INTO users VALUES(5,'Asha')"))
    session.execute(text("INSERT INTO vendor_1_dashboard VALUES(1,101,10,5,:d,'12:00','13:00','completed','Asha'),(4,100,10,5,:d,'12:00','13:00','cancelled','Asha')"), {'d': TODAY})
    session.execute(text('INSERT INTO booking_extra_services VALUES(4,1,9,900)'))       # cancelled: never served
    _txn(session, 1, at=time(20), booking=1, amount=200)                               # 1:30 AM the next day in India
    _txn(session, 2, status='pending', use='pay_at_cafe', mode='pay_at_cafe', amount=150)
    _txn(session, 3, status='pending', use='pay_at_cafe', mode='pay_at_cafe', booking=3, amount=90)
    _txn(session, 4, amount=-50)
    session.execute(text('UPDATE transactions SET meals_amount = 80 WHERE id = 1'))
    session.execute(text("INSERT INTO desk_meal_sales VALUES(1,CAST(:i AS jsonb),:t,7,NULL,'Walk-in Ravi','Meera')"),
                    {'i': json.dumps([{'name': 'coke', 'quantity': 3, 'total_price': 120.0}, {'name': 'Maggi', 'quantity': 1, 'total_price': 60}]), 't': at})
    session.execute(text("INSERT INTO meal_returns VALUES(1,'Coke',1,40,0,:t,2,NULL,'Meera'),(1,'Maggi',1,0,60,:t,NULL,7,'Meera')"), {'t': at})
    session.execute(text("INSERT INTO cafe_food_orders VALUES('o1',1,5,CAST(:i AS json)),('o2',1,5,CAST(:i AS json))"),
                    {'i': json.dumps([{'name': 'Chips', 'quantity': 2, 'unit_amount': 2500}])})
    session.execute(text("""INSERT INTO cafe_wallet_ledger VALUES(1,5,'food_collection',5000,:t,'s1','Meera','cash','food:o1'),
        (1,5,'session_collection',7000,:t,'gamer-5','Asha','cafe_upi','x')"""), {'t': at})

    start = TODAY - timedelta(days=29)
    r = sr.compute(sr.load(1, start, TODAY))
    page = oa.to_json_safe(oa.compute(oa.load(1, 30, TODAY)))
    json.dumps(r)
    add = lambda rows, key: round(sum(x[key] for x in rows))
    assert add(r['sales'], 'amount') == r['total'] == page['kpis']['revenue'] == 200 + 150 + 90 - 50 + 50 + 70
    assert add(r['sales'], 'food') == page['kpis']['fnb_revenue'] == 130
    for p in page['payment_mix']:
        assert add([s for s in r['sales'] if s['method'] == p['method']], 'amount') == p['amount']
    assert {p['method']: p['amount'] for p in page['payment_mix']} == {'unpaid': 240, 'cash': 200, 'cafe_upi': 70}
    for t in page['console_types']:
        assert add([s for s in r['sales'] if s['type'] == t['name']], 'gaming') == t['revenue']
    assert sum(t['revenue'] for t in page['console_types']) == page['kpis']['gaming_revenue']
    for d in page['series']:
        assert add([s for s in r['sales'] if s['date'] == d['date']], 'amount') == d['revenue']
    for s in page['money']['staff']:
        assert add([x for x in r['sales'] if x['staff'] == s['name']], 'amount') == s['sales']
    assert add([s for s in r['sales'] if s['lost'] == 'no_show'], 'lost_value') == page['money']['lost']['no_show']['value'] == 90
    assert (r['visits'], r['visits_with_food']) == (page['kpis']['visits'], page['fnb']['visits_with_food'])
    _txn(session, 5, day=TODAY - timedelta(days=60), user=8)                           # an old gamer who comes again
    _txn(session, 6, user=8)
    r2, page2 = sr.compute(sr.load(1, start, TODAY)), oa.compute(oa.load(1, 30, TODAY))
    who = lambda new: {s['user_id'] for s in r2['sales'] if s['came'] and s['first_time'] is new}
    assert (who(True), who(False)) == ({5}, {8}) and (page2['kpis']['new_gamers'], page2['kpis']['returning_gamers']) == (1, 1)
    for i in page['fnb']['top_items']:
        assert (add([x for x in r['items'] if x['name'] == i['name']], 'revenue'), sum(x['qty'] for x in r['items'] if x['name'] == i['name'])) == (i['revenue'], i['qty'])
    assert sum(i['qty'] for i in r['items'] if i['name'] == 'Coke') == 2 + 2 - 1     # booking 1 is on the board twice
    by = {(i['name'], i['source']): i for i in r['items']}
    assert by['coke', 'desk']['category'] == 'Drinks' and by['coke', 'desk']['gamer'] == 'Walk-in Ravi' and by['coke', 'desk']['staff'] == 'Meera'
    assert by['Coke', 'return']['user_id'] == 5 and by['Maggi', 'return']['gamer'] == 'Walk-in Ravi'
    assert (by['Chips', 'order']['revenue'], by['Chips', 'order']['gamer'], by['Chips', 'order']['time']) == (50, 'Asha', '17:30')
    assert r['menu'] == [{'name': 'Coke', 'category': 'Drinks', 'price': 40, 'stock': 12, 'unit': 'cans', 'low': 5}]

    # A shorter report compares with the same number of days before it.
    day = sr.compute(sr.load(1, TODAY, TODAY))
    assert day['before']['Maggi'] == {'qty': 0, 'revenue': 0} and all(i['date'] == TODAY.isoformat() for i in day['items'])


def test_first_visit_uses_the_cafe_calendar(session):
    _txn(session, 1, day=TODAY - timedelta(days=30), at=time(20))   # 1:30 AM on the first day of the period in India
    page = oa.compute(oa.load(1, 30, TODAY))
    assert (page['kpis']['new_gamers'], page['kpis']['returning_gamers']) == (1, 0)


def test_corrected_extra_time_counts_once_under_the_new_method(session):
    add = lambda id, paise, method, undo=None: session.execute(text("""INSERT INTO cafe_wallet_ledger(id, vendor_id, user_id, kind, amount, created_at,
        actor_id, actor_name, method, idempotency_key, reversal_of) VALUES(:id, 1, 5, 'session_collection', :p, :t, 's1', 'Meera', :m, :k, :u)"""),
        {'id': id, 'p': paise, 't': datetime(2026, 12, 11, 12), 'm': method, 'k': f'k{id}', 'u': undo})
    add(1, 12500, 'cash'); add(2, -12500, 'cash', 1); add(3, 12500, 'cafe_upi')
    add(4, 3000, 'cash')
    raw = oa.load(1, 30, TODAY)
    assert sorted((r['amount'], r['method']) for r in raw['ledger']) == [(3000, 'cash'), (12500, 'cafe_upi')]
    assert sum(raw['trend'].values()) == 155
    sales = sr.load(1, TODAY - timedelta(days=29), TODAY)['ledger']
    assert sorted((r['amount'], r['method']) for r in sales) == [(3000, 'cash'), (12500, 'cafe_upi')]
