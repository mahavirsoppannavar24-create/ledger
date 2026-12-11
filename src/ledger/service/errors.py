"""Error -> HTTP problem mapping.

Every error response has the same body: ``{code, message, details, request_id}``. ``code`` is
the stable error code of ``ledger.errors``; ``message`` is for humans. Unexpected exceptions
and defects are logged with an incident id and answered with a 500 that carries only that id:
internal detail never reaches the client.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Final

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from ledger.app.common import new_incident_id
from ledger.errors import (
    AuthenticationError,
    ConfigurationError,
    ConflictError,
    DefectError,
    InputError,
    IntegrationError,
    IntegrationUnavailable,
    LedgerError,
    MoneyError,
    NotFound,
    PermissionDenied,
    ProviderError,
    ReauthorizationRequired,
    TransientStoreError,
    WebhookVerificationError,
)
from ledger.service.logging import request_id_var

log = logging.getLogger("ledger.service.errors")

# Retry-After (seconds) for failures another attempt can clear: a transaction the database
# aborted under contention, and a database that cannot be reached right now.
RETRY_AFTER_TRANSIENT_STORE: Final = 1
RETRY_AFTER_DATABASE_UNAVAILABLE: Final = 5

# Most specific first: the first matching class decides the status.
STATUS_BY_ERROR: Final[tuple[tuple[type[LedgerError], int], ...]] = (
    (AuthenticationError, 401),
    (WebhookVerificationError, 401),
    (PermissionDenied, 403),
    (NotFound, 404),
    (ReauthorizationRequired, 409),  # the connection needs a human; retrying will not help
    (TransientStoreError, 503),  # nothing was written; the same request can be sent again
    (ConflictError, 409),  # includes StaleProposalError and FencingError
    (InputError, 422),
    (MoneyError, 422),
    (IntegrationUnavailable, 503),
    (ProviderError, 502),
    (IntegrationError, 502),
    (ConfigurationError, 500),
    (DefectError, 500),
)

_HTTP_CODES: Final = {
    400: "bad_request",
    401: "authentication_failed",
    403: "permission_denied",
    404: "not_found",
    405: "method_not_allowed",
    406: "not_acceptable",
    409: "conflict",
    413: "payload_too_large",
    415: "unsupported_media_type",
    422: "request_invalid",
    429: "too_many_requests",
    503: "unavailable",
}


class Problem(BaseModel):
    """The body of every error response."""

    code: str = Field(description="Stable machine-readable error code.")
    message: str = Field(description="Human-readable explanation.")
    details: dict[str, Any] = Field(default_factory=dict)
    request_id: str | None = Field(default=None, description="Echoed X-Request-ID.")


def status_for(exc: LedgerError) -> int:
    if isinstance(exc, ProviderError) and exc.retry_after_seconds is not None:
        return 503  # ledger refuses the work for now; the provider did not fail
    for cls, status in STATUS_BY_ERROR:
        if isinstance(exc, cls):
            return status
    return 500


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [_jsonable(v) for v in value]
    return str(value)


def problem_response(
    status: int,
    code: str,
    message: str,
    details: Mapping[str, Any] | None = None,
    *,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    body = Problem(
        code=code,
        message=message,
        details=_jsonable(dict(details or {})),
        request_id=request_id_var.get(),
    )
    return JSONResponse(
        body.model_dump(),
        status_code=status,
        headers=dict(headers or {}),
        media_type="application/problem+json",
    )


def _retry_after(exc: LedgerError) -> int | None:
    if isinstance(exc, TransientStoreError):
        return RETRY_AFTER_TRANSIENT_STORE
    if isinstance(exc, IntegrationUnavailable) and exc.transient:
        return RETRY_AFTER_DATABASE_UNAVAILABLE
    if isinstance(exc, ProviderError):
        return exc.retry_after_seconds
    return None


def ledger_error_response(exc: LedgerError) -> JSONResponse:
    status = status_for(exc)
    if status == 500:
        incident = new_incident_id()
        log.error(
            "request failed: %s",
            exc.code,
            extra={"incident_id": incident, "error_code": exc.code},
            exc_info=exc,
        )
        message = (
            "the service is misconfigured"
            if isinstance(exc, ConfigurationError)
            else "internal error"
        )
        return problem_response(500, exc.code, message, {"incident_id": incident})
    headers: dict[str, str] = {}
    if status == 401:
        headers["WWW-Authenticate"] = 'Bearer realm="ledger"'
        if exc.code == AuthenticationError.code:
            headers["WWW-Authenticate"] += ', error="invalid_token"'
    retry_after = _retry_after(exc)
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    if isinstance(exc, IntegrationUnavailable | ProviderError) and status in (502, 503):
        log.warning("integration problem: %s", exc.message, extra={"error_code": exc.code})
    return problem_response(status, exc.code, exc.message, exc.details, headers=headers)


async def _ledger_error(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, LedgerError):  # pragma: no cover - registration guarantees it
        raise exc
    return ledger_error_response(exc)


async def _validation_error(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RequestValidationError):  # pragma: no cover
        raise exc
    errors = [
        {
            "loc": [str(part) for part in err.get("loc", ())],
            "msg": str(err.get("msg", "")),
            "type": str(err.get("type", "")),
        }
        for err in exc.errors()
    ]
    return problem_response(422, "request_invalid", "the request is invalid", {"errors": errors})


async def _http_error(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, StarletteHTTPException):  # pragma: no cover
        raise exc
    code = _HTTP_CODES.get(exc.status_code, "http_error")
    message = exc.detail if isinstance(exc.detail, str) else code.replace("_", " ")
    return problem_response(exc.status_code, code, message, headers=dict(exc.headers or {}))


async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
    incident = new_incident_id()
    log.error("unhandled exception", extra={"incident_id": incident}, exc_info=exc)
    return problem_response(500, "internal_error", "internal error", {"incident_id": incident})


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(LedgerError, _ledger_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(Exception, _unexpected)


# Documented in OpenAPI on every route.
PROBLEM_RESPONSES: Final[dict[int | str, dict[str, Any]]] = {
    401: {"model": Problem, "description": "Missing or invalid bearer token."},
    403: {"model": Problem, "description": "The caller's roles do not allow this."},
    422: {"model": Problem, "description": "Invalid request."},
    503: {"model": Problem, "description": "A required capability is not configured."},
}
