"""Kid (cafe-managed) PC time left unpaid lands on the kid's Gamer credit account.

Real PostgreSQL transactions (set CAFE_TEST_DATABASE_URL), same fixture as the
session extension suite: no money path is mocked.
"""
import sys
from datetime import datetime

import pytest

from test_cafe_wallet import env, fund, auth, staff_token  # noqa: F401
from test_session_extensions import active, drained, extend, engine

STAFF = {'id': '1', 'name': 'Sam'}


def kc():
    return sys.modules['app.services.kid_credit']


def models():
    return sys.modules['app.models.kid_credit']


def make_kid(e, user=1, guardian='Asha Rao', phone='9812345678'):
    Managed = sys.modules['app.models.cafe_managed_account'].CafeManagedAccount
    now = datetime.utcnow()
    e.db.session.add(Managed(user_id=user, vendor_id=1, username=f'kid{user}', username_key=f'kid{user}',
                             display_name='Aarav', password_hash='x', password_changed_at=now,
                             guardian_name=guardian, guardian_phone=phone, created_by_id='1',
                             created_by_name='Sam', created_at=now, updated_at=now))
    e.db.session.commit()


def owed_session(e):
    """A kid session that ran into credit time and was ended with money owed."""
    if not e.pg:
        pytest.skip('Kiosk runtime needs PostgreSQL')
    c = engine()
    row, qr = drained(e)
    extend(e, row)
    part = c.segments(row)[0]
    c.finish(row, part.ends_at)
    e.db.session.commit()
    due = c.snapshot(row)['billing']['amount_due_paise']
    assert due > 0
    return c, row, qr, due


def account(e, user=1):
    return models().MonthlyCreditAccountMirror.query.filter_by(vendor_id=1, user_id=user).first()


def entries(acc):
    return models().MonthlyCreditLedgerMirror.query.filter_by(account_id=acc.id).order_by(
        models().MonthlyCreditLedgerMirror.id).all()


def test_end_now_pay_later_creates_credit_account_and_charge_once(env):
    e = env
    with e.app.app_context():
        make_kid(e)
        c, row, qr, due = owed_session(e)
        acc = account(e)
        assert acc is not None and acc.credit_limit == 0 and acc.is_active
        assert acc.customer_name == 'Aarav' and acc.phone_number == '9812345678'
        assert 'guardian Asha Rao' in acc.notes
        assert round(acc.outstanding_amount * 100) == due
        [charge] = entries(acc)
        assert charge.entry_type == 'charge' and round(charge.amount * 100) == due and charge.due_date
        assert charge.description.startswith('Kid PC session') and qr.id[:8] in charge.description
        link = models().KidSessionCreditLink.query.one()
        assert link.session_id == qr.id and link.runtime_id == row.id and link.open_paise == due
        # Credit limit 0 is exceeded: the due is still recorded, only flagged.
        assert link.over_limit and link.status == 'open'
        # Ending again, a staff re-click or the worker's retry never charges twice.
        c.finish(row)
        kc().sync(qr, due)
        e.db.session.commit()
        assert len(entries(acc)) == 1 and round(account(e).outstanding_amount * 100) == due


def test_collect_at_desk_clears_credit_and_marks_session_paid(env):
    e = env
    with e.app.app_context():
        make_kid(e)
        c, row, qr, due = owed_session(e)
        part = due // 3
        c.receipt(row, {'amount_paise': part, 'revision': row.revision, 'method': 'cash',
                        'idempotency_key': 'kid-part-pay'}, STAFF)
        e.db.session.commit()
        acc = account(e)
        assert round(acc.outstanding_amount * 100) == due - part
        assert models().KidSessionCreditLink.query.one().status == 'open'
        c.receipt(row, {'amount_paise': due - part, 'revision': row.revision, 'method': 'cafe_upi',
                        'idempotency_key': 'kid-rest-pay'}, STAFF)
        e.db.session.commit()
        acc = account(e)
        assert acc.outstanding_amount == 0
        kinds = [(x.entry_type, round(x.amount * 100)) for x in entries(acc)]
        assert kinds == [('charge', due), ('payment', part), ('payment', due - part)]
        assert 'UPI' in entries(acc)[-1].description and entries(acc)[-1].staff_name == 'Sam'
        link = models().KidSessionCreditLink.query.one()
        assert link.status == 'settled' and link.open_paise == 0 and link.settled_paise == due
        assert qr.settled_at is not None and qr.due_amount == 0


