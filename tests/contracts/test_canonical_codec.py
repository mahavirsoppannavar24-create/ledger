from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ledger.canonical import canonical_json, chain_hash, content_id, digest, genesis_hash
from ledger.codec import DecodeError, decode, decode_json, encode
from ledger.domain import (
    EngineInput,
    EvidenceSource,
    Explanation,
    PatternKind,
    Proposal,
    Provenance,
    RemittanceEvidence,
    RemittanceLine,
    RunResult,
    RunStats,
)
from ledger.money import Money
from testkit.builders import alias, counterparty, engine_input, item, txn


def test_canonical_json_is_order_independent_and_compact() -> None:
    assert canonical_json({"b": 1, "a": [Decimal("1.50"), None]}) == b'{"a":["1.5",null],"b":1}'
    assert digest({"x": frozenset({"b", "a"})}) == digest({"x": frozenset({"a", "b"})})


def test_canonical_rejects_floats_and_naive_datetimes() -> None:
    with pytest.raises(TypeError):
        canonical_json({"amount": 0.1})
    with pytest.raises(TypeError):
        canonical_json(datetime(2026, 1, 1))  # noqa: DTZ001 - the point of the test


def test_datetimes_are_normalised_to_utc() -> None:
    plus_two = timezone(timedelta(hours=2))
    a = datetime(2026, 1, 1, 14, 0, tzinfo=plus_two)
    b = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    assert canonical_json(a) == canonical_json(b) == b'"2026-01-01T12:00:00.000000Z"'


def test_content_ids_are_stable() -> None:
    assert content_id("prop", "a", 1) == content_id("prop", "a", 1)
    assert content_id("prop", "a", 1) != content_id("prop", "a", 2)
    assert content_id("prop", "a").startswith("prop_")


def test_chain_hash_definition() -> None:
    workspace = UUID("00000000-0000-4000-8000-000000000001")
    genesis = genesis_hash(workspace)
    assert genesis == hashlib.sha256(f"ledger-genesis:{workspace}".encode()).digest()
    assert chain_hash(genesis, b"{}") == hashlib.sha256(genesis + b"{}").digest()


def _sample_input() -> EngineInput:
    acme = counterparty("Acme Corp")
    inv = item(acme, "1250.00", doc_number="INV-1001")
    t = txn("1250.00", "ACH CREDIT ACME CORP INV 1001")
    remit = RemittanceEvidence(
        txn_id=t.txn_id,
        lines=(
            RemittanceLine(
                reference="INV-1001",
                provenance=Provenance(
                    EvidenceSource.LLM_INTERPRETED,
                    "anthropic:claude-opus-5-5",
                    "prompt-v1",
                    span_offset=18,
                    span_length=8,
                    confidence=Decimal("0.9"),
                ),
                amount=Money(125_000, "USD"),
            ),
        ),
    )
    return engine_input(
        [t], [inv], [acme], aliases=(alias(acme, "ACME CORP"),), remittances=(remit,)
    )


def test_engine_input_round_trips_through_canonical_json() -> None:
    original = _sample_input()
    assert decode_json(EngineInput, encode(original)) == original


def test_run_result_round_trips() -> None:
    inp = _sample_input()
    t, i = inp.transactions[0], inp.items[0]
    proposal = Proposal(
        proposal_id="prop_1",
        txn_id=t.txn_id,
        txn_version=t.version,
        txn_amount=t.amount,
        kind=PatternKind.ONE_TO_ONE,
        allocations=(),
        adjustments=(),
        score_millibits=12_000,
        margin_millibits=9_000,
        explanation=Explanation(headline="h", terms=()),
    )
    stats = RunStats(
        transactions_in=1,
        items_in=1,
        transactions_excluded={},
        pairs_possible=1,
        edges=1,
        components=1,
        largest_component_transactions=1,
        largest_component_items=1,
        patterns=1,
        solver_status={"optimal": 1},
        proposals=1,
        exceptions={},
    )
    result = RunResult("0.1.0", "1", "r", digest(inp), "o", (proposal,), (), stats)
    assert decode_json(RunResult, encode(result)) == result
    assert i.item_id  # sample sanity


def test_decoder_rejects_floats_and_unknown_fields() -> None:
    with pytest.raises(DecodeError):
        decode_json(Money, b'{"currency":"USD","minor":1.5}')
    with pytest.raises(DecodeError):
        decode(Explanation, {"headline": "h", "terms": [], "surprise": 1})


@given(st.lists(st.integers(min_value=-(10**12), max_value=10**12), min_size=1, max_size=20))
def test_input_digest_independent_of_collection_order(amounts: list[int]) -> None:
    from ledger.engine import input_digest

    acme = counterparty("Acme Corp")
    txns = [txn(Decimal(a or 1) / 100, f"payment {n}") for n, a in enumerate(amounts)]
    forward = engine_input(txns, [], [acme])
    backward = engine_input(list(reversed(txns)), [], [acme])
    assert input_digest(forward) == input_digest(backward)
