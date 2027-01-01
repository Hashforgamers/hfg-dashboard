"""Exercise the production gamer-profile handler against isolated SQL storage."""
import ast
import os
from datetime import date, time, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
import pytest
from flask import Flask, jsonify
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func, text

from app.services import saved_gamers as saved_gamers_module
from app.services.gamer_visits import bill, group_charges, visit_day
from app.services import playtime_report
from app.services.saved_gamers import saved_gamers
from app.services.squad_gamers import friend_visits, players_by_booking

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def api():
    app = Flask(__name__)
    app.config['SQLALCHEMY_DATABASE_URI'] = os.getenv('GAMERS_TEST_URI', 'sqlite://')  # Postgres also runs the list
    db = SQLAlchemy(app)

    class Contact(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        phone = db.Column(db.String(20)); email = db.Column(db.String(80))

    class User(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        name = db.Column(db.String(80)); game_username = db.Column(db.String(80)); avatar_path = db.Column(db.String(80))
        contact_id = db.Column(db.Integer, db.ForeignKey(Contact.id))
        contact_info = db.relationship(Contact)

    class Slot(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        start_time = db.Column(db.Time); end_time = db.Column(db.Time)
        gaming_type_id = db.Column(db.Integer); available_slot = db.Column(db.Integer); is_available = db.Column(db.Boolean)

    class AvailableGame(db.Model):
        id = db.Column(db.Integer, primary_key=True); game_name = db.Column(db.String(40)); vendor_id = db.Column(db.Integer)

    class Booking(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        slot_id = db.Column(db.Integer); game_id = db.Column(db.Integer); status = db.Column(db.String(20))
        squad_details = db.Column(db.JSON)

    class Transaction(db.Model):
        __tablename__ = 'transactions'
        id = db.Column(db.Integer, primary_key=True)
        vendor_id = db.Column(db.Integer); user_id = db.Column(db.Integer); booking_id = db.Column(db.Integer)
        booked_date = db.Column(db.Date); booking_date = db.Column(db.Date, default=date(2026, 11, 20)); booking_time = db.Column(db.Time)
        amount = db.Column(db.Float); meals_amount = db.Column(db.Float, default=0)
        mode_of_payment = db.Column(db.String(20)); booking_type = db.Column(db.String(20), default='booking')
        source_channel = db.Column(db.String(20), default='app'); settlement_status = db.Column(db.String(20), default='pending')
        initiated_by_staff_name = db.Column(db.String(40))

    class Member(db.Model):
        __tablename__ = 'booking_squad_members'
        id = db.Column(db.Integer, primary_key=True)
        booking_id = db.Column(db.Integer); member_user_id = db.Column(db.Integer); member_position = db.Column(db.Integer)
        is_captain = db.Column(db.Boolean, default=False); name_snapshot = db.Column(db.String(80))

    names = {'get_gamer_profile', 'get_your_gamers', 'get_your_gamers_stats'}
    routes = [n for n in ast.parse((ROOT / 'app/routes.py').read_text()).body
              if isinstance(n, ast.FunctionDef) and n.name in names]
    for route in routes:
        route.decorator_list = []
    scope = dict(db=db, User=User, Slot=Slot, AvailableGame=AvailableGame, Booking=Booking, Transaction=Transaction,
                 jsonify=jsonify, text=text, current_app=app, datetime=datetime, date=date, timedelta=timedelta,
                 func=func, saved_gamers=saved_gamers, friend_visits=friend_visits, players_by_booking=players_by_booking,
                 bill=bill, group_charges=group_charges, visit_day=visit_day,
                 play_visits=lambda vendor_id, booking_ids: ({}, {}))
    exec(compile(ast.Module(body=routes, type_ignores=[]), 'routes.py', 'exec'), scope)
    app.add_url_rule('/vendor/<int:vendor_id>/knowYourGamer/<int:user_id>', view_func=scope['get_gamer_profile'])
    app.add_url_rule('/vendor/<int:vendor_id>/knowYourGamer/stats', view_func=scope['get_your_gamers_stats'])
    app.add_url_rule('/vendor/<int:vendor_id>/knowYourGamer', view_func=scope['get_your_gamers'])
    saved_gamers_module._ready = False
    with app.app_context():
        db.session.execute(text('DROP TABLE IF EXISTS cafe_member_profiles'))
        db.drop_all()
        db.create_all()
        db.session.add_all([
            Contact(id=1, phone='9999999999', email='g@example.test'),
            User(id=2001, name='Riya', game_username='riya', contact_id=1),
            Slot(id=1, start_time=time(23, 0), end_time=time(0, 0)),
            Slot(id=2, start_time=time(10, 0), end_time=time(10, 30)),
            AvailableGame(id=1, game_name='PS5'), AvailableGame(id=2, game_name='PC'),
            Booking(id=1, slot_id=1, game_id=1, status='completed'),
            Booking(id=2, slot_id=2, game_id=1, status='completed'),
            Booking(id=3, slot_id=2, game_id=2, status='cancelled'),
            Transaction(id=1, vendor_id=1, user_id=2001, booking_id=1, booked_date=date(2026, 11, 1), booking_time=time(9), amount=200, mode_of_payment='cash'),
            Transaction(id=2, vendor_id=1, user_id=2001, booking_id=2, booked_date=date(2026, 11, 20), booking_time=time(9), amount=100, mode_of_payment='upi'),
            Transaction(id=3, vendor_id=1, user_id=2001, booking_id=3, booked_date=date(2026, 11, 20), booking_time=time(8), amount=50, mode_of_payment='upi'),
            Transaction(id=4, vendor_id=2, user_id=2001, booking_id=1, booked_date=date(2026, 11, 2), booking_time=time(9), amount=999, mode_of_payment='cash'),
        ])
        db.session.commit()
        yield SimpleNamespace(client=app.test_client(), db=db, Slot=Slot, Member=Member, User=User, Contact=Contact, Booking=Booking,
                              Transaction=Transaction, scope=scope, app=app)


def test_profile_returns_cafe_scoped_history_newest_first(api):
    res = api.client.get('/vendor/1/knowYourGamer/2001')
    assert res.status_code == 200, res.json
    body = res.json
    assert body['name'] == 'Riya' and body['phone'] == '9999999999'
    assert [h['transaction_id'] for h in body['history']] == [2, 3, 1]
    overnight = body['history'][-1]
    assert overnight['start_time'] == '23:00' and overnight['duration_minutes'] == 60
    s = body['summary']
    assert s['sessions'] == 3 and s['visits'] == 2
    assert s['total_amount'] == 350 and s['hours_played'] == 2.0
    assert s['favourite_console'] == 'PS5'
    assert s['first_visit'] == '2026-11-01' and s['last_visit'] == '2026-11-20'


def test_profile_hides_gamers_without_history_at_this_cafe(api):
    assert api.client.get('/vendor/3/knowYourGamer/2001').status_code == 404
    assert api.client.get('/vendor/1/knowYourGamer/1').status_code == 404


@pytest.fixture
def squad(api):
    """Riya's booking 2 with Vihan (has a number) and Dev (name only); Vihan also paid for booking 4."""
    api.db.session.add_all([
        api.Contact(id=2, phone='8888888888'), api.User(id=2002, name='Vihan', contact_id=2),
        api.Member(booking_id=2, member_position=1, is_captain=True, member_user_id=2001, name_snapshot='Riya'),
        api.Member(booking_id=2, member_position=2, member_user_id=2002, name_snapshot='Vihan'),
        api.Member(booking_id=2, member_position=3, member_user_id=None, name_snapshot='Dev'),
    ])
    for vendor in (1, 2):
        api.db.session.execute(text(f'CREATE TABLE IF NOT EXISTS vendor_{vendor}_promo_detail (transaction_id int, discount_applied float)'))
    api.db.session.commit()
    return api


def test_friend_on_a_squad_booking_has_a_history_without_the_money(squad):
    body = squad.client.get('/vendor/1/knowYourGamer/2002').json
    assert body['name'] == 'Vihan' and body['summary']['sessions'] == 1 and body['summary']['visits'] == 1
    assert body['summary']['total_amount'] == 0 and body['summary']['average_per_session'] == 0
    assert body['summary']['hours_played'] == 0.5
    entry, = body['history']
    assert entry['joined_as_friend'] is True and entry['booking_id'] == 2 and entry['played_with'] == ['Riya', 'Dev']
    assert squad.client.get('/vendor/2/knowYourGamer/2002').status_code == 404  # another cafe


def test_main_gamer_sees_who_they_played_with_and_the_same_totals(squad):
    body = squad.client.get('/vendor/1/knowYourGamer/2001').json
    assert body['summary']['sessions'] == 3 and body['summary']['total_amount'] == 350
    assert {h['booking_id']: h['played_with'] for h in body['history']} == {1: [], 2: ['Vihan', 'Dev'], 3: []}


def test_friends_are_counted_once_and_never_for_their_own_bill(squad):
    session = squad.db.session
    assert [(f['user_id'], f['booking_id'], f['visited_on']) for f in friend_visits(session, 1)] == [(2002, 2, date(2026, 11, 20))]
    session.add(squad.Transaction(id=50, vendor_id=1, user_id=2002, booking_id=2, booked_date=date(2026, 11, 20), amount=10))
    session.commit()
    assert friend_visits(session, 1) == []


def test_total_gamers_counts_each_friend_once(squad):
    assert squad.client.get('/vendor/1/knowYourGamer/stats').json['totalGamers'] == 2  # Riya and Vihan; Dev has no number
    assert squad.client.get('/vendor/2/knowYourGamer/stats').json['totalGamers'] == 1


@pytest.mark.skipif(not os.getenv('GAMERS_TEST_URI'), reason='the promo lookup needs Postgres')
def test_gamers_list_includes_friends(squad):
    rows = {r['name']: r for r in squad.client.get('/vendor/1/knowYourGamer').json}
    assert set(rows) == {'Riya', 'Vihan'}
    assert (rows['Vihan']['totalSlots'], rows['Vihan']['totalAmount'], rows['Vihan']['averagePerSlot'], rows['Vihan']['contact']) == (1, 0, 0, '8888888888')
    assert (rows['Riya']['totalSlots'], rows['Riya']['totalAmount'], rows['Riya']['averagePerSlot']) == (3, 350, 117)
    assert 'paidSlots' not in rows['Riya']


@pytest.fixture
def saved(squad):
    """Karan was saved at cafe 1's desk and hasn't played; his Hash account has an email the desk didn't type."""
    squad.db.session.execute(text('''CREATE TABLE cafe_member_profiles (vendor_id int, user_id int, phone varchar(10),
        email varchar(254), created_at timestamp)'''))
    squad.db.session.add_all([squad.Contact(id=3, phone='+917777777777', email='private@example.test'), squad.User(id=2003, name='Karan', contact_id=3)])
    squad.db.session.flush()
    squad.db.session.execute(text("INSERT INTO cafe_member_profiles VALUES (1,2003,'7777777777',NULL,'2026-12-23'),(1,2001,NULL,NULL,'2026-12-01')"))
    squad.db.session.commit()
    return squad


def _on(api, day):
    """Fix today's date for the stats' "this month"."""
    class Now(datetime):
        @classmethod
        def utcnow(cls):
            return cls(*day)
    api.scope['datetime'] = Now


@pytest.mark.skipif(not os.getenv('GAMERS_TEST_URI'), reason='casting a timestamp to a date needs Postgres')
def test_gamer_saved_at_the_desk_is_listed_before_playing(saved):
    rows = {r['name']: r for r in saved.client.get('/vendor/1/knowYourGamer').json}
    assert set(rows) == {'Riya', 'Vihan', 'Karan'}
    karan = rows['Karan']
    assert (karan['contact'], karan['totalSlots'], karan['totalAmount'], karan['netRevenue']) == ('7777777777', 0, 0, 0)
    assert karan['lastVisit'] is None and karan['addedOn'] == '2026-12-23'
    assert rows['Riya']['totalSlots'] == 3 and 'addedOn' not in rows['Riya']
    profile = saved.client.get('/vendor/1/knowYourGamer/2003').json
    assert profile['history'] == [] and profile['added_on'] == '2026-12-23' and profile['summary']['last_visit'] is None
    assert profile['phone'] == '7777777777' and profile['email'] is None
    assert saved.client.get('/vendor/2/knowYourGamer/2003').status_code == 404
    _on(saved, (2026, 12, 24))
    assert saved.client.get('/vendor/1/knowYourGamer/stats').json['totalGamers'] == 3


@pytest.mark.skipif(not os.getenv('GAMERS_TEST_URI'), reason='casting a timestamp to a date needs Postgres')
def test_new_cafe_with_only_saved_gamers_has_a_list(saved):
    saved.db.session.execute(text("INSERT INTO cafe_member_profiles VALUES (5,2003,'7777777777',NULL,'2026-12-23')"))
    saved.db.session.commit()
    assert [r['name'] for r in saved.client.get('/vendor/5/knowYourGamer').json] == ['Karan']
    assert saved.client.get('/vendor/6/knowYourGamer').json == []


@pytest.fixture
def night(squad):
    """Rudra plays 1:50 to 3:19 AM on 1 Jan with Vihan: booking 91, water on it, and booking 93 that extended it.
    The water was dated 31 Dec, the UTC day."""
    T, new_year = squad.Transaction, date(2027, 1, 1)
    squad.db.session.add_all([
        squad.User(id=2004, name='Rudra'),
        squad.Slot(id=11, start_time=time(1), end_time=time(2)), squad.Slot(id=12, start_time=time(2), end_time=time(3)),
        squad.Booking(id=91, slot_id=11, game_id=1, status='completed'), squad.Booking(id=93, slot_id=12, game_id=1, status='completed'),
        *(squad.Member(booking_id=b, member_position=i, is_captain=i == 1, member_user_id=u, name_snapshot=n)
          for b in (91, 93) for i, u, n in ((1, 2004, 'Rudra'), (2, 2002, 'Vihan'))),
        T(id=91, vendor_id=1, user_id=2004, booking_id=91, booked_date=new_year, booking_time=time(21, 49), amount=300, mode_of_payment='cash', booking_type='direct'),
        T(id=92, vendor_id=1, user_id=2004, booking_id=93, booked_date=new_year, booking_time=time(22, 9), amount=284.67, mode_of_payment='upi', booking_type='direct'),
        T(id=93, vendor_id=1, user_id=2004, booking_id=91, booked_date=date(2026, 12, 31), booking_time=time(21, 49), amount=20, meals_amount=20,
          mode_of_payment='cash', booking_type='additional_meals', settlement_status='completed'),
    ])
    squad.db.session.commit()

    def slot(bid, start, end):
        return dict(book_id=bid, console_id=1, user_id=2004, date=new_year, start_time=start, end_time=end, book_status='completed',
                    gamer='Rudra', booking_status='completed', squad_details={'released_at': '2027-01-01T03:19:00'})

    def play_visits(vendor_id, booking_ids):
        rows = [b for b in (slot(91, time(1, 50), time(2, 50)), slot(93, time(2, 50), time(3, 50))) if b['book_id'] in booking_ids]
        raw = dict(now=datetime(2027, 1, 2), bookings=rows, runs=[], qr=[])
        return playtime_report.times(raw), playtime_report.visits(raw)
    squad.scope['play_visits'] = play_visits
    return squad


def test_one_visit_is_one_line_with_its_food_and_its_extension(night):
    body = night.client.get('/vendor/1/knowYourGamer/2004').json
    entry, = body['history']
    assert (entry['booking_id'], entry['booking_ids'], entry['date']) == (91, [91, 93], '2027-01-01')
    assert (entry['amount'], entry['meals_amount'], entry['payment_mode']) == (604.67, 20, 'upi, cash')
    assert (entry['check_in'], entry['check_out'], entry['start_time'], entry['end_time']) == ('01:50', '03:19', '01:00', '03:00')
    assert entry['played_with'] == ['Vihan']
    s = body['summary']
    assert (s['sessions'], s['visits'], s['hours_played'], s['total_amount'], s['average_per_session']) == (1, 1, 2.0, 604.67, 604.67)
    assert s['first_visit'] == '2027-01-01'


def test_friend_sees_the_visit_once_too(night):
    body = night.client.get('/vendor/1/knowYourGamer/2002').json
    entry = body['history'][0]
    assert (entry['booking_ids'], entry['date'], entry['amount'], entry['joined_as_friend']) == ([91, 93], '2027-01-01', 0, True)
    assert entry['check_in'] == '01:50' and body['summary']['sessions'] == 2  # and booking 2 with Riya


def test_history_opens_without_play_times(night):
    """When the play times can't be read, each booking is still one line."""
    night.scope['play_visits'] = lambda vendor_id, booking_ids: ({}, {})
    body = night.client.get('/vendor/1/knowYourGamer/2004').json
    assert [(h['booking_id'], h['date'], h['amount'], h['check_in']) for h in body['history']] == [
        (93, '2027-01-01', 284.67, None), (91, '2027-01-01', 320, None)]


def test_a_sale_without_a_booking_is_money_not_a_session(api):
    api.db.session.add(api.Transaction(id=60, vendor_id=1, user_id=2001, booked_date=date(2026, 11, 20), amount=40, booking_type='meals_only'))
    api.db.session.commit()
    body = api.client.get('/vendor/1/knowYourGamer/2001').json
    assert len(body['history']) == 4 and body['summary']['sessions'] == 3 and body['summary']['total_amount'] == 390


@pytest.mark.skipif(not os.getenv('GAMERS_TEST_URI'), reason='the promo lookup needs Postgres')
def test_gamers_list_counts_visits_not_charges(night):
    rudra = next(r for r in night.client.get('/vendor/1/knowYourGamer').json if r['name'] == 'Rudra')
    assert (rudra['totalSlots'], rudra['totalAmount'], rudra['averagePerSlot']) == (1, 604.67, 605)
