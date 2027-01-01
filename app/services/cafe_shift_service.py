"""Cash-drawer shifts: one open shift per cafe, closed with a count and handed over.

A shift is the drawer, not the wallet. Every desk money movement made while a
shift is open belongs to it:
  * cafe wallet ledger rows carry ``shift_id`` (top-ups, food, extra time, refunds);
  * booking ``transactions`` paid at the desk (cash / UPI / card) are attributed
    by time: they belong to the shift that was open when they were recorded.
Amounts are integer paise.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import func, text

from app.extension.extensions import db
from app.models.cafe_wallet import CafeShift, CafeLedger, CafeAudit, replaced_entry
from app.services.cafe_wallet_service import CafeError, audit, integer, drawer_shift

CASH_MODES = {'cash', 'offline', 'cash_at_cafe', 'desk_cash', 'pay_at_cafe_cash'}
DIGITAL_MODES = {'upi', 'cafe_upi', 'desk_upi', 'upi_qr', 'card', 'gpay', 'phonepe', 'paytm'}
VOID_STATUSES = ('failed', 'cancelled', 'canceled', 'void', 'refunded', 'payment_failed')
NOTE_LIMIT = 500


def lock_cafe(vendor_id):
    """Serialise drawer changes with every other money write for this cafe."""
    from app.models.vendor import Vendor
    if db.engine.dialect.name == 'postgresql':
        from app.services.kiosk_security import vendor_lock
        vendor_lock(vendor_id)
    Vendor.query.filter_by(id=vendor_id).populate_existing().with_for_update().one()


def open_shift_for(vendor_id, actor=None):
    """The cafe's open drawer shift (see cafe_wallet_service.drawer_shift)."""
    return drawer_shift(vendor_id, actor or {'id': ''})


def left_in_drawer(row):
    """Cash left in the drawer when a shift closed (after any hand-over to the owner)."""
    totals = row.totals or {}
    if totals.get('left_in_drawer') is not None:
        return int(totals['left_in_drawer'])
    return int(row.counted_cash or 0)


def last_closed_shift(vendor_id):
    return (CafeShift.query.filter(CafeShift.vendor_id == vendor_id, CafeShift.closed_at.isnot(None))
            .order_by(CafeShift.closed_at.desc()).first())


_TX_COLUMNS = None


def _transaction_columns():
    global _TX_COLUMNS
    if _TX_COLUMNS is None:
        try:
            from sqlalchemy import inspect
            _TX_COLUMNS = {c['name'] for c in inspect(db.engine).get_columns('transactions')}
        except Exception:
            _TX_COLUMNS = set()
    return _TX_COLUMNS


def _booking_payments(vendor_id, start, end):
    """Desk-paid booking transactions recorded in [start, end). Returns (cash, digital, count)."""
    columns = _transaction_columns()
    if not {'mode_of_payment', 'amount', 'vendor_id'} <= columns:
        return 0, 0, 0
    # created_at is the UTC moment the payment was recorded; older schemas fall back
    # to booking_date + booking_time (also UTC, see routes._transaction_local_stamp).
    if 'created_at' in columns:
        stamp = 'created_at'
    elif {'booking_date', 'booking_time'} <= columns:
        stamp = '(booking_date + booking_time)'
    else:
        return 0, 0, 0
    has_status = 'settlement_status' in _TX_COLUMNS
    has_source = 'source_channel' in _TX_COLUMNS
    sql = ("SELECT lower(coalesce(mode_of_payment,'')) mode, "
           "coalesce(sum(CAST(round(CAST(amount AS numeric)*100) AS bigint)),0) total, count(*) n "
           f"FROM transactions WHERE vendor_id=:vendor AND {stamp}>=:start AND {stamp}<:end")
    if 'booking_date' in _TX_COLUMNS:
        # Lets Postgres use the (vendor_id, booking_date) index; booking_date is the UTC record date.
        sql += " AND booking_date BETWEEN :first_day AND :last_day"
    if has_status:
        sql += " AND lower(coalesce(settlement_status,'')) NOT IN :void"
        # A charge still waiting to be paid (pay-later, kiosk extension, food on the tab) is not cash
        # in the drawer yet; hfg-booking re-stamps it with the collection time when it is settled.
        sql += " AND NOT (lower(coalesce(settlement_status,'')) IN ('pending','unpaid','due') AND amount > 0)"
    if has_source:
        sql += " AND coalesce(source_channel,'') <> 'excel_import'"
    sql += " GROUP BY 1"
    from sqlalchemy import bindparam
    statement = text(sql)
    from datetime import timedelta
    params = {'vendor': vendor_id, 'start': start, 'end': end,
              'first_day': (start - timedelta(days=1)).date(), 'last_day': (end + timedelta(days=1)).date()}
    if has_status:
        statement = statement.bindparams(bindparam('void', expanding=True))
        params['void'] = list(VOID_STATUSES)
    cash = digital = count = 0
    for mode, total, n in db.session.execute(statement, params):
        if mode in CASH_MODES:
            cash += int(total); count += int(n)
        elif mode in DIGITAL_MODES:
            digital += int(total); count += int(n)
    return cash, digital, count


