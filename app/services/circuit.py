"""Stop waiting for another Hash service while it is down.

After FAILURES connection errors or timeouts in a row to one host, calls to it fail
at once for OPEN_SECONDS, then one call is let through to try again. Without this,
every request here waits for the full timeout and the workers run out.

    with circuit(url):
        response = requests.get(url, timeout=8)

CircuitOpen is a requests.ConnectionError, so existing ``except RequestException``
handling applies. An HTTP error status is an answer, not a failure.
"""
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

import requests

FAILURES = 5
OPEN_SECONDS = 20
_state: dict = {}  # host -> [failures in a row, closed until]
_lock = threading.Lock()


class CircuitOpen(requests.ConnectionError):
    pass


@contextmanager
def circuit(url: str):
    host = urlsplit(url).netloc
    now = time.monotonic()
    with _lock:
        failures, blocked_until = _state.get(host, (0, 0.0))
        if failures >= FAILURES:
            if now < blocked_until:
                raise CircuitOpen(f"{host} did not answer recently; not waiting for it")
            _state[host] = (failures, now + OPEN_SECONDS)  # this call tries, the others keep failing fast
    try:
        yield
    except (requests.ConnectionError, requests.Timeout):
        with _lock:
            _state[host] = (_state.get(host, (0, 0.0))[0] + 1, time.monotonic() + OPEN_SECONDS)
        raise
    with _lock:
        _state.pop(host, None)
