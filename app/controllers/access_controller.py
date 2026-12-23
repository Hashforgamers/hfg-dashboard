import os
import jwt
from jwt import ExpiredSignatureError, InvalidTokenError
from flask import Blueprint, jsonify, request, current_app
from flask_jwt_extended import jwt_required, get_jwt
from sqlalchemy.exc import IntegrityError

from app.extension.extensions import db
from app.models.vendor import Vendor
from app.models.vendorStaff import VendorStaff
from app.services.rbac_service import (
    ALL_PERMISSIONS,
    VALID_ROLES,
    claim_vendor_id,
    claims_permissions,
    create_access_token_payload,
    create_staff,
    find_staff_contact_conflict,
    generate_unique_pin,
    get_role_permissions,
    is_pin_in_use,
    is_valid_pin_format,
    normalize_staff_email,
    normalize_staff_name,
    normalize_staff_phone,
    reset_role_permissions,
    set_role_permissions,
    verify_staff_pin,
)
from werkzeug.security import generate_password_hash


bp_access = Blueprint("vendor_access", __name__, url_prefix="/api/vendor/<int:vendor_id>/access")

@bp_access.errorhandler(IntegrityError)
def access_conflict(error):
    db.session.rollback()
    return jsonify(error='This change conflicts with another update. Please refresh and choose another PIN.'),409

@bp_access.after_request
def private_access_response(response):
    response.headers['Cache-Control']='private, no-store'
    response.vary.add('Authorization')
    return response


def _ensure_vendor_exists(vendor_id: int):
    vendor = Vendor.query.get(vendor_id)
    if not vendor:
        return None, (jsonify({"error": "Vendor not found"}), 404)
    return vendor, None


def _auth_debug(message: str, **meta):
    try:
        current_app.logger.info("[RBAC_DEBUG] %s | %s", message, meta)
    except Exception:
        pass


def _require_permission(vendor_id: int, permission: str):
    claims = get_jwt() or {}
    claim_vid = claim_vendor_id(claims)
    _auth_debug(
        "permission_check",
        vendor_id=vendor_id,
        claim_vendor_id=claim_vid,
        required_permission=permission,
        has_staff_claim=bool((claims or {}).get("staff")),
    )
    if claim_vid is not None and claim_vid != vendor_id:
        return jsonify({"error": "Vendor mismatch"}), 403

    permissions = claims_permissions(claims, vendor_id)
    _auth_debug(
        "permission_check_resolved",
        vendor_id=vendor_id,
        permission_count=len(permissions),
        permissions_preview=permissions[:5],
    )
    if permission not in permissions:
        return jsonify({"error": "Forbidden", "required_permission": permission}), 403
    return None


