"""Document routes proxied to hfg-onboard: the owner's login must reach it, files stream back."""
import ast
import io
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
from flask import Flask, Response, current_app, jsonify, request

ROOT = Path(__file__).resolve().parents[1]
NAMES = {"_owner_auth_headers", "_document_preview_kind", "vendor_document_file", "update_vendor_document",
         "upload_vendor_document_by_type"}


class Upstream:
    def __init__(self, status=200, content=b"%PDF-1.4", headers=None, payload=None):
        self.status_code, self.content = status, content
        self.headers = headers or {"Content-Type": "application/pdf", "Content-Disposition": 'inline; filename="x.pdf"'}
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError
        return self._payload


@pytest.fixture
def client():
    app = Flask(__name__)
    tree = ast.parse((ROOT / "app/routes.py").read_text())
    nodes = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in NAMES:
            node.decorator_list = []
            nodes.append(node)
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "DOCUMENT_PROXY_TIMEOUT" for t in node.targets):
            nodes.append(node)
    scope = dict(request=request, jsonify=jsonify, Response=Response, current_app=current_app, os=os, requests=requests)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "routes.py", "exec"), scope)
    app.add_url_rule("/vendor/<int:vendor_id>/documents/<int:document_id>/file", view_func=scope["vendor_document_file"])
    app.add_url_rule("/vendor/<int:vendor_id>/documents/<int:document_id>", view_func=scope["update_vendor_document"], methods=["PUT"])
    app.add_url_rule("/vendor/<int:vendor_id>/documents", view_func=scope["upload_vendor_document_by_type"], methods=["POST"])
    return SimpleNamespace(c=app.test_client(), scope=scope)


AUTH = {"Authorization": "Bearer owner-token"}


def test_replace_forwards_owner_login(client):
    with patch.object(requests, "put", return_value=Upstream(200, payload={"success": True})) as put:
        r = client.c.put("/vendor/4/documents/9", data={"document": (io.BytesIO(b"%PDF-1.4"), "a.pdf")}, headers=AUTH)
    assert r.status_code == 200
    assert put.call_args.kwargs["headers"] == AUTH and put.call_args.kwargs["timeout"] == 60
    assert put.call_args.args[0].endswith("/api/vendor/4/documents/9")


def test_missing_upload_forwards_owner_login(client):
    with patch.object(requests, "post", return_value=Upstream(201, payload={"success": True})) as post:
        client.c.post("/vendor/4/documents", data={"document_type": "business_registration",
                                                   "document": (io.BytesIO(b"%PDF-1.4"), "a.pdf")}, headers=AUTH)
    assert post.call_args.kwargs["headers"] == AUTH


def test_file_streams_bytes_and_passes_errors(client):
    with patch.object(requests, "get", return_value=Upstream()) as get:
        r = client.c.get("/vendor/4/documents/9/file", headers=AUTH)
    assert r.status_code == 200 and r.data == b"%PDF-1.4" and r.mimetype == "application/pdf"
    assert r.headers["Content-Disposition"].startswith("inline") and "no-store" in r.headers["Cache-Control"]
    assert get.call_args.kwargs["headers"] == AUTH
    with patch.object(requests, "get", return_value=Upstream(403, payload={"message": "Cafe owner access required"})):
        denied = client.c.get("/vendor/4/documents/9/file")
    assert denied.status_code == 403 and denied.get_json()["message"] == "Cafe owner access required"
    with patch.object(requests, "get", side_effect=requests.ConnectionError()):
        assert client.c.get("/vendor/4/documents/9/file", headers=AUTH).status_code == 502


def test_preview_kind(client):
    kind = client.scope["_document_preview_kind"]
    assert kind("https://res.cloudinary.com/d/image/upload/v1/a.pdf") == "pdf"
    assert kind("https://res.cloudinary.com/d/image/upload/v1/a.JPG") == "image"
    assert kind("https://res.cloudinary.com/d/raw/upload/v1/a.docx") == "file"
    assert kind(None) == "none"
