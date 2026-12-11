"""OIDC bearer-token verification against a local identity provider."""

from __future__ import annotations

import base64
import json

import jwt
import pytest
from cryptography.hazmat.primitives import serialization

from ledger.config.settings import Unavailable
from ledger.domain import Role
from ledger.errors import AuthenticationError, IntegrationUnavailable, ProviderError
from ledger.service.auth import Authenticator, OidcVerifier, roles_from_claims
from service.oidc_support import (
    AUDIENCE,
    ISSUER,
    ROLE_MAP,
    FakeIdentityProvider,
    ec_key,
    mint,
    oidc_settings,
    rsa_key,
)
from testkit.clock import FixedClock


@pytest.fixture(scope="module")
def rsa_signing():  # type: ignore[no-untyped-def]
    return rsa_key("rsa-1")


@pytest.fixture(scope="module")
def ec_signing():  # type: ignore[no-untyped-def]
    return ec_key("ec-1")


def _verifier(idp: FakeIdentityProvider, clock: FixedClock, **settings: object) -> OidcVerifier:
    return OidcVerifier(oidc_settings(**settings), clock=clock, transport=idp.transport())


def test_valid_rsa_and_ec_tokens_yield_actors_with_mapped_roles(rsa_signing, ec_signing) -> None:  # type: ignore[no-untyped-def]
    clock = FixedClock()
    idp = FakeIdentityProvider([rsa_signing, ec_signing])
    verifier = _verifier(idp, clock)
    actor = verifier.verify(
        mint(rsa_signing, now=clock.now(), roles=["ledger-approver", "offline_access"], name="Ann")
    )
    assert actor.subject == "user-1"
    assert actor.roles == frozenset({Role.APPROVER})
    assert actor.display_name == "Ann"
    ec_actor = verifier.verify(mint(ec_signing, now=clock.now(), roles=["ledger-admin"]))
    assert ec_actor.roles == frozenset({Role.ADMIN})
    # Discovery and JWKS are fetched once and cached.
    verifier.verify(mint(rsa_signing, now=clock.now()))
    assert idp.jwks_fetches == 1
    assert len(idp.requests) == 2


def test_expiry_is_checked_against_the_service_clock_with_leeway(rsa_signing) -> None:  # type: ignore[no-untyped-def]
    clock = FixedClock()
    verifier = _verifier(FakeIdentityProvider([rsa_signing]), clock)
    token = mint(rsa_signing, now=clock.now(), lifetime=300)
    clock.advance(seconds=300 + 59)
    assert verifier.verify(token).subject == "user-1"
    clock.advance(seconds=2)
    with pytest.raises(AuthenticationError, match="expired"):
        verifier.verify(token)


def test_not_yet_valid_token_is_rejected(rsa_signing) -> None:  # type: ignore[no-untyped-def]
    clock = FixedClock()
    verifier = _verifier(FakeIdentityProvider([rsa_signing]), clock)
    token = mint(rsa_signing, now=clock.now(), nbf=int(clock.now().timestamp()) + 600)
    with pytest.raises(AuthenticationError, match="not yet valid"):
        verifier.verify(token)


@pytest.mark.parametrize(("claim", "value"), [("aud", "other-api"), ("iss", "https://evil.test")])
def test_wrong_audience_or_issuer_is_rejected(rsa_signing, claim: str, value: str) -> None:  # type: ignore[no-untyped-def]
    clock = FixedClock()
    verifier = _verifier(FakeIdentityProvider([rsa_signing]), clock)
    with pytest.raises(AuthenticationError):
        verifier.verify(mint(rsa_signing, now=clock.now(), **{claim: value}))


def test_missing_exp_or_sub_is_rejected(rsa_signing) -> None:  # type: ignore[no-untyped-def]
    clock = FixedClock()
    verifier = _verifier(FakeIdentityProvider([rsa_signing]), clock)
    now = int(clock.now().timestamp())
    for claims in (
        {"iss": ISSUER, "aud": AUDIENCE, "sub": "u"},
        {"iss": ISSUER, "aud": AUDIENCE, "exp": now + 60},
    ):
        token = jwt.encode(claims, rsa_signing.private, algorithm="RS256", headers={"kid": "rsa-1"})
        with pytest.raises(AuthenticationError):
            verifier.verify(token)


def test_alg_none_is_rejected(rsa_signing) -> None:  # type: ignore[no-untyped-def]
    clock = FixedClock()
    idp = FakeIdentityProvider([rsa_signing])
    verifier = _verifier(idp, clock)
    now = int(clock.now().timestamp())
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none", "kid": "rsa-1"}).encode())
    body = base64.urlsafe_b64encode(
        json.dumps({"iss": ISSUER, "aud": AUDIENCE, "sub": "u", "exp": now + 60}).encode()
    )
    token = header.rstrip(b"=").decode() + "." + body.rstrip(b"=").decode() + "."
    with pytest.raises(AuthenticationError, match="algorithm"):
        verifier.verify(token)
    assert idp.requests == []  # rejected before any key is fetched


def test_hs256_signed_with_the_public_key_is_rejected(rsa_signing) -> None:  # type: ignore[no-untyped-def]
    clock = FixedClock()
    verifier = _verifier(FakeIdentityProvider([rsa_signing]), clock)
    public_pem = rsa_signing.private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    now = int(clock.now().timestamp())
    # PyJWT refuses to sign HS256 with a PEM key, so the classic confusion token is forged.
    token = _forge_hs256(public_pem, now)
    with pytest.raises(AuthenticationError, match="algorithm"):
        verifier.verify(token)


