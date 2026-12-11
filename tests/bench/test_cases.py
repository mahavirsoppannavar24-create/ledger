"""Recall ceiling criteria (U1..U4) and the per-case split of results."""

from __future__ import annotations

from ledger.bench.cases import case_rows, recall_ceiling, unknowable
from ledger.bench.generator import (
    GENERATOR_VERSION,
    Behaviour,
    ScenarioConfig,
    SyntheticDataset,
    TruthAllocation,
    TruthEntry,
    generate,
)
from ledger.bench.metrics import match_metrics
from ledger.domain import BankTransaction, OpenItem
from testkit.builders import counterparty, engine_input, item, txn

ACME = counterparty("Acme Corp")


def _entry(
    t: BankTransaction,
    behaviour: Behaviour,
    allocations: list[tuple[OpenItem, int]],
    reference: str,
) -> TruthEntry:
    return TruthEntry(
        txn_id=t.txn_id,
        behaviour=behaviour,
        allocations=tuple(
            sorted(
                (TruthAllocation(i.item_id, minor) for i, minor in allocations),
                key=lambda a: a.item_id,
            )
        ),
        adjustment=None,
        reference_shown=reference,
        name_shown="canonical",
    )


def _dataset(
    txns: list[BankTransaction], items: list[OpenItem], truth: list[TruthEntry]
) -> SyntheticDataset:
    return SyntheticDataset(
        label="SYNTHETIC",
        generator_version=GENERATOR_VERSION,
        numpy_version="n/a",
        seed=0,
        config={"installments_max": 4},
        engine_input=engine_input(txns, items, [ACME]),
        truth=tuple(sorted(truth, key=lambda e: e.txn_id)),
        duplicate_item_ids=(),
        unpaid_item_ids=(),
    )


def test_same_day_identical_copy_is_unknowable_and_a_later_copy_is_not() -> None:
    original = item(ACME, "500.00", doc_number="INV-1", issued=-30, external_id="o")
    twin = item(ACME, "500.00", doc_number="INV-1", issued=-30, external_id="t")
    late = item(ACME, "700.00", doc_number="INV-2", issued=-30, external_id="l")
    late_copy = item(ACME, "700.00", doc_number="INV-2", issued=-29, external_id="lc")
    pay_a = txn("500.00", "ACME INV-1", booked=1)
    pay_b = txn("700.00", "ACME INV-2", booked=2)
    data = _dataset(
        [pay_a, pay_b],
        [original, twin, late, late_copy],
        [
            _entry(pay_a, Behaviour.EXACT, [(original, 50000)], "exact"),
            _entry(pay_b, Behaviour.EXACT, [(late, 70000)], "exact"),
        ],
    )
    assert unknowable(data) == {pay_a.txn_id: "U1"}


def test_same_amount_without_reference_is_unknowable_only_without_reference() -> None:
    a = item(ACME, "300.00", doc_number="INV-1", issued=-40, external_id="a")
    b = item(ACME, "300.00", doc_number="INV-2", issued=-20, external_id="b")
    shown = txn("300.00", "ACME INV-1", booked=1)
    hidden = txn("300.00", "ACME", booked=2)
    data = _dataset(
        [shown, hidden],
        [a, b],
        [
            _entry(shown, Behaviour.EXACT, [(a, 30000)], "exact"),
            _entry(hidden, Behaviour.EXACT, [(b, 30000)], "missing"),
        ],
    )
    assert unknowable(data) == {hidden.txn_id: "U3"}


def test_partial_and_lumped_criteria() -> None:
    big = item(ACME, "1000.00", doc_number="INV-1", issued=-40, external_id="big")
    other = item(ACME, "900.00", doc_number="INV-2", issued=-40, external_id="other")
    x = item(ACME, "100.00", doc_number="INV-3", issued=-40, external_id="x")
    y = item(ACME, "200.00", doc_number="INV-4", issued=-40, external_id="y")
    z = item(ACME, "300.00", doc_number="INV-5", issued=-40, external_id="z")
    partial = txn("250.00", "ACME", booked=1)  # 1000 = 4 x 250; 900 is not a multiple
    partial_odd = txn("130.00", "ACME", booked=2)  # neither is a multiple: either could be it
    lumped = txn("300.00", "ACME", booked=3)  # x + y = 300 = z alone, but z is size 1
    lumped_alt = txn("600.00", "ACME", booked=4)  # x + y + z = 600 = big - ... only one subset
    data = _dataset(
        [partial, partial_odd, lumped, lumped_alt],
        [big, other, x, y, z],
        [
            _entry(partial, Behaviour.INSTALLMENT, [(big, 25000)], "missing"),
            _entry(partial_odd, Behaviour.INSTALLMENT, [(big, 13000)], "typo"),
            _entry(lumped, Behaviour.LUMPED, [(x, 10000), (y, 20000)], "missing"),
            _entry(lumped_alt, Behaviour.LUMPED, [(x, 10000), (y, 20000), (z, 30000)], "missing"),
        ],
    )
    found = unknowable(data)
    # The divisible true item is singled out against the non-divisible one: knowable.
    assert partial.txn_id not in found
    assert found[partial_odd.txn_id] == "U2"
    # Only one subset of two or more items sums to 300.00 or 600.00: knowable.
    assert lumped.txn_id not in found
    assert lumped_alt.txn_id not in found


def test_ceiling_and_case_rows_are_consistent_with_metrics() -> None:
    config = ScenarioConfig(
        customers=8, vendors=3, invoices_per_customer=4, bills_per_vendor=3, noise_transactions=3
    )
    data = generate(config, 11)
    truth = data.truth_sets()
    # A method that proposes the truth for every other transaction with a true match.
    proposals = {t: s for i, (t, s) in enumerate(sorted(truth.items())) if s and i % 2 == 0}
    unknown = unknowable(data)
    ceiling = recall_ceiling(data, unknown)
    assert ceiling.knowable + sum(ceiling.unknowable.values()) == ceiling.with_truth
    rows = case_rows(data, {"c": proposals}, unknown)
    metrics = match_metrics(proposals, truth)
    for dimension in ("behaviour", "reference"):
        mine = [r for r in rows if r.dimension == dimension]
        assert sum(r.transactions for r in mine) == len(data.truth)
        assert sum(r.with_truth for r in mine) == metrics.with_truth
        assert sum(r.by_method["c"].correct for r in mine) == metrics.true_positive
        assert sum(r.by_method["c"].wrong for r in mine) == 0
        assert sum(r.unknowable for r in mine) == len(unknown)


def test_lumped_payment_with_an_equal_alternative_subset_is_unknowable() -> None:
    p = item(ACME, "100.00", doc_number="INV-1", issued=-40, external_id="p")
    q = item(ACME, "200.00", doc_number="INV-2", issued=-40, external_id="q")
    r = item(ACME, "140.00", doc_number="INV-3", issued=-40, external_id="r")
    s = item(ACME, "160.00", doc_number="INV-4", issued=-40, external_id="s")
    hidden = txn("300.00", "ACME", booked=1)
    data = _dataset(
        [hidden],
        [p, q, r, s],
        [_entry(hidden, Behaviour.LUMPED, [(p, 10000), (q, 20000)], "missing")],
    )
    assert unknowable(data) == {hidden.txn_id: "U4"}
    # With the reference shown, the same data is knowable.
    shown = _dataset(
        [hidden],
        [p, q, r, s],
        [_entry(hidden, Behaviour.LUMPED, [(p, 10000), (q, 20000)], "exact")],
    )
    assert unknowable(shown) == {}
