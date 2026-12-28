import re
import time
from flask import current_app, jsonify, request
from flask_jwt_extended import verify_jwt_in_request, get_jwt

from app.services.rbac_service import claim_vendor_id, claims_permissions


# Any signed-in owner or staff member of the cafe. Used for reads the Front Desk needs whatever the
# role may edit, e.g. staff who cannot change prices still have to see them.
CAFE_MEMBER = "cafe.member"

# method, regex path, permission (or a tuple of permissions, any of which is enough)
RBAC_ROUTE_RULES = [
    *[(method, r"^/api/vendor/(?P<vendor_id>\d+)/(pricing-offers(?:/\d+)?|controller-pricing|squad-pricing-rules)$", "pricing.manage") for method in ("POST", "PUT", "PATCH", "DELETE")],
    ("GET", r"^/api/getConsoles/vendor/(?P<vendor_id>\d+)$", CAFE_MEMBER),
    ("POST", r"^/api/addConsole$", "gaming.manage"),
    ("DELETE", r"^/api/console/(?P<vendor_id>\d+)/\d+$", "gaming.manage"),
    ("PUT", r"^/api/console/update/vendor/(?P<vendor_id>\d+)$", "gaming.manage"),
    ("PUT", r"^/api/vendor/(?P<vendor_id>\d+)/console-screen-sizes$", "gaming.manage"),
    ("PUT", r"^/api/vendor/(?P<vendor_id>\d+)/consoles/\d+/out-of-service$", "gaming.manage"),
    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/station-map$", "dashboard.view"),
    ("PUT", r"^/api/vendor/(?P<vendor_id>\d+)/station-map$", "gaming.manage"),

    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/dashboard$", CAFE_MEMBER),
    ("GET", r"^/api/getLandingPage/vendor/(?P<vendor_id>\d+)$", CAFE_MEMBER),

    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/console-pricing$", CAFE_MEMBER),
    ("POST", r"^/api/vendor/(?P<vendor_id>\d+)/console-pricing$", "pricing.manage"),

    ("GET", r"^/api/transactionReport/(?P<vendor_id>\d+)/\d{8}/.+$", "transactions.view"),

    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/knowYourGamer$", "gamers.view"),
    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/knowYourGamer/stats$", "gamers.view"),
    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/knowYourGamer/\d+$", "gamers.view"),

    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/extras/categories$", CAFE_MEMBER),
    ("POST", r"^/api/vendor/(?P<vendor_id>\d+)/extras/category$", "extras.manage"),
    ("POST", r"^/api/vendor/(?P<vendor_id>\d+)/extras/category/\d+/menu$", "extras.manage"),
    ("PUT", r"^/api/vendor/(?P<vendor_id>\d+)/extras/category/\d+$", "extras.manage"),
    ("DELETE", r"^/api/vendor/(?P<vendor_id>\d+)/extras/category/\d+$", "extras.manage"),
    ("PUT", r"^/api/vendor/(?P<vendor_id>\d+)/extras/category/\d+/menu/\d+$", "extras.manage"),
    ("DELETE", r"^/api/vendor/(?P<vendor_id>\d+)/extras/category/\d+/menu/\d+$", "extras.manage"),
    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/extra-services/photo-suggestions$", "extras.manage"),
    ("PATCH", r"^/api/vendor/(?P<vendor_id>\d+)/extra-services/category/\d+/menu/\d+/inventory$", "extras.manage"),
    *[(method, r"^/api/vendor/(?P<vendor_id>\d+)/extra-services/category/\d+/menu/\d+$", "extras.manage") for method in ("PUT", "PATCH")],

    # GET passes has no rule: the Hash app shows a cafe's passes to gamers.
    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/passes/by-mode$", CAFE_MEMBER),
    ("POST", r"^/api/vendor/(?P<vendor_id>\d+)/passes$", "passes.manage"),
    ("PUT", r"^/api/vendor/(?P<vendor_id>\d+)/passes/\d+$", "passes.manage"),
    ("DELETE", r"^/api/vendor/(?P<vendor_id>\d+)/passes/\d+$", "passes.manage"),

    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/available-games$", CAFE_MEMBER),
    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/vendor-games$", CAFE_MEMBER),
    ("POST", r"^/api/vendor/(?P<vendor_id>\d+)/vendor-games$", "games.manage"),
    ("PUT", r"^/api/vendor/(?P<vendor_id>\d+)/vendor-games/\d+$", "games.manage"),
    ("DELETE", r"^/api/vendor/(?P<vendor_id>\d+)/vendor-games/\d+$", "games.manage"),
    ("DELETE", r"^/api/vendor/(?P<vendor_id>\d+)/games/\d+/bulk-delete$", "games.manage"),

    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/bank-details$", "account.manage"),
    ("POST", r"^/api/vendor/(?P<vendor_id>\d+)/bank-details$", "account.manage"),
    ("PUT", r"^/api/vendor/(?P<vendor_id>\d+)/bank-details$", "account.manage"),
    ("PATCH", r"^/api/vendor/(?P<vendor_id>\d+)/business-details$", "account.manage"),
    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/public-profile$", CAFE_MEMBER),
    ("PUT", r"^/api/vendor/(?P<vendor_id>\d+)/public-profile$", "account.manage"),
    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/notification-preferences$", "account.manage"),
    ("PUT", r"^/api/vendor/(?P<vendor_id>\d+)/notification-preferences$", "account.manage"),
    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/settlements/summary$", "transactions.view"),
    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/bank-details/history$", "account.manage"),
    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/payouts$", "account.manage"),
    ("POST", r"^/api/vendor/(?P<vendor_id>\d+)/payouts$", "account.manage"),
    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/payment-methods/stats$", "transactions.view"),
    ("GET", r"^/api/vendor/(?P<vendor_id>\d+)/tax-profile$", CAFE_MEMBER),
    # Edited from My Account and from the Pricing page.
    ("PUT", r"^/api/vendor/(?P<vendor_id>\d+)/tax-profile$", ("account.manage", "pricing.manage")),
    ("POST", r"^/api/vendor/(?P<vendor_id>\d+)/update-profile-image$", "account.manage"),
    ("DELETE", r"^/api/vendor/(?P<vendor_id>\d+)/delete-profile-image$", "account.manage"),
]