def _forge_hs256(secret: bytes, now: int) -> str:
    import hashlib
    import hmac

    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    header = b64(json.dumps({"alg": "HS256", "typ": "JWT", "kid": "rsa-1"}).encode())
    body = b64(json.dumps({"iss": ISSUER, "aud": AUDIENCE, "sub": "u", "exp": now + 60}).encode())
    signature = hmac.new(secret, f"{header}.{body}".encode(), hashlib.sha256).digest()
    return f"{header}.{body}.{b64(signature)}"


def test_algorithm_outside_the_allow_list_is_rejected(ec_signing) -> None:  # type: ignore[no-untyped-def]
    clock = FixedClock()
    verifier = _verifier(FakeIdentityProvider([ec_signing]), clock, algorithms=("RS256",))
    with pytest.raises(AuthenticationError, match="algorithm"):
        verifier.verify(mint(ec_signing, now=clock.now()))


def test_bad_signature_is_rejected(rsa_signing) -> None:  # type: ignore[no-untyped-def]
    clock = FixedClock()
    impostor = rsa_key("rsa-1")  # same kid, different key
    verifier = _verifier(FakeIdentityProvider([rsa_signing]), clock)
    with pytest.raises(AuthenticationError):
        verifier.verify(mint(impostor, now=clock.now()))


def test_unknown_kid_triggers_one_rate_limited_refresh(rsa_signing) -> None:  # type: ignore[no-untyped-def]
    clock = FixedClock()
    idp = FakeIdentityProvider([rsa_signing])
    ticks = [1000.0]
    verifier = OidcVerifier(
        oidc_settings(), clock=clock, transport=idp.transport(), monotonic=lambda: ticks[0]
    )
    verifier.verify(mint(rsa_signing, now=clock.now()))
    assert idp.jwks_fetches == 1

    rotated = rsa_key("rsa-2")
    idp.keys.append(rotated)
    ticks[0] += 1
    assert verifier.verify(mint(rotated, now=clock.now())).subject == "user-1"
    assert idp.jwks_fetches == 2

    stranger = rsa_key("rsa-unknown")
    ticks[0] += 1  # within 30 s of the last forced refresh: no refetch at all
    with pytest.raises(AuthenticationError, match="unknown key"):
        verifier.verify(mint(stranger, now=clock.now()))
    assert idp.jwks_fetches == 2
    ticks[0] += 31
    with pytest.raises(AuthenticationError, match="unknown key"):
        verifier.verify(mint(stranger, now=clock.now()))
    ticks[0] += 1
    with pytest.raises(AuthenticationError, match="unknown key"):
        verifier.verify(mint(stranger, now=clock.now()))
    assert idp.jwks_fetches == 3  # the second unknown kid within 30 s does not refetch

    ticks[0] += 31
    with pytest.raises(AuthenticationError):
        verifier.verify(mint(stranger, now=clock.now()))
    assert idp.jwks_fetches == 4


def test_reserved_system_subject_is_rejected(rsa_signing) -> None:  # type: ignore[no-untyped-def]
    clock = FixedClock()
    verifier = _verifier(FakeIdentityProvider([rsa_signing]), clock)
    with pytest.raises(AuthenticationError, match="reserved"):
        verifier.verify(mint(rsa_signing, now=clock.now(), subject="system:worker"))


def test_discovery_problems_are_provider_errors(rsa_signing) -> None:  # type: ignore[no-untyped-def]
    clock = FixedClock()
    wrong_issuer = FakeIdentityProvider([rsa_signing], issuer="https://other.test")
    with pytest.raises(ProviderError):
        _verifier(wrong_issuer, clock).verify(mint(rsa_signing, now=clock.now()))
    down = FakeIdentityProvider([rsa_signing], fail_with=503)
    with pytest.raises(ProviderError) as err:
        _verifier(down, clock).verify(mint(rsa_signing, now=clock.now()))
    assert err.value.retryable


def test_roles_from_dotted_claim_list_or_string() -> None:
    claims = {"realm_access": {"roles": ["ledger-poster", "ledger-viewer", "other"]}}
    assert roles_from_claims(claims, "realm_access.roles", ROLE_MAP) == {Role.POSTER, Role.VIEWER}
    assert roles_from_claims({"scope": "ledger-admin x"}, "scope", ROLE_MAP) == {Role.ADMIN}
    assert roles_from_claims({}, "realm_access.roles", ROLE_MAP) == frozenset()
    assert roles_from_claims({"realm_access": 3}, "realm_access.roles", ROLE_MAP) == frozenset()


def test_authenticator_header_handling_and_unavailable_oidc(rsa_signing) -> None:  # type: ignore[no-untyped-def]
    clock = FixedClock()
    unavailable = Authenticator(Unavailable("LEDGER_OIDC_ISSUER is not set"), clock=clock)
    with pytest.raises(IntegrationUnavailable) as err:
        unavailable.authenticate("Bearer anything")
    assert "LEDGER_OIDC_ISSUER" in err.value.reason

    auth = Authenticator(
        oidc_settings(), clock=clock, transport=FakeIdentityProvider([rsa_signing]).transport()
    )
    for header in (None, "", "Basic dXNlcjpwYXNz", "Bearer", "Bearer a b"):
        with pytest.raises(AuthenticationError):
            auth.authenticate(header)
    token = mint(rsa_signing, now=clock.now())
    assert auth.authenticate(f"bearer {token}").subject == "user-1"
