"""A service that is down is not waited for by every request."""
import importlib

import pytest
import requests


def _module():
    for name in ("services.circuit", "app.services.circuit"):
        try:
            return importlib.import_module(name)
        except ModuleNotFoundError:
            continue
    raise ImportError("circuit")


cb = _module()
URL = "https://dashboard.example.test/api/x"


@pytest.fixture
def clock(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(cb, "_state", {})
    monkeypatch.setattr(cb.time, "monotonic", lambda: now[0])
    return now


def _call(url=URL, error=None):
    with cb.circuit(url):
        if error:
            raise error
        return "answer"


def test_opens_after_repeated_timeouts_and_recovers(clock):
    for _ in range(cb.FAILURES):
        with pytest.raises(requests.Timeout):
            _call(error=requests.Timeout("slow"))
    with pytest.raises(cb.CircuitOpen):
        _call()
    assert isinstance(cb.CircuitOpen("x"), requests.RequestException)
    assert _call("https://booking.example.test/") == "answer"

    clock[0] += cb.OPEN_SECONDS + 1
    with pytest.raises(requests.Timeout):
        _call(error=requests.Timeout("still slow"))
    with pytest.raises(cb.CircuitOpen):
        _call()
    clock[0] += cb.OPEN_SECONDS + 1
    assert _call() == "answer" and _call() == "answer"


def test_an_answer_resets_the_count_and_other_errors_do_not_count(clock):
    for _ in range(3):
        for _ in range(cb.FAILURES - 1):
            with pytest.raises(requests.ConnectionError):
                _call(error=requests.ConnectionError("refused"))
        assert _call() == "answer"
    for _ in range(cb.FAILURES + 1):
        with pytest.raises(ValueError):
            _call(error=ValueError("bad body"))
    assert _call() == "answer"
