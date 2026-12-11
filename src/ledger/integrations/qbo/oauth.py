"""Intuit OAuth 2.0 for QuickBooks Online: authorization URL, code exchange, refresh, revoke.

Token requests authenticate the app with HTTP Basic (``client_secret_basic``) and send a form
body. Two properties of Intuit's token endpoint shape the error handling:

* A refresh token may be rotated on every refresh, and the previous value stops working. The
  gateway therefore always returns the refresh token from the response; the caller stores it
  under the credential row lock before anything else.
* Refreshing is not repeatable: Intuit documents that a second request with the same refresh
  token fails with ``invalid_grant``. A refresh (or code exchange) is therefore re-sent only when
  the request provably never left this process (connection not established) or Intuit refused
  it with 429. Any other transport failure leaves the outcome unknown and is reported as a
  retryable ``ProviderError``; if Intuit did rotate the token, the next attempt receives
  ``invalid_grant`` and the connection moves to ``reauthorization_required``.

``expires_in`` values are converted to absolute times measured from *before* the request was
sent, so a stored expiry is never later than the real one.
"""

from __future__ import annotations

import base64
import random
import time
from collections.abc import Callable, Mapping
from datetime import timedelta
from typing import Any, Final
from urllib.parse import urlencode

import httpx

from ledger.config.settings import QboSettings
from ledger.contracts.providers import QboTokens
from ledger.contracts.store import Clock
from ledger.errors import ProviderError, ReauthorizationRequired
from ledger.integrations.http import (
    RetryableResponse,
    RetryPolicy,
    Timeouts,
    build_client,
    call_with_retries,
    decode_json,
)

PROVIDER: Final = "qbo"
AUTHORIZE_URL: Final = "https://appcenter.intuit.com/connect/oauth2"
TOKEN_URL: Final = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"  # noqa: S105
REVOKE_URL: Final = "https://developer.api.intuit.com/v2/oauth2/tokens/revoke"
ACCOUNTING_SCOPE: Final = "com.intuit.quickbooks.accounting"

_NOT_SENT: Final = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def _positive_int(data: Mapping[str, Any], key: str) -> int | None:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


