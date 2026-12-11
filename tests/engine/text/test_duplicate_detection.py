"""Duplicate detection for items and bank transactions."""

from __future__ import annotations

import random
from collections.abc import Sequence
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from engine.text.text_kit import normalizer, resolver, run_stages
from ledger.config.ruleset import DuplicateRules, Ruleset
from ledger.contracts.engine import DuplicateFinding, EntityResolution
from ledger.domain import BankTransaction, Counterparty, CounterpartyRole, Direction, OpenItem
from ledger.engine.duplicates import RuleDuplicateDetector, doc_numbers_agree
from ledger.errors import DefectError
from testkit.builders import counterparty, example_ruleset, item, txn

_RS = example_ruleset()


def _detector(**rules: object) -> RuleDuplicateDetector:
    return RuleDuplicateDetector(DuplicateRules(**rules), _RS.currency_registry)


def _detect(
    detector: RuleDuplicateDetector,
    *,
    items: Sequence[OpenItem] = (),
    txns: Sequence[BankTransaction] = (),
    counterparties: Sequence[Counterparty] = (),
) -> tuple[DuplicateFinding, ...]:
    norm = normalizer(_RS)
    n_items = norm.normalize_items(items, {c.counterparty_id: c for c in counterparties}, ())
    n_txns = norm.normalize_transactions(txns, [])
    resolution = resolver(_RS).resolve(n_txns, n_items, counterparties, ())
    return detector.detect(n_txns, n_items, resolution)


# -- document numbers --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        (None, None, True),
        ("INV1001", None, False),
        ("INV1001", "INV1001", True),
        ("INV1001", "INV1002", False),  # sequential numbers: different documents
        ("1001", "10001", False),  # digits differ as numbers
        ("INV1001", "1001", True),  # series prefix dropped
        ("A1001", "B1001", True),  # one letter apart (edit distance 1)
        ("AB1001", "CD1001", False),  # two letters apart
        ("INV1001", "IN1001", True),
        ("ALPHA", "ALPHB", True),  # no digits at all: plain edit distance
    ],
)
def test_doc_number_agreement(a: str | None, b: str | None, same: bool) -> None:
    assert (doc_numbers_agree(a, b, 1) is not None) is same
    assert (doc_numbers_agree(b, a, 1) is not None) is same


# -- items -------------------------------------------------------------------------------------


def test_same_bill_entered_twice_is_quarantined(ruleset: Ruleset) -> None:
    vendor = counterparty("Northwind Traders", role=CounterpartyRole.VENDOR)
    first = item(vendor, "812.40", doc_number="B-0771", issued=-20, external_id="qbo-1")
    second = item(vendor, "812.40", doc_number="B771", issued=-17, external_id="qbo-2")
    run = run_stages(ruleset, items=[second, first], counterparties=[vendor])
    (finding,) = run.findings
    assert finding.kind == "item"
    assert finding.keep_id == first.item_id
    assert finding.duplicate_ids == (second.item_id,)
    assert finding.quarantine is True
    (reason,) = finding.reasons
    assert "812.40 USD" in reason and "3 days apart" in reason and "equal (B771)" in reason


def test_name_variants_of_one_vendor_are_one_entity(ruleset: Ruleset) -> None:
    a = counterparty("Home Depot Inc", role=CounterpartyRole.VENDOR)
    b = counterparty("The Home Depot", role=CounterpartyRole.VENDOR)
    first = item(a, "99.00", doc_number="7781", issued=-5)
    second = item(b, "99.00", doc_number="7781", issued=-5)
    run = run_stages(ruleset, items=[first, second], counterparties=[a, b])
    (finding,) = run.findings
    assert finding.keep_id == min(first.item_id, second.item_id)  # same date: ties by id


