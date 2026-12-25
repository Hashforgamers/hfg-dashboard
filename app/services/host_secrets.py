"""Encryption of identity documents and bank details at rest.

HOST_DATA_KEY is any long random text. Without it the key comes from JWT_SECRET_KEY, and then changing that secret makes
the stored documents and bank details unreadable, so production should set HOST_DATA_KEY.
"""
import base64
import hashlib
import hmac
import json
import os

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app


def _box():
    secret = os.getenv("HOST_DATA_KEY") or current_app.config["JWT_SECRET_KEY"]
    return Fernet(base64.urlsafe_b64encode(hmac.new(secret.encode(), b"host-data-v1", hashlib.sha256).digest()))


def seal(data):
    return _box().encrypt(data)


def unseal(data):
    try:
        return _box().decrypt(bytes(data)) if data else None
    except InvalidToken:
        return None


def seal_json(value):
    return seal(json.dumps(value).encode()).decode()


def unseal_json(value):
    raw = unseal(value.encode()) if value else None
    return json.loads(raw) if raw else None