def _ledger_movements(shift_id):
    rows = (db.session.query(CafeLedger.method, CafeLedger.amount > 0, func.coalesce(func.sum(CafeLedger.amount), 0), func.count())
            .filter(CafeLedger.shift_id == shift_id, CafeLedger.amount != 0, ~replaced_entry())
            .group_by(CafeLedger.method, CafeLedger.amount > 0).all())
    out = {'wallet_cash_in': 0, 'wallet_digital_in': 0, 'cash_returned': 0, 'digital_returned': 0, 'count': 0}
    for method, positive, total, n in rows:
        total = int(total); out['count'] += int(n)
        cash = (method or '') == 'cash'
        if positive:
            out['wallet_cash_in' if cash else 'wallet_digital_in'] += total
        else:
            out['cash_returned' if cash else 'digital_returned'] += -total
    return out


CASH_DROP = 'shift.cash_drop'


def cash_drops(row):
    """Cash handed from this shift's drawer to the owner, as immutable audit rows."""
    rows = (CafeAudit.query.filter(CafeAudit.vendor_id == row.vendor_id, CafeAudit.action == CASH_DROP,
                                   CafeAudit.created_at >= row.opened_at)
            .order_by(CafeAudit.id).all())
    return [r for r in rows if (r.details or {}).get('shift_id') == row.id]


def _dropped(row, phase):
    return sum(int((r.details or {}).get('amount') or 0) for r in cash_drops(row) if (r.details or {}).get('phase') == phase)


def _sessions_started(vendor_id, start, end):
    try:
        if db.engine.dialect.name == 'postgresql' and db.session.execute(text("SELECT to_regclass('kiosk_runtime_sessions')")).scalar():
            return int(db.session.execute(text(
                "SELECT count(*) FROM kiosk_runtime_sessions WHERE vendor_id=:v AND started_at>=:s AND started_at<:e"),
                {'v': vendor_id, 's': start, 'e': end}).scalar() or 0)
    except Exception:
        db.session.rollback()
    return 0


def shift_totals(row, until=None):
    """Live (or closing) breakdown of what should be in the drawer."""
    end = row.closed_at or until or datetime.utcnow()
    ledger = _ledger_movements(row.id)
    booking_cash, booking_digital, booking_count = _booking_payments(row.vendor_id, row.opened_at, end)
    cash_in = booking_cash + ledger['wallet_cash_in']
    handed_during = _dropped(row, 'during')
    expected = row.opening_cash + cash_in - ledger['cash_returned'] - handed_during
    return {
        'opening_cash': row.opening_cash,
        'booking_cash': booking_cash,
        'wallet_cash': ledger['wallet_cash_in'],
        'cash_collected': cash_in,
        'cash_returned': ledger['cash_returned'],
        'cash_to_owner_during': handed_during,
        'expected_cash': expected,
        'booking_upi': booking_digital,
        'wallet_upi': ledger['wallet_digital_in'],
        'upi_collected': booking_digital + ledger['wallet_digital_in'],
        'upi_returned': ledger['digital_returned'],
        'payments_count': booking_count + ledger['count'],
        'sessions_started': _sessions_started(row.vendor_id, row.opened_at, end),
    }