# Money, tax, customer and account data: a sign-in for this cafe is always required, whatever
# RBAC_ENFORCEMENT says. Everything else in RBAC_ROUTE_RULES still answers calls without a token
# until that switch is on, because dashboards left open since before 2026-12 send none.
ALWAYS_SIGNED_IN = re.compile(
    r"^/api/(transactionReport/\d+/|vendor/\d+/(bank-details|payouts|settlements|payment-methods/stats|knowYourGamer"
    r"|tax-profile|notification-preferences|business-details|public-profile|update-profile-image|delete-profile-image)(/|$))"
)


COMPILED_RULES = [(method, re.compile(pattern), permission) for method, pattern, permission in RBAC_ROUTE_RULES]


def _extract_vendor_id_from_request(path: str, path_match: re.Match):
    if path_match and path_match.groupdict().get("vendor_id"):
        return int(path_match.group("vendor_id"))

    if path == "/api/addConsole":
        payload = request.get_json(silent=True) or {}
        vendor_id = payload.get("vendorId") or payload.get("vendor_id")
        if vendor_id is not None:
            try:
                return int(vendor_id)
            except (TypeError, ValueError):
                return None

    return None


_open_route_logged = {}


def _log_open_route():
    """One warning per route every 15 minutes for calls that RBAC_ENFORCEMENT=true would refuse."""
    rule = f"{request.method} {request.url_rule.rule if request.url_rule else request.path}"
    now = time.monotonic()
    if now - _open_route_logged.get(rule, -900) < 900:
        return
    _open_route_logged[rule] = now
    current_app.logger.warning("open_route %s origin=%s client=%s", rule,
                               request.headers.get("Origin"), request.headers.get("X-Client-Source"))


def enforce_rbac_permissions():
    if request.method == "OPTIONS":
        return None

    path = request.path

    # skip auth endpoints and non-api routes
    if not path.startswith("/api/"):
        return None
    if path.startswith("/api/vendor/") and "/access" in path:
        return None

    matched_rule = None
    match_obj = None
    for method, pattern, permission in COMPILED_RULES:
        if method != request.method:
            continue
        found = pattern.match(path)
        if found:
            matched_rule = (method, pattern, permission)
            match_obj = found
            break

    if not matched_rule:
        return None

    _, _, required_permission = matched_rule
    vendor_id = _extract_vendor_id_from_request(path, match_obj)
    if vendor_id is None:
        return jsonify({"error": "Unable to infer vendor_id for RBAC check"}), 400

    pricing_change = required_permission == "pricing.manage" and request.method != "GET"
    auth_header = request.headers.get("Authorization")
    enforcement_enabled = bool(current_app.config.get("RBAC_ENFORCEMENT", False)) or pricing_change or bool(ALWAYS_SIGNED_IN.match(path))

    # Backward compatible mode: if no header and enforcement disabled, bypass.
    if not enforcement_enabled and not auth_header:
        _log_open_route()
        return None

    try:
        verify_jwt_in_request()
        claims = get_jwt() or {}
    except Exception:
        return jsonify({"error": "Authorization required"}), 401

    claim_vid = claim_vendor_id(claims)
    if claim_vid is not None and claim_vid != vendor_id:
        return jsonify({"error": "Vendor mismatch"}), 403

    if pricing_change:
        subject = claims.get('sub')
        if claims.get('scope') != 'vendor_access' and not (isinstance(subject, dict) and subject.get('type') == 'vendor'):
            return jsonify(error='A cafe staff or owner identity is required'), 403
        if claim_vid != vendor_id:
            return jsonify(error='Vendor mismatch'), 403
    permissions = claims_permissions(claims, vendor_id)
    if required_permission == CAFE_MEMBER:
        allowed = bool(permissions)
    elif isinstance(required_permission, tuple):
        allowed = any(permission in permissions for permission in required_permission)
    else:
        allowed = required_permission in permissions
    if not allowed:
        return jsonify({
            "error": "Forbidden",
            "required_permission": required_permission,
        }), 403

    return None


def refuse_other_cafes(vendor_id):
    """For views whose path names no cafe: a (response, status) to return, or None to go on.

    ``vendor_id`` is the cafe that owns what was asked for.
    """
    if not request.headers.get("Authorization") and not current_app.config.get("RBAC_ENFORCEMENT", False):
        _log_open_route()
        return None
    try:
        verify_jwt_in_request()
        permissions = claims_permissions(get_jwt() or {}, vendor_id)
    except Exception:
        return jsonify({"error": "Authorization required"}), 401
    return None if permissions else (jsonify({"error": "Forbidden"}), 403)
