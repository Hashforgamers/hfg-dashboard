"""New kiosk protocol; legacy clients remain on their existing endpoints."""
from flask import Blueprint, request, jsonify, g
from sqlalchemy.exc import IntegrityError
from flask_jwt_extended import jwt_required, get_jwt
from app.extension.extensions import db
from app.models.session_extension import RuntimeSession, ExtensionQuote, SessionNotice, SessionExtensionPolicy
from app.services import session_extensions as service
from app.services.cafe_wallet_service import CafeError, integer
from app.controllers.cafe_wallet_controller import agent_link, staff_actor, gamer_required

bp_extensions=Blueprint('session_extensions',__name__)

@bp_extensions.get('/api/cafe/<int:vendor_id>/session-state')
@jwt_required()
def unified_session_state(vendor_id):
    staff_actor(vendor_id,'dashboard.view')
    from app.services.session_state import cafe_sessions
    return jsonify(items=cafe_sessions(vendor_id),server_time=service.stamp(service.datetime.utcnow()),timezone='Asia/Kolkata')

@bp_extensions.get('/api/cafe/<int:vendor_id>/session-state/mine')
@gamer_required
def owned_session_state(vendor_id):
    from app.services.session_state import cafe_sessions
    return jsonify(items=cafe_sessions(vendor_id,user_id=g.cafe_user_id),server_time=service.stamp(service.datetime.utcnow()),timezone='Asia/Kolkata')

@bp_extensions.after_request
def private_session_response(response):
    response.headers['Cache-Control']='private, no-store'
    response.vary.add('Authorization')
    return response


@bp_extensions.errorhandler(IntegrityError)
def conflicting_mutation(exc):
    db.session.rollback()
    return jsonify(error='Conflicting mutation; retry with the same idempotency key.'),409

def check_ready():
    if not service.ready(): raise CafeError('Session extension migration is required',503)

def body():
    data=request.get_json(silent=True)
    if not isinstance(data,dict): raise CafeError('Supply a JSON object')
    return data

def device_row(data):
    check_ready();link=agent_link()
    row=service.lock_row(data.get('runtime_id'),link_id=link.id)
    if row.ended_at and RuntimeSession.query.filter(RuntimeSession.link_id==link.id,RuntimeSession.ended_at.is_(None),RuntimeSession.id!=row.id).first():
        raise CafeError('Kiosk has moved to another session',409)
    service.seen(row)
    return row

def desk_snapshot(row):
    """snapshot() plus what the End session bill needs to offer "Round off" (not sent to kiosks)."""
    return dict(service.snapshot(row),round_off=service.round_off_state(row))

def answer(row,status=200,desk=False):
    result=desk_snapshot(row) if desk else service.snapshot(row);db.session.commit();service.dispatch()
    return jsonify(result),status

def kiosk_capabilities(vendor_id):
    # kiosk_auto_extend_v1 is listed only while the owner has opted in, so a
    # kiosk can tell whether unfunded auto-extend time will be billed as owed.
    caps=['session_extensions_v1']
    if service.settings(vendor_id)['kiosk_auto_extend']: caps.append('kiosk_auto_extend_v1')
    return caps

def console_tv_link(link):
    """The paired TV's link row when this bearer is a CONSOLE_TV; PC kiosks get None."""
    try: from app.services import console_tv
    except ImportError: return None
    if not console_tv.ready() or console_tv.device_type_of(link.id)!=console_tv.CONSOLE_TV: return None
    return console_tv.link_by_id(link.id)

