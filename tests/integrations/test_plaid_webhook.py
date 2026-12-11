"""Plaid webhook verification with locally generated P-256 keys."""

from __future__ import annotations

import hashlib
import threading
from datetime import timedelta

import httpx
import jwt
import pytest

from integrations.fakes import (
    FakePlaidApi,
    FakePlaidSigningKey,
    plaid_error,
    plaid_settings,
    read_testdata_bytes,
)
from ledger.errors import ProviderError, WebhookVerificationError
from ledger.integrations.plaid import PlaidHttpGateway
from ledger.integrations.plaid.webhook import LOOKUP_THROTTLED, PlaidWebhookVerifier
from testkit.clock import FixedClock

BODY = read_testdata_bytes("plaid/webhook_sync_updates_available.json")
KEY_PATH = "/webhook_verification_key/get"


def setup(
    key: FakePlaidSigningKey, *, clock: FixedClock | None = None
) -> tuple[PlaidHttpGateway, FakePlaidApi, FixedClock]:
    clock = clock or FixedClock()
    api = FakePlaidApi().on(KEY_PATH, key.key_response())
    gateway = PlaidHttpGateway(
        plaid_settings(), clock=clock, transport=api.transport(), sleep=lambda _: None
    )
    return gateway, api, clock


def test_valid_webhook_is_verified_and_parsed() -> None:
    key = FakePlaidSigningKey.generate("kid-1")
    gateway, api, clock = setup(key)
    header = key.sign(BODY, iat=clock.now() - timedelta(seconds=30))

    hook = gateway.verify_webhook(body=BODY, verification_header=header)

    assert api.bodies(KEY_PATH) == [{"key_id": "kid-1"}]
    assert (hook.webhook_type, hook.webhook_code) == ("TRANSACTIONS", "SYNC_UPDATES_AVAILABLE")
    assert hook.item_id == "M5eVJqLnv3tbzdngLDp9FL5OlDNxlNhlE55op"
    assert hook.environment == "production"
    assert hook.payload["historical_update_complete"] is False


def test_key_is_cached_by_kid() -> None:
    key = FakePlaidSigningKey.generate("kid-1")
    gateway, api, clock = setup(key)
    for offset in (1, 2, 3):
        gateway.verify_webhook(
            body=BODY,
            verification_header=key.sign(BODY, iat=clock.now() - timedelta(seconds=offset)),
        )
    assert len(api.bodies(KEY_PATH)) == 1


def test_key_rollover_fetches_the_new_kid() -> None:
    old, new = FakePlaidSigningKey.generate("kid-old"), FakePlaidSigningKey.generate("kid-new")
    clock = FixedClock()
    api = FakePlaidApi().on(KEY_PATH, old.key_response(), new.key_response())
    gateway = PlaidHttpGateway(plaid_settings(), clock=clock, transport=api.transport())
    gateway.verify_webhook(body=BODY, verification_header=old.sign(BODY, iat=clock.now()))
    gateway.verify_webhook(body=BODY, verification_header=new.sign(BODY, iat=clock.now()))
    gateway.verify_webhook(body=BODY, verification_header=old.sign(BODY, iat=clock.now()))
    assert [b["key_id"] for b in api.bodies(KEY_PATH)] == ["kid-old", "kid-new"]


@pytest.mark.parametrize("alg", ["HS256", "none", "RS256", "ES384"])
def test_any_algorithm_but_es256_is_rejected_before_key_lookup(alg: str) -> None:
    key = FakePlaidSigningKey.generate("kid-1")
    gateway, api, clock = setup(key)
    claims = {
        "iat": int(clock.now().timestamp()),
        "request_body_sha256": hashlib.sha256(BODY).hexdigest(),
    }
    if alg == "HS256":
        # Classic confusion attack: HMAC keyed with public material.
        token = jwt.encode(claims, "x" * 32, algorithm="HS256", headers={"kid": "kid-1"})
    else:
        header = jwt.utils.base64url_encode(
            f'{{"alg":"{alg}","kid":"kid-1","typ":"JWT"}}'.encode()
        ).decode()
        payload = jwt.utils.base64url_encode(
            f'{{"iat":{claims["iat"]},"request_body_sha256":"{claims["request_body_sha256"]}"}}'.encode()
        ).decode()
        token = f"{header}.{payload}.c2lnbmF0dXJl"
    with pytest.raises(WebhookVerificationError, match="algorithm"):
        gateway.verify_webhook(body=BODY, verification_header=token)
    assert api.bodies(KEY_PATH) == []


