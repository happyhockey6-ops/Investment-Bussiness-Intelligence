"""Exercise urllib's real retry/redirect path with an offline wire and virtual time."""

import time
import urllib.error
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from functools import partial
from io import BytesIO
from threading import Barrier
from types import SimpleNamespace
from urllib.response import addinfourl

import pytest

from ibi.core.errors import ProviderError
from ibi.core.types import Unknown
from ibi.data_engine.sec_edgar import client, pacing
from ibi.data_engine.sec_edgar.pacing import RequestPacer

URL = "https://fixture.invalid/submissions"


class Clock:
    def __init__(self):
        self.now = 9_876_543_210_123_456

    def read(self):
        return self.now

    def sleep(self, seconds):
        self.now += round(seconds * 1_000_000_000)


@pytest.fixture
def wire(monkeypatch):
    clock = Clock()
    pacer = partial(pacing.RequestPacer, clock_ns=clock.read, sleep=clock.sleep)
    monkeypatch.setattr(pacing, "DEFAULT_PACER", pacer())
    monkeypatch.setattr(pacing, "RequestPacer", pacer)
    monkeypatch.setattr(client, "time", SimpleNamespace(sleep=clock.sleep))
    events, replies = [], deque()

    def exchange(self, http_class, request, **kwargs):
        events.append((clock.read(), request.full_url))
        reply = replies.popleft() if replies else (200, {})
        if isinstance(reply, Exception):
            raise reply
        status, fields = reply
        headers = Message()
        for key, value in fields.items():
            headers[key] = value
        response = addinfourl(BytesIO(b"exact bytes"), headers, request.full_url, status)
        response.msg = "fixture"
        return response

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", exchange)
    return events, replies, clock


def http_client(*, interval=0, attempts=3):
    return client.SecHttpClient(
        client.SecHttpClientConfig(
            "Trusty test", min_request_interval_seconds=interval, max_attempts=attempts
        )
    )


def within_limit(events):
    times = [t for t, _ in events]
    assert times == sorted(times)
    assert len(times) > 5
    # Even in a closed interval, a sixth exchange is strictly over a second away.
    assert all(times[i] - times[i - 5] > 1_000_000_000 for i in range(5, len(times)))


def test_multiple_clients_retries_and_redirects_share_rolling_limit(wire):
    events, replies, _ = wire
    clients = [http_client(), http_client()]
    for i in range(20):
        replies.extend([(429, {"Retry-After": "0"}), (302, {"Location": "/facts"}), (200, {})])
        assert clients[i % 2].get_bytes(URL) == b"exact bytes"
    assert len(events) == 60
    assert [url for _, url in events[:3]] == [URL, URL, "https://fixture.invalid/facts"]
    within_limit(events)


def test_retry_resumes_at_server_deadline(wire):
    events, replies, _ = wire
    replies.append((503, {"Retry-After": "0.75"}))
    assert http_client().get_bytes(URL) == b"exact bytes"
    assert events[1][0] - events[0][0] == 750_000_000


def test_interval_belongs_to_client(wire):
    events, _, _ = wire
    first, second = http_client(interval=1.5), http_client()
    for c in (first, second, first):
        c.get_bytes(URL)
    a, b, c = [t for t, _ in events]
    assert 0 < b - a < 1_500_000_000
    assert c - a >= 1_500_000_000


@pytest.mark.parametrize("status", [429, 500, 503])
@pytest.mark.parametrize(
    "header,ns",
    [(" 3 ", 3_000_000_000), ("1.25", 1_250_000_000), ("99999", 60_000_000_000)],
)
def test_retry_after_shared_even_when_sender_exhausted(wire, status, header, ns):
    events, replies, _ = wire
    replies.append((status, {"Retry-After": header}))
    with pytest.raises(ProviderError, match="after 1 attempts"):
        http_client(attempts=1).get_bytes(URL)
    assert http_client().get_bytes(URL) == b"exact bytes"
    assert events[1][0] - events[0][0] == ns


@pytest.mark.parametrize("header", [None, "", "-1", "NaN", "inf", "Wed, 01 Jan 2025 00:00:00 GMT"])
def test_invalid_retry_after_falls_back_to_exponential_delay(wire, header):
    events, replies, _ = wire
    replies.extend([(503, {"Retry-After": header} if header is not None else {})] * 2)
    assert http_client().get_bytes(URL) == b"exact bytes"
    a, b, c = [t for t, _ in events]
    assert (b - a, c - b) == (2_000_000_000, 4_000_000_000)


@pytest.mark.parametrize("status", [400, 403, 404])
def test_non_retryable_http_errors_make_one_attempt(wire, status):
    events, replies, _ = wire
    replies.append((status, {"Retry-After": "60"}))
    if status == 404:
        assert isinstance(http_client().get_bytes(URL), Unknown)
    else:
        with pytest.raises(ProviderError, match=str(status)):
            http_client().get_bytes(URL)
    assert len(events) == 1
    http_client().get_bytes(URL)
    assert events[1][0] - events[0][0] < 1_000_000_000


def test_transient_network_errors_still_retry(wire):
    events, replies, _ = wire
    replies.extend([TimeoutError(), urllib.error.URLError("fixture")])
    assert http_client().get_bytes(URL) == b"exact bytes"
    assert len(events) == 3


def test_concurrent_clients_and_early_wakeups(monkeypatch, wire):
    events, _, clock = wire

    def early_wakeup(seconds):
        time.sleep(0)  # Yield to other waiting threads.
        clock.now += max(1, round(seconds * 1_000_000_000) // 2)

    # Use the same virtual clock as the wire for observable dispatch timestamps.
    monkeypatch.setattr(
        pacing, "DEFAULT_PACER", RequestPacer(clock_ns=clock.read, sleep=early_wakeup)
    )
    shared = http_client()
    barrier = Barrier(8)

    def worker(i):
        c = shared if i % 2 else http_client()
        barrier.wait(timeout=10)
        for _ in range(3):
            c.get_bytes(URL)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(8)))
    assert len(events) == 24
    within_limit(events)
