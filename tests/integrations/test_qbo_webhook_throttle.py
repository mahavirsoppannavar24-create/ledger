"""QuickBooks Online webhook HMAC verification (both payload formats) and request pacing."""

from __future__ import annotations

import base64
import hashlib
import hmac
import threading
from datetime import UTC, datetime

import pytest
from hypothesis import given
from hypothesis import strategies as st

from integrations.fakes import (
    QBO_VERIFIER,
    FakeMonotonic,
    FakeQboApi,
    qbo_settings,
    read_testdata_bytes,
)
from ledger.errors import IntegrationUnavailable, WebhookVerificationError
from ledger.integrations.qbo import QboHttpGateway
from ledger.integrations.qbo.throttle import QBO_WINDOWS, SlidingWindowLimiter
from testkit.clock import FixedClock

REALM = "9130350000000001"


def sign(body: bytes, key: str = QBO_VERIFIER) -> str:
    return base64.b64encode(hmac.new(key.encode(), body, hashlib.sha256).digest()).decode()


def gateway(**settings: object) -> QboHttpGateway:
    return QboHttpGateway(
        qbo_settings(**settings), clock=FixedClock(), transport=FakeQboApi().transport()
    )


def test_legacy_payload() -> None:
    body = read_testdata_bytes("qbo/webhook_legacy.json")
    events = gateway().verify_webhook(body=body, signature_header=sign(body))
    assert [(e.realm_id, e.entity, e.entity_id, e.operation) for e in events] == [
        (REALM, "Invoice", "130", "Update"),
        (REALM, "Customer", "58", "Create"),
    ]
    assert events[0].occurred_at == datetime(2026, 3, 1, 9, 0, tzinfo=UTC)


def test_cloudevents_payload_is_normalised_to_api_names() -> None:
    body = read_testdata_bytes("qbo/webhook_cloudevents.json")
    events = gateway().verify_webhook(body=body, signature_header=sign(body))
    assert [(e.realm_id, e.entity, e.entity_id, e.operation) for e in events] == [
        (REALM, "Invoice", "130", "Update"),
        (REALM, "BillPayment", "236", "Delete"),
    ]
    assert events[0].occurred_at == datetime(2026, 3, 1, 9, 0, 0, 179851, tzinfo=UTC)


@pytest.mark.parametrize("name", ["qbo/webhook_legacy.json", "qbo/webhook_cloudevents.json"])
def test_invalid_signatures_are_rejected(name: str) -> None:
    body = read_testdata_bytes(name)
    gw = gateway()
    with pytest.raises(WebhookVerificationError, match="does not match"):
        gw.verify_webhook(body=body, signature_header=sign(body, key="another-verifier"))
    with pytest.raises(WebhookVerificationError, match="does not match"):
        gw.verify_webhook(body=body + b" ", signature_header=sign(body))
    with pytest.raises(WebhookVerificationError, match="missing"):
        gw.verify_webhook(body=body, signature_header=None)
    with pytest.raises(WebhookVerificationError, match="base64"):
        gw.verify_webhook(body=body, signature_header="not base64!")


def test_signed_but_unrecognised_payload_is_rejected() -> None:
    body = b'{"something": "else"}'
    with pytest.raises(WebhookVerificationError, match="unrecognised"):
        gateway().verify_webhook(body=body, signature_header=sign(body))


def test_missing_verifier_token_is_unavailable_not_accepted() -> None:
    body = read_testdata_bytes("qbo/webhook_legacy.json")
    with pytest.raises(IntegrationUnavailable, match="VERIFIER_TOKEN"):
        gateway(webhook_verifier_token=None).verify_webhook(body=body, signature_header=sign(body))


# -- pacing --------------------------------------------------------------------------------------


def test_limiter_paces_ten_per_second_per_realm() -> None:
    clock = FakeMonotonic()
    limiter = SlidingWindowLimiter(monotonic=clock, sleep=clock.sleep)
    delays = [limiter.reserve("realm-a") for _ in range(25)]
    assert delays[:10] == [0.0] * 10
    assert delays[10:20] == [1.0] * 10
    assert delays[20:] == [2.0] * 5
    # Another realm has its own budget.
    assert limiter.reserve("realm-b") == 0.0


def test_limiter_minute_window() -> None:
    clock = FakeMonotonic()
    limiter = SlidingWindowLimiter(QBO_WINDOWS, monotonic=clock, sleep=clock.sleep)
    slots = [limiter.reserve("r") for _ in range(501)]
    assert max(slots[:500]) == 49.0  # 500 requests at 10/s fill 50 seconds
    assert slots[500] == 60.0  # the 501st waits for the minute window


@given(
    st.lists(st.floats(min_value=0, max_value=0.5, allow_nan=False), min_size=1, max_size=120),
    st.lists(
        st.tuples(st.integers(min_value=1, max_value=6), st.sampled_from([0.5, 1.0, 3.0])),
        min_size=1,
        max_size=3,
    ),
)
def test_limiter_never_exceeds_any_window(
    gaps: list[float], windows: list[tuple[int, float]]
) -> None:
    clock = FakeMonotonic()
    limiter = SlidingWindowLimiter(windows, monotonic=clock, sleep=clock.sleep)
    slots: list[float] = []
    for gap in gaps:
        clock.now += gap
        slots.append(clock.now + limiter.reserve("r"))
    assert slots == sorted(slots)
    for count, width in windows:
        for i, start in enumerate(slots):
            inside = [s for s in slots[i:] if s < start + width - 1e-9]
            assert len(inside) <= count


def test_limiter_is_safe_under_concurrent_reservations() -> None:
    clock = FakeMonotonic()
    limiter = SlidingWindowLimiter(((10, 1.0),), monotonic=clock, sleep=clock.sleep)
    delays: list[float] = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        for _ in range(25):
            delay = limiter.reserve("r")
            with lock:
                delays.append(delay)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(delays) == [float(i // 10) for i in range(200)]


def test_limiter_acquire_sleeps_only_when_needed() -> None:
    clock = FakeMonotonic()
    limiter = SlidingWindowLimiter(((2, 1.0),), monotonic=clock, sleep=clock.sleep)
    for _ in range(3):
        limiter.acquire("r")
    assert clock.sleeps == [1.0]
