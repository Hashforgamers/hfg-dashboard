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
                 func=func, friend_visits=friend_visits, players_by_booking=players_by_booking)
    exec(compile(ast.Module(body=routes, type_ignores=[]), 'routes.py', 'exec'), scope)
    app.add_url_rule('/vendor/<int:vendor_id>/knowYourGamer/<int:user_id>', view_func=scope['get_gamer_profile'])
    app.add_url_rule('/vendor/<int:vendor_id>/knowYourGamer/stats', view_func=scope['get_your_gamers_stats'])
    app.add_url_rule('/vendor/<int:vendor_id>/knowYourGamer', view_func=scope['get_your_gamers'])
    with app.app_context():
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
        yield SimpleNamespace(client=app.test_client(), db=db, Member=Member, User=User, Contact=Contact, Booking=Booking,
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
