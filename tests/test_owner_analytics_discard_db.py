"""A bill the owner discarded leaves play time and food out of analytics (CAFE_TEST_DATABASE_URL, disposable schema)."""
import os
import uuid
from datetime import date, time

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
                       amount float, meals_amount float, source_channel text, mode_of_payment text, booking_type text)''',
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