def test_settle_endpoint_used_by_gamer_credit_page_clears_both(env):
    e = env
    with e.app.app_context():
        make_kid(e)
        c, row, qr, due = owed_session(e)
        sid = qr.id
    res = e.app.test_client().post(f'/api/cafe/1/sessions/{sid}/settle', headers=auth(staff_token(e, 'owner')),
                                   json={'method': 'cash', 'expected_amount': due, 'idempotency_key': 'kid-credit-page'})
    assert res.status_code == 200, res.json
    with e.app.app_context():
        assert account(e).outstanding_amount == 0
        assert models().KidSessionCreditLink.query.one().status == 'settled'


def test_waiver_reverses_the_charge(env):
    e = env
    with e.app.app_context():
        make_kid(e)
        c, row, qr, due = owed_session(e)
        c.receipt(row, {'amount_paise': due, 'revision': row.revision, 'method': 'waiver',
                        'reason': 'PC froze, gamer left', 'idempotency_key': 'kid-waive'}, STAFF)
        e.db.session.commit()
        acc = account(e)
        last = entries(acc)[-1]
        assert acc.outstanding_amount == 0 and last.entry_type == 'adjustment' and round(last.amount * 100) == -due
        assert 'Waived · PC froze' in last.description
        assert models().KidSessionCreditLink.query.one().status == 'reversed'


def test_topup_repays_kid_due_on_credit_book(env):
    e = env
    with e.app.app_context():
        make_kid(e)
        c, row, qr, due = owed_session(e)
        e.s.topup(1, 1, {'amount': due + 500, 'method': 'cash', 'idempotency_key': 'kid-topup-repay'}, STAFF)
        e.db.session.commit()
        assert account(e).outstanding_amount == 0
        assert entries(account(e))[-1].entry_type == 'payment'
        assert models().KidSessionCreditLink.query.one().status == 'settled'


def test_adult_session_and_zero_due_do_not_touch_credit(env):
    e = env
    with e.app.app_context():
        c, row, qr, due = owed_session(e)  # user 1 is not a kid account here
        assert account(e) is None and models().KidSessionCreditLink.query.count() == 0
        make_kid(e)
        qr = e.db.session.get(e.m.CafePlaySession, qr.id)
        assert kc().sync(qr, 0) is None  # zero due never opens a credit account
        assert models().KidSessionCreditLink.query.count() == 0


def test_existing_account_limit_and_repricing_delta(env):
    e = env
    with e.app.app_context():
        make_kid(e)
        acc = models().MonthlyCreditAccountMirror(vendor_id=1, user_id=1, credit_limit=5000, outstanding_amount=100,
                                                  customer_name='Aarav (guardian)', is_active=True)
        e.db.session.add(acc)
        e.db.session.commit()
        c, row, qr, due = owed_session(e)
        acc = account(e)
        assert acc.customer_name == 'Aarav (guardian)'  # staff's own details are kept
        assert round(acc.outstanding_amount * 100) == 10000 + due
        link = models().KidSessionCreditLink.query.one()
        assert not link.over_limit
        # Late overtime pricing raises the due: only the difference is charged.
        kc().sync(qr, due + 700, runtime=row)
        e.db.session.commit()
        charges = [x for x in entries(account(e)) if x.entry_type == 'charge']
        assert [round(x.amount * 100) for x in charges] == [due, 700]
        assert charges[-1].description.startswith('Extra time repriced')
        assert models().KidSessionCreditLink.query.one().charged_paise == due + 700


def test_history_and_dues_are_cafe_scoped(env):
    e = env
    with e.app.app_context():
        make_kid(e)
        c, row, qr, due = owed_session(e)
        data = kc().history(1, 1)
        assert data['open_paise'] == due and data['credit_account']['over_limit']
        assert data['items'][0]['station'] and data['items'][0]['status'] == 'open'
        assert kc().dues_by_user(1, [1]) == {1: due}
        assert kc().dues_by_user(2, [1]) == {1: 0}
        assert kc().history(2, 1)['items'] == []


def test_staff_end_reports_where_the_kid_due_went(env):
    e = env
    with e.app.app_context():
        make_kid(e)
        c, row, qr, due = owed_session(e)
        sid = qr.id
    # Ending again from the floor (double click / stale screen) is safe and says the due is on Gamer credit.
    res = e.app.test_client().post(f'/api/cafe/1/sessions/{sid}/end', headers=auth(staff_token(e, 'owner')), json={})
    assert res.status_code == 200, res.json
    assert res.json['kid_credit'] == {'open_paise': due, 'over_limit': True}
    with e.app.app_context():
        assert models().MonthlyCreditLedgerMirror.query.count() == 1