def test_consecutive_invoices_are_not_duplicates(ruleset: Ruleset) -> None:
    customer = counterparty("Weekly Cleaning Client")
    invoices = [
        item(customer, "150.00", doc_number=f"INV-{1001 + i}", issued=-7 * i) for i in range(4)
    ]
    invoices.append(item(customer, "150.00", doc_number="INV-1005", issued=-1))
    assert run_stages(ruleset, items=invoices, counterparties=[customer]).findings == ()


@pytest.mark.parametrize(
    ("amount_b", "rules", "dup"),
    [
        ("100.00", {}, True),
        ("100.01", {}, False),
        ("100.05", {"item_amount_tolerance_minor": 5}, True),
        ("100.06", {"item_amount_tolerance_minor": 5}, False),
        # rate 0.01 of the larger amount 10,100 minor = 101 minor (floor)
        ("101.00", {"item_amount_tolerance_rate": Decimal("0.01")}, True),
        ("101.02", {"item_amount_tolerance_rate": Decimal("0.01")}, False),
    ],
)
def test_amount_tolerance(amount_b: str, rules: dict[str, object], dup: bool) -> None:
    cp = counterparty("Tolerance Test Co")
    a = item(cp, "100.00", external_id="a")
    b = item(cp, amount_b, external_id="b")
    findings = _detect(_detector(**rules), items=[a, b], counterparties=[cp])
    assert bool(findings) is dup


@pytest.mark.parametrize(("gap", "dup"), [(7, True), (8, False)])
def test_item_date_window(gap: int, dup: bool) -> None:
    cp = counterparty("Window Co")
    a = item(cp, "10.00", issued=-20, external_id="a")
    b = item(cp, "10.00", issued=-20 + gap, external_id="b")
    assert bool(_detect(_detector(), items=[a, b], counterparties=[cp])) is dup


def test_one_doc_number_missing_is_not_a_duplicate(ruleset: Ruleset) -> None:
    cp = counterparty("Mixed Records Co")
    a = item(cp, "10.00", doc_number="5001", external_id="a")
    b = item(cp, "10.00", doc_number=None, external_id="b")
    assert run_stages(ruleset, items=[a, b], counterparties=[cp]).findings == ()


def test_direction_currency_and_entity_separate_items(ruleset: Ruleset) -> None:
    both = counterparty("Two Way Partner", role=CounterpartyRole.BOTH)
    other = counterparty("Unrelated Partner")
    items = [
        item(both, "10.00", direction=Direction.RECEIVABLE, external_id="r"),
        item(both, "10.00", direction=Direction.PAYABLE, external_id="p"),
        item(both, "10.00", currency="EUR", direction=Direction.RECEIVABLE, external_id="e"),
        item(other, "10.00", external_id="o"),
    ]
    assert run_stages(ruleset, items=items, counterparties=[both, other]).findings == ()


def test_duplicates_group_transitively_and_quarantine_is_configurable() -> None:
    cp = counterparty("Chain Co")
    a = item(cp, "10.00", issued=-20, external_id="a")
    b = item(cp, "10.00", issued=-14, external_id="b")
    c = item(cp, "10.00", issued=-8, external_id="c")  # 12 days from a: linked through b
    (finding,) = _detect(_detector(quarantine_items=False), items=[c, a, b], counterparties=[cp])
    assert finding.keep_id == a.item_id
    assert finding.duplicate_ids == tuple(sorted([b.item_id, c.item_id]))
    assert finding.quarantine is False
    assert len(finding.reasons) == 2


def test_missing_cluster_is_a_defect() -> None:
    cp = counterparty("Orphan Co")
    n_items = normalizer(_RS).normalize_items([item(cp, "1.00")], {cp.counterparty_id: cp}, ())
    empty = EntityResolution(clusters={}, cluster_of={}, txn_matches={})
    with pytest.raises(DefectError):
        _detector().detect((), n_items, empty)


# -- transactions ------------------------------------------------------------------------------


