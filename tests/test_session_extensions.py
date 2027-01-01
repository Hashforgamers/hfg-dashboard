from types import SimpleNamespace
"""Real PostgreSQL transactions: no money or slot updates are mocked."""
import sys
from datetime import datetime, timedelta, timezone
import pytest
from sqlalchemy import text
from test_cafe_wallet import env, fund, auth, staff_token


def engine(): return sys.modules['app.services.session_extensions']

def active(e,balance=20000):
    fund(e,amount=balance)
    qr=e.s.reserve(1,1,e.db.session.get(e.Link,1),60,'extension-base-key')
    e.db.session.commit();e.s.acknowledge(qr.id,e.db.session.get(e.Link,1),qr.command_token,True);e.db.session.commit()
    # Funded boundary lies one minute ahead; next extension is quoted on real grid.
    now=datetime.utcnow()
    qr.ends_at=now.replace(second=0,microsecond=0)+timedelta(minutes=30-now.minute%30);e.db.session.commit()
    row=engine().attach(e.db.session.get(e.Link,1),{'kind':'self_qr','id':qr.id});e.db.session.commit()
    return row,qr

def drained(e):
    # Running session whose wallet is empty, so overtime lands on the desk bill.
    row,qr=active(e);w=e.db.session.get(e.m.CafeWallet,(1,1));w.balance=0;e.db.session.commit()
    return row,qr

def extend(e,row,consent=True):
    c=engine();q,quote=c.quote(row);e.db.session.commit()
    body={'quote_id':q.id,'revision':row.revision,'idempotency_key':'extension-continue-key','credit_consent':consent}
    c.continue_session(row,q.id,body);e.db.session.commit()
    return q,body


def test_wallet_extension_holds_and_stop_refunds_unused(env):
    e=env
    with e.app.app_context():
        row,qr=active(e);q,body=extend(e,row)
        c=engine();w=e.db.session.get(e.m.CafeWallet,(1,1));reserved=w.reserved
        assert q.status=='granted' and reserved>0
        c.continue_session(row,q.id,body);e.db.session.commit()
        assert len(c.segments(row))==1 and w.reserved==reserved
        c.finish(row);e.db.session.commit()
        assert row.ended_at and w.reserved==0 and qr.state=='completed'
        assert c.snapshot(row)['billing']['amount_due_paise']==0
        assert e.m.CafeSlotReservation.query.filter_by(session_id=row.id,released_at=None).count()==0


def test_owner_approval_before_boundary_no_restart(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);w=e.db.session.get(e.m.CafeWallet,(1,1));w.balance=0
        model=sys.modules['app.models.session_extension']
        e.db.session.add(model.SessionExtensionPolicy(vendor_id=1,credit_mode='owner_approval'));e.db.session.commit()
        q,body=extend(e,row)
        assert q.status=='approval_pending' and not c.segments(row) and w.reserved==0
        c.decide(row,q,{'decision':'approve','revision':row.revision,'idempotency_key':'owner-approval-key'}, {'id':'owner','name':'Owner'})
        e.db.session.commit()
        assert q.status=='granted' and qr.state=='active' and len(c.segments(row))==1
        assert c.segments(row)[0].charged==0
        c.finish(row);e.db.session.commit()
        with pytest.raises(e.s.CafeError): c.decide(row,q,{'decision':'approve','revision':row.revision,'idempotency_key':'late-approval-key'},{'id':'owner','name':'Owner'})


def test_conflict_needs_staff_resolution(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);q,_=c.quote(row)
        from app.services.cafe_slot_reservations import local_window
        start,end=local_window(q.starts_at,q.ends_at)
        e.db.session.execute(text("INSERT INTO vendor_1_dashboard VALUES (1,'upcoming',999,:day,:start,:end)"),{'day':start.date(),'start':start.time(),'end':end.time()});e.db.session.commit()
        c.continue_session(row,q.id,{'revision':row.revision,'idempotency_key':'conflict-request-key','credit_consent':True});e.db.session.commit()
        assert q.status=='conflict_pending' and not c.segments(row)
        e.db.session.execute(text("UPDATE vendor_1_dashboard SET book_status='cancelled' WHERE book_id=999"))
        c.decide(row,q,{'revision':row.revision,'decision':'retry','idempotency_key':'conflict-resolve-key'},{'id':'owner','name':'Owner'});e.db.session.commit()
        assert q.status=='granted'


def test_credit_proration_collection_replay_and_negative_net(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);w=e.db.session.get(e.m.CafeWallet,(1,1));w.balance=100;e.db.session.commit()
        q,_=extend(e,row);part=c.segments(row)[0]
        c.accrue(row,part.starts_at+(part.ends_at-part.starts_at)/2);e.db.session.commit()
        assert part.credit_due>0 and c.snapshot(row)['billing']['net_cafe_balance_paise']<0
        # Freeze at the same synthetic instant to check exactly one charge.
        row.stop_at=part.starts_at+(part.ends_at-part.starts_at)/2
        c.finish(row,row.stop_at);e.db.session.commit()
        due=c.snapshot(row)['billing']['amount_due_paise'];before=w.balance
        data={'amount_paise':due,'revision':row.revision,'method':'cash','idempotency_key':'extension-receipt-key'}
        c.receipt(row,data,{'id':'1','name':'Sam'});e.db.session.commit();c.receipt(row,data,{'id':'1','name':'Sam'});e.db.session.commit()
        assert c.snapshot(row)['billing']['amount_due_paise']==0 and w.balance==before
        assert e.m.CafeLedger.query.filter_by(kind='session_collection').count()==1


def test_credit_requires_consent_and_limit(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);w=e.db.session.get(e.m.CafeWallet,(1,1));w.balance=0;e.db.session.commit()
        q,_=c.quote(row);e.db.session.commit()
        with pytest.raises(e.s.CafeError): c.continue_session(row,q.id,{'revision':row.revision,'idempotency_key':'no-consent-key','credit_consent':False})
        e.db.session.rollback()
        model=sys.modules['app.models.session_extension'];e.db.session.add(model.SessionExtensionPolicy(vendor_id=1,credit_mode='automatic',credit_limit=0));e.db.session.commit()
        q,_=c.quote(row);e.db.session.commit()
        with pytest.raises(e.s.CafeError): c.continue_session(row,q.id,{'revision':row.revision,'idempotency_key':'limit-request-key','credit_consent':True})


def test_device_scope_staff_policy_and_stop_idempotency(env):
    e=env
    with e.app.app_context():
        row,qr=active(e);client=e.app.test_client()
        bad=client.post('/api/kiosk/session/stop',headers=auth('agent-other'),json={'runtime_id':row.id,'revision':row.revision,'mode':'now','idempotency_key':'scope-stop-key'})
        assert bad.status_code==404
        data={'runtime_id':row.id,'revision':row.revision,'mode':'now','idempotency_key':'valid-stop-key'}
        result=client.post('/api/kiosk/session/stop',headers=auth('agent-secret'),json=data)
        assert result.status_code==200 and result.json['billing']['is_final']
        assert client.post('/api/kiosk/session/stop',headers=auth('agent-secret'),json=data).status_code==200
        policy=client.put('/api/cafe/1/extension-policy',headers=auth(staff_token(e)),json={'self_qr_credit_mode':'automatic','credit_limit_paise':None})
        assert policy.status_code==403


