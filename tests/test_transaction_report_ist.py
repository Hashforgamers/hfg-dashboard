"""Transactions page: IST day boundaries and desk money from the cafe wallet ledger."""
import ast
import importlib.util
import os
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
NAMES = {'_transaction_local_stamp', '_cafe_wallet_report_rows', 'CAFE_LEDGER_REPORT_KINDS', '_settlement_fields', '_group_checkout_transactions', '_split_of', '_attach_play_times'}
_spec = importlib.util.spec_from_file_location('settlement_math', ROOT / 'app/services/settlement_math.py')
settlement_math = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(settlement_math)


def helpers(**scope):
    tree = ast.parse((ROOT / 'app/routes.py').read_text())
    body = [n for n in tree.body if (isinstance(n, ast.FunctionDef) and n.name in NAMES)
            or (isinstance(n, ast.Assign) and any(getattr(t, 'id', None) in NAMES for t in n.targets))]
    scope.update(settlement_math=settlement_math, datetime=datetime, timedelta=timedelta, dt_timezone=timezone, IST=ZoneInfo('Asia/Kolkata'))
    exec(compile(ast.Module(body=body, type_ignores=[]), 'routes', 'exec'), scope)
    return scope


def test_early_morning_utc_payment_lands_on_ist_day():
    h = helpers()
    txn = SimpleNamespace(booking_date=date(2026, 11, 21), booking_time=time(22, 58), source_channel='dashboard')
    assert h['_transaction_local_stamp'](txn) == datetime(2026, 11, 22, 4, 28)


def test_report_rows_say_who_collected_the_money():
    h = helpers()
    online = h['_settlement_fields'](500, 10, 'payment_gateway', 'payment_gateway', 'completed', 'app')
    assert online == {'channel': 'app', 'paymentMethod': 'online', 'paymentMethodLabel': 'Online (paid in Hash app)',
                      'collectedBy': 'hash', 'hashOwesCafe': 490}
    cash = h['_settlement_fields'](15, 0, 'cash', 'cash', 'completed', 'dashboard')
    assert cash['collectedBy'] == 'cafe' and cash['hashOwesCafe'] == 0


def test_grouped_charge_lists_every_payment_behind_it():
    h = helpers()
    fields = ('userId', 'slotDate', 'playDate', 'modeOfPayment', 'paymentUseCase', 'settlementStatus', 'sourceChannel', 'staffId', 'gstRate')
    money = ('amount', 'originalAmount', 'discountedAmount', 'baseAmount', 'mealsAmount', 'controllerAmount', 'waiveOffAmount',
             'appFeeAmount', 'netAmount', 'taxableAmount', 'cgstAmount', 'sgstAmount', 'igstAmount', 'totalWithTax', 'hashOwesCafe')

    def charge(tx_id, booking_id, mode='cash'):
        return ({**dict.fromkeys(fields), **dict.fromkeys(money, 50), 'id': tx_id, 'transactionIds': [tx_id],
                 'bookingId': booking_id, 'bookingType': 'direct', 'modeOfPayment': mode}, 900, 3)
    grouped, upi = h['_group_checkout_transactions']([charge(1, 10), charge(2, 11), charge(3, 11, 'upi')])
    assert grouped['transactionIds'] == [1, 2] and grouped['amount'] == 100 and grouped['bookingId'] == 10
    assert upi['transactionIds'] == [3]
    one, two = charge(1, 10), charge(2, 11)
    one[0]['stations'] = [{'id': 4, 'name': 'PC 4', 'games': ['GTA V'], 'picked_game': None}]
    two[0]['stations'] = [{'id': 4, 'name': 'PC 4', 'games': ['CS2', 'GTA V'], 'picked_game': None}, {'id': 5, 'name': 'PC 5', 'games': [], 'picked_game': None}]
    both, = h['_group_checkout_transactions']([one, two])
    assert [(s['name'], s['games']) for s in both['stations']] == [('PC 4', ['GTA V', 'CS2']), ('PC 5', [])]


def test_rows_say_when_the_gamer_came_and_left(monkeypatch):
    import sys
    from types import ModuleType
    asked = []
    service = ModuleType('app.services.playtime_report')
    service.IST_OFFSET = timedelta(hours=5, minutes=30)
    service.load_times = lambda vendor, bookings, sessions, now: asked.append((vendor, sorted(bookings), sessions))
    service.times = lambda raw: {10: (datetime(2027, 1, 1, 23), datetime(2027, 1, 2, 0, 45)), 'qr-1': (datetime(2027, 1, 2, 1), None)}
    service.visits = lambda raw: {10: 9}
    service.load_stations = lambda vendor, raw: vendor
    service.stations = lambda raw, extra: {10: [{'id': 4, 'name': 'PC 4', 'games': ['GTA V'], 'picked_game': None}]}
    services = ModuleType('app.services'); services.playtime_report = service
    for name, module in (('app', ModuleType('app')), ('app.services', services), ('app.services.playtime_report', service)):
        monkeypatch.setitem(sys.modules, name, module)
    rows = [{'id': 1, 'bookingId': 10}, {'id': 2, 'bookingId': None}, {'id': 'wallet-3', 'bookingId': None, '_sessionId': '10'},
            {'id': 'wallet-4', 'bookingId': None, '_sessionId': 'qr-1'}]
    helpers()['_attach_play_times'](7, rows)
    assert asked == [(7, [10], ['qr-1'])]
    assert [(r.get('playStart'), r.get('playEnd')) for r in rows] == [
        ('2027-01-01T23:00', '2027-01-02T00:45'), (None, None), ('2027-01-01T23:00', '2027-01-02T00:45'), ('2027-01-02T01:00', None)]
    assert [r.get('visitId') for r in rows] == [9, None, 9, None]
    assert [[x['name'] for x in r.get('stations', [])] for r in rows] == [['PC 4'], [], ['PC 4'], []]