def test_repeated_bank_line_is_reported_not_quarantined(ruleset: Ruleset) -> None:
    first = txn("250.00", "MOBILE DEPOSIT ACME 4471", booked=1, external_id="l1")
    again = txn("250.00", "Mobile Deposit  ACME 4471", booked=3, external_id="l2")
    later = txn("250.00", "MOBILE DEPOSIT ACME 4471", booked=10, external_id="l3")
    other_account = txn("250.00", "MOBILE DEPOSIT ACME 4471", booked=1, account_id="acct_2")
    other_amount = txn("250.01", "MOBILE DEPOSIT ACME 4471", booked=1, external_id="l4")
    run = run_stages(ruleset, txns=[later, again, first, other_account, other_amount])
    (finding,) = run.findings
    assert (finding.kind, finding.keep_id, finding.duplicate_ids, finding.quarantine) == (
        "transaction",
        first.txn_id,
        (again.txn_id,),
        False,
    )
    assert "2 days apart" in finding.reasons[0]


def test_transaction_chains_and_empty_descriptions(ruleset: Ruleset) -> None:
    lines = [txn("5.00", "", booked=d, external_id=f"e{d}") for d in (0, 3, 6)]
    (finding,) = run_stages(ruleset, txns=lines).findings
    assert finding.keep_id == lines[0].txn_id
    assert len(finding.duplicate_ids) == 2
    assert all("no description" in r for r in finding.reasons)


def test_findings_sorted_by_kind_then_keep_id(ruleset: Ruleset) -> None:
    cps = [counterparty(f"Sorter {w}") for w in ("Alpha", "Bravo")]
    items = [item(cp, "3.00", external_id=f"{cp.counterparty_id}-{k}") for cp in cps for k in "xy"]
    txns = [txn("7.00", "SAME", external_id=f"t{k}", booked=0) for k in "ab"]
    txns += [txn("8.00", "SAME", external_id=f"u{k}", booked=0) for k in "ab"]
    findings = run_stages(ruleset, items=items, txns=txns, counterparties=cps).findings
    keys = [(f.kind, f.keep_id) for f in findings]
    assert [k for k, _ in keys] == ["item", "item", "transaction", "transaction"]
    assert keys == sorted(keys)


# -- order invariance --------------------------------------------------------------------------


@settings(max_examples=50)
@given(
    st.lists(
        st.tuples(
            st.integers(0, 2),  # counterparty
            st.sampled_from(["10.00", "10.01", "12.00"]),
            st.integers(-10, 0),  # issue day
            st.sampled_from([None, "A100", "A101", "100", "B100"]),
        ),
        max_size=12,
    ),
    st.lists(
        st.tuples(
            st.sampled_from(["4.00", "5.00"]), st.integers(0, 6), st.sampled_from(["X", "Y"])
        ),
        max_size=10,
    ),
    st.randoms(use_true_random=False),
)
def test_findings_invariant_to_input_order(item_specs, txn_specs, rnd: random.Random) -> None:  # type: ignore[no-untyped-def]
    cps = [counterparty(f"Party {name}") for name in ("North", "South", "East")]
    items = [
        item(cps[c], amount, issued=day, doc_number=doc, external_id=f"i{k}")
        for k, (c, amount, day, doc) in enumerate(item_specs)
    ]
    txns = [
        txn(amount, text, booked=day, external_id=f"t{k}")
        for k, (amount, day, text) in enumerate(txn_specs)
    ]
    detector = _detector(item_amount_tolerance_minor=1)
    base = _detect(detector, items=items, txns=txns, counterparties=cps)
    rnd.shuffle(items)
    rnd.shuffle(txns)
    rnd.shuffle(cps)
    assert _detect(detector, items=items, txns=txns, counterparties=cps) == base
    seen: set[str] = set()
    for finding in base:
        members = {finding.keep_id, *finding.duplicate_ids}
        assert not members & seen  # groups are disjoint
        seen |= members