@bp_extensions.get('/api/kiosk/session')
def current_session():
    check_ready();link=agent_link()
    tv_link=console_tv_link(link)
    if tv_link:
        # Additive for TVs only: enrol a running booking, then add the timer contract.
        from app.services import console_tv
        console_tv.ensure_runtime(tv_link)
        capabilities=kiosk_capabilities(link.vendor_id)+['console_tv_v1']
        row=RuntimeSession.query.filter_by(link_id=link.id,ended_at=None).order_by(RuntimeSession.started_at.desc()).first()
        if row: service.seen(row)
        result=service.snapshot(row) if row else None;db.session.commit();service.dispatch()
        state=console_tv.device_state(console_tv.link_by_id(link.id))
        return jsonify(session=result,capabilities=capabilities,server_time=service.stamp(service.datetime.utcnow()),
            timer=state['session'],display=state['display'],station=state['station'],pending_commands=state['pendingCommands'])
    row=RuntimeSession.query.filter_by(link_id=link.id,ended_at=None).order_by(RuntimeSession.started_at.desc()).first()
    if not row:
        # A session that was moved to another PC is over here, also for a kiosk that missed the event.
        return jsonify(session=moved_away(link),capabilities=pc_capabilities(link.vendor_id),server_time=service.stamp(service.datetime.utcnow()),
            **pc_settings_marker(link.vendor_id,link))
    service.seen(row)
    result=service.snapshot(row);db.session.commit();service.dispatch()
    return jsonify(session=result,capabilities=pc_capabilities(link.vendor_id),**pc_settings_marker(link.vendor_id,link))

def moved_away(link):
    try:
        from app.services.session_move import ended_for_old_pc
        return ended_for_old_pc(link)
    except ImportError: return None
    except Exception:
        db.session.rollback();return None

def pc_capabilities(vendor_id):
    # Additive, PC kiosks only: kiosk_settings_v1 means GET /api/kiosk/settings and
    # the kiosk.settings.updated / kiosk.troubleshoot.requested events are live.
    caps=kiosk_capabilities(vendor_id)
    try:
        from app.services import kiosk_pc_settings
        if kiosk_pc_settings.ready(): caps.append('kiosk_settings_v1')
    except ImportError: pass
    try:
        # pc_commands_v1: kiosk.command.requested, GET /api/kiosk/commands, inventory and screen uploads.
        from app.services import pc_remote
        if pc_remote.ready(): caps.append(pc_remote.CAPABILITY)
        # pc_lan_presence_v1: POST /api/kiosk/lan-peers (LAN heartbeat between the cafe's PCs).
        if pc_remote.ready() and pc_remote.lan_ready(): caps.append(pc_remote.LAN_CAPABILITY)
    except ImportError: pass
    try:
        # pc_control_v1: POST /api/kiosk/activity, remote desktop sessions and file transfers.
        from app.services import pc_control
        if pc_control.ready(): caps.append(pc_control.CAPABILITY)
    except ImportError: pass
    return caps

def pc_settings_marker(vendor_id,link=None):
    """kiosk_settings_version on every heartbeat, so a kiosk that missed the socket event re-reads settings.
    Also pc_commands_pending (open remote actions to pull) and the PC's online mark for the dashboard."""
    marker={}
    try:
        from app.services import kiosk_pc_settings
        if kiosk_pc_settings.ready(): marker['kiosk_settings_version']=kiosk_pc_settings.current_version(vendor_id)
    except Exception:
        db.session.rollback()
    if link is not None:
        try:
            from app.services import pc_remote
            if pc_remote.ready():
                pc_remote.touch(link)
                marker['pc_commands_pending']=pc_remote.pending_count(link)
                marker['console_name']=pc_remote.station_name(link)
        except Exception:
            db.session.rollback()
        try:
            from app.services import pc_control
            if pc_control.ready():
                # Open remote desktop requests for this PC (pull GET /api/kiosk/remote-sessions when > 0).
                marker['remote_sessions_pending']=len(pc_control.kiosk_sessions(link)['items'])
        except Exception:
            db.session.rollback()
    return marker

@bp_extensions.post('/api/kiosk/session/extension/quote')
def extension_quote():
    check_ready();data=body();link=agent_link()
    row=service.lock_row(data['runtime_id'],link_id=link.id) if data.get('runtime_id') else service.attach(link,data.get('session_ref'))
    service.seen(row)
    q,result=service.quote(row);result['runtime_id']=row.id;db.session.commit();service.dispatch()
    return jsonify(result)