def _iso(value):
    return value.isoformat() + 'Z' if isinstance(value, datetime) else value


def present(row, live=True):
    data = {c.name: _iso(getattr(row, c.name)) for c in row.__table__.columns}
    totals = row.totals if (row.closed_at and row.totals) else (shift_totals(row) if live else None)
    data['totals'] = totals
    if row.closed_at and row.counted_cash is not None and row.expected_cash is not None:
        data['difference'] = row.counted_cash - row.expected_cash
    else:
        data['difference'] = None
    data['left_in_drawer'] = left_in_drawer(row) if row.closed_at else None
    data['cash_drops'] = [{'amount': (r.details or {}).get('amount'), 'phase': (r.details or {}).get('phase'),
                           'received_by': (r.details or {}).get('received_by'), 'note': (r.details or {}).get('note'),
                           'by': r.actor_name, 'at': _iso(r.created_at)} for r in cash_drops(row)]
    data['cash_to_owner'] = sum(int(d['amount'] or 0) for d in data['cash_drops'])
    end = row.closed_at or datetime.utcnow()
    data['duration_minutes'] = max(0, int((end - row.opened_at).total_seconds() // 60))
    return data


def _note(body, key='note'):
    value = str((body or {}).get(key) or '').strip()
    if len(value) > NOTE_LIMIT:
        raise CafeError(f'Keep the note under {NOTE_LIMIT} characters')
    return value or None


def _amount(body, key):
    value = (body or {}).get(key)
    if value is None or value == '':
        raise CafeError('Enter the cash amount')
    return integer(value, 0)


def _drop(vendor_id, row, actor, amount, phase, received_by=None, note=None):
    received = str(received_by or 'Owner').strip()[:120] or 'Owner'
    audit(vendor_id, actor, CASH_DROP, {'shift_id': row.id, 'staff': row.actor_name, 'amount': amount,
          'phase': phase, 'received_by': received, 'note': note})


def cash_drop(vendor_id, row, actor, body):
    """Hand cash from the open drawer to the owner during a shift. Lowers expected cash."""
    if row.closed_at:
        raise CafeError('This shift is already closed')
    amount = integer((body or {}).get('amount'), 1)
    available = shift_totals(row)['expected_cash']
    if amount > available:
        raise CafeError(f'Only {available / 100:.2f} should be in the drawer')
    _drop(vendor_id, row, actor, amount, 'during', (body or {}).get('received_by'), _note(body))
    return amount


def close(vendor_id, row, actor, body, *, handover=False):
    """Count the drawer and close. ``actor`` may be the next staff member taking over."""
    if row.closed_at:
        return row
    counted = _amount(body, 'counted_cash')
    note = _note(body)
    now = datetime.utcnow()
    totals = shift_totals(row, until=now)
    difference = counted - totals['expected_cash']
    if difference and not note:
        raise CafeError('Cash does not match. Add a short note explaining the difference.')
    # Optional: hand some or all of the counted cash to the owner, leaving a float (or ₹0).
    to_owner = (body or {}).get('cash_to_owner') or 0
    to_owner = integer(to_owner, 0) if to_owner else 0
    if to_owner > counted:
        raise CafeError('You cannot hand over more than the cash counted')
    row.expected_cash = totals['expected_cash']
    row.upi_receipts = totals['upi_collected']
    row.counted_cash = counted
    row.closed_at = now
    row.open_key = None
    row.closing_note = note
    row.closed_by_id, row.closed_by_name = actor['id'], actor['name']
    row.totals = dict(totals, counted_cash=counted, difference=difference,
                      cash_to_owner=to_owner, left_in_drawer=counted - to_owner)
    if to_owner:
        _drop(vendor_id, row, actor, to_owner, 'close', (body or {}).get('received_by'), note)
    audit(vendor_id, actor, 'shift.closed', {
        'shift_id': row.id, 'staff': row.actor_name, 'expected_cash': row.expected_cash,
        'counted_cash': counted, 'discrepancy': difference, 'upi_receipts': row.upi_receipts,
        'cash_collected': totals['cash_collected'], 'note': note, 'cash_to_owner': to_owner,
        'closed_by': actor['name'] if actor['id'] != row.actor_id else None, 'handover': handover})
    return row


def start(vendor_id, actor, body):
    """Open the actor's shift. If another staff member's shift is still open,
    ``body.handover`` (their drawer count) closes it first; otherwise 409."""
    lock_cafe(vendor_id)
    body = body or {}
    current = open_shift_for(vendor_id, actor)
    if current and current.actor_id == actor['id']:
        return current, None
    previous = None
    if current:
        takeover = body.get('handover')
        if not isinstance(takeover, dict):
            raise ShiftOpenElsewhere(current)
        previous = close(vendor_id, current, actor, takeover, handover=True)
    else:
        previous = last_closed_shift(vendor_id)
    opening = _amount(body, 'opening_cash')
    row = CafeShift(id=str(uuid.uuid4()), vendor_id=vendor_id, actor_id=actor['id'], actor_name=actor['name'],
                    open_key=f"{vendor_id}:{actor['id']}", opening_cash=opening, opened_at=datetime.utcnow(),
                    opening_note=_note(body, 'opening_note'))
    if previous is not None:
        row.handover_from_shift_id = previous.id
        row.handover_from_name = previous.actor_name
        row.opening_difference = opening - left_in_drawer(previous)
        if not previous.handover_to_id:
            previous.handover_to_id, previous.handover_to_name = actor['id'], actor['name']
    db.session.add(row)
    audit(vendor_id, actor, 'shift.opened', {
        'shift_id': row.id, 'opening_cash': opening,
        'handover_from': previous.actor_name if previous is not None else None,
        'opening_difference': row.opening_difference})
    return row, previous


class ShiftOpenElsewhere(CafeError):
    def __init__(self, shift):
        super().__init__(f"{shift.actor_name}'s shift is still open. Count the drawer to take over.", 409)
        self.shift = shift


def history(vendor_id, start=None, end=None, actor_id=None, limit=200):
    query = CafeShift.query.filter(CafeShift.vendor_id == vendor_id)
    if actor_id:
        query = query.filter(CafeShift.actor_id == actor_id)
    if start is not None:
        query = query.filter((CafeShift.closed_at.is_(None)) | (CafeShift.closed_at >= start))
    if end is not None:
        query = query.filter(CafeShift.opened_at < end)
    return query.order_by(CafeShift.opened_at.desc()).limit(limit).all()


def shift_windows(vendor_id, start, end):
    """[(opened_at, closed_at|None, id, staff)] overlapping [start, end) for report attribution."""
    rows = history(vendor_id, start, end, limit=2000)
    return sorted(((r.opened_at, r.closed_at, r.id, r.actor_name) for r in rows), key=lambda w: naive_utc(w[0]))


def naive_utc(value):
    """A datetime as naive UTC, so timestamptz and timestamp columns compare safely."""
    if value is not None and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def shift_at(windows, moment):
    moment = naive_utc(moment)
    if moment is None:
        return None
    match = None
    for opened, closed, shift_id, staff in windows:
        start, end = naive_utc(opened), naive_utc(closed)
        if start <= moment and (end is None or moment < end):
            match = (shift_id, staff, opened)
    return match
