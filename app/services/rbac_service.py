import random
import re
from typing import Dict, List, Optional
from werkzeug.security import generate_password_hash, check_password_hash
from flask_jwt_extended import create_access_token
from sqlalchemy import func

from app.extension.extensions import db
from app.models.vendorStaff import VendorStaff
from app.models.vendorRolePermission import VendorRolePermission


Permission = str
Role = str

ALL_PERMISSIONS: List[Permission] = [
    "dashboard.view",
    "gaming.manage",
    "booking.manage",
    "transactions.view",
    "extras.manage",
    "gamers.view",
    "pricing.manage",
    "credit.manage",
    "passes.manage",
    "store.manage",
    "games.manage",
    "tournaments.manage",
    "reviews.manage",
    "account.manage",
    "staff.manage",
    "subscription.manage",
    "cafe.switch",
    "wallet.topup",
    "wallet.refund",
    "wallet.adjust",
    "pc.control",
    "pc.kiosk",
    "tv.manage",
    "pc.unlock",
]

# Added after cafes had already saved their own matrix. A save always stores every permission for
# the owner, so an owner row without one of these means the matrix is older than the permission:
# until the next save each role gets it if it holds the permission named here (the one that used to
# cover it), or by the role defaults when that is None.
LATE_PERMISSIONS = {"pc.control": None, "pc.unlock": None, "pc.kiosk": "gaming.manage", "tv.manage": "gaming.manage"}

DEFAULT_ROLE_PERMISSIONS: Dict[Role, List[Permission]] = {
    "owner": ALL_PERMISSIONS,
    "manager": [
        "wallet.topup",
        "wallet.refund",
        "dashboard.view",
        "gaming.manage",
        "booking.manage",
        "transactions.view",
        "extras.manage",
        "gamers.view",
        "pricing.manage",
    "credit.manage",
        "passes.manage",
        "store.manage",
        "games.manage",
        "tournaments.manage",
        "reviews.manage",
        "cafe.switch",
        "pc.control",
        "pc.unlock",
        "pc.kiosk",
        "tv.manage",
    ],
    "staff": [
        "wallet.topup",
        "dashboard.view",
        "booking.manage",
        "gaming.manage",
        "gamers.view",
        "store.manage",
        "games.manage",
        "pc.kiosk",
        "tv.manage",
    ],
}

VALID_ROLES = set(DEFAULT_ROLE_PERMISSIONS.keys())


def _normalize_matrix(data: Optional[Dict[str, List[str]]] = None) -> Dict[str, List[str]]:
    matrix = {
        "owner": list(DEFAULT_ROLE_PERMISSIONS["owner"]),
        "manager": list(DEFAULT_ROLE_PERMISSIONS["manager"]),
        "staff": list(DEFAULT_ROLE_PERMISSIONS["staff"]),
    }

    if not data:
        return matrix

    for role, perms in data.items():
        if role not in VALID_ROLES:
            continue
        clean = [p for p in set(perms or []) if p in ALL_PERMISSIONS]
        matrix[role] = clean

    # Always keep owner fully privileged to avoid missing new permissions (e.g., reviews.manage).
    if matrix.get("owner") is not None:
        matrix["owner"] = list(set(matrix["owner"]) | set(DEFAULT_ROLE_PERMISSIONS["owner"]))
    else:
        matrix["owner"] = list(DEFAULT_ROLE_PERMISSIONS["owner"])
    return matrix


def get_role_permissions(vendor_id: int) -> Dict[str, List[str]]:
    rows = VendorRolePermission.query.filter_by(vendor_id=vendor_id).all()
    if not rows:
        return _normalize_matrix()

    grouped = {"owner": [], "manager": [], "staff": []}
    for row in rows:
        if row.role in grouped and row.permission in ALL_PERMISSIONS:
            grouped[row.role].append(row.permission)

    for permission, parent in LATE_PERMISSIONS.items():
        if permission not in grouped["owner"]:
            for role, defaults in DEFAULT_ROLE_PERMISSIONS.items():
                granted = parent in grouped[role] if parent else permission in defaults
                if granted and permission not in grouped[role]:
                    grouped[role].append(permission)

    return _normalize_matrix(grouped)


