"""Exclusive directory lock shared with Trusty maintenance commands."""

import fcntl
import os
import time
from contextlib import contextmanager


@contextmanager
def maintenance(path="/var/lock/trusty", timeout=1800):
    deadline = time.monotonic() + timeout
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("Maintenance lock busy") from None
                time.sleep(min(1, left))
        yield
    finally:
        os.close(fd)
