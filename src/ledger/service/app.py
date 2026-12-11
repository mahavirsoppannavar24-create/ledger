"""The FastAPI application.

``create_app(container)`` mounts every router under ``/api/v1`` and installs, outermost first:

* request id: ``X-Request-ID`` is accepted when well-formed (otherwise generated), echoed on
  the response and attached to every log line and problem body;
* cross-site refusal: a state-changing ``/api/`` request a browser sent from another origin is
  refused with 403 (``CrossSiteRequestMiddleware``);
* body size limit: ``Content-Length`` above ``LEDGER_MAX_UPLOAD_BYTES`` is refused with 413
  before the body is read, and a body without a length is counted while it streams;
* problem responses for every error (``ledger.service.errors``).

``export_openapi(path)`` writes the OpenAPI document; the checked-in
``openapi/ledger.openapi.json`` is tested to equal it.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

from fastapi import APIRouter, FastAPI
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ledger import __version__
from ledger.app.container import AppContainer, SystemClock
from ledger.config.settings import HttpSettings, Settings, Unavailable
from ledger.service.api import api_router
from ledger.service.auth import Authenticator
from ledger.service.errors import install_error_handlers, problem_response
from ledger.service.logging import configure_logging, request_id_var

REQUEST_ID_HEADER: Final = "x-request-id"
REQUEST_ID_RE: Final = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
OPENAPI_URL: Final = "/api/v1/openapi.json"

DESCRIPTION: Final = """\
Bank reconciliation service. Proposes matches between bank transactions and open invoices and
bills; people review, approve and export them. Nothing here moves money or authorises payments.

