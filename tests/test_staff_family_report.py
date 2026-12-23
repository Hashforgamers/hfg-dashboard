"""Transactions page: every charge of a staff family booking names the employee who pays.
Needs CAFE_TEST_DATABASE_URL (a disposable PostgreSQL database)."""
import ast
import os
import uuid
from pathlib import Path

import pytest

URL = os.getenv('CAFE_TEST_DATABASE_URL', '')
ROUTES = Path(__file__).resolve().parents[1] / 'app/routes.py'


@pytest.mark.skipif(not URL.startswith('postgresql'), reason='needs PostgreSQL')
def test_charges_name_the_employee_and_other_rows_are_untouched():
    from flask import Flask
    from flask_sqlalchemy import SQLAlchemy
    from sqlalchemy import text
    app = Flask(__name__)
    schema = 'family_' + uuid.uuid4().hex
    app.config.update(SQLALCHEMY_DATABASE_URI=URL,
                      SQLALCHEMY_ENGINE_OPTIONS={'connect_args': {'options': f'-csearch_path={schema}'}})
    db = SQLAlchemy(app)
    scope = {'db': db, 'text': text}
    body = [n for n in ast.parse(ROUTES.read_text()).body if getattr(n, 'name', None) == '_attach_staff_family']
    exec(compile(ast.Module(body=body, type_ignores=[]), 'routes', 'exec'), scope)
    attach = scope['_attach_staff_family']

    def rows():
        return [({'bookingId': b}, None, None) for b in (5, 5, 6, None)]  # play and food on 5

    with app.app_context():
        db.session.execute(text(f'CREATE SCHEMA {schema}')); db.session.commit()
        try:
            before = rows(); attach(1, before)  # hfg-booking's migration not run yet
            assert not any('staffFamily' in r for r, _, _ in before)
            db.session.execute(text('''CREATE TABLE staff_family_bookings(booking_id integer, vendor_id integer, staff_id integer,
                staff_name text, staff_role text, member_name text, relation text)'''))
            db.session.execute(text("INSERT INTO staff_family_bookings VALUES (5,1,2,'Asha','staff','Ravi','Brother')")); db.session.commit()
            result = rows(); attach(1, result)
            assert [r.get('staffFamily') for r, _, _ in result] == [
                {'staffId': 2, 'staffName': 'Asha', 'staffRole': 'staff', 'memberName': 'Ravi', 'relation': 'Brother'}] * 2 + [None, None]
            other = rows(); attach(2, other)
            assert not any('staffFamily' in r for r, _, _ in other)
        finally:
            db.session.rollback(); db.session.execute(text(f'DROP SCHEMA {schema} CASCADE')); db.session.commit()
