"""Transactions page transport: gzip for big bodies and 304 on an unchanged poll."""
import gzip
import json

from flask import Flask, jsonify, request


def _app():
    from app.middleware.compression import gzip_large_json
    flask_app = Flask(__name__)
    flask_app.after_request(lambda response: gzip_large_json(response, 4096))

    @flask_app.get("/big")
    def big():
        body = [{"id": i, "userName": "Gamer", "amount": 100.0} for i in range(500)]
        response = flask_app.response_class(json.dumps(body), mimetype="application/json")
        response.set_etag("abc", weak=True)
        response.headers["Cache-Control"] = "private, no-cache"
        return response.make_conditional(request)

    @flask_app.get("/small")
    def small():
        return jsonify(ok=True)

    return flask_app


def test_big_json_is_gzipped_when_accepted():
    client = _app().test_client()
    response = client.get("/big", headers={"Accept-Encoding": "gzip, br"})
    assert response.headers["Content-Encoding"] == "gzip"
    assert "Accept-Encoding" in response.headers["Vary"]
    assert len(json.loads(gzip.decompress(response.get_data()))) == 500


def test_plain_when_gzip_not_accepted_or_small():
    client = _app().test_client()
    assert "Content-Encoding" not in client.get("/big").headers
    assert "Content-Encoding" not in client.get("/small", headers={"Accept-Encoding": "gzip"}).headers


def test_unchanged_report_answers_304():
    client = _app().test_client()
    response = client.get("/big", headers={"If-None-Match": 'W/"abc"', "Accept-Encoding": "gzip"})
    assert response.status_code == 304
    assert response.get_data() == b""


def test_owner_login_token_with_object_sub_is_accepted():
    """hfg-login-service owner tokens use {"id", "type"} as sub; PyJWT 2.10+ rejects that unless told not to."""
    import time
    import jwt as pyjwt
    from flask_jwt_extended import JWTManager, verify_jwt_in_request, get_jwt

    flask_app = Flask(__name__)
    flask_app.config.update(JWT_SECRET_KEY="x" * 32, JWT_VERIFY_SUB=False)
    JWTManager(flask_app)

    @flask_app.get("/who")
    def who():
        verify_jwt_in_request()
        return jsonify(vendor=get_jwt()["vendor_id"])

    token = pyjwt.encode({"sub": {"id": 7, "type": "vendor"}, "vendor_id": 7, "type": "access",
                          "jti": "t", "fresh": False, "exp": int(time.time()) + 60}, "x" * 32, algorithm="HS256")
    response = flask_app.test_client().get("/who", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json() == {"vendor": 7}


def test_create_app_turns_off_strict_subject_check():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "app/__init__.py").read_text()
    assert 'app.config.setdefault("JWT_VERIFY_SUB", False)' in src