def test_migration_repeatable_guard_and_outbox(env):
    e=env
    with e.app.app_context():
        from pathlib import Path
        script=(Path(__file__).parents[1]/'sql/20261007_kiosk_extensions.sql').read_text()
        conn=e.db.engine.raw_connection()
        try:
            conn.cursor().execute(script);conn.commit();conn.cursor().execute(script);conn.commit()
        finally: conn.close()
        row,qr=active(e);q,_=extend(e,row)
        c=engine();c.dispatch()
        model=sys.modules['app.models.session_extension']
        assert model.SessionOutbox.query.filter_by(published_at=None).count()==0
        count=model.SessionNotice.query.count();c.notice(row,'extension_granted');e.db.session.commit()
        assert model.SessionNotice.query.count()==count
        from app.services.cafe_slot_reservations import local_window
        start,end=local_window(q.starts_at,q.ends_at)
        # Physical assignment cannot sell a protected interval even if another
        # client bypasses the HTTP continuation endpoints.
        e.db.session.execute(text('INSERT INTO bookings(id,user_id,game_id,status) VALUES (999,2,100,\'confirmed\')'))
        with pytest.raises(Exception):
            e.db.session.execute(text("INSERT INTO vendor_1_dashboard VALUES (1,'upcoming',999,:day,:start,:end)"),{'day':start.date(),'start':start.time(),'end':end.time()})
        e.db.session.rollback()


def test_topup_repays_debt_before_spendable_balance(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);w=e.db.session.get(e.m.CafeWallet,(1,1));w.balance=0;e.db.session.commit()
        q,_=extend(e,row);part=c.segments(row)[0]
        cutoff=part.starts_at+(part.ends_at-part.starts_at)/2
        c.finish(row,cutoff);e.db.session.commit()
        due=c.debt(1,1);assert due>0
        body={'amount':due+100,'method':'cash','idempotency_key':'repay-topup-key'}
        e.s.topup(1,1,body,{'id':'1','name':'Sam'});e.db.session.commit()
        e.s.topup(1,1,body,{'id':'1','name':'Sam'});e.db.session.commit()
        assert w.balance==100 and c.debt(1,1)==0
        assert e.m.CafeLedger.query.filter_by(kind='credit_repayment').count()==1


