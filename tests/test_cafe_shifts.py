"""Cash-drawer shifts: start on login, count at end, hand over to the next staff member."""
from datetime import datetime, timedelta
from sqlalchemy import text
from test_cafe_wallet import env, staff_token, auth


def token(e, staff_id, name, role='staff'):
    with e.app.test_request_context():
        return e.rbac.create_access_token_payload(1, staff_id, name, role)['token']


def setup(e):
    with e.app.app_context():
        VendorStaff = e.c.__dict__.get('VendorStaff')
        e.db.session.execute(text("INSERT INTO vendor_staff (id,vendor_id,name,role,is_active) VALUES (2,1,'Riya','staff',true)"))
        for name, kind in [('mode_of_payment', 'varchar'), ('created_at', 'timestamp'), ('source_channel', 'varchar')]:
            e.db.session.execute(text(f'ALTER TABLE transactions ADD COLUMN {name} {kind}'))
        e.db.session.commit()
        import sys
        sys.modules['app.services.cafe_shift_service']._TX_COLUMNS = None


def booking_payment(e, tid, rupees, mode, when=None, status='completed'):
    with e.app.app_context():
        e.db.session.execute(text("INSERT INTO transactions (id,vendor_id,user_id,booking_type,amount,settlement_status,mode_of_payment,created_at,source_channel) "
                                  "VALUES (:id,1,1,'direct',:amt,:status,:mode,:at,'dashboard')"),
                             {'id': tid, 'amt': rupees, 'mode': mode, 'at': when or datetime.utcnow(), 'status': status})
        e.db.session.commit()


def test_start_end_handover_and_booking_cash_in_drawer(env):
    e = env; setup(e); client = e.app.test_client()
    sam = auth(token(e, '1', 'Sam')); riya = auth(token(e, '2', 'Riya'))

    current = client.get('/api/cafe/1/shifts/current', headers=sam).json
    assert current['shift'] is None and current['last_closed'] is None

    opened = client.post('/api/cafe/1/shifts/open', headers=sam, json={'opening_cash': 100000}).json
    assert opened['actor_name'] == 'Sam' and opened['totals']['expected_cash'] == 100000
    # Opening again is idempotent for the same staff member.
    assert client.post('/api/cafe/1/shifts/open', headers=sam, json={'opening_cash': 5}).json['id'] == opened['id']

    # Desk money from both the wallet and booking checkout lands in the drawer.
    assert client.post('/api/cafe/1/wallets/1/topups', headers=sam, json={'amount': 20000, 'method': 'cash', 'idempotency_key': 'topup-shift-1'}).status_code == 200
    assert client.post('/api/cafe/1/wallets/1/topups', headers=sam, json={'amount': 5000, 'method': 'cafe_upi', 'idempotency_key': 'topup-shift-2'}).status_code == 200
    booking_payment(e, 1, 300, 'cash')
    booking_payment(e, 2, 150, 'UPI')
    booking_payment(e, 3, 999, 'online')                     # paid in the app: not drawer money
    booking_payment(e, 4, 400, 'cash', datetime.utcnow() - timedelta(days=2))  # before the shift
    booking_payment(e, 5, 250, 'cash', status='pending')    # kiosk extension / pay-later not paid yet

    live = client.get('/api/cafe/1/shifts/current', headers=sam).json
    t = live['shift']['totals']
    assert live['mine'] is True
    assert (t['booking_cash'], t['wallet_cash'], t['cash_collected']) == (30000, 20000, 50000)
    assert t['expected_cash'] == 150000 and t['upi_collected'] == 15000 + 5000

    # Riya cannot start while Sam's drawer is open; she sees whose shift it is.
    busy = client.post('/api/cafe/1/shifts/open', headers=riya, json={'opening_cash': 0})
    assert busy.status_code == 409 and busy.json['code'] == 'shift_open_elsewhere' and busy.json['shift']['actor_name'] == 'Sam'
    # Plain staff cannot end someone else's shift.
    assert client.post(f"/api/cafe/1/shifts/{opened['id']}/close", headers=riya, json={'counted_cash': 1}).status_code == 403

    # A short drawer needs a note.
    short = client.post(f"/api/cafe/1/shifts/{opened['id']}/close", headers=sam, json={'counted_cash': 149000})
    assert short.status_code == 400
    closed = client.post(f"/api/cafe/1/shifts/{opened['id']}/close", headers=sam, json={'counted_cash': 149000, 'note': 'Gave ₹10 change twice'}).json
    assert closed['expected_cash'] == 150000 and closed['difference'] == -1000 and closed['closing_note'] == 'Gave ₹10 change twice'
    assert closed['totals']['booking_cash'] == 30000

    # Riya starts hers; the handover is linked both ways.
    current = client.get('/api/cafe/1/shifts/current', headers=riya).json
    assert current['shift'] is None and current['last_closed']['counted_cash'] == 149000
    second = client.post('/api/cafe/1/shifts/open', headers=riya, json={'opening_cash': 149000}).json
    assert second['handover_from_name'] == 'Sam' and second['opening_difference'] == 0
    history = client.get('/api/cafe/1/shifts', headers=auth(token(e, 'owner-1', 'Owner', 'owner'))).json
    assert [h['actor_name'] for h in history] == ['Riya', 'Sam']
    assert history[1]['handover_to_name'] == 'Riya'
    # A top-up recorded by the owner while Riya's drawer is open goes to Riya's shift.
    owner = auth(token(e, 'owner-1', 'Owner', 'owner'))
    assert client.post('/api/cafe/1/wallets/1/topups', headers=owner, json={'amount': 1000, 'method': 'cash', 'idempotency_key': 'topup-shift-3'}).status_code == 200
    with e.app.app_context():
        assert e.m.CafeLedger.query.filter_by(idempotency_key='topup-shift-3').one().shift_id == second['id']


