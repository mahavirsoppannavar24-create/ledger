from __future__ import annotations

from decimal import Decimal

import httpx
import pytest

from ledger.errors import ProviderError
from ledger.integrations.http import (
    RetryableResponse,
    RetryPolicy,
    call_with_retries,
    decode_json,
    retry_after_seconds,
)


def test_decode_json_keeps_amounts_exact() -> None:
    data = decode_json(b'{"amount": 0.1, "count": 3, "nested": [12.30]}')
    assert data["amount"] == Decimal("0.1")
    assert isinstance(data["count"], int)
    assert data["nested"][0] == Decimal("12.30")


def test_retries_transient_failures_then_succeeds() -> None:
    sleeps: list[float] = []
    responses = iter([httpx.Response(503), httpx.Response(429, headers={"retry-after": "7"})])

    def request() -> str:
        response = next(responses, None)
        if response is not None:
            raise RetryableResponse(response)
        return "ok"

    result = call_with_retries(
        request,
        provider="test",
        sleep=sleeps.append,
        jitter=lambda: 1.0,
        policy=RetryPolicy(max_attempts=4, base_delay=0.5),
    )
    assert result == "ok"
    assert sleeps == [0.5, 7.0]  # second delay honours Retry-After


def test_gives_up_with_retryable_provider_error() -> None:
    def request() -> str:
        raise httpx.ConnectError("refused")

    with pytest.raises(ProviderError) as info:
        call_with_retries(
            request,
            provider="test",
            sleep=lambda _: None,
            jitter=lambda: 1.0,
            policy=RetryPolicy(max_attempts=3),
        )
    assert info.value.retryable
    assert "3 attempt" in str(info.value)


def test_non_retryable_errors_propagate_immediately() -> None:
    calls = 0

    def request() -> str:
        nonlocal calls
        calls += 1
        raise ValueError("bad request body")

    with pytest.raises(ValueError, match="bad request body"):
        call_with_retries(request, provider="test", sleep=lambda _: None)
    assert calls == 1


def test_retry_after_http_date() -> None:
    response = httpx.Response(429, headers={"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"})
    assert retry_after_seconds(response, now=1_792_567_670.0) == pytest.approx(10.0)
    assert retry_after_seconds(httpx.Response(429, headers={"retry-after": "soon"})) is None
