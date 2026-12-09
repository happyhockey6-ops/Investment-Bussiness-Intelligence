"""Minimal SEC EDGAR HTTP client.

Built on the standard library (`urllib.request`) rather than adding a new
dependency (e.g. httpx/requests) — SEC's JSON APIs are plain GETs, which
stdlib handles fine, and Phase 1's charter is to keep the dependency list
minimal (see pyproject.toml).

Every request carries the configured `User-Agent` (required by SEC's fair
-access policy — see SECURITY.md) and a bounded timeout, retries transient
failures with backoff, and never retries a non-429 4xx (a bad CIK won't fix
itself). The shared pacer covers individual HTTP exchanges across clients,
including redirects and retries.
"""

from __future__ import annotations

import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from ibi.core.errors import ProviderError
from ibi.core.types import Unknown
from ibi.data_engine.sec_edgar import pacing
from ibi.data_engine.sec_edgar.source_bytes import decode_sec_json
from ibi.logging import get_logger, log_context

logger = get_logger(__name__)

_DEFAULT_TIMEOUT_SECONDS = 10
_DEFAULT_MAX_ATTEMPTS = 3
_DEFAULT_MIN_REQUEST_INTERVAL_SECONDS = 0.5  # far under SEC's ~10 req/s ceiling


def _retry_after(headers) -> float | None:
    # SEC delay-seconds. Accept fractional seconds too; dates and malformed
    # values use the usual exponential backoff.
    value = headers.get("Retry-After", "").strip() if headers else ""
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        return float(value)
    return None


def _retryable(status: int) -> bool:
    return status == 429 or 500 <= status < 600


class _PacedHTTPHandler(urllib.request.HTTPSHandler, urllib.request.HTTPHandler):
    def __init__(self, interval):
        super().__init__()
        self.attempts = 0
        self._local = pacing.RequestPacer(interval)

    def do_open(self, http_class, req, **kwargs):
        # urllib dispatches each redirect through do_open again. Leave its
        # redirect policy, proxy handling and TLS verification in place.
        with self._local.attempt(), pacing.DEFAULT_PACER.attempt():
            self.attempts += 1
            response = super().do_open(http_class, req, **kwargs)
            if _retryable(response.status):
                delay = _retry_after(response.headers)
                if delay is not None:
                    pacing.DEFAULT_PACER.defer(min(60.0, delay))
            return response


@dataclass(frozen=True, slots=True)
class SecHttpClientConfig:
    user_agent: str
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS
    max_attempts: int = _DEFAULT_MAX_ATTEMPTS
    min_request_interval_seconds: float = _DEFAULT_MIN_REQUEST_INTERVAL_SECONDS


class SecRetryExhaustedError(ProviderError):
    def __init__(self, message: str, *, last_status: int | None, max_retry_after: float | None):
        super().__init__(message)
        self.last_status = last_status
        self.max_retry_after = max_retry_after


class SecHttpClient:
    """Fetches a JSON document from a `data.sec.gov`/`www.sec.gov` URL."""

    def __init__(self, config: SecHttpClientConfig) -> None:
        if not config.user_agent:
            raise ProviderError("SecHttpClient requires a non-empty user_agent.")
        self._config = config
        self._handler = _PacedHTTPHandler(config.min_request_interval_seconds)
        self._opener = urllib.request.build_opener(self._handler)

    @property
    def http_attempts(self) -> int:
        return self._handler.attempts

    def get_json(self, url: str) -> object | Unknown:
        """Decimal-safe parsed body (see `source_bytes.decode_sec_json`), or
        `Unknown` for a 404. Ingestion uses `get_bytes` instead, so the exact
        response can be archived before anything is parsed."""
        raw = self.get_bytes(url)
        if isinstance(raw, Unknown):
            return raw
        return decode_sec_json(raw)

    def get_bytes(self, url: str) -> bytes | Unknown:
        """Return the exact response body bytes, or `Unknown` for a 404 (a
        normal, expected outcome — not every CIK has data at every endpoint).
        Raises `ProviderError` for anything else that isn't recoverable
        after retrying. Nothing is decoded or parsed here.
        """
        request = urllib.request.Request(url, headers={"User-Agent": self._config.user_agent})

        last_error: Exception | None = None
        max_retry_after = None
        for attempt in range(1, self._config.max_attempts + 1):
            try:
                with self._opener.open(request, timeout=self._config.timeout_seconds) as resp:
                    body = resp.read()
                logger.info(
                    "sec_edgar http request succeeded",
                    extra=log_context(
                        operation="data_engine.sec_edgar.http_get", provider="sec_edgar"
                    ),
                )
                return bytes(body)
            except urllib.error.HTTPError as e:
                e.close()
                if e.code == 404:
                    return Unknown(reason=f"SEC returned 404 for {url}")
                if _retryable(e.code):
                    last_error = e
                    delay = _retry_after(e.headers)
                    if delay is not None:
                        max_retry_after = max(max_retry_after or 0.0, delay)
                    logger.warning(
                        "sec_edgar http request retrying",
                        extra=log_context(
                            operation="data_engine.sec_edgar.http_get", provider="sec_edgar"
                        ),
                    )
                    if attempt < self._config.max_attempts and delay is None:
                        time.sleep(2**attempt)
                    continue
                raise ProviderError(f"SEC EDGAR request failed ({e.code}) for {url}: {e}") from e
            except (urllib.error.URLError, TimeoutError) as e:
                last_error = e
                logger.warning(
                    "sec_edgar http request retrying after network error",
                    extra=log_context(
                        operation="data_engine.sec_edgar.http_get", provider="sec_edgar"
                    ),
                )
                if attempt < self._config.max_attempts:
                    time.sleep(2**attempt)
                continue

        raise SecRetryExhaustedError(
            f"SEC EDGAR request failed after {self._config.max_attempts} attempts "
            f"for {url}: {last_error}",
            last_status=last_error.code if isinstance(last_error, urllib.error.HTTPError) else None,
            max_retry_after=max_retry_after,
        )