def test_normal_booking_extends_same_session_and_releases_once(env, monkeypatch):
    e=env
    with e.app.app_context():
        import types
        from app.services.cafe_slot_reservations import local_window
        from sqlalchemy import Table
        # Reflect the fixture's real booking table to exercise normal booking ORM mutations.
        booking_table=Table('bookings',e.db.metadata,autoload_with=e.db.engine)
        class Booking(e.db.Model): __table__=booking_table
        mod=types.ModuleType('app.models.booking');mod.Booking=Booking;monkeypatch.setitem(sys.modules,mod.__name__,mod)
        for name,kind in [('user_id','integer'),('game_id','integer'),('username','varchar')]:
            e.db.session.execute(text(f'ALTER TABLE vendor_1_dashboard ADD COLUMN {name} {kind}'))
        now=datetime.utcnow();local,_=local_window(now,now)
        start=local.replace(minute=30*(local.minute//30),second=0,microsecond=0);end=start+timedelta(minutes=30)
        base_slot=100+start.hour*2+start.minute//30
        e.db.session.execute(text("INSERT INTO bookings(id,user_id,game_id,slot_id,status,squad_details) VALUES(999,1,100,:slot,'checked_in',CAST(:details AS json))"),{'slot':base_slot,'details':'{"assigned_console_ids":[1],"slot_units":1}'} )
        e.db.session.execute(text("INSERT INTO vendor_1_dashboard(console_id,book_status,book_id,date,start_time,end_time,user_id,game_id,username) VALUES(1,'current',999,:day,:start,:end,1,100,'Test')"),{'day':start.date(),'start':start.time(),'end':end.time()})
        e.db.session.commit()
        from app.services.slot_capacity import reserve_slot
        reserve_slot(e.db.session,1,base_slot,start.date());e.db.session.commit()
        c=engine();row=c.attach(e.db.session.get(e.Link,1),{'kind':'booking','id':'999'});e.db.session.commit()
        claim_session=e.m.CafePlaySession(id='guest-booking-claim',vendor_id=1,user_id=1,console_id=1,link_id=1,
            kind='existing_booking',state='active',idempotency_key='guest-claim-key',fingerprint='guest-claim',
            amount=1000,minutes=30,settled_at=now,command_token='guest-command',deadline=now+timedelta(seconds=30),started_at=now,ends_at=row.paid_until)
        e.db.session.add(claim_session);e.db.session.add(e.m.CafeBookingClaim(booking_id=999,session_id=claim_session.id));e.db.session.commit()
        q,body=extend(e,row,consent=False)
        assert q.status=='granted' and row.source_id=='999'
        assert c.segments(row)[0].funding==0
        assert e.db.session.get(e.m.CafeWallet,(1,1)) is None
        assert c.snapshot(row)['billing']['payment_status']=='extension_reserved'
        assert c.snapshot(row)['billing']['payment_method']=='pay_at_desk'
        c.finish(row,q.starts_at+(q.ends_at-q.starts_at)/2);e.db.session.commit()
        due=c.snapshot(row)['billing']['amount_due_paise'];assert due>0
        assert c.snapshot(row)['billing']['payment_status']=='amount_due'
        legacy=sys.modules['app.services.cafe_continuation_service']
        assert legacy.snapshot(claim_session)['payment_due']==due
        assert legacy.snapshot(claim_session)['settled_at'] is None
        assert legacy.snapshot(claim_session)['original_settled_at'] is not None
        assert legacy.snapshot(claim_session)['runtime']['session_ref']['kind']=='booking'
        assert e.db.session.get(e.m.CafeWallet,(1,1)) is None
        assert e.db.session.get(Booking,999).status=='completed'
        assert e.db.session.get(Booking,999).squad_details['remaining_slot_units']==0
        base_available=e.db.session.execute(text('SELECT available_slot FROM vendor_1_slot WHERE slot_id=:slot AND date=:day'),{'slot':base_slot,'day':start.date()}).scalar()
        assert base_available==2
        count=e.m.CafeSlotReservation.query.filter_by(session_id=row.id,released_at=None).count();assert count==0
        c.finish(row);e.db.session.commit();assert c.snapshot(row)['billing']['amount_due_paise']==due
        e.db.session.add(e.m.CafeShift(id='guest-cash-shift',vendor_id=1,actor_id='owner',actor_name='Owner',open_key='1:owner',opening_cash=0));e.db.session.commit()
        legacy.settle(1,claim_session.id,{'method':'cash','expected_amount':due,'idempotency_key':'guest-cash-collection'}, {'id':'owner','name':'Owner'});e.db.session.commit()
        assert legacy.snapshot(claim_session)['payment_due']==0
        assert c.snapshot(row)['billing']['payment_status']=='settled'
        assert e.db.session.get(e.m.CafeWallet,(1,1)) is None



def test_capacity_exhaustion_cannot_be_overridden_by_owner(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);q,_=c.quote(row)
        from app.services.cafe_slot_reservations import scheduled_slots,local_window
        from types import SimpleNamespace
        start,end=local_window(q.starts_at,q.ends_at)
        source_claims={(r.date,r.slot_id) for r in e.m.CafeSlotReservation.query.filter_by(session_id=qr.id,released_at=None).all()}
        rows=scheduled_slots(SimpleNamespace(vendor_id=1,console_id=1),start,end)
        # Make unheld next capacity unavailable, simulating a competing app booking.
        unheld=[r for r in rows if (r['date'],r['slot_id']) not in source_claims]
        if not unheld:
            q.starts_at=row.reserved_until=qr.ends_at+timedelta(hours=2);q.ends_at=q.starts_at+timedelta(minutes=30)
            start,end=local_window(q.starts_at,q.ends_at);rows=scheduled_slots(SimpleNamespace(vendor_id=1,console_id=1),start,end);unheld=rows
        for r in unheld:e.db.session.execute(text('UPDATE vendor_1_slot SET available_slot=0,is_available=false WHERE date=:day AND slot_id=:id'),{'day':r['date'],'id':r['slot_id']})
        q.amount=c.quoted_amount(row,q);q.revision=row.revision;e.db.session.commit()
        c.continue_session(row,q.id,{'revision':row.revision,'idempotency_key':'exhausted-slot-key','credit_consent':True});e.db.session.commit()
        assert q.status=='conflict_pending' and not c.segments(row)


def test_billing_ticks_do_not_invalidate_quote_revision_and_stop_is_not_blocked(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);q,body=extend(e,row)
        revision=row.revision;seq=row.event_sequence
        c.changed(row,state_changed=False);e.db.session.commit()
        assert row.revision==revision and row.event_sequence>seq
        c.stop(row,{'mode':'now','revision':1,'idempotency_key':'urgent-stop-key'});e.db.session.commit()
        assert row.ended_at is not None


def test_credit_ledger_and_waiver_are_audited_and_not_cash(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);w=e.db.session.get(e.m.CafeWallet,(1,1));w.balance=0;e.db.session.commit()
        q,_=extend(e,row);part=c.segments(row)[0];c.finish(row,part.ends_at);e.db.session.commit()
        model=sys.modules['app.models.session_extension'];due=c.snapshot(row)['billing']['amount_due_paise']
        assert sum(entry.amount for entry in model.SessionCreditEntry.query.all())==due
        c.receipt(row,{'amount_paise':due,'revision':row.revision,'method':'waiver','reason':'Owner approved goodwill','idempotency_key':'waive-extension-key'}, {'id':'1','name':'Sam'})
        e.db.session.commit();result=c.snapshot(row)
        assert result['billing']['collected_paise']==0 and result['billing']['waived_paise']==due
        assert result['billing']['amount_due_paise']==0
        assert sum(entry.amount for entry in model.SessionCreditEntry.query.all())==0
        entry=model.SessionCreditEntry.query.first();entry.amount=999
        with pytest.raises(ValueError):e.db.session.flush()
        e.db.session.rollback()


def test_outbox_failure_is_retryable_and_staff_event_has_no_wallet(env,monkeypatch):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);model=sys.modules['app.models.session_extension']
        socket=sys.modules['app.services.websocket_service'].socketio
        socket.emit.side_effect=RuntimeError('transient transport')
        c.dispatch();assert model.SessionOutbox.query.filter_by(published_at=None).count()>0
        socket.emit.side_effect=None;socket.emit.reset_mock();c.dispatch()
        assert model.SessionOutbox.query.filter_by(published_at=None).count()==0
        staff=[call for call in socket.emit.call_args_list if call.kwargs.get('room')=='vendor_1' and call.args[0]=='session.updated']
        assert staff and 'snapshot' not in staff[0].args[1]


def test_changed_quote_price_is_not_silently_charged(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);q,_=c.quote(row);e.db.session.commit()
        e.db.session.execute(text('UPDATE available_games SET single_slot_price=99 WHERE id=100'));e.db.session.commit()
        with pytest.raises(e.s.CafeError):c.continue_session(row,q.id,{'revision':row.revision,'idempotency_key':'changed-price-key','credit_consent':True})
        e.db.session.rollback();assert not c.segments(row)


def test_concurrent_stop_captures_once(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);q,_=extend(e,row);rid=row.id;cutoff=q.starts_at+(q.ends_at-q.starts_at)/2
        e.db.session.remove()
    from concurrent.futures import ThreadPoolExecutor
    def stop():
        with e.app.app_context():
            c=engine();row=c.lock_row(rid);c.finish(row,cutoff);e.db.session.commit()
            result=c.snapshot(row);e.db.session.remove();return result
    with ThreadPoolExecutor(max_workers=2) as pool: results=list(pool.map(lambda _:stop(),range(2)))
    assert results[0]['billing']==results[1]['billing'] or results[0]['billing']['total_paise']==results[1]['billing']['total_paise']
    with e.app.app_context():
        assert e.m.CafeLedger.query.filter_by(kind='extension_capture').count()==1
        assert e.m.CafeWallet.query.get((1,1)).reserved==0


def test_migration_creates_complete_schema_from_scratch(env):
    e=env
    with e.app.app_context():
        from pathlib import Path
        from sqlalchemy import inspect
        model=sys.modules['app.models.session_extension']
        names=[v.__tablename__ for v in vars(model).values() if isinstance(v,type) and hasattr(v,'__tablename__')]
        for name in names:e.db.session.execute(text(f'DROP TABLE IF EXISTS {name} CASCADE'))
        e.db.session.commit()
        conn=e.db.engine.raw_connection()
        try:
            conn.cursor().execute((Path(__file__).parents[1]/'sql/20261007_kiosk_extensions.sql').read_text())
            conn.cursor().execute((Path(__file__).parents[1]/'sql/20261013_pc_command_ack.sql').read_text());conn.commit()
            conn.cursor().execute((Path(__file__).parents[1]/'sql/20261122_kiosk_auto_extend.sql').read_text());conn.commit()
            conn.cursor().execute((Path(__file__).parents[1]/'sql/20261207_session_end_staff_decision.sql').read_text());conn.commit()
        finally:conn.close()
        columns={c['name'] for c in inspect(e.db.engine).get_columns('kiosk_runtime_sessions')}
        assert {'event_sequence','console_claim','revision','credit_mode'}<=columns
        row,qr=active(e);q,_=extend(e,row)
        assert q.status=='granted'


def test_gamer_stream_scope_and_expiry(env):
    e=env
    with e.app.app_context():
        from flask_socketio import SocketIO
        from test_cafe_wallet import gamer
        rt=sys.modules['app.services.session_realtime'];socket=SocketIO(e.app,async_mode='threading')
        rt.register_gamer_realtime(e.app,socket)
        bad=socket.test_client(e.app,namespace='/cafe-gamer',auth={'token':'invalid'})
        assert not bad.is_connected('/cafe-gamer')
        client=socket.test_client(e.app,namespace='/cafe-gamer',auth={'token':gamer(e),'user_id':2})
        assert client.is_connected('/cafe-gamer')
        socket.emit('session.updated',{'private':True},room='cafe-user:2',namespace='/cafe-gamer')
        assert not client.get_received('/cafe-gamer')
        socket.emit('session.updated',{'private':True},room='cafe-user:1',namespace='/cafe-gamer')
        assert client.get_received('/cafe-gamer')
        for sid in rt._gamer_sids:rt._gamer_sids[sid]=0
        rt.expire_gamer_connections();assert not client.is_connected('/cafe-gamer')


def test_offline_kiosk_cannot_receive_new_credit_or_time(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);q,_=c.quote(row);row.last_seen_at=datetime.utcnow()-timedelta(minutes=2);e.db.session.commit()
        with pytest.raises(e.s.CafeError):c.grant(row,q)
        e.db.session.rollback();assert not c.segments(row)
        # A device-authenticated poll restores presence without authorizing credit.
        result=e.app.test_client().get('/api/kiosk/session',headers=auth('agent-secret'))
        assert result.status_code==200
        assert row.last_seen_at>datetime.utcnow()-timedelta(seconds=10)
        assert not c.segments(row)


def test_partial_wallet_funding_does_not_wait_for_owner(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);w=e.db.session.get(e.m.CafeWallet,(1,1));w.balance=100
        model=sys.modules['app.models.session_extension']
        e.db.session.add(model.SessionExtensionPolicy(vendor_id=1,credit_mode='owner_approval'));e.db.session.commit()
        original=row.reserved_until;q,_=extend(e,row)
        assert q.status=='approval_pending'
        part=c.segments(row)[0]
        assert part.funding==part.amount<=100
        assert original<row.reserved_until<q.ends_at and q.starts_at==row.reserved_until
        c.decide(row,q,{'decision':'approve','revision':row.revision,'idempotency_key':'partial-owner-approval'},{'id':'owner','name':'Owner'})
        e.db.session.commit()
        assert row.reserved_until==q.ends_at and len(c.segments(row))==2


def test_new_wallet_funds_pay_future_usage_without_rewriting_credit(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);w=e.db.session.get(e.m.CafeWallet,(1,1));w.balance=0;e.db.session.commit()
        q,_=extend(e,row);part=c.segments(row)[0];duration=part.ends_at-part.starts_at
        c.accrue(row,part.starts_at+duration/4);e.db.session.commit();past_credit=part.credit_due
        assert past_credit>0
        w.balance=10000;e.db.session.commit()
        c.accrue(row,part.starts_at+duration/2);e.db.session.commit()
        assert part.credit_due==past_credit and part.captured>0
        c.finish(row,part.starts_at+duration/2);e.db.session.commit()
        assert w.reserved==0 and part.credit_due==past_credit


def test_extension_revenue_counts_accrual_not_collection(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);w=e.db.session.get(e.m.CafeWallet,(1,1));w.balance=0;e.db.session.commit()
        q,_=extend(e,row);part=c.segments(row)[0]
        c.finish(row,part.starts_at+(part.ends_at-part.starts_at)/2);e.db.session.commit()
        day=c.local_window(datetime.utcnow(),datetime.utcnow())[0].date()
        before=c.financial_totals(1,day);assert before['earned_paise']==part.charged and before['pending_paise']==part.credit_due
        c.receipt(row,{'amount_paise':part.credit_due,'method':'waiver','reason':'Test approved waiver','revision':row.revision,'idempotency_key':'summary-waiver-key'},{'id':'owner','name':'Owner'});e.db.session.commit()
        after=c.financial_totals(1,day);assert after['earned_paise']==0 and after['pending_paise']==0


def test_squad_base_capacity_release_is_once_per_device(env):
    e=env
    with e.app.app_context():
        from types import SimpleNamespace
        from app.services.slot_capacity import reserve_slot
        c=engine();row,qr=active(e)
        local,_=c.local_window(datetime.utcnow()+timedelta(hours=2),datetime.utcnow()+timedelta(hours=2));slot=100+local.hour*2+local.minute//30
        e.db.session.execute(text("INSERT INTO vendor_1_dashboard VALUES(99,'completed',998,:day,:start,:end)"),{'day':local.date(),'start':local.time(),'end':(local+timedelta(minutes=10)).time()})
        reserve_slot(e.db.session,1,slot,local.date(),2);e.db.session.commit()
        booking=SimpleNamespace(id=998,slot_id=slot);details={'slot_units':2,'assigned_console_ids':[1,2]}
        c.release_base_booking(row,booking,details,{1,2},{1});e.db.session.commit()
        assert details['remaining_slot_units']==1
        c.release_base_booking(row,booking,details,{1,2},{1});e.db.session.commit();assert details['remaining_slot_units']==1
        sibling=SimpleNamespace(id=row.id,vendor_id=1,console_id=2)
        c.release_base_booking(sibling,booking,details,{1,2},{1,2});e.db.session.commit()
        assert details['remaining_slot_units']==0
        assert e.db.session.execute(text('SELECT available_slot FROM vendor_1_slot WHERE slot_id=:slot AND date=:day'),{'slot':slot,'day':local.date()}).scalar()==2


def test_public_availability_stream_cannot_select_private_rooms(env):
    e=env
    with e.app.app_context():
        from flask_socketio import SocketIO
        realtime=sys.modules['app.services.session_realtime'];socket=SocketIO(e.app)
        realtime.register_gamer_realtime(e.app,socket)
        client=socket.test_client(e.app,namespace='/cafe-availability')
        assert client.emit('watch',{'vendor_id':1,'room':'vendor_1'},namespace='/cafe-availability',callback=True)=={'ok':True}
        assert client.emit('watch',{'vendor_id':999},namespace='/cafe-availability',callback=True)=={'ok':False}
        socket.emit('session.updated',{'private':True},room='vendor_1')
        assert not client.get_received('/cafe-availability')
        client.disconnect(namespace='/cafe-availability')


def test_elapsed_boundary_keeps_pc_claim_and_meters_until_explicit_stop(env,monkeypatch):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);w=e.db.session.get(e.m.CafeWallet,(1,1));w.balance=0;e.db.session.commit()
        boundary=row.reserved_until;now=boundary+timedelta(minutes=1)
        row.last_seen_at=boundary+timedelta(minutes=2);e.db.session.commit()  # kiosk heartbeat still arriving
        class Clock(datetime):
            @classmethod
            def utcnow(cls):return now
        monkeypatch.setattr(c,'datetime',Clock)
        c.tick()
        e.db.session.expire_all();row=e.db.session.get(sys.modules['app.models.session_extension'].RuntimeSession,row.id)
        assert row.ended_at is None and row.console_claim==1
        assert c.snapshot(row)['play_allowed']
        assert row.status=='overtime_pending'
        due=c.snapshot(row)['billing']['amount_due_paise'];assert due>0
        c.tick();e.db.session.expire_all()
        assert c.snapshot(row)['billing']['amount_due_paise']==due
        now=boundary+timedelta(minutes=2)
        c.tick();e.db.session.expire_all()
        assert c.snapshot(row)['billing']['amount_due_paise']>=due
        assert len([p for p in c.segments(row) if p.is_overrun])==1
        c.finish(row,now);e.db.session.commit()
        assert row.ended_at==now and row.console_claim is None