def test_next_staff_can_take_over_an_unclosed_drawer(env):
    e = env; setup(e); client = e.app.test_client()
    sam = auth(token(e, '1', 'Sam')); riya = auth(token(e, '2', 'Riya'))
    first = client.post('/api/cafe/1/shifts/open', headers=sam, json={'opening_cash': 50000}).json
    taken = client.post('/api/cafe/1/shifts/open', headers=riya, json={'opening_cash': 50000, 'handover': {'counted_cash': 50000}})
    assert taken.status_code == 200, taken.json
    assert taken.json['actor_name'] == 'Riya' and taken.json['handover_from_name'] == 'Sam'
    with e.app.app_context():
        old = e.db.session.get(e.m.CafeShift, first['id'])
        assert old.closed_at and old.closed_by_name == 'Riya' and old.handover_to_name == 'Riya' and old.counted_cash == 50000
        actions = [a.action for a in e.m.CafeAudit.query.order_by(e.m.CafeAudit.id).all()]
        assert actions.count('shift.closed') == 1 and actions.count('shift.opened') == 2


def test_manager_can_close_any_shift_and_report_rows_name_the_shift(env):
    e = env; setup(e); client = e.app.test_client()
    sam = auth(token(e, '1', 'Sam'))
    first = client.post('/api/cafe/1/shifts/open', headers=sam, json={'opening_cash': 0}).json
    booking_payment(e, 10, 200, 'cash')
    owner = auth(token(e, 'owner-1', 'Owner', 'owner'))
    closed = client.post(f"/api/cafe/1/shifts/{first['id']}/close", headers=owner, json={'counted_cash': 20000})
    assert closed.status_code == 200 and closed.json['closed_by_name'] == 'Owner' and closed.json['difference'] == 0
    import sys
    svc = sys.modules['app.services.cafe_shift_service']
    with e.app.app_context():
        windows = svc.shift_windows(1, datetime.utcnow() - timedelta(days=1), datetime.utcnow() + timedelta(days=1))
        row = e.db.session.get(e.m.CafeShift, first['id'])
        assert svc.shift_at(windows, row.opened_at + (row.closed_at - row.opened_at) / 2)[1] == 'Sam'
        assert svc.shift_at(windows, datetime.utcnow() + timedelta(hours=1)) is None


def test_cash_handed_to_owner_during_and_at_end_of_shift(env):
    e = env; setup(e); client = e.app.test_client()
    sam = auth(token(e, '1', 'Sam')); riya = auth(token(e, '2', 'Riya'))
    first = client.post('/api/cafe/1/shifts/open', headers=sam, json={'opening_cash': 100000}).json
    booking_payment(e, 20, 500, 'cash')
    # Too much, then a valid mid-shift drop to the owner.
    assert client.post(f"/api/cafe/1/shifts/{first['id']}/cash-drops", headers=sam, json={'amount': 999999}).status_code == 400
    dropped = client.post(f"/api/cafe/1/shifts/{first['id']}/cash-drops", headers=sam, json={'amount': 120000, 'note': 'Bank run'}).json
    assert dropped['totals']['cash_to_owner_during'] == 120000 and dropped['totals']['expected_cash'] == 30000
    # Close: count 30000, hand all of it to the owner so the drawer is ₹0.
    assert client.post(f"/api/cafe/1/shifts/{first['id']}/close", headers=sam, json={'counted_cash': 30000, 'cash_to_owner': 40000}).status_code == 400
    closed = client.post(f"/api/cafe/1/shifts/{first['id']}/close", headers=sam, json={'counted_cash': 30000, 'cash_to_owner': 30000}).json
    assert closed['difference'] == 0 and closed['left_in_drawer'] == 0 and closed['cash_to_owner'] == 150000
    assert [d['phase'] for d in closed['cash_drops']] == ['during', 'close']
    # The next shift starts from the ₹0 left in the drawer.
    current = client.get('/api/cafe/1/shifts/current', headers=riya).json
    assert current['last_closed']['left_in_drawer'] == 0
    second = client.post('/api/cafe/1/shifts/open', headers=riya, json={'opening_cash': 0}).json
    assert second['opening_difference'] == 0