@bp_extensions.post('/api/kiosk/session/continue')
def device_continue():
    data=body();row=device_row(data)
    q=service.continue_session(row,data.get('quote_id'),data)
    return answer(row,200 if q.status=='granted' else 202)

@bp_extensions.post('/api/kiosk/session/stop')
def device_stop():
    data=body();row=device_row(data)
    service.stop(row,data)
    return answer(row)

@bp_extensions.get('/api/cafe/<int:vendor_id>/extensions')
@jwt_required()
def staff_sessions(vendor_id):
    check_ready();staff_actor(vendor_id,'dashboard.view')
    rows=RuntimeSession.query.filter_by(vendor_id=vendor_id).filter((RuntimeSession.ended_at.is_(None)) | (RuntimeSession.status=='ended_unsettled')).order_by(RuntimeSession.started_at.desc()).limit(100).all()
    from app.models.user import User
    from app.models.console import Console
    from app.services.session_end_decision import station_name
    try:
        from app.services import console_tv
        tv_names=console_tv.tv_link_names(vendor_id)
    except ImportError: tv_names={}
    items=[]
    for row in rows:
        snap=service.snapshot(row);user=db.session.get(User,row.user_id);console=db.session.get(Console,row.console_id)
        snap.update(gamer_name=getattr(user,'name',None) or 'Guest',console_name=station_name(console,row.console_id))
        tv_name=tv_names.get(row.link_id)
        if tv_name: snap.update(console_name=tv_name,device_type='CONSOLE_TV')
        pending=ExtensionQuote.query.filter(ExtensionQuote.runtime_id==row.id,ExtensionQuote.status.in_(['approval_pending','conflict_pending'])).order_by(ExtensionQuote.starts_at.desc()).first()
        snap['request_id']=pending.id if pending else None;items.append(snap)
    notices=SessionNotice.query.filter_by(vendor_id=vendor_id,read_at=None).order_by(SessionNotice.created_at.desc()).limit(100).all()
    return jsonify(items=items,notices=[{'id':n.id,'runtime_id':n.runtime_id,'kind':n.kind,'details':n.details,'created_at':service.stamp(n.created_at)} for n in notices])

@bp_extensions.post('/api/cafe/<int:vendor_id>/extensions/<runtime_id>/decision')
@jwt_required()
def decision(vendor_id,runtime_id):
    check_ready();actor=staff_actor(vendor_id,'booking.manage');data=body()
    row=service.lock_row(runtime_id,vendor_id=vendor_id)
    q=ExtensionQuote.query.filter_by(id=data.get('request_id'),runtime_id=row.id).with_for_update().first()
    if not q: raise CafeError('Request not found',404)
    if (q.status=='approval_pending' or data.get('decision')=='approve') and (get_jwt().get('staff') or {}).get('role')!='owner':
        raise CafeError('Only owner can authorize credit',403)
    service.decide(row,q,data,actor)
    return answer(row)

@bp_extensions.post('/api/cafe/<int:vendor_id>/extensions/<runtime_id>/end')
@jwt_required()
def staff_end(vendor_id,runtime_id):
    check_ready();staff_actor(vendor_id,'booking.manage');row=service.lock_row(runtime_id,vendor_id=vendor_id)
    service.stop(row,body());return answer(row,desk=True)

@bp_extensions.post('/api/cafe/<int:vendor_id>/extensions/<runtime_id>/settle')
@jwt_required()
def settlement(vendor_id,runtime_id):
    check_ready();actor=staff_actor(vendor_id,'wallet.topup');row=service.lock_row(runtime_id,vendor_id=vendor_id)
    data=body()
    if data.get('method')=='waiver': staff_actor(vendor_id,'wallet.adjust')
    service.receipt(row,data,actor);return answer(row,desk=True)