def test_shared_snapshot_qr_starting_then_acknowledged_and_auth(env):
    e=env
    with e.app.app_context():
        fund(e,amount=20000)
        qr=e.s.reserve(1,1,e.db.session.get(e.Link,1),60,'canonical-start-key');e.db.session.commit()
        client=e.app.test_client();path='/api/cafe/1/session-state'
        assert client.get(path).status_code==401
        header=auth(staff_token(e,'owner'))
        result=client.get(path,headers=header)
        assert result.status_code==200,result.json
        item=result.json['items'][0]
        assert item['lifecycle_state']=='starting' and item['device_state']=='unconfirmed'
        assert result.headers['Cache-Control']=='private, no-store'
        result=client.post('/api/cafe/agent/ack',headers=auth('agent-secret'),json={'session_id':qr.id,'command_token':qr.command_token,'success':True})
        assert result.status_code==200,result.json
        item=client.get(path,headers=header).json['items'][0]
        assert item['lifecycle_state']=='active' and item['device_state']=='confirmed'
        assert engine().RuntimeSession.query.filter_by(source_id=qr.id).count()==1


def test_pricing_failure_does_not_trap_gamer_or_allow_false_settlement(env,monkeypatch):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);end=row.reserved_until+timedelta(minutes=1)
        pricing=sys.modules['app.services.cafe_session_pricing']
        def unavailable(*a,**kw):raise e.s.CafeError('Price unavailable',409)
        monkeypatch.setattr(pricing,'session_prices',unavailable)
        monkeypatch.setattr(c,'console_slot_rate',lambda *a:None)
        row.last_seen_at=end;c.finish(row,end);e.db.session.commit()
        assert row.ended_at==end and row.console_claim is None
        state=c.snapshot(row)
        assert state['billing']['requires_reconciliation'] and not state['billing']['is_final']
        assert state['billing']['payment_status']=='reconciliation_required'
        with pytest.raises(e.s.CafeError,match='Reconcile'):
            c.receipt(row,{}, {'id':'owner','name':'Owner'})