def test_cash_needs_an_open_shift_but_upi_does_not(env):
    e = env; setup(e); client = e.app.test_client()
    sam = auth(token(e, '1', 'Sam'))
    cash = client.post('/api/cafe/1/wallets/1/topups', headers=sam, json={'amount': 1000, 'method': 'cash', 'idempotency_key': 'noshift-cash'})
    assert cash.status_code == 409 and cash.json['code'] == 'shift_required'
    upi = client.post('/api/cafe/1/wallets/1/topups', headers=sam, json={'amount': 1000, 'method': 'cafe_upi', 'idempotency_key': 'noshift-upi'})
    assert upi.status_code == 200, upi.json
    with e.app.app_context():
        assert e.m.CafeLedger.query.filter_by(idempotency_key='noshift-upi').one().shift_id is None


def test_shift_at_matches_across_naive_and_aware_datetimes(env):
    """Shift columns may be timestamptz while report rows are naive UTC (and vice versa)."""
    import sys
    from datetime import timezone
    svc = sys.modules['app.services.cafe_shift_service']
    ist = timezone(timedelta(hours=5, minutes=30))
    base = datetime(2026, 12, 6, 6, 0)  # naive UTC
    aware_windows = [
        (base.replace(tzinfo=timezone.utc), (base + timedelta(hours=4)).replace(tzinfo=timezone.utc), 'a', 'Sam'),
        ((base + timedelta(hours=4)).replace(tzinfo=timezone.utc).astimezone(ist), None, 'b', 'Riya'),
    ]
    assert svc.shift_at(aware_windows, base + timedelta(hours=1))[:2] == ('a', 'Sam')
    assert svc.shift_at(aware_windows, base + timedelta(hours=4))[:2] == ('b', 'Riya')
    assert svc.shift_at(aware_windows, base - timedelta(minutes=1)) is None
    assert svc.shift_at(aware_windows, None) is None

    naive_windows = [(base, base + timedelta(hours=4), 'a', 'Sam'), (base + timedelta(hours=4), None, 'b', 'Riya')]
    # 07:00 UTC == 12:30 IST
    assert svc.shift_at(naive_windows, (base + timedelta(hours=1)).replace(tzinfo=timezone.utc).astimezone(ist))[:2] == ('a', 'Sam')
    assert svc.shift_at(naive_windows, (base + timedelta(hours=5)).replace(tzinfo=timezone.utc))[:2] == ('b', 'Riya')
    assert svc.naive_utc(datetime(2026, 12, 6, 12, 0, tzinfo=ist)) == datetime(2026, 12, 6, 6, 30)


def test_activity_of_one_shift_lists_only_that_shift(env):
    e = env; client = e.app.test_client()
    sam = auth(token(e, '1', 'Sam', 'owner'))
    with e.app.app_context():
        start = datetime(2026, 12, 30, 10, 0)
        shift = dict(vendor_id=1, actor_id='1', actor_name='Arun', opening_cash=0)
        e.db.session.add_all([
            e.m.CafeShift(id='first', opened_at=start, closed_at=start + timedelta(hours=2), **shift),
            e.m.CafeShift(id='second', opened_at=start + timedelta(hours=2), **shift)])
        for action, hours, details in [('before', -1, {}), ('menu.hidden', 1, {'item': 'Nimbus'}),
                                       ('shift.closed', 2.001, {'shift_id': 'first'}), ('menu.added', 3, {'item': 'Sprite'})]:
            e.db.session.add(e.m.CafeAudit(vendor_id=1, actor_id='1', actor_name='Arun', action=action, details=details,
                                           created_at=start + timedelta(hours=hours)))
        e.db.session.commit()
        listed = lambda shift_id: client.get(f'/api/cafe/1/activity?page=1&shift_id={shift_id}', headers=sam)
        assert [r['action'] for r in listed('first').json['items']] == ['shift.closed', 'menu.hidden']
        second = [r['action'] for r in listed('second').json['items']]
        assert 'menu.added' in second and 'shift.closed' not in second
        assert listed('missing').status_code == 404
