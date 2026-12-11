"""Request checks and response headers for the review interface.

Identity: the interface runs behind an authenticating reverse proxy (oauth2-proxy in the
deployment files) that forwards the user's bearer token in ``Authorization``. The interface
verifies that token with the same ``Authenticator`` as the JSON API; it never issues, stores or
echoes tokens and sets no cookies of its own.

Cross-site request forgery: every state-changing request (POST) must carry an ``Origin`` header
equal to ``LEDGER_PUBLIC_ORIGIN``. When the browser sends ``Sec-Fetch-Site`` it must be
``same-origin``. Without a configured public origin no state-changing request is accepted
(fail closed). The proxy's own session cookie is the only ambient credential, and it is never
honoured for a request from another origin.
"""

from __future__ import annotations

from typing import Final

from fastapi import Request
from starlette.responses import Response

from ledger.app.container import AppContainer
from ledger.domain import Actor
from ledger.errors import ConfigurationError, PermissionDenied
from ledger.service.auth import Authenticator

SECURITY_HEADERS: Final = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cache-Control": "no-store",
}


def apply_security_headers(response: Response, *, cacheable: bool = False) -> None:
    for name, value in SECURITY_HEADERS.items():
        if name == "Cache-Control" and cacheable:
            continue
        response.headers[name] = value


def _normalise(origin: str) -> str:
    return origin.strip().rstrip("/").lower()


def require_same_origin(request: Request) -> None:
    """Dependency for every POST route of the interface."""
    container: AppContainer = request.app.state.container
    expected = container.settings.http.public_origin
    if not expected:
        raise ConfigurationError(
            "LEDGER_PUBLIC_ORIGIN",
            "must be set (scheme://host[:port]) before the review interface accepts changes",
        )
    origin = request.headers.get("origin")
    if origin is None or _normalise(origin) != _normalise(expected):
        raise PermissionDenied(
            "this change must be submitted from the review interface itself "
            "(the request's Origin is missing or belongs to another site)",
            details={"reason": "origin_mismatch"},
        )
    site = request.headers.get("sec-fetch-site")
    if site is not None and site != "same-origin":
        raise PermissionDenied(
            "this change must be submitted from the review interface itself",
            details={"reason": "cross_site", "sec_fetch_site": site},
        )


def current_actor(request: Request) -> Actor:
    """The verified user behind the proxy-forwarded bearer token."""
    authenticator: Authenticator = request.app.state.authenticator
    actor = authenticator.authenticate(request.headers.get("authorization"))
    request.state.actor = actor
    request.state.actor_subject = actor.subject
    return actor
