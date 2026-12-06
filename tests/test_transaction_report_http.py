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