class QboOAuthClient:
    def __init__(
        self,
        settings: QboSettings,
        *,
        clock: Clock,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
        policy: RetryPolicy | None = None,
    ) -> None:
        self._settings = settings
        self._clock = clock
        self._http = build_client(
            timeouts=Timeouts(connect=5.0, read=30.0, write=30.0, pool=5.0),
            transport=transport,
            headers={"Accept": "application/json"},
        )
        self._sleep = sleep
        self._jitter = jitter
        self._policy = policy or RetryPolicy(max_attempts=3, base_delay=1.0, max_total_delay=30.0)

    def close(self) -> None:
        self._http.close()

    def _basic(self) -> str:
        # The client secret is revealed only here, into the outgoing Authorization header.
        raw = f"{self._settings.client_id}:{self._settings.client_secret.reveal()}"
        return "Basic " + base64.b64encode(raw.encode("utf-8")).decode("ascii")

    # -- authorization ------------------------------------------------------------------------

    def authorization_url(self, *, state: str) -> str:
        if not state:
            raise ValueError("state must be a non-empty unguessable value")
        query = urlencode(
            {
                "client_id": self._settings.client_id,
                "response_type": "code",
                "scope": ACCOUNTING_SCOPE,
                "redirect_uri": self._settings.redirect_uri,
                "state": state,
            }
        )
        return f"{AUTHORIZE_URL}?{query}"

    def exchange_code(self, *, code: str, realm_id: str) -> QboTokens:
        if not code or not realm_id:
            raise ValueError("code and realm_id are required")
        tokens = self._token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._settings.redirect_uri,
            },
            previous_refresh_token=None,
            what="authorization code exchange",
        )
        return QboTokens(
            access_token=tokens.access_token,
            access_expires_at=tokens.access_expires_at,
            refresh_token=tokens.refresh_token,
            refresh_expires_at=tokens.refresh_expires_at,
            realm_id=realm_id,
        )

    def refresh(self, *, refresh_token: str) -> QboTokens:
        if not refresh_token:
            raise ValueError("refresh_token is empty")
        return self._token_request(
            {"grant_type": "refresh_token", "refresh_token": refresh_token},
            previous_refresh_token=refresh_token,
            what="token refresh",
        )

    def revoke(self, *, token: str) -> None:
        def attempt() -> None:
            response = self._http.post(
                REVOKE_URL, json={"token": token}, headers={"Authorization": self._basic()}
            )
            if response.is_success:
                return
            if response.status_code == 429 or response.status_code >= 500:
                raise RetryableResponse(response)
            raise ProviderError(
                PROVIDER,
                f"token revocation rejected (HTTP {response.status_code})",
                status=response.status_code,
                request_id=response.headers.get("intuit_tid"),
            )

        # Revoking an already revoked token changes nothing, so every failure may be retried.
        call_with_retries(
            attempt, provider=PROVIDER, policy=self._policy, sleep=self._sleep, jitter=self._jitter
        )

    # -- token endpoint -------------------------------------------------------------------------

    def _token_request(
        self, form: Mapping[str, str], *, previous_refresh_token: str | None, what: str
    ) -> QboTokens:
        issued_from = self._clock.now()

        def attempt() -> httpx.Response:
            try:
                response = self._http.post(
                    TOKEN_URL, data=dict(form), headers={"Authorization": self._basic()}
                )
            except _NOT_SENT:
                raise
            except httpx.TransportError as exc:
                raise ProviderError(
                    PROVIDER,
                    f"{what}: outcome unknown after {exc.__class__.__name__}; not repeated "
                    "because Intuit refresh tokens and codes are single-use",
                    retryable=True,
                ) from None
            if response.status_code == 429:
                raise RetryableResponse(response)
            return response

        response = call_with_retries(
            attempt, provider=PROVIDER, policy=self._policy, sleep=self._sleep, jitter=self._jitter
        )
        request_id = response.headers.get("intuit_tid")
        try:
            data = decode_json(response.content)
        except ValueError:
            data = None
        if not response.is_success:
            error = data.get("error") if isinstance(data, dict) else None
            if error == "invalid_grant":
                raise ReauthorizationRequired(
                    PROVIDER,
                    f"{what} rejected with invalid_grant: the QuickBooks connection must be "
                    "re-authorised",
                    status=response.status_code,
                    provider_code="invalid_grant",
                    request_id=request_id,
                )
            if error == "invalid_client" or response.status_code == 401:
                raise ProviderError(
                    PROVIDER,
                    f"{what}: client credentials rejected; check LEDGER_QBO_CLIENT_ID and "
                    "LEDGER_QBO_CLIENT_SECRET",
                    status=response.status_code,
                    provider_code="invalid_client",
                    request_id=request_id,
                )
            raise ProviderError(
                PROVIDER,
                f"{what} failed (HTTP {response.status_code}, error {error!r})",
                status=response.status_code,
                provider_code=error if isinstance(error, str) else None,
                retryable=response.status_code >= 500,
                request_id=request_id,
            )
        if not isinstance(data, dict):
            raise ProviderError(PROVIDER, f"{what}: response is not a JSON object")
        access_token = data.get("access_token")
        token_type = data.get("token_type")
        expires_in = _positive_int(data, "expires_in")
        if not isinstance(access_token, str) or not access_token or expires_in is None:
            raise ProviderError(PROVIDER, f"{what}: response lacks access_token / expires_in")
        if not isinstance(token_type, str) or token_type.lower() != "bearer":
            raise ProviderError(PROVIDER, f"{what}: unexpected token_type {token_type!r}")
        refresh_token = data.get("refresh_token")
        if not isinstance(refresh_token, str) or not refresh_token:
            # RFC 6749 section 6: without a new refresh token the presented one stays valid.
            if previous_refresh_token is None:
                raise ProviderError(PROVIDER, f"{what}: response lacks refresh_token")
            refresh_token = previous_refresh_token
        refresh_in = _positive_int(data, "x_refresh_token_expires_in")
        return QboTokens(
            access_token=access_token,
            access_expires_at=issued_from + timedelta(seconds=expires_in),
            refresh_token=refresh_token,
            refresh_expires_at=(
                issued_from + timedelta(seconds=refresh_in) if refresh_in is not None else None
            ),
        )