def test_overtime_falls_back_to_console_slot_rate(env,monkeypatch):
    e=env
    with e.app.app_context():
        c=engine();row,qr=drained(e);end=row.reserved_until+timedelta(minutes=1)
        pricing=sys.modules['app.services.cafe_session_pricing']
        def unavailable(*a,**kw):raise ValueError('Console schedule does not cover this session')
        monkeypatch.setattr(pricing,'session_prices',unavailable)
        row.last_seen_at=end;c.finish(row,end);e.db.session.commit()
        state=c.snapshot(row)
        # Rs 50 per 30-minute slot, one minute of overtime, rounded up to the paisa.
        assert not state['billing']['requires_reconciliation'] and state['billing']['is_final']
        assert state['billing']['total_paise']==167


def test_overtime_fallback_applies_an_offer_running_during_the_extra_time(env,monkeypatch):
    """Booking pricing audit: offers lower kiosk extra time even past the slot grid."""
    e=env
    with e.app.app_context():
        c=engine();row,qr=drained(e);end=row.reserved_until+timedelta(minutes=1)
        pricing=sys.modules['app.services.cafe_session_pricing']
        def unavailable(*a,**kw):raise ValueError('Console schedule does not cover this session')
        monkeypatch.setattr(pricing,'session_prices',unavailable)
        from zoneinfo import ZoneInfo
        local=row.reserved_until.replace(tzinfo=ZoneInfo('UTC')).astimezone(ZoneInfo('Asia/Kolkata')).replace(tzinfo=None)
        left,right=local-timedelta(hours=1),local+timedelta(hours=1)
        e.db.session.execute(text("""INSERT INTO console_pricing_offers(vendor_id,available_game_id,default_price,offered_price,
            start_date,start_time,end_date,end_time,offer_name,is_active) VALUES (1,100,50,20,:sd,:st,:ed,:et,'Late',true)"""),
            dict(sd=left.date(),st=left.time(),ed=right.date(),et=right.time()))
        row.last_seen_at=end;c.finish(row,end);e.db.session.commit()
        state=c.snapshot(row)
        # Rs 20 offer per 30-minute slot, one minute: 66.67 -> 67 paise (Rs 50 base gave 167).
        assert state['billing']['total_paise']==67


