"""QuickBooks Online OAuth: authorization URL, code exchange, rotating refresh tokens, revoke."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from integrations.fakes import (
    QBO_CLIENT_SECRET,
    FakeQboApi,
    RecordingSleep,
    basic_credentials,
    form,
    json_response,
    qbo_settings,
    raw_response,
    read_testdata,
    read_testdata_bytes,
)
from ledger.errors import ProviderError, ReauthorizationRequired
from ledger.integrations.qbo import QboHttpGateway
from ledger.integrations.qbo.oauth import REVOKE_URL, TOKEN_URL
from testkit.clock import FixedClock


def gateway(api: FakeQboApi, clock: FixedClock | None = None, **kwargs: Any) -> QboHttpGateway:
    return QboHttpGateway(
        qbo_settings(),
        clock=clock or FixedClock(),
        transport=api.transport(),
        sleep=kwargs.pop("sleep", lambda _: None),
        jitter=lambda: 1.0,
        **kwargs,
    )


def token_response(**overrides: Any) -> httpx.Response:
    payload = read_testdata("qbo/token_response.json")
    payload.update(overrides)
    return json_response(200, {k: v for k, v in payload.items() if v is not None})


def test_authorization_url() -> None:
    url = gateway(FakeQboApi()).authorization_url(state="st-9f1c")
    parts = urlsplit(url)
    assert (parts.scheme, parts.netloc, parts.path) == (
        "https",
        "appcenter.intuit.com",
        "/connect/oauth2",
    )
    assert parse_qs(parts.query) == {
        "client_id": ["qbo-test-client-id"],
        "response_type": ["code"],
        "scope": ["com.intuit.quickbooks.accounting"],
        "redirect_uri": ["https://ledger.example.com/oauth/qbo/callback"],
        "state": ["st-9f1c"],
    }


def test_exchange_code_uses_client_secret_basic_and_form_body() -> None:
    api = FakeQboApi().on("POST", TOKEN_URL, token_response())
    clock = FixedClock()
    tokens = gateway(api, clock).exchange_code(code="AB11code", realm_id="9130350000000001")

    (request,) = api.requests
    assert basic_credentials(request) == ("qbo-test-client-id", QBO_CLIENT_SECRET)
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert request.headers["accept"] == "application/json"
    assert form(request) == {
        "grant_type": "authorization_code",
        "code": "AB11code",
        "redirect_uri": "https://ledger.example.com/oauth/qbo/callback",
    }
    assert tokens.realm_id == "9130350000000001"
    assert tokens.access_expires_at == clock.now() + timedelta(seconds=3600)
    assert tokens.refresh_expires_at == clock.now() + timedelta(seconds=8_640_000)
    assert QBO_CLIENT_SECRET not in repr(tokens) and tokens.access_token not in repr(tokens)


def test_refresh_returns_the_rotated_refresh_token() -> None:
    api = FakeQboApi().on(
        "POST",
        TOKEN_URL,
        token_response(refresh_token="RT-2", access_token="AT-2"),
        token_response(refresh_token="RT-3", access_token="AT-3"),
    )
    gw = gateway(api)
    first = gw.refresh(refresh_token="RT-1")
    second = gw.refresh(refresh_token=first.refresh_token)
    assert (first.refresh_token, first.access_token) == ("RT-2", "AT-2")
    assert second.refresh_token == "RT-3"
    assert [form(r)["refresh_token"] for r in api.requests] == ["RT-1", "RT-2"]
    assert all(form(r)["grant_type"] == "refresh_token" for r in api.requests)


def test_refresh_without_a_new_refresh_token_keeps_the_presented_one() -> None:
    api = FakeQboApi().on("POST", TOKEN_URL, token_response(refresh_token=None))
    assert gateway(api).refresh(refresh_token="RT-1").refresh_token == "RT-1"


def test_expiry_is_measured_from_before_the_request() -> None:
    clock = FixedClock()
    start = clock.now()

    def slow(_request: httpx.Request) -> httpx.Response:
        clock.advance(seconds=20)  # the response arrives 20 s later
        return token_response()

    api = FakeQboApi().on("POST", TOKEN_URL, slow)
    tokens = gateway(api, clock).refresh(refresh_token="RT-1")
    assert tokens.access_expires_at == start + timedelta(seconds=3600)


def test_invalid_grant_requires_reauthorization() -> None:
    api = FakeQboApi().on(
        "POST", TOKEN_URL, raw_response(400, read_testdata_bytes("qbo/error_invalid_grant.json"))
    )
    with pytest.raises(ReauthorizationRequired) as info:
        gateway(api).refresh(refresh_token="RT-old")
    assert info.value.provider_code == "invalid_grant"
    assert "RT-old" not in str(info.value)


def test_refresh_is_not_resent_when_the_outcome_is_unknown() -> None:
    api = FakeQboApi().on("POST", TOKEN_URL, _raise(httpx.ReadTimeout("slow")), token_response())
    with pytest.raises(ProviderError, match="outcome unknown") as info:
        gateway(api).refresh(refresh_token="RT-1")
    assert info.value.retryable  # the job may try again later with the stored token
    assert len(api.requests) == 1


def test_refresh_is_resent_when_it_never_left_or_was_throttled() -> None:
    sleep = RecordingSleep()
    api = FakeQboApi().on(
        "POST",
        TOKEN_URL,
        _raise(httpx.ConnectError("refused")),
        json_response(429, {}, headers={"retry-after": "3"}),
        token_response(refresh_token="RT-2"),
    )
    assert gateway(api, sleep=sleep).refresh(refresh_token="RT-1").refresh_token == "RT-2"
    assert len(api.requests) == 3
    assert sleep.calls[-1] == 3.0


def test_token_server_error_is_retryable_but_not_resent_inline() -> None:
    api = FakeQboApi().on(
        "POST", TOKEN_URL, json_response(503, {"error": "temporarily_unavailable"})
    )
    with pytest.raises(ProviderError) as info:
        gateway(api).refresh(refresh_token="RT-1")
    assert info.value.retryable and not isinstance(info.value, ReauthorizationRequired)
    assert len(api.requests) == 1


def test_bad_client_credentials_are_reported_as_configuration_problem() -> None:
    api = FakeQboApi().on("POST", TOKEN_URL, json_response(401, {"error": "invalid_client"}))
    with pytest.raises(ProviderError, match="LEDGER_QBO_CLIENT_SECRET") as info:
        gateway(api).refresh(refresh_token="RT-1")
    assert QBO_CLIENT_SECRET not in str(info.value)


def test_revoke() -> None:
    api = FakeQboApi().on("POST", REVOKE_URL, httpx.Response(200))
    gateway(api).revoke(token="RT-1")
    (request,) = api.requests
    assert basic_credentials(request) == ("qbo-test-client-id", QBO_CLIENT_SECRET)
    assert json.loads(request.content) == {"token": "RT-1"}


def _raise(exc: Exception) -> Any:
    def responder(_request: httpx.Request) -> httpx.Response:
        raise exc

    return responder
