"""Synthetic generator: determinism, labelling, integer amounts, and ground truth that satisfies
the balance identity and the example rule set's adjustment policy."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator
from datetime import timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from ledger.bench.generator import (
    DATASET_LABEL,
    Behaviour,
    BehaviourMix,
    ScenarioConfig,
    SyntheticDataset,
    TruthEntry,
    generate,
)
from ledger.canonical import canonical_json
from ledger.config.ruleset import Ruleset
from ledger.domain import (
    AdjustmentKind,
    BankTransaction,
    Direction,
    OpenItem,
    adjustment_sign,
)
from ledger.engine.validate import adjustment_cap_minor

SMALL = ScenarioConfig(
    customers=10,
    vendors=4,
    invoices_per_customer=5,
    bills_per_vendor=4,
    rent_roll_tenants=6,
    noise_transactions=5,
    duplicate_item_permille=100,
)

# Every behaviour represented, adjustments frequent.
STRESS = SMALL.model_copy(
    update={
        "behaviours": BehaviourMix(
            exact=100,
            lumped=100,
            installments=100,
            processor_fee=200,
            early_discount=200,
            short_pay=200,
            overpayment=200,
        ),
        "unpaid_permille": 50,
    }
)


def test_same_seed_same_dataset() -> None:
    a, b = generate(SMALL, 42), generate(SMALL, 42)
    assert a.digest == b.digest
    assert canonical_json(a) == canonical_json(b)


def test_different_seed_different_dataset() -> None:
    assert generate(SMALL, 42).digest != generate(SMALL, 43).digest


def test_config_change_changes_dataset() -> None:
    other = SMALL.model_copy(update={"noise_transactions": 6})
    assert generate(SMALL, 42).digest != generate(other, 42).digest


def test_dataset_is_labelled_and_records_provenance() -> None:
    d = generate(SMALL, 5)
    assert d.label == DATASET_LABEL == "SYNTHETIC"
    assert d.seed == 5
    assert ScenarioConfig.model_validate(d.config) == SMALL


def test_amounts_are_integers_and_serialisation_has_no_floats() -> None:
    d = generate(STRESS, 9)
    for t in d.engine_input.transactions:
        assert type(t.amount.minor) is int
    for i in d.engine_input.items:
        assert type(i.open_amount.minor) is int and type(i.total.minor) is int
    text = canonical_json(d).decode()
    assert not re.search(r":-?\d+\.\d+[,}\]]", text), "a JSON number with a fraction"


def _datasets() -> Iterator[SyntheticDataset]:
    for seed in (1, 2, 3, 4, 5):
        yield generate(STRESS, seed)


def _check_truth(d: SyntheticDataset, ruleset: Ruleset) -> None:
    txns = {t.txn_id: t for t in d.engine_input.transactions}
    items = {i.item_id: i for i in d.engine_input.items}
    assert set(txns) == {t.txn_id for t in d.truth}, "exactly one truth entry per transaction"
    allocated: Counter[str] = Counter()
    for truth in d.truth:
        bank = txns[truth.txn_id]
        magnitude = abs(bank.amount.minor)
        if truth.is_noise:
            assert truth.behaviour is Behaviour.NOISE and truth.adjustment is None
            continue
        direction = Direction.of_amount(bank.amount)
        signed = 0
        if truth.adjustment is not None:
            signed = (
                adjustment_sign(truth.adjustment.kind, direction) * truth.adjustment.amount_minor
            )
        assert sum(a.amount_minor for a in truth.allocations) == magnitude + signed
        for a in truth.allocations:
            it = items[a.item_id]
            assert it.direction is direction
            assert it.open_amount.currency == bank.amount.currency
            assert a.amount_minor > 0
            allocated[a.item_id] += a.amount_minor
        if truth.adjustment is not None:
            _check_policy(truth, bank, items, ruleset)
    for item_id, total in allocated.items():
        assert total <= items[item_id].open_amount.minor, "an item is over-allocated by truth"
    for dup in d.duplicate_item_ids:
        assert dup not in allocated, "duplicates are never paid"
    for unpaid in d.unpaid_item_ids:
        assert unpaid not in allocated


def _check_policy(
    truth: TruthEntry, bank: BankTransaction, items: dict[str, OpenItem], ruleset: Ruleset
) -> None:
    """The adjustment is one some rule of the example rule set allows for this transaction."""
    assert truth.adjustment is not None
    kind, amount, allocations = (
        truth.adjustment.kind,
        truth.adjustment.amount_minor,
        truth.allocations,
    )
    direction = Direction.of_amount(bank.amount)
    allowed = False
    for rule in ruleset.adjustments:
        if rule.kind is not kind or direction not in rule.directions:
            continue
        if rule.description_regex and not re.search(rule.description_regex, bank.description, re.I):
            continue
        cap = adjustment_cap_minor(
            rule, bank.amount.currency, abs(bank.amount.minor), ruleset.currency_registry
        )
        if cap is None or amount > cap:
            continue
        if kind is AdjustmentKind.EARLY_PAYMENT_DISCOUNT:
            (alloc,) = allocations
            it = items[alloc.item_id]
            assert it.terms is not None and it.terms.discount_rate is not None
            expected = it.open_amount.scale(it.terms.discount_rate, rounding=rule.rounding).minor
            deadline = it.issue_date + timedelta(
                days=(it.terms.discount_days or 0) + rule.grace_days
            )
            if abs(expected - amount) > rule.tolerance_minor or bank.booked_date > deadline:
                continue
        allowed = True
    assert allowed, f"{kind.value} of {amount} on {bank.description!r} is outside the rule set"


def test_truth_satisfies_identity_and_example_policy(ruleset: Ruleset) -> None:
    seen: Counter[Behaviour] = Counter()
    for d in _datasets():
        _check_truth(d, ruleset)
        seen.update(t.behaviour for t in d.truth)
    for behaviour in Behaviour:
        assert seen[behaviour] > 0, f"behaviour {behaviour.value} never generated"


@settings(max_examples=25)
@given(seed=st.integers(min_value=0, max_value=2**32 - 1))
def test_truth_identity_property(seed: int, ruleset: Ruleset) -> None:
    _check_truth(generate(STRESS, seed), ruleset)


def test_duplicates_copy_their_original() -> None:
    d = generate(STRESS, 3)
    assert d.duplicate_item_ids
    items = {i.item_id: i for i in d.engine_input.items}
    for dup_id in d.duplicate_item_ids:
        dup = items[dup_id]
        twins = [
            i
            for i in items.values()
            if i.item_id != dup_id
            and i.doc_number == dup.doc_number
            and i.open_amount == dup.open_amount
            and i.counterparty_id == dup.counterparty_id
        ]
        assert twins and all(0 <= (dup.issue_date - t.issue_date).days <= 3 for t in twins)


def test_rent_roll_amounts_are_identical() -> None:
    d = generate(SMALL, 8)
    rent = [t for t in d.truth if t.behaviour is Behaviour.RENT]
    assert len(rent) > 1
    assert len({a.amount_minor for t in rent for a in t.allocations}) == 1


def test_party_names_are_composed_from_neutral_words() -> None:
    d = generate(SMALL.model_copy(update={"customers": 60}), 1)
    names = [c.display_name for c in d.engine_input.counterparties]
    assert len(set(names)) == len(names)
    for name in names:
        assert re.fullmatch(r"[A-Z][a-z]+ [A-Z][a-z]+ [A-Z][a-z]+( (LLC|Inc|Co|Ltd|Group))?", name)


@pytest.mark.parametrize(
    "update",
    [
        {"currency": "XYZ"},
        {"amount_min_minor": 10, "amount_max_minor": 5},
        {"lump_size_min": 5, "lump_size_max": 3},
        {"lag_buckets": ()},
        {"customers": 100_000},
        {"unknown_knob": 1},
    ],
)
def test_invalid_configuration_is_rejected(update: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ScenarioConfig.model_validate({**SMALL.model_dump(), **update})


def test_negative_seed_rejected() -> None:
    with pytest.raises(ValueError, match="seed"):
        generate(SMALL, -1)
