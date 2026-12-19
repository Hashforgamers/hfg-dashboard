"""Public demo: read-only guard and the nightly cleanup safety net.

The cleanup test needs Postgres: set DEMO_TEST_DATABASE_URL, e.g.
postgresql+psycopg2://postgres@127.0.0.1:55432/demo_test
"""
import os
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from flask import Flask, jsonify
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

os.environ.setdefault("DEMO_VENDOR_IDS", "41,98")

from app.services.demo_cleanup import run_cleanup, today_start_utc  # noqa: E402
from app.services.demo_mode import install_demo_guard, not_demo_sql, side_effects_blocked  # noqa: E402


def token(**claims):
    return "Bearer " + jwt.encode({"sub": {"id": 41, "type": "vendor"}, **claims}, "k" * 32, algorithm="HS256")


@pytest.fixture
def client():
    app = Flask(__name__)

    @app.route("/api/vendor/<int:vendor_id>/thing", methods=["GET", "POST", "PATCH", "DELETE"])
    def thing(vendor_id):
        return jsonify(ok=True, vendor_id=vendor_id)

    @app.post("/api/bookings")
    def bookings():
        return jsonify(ok=True)

    install_demo_guard(app)
    return app.test_client()


def test_demo_token_cannot_write(client):
    demo = {"Authorization": token(demo=True, scope="demo_read")}
    for method in ("post", "patch", "delete"):
        res = getattr(client, method)("/api/vendor/41/thing", json={}, headers=demo)
        assert res.status_code == 403
        assert res.json == {"demo": True, "message": "Demo mode: changes are not saved"}
    assert client.post("/api/bookings", json={"vendor_id": 41}, headers=demo).status_code == 403


def test_demo_token_reads_only_demo_cafes(client):
    demo = {"Authorization": token(demo=True, scope="demo_read")}
    assert client.get("/api/vendor/41/thing", headers=demo).status_code == 200
    assert client.get("/api/vendor/98/thing", headers=demo).status_code == 200
    assert client.get("/api/vendor/7/thing", headers=demo).status_code == 403
    assert client.get("/api/vendor/41/thing?vendor_id=7", headers=demo).status_code == 403


def test_demo_token_from_other_origin_is_refused(client):
    headers = {"Authorization": token(demo=True), "Origin": "https://evil.example"}
    assert client.get("/api/vendor/41/thing", headers=headers).status_code == 403
    headers["Origin"] = "https://demo.hashforgamers.com"
    assert client.get("/api/vendor/41/thing", headers=headers).status_code == 200


def test_regular_tokens_and_anonymous_calls_are_untouched(client, monkeypatch):
    assert client.post("/api/vendor/41/thing", json={}, headers={"Authorization": token()}).status_code == 200
    assert client.post("/api/vendor/7/thing", json={}).status_code == 200
    assert client.post("/api/vendor/41/thing", json={}).status_code == 200
    monkeypatch.setenv("DEMO_BLOCK_ANON_WRITES", "true")
    assert client.post("/api/vendor/41/thing", json={}).status_code == 403
    assert client.post("/api/vendor/7/thing", json={}).status_code == 200


def test_helpers():
    assert side_effects_blocked(41) and side_effects_blocked("98") and not side_effects_blocked(7)
    assert not_demo_sql("v.id") == "(v.id IS NULL OR v.id NOT IN (41, 98))"


def test_today_start_is_midnight_ist():
    now = datetime(2026, 12, 19, 18, 25, tzinfo=timezone.utc)  # 23:55 IST
    assert today_start_utc(now) == datetime(2026, 12, 18, 18, 30)


DB_URL = os.getenv("DEMO_TEST_DATABASE_URL")