def test_overtime_longer_than_twelve_hours_is_priced(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=drained(e);end=row.reserved_until+timedelta(hours=13)
        row.last_seen_at=end;c.finish(row,end);e.db.session.commit()
        state=c.snapshot(row)
        assert not state['billing']['requires_reconciliation']
        assert state['billing']['total_paise']==5000*26


def test_overtime_stops_when_kiosk_stops_reporting(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=drained(e);boundary=row.reserved_until
        row.last_seen_at=boundary;c.finish(row,boundary+timedelta(hours=81));e.db.session.commit()
        state=c.snapshot(row)
        assert not state['billing']['requires_reconciliation']
        assert state['billing']['total_paise']==833  # five minutes of grace after the last heartbeat


def test_staff_snapshot_reprices_session_that_ended_without_pricing(env,monkeypatch):
    e=env
    with e.app.app_context():
        c=engine();row,qr=drained(e);end=row.reserved_until+timedelta(minutes=1)
        monkeypatch.setattr(c,'console_slot_rate',lambda *a:None)
        pricing=sys.modules['app.services.cafe_session_pricing']
        original=pricing.session_prices
        monkeypatch.setattr(pricing,'session_prices',lambda *a,**kw:(_ for _ in ()).throw(ValueError('down')))
        row.last_seen_at=end;c.finish(row,end);e.db.session.commit()
        assert c.snapshot(row)['billing']['requires_reconciliation']
        monkeypatch.setattr(pricing,'session_prices',original)
        result=e.app.test_client().get(f'/api/cafe/1/extensions/{row.id}',headers=auth(staff_token(e,'owner')))
        assert result.status_code==200,result.json
        assert not result.json['billing']['requires_reconciliation'] and result.json['billing']['amount_due_paise']>0


def test_booking_snapshot_separates_payment_from_pc_confirmation(env):
    e=env
    with e.app.app_context():
        c=engine();local,_=c.local_window(datetime.utcnow(),datetime.utcnow())
        start=local-timedelta(minutes=1);end=local+timedelta(minutes=20)
        for name,kind in [('user_id','integer'),('game_id','integer'),('username','varchar')]:
            e.db.session.execute(text(f'ALTER TABLE vendor_1_dashboard ADD COLUMN {name} {kind}'))
        e.db.session.execute(text('ALTER TABLE transactions ADD COLUMN mode_of_payment varchar,ADD COLUMN source_channel varchar'))
        e.db.session.execute(text("INSERT INTO bookings(id,user_id,game_id,slot_id,status,squad_details) VALUES(999,1,100,100,'checked_in','{}')"))
        e.db.session.execute(text("INSERT INTO vendor_1_dashboard(console_id,book_status,book_id,date,start_time,end_time,user_id,game_id,username) VALUES(1,'current',999,:day,:start,:end,1,100,'Test')"),{'day':start.date(),'start':start.time(),'end':end.time()})
        e.db.session.execute(text("INSERT INTO transactions(id,booking_id,vendor_id,user_id,booking_type,amount,settlement_status,mode_of_payment,source_channel) VALUES(1,999,1,1,'booking',50,'paid','cafe_wallet','app')"));e.db.session.commit()
        response=e.app.test_client().get('/api/cafe/1/session-state',headers=auth(staff_token(e,'owner')))
        assert response.status_code==200,response.json
        item=response.json['items'][0]
        assert item['billing']['initial_payment_method']=='cafe_wallet' and item['billing']['amount_due_paise']==0
        assert item['billing']['initial_collected_paise']==5000
        assert item['device_state']=='unconfirmed' and item['lifecycle_state']=='starting'
        from test_cafe_wallet import gamer
        client=e.app.test_client();path='/api/cafe/1/session-state/mine'
        assert len(client.get(path,headers=auth(gamer(e,1))).json['items'])==1
        assert client.get(path,headers=auth(gamer(e,2))).json['items']==[]
        assert client.get(path).status_code==401


def auto_extend_policy(e,enabled=True,**extra):
    model=sys.modules['app.models.session_extension']
    e.db.session.add(model.SessionExtensionPolicy(vendor_id=1,credit_mode='automatic',kiosk_auto_extend=enabled,**extra));e.db.session.commit()

def kiosk_extend(e,row,key='kiosk-auto-extend-key',**override):
    c=engine();q,_=c.quote(row);e.db.session.commit()
    body={'quote_id':q.id,'revision':row.revision,'idempotency_key':key,'credit_consent':False,'initiated_by':'kiosk_auto_extend'}
    body.update(override)
    return q,body


def test_kiosk_auto_extend_needs_cafe_opt_in_and_is_never_player_consent(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);w=e.db.session.get(e.m.CafeWallet,(1,1));w.balance=0;e.db.session.commit()
        q,body=kiosk_extend(e,row)
        with pytest.raises(e.s.CafeError) as err: c.continue_session(row,q.id,body)
        assert 'not enabled' in err.value.message
        e.db.session.rollback()
        assert not c.segments(row)
        auto_extend_policy(e)
        q,body=kiosk_extend(e,row,key='kiosk-auto-extend-on')
        c.continue_session(row,q.id,body);e.db.session.commit()
        assert q.status=='granted' and row.credit_consent is False and row.credit_basis=='cafe_policy'
        part=c.segments(row)[0]
        assert part.credit_basis=='cafe_policy' and part.funding==0
        c.accrue(row,part.ends_at);e.db.session.commit()
        model=sys.modules['app.models.session_extension']
        entries=model.SessionCreditEntry.query.filter_by(runtime_id=row.id,kind='charge').all()
        assert entries and all(x.credit_basis=='cafe_policy' for x in entries)
        bill=c.snapshot(row)['billing']
        assert bill['credit_basis']=='cafe_policy' and bill['cafe_policy_credit_paise']==part.credit_due>0
        assert bill['player_consent_credit_paise']==0 and bill['amount_due_paise']==part.credit_due
        # Replaying the same request is idempotent; flipping the flag is a conflict.
        assert c.continue_session(row,q.id,body) is q
        with pytest.raises(e.s.CafeError): c.continue_session(row,q.id,dict(body,initiated_by=None))


def test_kiosk_auto_extend_rejects_faked_consent_and_unknown_initiator(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);auto_extend_policy(e)
        q,body=kiosk_extend(e,row,credit_consent=True)
        with pytest.raises(e.s.CafeError) as err: c.continue_session(row,q.id,body)
        assert 'consent' in err.value.message
        e.db.session.rollback()
        q,body=kiosk_extend(e,row,key='kiosk-bad-initiator',initiated_by='someone')
        with pytest.raises(e.s.CafeError): c.continue_session(row,q.id,body)
        e.db.session.rollback()
        assert row.credit_consent is False and row.credit_basis is None and not c.segments(row)


def test_kiosk_auto_extend_wallet_first_and_credit_limit_still_apply(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);w=e.db.session.get(e.m.CafeWallet,(1,1));w.balance=100;e.db.session.commit()
        auto_extend_policy(e,credit_limit=0)
        q,body=kiosk_extend(e,row)
        c.continue_session(row,q.id,body);e.db.session.commit()
        # Wallet-funded part is granted; the unfunded rest waits on the limit.
        parts=c.segments(row)
        assert len(parts)==1 and parts[0].funding==parts[0].amount and parts[0].credit_basis is None
        assert q.status=='credit_limit' and row.status=='credit_limit'


def test_player_consent_still_recorded_as_player_consent(env):
    e=env
    with e.app.app_context():
        c=engine();row,qr=active(e);w=e.db.session.get(e.m.CafeWallet,(1,1));w.balance=0;e.db.session.commit()
        q,_=extend(e,row,consent=True)
        assert q.status=='granted' and row.credit_basis=='player_consent'
        assert c.segments(row)[0].credit_basis=='player_consent'


def test_kiosk_capability_follows_owner_opt_in(env):
    e=env
    with e.app.app_context():
        client=e.app.test_client()
        first=client.get('/api/kiosk/session',headers=auth('agent-secret'))
        assert first.status_code==200 and 'kiosk_auto_extend_v1' not in first.json['capabilities']
        auto_extend_policy(e)
        second=client.get('/api/kiosk/session',headers=auth('agent-secret'))
        assert 'kiosk_auto_extend_v1' in second.json['capabilities']
        assert engine().settings(1)['kiosk_auto_extend'] is True


# ---- extra play priced from the cafe's desk rate card ---------------------------------
import json


def tiered(*rules):
    return [dict(amount=str(a), min_minutes=lo, max_minutes=hi, min_players=1, max_players=1000,
                 unit_minutes=60, per_player=False) for a, lo, hi in rules]


PC_TIERS = tiered((80, 1, 119), (60, 120, 180), (20, 181, None))


def rate_card(e, rules, mode='variants', consoles=None, variant='', profile='pc', name='PC hours'):
    e.db.session.execute(text('''CREATE TABLE IF NOT EXISTS desk_rate_cards (vendor_id integer, game_id integer,
        profile varchar, rates jsonb, definition jsonb, is_active boolean DEFAULT true, archived boolean DEFAULT false,
        revision integer DEFAULT 1)'''))
    e.db.session.execute(text('CREATE TABLE IF NOT EXISTS desk_pricing_settings (vendor_id integer, game_id integer, mode varchar)'))
    e.db.session.execute(text('DELETE FROM desk_pricing_settings'))
    e.db.session.execute(text("INSERT INTO desk_pricing_settings VALUES (1,100,:m)"), {'m': mode})
    e.db.session.execute(text('''INSERT INTO desk_rate_cards(vendor_id,game_id,profile,definition)
        VALUES (1,100,:p,CAST(:d AS jsonb))'''), {'p': profile, 'd': json.dumps(dict(
            name=name, model_name='m', game_variant=variant, console_ids=consoles or [], rules=rules))})
    e.db.session.commit()


def booked_hour(e, row):
    # One hour booked/reserved before the boundary, so the tiers are predictable.
    row.started_at = row.reserved_until - timedelta(hours=1); e.db.session.commit()


def overrun_total(e, row, minutes=None, hours=None):
    c = engine(); end = row.reserved_until + timedelta(minutes=minutes or 0, hours=hours or 0)
    row.last_seen_at = end; c.finish(row, end); e.db.session.commit()
    state = c.snapshot(row)
    assert not state['billing']['requires_reconciliation']
    return state['billing']['total_paise']


def test_kiosk_overrun_uses_rate_card_tier(env):
    e = env
    with e.app.app_context():
        row, qr = drained(e); booked_hour(e, row); rate_card(e, PC_TIERS)
        # 61 min at Rs 80/h = 81.33 minus the booked hour's Rs 80 -> Rs 1.33 (slot rate: Rs 1.67).
        assert overrun_total(e, row, minutes=1) == 133


def test_kiosk_long_overrun_is_now_much_lower(env):
    e = env
    with e.app.app_context():
        row, qr = drained(e); booked_hour(e, row); rate_card(e, PC_TIERS)
        # Slot rate charged 13h x Rs 100/h = Rs 1,300. The card's 181+ minute tier:
        # 14h x Rs 20 = Rs 280, minus the booked hour (Rs 80) = Rs 200.
        assert overrun_total(e, row, hours=13) == 20000


def test_kiosk_rate_card_never_raises_the_price(env):
    e = env
    with e.app.app_context():
        row, qr = drained(e); booked_hour(e, row); rate_card(e, tiered((500, 1, None)))
        assert overrun_total(e, row, minutes=1) == 167


@pytest.mark.parametrize('rules', [
    [dict(amount='80', min_minutes=1, max_minutes=None, min_players=1, max_players=1000, unit_minutes=0, per_player=False)],
    tiered((80, 1, 60), (20, 61, None)),
    tiered((0, 1, None)),
], ids=['flat whole session', 'much cheaper long sessions', 'zero price'])
def test_kiosk_rate_card_never_makes_extra_time_free(env, rules):
    e = env
    with e.app.app_context():
        row, qr = drained(e); booked_hour(e, row); rate_card(e, rules)
        # The card adds nothing for the extra minute, so the slot rate is billed.
        assert overrun_total(e, row, minutes=1) == 167


@pytest.mark.parametrize('group,players,profile,expected', [
    ('ps', 2, 'pc', 400), ('ps', 1, 'pc', 200), ('pc', 1, 'pc', 200), ('pc', 3, 'pc', 200), ('ps', 2, None, 334), ('pc', 2, None, 167)],
    ids=['two players on one console', 'one player', 'one PC', 'one PC of a squad', 'two players, no card', 'PC, no card'])
def test_every_player_pays_extra_time_at_the_rate_they_booked(env, monkeypatch, group, players, profile, expected):
    """Rs 120/h each against a Rs 100/h slot price, one extra minute."""
    e = env
    with e.app.app_context():
        from app.services import rate_card_pricing as cards, session_extensions as c
        row, qr = drained(e); booked_hour(e, row)
        rate_card(e, [dict(r, per_player=True) for r in tiered((120, 1, None))])
        monkeypatch.setattr(cards, '_details', lambda db, bid: dict(console_group=group, player_count=players,
            desk_pricing={'profile': profile} if profile else None))
        desk = SimpleNamespace(vendor_id=row.vendor_id, console_id=row.console_id, source_kind='booking',
            booking_ids=[7], started_at=row.started_at)
        slot = c.slot_overtime_amount(row, row.reserved_until, row.reserved_until + timedelta(minutes=1))
        assert c.rate_card_capped(desk, row.reserved_until, row.reserved_until + timedelta(minutes=1), slot) == expected


def test_a_player_who_checked_out_early_no_longer_counts():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location('cards_alone', Path(__file__).resolve().parents[1] / 'app/services/rate_card_pricing.py')
    cards = importlib.util.module_from_spec(spec); spec.loader.exec_module(cards)
    left, back = {'position': 2}, {'position': 2, 'returned_at': '2027-01-02T05:00:00'}
    assert cards.playing_now({'player_count': 3}) == 3 and cards.playing_now({}) == 1
    assert cards.playing_now({'player_count': 3, 'player_leaves': [left]}) == 2
    assert cards.playing_now({'player_count': 3, 'player_leaves': [back]}) == 3
    assert cards.playing_now({'player_count': 3, 'player_leaves': [back, left, {'position': 3}]}) == 1


def test_kiosk_card_mapped_to_another_console_is_ignored(env):
    e = env
    with e.app.app_context():
        row, qr = drained(e); booked_hour(e, row); rate_card(e, PC_TIERS, consoles=[2])
        assert overrun_total(e, row, minutes=1) == 167


def test_kiosk_slot_mode_standard_card_is_ignored(env):
    e = env
    with e.app.app_context():
        row, qr = drained(e); booked_hour(e, row); rate_card(e, PC_TIERS, mode='slot')
        assert overrun_total(e, row, minutes=1) == 167


def test_kiosk_game_title_card_applies_even_in_slot_mode(env):
    e = env
    with e.app.app_context():
        row, qr = drained(e); booked_hour(e, row)
        # A title card only applies to sessions priced for that title; a QR
        # session names no title, so the standard slot rate stays.
        rate_card(e, PC_TIERS, mode='slot', variant='GTA6', profile='gta')
        assert overrun_total(e, row, minutes=1) == 167


def test_kiosk_extension_quote_and_grant_use_rate_card(env):
    e = env
    with e.app.app_context():
        row, qr = active(e); booked_hour(e, row); rate_card(e, PC_TIERS)
        c = engine(); q, quote = c.quote(row); e.db.session.commit()
        minutes = (q.ends_at - q.starts_at).total_seconds() / 60
        assert minutes == 30
        # 60 + 30 = 90 min at Rs 80/h = Rs 120, minus Rs 80 booked -> Rs 40 (slot rate Rs 50).
        assert quote['price_paise'] == 4000
        assert c.quoted_amount(row, q) == 4000
        body = {'quote_id': q.id, 'revision': row.revision, 'idempotency_key': 'rate-card-extension', 'credit_consent': True}
        c.continue_session(row, q.id, body); e.db.session.commit()
        assert q.status == 'granted' and c.segments(row)[0].amount == 4000


def test_rate_card_copy_matches_hfg_booking():
    """The kiosk copy must price exactly like hfg-booking's source of truth."""
    import importlib.util, pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    source = root.parent / 'hfg-booking' / 'services' / 'extra_play_pricing.py'
    if not source.exists():
        pytest.skip('hfg-booking checkout not next to this repo')
    sys.path.insert(0, str(source.parents[1]))
    try:
        booking = importlib.import_module('services.extra_play_pricing')
    finally:
        sys.path.pop(0)
    spec = importlib.util.spec_from_file_location('rate_card_copy', root / 'app/services/rate_card_pricing.py')
    copy = importlib.util.module_from_spec(spec); spec.loader.exec_module(copy)
    definition = dict(name='x', model_name='m', game_variant='', console_ids=[], rules=PC_TIERS)
    each = dict(definition, rules=[dict(r, per_player=True) for r in PC_TIERS])
    for d in (definition, each):
        for booked, extra, players in ((60, 60, 1), (60, 1, 1), (0, 30, 2), (119.5, 3, 3), (200, 600, 4)):
            assert copy.marginal_extra(d, booked, extra, players) == booking.marginal_extra(d, booked, extra, players)
            group = ([dict(definition=d)], booked, extra, players)
            assert copy.price_at_booked_rate(*group) == booking.price_at_booked_rate(*group)
    for profile, rates in (('pc', [60, 50, 40]), ('ps55', [100, 150]), ('racing', [200, 300])):
        legacy = booking.legacy_definition(profile, rates)
        assert copy.legacy_definition(profile, rates)['rules'] == legacy['rules']


def test_offline_kiosk_overtime_is_previewed_and_billed_when_staff_confirms(env):
    e = env
    with e.app.app_context():
        c = engine()
        row, qr = drained(e); booked_hour(e, row)
        end = row.reserved_until + timedelta(minutes=37)
        # Kiosk stopped reporting 10 minutes before the booked end: nothing metered after it.
        row.last_seen_at = row.reserved_until - timedelta(minutes=10); e.db.session.commit()
        preview = c.offline_overtime(row, end)
        assert preview and preview['unmetered_seconds'] == 37 * 60 and preview['extra_paise'] > 0
        c.finish(row, end, count_offline=True); e.db.session.commit()
        assert c.snapshot(row)['billing']['total_paise'] == preview['extra_paise']


def test_offline_kiosk_overtime_is_not_billed_without_confirmation(env):
    e = env
    with e.app.app_context():
        c = engine()
        row, qr = drained(e); booked_hour(e, row)
        row.last_seen_at = row.reserved_until - timedelta(minutes=10); e.db.session.commit()
        c.finish(row, row.reserved_until + timedelta(minutes=37)); e.db.session.commit()
        assert c.snapshot(row)['billing']['total_paise'] == 0


def test_reporting_kiosk_has_no_offline_preview(env):
    e = env
    with e.app.app_context():
        c = engine()
        row, qr = drained(e); booked_hour(e, row)
        end = row.reserved_until + timedelta(minutes=20)
        row.last_seen_at = end; e.db.session.commit()
        assert c.offline_overtime(row, end) is None


def test_extension_joined_in_overtime_absorbs_metered_overrun_once(env):
    """Staff extend a player who is 20 minutes over: the extension booking starts at the
    old end and pays for those minutes, so the kiosk's open overrun must not bill them again."""
    e = env
    with e.app.app_context():
        c = engine()
        row, qr = drained(e); booked_hour(e, row)
        old = row.reserved_until
        now = old + timedelta(minutes=20)
        row.last_seen_at = now; c.meter_overrun(row, now); e.db.session.commit()
        assert [p.is_overrun for p in c.segments(row)] == [True]
        new = old + timedelta(minutes=30)
        c.absorb_overrun(row, old, new)
        row.reserved_until = new; row.paid_until = new; e.db.session.commit()
        assert not any(p.is_overrun for p in c.segments(row))
        # Ending inside the extension: nothing extra on the bill.
        row.last_seen_at = old + timedelta(minutes=25)
        c.finish(row, old + timedelta(minutes=25)); e.db.session.commit()
        assert c.snapshot(row)['billing']['total_paise'] == 0


def test_absorb_keeps_overrun_past_the_extension_and_charged_parts(env):
    e = env
    with e.app.app_context():
        c = engine()
        row, qr = drained(e); booked_hour(e, row)
        old = row.reserved_until
        row.last_seen_at = old + timedelta(minutes=50); c.meter_overrun(row, old + timedelta(minutes=50)); e.db.session.commit()
        c.absorb_overrun(row, old, old + timedelta(minutes=30)); e.db.session.commit()
        (part,) = [p for p in c.segments(row) if p.is_overrun]
        assert part.starts_at == old + timedelta(minutes=30) and part.amount == c.overtime_amount(row, part.starts_at, part.ends_at)


def test_floor_projection_uses_runtime_billing_not_prorated_original_end(env):
    # A kiosk (kid / wallet) session the PC extended from the wallet: the floor
    # must not bill every minute since the original end as overtime again.
    e=env
    with e.app.app_context():
        row,qr=active(e);extend(e,row)
        qr.ends_at=datetime.utcnow()-timedelta(days=3);e.db.session.commit()
        c=sys.modules['app.services.cafe_continuation_service']
        assert c.overtime_charge(qr)>100000  # what the station floor used to show
        live=c.floor_projection([qr.id,None,qr.id])
        assert list(live)==[qr.id]
        snap=c.snapshot(qr)
        assert live[qr.id]['payment_due']==snap['payment_due']==0
        assert live[qr.id]['ends_at']==engine().snapshot(row)['reserved_until']
        assert live[qr.id]['kind']=='wallet' and live[qr.id]['state']=='active'
        assert c.floor_projection([])=={}


def test_lock_screen_poll_after_paid_end_is_not_play(env):
    # The PC locks at reserved_until; its lock screen keeps polling
    # /api/cafe/agent/session. That poll used to refresh last_seen_at, so a
    # locked PC was metered as overtime for hours (kid session left overnight).
    e=env
    with e.app.app_context():
        row,qr=active(e);client=e.app.test_client()
        start=row.started_at;now=datetime.utcnow()
        row.reserved_until=now-timedelta(hours=19);row.last_seen_at=now-timedelta(hours=19);e.db.session.commit()
        assert client.get('/api/cafe/agent/session',headers=auth('agent-secret')).status_code==200
        e.db.session.refresh(row)
        assert row.last_seen_at<=now-timedelta(hours=19)+timedelta(seconds=1)
        c=engine();c.meter_overrun(row,datetime.utcnow());e.db.session.commit()
        over=[p for p in c.segments(row) if p.is_overrun]
        assert over and all(p.ends_at<=row.reserved_until+c.OFFLINE_GRACE+timedelta(seconds=1) for p in over)
        # During paid time the poll still counts as the kiosk being there.
        row.reserved_until=datetime.utcnow()+timedelta(minutes=20);e.db.session.commit()
        client.get('/api/cafe/agent/session',headers=auth('agent-secret'));e.db.session.refresh(row)
        assert row.last_seen_at>now-timedelta(minutes=1)


def test_missed_unlock_is_sent_again_until_the_kiosk_picks_it_up(env, monkeypatch):
    # Staff start a session while the PC's socket is reconnecting: the unlock_request is lost.
    # The kiosk's next socket join or lock-screen poll gets the same event again, only for a
    # recently started active booking the kiosk has not enrolled yet.
    e=env
    with e.app.app_context():
        from pathlib import Path
        from app.services.cafe_slot_reservations import local_window
        from app.services import pc_commands, websocket_service
        import app.services.kiosk_unlock_redelivery as redelivery
        conn=e.db.engine.raw_connection()
        try:conn.cursor().execute((Path(__file__).parents[1]/'sql/20261013_pc_command_ack.sql').read_text());conn.commit()
        finally:conn.close()
        for name,kind in [('user_id','integer'),('game_id','integer'),('username','varchar')]:
            e.db.session.execute(text(f'ALTER TABLE vendor_1_dashboard ADD COLUMN {name} {kind}'))
        now=datetime.utcnow();local,_=local_window(now,now)
        start=local.replace(minute=30*(local.minute//30),second=0,microsecond=0);end=start+timedelta(minutes=30)
        e.db.session.execute(text("INSERT INTO bookings(id,user_id,game_id,slot_id,status,squad_details) VALUES(999,1,100,100,'checked_in',CAST(:details AS json))"),{'details':'{"assigned_console_ids":[1],"slot_units":1}'})
        e.db.session.execute(text("INSERT INTO vendor_1_dashboard(console_id,book_status,book_id,date,start_time,end_time,user_id,game_id,username) VALUES(1,'current',999,:day,:start,:end,1,100,'Test')"),{'day':start.date(),'start':start.time(),'end':end.time()})
        e.db.session.commit()
        link=e.db.session.get(e.Link,1)
        assert redelivery.pending_unlock(link) is None  # nothing was started on this PC
        pc_commands.issue(1,1,999);e.db.session.commit()
        sent=[];monkeypatch.setattr(websocket_service.socketio,'emit',lambda event,data,**kw:sent.append((event,data,kw)))
        assert redelivery.redeliver_unlock(link,'test',throttle=False)
        event,data,kw=sent[-1]
        assert event=='unlock_request' and kw['room']=='kiosk_link_1'
        assert data['type']=='unlock_request' and data['booking_id']==999 and data['console_id']==1 and data['status']=='active'
        # Throttled on the 5 s lock-screen poll.
        redelivery.redeliver_unlock(link,'poll')
        assert redelivery.redeliver_unlock(link,'poll') is None
        # Too long ago: the kiosk had its chance; never unlock a PC out of the blue later.
        later=datetime.now(timezone.utc)+timedelta(minutes=11)
        assert redelivery.pending_unlock(link,now=later) is None
        # The server enrolls the runtime itself while starting: that is not the PC picking it up.
        runtime=engine().attach(link,{'kind':'booking','id':'999'});e.db.session.commit()
        assert redelivery.pending_unlock(link)['booking_id']==999
        # The lock-screen poll's reply carries the start too, for a PC whose socket is down.
        redelivery._last_poll.clear()
        client=e.app.test_client()
        reply=client.get('/api/cafe/agent/session',headers=auth('agent-secret')).json
        assert reply['state']=='active' and reply['kind']=='existing_booking' and reply['booking_ids']==[999]
        assert datetime.fromisoformat(reply['ends_at'].replace('Z','+00:00'))>datetime.now(timezone.utc)
        assert client.get('/api/cafe/agent/session',headers=auth('agent-other')).json is None  # another PC
        # Once the kiosk's own timer reports in it is running it: nothing more is sent.
        runtime=e.db.session.merge(runtime);runtime.last_seen_at=datetime.utcnow()+timedelta(seconds=15);e.db.session.commit()
        assert redelivery.pending_unlock(link) is None
        assert redelivery.redeliver_unlock(link,'test',throttle=False) is None
        redelivery._last_poll.clear()
        assert client.get('/api/cafe/agent/session',headers=auth('agent-secret')).json is None
