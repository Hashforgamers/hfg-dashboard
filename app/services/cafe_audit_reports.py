"""Read-only movement ledger and per-console usage history; no synthetic payments."""
from datetime import datetime,timedelta,timezone
import pytz
from sqlalchemy import text
from app.extension.extensions import db
from app.services.cafe_wallet_service import CafeError

def bounds(args):
    zone=pytz.timezone('Asia/Kolkata');today=datetime.now(zone).date()
    try:
        start=datetime.strptime(args.get('from') or str(today-timedelta(days=30)),'%Y-%m-%d').date()
        end=datetime.strptime(args.get('to') or str(today),'%Y-%m-%d').date()
        page=int(args.get('page',1));size=int(args.get('limit',25))
    except (ValueError,TypeError):raise CafeError('Use valid dates and pagination')
    if start>end or page<1 or not 1<=size<=100:raise CafeError('Invalid date range or pagination')
    return dict(start=zone.localize(datetime.combine(start,datetime.min.time())).astimezone(timezone.utc).replace(tzinfo=None),
        end=zone.localize(datetime.combine(end+timedelta(days=1),datetime.min.time())).astimezone(timezone.utc).replace(tzinfo=None),limit=size,offset=(page-1)*size,page=page)

def page_query(sql,params,where):
    total=db.session.execute(text('SELECT count(*) FROM ('+sql+') events WHERE '+where),params).scalar()
    rows=db.session.execute(text('SELECT * FROM ('+sql+') events WHERE '+where+' ORDER BY occurred_at DESC,id DESC LIMIT :limit OFFSET :offset'),params).mappings().all()
    items=[]
    for row in rows:
        items.append({k:(v.isoformat()+'Z' if isinstance(v,datetime) else v) for k,v in row.items()})
    return dict(items=items,total=total,page=params['page'],limit=params['limit'])

def _has_table(name):
    return bool(db.session.execute(text("SELECT to_regclass(:n)"),{'n':name}).scalar())

def _has_column(table,column):
    return bool(db.session.execute(text("SELECT 1 FROM information_schema.columns WHERE table_name=:t AND column_name=:c"),{'t':table,'c':column}).scalar())

def ledger_report(vendor_id,args):
    p=bounds(args);p['vendor']=vendor_id;p['kind']=args.get('kind','')
    shifts=_has_table('cafe_staff_shifts')
    # Every movement names the drawer shift it belongs to: wallet rows by shift_id,
    # booking records by the shift that was open when they were recorded.
    ledger_shift="s.actor_name shift_staff,l.shift_id" if shifts else "NULL shift_staff,l.shift_id"
    ledger_join=" LEFT JOIN cafe_staff_shifts s ON s.id=l.shift_id" if shifts else ""
    stamp="t.created_at" if _has_column('transactions','created_at') else "(t.booking_date+t.booking_time)"
    tx_shift=("(SELECT s.actor_name FROM cafe_staff_shifts s WHERE s.vendor_id=t.vendor_id AND s.opened_at<="+stamp+
              " AND (s.closed_at IS NULL OR s.closed_at>"+stamp+") ORDER BY s.opened_at DESC LIMIT 1),"
              "(SELECT s.id FROM cafe_staff_shifts s WHERE s.vendor_id=t.vendor_id AND s.opened_at<="+stamp+
              " AND (s.closed_at IS NULL OR s.closed_at>"+stamp+") ORDER BY s.opened_at DESC LIMIT 1)") if shifts else "NULL,NULL"
    sql=f"""SELECT 'ledger:'||CAST(l.id AS text) id,l.created_at occurred_at,l.kind,l.amount amount_paise,
        l.method,l.actor_name,COALESCE(u.name,'Guest') gamer_name,l.user_id,l.session_id reference,
        l.balance_after balance_after_paise,l.reserved_after reserved_after_paise,l.reason,'wallet_or_collection' category,{ledger_shift}
        FROM cafe_wallet_ledger l LEFT JOIN users u ON u.id=l.user_id{ledger_join} WHERE l.vendor_id=:vendor"""
    sql+=f""" UNION ALL SELECT 'transaction:'||CAST(t.id AS text),
        ((t.booking_date+t.booking_time) AT TIME ZONE 'Asia/Kolkata') AT TIME ZONE 'UTC',
        'booking_'||t.booking_type,CAST(round(CAST(t.amount AS numeric)*100) AS bigint),t.mode_of_payment,
        COALESCE(t.initiated_by_staff_name,'App / system'),COALESCE(u.name,'Guest'),t.user_id,CAST(t.booking_id AS text),NULL,NULL,
        'Booking settlement: '||COALESCE(t.settlement_status,'unknown'),'booking_record',{tx_shift}
        FROM transactions t LEFT JOIN users u ON u.id=t.user_id WHERE t.vendor_id=:vendor"""
    if shifts and _has_column('cafe_staff_shifts','closing_note'):
        sql+=""" UNION ALL SELECT 'shift-open:'||s.id,s.opened_at,'shift_opened',s.opening_cash,'cash',s.actor_name,'—',NULL,s.id,NULL,NULL,
            'Shift started · opening cash'||COALESCE(' · handed over by '||s.handover_from_name,'')
              ||CASE WHEN COALESCE(s.opening_difference,0)<>0 THEN ' · differs from last count by '||CAST(s.opening_difference/100.0 AS numeric(14,2)) ELSE '' END,
            'shift',s.actor_name,s.id FROM cafe_staff_shifts s WHERE s.vendor_id=:vendor
            UNION ALL SELECT 'shift-close:'||s.id,s.closed_at,'shift_closed',s.counted_cash,'cash',COALESCE(s.closed_by_name,s.actor_name),'—',NULL,s.id,NULL,NULL,
            'Shift ended · counted cash · expected '||CAST(COALESCE(s.expected_cash,0)/100.0 AS numeric(14,2))
              ||' · difference '||CAST((COALESCE(s.counted_cash,0)-COALESCE(s.expected_cash,0))/100.0 AS numeric(14,2))
              ||' · UPI '||CAST(COALESCE(s.upi_receipts,0)/100.0 AS numeric(14,2))
              ||COALESCE(' · handed to '||s.handover_to_name,'')||COALESCE(' · note: '||s.closing_note,''),
            'shift',s.actor_name,s.id FROM cafe_staff_shifts s WHERE s.vendor_id=:vendor AND s.closed_at IS NOT NULL
            UNION ALL SELECT 'cash-drop:'||CAST(a.id AS text),a.created_at,'cash_to_owner',CAST(a.details->>'amount' AS bigint),'cash',a.actor_name,'—',NULL,a.details->>'shift_id',NULL,NULL,
            'Cash handed to '||COALESCE(a.details->>'received_by','Owner')
              ||CASE WHEN a.details->>'phase'='close' THEN ' at shift end' ELSE ' during shift' END
              ||COALESCE(' · note: '||(a.details->>'note'),''),
            'shift',a.details->>'staff',a.details->>'shift_id' FROM cafe_activity_audit a WHERE a.vendor_id=:vendor AND a.action='shift.cash_drop'"""
    if _has_table('kiosk_session_credit_ledger'):
        has_basis=_has_column('kiosk_session_credit_ledger','credit_basis')
        # Cafe-policy credit (kiosk auto-extend) is labelled apart from player-consented credit.
        label="'Session credit '||c.kind||COALESCE(' ('||replace(c.credit_basis,'_',' ')||')','')" if has_basis else "'Session credit '||c.kind"
        sql+=f""" UNION ALL SELECT 'credit:'||c.id,c.created_at,'credit_'||c.kind,c.amount,NULL,
            'System / linked collection',COALESCE(u.name,'Guest'),r.user_id,r.id,NULL,NULL,
            {label},'credit_debt',NULL,NULL FROM kiosk_session_credit_ledger c
            JOIN kiosk_runtime_sessions r ON r.id=c.runtime_id LEFT JOIN users u ON u.id=r.user_id WHERE r.vendor_id=:vendor"""
    return page_query(sql,p,"occurred_at>=:start AND occurred_at<:end AND (:kind='' OR kind=:kind)")

