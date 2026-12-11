"""HTTP plumbing for the Plaid API: authentication, error mapping and retry discipline.

Every Plaid endpoint is a JSON ``POST``. Credentials travel in the ``PLAID-CLIENT-ID`` /
``PLAID-SECRET`` headers rather than the body, so request bodies never contain the secret.

Retry discipline depends on whether repeating a call is harmless:

* Reads (``/transactions/sync``, ``/item/get``, ``/webhook_verification_key/get``) and calls whose
  repetition is harmless (``/link/token/create``, ``/item/remove``) are retried on transport errors,
  rate limits and Plaid's transient error codes.
* ``/item/public_token/exchange`` consumes a single-use token. It is retried only when the request
  provably never reached Plaid (connection could not be established) or Plaid rejected it with
  HTTP 429. A timeout after sending means the outcome is unknown; repeating it could only fail with
  an invalid public token, so the error is surfaced instead.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Mapping
from typing import Any, Final

import httpx

from ledger.config.settings import PlaidSettings
from ledger.errors import ProviderError, ReauthorizationRequired
from ledger.integrations.http import (
    RetryableResponse,
    RetryPolicy,
    Timeouts,
    build_client,
    call_with_retries,
    decode_json,
    response_json,
)

PROVIDER: Final = "plaid"

# Pinned API version: response shapes (including ``transactions_update_status`` and
# ``original_description``) are those of this version regardless of the dashboard default.
PLAID_API_VERSION: Final = "2020-09-14"

# Codes Plaid documents as transient on its side.
_TRANSIENT_CODES: Final = frozenset(
    {
        "INTERNAL_SERVER_ERROR",
        "PLANNED_MAINTENANCE",
        "INSTITUTION_DOWN",
        "INSTITUTION_NOT_RESPONDING",
        "INSTITUTION_NOT_AVAILABLE",
    }
)
# RATE_LIMIT_EXCEEDED codes that waiting does not fix.
_PERMANENT_RATE_LIMIT_CODES: Final = frozenset({"CREDITS_EXHAUSTED", "TRIAL_CONNECTION_LIMIT"})
# Item errors that only the end user can resolve by re-linking through Link update mode.
_REAUTHORIZATION_CODES: Final = frozenset({"ITEM_LOGIN_REQUIRED"})

# Transport failures where the request was never transmitted, so repeating it cannot duplicate
# a side effect.
_NOT_SENT: Final = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)

_MAX_MESSAGE: Final = 300


def plaid_error(response: httpx.Response) -> ProviderError:
    """Map a non-2xx Plaid response to a typed error.

    Plaid's error object carries ``error_type``, ``error_code``, ``error_message``,
    ``display_message`` and ``request_id``; handling keys on ``error_code`` as Plaid recommends.
    """
    try:
        body = decode_json(response.content)
    except ValueError:
        body = None
    status = response.status_code
    if isinstance(body, dict) and isinstance(body.get("error_code"), str):
        code: str = body["error_code"]
        error_type = body.get("error_type")
        message = str(body.get("error_message") or "")[:_MAX_MESSAGE]
        request_id = body.get("request_id") if isinstance(body.get("request_id"), str) else None
        retryable = code in _TRANSIENT_CODES or (
            error_type == "RATE_LIMIT_EXCEEDED" and code not in _PERMANENT_RATE_LIMIT_CODES
        )
        error_class = ReauthorizationRequired if code in _REAUTHORIZATION_CODES else ProviderError
        return error_class(
            PROVIDER,
            f"{error_type}/{code}: {message}",
            status=status,
            provider_code=code,
            retryable=retryable,
            request_id=request_id,
        )
    return ProviderError(
        PROVIDER,
        f"HTTP {status} without a Plaid error object",
        status=status,
        retryable=status == 429 or status >= 500,
    )


class PlaidClient:
    """Thread-safe (``httpx.Client`` is); one instance per gateway."""

    def __init__(
        self,
        settings: PlaidSettings,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
        policy: RetryPolicy | None = None,
    ) -> None:
        self._settings = settings
        self._http = build_client(
            base_url=settings.base_url,
            # /transactions/sync pages of 500 can take tens of seconds on large Items.
            timeouts=Timeouts(connect=5.0, read=60.0, write=30.0, pool=5.0),
            transport=transport,
            headers={"Plaid-Version": PLAID_API_VERSION, "Accept": "application/json"},
        )
        self._sleep = sleep
        self._jitter = jitter
        self._policy = policy or RetryPolicy(max_attempts=4, base_delay=1.0, max_total_delay=60.0)

    def close(self) -> None:
        self._http.close()

    def _auth_headers(self) -> dict[str, str]:
        # The only place the Plaid secret is revealed: the outgoing request headers.
        return {
            "PLAID-CLIENT-ID": self._settings.client_id,
            "PLAID-SECRET": self._settings.secret.reveal(),
        }

    def post(
        self,
        path: str,
        body: Mapping[str, Any],
        *,
        repeatable: bool,
        policy: RetryPolicy | None = None,
        timeouts: Timeouts | None = None,
    ) -> dict[str, Any]:
        """POST ``body`` to ``path`` and return the decoded JSON object.

        ``repeatable`` declares whether sending the request twice is harmless (see module doc).
        ``policy`` and ``timeouts`` override the client's defaults for calls made on a latency
        budget (webhook verification runs inside an HTTP request).
        """
        last_transient: list[ProviderError] = []

        def attempt() -> dict[str, Any]:
            last_transient.clear()
            try:
                response = self._http.post(
                    path,
                    json=dict(body),
                    headers=self._auth_headers(),
                    timeout=timeouts.to_httpx()
                    if timeouts is not None
                    else httpx.USE_CLIENT_DEFAULT,
                )
            except _NOT_SENT:
                raise
            except httpx.TransportError as exc:
                if repeatable:
                    raise
                raise ProviderError(
                    PROVIDER,
                    f"{path}: outcome unknown after {exc.__class__.__name__}; not repeated because "
                    "the call is not idempotent",
                    retryable=False,
                ) from None
            if response.is_success:
                data = response_json(response, PROVIDER)
                if not isinstance(data, dict):
                    raise ProviderError(
                        PROVIDER, f"{path}: expected a JSON object", status=response.status_code
                    )
                return data
            error = plaid_error(response)
            if error.retryable and (repeatable or response.status_code == 429):
                last_transient.append(error)
                raise RetryableResponse(response)
            raise error

        try:
            return call_with_retries(
                attempt,
                provider=PROVIDER,
                policy=policy or self._policy,
                sleep=self._sleep,
                jitter=self._jitter,
            )
        except ProviderError as exc:
            # call_with_retries gives up with a generic error; surface Plaid's own code instead.
            if last_transient and exc is not last_transient[0]:
                final = last_transient[0]
                raise type(final)(
                    PROVIDER,
                    f"{final.message.removeprefix(PROVIDER + ': ')} (gave up after retries)",
                    status=final.status,
                    provider_code=final.provider_code,
                    retryable=True,
                    request_id=final.request_id,
                ) from None
            raise
