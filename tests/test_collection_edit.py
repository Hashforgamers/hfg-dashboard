"""Correcting how extra time collected at the desk was paid."""
import pytest
from test_cafe_shifts import token
from test_cafe_wallet import env, auth  # noqa: F401  (fixture)


@pytest.fixture
def desk(env):
    e = env; client = e.app.test_client()
    from sqlalchemy import text
    import sys
    with e.app.app_context():
        for name, kind in [('mode_of_payment', 'varchar'), ('created_at', 'timestamp'), ('source_channel', 'varchar')]:
            e.db.session.execute(text(f'ALTER TABLE transactions ADD COLUMN {name} {kind}'))
        e.db.session.commit()
        sys.modules['app.services.cafe_shift_service']._TX_COLUMNS = None
    e.owner = auth(token(e, 'owner-1', 'Owner', 'owner')); e.staff = auth(token(e, '1', 'Sam'))
    e.shift = client.post('/api/cafe/1/shifts/open', headers=e.staff, json={'opening_cash': 0}).json['id']

    def collect(paise=12500, method='cash', kind='session_collection'):
        with e.app.app_context():
            row = e.s.ledger(e.s.wallet(1, 1), kind, paise, {'id': '1', 'name': 'Sam'}, f'collect-{kind}-{paise}-{method}', 'f',
                             method=method, shift_id=e.shift, reason='Session extension collection')
            e.db.session.commit()
            return row.id
    e.collect = collect
    e.read = lambda i, who=None, vendor=1: client.get(f'/api/cafe/{vendor}/collections/{i}/payment', headers=who or e.owner)
    e.put = lambda i, expected=125, who=None, reason=None, **parts: client.put(f'/api/cafe/1/collections/{i}/payment', headers=who or e.owner, json={
        'payments': [{'mode': m, 'amount': a} for m, a in parts.items()], 'expected_collected': expected, 'reason': reason})
    e.totals = lambda: client.get('/api/cafe/1/shifts/current', headers=e.staff).json['shift']['totals']
    e.http = client
    return e


def paid(response):
    return {p['mode']: p['amount'] for p in response.json['payment']['payments']}


def test_cash_to_upi_moves_the_money_out_of_the_drawer(desk):
    entry = desk.collect()
    assert desk.totals()['expected_cash'] == 12500
    assert paid(desk.read(entry)) == {'cash': 125}
    saved = desk.put(entry, upi=125, reason='Paid by UPI')
    assert saved.status_code == 200 and saved.json['changed'] and paid(saved) == {'upi': 125}
    h = saved.json['payment']['history']
    assert [(x['by'], x['from'], x['to'], x['reason']) for x in h] == [('Owner', 'Cash ₹125', 'UPI ₹125', 'Paid by UPI')]
    t = desk.totals()
    # Not shown as cash given back, and still one payment.
    assert (t['expected_cash'], t['cash_returned'], t['wallet_upi'], t['payments_count']) == (0, 0, 12500, 1)
    listed = desk.http.get(f'/api/cafe/1/shifts/{desk.shift}/cash-entries', headers=desk.staff).json
    assert listed['entries'] == [] and listed['expected_cash'] == 0
    with desk.app.app_context():
        rows = desk.m.CafeLedger.query.order_by(desk.m.CafeLedger.id).all()
        assert [(r.amount, r.method) for r in rows] == [(12500, 'cash'), (-12500, 'cash'), (12500, 'cafe_upi')]
        assert len({(r.created_at, r.shift_id, r.actor_name, r.balance_after) for r in rows}) == 1
    day = desk.http.get('/api/cafe/1/collections', headers=desk.owner).json
    assert day['methods']['cash']['net'] == 0 and day['methods']['cafe_upi']['received'] == 12500
    actions = [a['action'] for a in desk.http.get('/api/cafe/1/activity', headers=desk.owner).json]
    assert actions.count('session_collection') == 1 and actions.count('payment.edited') == 1


def test_split_then_edit_again_from_either_row(desk):
    entry = desk.collect()
    assert paid(desk.put(entry, cash=75, upi=50)) == {'cash': 75, 'upi': 50}
    assert desk.totals()['expected_cash'] == 7500
    with desk.app.app_context():
        upi = desk.m.CafeLedger.query.filter_by(method='cafe_upi').one().id
    assert paid(desk.read(upi)) == {'cash': 75, 'upi': 50}
    assert paid(desk.put(upi, card=125)) == {'card': 125}
    assert paid(desk.put(entry, cash=125)) == {'cash': 125}  # and back to how it was
    assert len(desk.read(entry).json['payment']['history']) == 3
    assert desk.totals()['expected_cash'] == 12500 and desk.totals()['payments_count'] == 1
    assert desk.put(entry, cash=125).json['changed'] is False


def test_refusals_change_nothing(desk):
    entry = desk.collect()
    assert desk.put(entry, upi=100).status_code == 409
    assert desk.put(entry, expected=100, upi=100).status_code == 409
    assert desk.put(entry, upi=-125).status_code == 400
    assert desk.put(entry, monthly_credit=125).status_code == 400
    assert desk.put(entry).status_code == 400
    assert desk.put(entry, who=desk.staff, upi=125).status_code == 403
    assert desk.read(entry, vendor=2).status_code == 403
    assert desk.read(desk.collect(500, kind='topup')).status_code == 404
    assert desk.put(99999, upi=125).status_code == 404
    with desk.app.app_context():
        assert desk.m.CafeLedger.query.filter_by(kind='session_collection').count() == 1