def test_stale_iat_is_rejected() -> None:
    key = FakePlaidSigningKey.generate("kid-1")
    gateway, _, clock = setup(key)
    ok = key.sign(BODY, iat=clock.now() - timedelta(minutes=4, seconds=59))
    gateway.verify_webhook(body=BODY, verification_header=ok)
    old = key.sign(BODY, iat=clock.now() - timedelta(minutes=5, seconds=1))
    with pytest.raises(WebhookVerificationError, match="older than five minutes"):
        gateway.verify_webhook(body=BODY, verification_header=old)


def test_replay_of_a_once_valid_webhook_is_rejected_later() -> None:
    key = FakePlaidSigningKey.generate("kid-1")
    gateway, _, clock = setup(key)
    header = key.sign(BODY, iat=clock.now())
    gateway.verify_webhook(body=BODY, verification_header=header)
    clock.advance(minutes=6)
    with pytest.raises(WebhookVerificationError, match="older"):
        gateway.verify_webhook(body=BODY, verification_header=header)


def test_iat_far_in_the_future_is_rejected() -> None:
    key = FakePlaidSigningKey.generate("kid-1")
    gateway, _, clock = setup(key)
    with pytest.raises(WebhookVerificationError, match="future"):
        gateway.verify_webhook(
            body=BODY, verification_header=key.sign(BODY, iat=clock.now() + timedelta(minutes=6))
        )


def test_body_hash_mismatch_is_rejected() -> None:
    key = FakePlaidSigningKey.generate("kid-1")
    gateway, _, clock = setup(key)
    header = key.sign(BODY, iat=clock.now())
    # Semantically identical JSON with different whitespace must still fail: the hash is over bytes.
    reformatted = BODY.replace(b"\n  ", b"\n    ")
    assert reformatted != BODY
    with pytest.raises(WebhookVerificationError, match="body hash"):
        gateway.verify_webhook(body=reformatted, verification_header=header)


def test_signature_from_another_key_with_the_same_kid_is_rejected() -> None:
    real = FakePlaidSigningKey.generate("kid-1")
    forger = FakePlaidSigningKey.generate("kid-1")
    gateway, _, clock = setup(real)
    with pytest.raises(WebhookVerificationError, match="JWT verification failed"):
        gateway.verify_webhook(body=BODY, verification_header=forger.sign(BODY, iat=clock.now()))


def test_unknown_kid_is_rejected_and_negatively_cached() -> None:
    key = FakePlaidSigningKey.generate("kid-unknown")
    clock = FixedClock()
    api = FakePlaidApi().on(
        KEY_PATH, plaid_error("INVALID_WEBHOOK_VERIFICATION_KEY_ID", "INVALID_INPUT")
    )
    gateway = PlaidHttpGateway(plaid_settings(), clock=clock, transport=api.transport())
    header = key.sign(BODY, iat=clock.now())
    for _ in range(3):
        with pytest.raises(WebhookVerificationError, match="unknown"):
            gateway.verify_webhook(body=BODY, verification_header=header)
    assert len(api.bodies(KEY_PATH)) == 1
    clock.advance(minutes=2)
    with pytest.raises(WebhookVerificationError, match="unknown"):
        gateway.verify_webhook(body=BODY, verification_header=key.sign(BODY, iat=clock.now()))
    assert len(api.bodies(KEY_PATH)) == 2


def test_key_endpoint_returning_a_different_kid_is_treated_as_unknown() -> None:
    signer = FakePlaidSigningKey.generate("kid-a")
    other = FakePlaidSigningKey.generate("kid-b")
    gateway, _, clock = setup(other)
    with pytest.raises(WebhookVerificationError, match="unknown"):
        gateway.verify_webhook(body=BODY, verification_header=signer.sign(BODY, iat=clock.now()))