def test_split_copy_names_the_payment_it_came_from():
    split_of = helpers()['_split_of']
    refs = {'split:71': 71, 'settlement-abc': None, None: None, 'split:': None}
    assert {ref: split_of(SimpleNamespace(reference_id=ref)) for ref in refs} == refs


def test_excel_history_rows_are_already_local():
    h = helpers()
    txn = SimpleNamespace(booking_date=date(2026, 3, 1), booking_time=time(23, 0), source_channel='excel_import')
    assert h['_transaction_local_stamp'](txn) == datetime(2026, 3, 1, 23, 0)


URL = os.getenv('CAFE_TEST_DATABASE_URL', '')


@pytest.mark.skipif(not URL.startswith('postgresql'), reason='needs PostgreSQL')
def test_wallet_desk_money_is_listed_once_in_ist_range(monkeypatch):
    from flask import Flask
    from flask_sqlalchemy import SQLAlchemy
    from sqlalchemy import text
    import uuid
    app = Flask(__name__)
    schema = 'report_' + uuid.uuid4().hex
    app.config.update(SQLALCHEMY_DATABASE_URI=URL,
                      SQLALCHEMY_ENGINE_OPTIONS={'connect_args': {'options': f'-csearch_path={schema}'}})
    db = SQLAlchemy(app)

    class User(db.Model):
        __tablename__ = 'users'
        id = db.Column(db.Integer, primary_key=True)
        name = db.Column(db.String)

    import sys, types
    for name in ('app', 'app.models', 'app.extension'):
        package = types.ModuleType(name); package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)
    extensions = types.ModuleType('app.extension.extensions'); extensions.db = db
    monkeypatch.setitem(sys.modules, 'app.extension.extensions', extensions)
    spec = importlib.util.spec_from_file_location('app.models.cafe_wallet', ROOT / 'app/models/cafe_wallet.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    monkeypatch.setitem(sys.modules, 'app.models.cafe_wallet', module)
    CafeLedger = module.CafeLedger
    try:
        with app.app_context():
            db.session.execute(text(f'CREATE SCHEMA {schema}')); db.session.commit()
            db.create_all()
            db.session.add(User(id=1, name='Harsh'))
            stamp = datetime(2026, 11, 21, 22, 58)  # 04:28 IST on the 22nd
            for i, (kind, amount) in enumerate([('topup', 50000), ('session_collection', 2500), ('capture', -3000),
                                                 ('extension_capture', -100), ('reserve', 0),
                                                 ('session_collection', 9000), ('session_collection', -9000), ('session_collection', 9000)]):
                db.session.add(CafeLedger(id=i + 1, vendor_id=7, user_id=1, kind=kind, amount=amount, method='cafe_upi' if i == 7 else 'cash',
                                          reversal_of=6 if i == 6 else None, balance_after=0, reserved_after=0, idempotency_key=f'k{i}', fingerprint='f',
                                          actor_id='s1', actor_name='Desk', reason='r', created_at=stamp))
            db.session.commit()
            h = helpers(db=db, User=User, text=text)
            rows = h['_cafe_wallet_report_rows'](7, date(2026, 11, 22), date(2026, 11, 22))
            assert sorted((r['bookingType'], r['amount']) for r in rows) == [
                ('extra_time_collection', 25.0), ('extra_time_collection', 90.0), ('wallet_topup', 500.0)]
            # Row 6 was corrected from cash to UPI: only row 8 is listed. Top-ups have no payment to edit.
            assert {r['collectionId']: r['modeOfPayment'] for r in rows} == {2: 'cash', 8: 'cafe_upi', None: 'cash'}
            assert {r['collectedBy'] for r in rows} == {'cafe'} and {r['hashOwesCafe'] for r in rows} == {0}
            assert {r['slotDate'] for r in rows} == {'2026-11-22'} and rows[0]['slotTime'] == '04:28 AM'
            assert h['_cafe_wallet_report_rows'](7, date(2026, 11, 21), date(2026, 11, 21)) == []
    finally:
        with app.app_context():
            db.session.rollback(); db.session.execute(text(f'DROP SCHEMA {schema} CASCADE')); db.session.commit()