def set_role_permissions(vendor_id: int, matrix: Dict[str, List[str]]) -> Dict[str, List[str]]:
    normalized = _normalize_matrix(matrix)

    VendorRolePermission.query.filter_by(vendor_id=vendor_id).delete(synchronize_session=False)
    for role, perms in normalized.items():
        for perm in perms:
            db.session.add(VendorRolePermission(vendor_id=vendor_id, role=role, permission=perm))
    db.session.commit()

    return normalized


def reset_role_permissions(vendor_id: int) -> Dict[str, List[str]]:
    VendorRolePermission.query.filter_by(vendor_id=vendor_id).delete(synchronize_session=False)
    db.session.commit()
    return _normalize_matrix()


def generate_unique_pin(vendor_id: int) -> str:
    active_staff = VendorStaff.query.filter_by(vendor_id=vendor_id).all()

    existing_plain = {s.pin_code for s in active_staff if s.pin_code}

    # Prefer plain-pin uniqueness when available, then fallback to hash check.
    for _ in range(200):
        candidate = str(random.randint(1000, 9999))
        if candidate in existing_plain:
            continue
        if all(not check_password_hash(s.pin_hash, candidate) for s in active_staff):
            return candidate

    return str(random.randint(1000, 9999))


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalize_staff_phone(value) -> Optional[str]:
    """Return an Indian mobile as 10 digits, or None when blank.

    Accepts +91 / 91 / 0 in front and spaces or dashes (same rule as hash-dashboard lib/validation.ts).
    Raises ValueError for anything else, such as 17 digits or a placeholder like 9999999999.
    """
    raw = str(value or "").strip()
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if re.fullmatch(r"[+\d\s()-]+", raw):
        if len(digits) == 12 and digits.startswith("91"):
            digits = digits[2:]
        elif len(digits) == 11 and digits.startswith("0"):
            digits = digits[1:]
        if (re.fullmatch(r"[6-9]\d{9}", digits) and not re.fullmatch(r"(\d)\1+", digits)
                and digits not in {"1234567890", "9876543210"}):
            return digits
    raise ValueError("phone must be a valid 10-digit Indian mobile number")


def normalize_staff_name(value) -> str:
    """Single-spaced name with letters, 2-60 characters. Raises ValueError otherwise."""
    name = " ".join(str(value or "").split())
    if not name:
        raise ValueError("name is required")
    if not 2 <= len(name) <= 60:
        raise ValueError("name must be 2 to 60 characters")
    if not any(ch.isalpha() for ch in name) or re.search(r"[\x00-\x1f<>]", name):
        raise ValueError("name must contain letters and no special characters like < >")
    return name


def normalize_staff_email(value) -> Optional[str]:
    """Return a lower-cased email, or None when blank. Raises ValueError when invalid."""
    raw = str(value or "").strip().lower()
    if not raw:
        return None
    if len(raw) > 255 or not _EMAIL_RE.match(raw):
        raise ValueError("email is not valid")
    return raw


def find_staff_contact_conflict(
    vendor_id: int,
    phone: Optional[str],
    email: Optional[str],
    exclude_staff_id: Optional[int] = None,
) -> Optional[str]:
    """Return an error message when another employee of this cafe already uses the phone or email."""
    checks = (("phone", phone, VendorStaff.phone), ("email", email, func.lower(VendorStaff.email)))
    for label, value, column in checks:
        if not value:
            continue
        query = VendorStaff.query.filter(VendorStaff.vendor_id == vendor_id, column == value)
        if exclude_staff_id is not None:
            query = query.filter(VendorStaff.id != exclude_staff_id)
        other = query.first()
        if other:
            return f"{other.name} already uses this {label}"
    return None


def create_staff(
    vendor_id: int,
    name: str,
    role: str,
    phone: Optional[str] = None,
    email: Optional[str] = None,
) -> dict:
    if role not in VALID_ROLES or role == "owner":
        raise ValueError("role must be manager or staff")

    pin = generate_unique_pin(vendor_id)
    staff = VendorStaff(
        vendor_id=vendor_id,
        name=name.strip(),
        role=role,
        phone=phone,
        email=email,
        pin_code=pin,
        pin_hash=generate_password_hash(pin),
        is_active=True,
    )
    db.session.add(staff)
    db.session.commit()

    payload = staff.to_dict(include_pin=True)
    payload["generated_pin"] = pin
    return payload