def test_key_expired_before_the_token_was_issued_is_refused() -> None:
    clock = FixedClock()
    expired_at = int((clock.now() - timedelta(minutes=1)).timestamp())
    key = FakePlaidSigningKey.generate("kid-1", expired_at=expired_at)
    gateway, _, _ = setup(key, clock=clock)
    with pytest.raises(WebhookVerificationError, match="expired key"):
        gateway.verify_webhook(body=BODY, verification_header=key.sign(BODY, iat=clock.now()))


def test_provider_outage_during_key_fetch_is_not_a_verification_verdict() -> None:
    key = FakePlaidSigningKey.generate("kid-1")
    clock = FixedClock()
    api = FakePlaidApi().on(KEY_PATH, httpx.ConnectError("refused"))
    gateway = PlaidHttpGateway(
        plaid_settings(), clock=clock, transport=api.transport(), sleep=lambda _: None
    )
    with pytest.raises(ProviderError) as info:
        gateway.verify_webhook(body=BODY, verification_header=key.sign(BODY, iat=clock.now()))
    assert info.value.retryable


@pytest.mark.parametrize("header", [None, "", "not-a-jwt", "a.b"])
def test_missing_or_malformed_header(header: str | None) -> None:
    gateway, _, _ = setup(FakePlaidSigningKey.generate("kid-1"))
    with pytest.raises(WebhookVerificationError):
        gateway.verify_webhook(body=BODY, verification_header=header)


def test_concurrent_first_use_of_a_kid_fetches_the_key_once() -> None:
    key = FakePlaidSigningKey.generate("kid-1")
    gateway, api, clock = setup(key)
    headers = [key.sign(BODY, iat=clock.now() - timedelta(seconds=i)) for i in range(16)]
    barrier = threading.Barrier(8)
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        barrier.wait()
        for header in headers[index::8]:
            try:
                gateway.verify_webhook(body=BODY, verification_header=header)
            except BaseException as exc:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(api.bodies(KEY_PATH)) == 1


def test_rejected_api_keys_during_key_fetch_surface_as_provider_error() -> None:
    key = FakePlaidSigningKey.generate("kid-1")
    clock = FixedClock()
    api = FakePlaidApi().on(KEY_PATH, plaid_error("INVALID_API_KEYS", "INVALID_INPUT"))
    gateway = PlaidHttpGateway(plaid_settings(), clock=clock, transport=api.transport())
    with pytest.raises(ProviderError) as info:
        gateway.verify_webhook(body=BODY, verification_header=key.sign(BODY, iat=clock.now()))
    assert info.value.provider_code == "INVALID_API_KEYS"
    assert not isinstance(info.value, WebhookVerificationError)


# -- unknown-kid lookups are budgeted (the endpoint is unauthenticated) ----------------------


def forged_header(kid: str, clock: FixedClock) -> str:
    """A syntactically valid ES256 header naming ``kid``, signed with a key Plaid never issued."""
    return FakePlaidSigningKey.generate(kid).sign(BODY, iat=clock.now())


def test_a_flood_of_random_kids_costs_a_bounded_number_of_key_lookups() -> None:
    clock = FixedClock()
    lookups: list[str] = []

    def fetch(kid: str) -> None:
        lookups.append(kid)  # Plaid does not know the kid: None

    verifier = PlaidWebhookVerifier(fetch, clock)
    throttled = 0
    for i in range(200):
        try:
            verifier.verify(body=BODY, verification_header=forged_header(f"forged-{i}", clock))
        except WebhookVerificationError:
            pass
        except ProviderError as exc:
            assert exc.retryable and exc.provider_code == LOOKUP_THROTTLED
            throttled += 1
    assert len(lookups) == 3  # the burst
    assert throttled == 197

    # The budget refills over time (one lookup per 10 s), so a webhook signed with a newly
    # rotated key is verified once Plaid redelivers it.
    clock.advance(seconds=10)
    rotated = FakePlaidSigningKey.generate("kid-rotated")
    verifier = PlaidWebhookVerifier(
        lambda kid: rotated.jwk() if kid == "kid-rotated" else fetch(kid), clock
    )
    for i in range(3):
        with pytest.raises(WebhookVerificationError):
            verifier.verify(body=BODY, verification_header=forged_header(f"more-{i}", clock))
    with pytest.raises(ProviderError):
        verifier.verify(body=BODY, verification_header=rotated.sign(BODY, iat=clock.now()))
    clock.advance(seconds=10)
    hook = verifier.verify(body=BODY, verification_header=rotated.sign(BODY, iat=clock.now()))
    assert hook.webhook_code == "SYNC_UPDATES_AVAILABLE"