@bp_extensions.post('/api/cafe/<int:vendor_id>/extensions/<runtime_id>/round-off')
@jwt_required()
def round_off(vendor_id,runtime_id):
    # The owner allows this in Settings > Session Timing, so it needs no waiver permission.
    check_ready();actor=staff_actor(vendor_id,'booking.manage');row=service.lock_row(runtime_id,vendor_id=vendor_id)
    service.round_off(row,body(),actor);return answer(row,desk=True)

@bp_extensions.post('/api/cafe/<int:vendor_id>/extensions/<runtime_id>/reconcile')
@jwt_required()
def reconcile_final_pricing(vendor_id,runtime_id):
    check_ready();staff_actor(vendor_id,'wallet.adjust');row=service.lock_row(runtime_id,vendor_id=vendor_id)
    service.reprice_ended(row)
    return answer(row)

@bp_extensions.get('/api/cafe/<int:vendor_id>/extension-policy')
@jwt_required()
def read_policy(vendor_id):
    check_ready();staff_actor(vendor_id,'dashboard.view');return jsonify(service.settings(vendor_id))

@bp_extensions.put('/api/cafe/<int:vendor_id>/extension-policy')
@jwt_required()
def update_policy(vendor_id):
    check_ready();actor=staff_actor(vendor_id,'account.manage')
    if (get_jwt().get('staff') or {}).get('role')!='owner': raise CafeError('Only owner can change credit policy',403)
    data=body();mode=data.get('self_qr_credit_mode');limit=data.get('credit_limit_paise')
    if mode not in ('automatic','owner_approval'): raise CafeError('Choose automatic or owner_approval')
    if limit is not None: integer(limit,0)
    auto=data.get('kiosk_auto_extend')
    if auto is not None and type(auto) is not bool: raise CafeError('kiosk_auto_extend must be boolean')
    hold=data.get('end_hold_enabled');hold_minutes=data.get('end_hold_minutes')
    if hold is not None and type(hold) is not bool: raise CafeError('end_hold_enabled must be boolean')
    if hold_minutes is not None and (type(hold_minutes) is not int or not 2<=hold_minutes<=30):
        raise CafeError('end_hold_minutes must be a whole number from 2 to 30')
    from app.services.cafe_wallet_service import wallet, audit
    from app.models.vendor import Vendor
    Vendor.query.filter_by(id=vendor_id).with_for_update().one()
    row=db.session.get(SessionExtensionPolicy,vendor_id)
    if not row: row=SessionExtensionPolicy(vendor_id=vendor_id);db.session.add(row)
    row.credit_mode=mode;row.credit_limit=limit;row.updated_at=service.datetime.utcnow()
    if auto is not None: row.kiosk_auto_extend=auto
    elif row.kiosk_auto_extend is None: row.kiosk_auto_extend=False
    # Additive: older clients omit these and keep the stored values.
    if hold is not None: row.end_hold_enabled=hold
    elif row.end_hold_enabled is None: row.end_hold_enabled=False
    if hold_minutes is not None: row.end_hold_minutes=hold_minutes
    elif row.end_hold_minutes is None: row.end_hold_minutes=10
    audit(vendor_id,actor,'extension.policy_changed',data);db.session.commit()
    return jsonify(service.settings(vendor_id))

@bp_extensions.post('/api/cafe/<int:vendor_id>/extension-notices/<notice_id>/read')
@jwt_required()
def read_notice(vendor_id,notice_id):
    check_ready();staff_actor(vendor_id,'dashboard.view')
    row=SessionNotice.query.filter_by(id=notice_id,vendor_id=vendor_id).with_for_update().first()
    if not row: raise CafeError('Notice not found',404)
    row.read_at=service.datetime.utcnow();db.session.commit();return jsonify(success=True)