@bp_access.post("/session/owner")
def issue_owner_session(vendor_id: int):
    vendor, err = _ensure_vendor_exists(vendor_id)
    if err:
        return err

    auth_header = request.headers.get("Authorization", "")
    _auth_debug(
        "session_owner_start",
        vendor_id=vendor_id,
        has_auth_header=bool(auth_header),
        auth_prefix=(auth_header[:12] if auth_header else None),
    )
    if not auth_header.startswith("Bearer "):
        return jsonify({"error": "Authorization header missing"}), 401

    token = auth_header.split(" ", 1)[1].strip()
    secret = os.getenv("JWT_SECRET_KEY", "dev")

    try:
        # Legacy login-service tokens use object-shaped "sub".
        # Keep signature+expiry verification, disable strict subject type check.
        claims = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            options={"verify_sub": False},
        )
        _auth_debug(
            "session_owner_decode_ok",
            vendor_id=vendor_id,
            claim_keys=list((claims or {}).keys()),
            sub_type=type((claims or {}).get("sub")).__name__,
        )
    except ExpiredSignatureError:
        _auth_debug("session_owner_decode_expired", vendor_id=vendor_id)
        return jsonify({"error": "Token expired"}), 401
    except InvalidTokenError as e:
        try:
            unverified = jwt.decode(token, options={"verify_signature": False})
            _auth_debug(
                "session_owner_decode_invalid_unverified_claims",
                vendor_id=vendor_id,
                error=str(e),
                claim_keys=list((unverified or {}).keys()),
                sub_type=type((unverified or {}).get("sub")).__name__,
            )
        except Exception:
            _auth_debug("session_owner_decode_invalid", vendor_id=vendor_id, error=str(e))
        return jsonify({"error": "Invalid token"}), 401

    sub = claims.get("sub") or {}
    if not isinstance(sub, dict) or sub.get("type") != "vendor" or claims.get("scope") == "vendor_access":
        return jsonify({"error": "Owner login required"}), 403
    claim_vid = None
    owner_name = str(vendor.owner_name or "Owner")

    if isinstance(sub, dict):
        if sub.get("id") is not None:
            claim_vid = int(sub["id"])
        if sub.get("name"):
            owner_name = str(sub["name"])
    elif isinstance(sub, str):
        # Handle newer string-sub tokens
        if sub.isdigit():
            claim_vid = int(sub)

    # Also accept explicit vendor_id claim when present
    if claims.get("vendor_id") is not None:
        try:
            claim_vid = int(claims.get("vendor_id"))
        except (TypeError, ValueError):
            pass

    _auth_debug(
        "session_owner_claims_resolved",
        vendor_id=vendor_id,
        claim_vendor_id=claim_vid,
        owner_name=owner_name,
    )
    if claim_vid != vendor_id:
        return jsonify({"error": "Vendor mismatch"}), 403

    payload = create_access_token_payload(
        vendor_id=vendor_id,
        staff_id=f"owner-{vendor_id}",
        name=owner_name,
        role="owner",
    )
    return jsonify(payload), 200


@bp_access.post("/unlock")
def unlock_staff_session(vendor_id: int):
    _, err = _ensure_vendor_exists(vendor_id)
    if err:
        return err

    body = request.get_json(silent=True) or {}
    pin = str(body.get("pin", "")).strip()
    _auth_debug("unlock_start", vendor_id=vendor_id, pin_length=len(pin))
    if not pin:
        return jsonify({"error": "pin is required"}), 400
    if not is_valid_pin_format(pin):
        return jsonify({"error": "pin must be 4 digits"}), 400

    staff = verify_staff_pin(vendor_id, pin)
    if not staff:
        _auth_debug("unlock_failed_invalid_pin", vendor_id=vendor_id)
        return jsonify({"error": "Invalid PIN"}), 401

    _auth_debug("unlock_success", vendor_id=vendor_id, staff_id=staff.id, role=staff.role)
    payload = create_access_token_payload(
        vendor_id=vendor_id,
        staff_id=staff.id,
        name=staff.name,
        role=staff.role,
    )
    return jsonify(payload), 200


@bp_access.get("/staff")
@jwt_required()
def list_staff(vendor_id: int):
    gate = _require_permission(vendor_id, "staff.manage")
    if gate:
        return gate

    records = (
        VendorStaff.query
        .filter_by(vendor_id=vendor_id)
        .order_by(VendorStaff.created_at.asc())
        .all()
    )
    return jsonify([r.to_dict(include_pin=True) for r in records]), 200


