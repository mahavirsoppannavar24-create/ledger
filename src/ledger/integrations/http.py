"""Shared HTTP plumbing for provider adapters.

* ``decode_json``: provider JSON with every non-integer number decoded as ``Decimal``. Plaid and
  QuickBooks send amounts as JSON numbers; decoding them as binary floats would corrupt cents
  before any of our code sees them.
* ``RetryPolicy`` / ``call_with_retries``: bounded exponential backoff with full jitter for
  transient failures (connection errors, 429, 5xx), honouring ``Retry-After``. The jitter source
  and the sleep function are injectable so tests run instantly and deterministically.
* ``build_client``: an ``httpx.Client`` with explicit connect/read/write/pool timeouts; adapters
  never use a client without timeouts.
"""

from __future__ import annotations

import json
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from ledger.errors import ProviderError

RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


def decode_json(data: bytes | str) -> Any:
    """Parse JSON with floats as ``Decimal`` (integers stay ``int``)."""
    return json.loads(data, parse_float=Decimal)


def response_json(response: httpx.Response, provider: str) -> Any:
    try:
        return decode_json(response.content)
    except ValueError as exc:
        raise ProviderError(
            provider,
            f"response is not valid JSON ({exc.__class__.__name__})",
            status=response.status_code,
            retryable=False,
        ) from None


@dataclass(frozen=True, slots=True)
class Timeouts:
    connect: float = 5.0
    read: float = 30.0
    write: float = 30.0
    pool: float = 5.0

    def to_httpx(self) -> httpx.Timeout:
        return httpx.Timeout(connect=self.connect, read=self.read, write=self.write, pool=self.pool)


def build_client(
    *,
    base_url: str = "",
    timeouts: Timeouts | None = None,
    transport: httpx.BaseTransport | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Client:
    """``transport`` lets tests substitute ``httpx.MockTransport``; production passes None."""
    return httpx.Client(
        base_url=base_url,
        timeout=(timeouts or Timeouts()).to_httpx(),
        transport=transport,
        headers=headers,
        follow_redirects=False,
    )


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 4
    base_delay: float = 0.5
    max_delay: float = 30.0
    # Upper bound on the total time spent sleeping between attempts.
    max_total_delay: float = 90.0

    def delay(self, attempt: int, jitter: Callable[[], float]) -> float:
        """Full-jitter backoff for ``attempt`` (1-based count of failures so far)."""
        ceiling: float = min(self.max_delay, self.base_delay * float(2 ** (attempt - 1)))
        return ceiling * jitter()


def retry_after_seconds(response: httpx.Response, now: float | None = None) -> float | None:
    """Parse ``Retry-After`` (delta seconds or HTTP date). None when absent or malformed."""
    value = response.headers.get("retry-after")
    if value is None:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    current = time.time() if now is None else now
    return max(0.0, float(when.timestamp()) - current)


class RetryableResponse(Exception):
    """Raised by a request callable to ask for a retry of a response it judged transient."""

    def __init__(self, response: httpx.Response) -> None:
        super().__init__(f"retryable HTTP {response.status_code}")
        self.response = response


def call_with_retries[T](
    request: Callable[[], T],
    *,
    provider: str,
    policy: RetryPolicy | None = None,
    sleep: Callable[[float], None] = time.sleep,
    jitter: Callable[[], float] = random.random,
) -> T:
    """Run ``request`` with retries on transport errors and ``RetryableResponse``.

    Non-retryable failures propagate immediately. When attempts or the total delay budget are
    exhausted, raises ``ProviderError(retryable=True)`` so a job can be re-queued later.
    Only idempotent requests (reads, or writes carrying an idempotency key) may be wrapped.
    """
    policy = policy or RetryPolicy()
    slept = 0.0
    attempt = 0
    while True:
        attempt += 1
        try:
            return request()
        except httpx.TransportError as exc:
            failure = f"{exc.__class__.__name__}: {exc}"
            hinted: float | None = None
            status: int | None = None
        except RetryableResponse as exc:
            failure = f"HTTP {exc.response.status_code}"
            hinted = retry_after_seconds(exc.response)
            status = exc.response.status_code
        delay = policy.delay(attempt, jitter)
        if hinted is not None:
            delay = max(delay, hinted)
        if attempt >= policy.max_attempts or slept + delay > policy.max_total_delay:
            raise ProviderError(
                provider,
                f"giving up after {attempt} attempt(s): {failure}",
                status=status,
                retryable=True,
            )
        sleep(delay)
        slept += delay