@bp_extensions.get('/api/cafe/extensions/<runtime_id>')
def gamer_extension_snapshot(runtime_id):
    from app.controllers.cafe_wallet_controller import gamer_required
    from flask import g
    @gamer_required
    def read():
        check_ready();row=RuntimeSession.query.filter_by(id=runtime_id,user_id=g.cafe_user_id).first()
        if not row: raise CafeError('Session not found',404)
        row=service.lock_row(row.id)
        if not row.ended_at:
            service.meter_overrun(row,service.datetime.utcnow());service.accrue(row)
        return answer(row)
    return read()


@bp_extensions.get('/api/cafe/<int:vendor_id>/extensions/<runtime_id>')
@jwt_required()
def staff_snapshot(vendor_id,runtime_id):
    check_ready();staff_actor(vendor_id,'dashboard.view')
    row=service.lock_row(runtime_id,vendor_id=vendor_id)
    try:
        with db.session.begin_nested():
            if not row.ended_at:
                before=sum(part.charged for part in service.segments(row))
                service.meter_overrun(row,service.datetime.utcnow())
                service.accrue(row)
                if sum(part.charged for part in service.segments(row))!=before:service.changed(row,state_changed=False)
            elif row.reason=='billing_unavailable':
                # Ended while pricing failed: price it now so checkout shows a real total.
                service.reprice_ended(row)
    except CafeError as exc:
        # Never leave the desk on a spinner: show what is known and why it is incomplete.
        result=service.snapshot(row);db.session.commit()
        result['billing']['requires_reconciliation']=True;result['billing']['is_final']=False
        result['billing']['pricing_error']=exc.message
        return jsonify(result)
    if not row.ended_at:
        # Additive: play the kiosk could not meter (stopped reporting) so the desk can charge it.
        try:offline=service.offline_overtime(row)
        except CafeError:offline=None
        if offline:
            result=desk_snapshot(row);result['offline_overtime']=offline;db.session.commit();service.dispatch()
            return jsonify(result)
    return answer(row,desk=True)


# ---- Staff decide when a PC booking session ends (app/services/session_end_decision.py)

def decision_row(vendor_id,runtime_id):
    check_ready();actor=staff_actor(vendor_id,'booking.manage');data=body()
    row=service.lock_row(runtime_id,vendor_id=vendor_id)
    return actor,data,row

@bp_extensions.post('/api/cafe/<int:vendor_id>/extensions/<runtime_id>/staff-extend')
@jwt_required()
def staff_extend(vendor_id,runtime_id):
    from app.services import session_end_decision as decisions
    actor,data,row=decision_row(vendor_id,runtime_id)
    decisions.staff_extend(row,data,actor)
    return answer(row)

@bp_extensions.post('/api/cafe/<int:vendor_id>/extensions/<runtime_id>/staff-end')
@jwt_required()
def staff_end_decision(vendor_id,runtime_id):
    from app.services import session_end_decision as decisions
    actor,data,row=decision_row(vendor_id,runtime_id)
    decisions.staff_end(row,data,actor)
    return answer(row)

@bp_extensions.post('/api/cafe/<int:vendor_id>/extensions/<runtime_id>/delay-next')
@jwt_required()
def delay_next_booking(vendor_id,runtime_id):
    from app.services import session_end_decision as decisions
    actor,data,row=decision_row(vendor_id,runtime_id)
    info=decisions.delay_next(row,data,actor)
    result=service.snapshot(row);db.session.commit();service.dispatch()
    decisions.after_delay(info)
    delayed={k:info.get(k) for k in ('booking_id','minutes','old_start_at','new_start_at','new_end_at','strike_id')}
    return jsonify(dict(result,delayed_booking=None if info.get('replay') else delayed,strikes=info['strikes']))

@bp_extensions.get('/api/cafe/<int:vendor_id>/strikes')
@jwt_required()
def cafe_strikes(vendor_id):
    from app.services import session_end_decision as decisions
    check_ready();staff_actor(vendor_id,'dashboard.view')
    return jsonify(decisions.strike_status(vendor_id))