@bp_access.post("/staff")
@jwt_required()
def create_staff_member(vendor_id: int):
    gate = _require_permission(vendor_id, "staff.manage")
    if gate:
        return gate

    body = request.get_json(silent=True) or {}
    role = str(body.get("role", "staff")).strip().lower()
    try:
        name = normalize_staff_name(body.get("name"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if role not in VALID_ROLES or role == "owner":
        return jsonify({"error": "role must be staff or manager"}), 400

    try:
        phone = normalize_staff_phone(body.get("phone"))
        email = normalize_staff_email(body.get("email"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if not phone and not email:
        return jsonify({"error": "phone or email is required"}), 400

    conflict = find_staff_contact_conflict(vendor_id, phone, email)
    if conflict:
        return jsonify({"error": conflict}), 409

    try:
        created = create_staff(vendor_id, name, role, phone=phone, email=email)
        return jsonify(created), 201
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "Another employee already uses this phone or email"}), 409
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@bp_access.patch("/staff/<int:staff_id>")
@jwt_required()
def update_staff_member(vendor_id: int, staff_id: int):
    body = request.get_json(silent=True) or {}
    _auth_debug(
        "staff_update_start",
        vendor_id=vendor_id,
        staff_id=staff_id,
        keys=sorted(list(body.keys())),
        has_pin=("pin" in body),
    )

    gate = _require_permission(vendor_id, "staff.manage")
    if gate:
        _auth_debug("staff_update_permission_denied", vendor_id=vendor_id, staff_id=staff_id)
        return gate

    staff = VendorStaff.query.filter_by(id=staff_id, vendor_id=vendor_id).first()
    if not staff:
        _auth_debug("staff_update_not_found", vendor_id=vendor_id, staff_id=staff_id)
        return jsonify({"error": "Staff not found"}), 404

    if "name" in body:
        try:
            name = normalize_staff_name(body.get("name"))
        except ValueError as e:
            _auth_debug("staff_update_invalid_name", vendor_id=vendor_id, staff_id=staff_id)
            return jsonify({"error": "name cannot be empty" if str(e) == "name is required" else str(e)}), 400
        staff.name = name

    if "phone" in body or "email" in body:
        try:
            phone = normalize_staff_phone(body["phone"]) if "phone" in body else staff.phone
            email = normalize_staff_email(body["email"]) if "email" in body else staff.email
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        if not phone and not email and staff.role != "owner":
            return jsonify({"error": "phone or email is required"}), 400
        conflict = find_staff_contact_conflict(vendor_id, phone, email, exclude_staff_id=staff.id)
        if conflict:
            return jsonify({"error": conflict}), 409
        staff.phone = phone
        staff.email = email

    if "role" in body:
        role = str(body.get("role", "")).strip().lower()
        if role not in VALID_ROLES or role == "owner":
            _auth_debug("staff_update_invalid_role", vendor_id=vendor_id, staff_id=staff_id, role=role)
            return jsonify({"error": "role must be staff or manager"}), 400
        staff.role = role

    if "is_active" in body:
        staff.is_active = bool(body.get("is_active"))

    if "pin" in body:
        new_pin = str(body.get("pin", "")).strip()
        if not is_valid_pin_format(new_pin):
            _auth_debug(
                "staff_update_invalid_pin_format",
                vendor_id=vendor_id,
                staff_id=staff_id,
                pin_length=len(new_pin),
            )
            return jsonify({"error": "pin must be 4 digits"}), 400
        if is_pin_in_use(vendor_id, new_pin, exclude_staff_id=staff.id):
            _auth_debug("staff_update_pin_in_use", vendor_id=vendor_id, staff_id=staff_id)
            return jsonify({"error": "pin already in use"}), 409
        staff.pin_code = new_pin
        staff.pin_hash = generate_password_hash(new_pin)

    generated_pin = None
    if body.get("regenerate_pin") is True:
        generated_pin = generate_unique_pin(vendor_id)
        staff.pin_code = generated_pin
        staff.pin_hash = generate_password_hash(generated_pin)

    try:
        db.session.commit()
    except IntegrityError as e:
        db.session.rollback()
        _auth_debug(
            "staff_update_integrity_error",
            vendor_id=vendor_id,
            staff_id=staff_id,
            error=str(e),
        )
        return jsonify({"error": "PIN already in use or invalid update"}), 409
    except Exception as e:
        db.session.rollback()
        _auth_debug(
            "staff_update_commit_error",
            vendor_id=vendor_id,
            staff_id=staff_id,
            error=str(e),
        )
        return jsonify({"error": "Failed to update staff"}), 500
    _auth_debug(
        "staff_update_success",
        vendor_id=vendor_id,
        staff_id=staff_id,
        role=staff.role,
        is_active=staff.is_active,
        has_pin=bool(staff.pin_code),
    )

    payload = staff.to_dict(include_pin=True)
    if generated_pin:
        payload["generated_pin"] = generated_pin
    return jsonify(payload), 200


@bp_access.delete("/staff/<int:staff_id>")
@jwt_required()
def delete_staff_member(vendor_id: int, staff_id: int):
    gate = _require_permission(vendor_id, "staff.manage")
    if gate:
        return gate

    staff = VendorStaff.query.filter_by(id=staff_id, vendor_id=vendor_id).first()
    if not staff:
        return jsonify({"error": "Staff not found"}), 404

    db.session.delete(staff)
    db.session.commit()
    return jsonify({"deleted": True, "id": staff_id}), 200


@bp_access.get("/role-permissions")
@jwt_required()
def get_permissions(vendor_id: int):
    gate = _require_permission(vendor_id, "staff.manage")
    if gate:
        return gate

    matrix = get_role_permissions(vendor_id)
    return jsonify({
        "permissions": ALL_PERMISSIONS,
        "matrix": matrix,
    }), 200


@bp_access.put("/role-permissions")
@jwt_required()
def update_permissions(vendor_id: int):
    gate = _require_permission(vendor_id, "staff.manage")
    if gate:
        return gate

    body = request.get_json(silent=True) or {}
    matrix = body.get("matrix")
    if not isinstance(matrix, dict):
        return jsonify({"error": "matrix must be an object"}), 400

    updated = set_role_permissions(vendor_id, matrix)
    return jsonify({"matrix": updated}), 200


@bp_access.delete("/role-permissions")
@jwt_required()
def reset_permissions(vendor_id: int):
    gate = _require_permission(vendor_id, "staff.manage")
    if gate:
        return gate

    matrix = reset_role_permissions(vendor_id)
    return jsonify({"matrix": matrix}), 200


@bp_access.get("/session")
@jwt_required()
def current_staff_session(vendor_id: int):
    """What the signed-in person may do right now; the dashboard renews its token when this differs."""
    from app.controllers.cafe_wallet_controller import staff_session
    from app.services.cafe_wallet_service import CafeError
    try:
        actor, role = staff_session(vendor_id)
    except CafeError as error:
        db.session.rollback()
        return jsonify(error=error.message), error.status
    return jsonify(vendor_id=vendor_id, staff={
        **actor, "role": role, "permissions": sorted(get_role_permissions(vendor_id).get(role, []))}), 200


@bp_access.post("/session/refresh")
@jwt_required()
def refresh_staff_session(vendor_id: int):
    from datetime import datetime
    from app.models.cafe_wallet import CafeStaffSession
    from app.controllers.cafe_wallet_controller import staff_session

    claims = get_jwt()
    # Lock the same row used by logout and expiry before checking its status.
    session = CafeStaffSession.query.filter_by(jti=claims.get('jti')).populate_existing().with_for_update().first()
    if not session or session.closed_at or session.expires_at <= datetime.utcnow():
        return jsonify(error="Unlock your staff session again"), 401
    from app.services.cafe_wallet_service import CafeError
    try:
        # Any active member may renew: requiring a page permission here would sign people out
        # whenever the owner turns that page off for their role.
        actor, _role = staff_session(vendor_id)
    except CafeError as error:
        db.session.rollback()
        return jsonify(error=error.message), error.status
    if session.vendor_id != vendor_id or session.actor_id != actor['id']:
        return jsonify(error="Session identity mismatch"), 403
    if actor['id'] == f"owner-{vendor_id}" and claims['staff']['role'] == 'owner':
        name, role = session.actor_name, 'owner'
    else:
        member = VendorStaff.query.filter_by(id=actor['id'], vendor_id=vendor_id, is_active=True).first()
        if not member:
            return jsonify(error="Staff account is disabled"), 403
        name, role = member.name, member.role
    return jsonify(create_access_token_payload(vendor_id, actor['id'], name, role, session=session))


@bp_access.post('/owner/security')
@jwt_required()
def change_owner_security(vendor_id):
    """Owner credentials are scoped by the signed session, never a supplied email."""
    import secrets
    from sqlalchemy import text
    from werkzeug.security import check_password_hash
    from app.controllers.cafe_wallet_controller import staff_actor
    from app.services.cafe_wallet_service import CafeError, audit
    if (get_jwt().get('staff') or {}).get('role')!='owner' or (get_jwt().get('staff') or {}).get('id')!=f'owner-{vendor_id}':
        raise CafeError('Only the owner can change owner credentials',403)
    actor=staff_actor(vendor_id,'account.manage')
    data=request.get_json(silent=True)
    if not isinstance(data,dict):raise CafeError('Supply a JSON object')
    kind=data.get('kind');current=data.get('current_password');value=data.get('new_value');confirm=data.get('confirm_value')
    if kind not in ('password','pin') or not all(isinstance(v,str) for v in (current,value,confirm)):
        raise CafeError('Complete all security fields')
    if value!=confirm:raise CafeError('Confirmation does not match')
    if kind=='password' and not 8<=len(value)<=128:raise CafeError('Password must contain 8–128 characters')
    if kind=='pin' and (not value.isascii() or not value.isdigit() or len(value)!=4):raise CafeError('PIN must contain exactly four digits')
    vendor=Vendor.query.filter_by(id=vendor_id).with_for_update().first()
    if not vendor:raise CafeError('Cafe not found',404)
    rows=db.session.execute(text("""SELECT p.id,p.password FROM password_manager p JOIN vendors v ON v.id=p.parent_id
        WHERE p.parent_type='vendor' AND (v.id=:vid OR (:account IS NOT NULL AND v.account_id=:account))
        ORDER BY p.id"""+(' FOR UPDATE OF p' if db.engine.dialect.name=='postgresql' else '')),{'vid':vendor_id,'account':vendor.account_id}).mappings().all()
    def matches(stored):
        if not stored:return False
        if secrets.compare_digest(str(stored).encode(),current.encode()):return True
        try:return check_password_hash(stored,current)
        except (ValueError,TypeError):return False
    # Match the login service's canonical account credential, then synchronize linked cafes.
    if not current or not rows or not matches(rows[0]['password']):raise CafeError('Current owner password is incorrect',400)
    if kind=='password':
        if secrets.compare_digest(value.encode(),current.encode()):raise CafeError('Choose a different password')
        # Matches the login service's existing account-wide credential storage contract.
        for row in rows:db.session.execute(text('UPDATE password_manager SET password=:value,must_change_password=false WHERE id=:id'),{'value':value,'id':row['id']})
    else:
        if is_pin_in_use(vendor_id,value):raise CafeError('This PIN is already used by a team member',409)
        existing=db.session.execute(text('SELECT id FROM vendor_pins WHERE vendor_id=:vid'+(' FOR UPDATE' if db.engine.dialect.name=='postgresql' else '')),{'vid':vendor_id}).scalar()
        if db.session.execute(text('SELECT 1 FROM vendor_pins WHERE pin_code=:pin AND vendor_id<>:vid'),{'pin':value,'vid':vendor_id}).first():raise CafeError('Choose another PIN',409)
        if existing:db.session.execute(text('UPDATE vendor_pins SET pin_code=:pin WHERE vendor_id=:vid'),{'pin':value,'vid':vendor_id})
        else:db.session.execute(text('INSERT INTO vendor_pins(vendor_id,pin_code) VALUES(:vid,:pin)'),{'pin':value,'vid':vendor_id})
    audit(vendor_id,actor,'owner.credentials_changed',{'kind':kind})
    try:db.session.commit()
    except IntegrityError:
        db.session.rollback();raise CafeError('Credentials changed concurrently. Please retry with another PIN.',409)
    return jsonify(success=True,message='Owner '+kind+' updated.')
