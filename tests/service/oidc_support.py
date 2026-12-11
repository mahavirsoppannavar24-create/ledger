"""A local OpenID provider for tests: generated keys, a discovery document and a JWKS served
through ``httpx.MockTransport``. Nothing leaves the process."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from ledger.config.settings import OidcSettings
from ledger.domain import Role

ISSUER = "https://id.test/realms/finance"
AUDIENCE = "ledger"
JWKS_URI = "https://id.test/realms/finance/protocol/openid-connect/certs"

ROLE_MAP = {
    "ledger-viewer": Role.VIEWER,
    "ledger-preparer": Role.PREPARER,
    "ledger-approver": Role.APPROVER,
    "ledger-poster": Role.POSTER,
    "ledger-admin": Role.ADMIN,
}


def oidc_settings(**overrides: Any) -> OidcSettings:
    values: dict[str, Any] = {
        "issuer": ISSUER,
        "audience": AUDIENCE,
        "roles_claim": "realm_access.roles",
        "role_map": ROLE_MAP,
        "algorithms": ("RS256", "ES256"),
        "leeway_seconds": 60,
        "jwks_cache_seconds": 3600,
    }
    values.update(overrides)
    return OidcSettings(**values)


@dataclass
class SigningKey:
    kid: str
    alg: str
    private: Any

    def jwk(self) -> dict[str, Any]:
        public = self.private.public_key()
        algo = RSAAlgorithm if self.alg.startswith(("RS", "PS")) else ECAlgorithm
        data: dict[str, Any] = json.loads(algo.to_jwk(public))
        data.update({"kid": self.kid, "use": "sig", "alg": self.alg})
        return data


def rsa_key(kid: str = "rsa-1") -> SigningKey:
    return SigningKey(kid, "RS256", rsa.generate_private_key(public_exponent=65537, key_size=2048))


def ec_key(kid: str = "ec-1") -> SigningKey:
    return SigningKey(kid, "ES256", ec.generate_private_key(ec.SECP256R1()))


@dataclass
class FakeIdentityProvider:
    """Serves discovery and the current key set; counts requests."""

    keys: list[SigningKey] = field(default_factory=list)
    issuer: str = ISSUER
    requests: list[str] = field(default_factory=list)
    fail_with: int | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        if self.fail_with is not None:
            return httpx.Response(self.fail_with)
        if url == ISSUER + "/.well-known/openid-configuration":
            return httpx.Response(200, json={"issuer": self.issuer, "jwks_uri": JWKS_URI})
        if url == JWKS_URI:
            return httpx.Response(200, json={"keys": [k.jwk() for k in self.keys]})
        return httpx.Response(404)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    @property
    def jwks_fetches(self) -> int:
        return sum(1 for u in self.requests if u == JWKS_URI)


def mint(
    key: SigningKey,
    *,
    now: datetime,
    subject: str = "user-1",
    roles: list[str] | str | None = None,
    lifetime: int = 300,
    headers: dict[str, Any] | None = None,
    **claims: Any,
) -> str:
    issued = int(now.timestamp())
    payload: dict[str, Any] = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": subject,
        "iat": issued,
        "nbf": issued,
        "exp": issued + lifetime,
        "realm_access": {"roles": roles if roles is not None else ["ledger-viewer"]},
    }
    payload.update(claims)
    return jwt.encode(
        payload, key.private, algorithm=key.alg, headers={"kid": key.kid, **(headers or {})}
    )