Authentication: OIDC bearer tokens. Authorisation: ledger roles (viewer, preparer, approver,
poster, admin) mapped from a token claim. Errors use one problem body:
`{code, message, details, request_id}`. Money is `{currency, minor, display}`; `minor` is exact.
"""


class _BodyTooLarge(Exception):
    """Raised from ``receive`` when the streamed body exceeds the limit."""


class RequestIdMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        supplied = None
        for name, value in scope.get("headers", ()):
            if name == REQUEST_ID_HEADER.encode():
                supplied = value.decode("latin-1")
                break
        request_id = (
            supplied if supplied and REQUEST_ID_RE.fullmatch(supplied) else uuid.uuid4().hex
        )
        request_id_var.set(request_id)
        scope.setdefault("state", {})["request_id"] = request_id

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (k, v) for k, v in message.get("headers", []) if k != REQUEST_ID_HEADER.encode()
                ]
                headers.append((REQUEST_ID_HEADER.encode(), request_id.encode()))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_id)


class BodySizeLimitMiddleware:
    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    def _too_large(self) -> Any:
        return problem_response(
            413,
            "payload_too_large",
            f"the request body exceeds {self.max_bytes} bytes",
            {"max_bytes": self.max_bytes},
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        for name, value in scope.get("headers", ()):
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = -1
                if declared < 0 or declared > self.max_bytes:
                    await self._too_large()(scope, receive, send)
                    return
        received = 0
        exceeded = False
        started = False

        async def limited_receive() -> Message:
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    exceeded = True
                    raise _BodyTooLarge
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal started
            if exceeded and not started:
                return  # the 413 below replaces whatever the app made of the failure
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except _BodyTooLarge:
            exceeded = True
        if exceeded and not started:
            await self._too_large()(scope, receive, send)


UNSAFE_METHODS: Final = frozenset({"POST", "PUT", "PATCH", "DELETE"})
API_PREFIX: Final = "/api/"
# Provider callbacks: authenticated by their signatures, sent server to server.
CSRF_EXEMPT_PREFIXES: Final = ("/api/v1/webhooks/",)


def _normalise_origin(origin: str) -> str:
    return origin.strip().rstrip("/").lower()


class CrossSiteRequestMiddleware:
    """Refuses state-changing API requests that a browser sent on behalf of another site.

    The deployment puts an authenticating proxy in front of the whole service, and the proxy
    turns its session cookie into the ``Authorization`` header. For a browser that cookie is
    an ambient credential for ``/api/v1`` too, and several unsafe endpoints accept what a plain
    HTML form can send without a CORS preflight (multipart uploads, bodiless POSTs). The
    cookie's ``SameSite=lax`` does not stop a sibling subdomain (same site, other origin).

    Browsers mark such requests; API clients that are not browsers send neither header and are
    unaffected. An unsafe request to ``/api/`` is refused with 403 when ``Sec-Fetch-Site`` is
    present and not ``same-origin``, or when ``Origin`` is present and is not
    ``LEDGER_PUBLIC_ORIGIN`` (with no public origin configured, any browser origin is refused:
    the service has no page of its own that calls the JSON API).
    """

    def __init__(self, app: ASGIApp, *, public_origin: str | None) -> None:
        self.app = app
        self.expected = _normalise_origin(public_origin) if public_origin else None

    def _refusal(self, origin: str | None, site: str | None) -> str | None:
        if site is not None and site != "same-origin":
            return "cross_site"
        if origin is not None and (
            self.expected is None or _normalise_origin(origin) != self.expected
        ):
            return "origin_mismatch"
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope.get("method", "GET") not in UNSAFE_METHODS
            or not str(scope.get("path", "")).startswith(API_PREFIX)
            or str(scope.get("path", "")).startswith(CSRF_EXEMPT_PREFIXES)
        ):
            await self.app(scope, receive, send)
            return
        origin: str | None = None
        site: str | None = None
        for name, value in scope.get("headers", ()):
            if name == b"origin":
                origin = value.decode("latin-1")
            elif name == b"sec-fetch-site":
                site = value.decode("latin-1").strip().lower()
        reason = self._refusal(origin, site)
        if reason is None:
            await self.app(scope, receive, send)
            return
        response = problem_response(
            403,
            "permission_denied",
            "a browser request from another site cannot change data through the API",
            {"reason": reason},
        )
        await response(scope, receive, send)


def create_app(container: AppContainer, *, extra_routers: Sequence[APIRouter] = ()) -> FastAPI:
    settings = container.settings
    configure_logging(settings.log_level, settings.log_format)
    app = FastAPI(
        title="Ledger",
        version=__version__,
        description=DESCRIPTION,
        openapi_url=OPENAPI_URL,
        docs_url=None,
        redoc_url=None,
    )
    app.state.container = container
    app.state.authenticator = Authenticator(
        settings.oidc, clock=container.clock, transport=container.http_transport
    )
    install_error_handlers(app)
    app.include_router(api_router())
    for router in extra_routers:
        app.include_router(router)
    # add_middleware wraps: the last added is outermost.
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.http.max_upload_bytes)
    app.add_middleware(CrossSiteRequestMiddleware, public_origin=settings.http.public_origin)
    app.add_middleware(RequestIdMiddleware)
    return app


def _schema_container() -> AppContainer:
    """A container with every capability unavailable: the schema does not depend on them."""
    reason = "not configured (schema export)"
    settings = Settings(
        http=HttpSettings(),
        database=Unavailable(reason),
        oidc=Unavailable(reason),
        token_keys=(),
        plaid=Unavailable(reason),
        qbo=Unavailable(reason),
        azure_di=Unavailable(reason),
        anthropic=Unavailable(reason),
    )
    return AppContainer(
        settings=settings,
        clock=SystemClock(),
        store=Unavailable(reason),
        statement_parser=Unavailable(reason),
        profiles=Unavailable(reason),
        plaid=Unavailable(reason),
        qbo=Unavailable(reason),
        invoice_extractor=Unavailable(reason),
        remittance_interpreter=Unavailable(reason),
    )


def openapi_schema() -> dict[str, Any]:
    schema: dict[str, Any] = create_app(_schema_container()).openapi()
    return schema


def openapi_text() -> str:
    return json.dumps(openapi_schema(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def export_openapi(path: str | Path) -> Path:
    """Write the OpenAPI document (stable formatting: sorted keys, two-space indent)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(openapi_text(), encoding="utf-8")
    return target


__all__ = ["create_app", "export_openapi", "openapi_schema", "openapi_text"]
