"""A bill the owner discarded leaves play time and food out of analytics (CAFE_TEST_DATABASE_URL, disposable schema)."""
import json
import os
import uuid
from datetime import date, datetime, time, timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from test_owner_analytics import oa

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
                    'CREATE TABLE desk_meal_sales(vendor_id int, items jsonb, created_at timestamptz)',
                    '''CREATE TABLE meal_returns(vendor_id int, item_name text, quantity int, bill_reduced int, refunded int, created_at timestamptz)''',
                    'CREATE TABLE cafe_passes(id int, vendor_id int, name text, is_active bool)',
                    'CREATE TABLE user_passes(user_id int, cafe_pass_id int, valid_to date, is_active bool)',
                    '''CREATE TABLE cafe_wallet_ledger(vendor_id int, user_id int, kind text, amount bigint, created_at timestamp,
                       actor_id text, actor_name text)''',
                    'CREATE TABLE bookings(id int, game_id int, status text)',
                    'CREATE TABLE consoles(id int, vendor_id int, console_number int, console_type text, model_number text)',
                    'CREATE TABLE available_games(id int, vendor_id int, game_name text, single_slot_price float)',
                    '''CREATE TABLE vendor_1_dashboard(book_id int, console_id int, game_id int, user_id int, date date, start_time time,
                       end_time time, book_status text)''',
                    'CREATE TABLE booking_extra_services(booking_id int, menu_item_id int, quantity int, total_price float)',
                    'CREATE TABLE extra_service_menus(id int, name text)',
                    'CREATE TABLE vendors(id int, timing_id int)', 'CREATE TABLE timing(id int, opening_time time, closing_time time)',
                    'CREATE TABLE users(id int, name text)', 'CREATE TABLE contact_info(parent_id int, parent_type text, phone text)',
                    'CREATE TABLE cafe_activity_audit(vendor_id int, action text, details json, id serial)',
                    "INSERT INTO extra_service_menus VALUES(1,'Coke')"):
            s.execute(text(sql))
        for b in (1, 2):
            s.execute(text("INSERT INTO bookings VALUES(:b,10,'completed')"), {'b': b})
            s.execute(text("INSERT INTO vendor_1_dashboard VALUES(:b,100,10,5,:d,:a,:e,'completed')"), {'b': b, 'd': TODAY, 'a': time(10 + b), 'e': time(11 + b)})
            s.execute(text('INSERT INTO booking_extra_services VALUES(:b,1,2,80)'), {'b': b})
        s.commit()
        monkeypatch.setattr(oa, 'db', type('Db', (), {'session': s}))
        yield s
        s.rollback(); s.execute(text(f'DROP SCHEMA {schema} CASCADE')); s.commit()
    engine.dispose()


def test_discarded_booking_is_left_out(session):
    raw = oa.load(1, 30, TODAY)
    assert len(raw['sessions']) == 2 and raw['food'][0]['qty'] == 4
    session.execute(text("INSERT INTO cafe_activity_audit VALUES(1,'payment.discarded','{\"booking_id\": 1}'),(1,'payment.discarded','{\"booking_id\": null}'),"
                         "(1,'payment.edited','{\"booking_id\": 2}'),(2,'payment.discarded','{\"booking_id\": 2}')"))
    raw = oa.load(1, 30, TODAY)
    assert [r['book_id'] for r in raw['sessions']] == [2] and raw['food'][0]['qty'] == 2
    # Added back by the owner: counted again, until it is discarded once more.
    session.execute(text("INSERT INTO cafe_activity_audit VALUES(2,'payment.restored','{\"discard_id\": 1}')"))
    assert len(oa.load(1, 30, TODAY)['sessions']) == 1  # another cafe's record
    session.execute(text("INSERT INTO cafe_activity_audit VALUES(1,'payment.restored','{\"discard_id\": 1}')"))
    raw = oa.load(1, 30, TODAY)
    assert len(raw['sessions']) == 2 and raw['food'][0]['qty'] == 4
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
    assert raw['credit'] == raw['desk_food'] == raw['passes_ending'] == [] and raw['visit_log']
    assert oa.compute(raw)['kpis']['revenue'] == 100
