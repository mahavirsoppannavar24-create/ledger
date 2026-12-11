"""Plaid webhook verification.

Plaid signs every webhook with a JWT in the ``Plaid-Verification`` header:

1. The JWT header is read *without* verification only to learn ``alg`` and ``kid``. Anything but
   ES256 is rejected before a key is even looked up, so an attacker cannot steer verification to
   ``none`` or to an HMAC algorithm keyed with public material.
2. The public key (a JWK) is fetched by ``kid`` from ``/webhook_verification_key/get`` and cached
   per ``kid``. The endpoint is unauthenticated, so anyone can send headers naming arbitrary kids;
   three measures keep that from turning it into an amplifier against Plaid's key API or a way to
   tie up the service's request threads:

   * unknown kids are negatively cached for a short time (the same forged kid costs one lookup);
   * lookups of uncached kids draw on a process-wide token bucket (a small burst, then one per
     ``lookup_interval``). With the bucket empty the request fails at once with a retryable
     ``ProviderError`` (the endpoint answers 5xx and Plaid redelivers), without blocking and
     without a call to Plaid. A flood of random kids therefore costs a bounded number of lookups;
   * concurrent requests for the *same* uncached kid share one lookup (they wait for it, bounded
     by ``lookup_wait``), and requests for different kids never wait for each other. The lookup
     itself is a single attempt with short timeouts (see the gateway), so no request thread is
     held for a retry schedule.
3. The signature is verified with ES256 only; ``iat`` must be at most five minutes old (and not
   more than five minutes in the future, to tolerate skew without accepting pre-dated tokens).
   A key whose ``expired_at`` is at or before ``iat`` is refused.
4. ``request_body_sha256`` must equal the SHA-256 of the raw body bytes (constant-time compare).

Only after all four checks is the body parsed (with ``Decimal`` numbers).
"""

from __future__ import annotations

import hashlib
import hmac
import math
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import jwt

from ledger.contracts.providers import PlaidWebhook
from ledger.contracts.store import Clock
from ledger.errors import ProviderError, WebhookVerificationError
from ledger.integrations.http import decode_json

ALGORITHM: Final = "ES256"
MAX_AGE: Final = timedelta(minutes=5)
MAX_FUTURE_SKEW: Final = timedelta(minutes=5)
_MAX_KID_LENGTH: Final = 256
PROVIDER: Final = "plaid"
LOOKUP_THROTTLED: Final = "verification_key_lookup_throttled"

# Returns the JWK for a kid, or None when Plaid reports the kid as unknown. Raises
# ProviderError when Plaid cannot be asked (the caller should answer 5xx so Plaid redelivers).
KeyFetcher = Callable[[str], Mapping[str, Any] | None]


@dataclass(frozen=True, slots=True)
class _CachedKey:
    key: jwt.PyJWK
    expired_at: datetime | None
    fetched_at: datetime


def _timestamp(value: object) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return datetime.fromtimestamp(value, UTC)


class _Lookup:
    """One in-flight key lookup that requests for the same kid wait on."""

    __slots__ = ("done",)

    def __init__(self) -> None:
        self.done = threading.Event()