def verify_staff_pin(vendor_id: int, pin: str) -> Optional[VendorStaff]:
    staff = VendorStaff.query.filter_by(vendor_id=vendor_id, is_active=True).all()
    for member in staff:
        if member.pin_code and member.pin_code == pin:
            return member
        if check_password_hash(member.pin_hash, pin):
            return member
    return None


def is_valid_pin_format(pin: str) -> bool:
    return pin.isdigit() and len(pin) == 4


def is_pin_in_use(vendor_id: int, pin: str, exclude_staff_id: Optional[int] = None) -> bool:
    query = VendorStaff.query.filter_by(vendor_id=vendor_id)
    if exclude_staff_id is not None:
        query = query.filter(VendorStaff.id != exclude_staff_id)

    staff = query.all()
    for member in staff:
        if member.pin_code and member.pin_code == pin:
            return True
        if check_password_hash(member.pin_hash, pin):
            return True
    return False


def create_access_token_payload(vendor_id: int, staff_id: str, name: str, role: str, *, session=None) -> dict:
    role_matrix = get_role_permissions(vendor_id)
    permissions = role_matrix.get(role, [])

    token = create_access_token(
        identity=str(staff_id),
        additional_claims={
            **({"jti": session.jti} if session is not None else {}),
            "scope": "vendor_access",
            "vendor_id": vendor_id,
            "staff": {
                "id": str(staff_id),
                "name": name,
                "role": role,
                "permissions": permissions,
            },
        },
    )

    from datetime import datetime
    from flask import request
    from flask_jwt_extended import decode_token
    from app.models.cafe_wallet import CafeStaffSession
    from app.services.cafe_wallet_service import audit
    claims = decode_token(token)
    if session is None:
        db.session.add(CafeStaffSession(jti=claims['jti'], vendor_id=vendor_id,
            actor_id=str(staff_id), actor_name=name,
            expires_at=datetime.utcfromtimestamp(claims['exp'])))
    else:
        # Preserve the session identity so logout revokes every renewed token,
        # and simultaneous tabs cannot create orphaned staff sessions.
        session.expires_at = datetime.utcfromtimestamp(claims['exp'])
        session.actor_name = name
    audit(vendor_id, {'id': str(staff_id), 'name': name},
          'session.renewed' if session is not None else 'session.login',
          {'jti': claims['jti'], 'device': request.headers.get('User-Agent', '')[:300],
           'expires_at': claims['exp']})
    db.session.commit()
    return {
        "token": token,
        "vendor_id": vendor_id,
        "staff": {
            "id": str(staff_id),
            "name": name,
            "role": role,
            "permissions": permissions,
        },
    }


def claim_vendor_id(claims: dict) -> Optional[int]:
    if not claims:
        return None

    if claims.get("vendor_id") is not None:
        try:
            return int(claims["vendor_id"])
        except (TypeError, ValueError):
            pass

    vendor = claims.get("vendor")
    if isinstance(vendor, dict) and vendor.get("id") is not None:
        try:
            return int(vendor["id"])
        except (TypeError, ValueError):
            pass

    sub = claims.get("sub")
    # Gamer logins are signed with the same key: {"id": <user id>, "type": "user"} is not a cafe.
    if isinstance(sub, dict) and sub.get("type") == "vendor" and sub.get("id") is not None:
        try:
            return int(sub["id"])
        except (TypeError, ValueError):
            pass

    return None


def staff_role(vendor_id: int, staff: dict) -> Optional[str]:
    """Current role of a vendor_access token's staff member, or None when disabled or deleted."""
    if staff.get("role") == "owner":
        return "owner"
    try:
        staff_id = int(staff.get("id"))
    except (TypeError, ValueError):
        return None
    member = VendorStaff.query.filter_by(id=staff_id, vendor_id=vendor_id, is_active=True).first()
    return member.role if member else None


def claims_permissions(claims: dict, vendor_id: int) -> List[str]:
    if not claims:
        return []

    scope = claims.get("scope")
    if scope == "vendor_access":
        # The token's own list is a snapshot from sign-in; the owner may have changed access since.
        if claim_vendor_id(claims) != vendor_id:
            return []
        role = staff_role(vendor_id, claims.get("staff") or {})
        return get_role_permissions(vendor_id).get(role, []) if role else []

    # Backward compatibility: owner login token can act as full access for matching vendor.
    claim_vid = claim_vendor_id(claims)
    if claim_vid == vendor_id:
        return list(DEFAULT_ROLE_PERMISSIONS["owner"])

    return []
