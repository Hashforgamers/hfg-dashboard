"""Live updates are sealed for clients that ask for it and untouched for everyone else."""
import base64
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.services import sealed_websocket as sealed


class FakeSocket:
    def __init__(self, query=""):
        self.environ = {"QUERY_STRING": query}
        self.sent, self.inbox, self.closed = [], [], False
        self.socket = "raw"

    def send(self, message):
        self.sent.append(message)

    def wait(self):
        return self.inbox.pop(0) if self.inbox else None

    def close(self):
        self.closed = True


def connect():
    private = ec.generate_private_key(ec.SECP256R1())
    point = private.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    ws = FakeSocket("EIO=4&transport=websocket&k=" + base64.urlsafe_b64encode(point).decode().rstrip("="))
    given = []
    sealed.sealing(lambda socket: given.append(socket) or [])(ws)
    hello = ws.sent.pop(0)
    server = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), hello[:65])
    key = HKDF(hashes.SHA256(), 32, hello[65:], sealed.INFO).derive(private.exchange(ec.ECDH(), server))
    return given[0], ws, AESGCM(key)


@pytest.mark.parametrize("message,plain", [('42["booking",{"name":"Asha ₹"}]', '\0' '42["booking",{"name":"Asha ₹"}]'), (b"\x01\x02", "\1\x01\x02")])
def test_frames_are_sealed_both_ways(message, plain):
    socket, ws, cipher = connect()
    socket.send(message)
    frame = ws.sent[0]
    assert b"booking" not in frame
    assert cipher.decrypt(frame[:12], frame[12:], None) == plain.encode()
    ws.inbox.append(frame)
    assert socket.wait() == message
    assert socket.socket == "raw"  # Engine.IO sets the timeout on it


@pytest.mark.parametrize("frame", ["2", b"", b"x" * 40])
def test_an_unsealed_frame_ends_the_connection(frame):
    socket, ws, _ = connect()
    ws.inbox.append(frame)
    assert socket.wait() is None


def test_other_clients_get_the_plain_socket():
    ws, given = FakeSocket("EIO=4&transport=websocket"), []
    sealed.sealing(lambda socket: given.append(socket) or [])(ws)
    assert given == [ws] and ws.sent == []


def test_a_bad_key_is_refused():
    ws, given = FakeSocket("k=abcd"), []
    assert sealed.sealing(given.append)(ws) == []
    assert ws.closed and not given


def test_install_leaves_the_shared_driver_table_alone():
    table = {"websocket": lambda handler, server: ("driver", handler, server), "thread": 1}
    engine = SimpleNamespace(_async=table)
    before = table["websocket"]
    sealed.install_sealed_websocket(SimpleNamespace(server=SimpleNamespace(eio=engine)))
    assert engine._async["websocket"](len, "eio")[0] == "driver"
    assert table["websocket"] is before and engine._async["thread"] == 1