class PlaidWebhookVerifier:
    def __init__(
        self,
        fetch_key: KeyFetcher,
        clock: Clock,
        *,
        key_ttl: timedelta = timedelta(hours=24),
        unknown_kid_ttl: timedelta = timedelta(minutes=1),
        max_keys: int = 32,
        lookup_burst: int = 3,
        lookup_interval: timedelta = timedelta(seconds=10),
        lookup_wait: float = 10.0,
    ) -> None:
        if lookup_burst < 1 or lookup_interval <= timedelta(0) or lookup_wait <= 0:
            raise ValueError("lookup_burst, lookup_interval and lookup_wait must be positive")
        self._fetch_key = fetch_key
        self._clock = clock
        self._key_ttl = key_ttl
        self._unknown_kid_ttl = unknown_kid_ttl
        self._max_keys = max_keys
        self._lookup_burst = lookup_burst
        self._lookup_interval = lookup_interval
        self._lookup_wait = lookup_wait
        self._keys: dict[str, _CachedKey] = {}
        self._unknown: dict[str, datetime] = {}
        self._inflight: dict[str, _Lookup] = {}
        # Token bucket for lookups of uncached kids, refilled from the injected clock.
        self._tokens = float(lookup_burst)
        self._refilled_at: datetime | None = None
        self._lock = threading.Lock()

    # -- key cache ------------------------------------------------------------------------------

    def _cached_locked(self, kid: str, now: datetime) -> _CachedKey | None:
        entry = self._keys.get(kid)
        if entry is not None and now - entry.fetched_at < self._key_ttl:
            return entry
        until = self._unknown.get(kid)
        if until is not None and now < until:
            raise WebhookVerificationError(f"unknown Plaid webhook key id {kid!r}")
        return None

    def _take_token_locked(self, now: datetime) -> bool:
        if self._refilled_at is not None and now > self._refilled_at:
            earned = (now - self._refilled_at) / self._lookup_interval
            self._tokens = min(float(self._lookup_burst), self._tokens + earned)
        if self._refilled_at is None or now > self._refilled_at:
            self._refilled_at = now
        if self._tokens < 1.0:
            return False
        self._tokens -= 1.0
        return True

    def _key(self, kid: str) -> _CachedKey:
        now = self._clock.now()
        with self._lock:
            entry = self._cached_locked(kid, now)
            if entry is not None:
                return entry
            lookup = self._inflight.get(kid)
            owner = lookup is None
            if lookup is None:
                if not self._take_token_locked(now):
                    raise ProviderError(
                        PROVIDER,
                        "too many webhook verification key lookups; the delivery is refused "
                        "for now and Plaid will redeliver it",
                        provider_code=LOOKUP_THROTTLED,
                        retryable=True,
                        retry_after_seconds=max(
                            1, math.ceil(self._lookup_interval.total_seconds())
                        ),
                    )
                lookup = self._inflight[kid] = _Lookup()
        if not owner:
            lookup.done.wait(self._lookup_wait)
            with self._lock:
                entry = self._cached_locked(kid, self._clock.now())
            if entry is not None:
                return entry
            # The shared lookup failed (Plaid unreachable) or is still running: no verdict.
            raise ProviderError(
                PROVIDER,
                f"webhook verification key {kid!r} could not be fetched; Plaid will redeliver",
                retryable=True,
            )
        try:
            return self._fetch(kid, now)
        finally:
            with self._lock:
                self._inflight.pop(kid, None)
            lookup.done.set()

    def _fetch(self, kid: str, now: datetime) -> _CachedKey:
        jwk = self._fetch_key(kid)
        if jwk is None or jwk.get("kid") != kid:
            with self._lock:
                self._unknown[kid] = now + self._unknown_kid_ttl
                if len(self._unknown) > 4 * self._max_keys:
                    for stale in [k for k, t in self._unknown.items() if t <= now]:
                        del self._unknown[stale]
            raise WebhookVerificationError(f"unknown Plaid webhook key id {kid!r}")
        entry = _CachedKey(self._parse_jwk(jwk), _timestamp(jwk.get("expired_at")), now)
        with self._lock:
            self._keys[kid] = entry
            self._unknown.pop(kid, None)
            while len(self._keys) > self._max_keys:
                oldest = min(self._keys, key=lambda k: self._keys[k].fetched_at)
                del self._keys[oldest]
        return entry

    @staticmethod
    def _parse_jwk(jwk: Mapping[str, Any]) -> jwt.PyJWK:
        if jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
            raise WebhookVerificationError("Plaid verification key is not an EC P-256 key")
        if jwk.get("alg") not in (None, ALGORITHM):
            raise WebhookVerificationError("Plaid verification key is not an ES256 key")
        material = {k: jwk[k] for k in ("kty", "crv", "x", "y", "kid") if k in jwk}
        try:
            # The algorithm is fixed by us, never taken from the key or the token.
            return jwt.PyJWK(material, algorithm=ALGORITHM)
        except jwt.PyJWTError as exc:
            raise WebhookVerificationError(
                f"Plaid verification key is unusable ({exc.__class__.__name__})"
            ) from None

    # -- verification ---------------------------------------------------------------------------

    def verify(self, *, body: bytes, verification_header: str | None) -> PlaidWebhook:
        if not verification_header:
            raise WebhookVerificationError("missing Plaid-Verification header")
        token = verification_header.strip()
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise WebhookVerificationError("Plaid-Verification is not a JWT") from None
        if header.get("alg") != ALGORITHM:
            raise WebhookVerificationError(f"rejected JWT algorithm {header.get('alg')!r}")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid or len(kid) > _MAX_KID_LENGTH:
            raise WebhookVerificationError("JWT header has no usable kid")
        cached = self._key(kid)
        try:
            claims = jwt.decode(
                token,
                key=cached.key,
                algorithms=[ALGORITHM],
                options={
                    "verify_signature": True,
                    # Time checks are done below against the injected clock.
                    "verify_exp": False,
                    "verify_iat": False,
                    "verify_nbf": False,
                    "verify_aud": False,
                    "verify_iss": False,
                    "require": ["iat"],
                },
            )
        except jwt.PyJWTError as exc:
            raise WebhookVerificationError(
                f"JWT verification failed ({exc.__class__.__name__})"
            ) from None

        issued = _timestamp(claims.get("iat"))
        if issued is None:
            raise WebhookVerificationError("JWT iat is not an integer timestamp")
        now = self._clock.now()
        if now - issued > MAX_AGE:
            raise WebhookVerificationError("webhook is older than five minutes")
        if issued - now > MAX_FUTURE_SKEW:
            raise WebhookVerificationError("webhook iat is in the future")
        if cached.expired_at is not None and issued >= cached.expired_at:
            raise WebhookVerificationError("webhook was signed with an expired key")

        claimed = claims.get("request_body_sha256")
        if not isinstance(claimed, str):
            raise WebhookVerificationError("JWT has no request_body_sha256 claim")
        actual = hashlib.sha256(body).hexdigest()
        if not hmac.compare_digest(actual.encode("ascii"), claimed.lower().encode("utf-8")):
            raise WebhookVerificationError("body hash does not match request_body_sha256")

        return parse_webhook(body)


def parse_webhook(body: bytes) -> PlaidWebhook:
    try:
        payload = decode_json(body)
    except ValueError:
        raise WebhookVerificationError("webhook body is not JSON") from None
    if not isinstance(payload, dict):
        raise WebhookVerificationError("webhook body is not a JSON object")
    webhook_type = payload.get("webhook_type")
    webhook_code = payload.get("webhook_code")
    if not isinstance(webhook_type, str) or not isinstance(webhook_code, str):
        raise WebhookVerificationError("webhook body lacks webhook_type / webhook_code")
    item_id = payload.get("item_id")
    environment = payload.get("environment")
    return PlaidWebhook(
        webhook_type=webhook_type,
        webhook_code=webhook_code,
        # A few Link-session webhooks carry no item; callers find no connection for "".
        item_id=item_id if isinstance(item_id, str) else "",
        environment=environment if isinstance(environment, str) else None,
        payload=payload,
    )
