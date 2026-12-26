"""Bank details, payouts, reports and customer lists need a sign-in for that cafe, always."""
from datetime import datetime, timedelta

import jwt
import pytest
from flask import Flask, jsonify
from flask_jwt_extended import JWTManager

from app.middleware import rbac_guard
from app.services import rbac_service

KEY = "test-signing-key-of-at-least-32-bytes!!"
STAFF = rbac_service.DEFAULT_ROLE_PERMISSIONS["staff"]

PRIVATE = [
    ("GET", "/api/vendor/7/bank-details"), ("POST", "/api/vendor/7/bank-details"), ("PUT", "/api/vendor/7/bank-details"),
    ("GET", "/api/vendor/7/bank-details/history"), ("GET", "/api/vendor/7/payouts"), ("POST", "/api/vendor/7/payouts"),
    ("GET", "/api/vendor/7/settlements/summary"), ("GET", "/api/transactionReport/7/20261226/20261201"),
    ("GET", "/api/vendor/7/knowYourGamer"), ("GET", "/api/vendor/7/knowYourGamer/stats"),
    ("GET", "/api/vendor/7/knowYourGamer/12"), ("GET", "/api/vendor/7/payment-methods/stats"),
    ("GET", "/api/vendor/7/tax-profile"), ("PUT", "/api/vendor/7/tax-profile"),
    ("PATCH", "/api/vendor/7/business-details"), ("GET", "/api/vendor/7/notification-preferences"),
    ("PUT", "/api/vendor/7/notification-preferences"), ("POST", "/api/vendor/7/update-profile-image"),
    ("DELETE", "/api/vendor/7/delete-profile-image"),
]
FRONT_DESK = [
    "/api/getLandingPage/vendor/7", "/api/getConsoles/vendor/7", "/api/vendor/7/dashboard", "/api/vendor/7/console-pricing",
    "/api/vendor/7/extras/categories", "/api/vendor/7/passes/by-mode", "/api/vendor/7/available-games",
    "/api/vendor/7/vendor-games",
]


def bearer(**claims):
    now = datetime.utcnow()
    token = jwt.encode({"iat": now, "exp": now + timedelta(hours=1), "jti": "t", "type": "access", "fresh": False, **claims},
                       KEY, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


def owner(vendor_id=7):
    return bearer(sub={"id": vendor_id, "type": "vendor", "email": "o@example.com"})


def staff(vendor_id=7):
    return bearer(sub="3", scope="vendor_access", vendor_id=vendor_id, staff={"id": "3", "role": "staff"})


@pytest.fixture
def client(monkeypatch):
    app = Flask(__name__)
    app.config.update(JWT_SECRET_KEY=KEY, JWT_VERIFY_SUB=False)
    JWTManager(app)
    app.before_request(rbac_guard.enforce_rbac_permissions)
    monkeypatch.setattr(rbac_service, "staff_role", lambda vendor_id, member: member.get("role"))
    monkeypatch.setattr(rbac_service, "get_role_permissions", lambda vendor_id: {"staff": STAFF})

    @app.route("/api/booking/<int:vendor_id>/details")
    def details(vendor_id):
        return rbac_guard.refuse_other_cafes(vendor_id) or jsonify(ok=True)

    @app.route("/api/<path:rest>", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    def anything(rest):
        return jsonify(ok=True)
    return app.test_client()


@pytest.mark.parametrize("method,path", PRIVATE)
def test_private_routes_need_this_cafes_sign_in(client, method, path):
    call = lambda headers=None: client.open(path, method=method, headers=headers).status_code
    assert call() == 401
    assert call({"Authorization": "Bearer nonsense"}) == 401
    assert call(owner(8)) == 403
    assert call(staff(8)) == 403
    assert call(bearer(sub={"id": 7, "type": "user"})) == 403  # a gamer whose user id is the cafe's id
    assert call(owner()) == 200


def test_staff_see_only_what_their_role_allows(client):
    assert client.get("/api/vendor/7/bank-details", headers=staff()).status_code == 403
    assert client.get("/api/transactionReport/7/20261226/20261201", headers=staff()).status_code == 403
    assert client.get("/api/vendor/7/knowYourGamer", headers=staff()).status_code == 200
    assert client.get("/api/vendor/7/tax-profile", headers=staff()).status_code == 200
    assert client.put("/api/vendor/7/tax-profile", headers=staff()).status_code == 403


@pytest.mark.parametrize("path", FRONT_DESK)
def test_front_desk_reads_work_for_every_role(client, path):
    assert client.get(path, headers=staff()).status_code == 200
    assert client.get(path, headers=owner()).status_code == 200
    assert client.get(path, headers=owner(8)).status_code == 403
    assert client.get(path).status_code == 200  # dashboards left open since before the change
    client.application.config["RBAC_ENFORCEMENT"] = True
    assert client.get(path).status_code == 401


def test_editing_still_needs_the_permission(client):
    assert client.post("/api/vendor/7/extras/category", headers=staff()).status_code == 403
    assert client.post("/api/vendor/7/console-pricing", headers=staff()).status_code == 403


def test_hash_app_can_list_passes(client):
    client.application.config["RBAC_ENFORCEMENT"] = True
    assert client.get("/api/vendor/7/passes").status_code == 200
    assert client.get("/api/vendor/7/passes", headers=bearer(uid="x")).status_code == 200


def test_booking_details_are_refused_to_other_cafes(client):
    assert client.get("/api/booking/7/details", headers=staff()).status_code == 200
    assert client.get("/api/booking/7/details", headers=owner(8)).status_code == 403
    assert client.get("/api/booking/7/details").status_code == 200
    client.application.config["RBAC_ENFORCEMENT"] = True
    assert client.get("/api/booking/7/details").status_code == 401
