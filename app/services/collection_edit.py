"""Transactions: correct how extra time collected at the desk was paid.

The money sits in cafe_wallet_ledger, which is append-only. So an edit never changes a row:
it adds a reversal of each current row and new rows for what was really paid, all stamped
with the time, shift and staff of the original. Sums net out by themselves; lists leave out
the replaced pairs with ``replaced_entry`` (app/models/cafe_wallet.py).
"""
from app.extension.extensions import db
from app.models.cafe_wallet import CORRECTION_PREFIX, CafeAudit, CafeLedger, CafeShift, replaced_entry
from app.services.cafe_wallet_service import CafeError, audit, fingerprint, ledger, wallet

KIND = 'session_collection'
AUDIT_ACTION = 'payment.edited'  # the same history as edits of booking payments (hfg-booking)
LABELS = {'cash': 'Cash', 'upi': 'UPI', 'card': 'Card'}
LEDGER_METHOD = {'cash': 'cash', 'upi': 'cafe_upi', 'card': 'card'}
MODE = {'cash': 'cash', 'cafe_upi': 'upi', 'upi': 'upi', 'card': 'card'}


def _rows(vendor_id, entry_id):
    """(the collection as first recorded, the rows that stand for it now)."""
    entry = CafeLedger.query.filter_by(id=entry_id, vendor_id=vendor_id, kind=KIND).first()
    if entry and entry.idempotency_key.startswith(CORRECTION_PREFIX):
        root = int(entry.idempotency_key[len(CORRECTION_PREFIX):].split(':')[0])
        entry = CafeLedger.query.filter_by(id=root, vendor_id=vendor_id, kind=KIND).first()
    if not entry or entry.amount <= 0 or entry.method not in MODE:
        raise CafeError('Payment not found for this cafe. Refresh Transactions.', 404)
    current = CafeLedger.query.filter(
        CafeLedger.vendor_id == vendor_id, CafeLedger.kind == KIND, ~replaced_entry(),
        db.or_(CafeLedger.id == entry.id, CafeLedger.idempotency_key.like(f'{CORRECTION_PREFIX}{entry.id}:%')),
    ).order_by(CafeLedger.id).all()
    return entry, current


def _parts(rows):
    parts = {}
    for row in rows:
        parts[MODE[row.method]] = parts.get(MODE[row.method], 0) + int(row.amount)
    return parts


def _describe(parts):
    return ' + '.join(f'{LABELS[m]} ₹{p // 100:,}' if p % 100 == 0 else f'{LABELS[m]} ₹{p / 100:,.2f}' for m, p in parts.items())


def _view(root, rows):
    from app.models.user import User
    user = db.session.get(User, root.user_id)
    shift = db.session.get(CafeShift, root.shift_id) if root.shift_id else None
    total = sum(int(r.amount) for r in rows) / 100
    bill = f'collection:{root.id}'
    history = [r for r in CafeAudit.query.filter(CafeAudit.vendor_id == root.vendor_id, CafeAudit.action == AUDIT_ACTION,
                                                 CafeAudit.created_at >= root.created_at).order_by(CafeAudit.id.desc()).all()
               if (r.details or {}).get('bill') == bill][:20]
    # The shape of hfg-booking's desk payment, so the dashboard opens both in one dialog.
    return {
        'transaction_ids': [], 'booking_ids': [], 'players': [], 'player_payments': [],
        'customer': (user.name if user else None) or f'Gamer {root.user_id}',
        'total': total, 'discount': 0, 'collected': total,
        'payments': [{'mode': m, 'label': LABELS[m], 'amount': p / 100} for m, p in _parts(rows).items()],
        'discount_locked': 'This is extra time already collected, so only how it was paid can change.',
        'shift_closed': bool(shift and shift.closed_at),
        'history': [{'by': r.actor_name, 'at': r.created_at.isoformat() + 'Z',
                     **{k: r.details.get(k) for k in ('from', 'to', 'reason')}} for r in history],
    }


def read(vendor_id, entry_id):
    return _view(*_rows(vendor_id, entry_id))


def _paise(value):
    try:
        paise = round(float(value) * 100)
        if isinstance(value, bool) or not 0 <= paise <= 100_000_000 or abs(float(value) * 100 - paise) > 1e-4:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise CafeError('Enter a valid amount.')
    return paise


def _wanted(payments):
    if not isinstance(payments, list):
        raise CafeError('Enter how much was paid each way.')
    parts = {}
    for item in payments:
        mode = item.get('mode') if isinstance(item, dict) else None
        if mode not in LABELS:
            raise CafeError('A payment can be cash, UPI or card.')
        paise = _paise(item.get('amount'))
        if paise:
            parts[mode] = parts.get(mode, 0) + paise
    if not parts:
        raise CafeError('Enter how much was paid each way.')
    return parts


def edit(vendor_id, entry_id, body, actor):
    """Returns (the payment as it is now, whether anything changed). The caller commits."""
    parts = _wanted(body.get('payments'))
    expected = _paise(body.get('expected_collected'))
    reason = ' '.join(str(body.get('reason') or '').split())[:200] or None
    root, _ = _rows(vendor_id, entry_id)
    w = wallet(vendor_id, root.user_id)  # takes the cafe's money lock
    root, rows = _rows(vendor_id, entry_id)
    before = _parts(rows)
    total = sum(before.values())
    if expected != total:
        raise CafeError('This payment changed on another screen. Check the new figures and save again.', 409)
    if sum(parts.values()) != total:
        raise CafeError(f'The amounts must add up to {total / 100:.2f}.', 409)
    if parts == before:
        return _view(root, rows), False
    taken_by = {'id': root.actor_id, 'name': root.actor_name}
    note = f'Payment corrected: {_describe(before)} to {_describe(parts)}'
    same = dict(session_id=root.session_id, shift_id=root.shift_id, created_at=root.created_at, reason=note)
    last = rows[-1].id  # a new number for every edit of this collection

    def add(amount, method, name, **extra):
        ledger(w, KIND, amount, taken_by, f'{CORRECTION_PREFIX}{root.id}:{last}:{name}',
               fingerprint([root.id, last, name, amount]), method=method, **same, **extra)
    for row in rows:
        add(-int(row.amount), row.method, f'undo-{row.id}', reversal_of=row.id)
    for mode, paise in parts.items():
        add(paise, LEDGER_METHOD[mode], mode)
    audit(vendor_id, actor, AUDIT_ACTION, {'bill': f'collection:{root.id}', 'booking_id': None, 'customer': _view(root, rows)['customer'],
                                           'from': _describe(before), 'to': _describe(parts), 'reason': reason})
    db.session.flush()
    return _view(*_rows(vendor_id, root.id)), True
