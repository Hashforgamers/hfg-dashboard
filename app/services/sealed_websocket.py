"""Scrambled live updates for hash-dashboard.

A client that adds ``k=<its public key>`` to the Socket.IO address gets this process's
public key as the first frame; every later frame, both ways, is AES-256-GCM. Clients that
send no ``k`` (kiosks, console TVs, the Hash app, older dashboards) are left as they were.

This hides events from a casual look at DevTools. It is not access control: the page holds
the key. Who may connect and join a cafe is decided in websocket_service.

Hello (server -> client): public key (65) | salt (16)
Frame (both ways):        iv (12) | AES-GCM(kind (1) | data), kind 0 = text, 1 = binary
"""
import base64
import logging
import os
from urllib.parse import parse_qs

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

INFO = b"hfg-live-v1"
IV_BYTES = 12
SALT_BYTES = 16


class SealedWebSocket:
    """Stands in for eventlet's WebSocket; Engine.IO only uses send, wait, close and the raw socket."""

    def __init__(self, ws, client_key):
        private = ec.generate_private_key(ec.SECP256R1())
        shared = private.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), client_key))
        salt = os.urandom(SALT_BYTES)
        self._cipher = AESGCM(HKDF(hashes.SHA256(), 32, salt, INFO).derive(shared))
        self._ws = ws
        ws.send(private.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint) + salt)

    def send(self, message):
        text = isinstance(message, str)
        iv = os.urandom(IV_BYTES)
        plain = b"\0" + message.encode() if text else b"\1" + bytes(message)
        self._ws.send(iv + self._cipher.encrypt(iv, plain, None))

    def wait(self):
        frame = self._ws.wait()
        if frame is None:
            return None
        try:
            if not isinstance(frame, bytes):
                raise ValueError("frame is not sealed")
            plain = self._cipher.decrypt(frame[:IV_BYTES], frame[IV_BYTES:], None)
        except (InvalidTag, ValueError):
            return None  # Engine.IO reads None as "the client has gone" and closes.
        return plain[1:].decode() if plain[:1] == b"\0" else plain[1:]

    def __getattr__(self, name):
        return getattr(self._ws, name)


def _client_key(environ):
    value = parse_qs(environ.get("QUERY_STRING", "")).get("k", [""])[0]
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)) if value else None


def sealing(handler):
    """Wrap an Engine.IO websocket handler so that clients that ask for it get a sealed connection."""
    def handle(ws):
        try:
            key = _client_key(ws.environ)
            if key is not None:
                ws = SealedWebSocket(ws, key)
        except ValueError:  # not a key: refuse rather than fall back to readable frames
            ws.close()
            return []
        return handler(ws)
    return handle


def install_sealed_websocket(socketio):
    """Call after ``socketio.init_app``. Without a websocket driver nothing changes."""
    engine = socketio.server.eio
    driver = engine._async.get("websocket")
    if driver is None:
        logging.getLogger(__name__).warning("sealed live updates are off: no websocket driver")
        return
    # A copy: the driver table is shared by every Engine.IO server in the process.
    engine._async = dict(engine._async, websocket=lambda handler, server: driver(sealing(handler), server))
