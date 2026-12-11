"""OIDC bearer-token authentication.

* Discovery: ``<issuer>/.well-known/openid-configuration`` (OpenID Connect Discovery 1.0); the
  document's ``issuer`` must equal the configured issuer and ``jwks_uri`` must be https (http
  only for a loopback issuer, for local identity providers).
* JWKS: fetched with httpx and explicit timeouts, cached by ``kid`` for
  ``jwks_cache_seconds``. A token whose ``kid`` is not cached triggers one refresh (rate
  limited, so random kids cannot turn the service into a JWKS amplifier); still unknown -> 401.
* Signature algorithms: only the configured asymmetric allow-list. ``none`` and every HMAC
  algorithm are rejected before any key is looked at.
* Claims: ``iss`` and ``aud`` exact; ``exp`` required, ``nbf`` and ``iat`` honoured when
  present, all with the configured leeway against the service clock; ``sub`` required.
* Roles: read from a dotted claim path (a list, or a space-separated string) and mapped through
  ``role_map``; IdP roles without a mapping are ignored. A valid token with no ledger role is
  authenticated but authorised for nothing (403).

When OIDC is not configured every protected route answers 503 with the reason. There is no
anonymous or development bypass.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlsplit

import httpx
import jwt
from jwt.exceptions import InvalidTokenError, PyJWKError

from ledger.config.settings import OidcSettings, Unavailable
from ledger.contracts.store import Clock
from ledger.domain import Actor, Role
from ledger.errors import AuthenticationError, IntegrationUnavailable, ProviderError

log = logging.getLogger("ledger.service.auth")

DISCOVERY_PATH: Final = "/.well-known/openid-configuration"
HTTP_TIMEOUT: Final = httpx.Timeout(5.0, connect=3.0)
MAX_DOCUMENT_BYTES: Final = 512 * 1024
MIN_REFRESH_INTERVAL_SECONDS: Final = 30.0
MAX_TOKEN_CHARS: Final = 16 * 1024
SYSTEM_PREFIX: Final = "system:"
_FORBIDDEN_ALGORITHMS: Final = frozenset({"none", "HS256", "HS384", "HS512"})


def _is_loopback(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_url(url: str, issuer: str, what: str) -> str:
    parts = urlsplit(url)
    if parts.scheme == "https" or (parts.scheme == "http" and _is_loopback(issuer)):
        return url
    raise ProviderError("oidc", f"{what} must be an https URL, got {url!r}")


def claim_at(claims: Mapping[str, Any], path: str) -> Any:
    """Value at a dotted path (``realm_access.roles``), or None."""
    value: Any = claims
    for part in path.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return None
        value = value[part]
    return value


def roles_from_claims(
    claims: Mapping[str, Any], path: str, role_map: Mapping[str, Role]
) -> frozenset[Role]:
    raw = claim_at(claims, path)
    if isinstance(raw, str):
        names = raw.split()
    elif isinstance(raw, list | tuple):
        names = [n for n in raw if isinstance(n, str)]
    else:
        names = []
    return frozenset(role_map[n] for n in names if n in role_map)


@dataclass
class _KeyCache:
    keys: dict[str, dict[str, Any]]
    fetched_at: float


class OidcVerifier:
    """Verifies bearer tokens against one issuer. Thread-safe; one instance per process."""

    def __init__(
        self,
        settings: OidcSettings,
        *,
        clock: Clock,
        transport: httpx.BaseTransport | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._clock = clock
        self._transport = transport
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._jwks_uri: str | None = None
        self._cache: _KeyCache | None = None
        self._last_forced_refresh = float("-inf")

    # -- HTTP -------------------------------------------------------------------------------

    def _get_json(self, url: str, what: str) -> dict[str, Any]:
        try:
            with httpx.Client(
                transport=self._transport, timeout=HTTP_TIMEOUT, follow_redirects=False
            ) as client:
                response = client.get(url, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise ProviderError(
                "oidc", f"{what} request failed: {type(exc).__name__}", retryable=True
            ) from exc
        if response.status_code != 200:
            raise ProviderError(
                "oidc",
                f"{what} returned HTTP {response.status_code}",
                status=response.status_code,
                retryable=response.status_code >= 500,
            )
        if len(response.content) > MAX_DOCUMENT_BYTES:
            raise ProviderError("oidc", f"{what} is larger than {MAX_DOCUMENT_BYTES} bytes")
        try:
            body = json.loads(response.content)
        except ValueError as exc:
            raise ProviderError("oidc", f"{what} is not JSON") from exc
        if not isinstance(body, dict):
            raise ProviderError("oidc", f"{what} is not a JSON object")
        return body

    def _discover(self) -> str:
        if self._jwks_uri is not None:
            return self._jwks_uri
        issuer = self._settings.issuer
        document = self._get_json(issuer + DISCOVERY_PATH, "OIDC discovery")
        if str(document.get("issuer", "")).rstrip("/") != issuer:
            raise ProviderError(
                "oidc", "the discovery document names a different issuer than configured"
            )
        jwks_uri = document.get("jwks_uri")
        if not isinstance(jwks_uri, str) or not jwks_uri:
            raise ProviderError("oidc", "the discovery document has no jwks_uri")
        self._jwks_uri = _check_url(jwks_uri, issuer, "jwks_uri")
        return self._jwks_uri

    def _fetch_keys(self) -> _KeyCache:
        document = self._get_json(self._discover(), "JWKS")
        raw_keys = document.get("keys")
        if not isinstance(raw_keys, list):
            raise ProviderError("oidc", "the JWKS document has no keys array")
        keys: dict[str, dict[str, Any]] = {}
        for entry in raw_keys:
            if not isinstance(entry, dict) or entry.get("use", "sig") != "sig":
                continue
            kid = entry.get("kid")
            keys[kid if isinstance(kid, str) else ""] = entry
        return _KeyCache(keys, self._monotonic())

    def _key_set(self, *, refresh_for_kid: str | None = None) -> dict[str, dict[str, Any]]:
        with self._lock:
            now = self._monotonic()
            cache = self._cache
            expired = cache is None or now - cache.fetched_at >= self._settings.jwks_cache_seconds
            unknown = (
                refresh_for_kid is not None
                and cache is not None
                and refresh_for_kid not in cache.keys
                and now - self._last_forced_refresh >= MIN_REFRESH_INTERVAL_SECONDS
            )
            if expired or unknown:
                if unknown:
                    self._last_forced_refresh = now
                    log.info("JWKS refresh for an unknown key id")
                self._cache = self._fetch_keys()
            assert self._cache is not None
            return self._cache.keys

    # -- verification -------------------------------------------------------------------------

    def _select_key(self, kid: str | None, alg: str) -> jwt.PyJWK:
        keys = self._key_set()
        if kid is None:
            if len(keys) != 1:
                raise AuthenticationError("the token has no key id and the issuer has several keys")
            entry = next(iter(keys.values()))
        else:
            if kid not in keys:
                keys = self._key_set(refresh_for_kid=kid)
            if kid not in keys:
                raise AuthenticationError("the token is signed with an unknown key")
            entry = keys[kid]
        declared = entry.get("alg")
        if declared is not None and declared != alg:
            raise AuthenticationError("the token algorithm does not match its key")
        try:
            return jwt.PyJWK(entry, algorithm=alg)
        except (PyJWKError, InvalidTokenError, ValueError, TypeError) as exc:
            raise AuthenticationError("the token's key cannot verify this algorithm") from exc

    def verify(self, token: str) -> Actor:
        settings = self._settings
        if len(token) > MAX_TOKEN_CHARS:
            raise AuthenticationError("the token is too large")
        try:
            header = jwt.get_unverified_header(token)
        except InvalidTokenError as exc:
            raise AuthenticationError("the token is malformed") from exc
        alg = header.get("alg")
        if (
            not isinstance(alg, str)
            or alg in _FORBIDDEN_ALGORITHMS
            or alg not in settings.algorithms
        ):
            raise AuthenticationError("the token algorithm is not accepted")
        kid = header.get("kid")
        key = self._select_key(kid if isinstance(kid, str) else None, alg)
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                key=key.key,
                algorithms=[alg],
                audience=settings.audience,
                issuer=settings.issuer,
                options={
                    "require": ["exp", "iss", "aud", "sub"],
                    # Times are checked below against the service clock.
                    "verify_exp": False,
                    "verify_nbf": False,
                    "verify_iat": False,
                },
            )
        except InvalidTokenError as exc:
            raise AuthenticationError(f"the token is invalid: {type(exc).__name__}") from exc
        self._check_times(claims)
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject.strip():
            raise AuthenticationError("the token has no subject")
        if subject.startswith(SYSTEM_PREFIX):
            raise AuthenticationError("the token subject uses a reserved prefix")
        roles = roles_from_claims(claims, settings.roles_claim, settings.role_map)
        name = claims.get("name") or claims.get("preferred_username")
        return Actor(
            subject=subject,
            roles=roles,
            display_name=name if isinstance(name, str) and name else None,
        )

    def _check_times(self, claims: Mapping[str, Any]) -> None:
        now = self._clock.now().timestamp()
        leeway = self._settings.leeway_seconds

        def number(name: str) -> float | None:
            value = claims.get(name)
            if value is None:
                return None
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise AuthenticationError(f"the token claim {name} is not a number")
            return float(value)

        exp = number("exp")
        if exp is None or now > exp + leeway:
            raise AuthenticationError("the token has expired")
        nbf = number("nbf")
        if nbf is not None and now + leeway < nbf:
            raise AuthenticationError("the token is not yet valid")
        iat = number("iat")
        if iat is not None and now + leeway < iat:
            raise AuthenticationError("the token was issued in the future")


class Authenticator:
    """The service's view of authentication: a verifier, or the reason there is none."""

    def __init__(
        self,
        settings: OidcSettings | Unavailable,
        *,
        clock: Clock,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._unavailable = settings if isinstance(settings, Unavailable) else None
        self._verifier = (
            None
            if isinstance(settings, Unavailable)
            else OidcVerifier(settings, clock=clock, transport=transport)
        )

    def authenticate(self, authorization: str | None) -> Actor:
        if self._verifier is None:
            reason = self._unavailable.reason if self._unavailable else "not configured"
            raise IntegrationUnavailable("oidc", reason)
        if not authorization:
            raise AuthenticationError("a bearer token is required")
        scheme, _, token = authorization.strip().partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token or " " in token:
            raise AuthenticationError("the Authorization header must be 'Bearer <token>'")
        return self._verifier.verify(token)
