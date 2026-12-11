"""Run diff and re-derivation: determinism, canonical serialisation, and the differences they
report. Engine stages are the test kit's fakes, so these tests exercise the diff machinery and
not the matching algorithms."""

from __future__ import annotations

import random
from dataclasses import replace

import pytest

from ledger.canonical import canonical_json, to_canonical
from ledger.codec import decode
from ledger.config.ruleset import Ruleset
from ledger.domain import EngineInput, RunResult
from ledger.engine import reconcile
from ledger.engine.diff import RederivationReport, RunDiff, diff_results, rederive
from ledger.errors import ValidationDefect
from ledger.money import Money
from testkit.builders import counterparty, engine_input, item, txn
from testkit.fake_stages import FakeValidator, fake_factories


@pytest.fixture
def data() -> EngineInput:
    a = counterparty("Birch Gate Foods")
    b = counterparty("Slate View Studio")
    return engine_input(
        [
            txn("100.00", "ACH CREDIT BIRCH GATE FOODS"),
            txn("250.00", "ACH CREDIT SLATE VIEW STUDIO"),
            txn("999.00", "UNRELATED DEPOSIT"),
        ],
        [item(a, "100.00", doc_number="INV-1"), item(b, "250.00", doc_number="INV-2")],
        [a, b],
    )


def run(data: EngineInput, ruleset: Ruleset) -> RunResult:
    return reconcile(data, ruleset, overrides=fake_factories())  # type: ignore[arg-type]


def roundtrip[T](tp: type[T], value: T) -> T:
    return decode(tp, to_canonical(value))


def test_identical_runs_diff_equal(data: EngineInput, ruleset: Ruleset) -> None:
    a, b = run(data, ruleset), run(data, ruleset)
    diff = diff_results(a, b)
    assert diff.equal
    assert not diff.proposals_added and not diff.proposals_removed and not diff.proposals_changed
    assert diff.proposals_unchanged == len(a.proposals) == 2
    assert diff.exceptions_unchanged == len(a.exceptions)
    assert not diff.header_changes and not diff.stats_changes
    assert roundtrip(RunDiff, diff) == diff


def test_diff_is_deterministic_and_order_independent(data: EngineInput, ruleset: Ruleset) -> None:
    a = run(data, ruleset)
    changed_item = replace(data.items[0], open_amount=Money(9_900, "USD"))
    b = run(replace(data, items=(changed_item, data.items[1])), ruleset)
    first = canonical_json(diff_results(a, b))
    shuffled = list(b.proposals)
    random.Random(3).shuffle(shuffled)
    b_shuffled = replace(
        b, proposals=tuple(reversed(shuffled)), exceptions=tuple(reversed(b.exceptions))
    )
    assert canonical_json(diff_results(a, b_shuffled)) == first
    assert canonical_json(diff_results(a, b)) == first


def test_field_level_change_is_reported(data: EngineInput, ruleset: Ruleset) -> None:
    a = run(data, ruleset)
    target = a.proposals[0]
    alloc = target.allocations[0]
    edited = replace(
        target, allocations=(replace(alloc, amount=Money(alloc.amount.minor + 1, "USD")),)
    )
    b = replace(a, proposals=(edited, *a.proposals[1:]), output_digest="different")
    diff = diff_results(a, b)
    assert not diff.equal
    (change,) = diff.proposals_changed
    assert change.txn_id == target.txn_id
    paths = {c.path: (c.before, c.after) for c in change.changes}
    assert paths["allocations[0].amount.minor"] == (
        str(alloc.amount.minor),
        str(alloc.amount.minor + 1),
    )


def test_added_and_removed_proposals_and_exceptions(data: EngineInput, ruleset: Ruleset) -> None:
    a = run(data, ruleset)
    # Removing the first item turns its payment from a proposal into an unmatched exception.
    b = run(replace(data, items=data.items[1:]), ruleset)
    diff = diff_results(a, b)
    removed_txns = {p.txn_id for p in diff.proposals_removed}
    assert len(removed_txns) == 1
    assert not diff.proposals_added
    assert [e.kind for e in diff.exceptions_added] == ["unmatched_transaction"]
    assert diff.exceptions_added[0].key == "txns:" + next(iter(removed_txns))
    assert not diff.exceptions_removed
    assert any(c.path == "proposals" for c in diff.stats_changes)
    reverse = diff_results(b, a)
    assert {p.txn_id for p in reverse.proposals_added} == removed_txns
    assert [e.kind for e in reverse.exceptions_removed] == ["unmatched_transaction"]


def test_rederive_reproduces_a_stored_run(data: EngineInput, ruleset: Ruleset) -> None:
    stored = run(data, ruleset)
    report = rederive(data, ruleset, stored, overrides=fake_factories())  # type: ignore[arg-type]
    assert report.reproduced and report.input_matches
    assert report.output_digest_actual == stored.output_digest
    assert report.notes == ()
    assert roundtrip(RederivationReport, report) == report
    # Input order is irrelevant to the input digest.
    reordered = replace(data, transactions=tuple(reversed(data.transactions)))
    again = rederive(reordered, ruleset, stored, overrides=fake_factories())  # type: ignore[arg-type]
    assert again.reproduced
    assert canonical_json(again) == canonical_json(report)


def test_rederive_reports_changed_input(data: EngineInput, ruleset: Ruleset) -> None:
    stored = run(data, ruleset)
    changed = replace(data, items=data.items[1:])
    report = rederive(changed, ruleset, stored, overrides=fake_factories())  # type: ignore[arg-type]
    assert not report.reproduced and not report.input_matches
    assert report.diff.proposals_removed
    assert any("input digests differ" in n for n in report.notes)


def test_rederive_reports_different_ruleset(data: EngineInput, ruleset: Ruleset) -> None:
    stored = run(data, ruleset)
    dumped = ruleset.model_dump(mode="python")
    dumped["meta"] = {**dumped["meta"], "version": "1.0.1"}
    other = Ruleset.model_validate(dumped)
    report = rederive(data, other, stored, overrides=fake_factories())  # type: ignore[arg-type]
    assert report.ruleset_id_actual == other.ruleset_id != report.ruleset_id_expected
    assert any("rule set" in n for n in report.notes)
    assert not report.reproduced  # the rule set id is part of every proposal's provenance


def test_rederive_propagates_engine_defects(data: EngineInput, ruleset: Ruleset) -> None:
    stored = run(data, ruleset)
    broken = fake_factories(validator=FakeValidator(fail_all=True))
    with pytest.raises(ValidationDefect):
        rederive(data, ruleset, stored, overrides=broken)  # type: ignore[arg-type]


def test_run_with_duplicate_txn_proposals_is_refused(data: EngineInput, ruleset: Ruleset) -> None:
    a = run(data, ruleset)
    twin = replace(a.proposals[0], proposal_id="prop_twin")
    with pytest.raises(ValueError, match="more than once"):
        diff_results(a, replace(a, proposals=(*a.proposals, twin)))