def test_requests_for_other_kids_never_wait_behind_a_slow_lookup() -> None:
    """Previously every uncached kid queued on one process-wide lock behind the lookup in
    progress, tying up the service's request threads."""
    clock = FixedClock()
    release = threading.Event()
    started = threading.Event()

    def slow_fetch(kid: str) -> None:
        started.set()
        release.wait(10)

    verifier = PlaidWebhookVerifier(slow_fetch, clock, lookup_burst=1)
    first_outcome: list[BaseException] = []

    def slow_one() -> None:
        try:
            verifier.verify(body=BODY, verification_header=forged_header("slow", clock))
        except BaseException as exc:
            first_outcome.append(exc)

    first = threading.Thread(target=slow_one)
    first.start()
    assert started.wait(5)
    outcomes: list[str] = []

    def other(i: int) -> None:
        try:
            verifier.verify(body=BODY, verification_header=forged_header(f"other-{i}", clock))
        except ProviderError as exc:
            outcomes.append(exc.provider_code or "")

    threads = [threading.Thread(target=other, args=(i,)) for i in range(40)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    # All 40 answered while the slow lookup is still running.
    assert not any(thread.is_alive() for thread in threads)
    assert outcomes == [LOOKUP_THROTTLED] * 40
    release.set()
    first.join(5)
    assert not first.is_alive()
    assert [type(e) for e in first_outcome] == [WebhookVerificationError]


def test_concurrent_requests_for_the_same_new_kid_share_one_lookup() -> None:
    clock = FixedClock()
    key = FakePlaidSigningKey.generate("kid-new")
    release = threading.Event()
    calls: list[str] = []

    def fetch(kid: str) -> dict[str, object]:
        calls.append(kid)
        release.wait(10)
        return key.jwk()

    verifier = PlaidWebhookVerifier(fetch, clock, lookup_burst=1)
    errors: list[BaseException] = []

    def deliver() -> None:
        try:
            verifier.verify(body=BODY, verification_header=key.sign(BODY, iat=clock.now()))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=deliver) for _ in range(10)]
    for thread in threads:
        thread.start()
    release.set()
    for thread in threads:
        thread.join(5)
    assert errors == []
    assert calls == ["kid-new"]


def test_waiters_get_a_retryable_error_when_the_shared_lookup_fails() -> None:
    clock = FixedClock()
    key = FakePlaidSigningKey.generate("kid-new")
    release = threading.Event()

    def failing_fetch(kid: str) -> None:
        release.wait(10)
        raise ProviderError("plaid", "unreachable", retryable=True)

    verifier = PlaidWebhookVerifier(failing_fetch, clock)
    errors: list[BaseException] = []

    def deliver() -> None:
        try:
            verifier.verify(body=BODY, verification_header=key.sign(BODY, iat=clock.now()))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=deliver) for _ in range(5)]
    for thread in threads:
        thread.start()
    release.set()
    for thread in threads:
        thread.join(5)
    assert len(errors) == 5
    assert all(isinstance(e, ProviderError) and e.retryable for e in errors)
    assert not any(isinstance(e, WebhookVerificationError) for e in errors)


def test_key_lookup_is_a_single_attempt_with_no_backoff() -> None:
    key = FakePlaidSigningKey.generate("kid-1")
    clock = FixedClock()
    sleeps: list[float] = []
    api = FakePlaidApi().on(KEY_PATH, httpx.Response(503))
    gateway = PlaidHttpGateway(
        plaid_settings(), clock=clock, transport=api.transport(), sleep=sleeps.append
    )
    with pytest.raises(ProviderError) as info:
        gateway.verify_webhook(body=BODY, verification_header=key.sign(BODY, iat=clock.now()))
    assert info.value.retryable
    assert len(api.bodies(KEY_PATH)) == 1
    assert sleeps == []
