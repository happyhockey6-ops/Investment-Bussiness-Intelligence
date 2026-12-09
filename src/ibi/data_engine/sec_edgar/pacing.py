"""Process-local pacing for SEC HTTP exchanges."""

import math
import time
from contextlib import contextmanager
from threading import RLock


class RequestPacer:
    """Space exchanges using monotonic deadlines, including failed attempts.

    The lock covers dispatch through receipt of response headers. Recording the
    interval on exit prevents a preempted caller from using a stale reservation.
    Response bodies can be read concurrently after leaving the context.
    """

    def __init__(self, interval=0.201, *, clock_ns=time.monotonic_ns, sleep=time.sleep):
        self._interval_ns = math.ceil(interval * 1_000_000_000)
        self._clock_ns = clock_ns
        self._sleep = sleep
        self._lock = RLock()
        self._ready_ns = 0

    @contextmanager
    def attempt(self):
        with self._lock:
            while (left := self._ready_ns - self._clock_ns()) > 0:
                self._sleep(left / 1_000_000_000)
            try:
                yield
            finally:
                self._ready_ns = max(self._ready_ns, self._clock_ns() + self._interval_ns)

    def defer(self, seconds: float) -> None:
        """Honor a server cooldown, even when the requesting client won't retry."""
        with self._lock:
            deadline = self._clock_ns() + math.ceil(seconds * 1_000_000_000)
            self._ready_ns = max(self._ready_ns, deadline)


# Five gaps span at least 1.005 s, including at a closed window boundary.
DEFAULT_PACER = RequestPacer()