@pytest.mark.skipif(not DB_URL, reason="DEMO_TEST_DATABASE_URL not set")
def test_cleanup_deletes_only_todays_demo_activity():
    engine = create_engine(DB_URL)
    since = today_start_utc()
    today, old = since + timedelta(hours=2), since - timedelta(days=2)
    with engine.begin() as c:
        for t in ("bookings", "available_games", "transactions", "cafe_play_sessions", "consoles",
                  "booking_extra_services", "vendor_41_dashboard"):
            c.execute(text(f"DROP TABLE IF EXISTS {t} CASCADE"))
        c.execute(text("CREATE TABLE available_games(id int PRIMARY KEY, vendor_id int)"))
        c.execute(text("CREATE TABLE bookings(id int PRIMARY KEY, game_id int REFERENCES available_games(id), created_at timestamp)"))
        c.execute(text("CREATE TABLE booking_extra_services(id int PRIMARY KEY, booking_id int REFERENCES bookings(id))"))
        c.execute(text("CREATE TABLE vendor_41_dashboard(book_id int, book_status text)"))
        c.execute(text("CREATE TABLE transactions(id int PRIMARY KEY, vendor_id int, booking_id int REFERENCES bookings(id), created_at timestamp, booked_date date)"))
        c.execute(text("CREATE TABLE cafe_play_sessions(id int PRIMARY KEY, vendor_id int, created_at timestamp)"))
        c.execute(text("CREATE TABLE consoles(id int PRIMARY KEY, vendor_id int, created_at timestamp)"))
        c.execute(text("INSERT INTO available_games VALUES (1, 41), (2, 7)"))
        c.execute(text("INSERT INTO bookings VALUES (10, 1, :t), (11, 1, :o), (12, 2, :t)"), {"t": today, "o": old})
        c.execute(text("INSERT INTO booking_extra_services VALUES (1, 10), (2, 11), (3, 12)"))
        c.execute(text("INSERT INTO vendor_41_dashboard VALUES (10, 'upcoming'), (11, 'completed')"))
        c.execute(text("INSERT INTO transactions VALUES (1, 41, 10, :t, :d), (2, 41, 11, :o, :d), (3, 7, 12, :t, :d), (4, 98, NULL, :t, :d)"),
                  {"t": today, "o": old, "d": today.date()})
        c.execute(text("INSERT INTO cafe_play_sessions VALUES (1, 41, :t), (2, 41, :o), (3, 7, :t)"), {"t": today, "o": old})
        c.execute(text("INSERT INTO consoles VALUES (1, 41, :t)"), {"t": today})

    with Session(engine) as s:
        dry = run_cleanup(s, apply=False)
    assert dry["tables"]["bookings"] == 1 and dry["tables"]["transactions"] == 2  # 41 and 98, today
    with engine.connect() as c:
        assert c.execute(text("SELECT COUNT(*) FROM bookings")).scalar() == 3  # dry run kept everything

    with Session(engine) as s:
        report = run_cleanup(s, apply=True)
    assert report["applied"]
    with engine.connect() as c:
        ids = lambda t: sorted(r[0] for r in c.execute(text(f"SELECT {'book_id' if 'dashboard' in t else 'id'} FROM {t}")))
        assert ids("bookings") == [11, 12]
        assert ids("booking_extra_services") == [2, 3]
        assert ids("vendor_41_dashboard") == [11]
        assert ids("transactions") == [2, 3]
        assert ids("cafe_play_sessions") == [2, 3]
        assert ids("consoles") == [1]  # setup is never touched


def test_demo_token_reads_cafe_pages_as_owner(monkeypatch):
    from app.controllers import cafe_wallet_controller as cw
    from app.services.cafe_wallet_service import CafeError
    app = Flask(__name__)
    demo = {"sub": {"id": 41, "type": "vendor"}, "demo": True, "scope": "demo_read"}
    monkeypatch.setattr(cw, "get_jwt", lambda: demo)
    with app.test_request_context("/api/cafe/41/x", method="GET"):
        assert cw.staff_actor(41, "dashboard.view") == {"id": "owner-41", "name": "Demo owner"}
        with pytest.raises(CafeError):
            cw.staff_actor(7, "dashboard.view")
    with app.test_request_context("/api/cafe/41/x", method="POST"):
        with pytest.raises(CafeError):
            cw.staff_actor(41, "dashboard.view")


def test_instagram_and_meta_ads_read_as_not_connected_for_demo(monkeypatch):
    from app.services import instagram_service as ig
    from app.services import meta_ads_service as ads

    class Result:
        def mappings(self):
            return self

        def first(self):
            return {"vendor_id": 41, "username": "hashforgamers"}

    monkeypatch.setattr(ig.db.session, "execute", lambda *a, **k: Result())
    app = Flask(__name__)
    demo = jwt.encode({"sub": {"id": 41, "type": "vendor"}, "demo": True, "scope": "demo_read"}, "k" * 32, algorithm="HS256")
    with app.test_request_context("/api/vendors/41/instagram", headers={"Authorization": "Bearer " + demo}):
        assert ig._account(41, required=False) is None
        assert ads._connection(41, required=False) is None
        with pytest.raises(ig.InstagramError) as raised:
            ig._account(41)
        assert raised.value.code == "not_connected"
    with app.test_request_context("/api/vendors/41/instagram"):
        assert ig._account(41, required=False)["username"] == "hashforgamers"