def console_history(vendor_id,console_id,args):
    if not db.session.execute(text('SELECT 1 FROM consoles WHERE id=:cid AND vendor_id=:vid'),{'cid':console_id,'vid':vendor_id}).scalar():raise CafeError('Console not found',404)
    p=bounds(args);p.update(vendor=vendor_id,console=console_id)
    runtime=db.session.execute(text("SELECT to_regclass('kiosk_runtime_sessions')")).scalar()
    runtime_exclusion=" AND NOT EXISTS(SELECT 1 FROM kiosk_runtime_sessions r WHERE r.console_id=:console AND r.source_kind='booking' AND r.booking_ids::jsonb @> to_jsonb(b.id))" if runtime else ''
    qr_exclusion=" AND NOT EXISTS(SELECT 1 FROM kiosk_runtime_sessions r WHERE r.source_kind='self_qr' AND r.source_id=q.id)" if runtime else ''
    sql=f"""SELECT 'booking:'||CAST(b.id AS text) id,
        ((d.date+d.start_time) AT TIME ZONE 'Asia/Kolkata') AT TIME ZONE 'UTC' occurred_at,
        COALESCE(u.name,d.username,'Guest') gamer_name,'booking' source,b.status state,
        ((d.date+d.end_time+CASE WHEN d.end_time<d.start_time THEN interval '1 day' ELSE interval '0 days' END) AT TIME ZONE 'Asia/Kolkata') AT TIME ZONE 'UTC' ends_at,
        'scheduled' time_basis,CAST(b.id AS text) reference,NULL::bigint extension_due_paise
        FROM VENDOR_{int(vendor_id)}_DASHBOARD d JOIN bookings b ON b.id=d.book_id LEFT JOIN users u ON u.id=b.user_id
        WHERE (d.console_id=:console OR COALESCE(b.squad_details::jsonb->'assigned_console_ids','[]'::jsonb) @> to_jsonb(CAST(:console AS integer))) {runtime_exclusion}
        UNION ALL SELECT 'qr:'||q.id,q.started_at,COALESCE(u.name,'Guest'),q.kind,q.state,COALESCE(q.ended_at,q.ends_at),
        CASE WHEN q.ended_at IS NULL THEN 'actual start / scheduled end' ELSE 'actual' END,q.id,q.due_amount
        FROM cafe_play_sessions q LEFT JOIN users u ON u.id=q.user_id WHERE q.vendor_id=:vendor AND q.console_id=:console
        AND q.kind<>'existing_booking' AND q.started_at IS NOT NULL {qr_exclusion}"""
    if runtime:
        sql+=""" UNION ALL SELECT 'runtime:'||r.id,r.started_at,COALESCE(u.name,'Guest'),r.source_kind,r.status,
            COALESCE(r.ended_at,r.reserved_until),CASE WHEN r.ended_at IS NULL THEN 'actual start / reserved end' ELSE 'actual' END,r.source_id,
            COALESCE((SELECT sum(s.credit_due-s.credit_paid) FROM kiosk_extension_segments s WHERE s.runtime_id=r.id),0)
            FROM kiosk_runtime_sessions r LEFT JOIN users u ON u.id=r.user_id WHERE r.vendor_id=:vendor AND r.console_id=:console"""
    return page_query(sql,p,'occurred_at>=:start AND occurred_at<:end')
