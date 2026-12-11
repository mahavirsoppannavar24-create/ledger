"""Golden scenarios through ``ledger.engine.reconcile`` with the shipped stages and the example
rule set. Each asserts the decision (proposal or typed exception), the allocations, and the
balance identity

    sum(allocations) = |bank amount| + sum(sign(kind, direction) * adjustment)

for every proposal. Names and amounts are synthetic.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from engine.solver.solver_kit import ruleset_with
from ledger.config.ruleset import Ruleset
from ledger.domain import (
    AdjustmentKind,
    Counterparty,
    Direction,
    EngineInput,
    ExceptionKind,
    ItemKind,
    OpenItem,
    PatternKind,
    PaymentTerms,
    PeriodLock,
    RunResult,
    adjustment_sign,
)
from ledger.engine import reconcile
from ledger.money import Money
from testkit.builders import BASE_DATE, counterparty, engine_input, example_ruleset, item, txn


@pytest.fixture(scope="module")
def rules() -> Ruleset:
    return example_ruleset()


def assert_balanced(result: RunResult, ei: EngineInput) -> None:
    """Balance identity per proposal, and no item allocated beyond its open balance."""
    open_by_item = {i.item_id: i.open_amount.minor for i in ei.items}
    used: dict[str, int] = {}
    for p in result.proposals:
        direction = Direction.of_amount(p.txn_amount)
        allocated = sum(a.amount.minor for a in p.allocations)
        adjusted = sum(adjustment_sign(a.kind, direction) * a.amount.minor for a in p.adjustments)
        assert allocated == abs(p.txn_amount.minor) + adjusted, p.explanation.headline
        assert sum(t.weight_millibits for t in p.explanation.terms) == p.score_millibits
        for a in p.allocations:
            used[a.item_id] = used.get(a.item_id, 0) + a.amount.minor
    for item_id, minor in used.items():
        assert minor <= open_by_item[item_id]


def run(ei: EngineInput, rules: Ruleset) -> RunResult:
    result = reconcile(ei, rules)
    assert_balanced(result, ei)
    return result


def kinds(result: RunResult) -> list[ExceptionKind]:
    return sorted(e.kind for e in result.exceptions)


def only_proposal(result: RunResult) -> object:
    assert len(result.proposals) == 1, [e.explanation.headline for e in result.exceptions]
    return result.proposals[0]


# -- matches the engine proposes ------------------------------------------------------------


def test_exact_one_to_one(rules: Ruleset) -> None:
    acme = counterparty("Acme Supply Co")
    invoice = item(acme, "1250.00", doc_number="INV-1001")
    ei = engine_input(
        [txn("1250.00", "ACH CREDIT ACME SUPPLY CO INV-1001", booked=2)], [invoice], [acme]
    )
    result = run(ei, rules)
    p = result.proposals[0]
    assert len(result.proposals) == 1 and not result.exceptions
    assert p.kind is PatternKind.ONE_TO_ONE
    assert [(a.item_id, a.amount, a.settles_item) for a in p.allocations] == [
        (invoice.item_id, Money(125000, "USD"), True)
    ]
    assert p.adjustments == ()
    assert p.score_millibits >= rules.classification.propose_min_millibits
    assert dict(result.stats.solver_status).get("optimal_fast_path", 0) == 1


def test_three_invoices_lumped_with_a_typo_reference(rules: Ruleset) -> None:
    builder = counterparty("Harbor Ridge Builders LLC")
    lumped = [
        item(builder, "1200.00", doc_number="INV-2041", issued=-20),
        item(builder, "845.50", doc_number="INV-2042", issued=-15),
        item(builder, "310.25", doc_number="INV-2043", issued=-10),
    ]
    distractor = item(builder, "990.00", doc_number="INV-2050", issued=-5)
    # "2024" is a typo for 2042; the amount and the other two references carry the match.
    payment = txn("2355.75", "ACH CREDIT HARBOR RIDGE BLDRS INV 2041 2024 2043", booked=3)
    ei = engine_input([payment], [*lumped, distractor], [builder])
    result = run(ei, rules)
    assert not result.exceptions
    p = result.proposals[0]
    assert p.kind is PatternKind.ONE_TO_MANY
    assert {a.item_id for a in p.allocations} == {i.item_id for i in lumped}
    assert all(a.settles_item for a in p.allocations)
    assert distractor.item_id not in {a.item_id for a in p.allocations}
    assert any(t.feature == "group_size" for t in p.explanation.terms)


def test_installment_partials(rules: Ruleset) -> None:
    owner = counterparty("Maple Valley Properties")
    invoice = item(owner, "3000.00", doc_number="INV-3100", issued=-60, due_days=30)
    payments = [
        txn("1000.00", "MAPLE VALLEY PROPERTIES INV-3100", booked=-25),
        txn("1000.00", "MAPLE VALLEY PROPERTIES INV-3100", booked=5),
    ]
    result = run(engine_input(payments, [invoice], [owner]), rules)
    assert not result.exceptions
    assert sorted(p.kind for p in result.proposals) == [PatternKind.PARTIAL] * 2
    for p in result.proposals:
        assert [(a.item_id, a.amount.minor, a.settles_item) for a in p.allocations] == [
            (invoice.item_id, 100000, False)
        ]


def test_overpayment_held_as_credit(rules: Ruleset) -> None:
    party = counterparty("Oak Willow Foods")
    invoice = item(party, "1000.00", doc_number="INV-6001", issued=-20)
    payment = txn(
        "1050.00", "OAK WILLOW FOODS INV-6001", booked=2, counterparty_name="OAK WILLOW FOODS"
    )
    result = run(engine_input([payment], [invoice], [party]), rules)
    p = result.proposals[0]
    assert not result.exceptions
    assert [(a.amount.minor, a.settles_item) for a in p.allocations] == [(100000, True)]
    assert [(a.kind, a.amount.minor) for a in p.adjustments] == [(AdjustmentKind.OVERPAYMENT, 5000)]
    assert p.adjustments[0].rule_id.endswith("overpayment-credit")


def test_overpayment_without_structured_payer_depends_on_the_score_threshold(
    rules: Ruleset,
) -> None:
    # Exact reference and payer name in the description only, 5% overpaid: about 5.2 bits for
    # the reading against leaving the payment unmatched and no competing reading. Rule set
    # 1.3.0 requires 3 bits and proposes it with the overpayment labelled for the approver;
    # under the 1.2.0 threshold of 6 bits it was routed to review as low confidence.
    party = counterparty("Oak Willow Foods")
    invoice = item(party, "1000.00", doc_number="INV-6001")
    payment = txn("1050.00", "ACH CREDIT OAK WILLOW FOODS INV-6001", booked=2)
    ei = engine_input([payment], [invoice], [party])
    result = run(ei, rules)
    (p,) = result.proposals
    assert not result.exceptions
    assert "overpayment 50.00 USD" in p.explanation.headline
    assert [(a.kind, a.amount.minor) for a in p.adjustments] == [(AdjustmentKind.OVERPAYMENT, 5000)]
    strict = ruleset_with(rules, classification={"propose_min_millibits": 6000})
    held = run(ei, strict)
    assert held.proposals == ()
    assert kinds(held) == [ExceptionKind.LOW_CONFIDENCE_MATCH]
    assert "overpayment 50.00 USD" in held.exceptions[0].explanation.headline


# -- adjustments that the default rule set leaves to review ----------------------------------


def _fee_case() -> tuple[EngineInput, OpenItem]:
    studio = counterparty("Summit Studio")
    invoice = item(studio, "1000.00", doc_number="INV-4001")
    payment = txn("970.70", "STRIPE TRANSFER SUMMIT STUDIO INV-4001", booked=2)
    return engine_input([payment], [invoice], [studio]), invoice


def test_processor_fee_netting_is_not_read_as_a_partial_payment(rules: Ruleset) -> None:
    # The shortfall is exactly what the processor-fee rule covers, so "part-paid, 29.30 still
    # open" is not offered as a competing reading (it would tie with the fee every time).
    ei, invoice = _fee_case()
    result = run(ei, rules)
    (p,) = result.proposals
    assert [(a.item_id, a.amount.minor, a.settles_item) for a in p.allocations] == [
        (invoice.item_id, 100000, True)
    ]
    for alt in p.explanation.alternatives:
        assert all(a.settles_item for a in alt.allocations), alt.label


def test_processor_fee_netting_is_proposed_when_partials_are_off(rules: Ruleset) -> None:
    ei, invoice = _fee_case()
    no_partials = ruleset_with(rules, patterns={"allow_partial": False})
    result = run(ei, no_partials)
    p = result.proposals[0]
    assert [(a.item_id, a.amount.minor, a.settles_item) for a in p.allocations] == [
        (invoice.item_id, 100000, True)
    ]
    assert [(a.kind, a.amount.minor) for a in p.adjustments] == [(AdjustmentKind.BANK_FEE, 2930)]
    assert p.adjustments[0].rule_id.endswith("card-processor-fee")


def test_processor_fee_netting_is_proposed_by_the_default_rule_set(rules: Ruleset) -> None:
    ei, _ = _fee_case()
    result = reconcile(ei, rules)
    assert [a.kind for a in result.proposals[0].adjustments] == [AdjustmentKind.BANK_FEE]


def _discount_case() -> EngineInput:
    party = counterparty("Cedar Field Logistics")
    invoice = item(
        party,
        "1000.00",
        doc_number="INV-5001",
        issued=-30,
        terms=PaymentTerms(Decimal("0.02"), 10, 30),
    )
    # Paid six days after issue: inside the 2/10 discount window.
    payment = txn("980.00", "ACH CREDIT CEDAR FIELD LOGISTICS INV-5001", booked=-24)
    return engine_input([payment], [invoice], [party])


def test_payment_outside_the_discount_window_is_not_given_the_discount(rules: Ruleset) -> None:
    # Same invoice and amount, paid 20 days after issue: beyond 10 days + 3 grace days, so the
    # discount rule does not apply and the 20.00 shortfall stays a part-payment reading.
    party = counterparty("Cedar Field Logistics")
    invoice = item(
        party,
        "1000.00",
        doc_number="INV-5001",
        issued=-30,
        terms=PaymentTerms(Decimal("0.02"), 10, 30),
    )
    payment = txn("980.00", "ACH CREDIT CEDAR FIELD LOGISTICS INV-5001", booked=-10)
    result = run(engine_input([payment], [invoice], [party]), rules)
    for p in result.proposals:
        assert not p.adjustments
    for case in result.exceptions:
        for alt in case.explanation.alternatives:
            assert all(a.kind is not AdjustmentKind.EARLY_PAYMENT_DISCOUNT for a in alt.adjustments)


def test_early_payment_discount_is_proposed_by_the_default_rule_set(rules: Ruleset) -> None:
    result = reconcile(_discount_case(), rules)
    assert [a.kind for a in result.proposals[0].adjustments] == [
        AdjustmentKind.EARLY_PAYMENT_DISCOUNT
    ]


# -- ambiguity, duplicates, locks, currencies, budgets -----------------------------------------


def _rent_roll() -> tuple[list[Counterparty], list[OpenItem]]:
    birch = counterparty("Birch Hollow Studio LLC")
    cobalt = counterparty("Cobalt Ridge Bakery")
    charges = [
        item(
            birch,
            "1450.00",
            kind=ItemKind.RENT_CHARGE,
            issued=-31,
            external_id="R-4B-02",
            references=("UNIT 4B",),
        ),
        item(
            birch,
            "1450.00",
            kind=ItemKind.RENT_CHARGE,
            issued=-1,
            external_id="R-4B-03",
            references=("UNIT 4B",),
        ),
        item(
            cobalt,
            "1450.00",
            kind=ItemKind.RENT_CHARGE,
            issued=-1,
            external_id="R-7C-03",
            references=("UNIT 7C",),
        ),
    ]
    return [birch, cobalt], charges


def test_rent_roll_with_identical_amounts_is_ambiguous(rules: Ruleset) -> None:
    parties, charges = _rent_roll()
    payments = [
        txn("1450.00", "ZELLE FROM BIRCH HOLLOW UNIT 4B", booked=1),
        txn("1450.00", "ZELLE FROM COBALT RIDGE UNIT 7C", booked=1),
    ]
    result = run(engine_input(payments, charges, parties), rules)
    # Two open February/March charges for unit 4B fit the 4B payment equally well.
    assert kinds(result) == [ExceptionKind.AMBIGUOUS_MATCH]
    ambiguous = result.exceptions[0]
    assert ambiguous.txn_ids == (payments[0].txn_id,)
    assert len(ambiguous.explanation.alternatives) >= 1
    assert ambiguous.explanation.margin_millibits is not None
    assert ambiguous.explanation.margin_millibits < rules.classification.margin_min_millibits
    # Unit 7C has one open charge: proposed.
    p = result.proposals[0]
    assert p.txn_id == payments[1].txn_id
    assert [a.item_id for a in p.allocations] == [charges[2].item_id]


def test_rent_payment_naming_only_the_tenant_is_ambiguous(rules: Ruleset) -> None:
    # No reference: every reading scores below leaving the payment unmatched (the 'absent'
    # reference weight and the prior outweigh an exact name and amount), so nothing can be
    # proposed. The two charges of the tenant's unit differ only by date, so the best two
    # readings are within the margin threshold and the payment is ambiguous between them.
    parties, charges = _rent_roll()
    payment = txn(
        "1450.00", "ZELLE FROM BIRCH HOLLOW STUDIO", booked=1, counterparty_name="BIRCH HOLLOW"
    )
    result = reconcile(engine_input([payment], charges[:2], parties[:1]), rules)
    assert kinds(result) == [ExceptionKind.AMBIGUOUS_MATCH]
    (case,) = result.exceptions
    explanation = case.explanation
    assert explanation.score_millibits is None  # nothing was chosen
    listed = [a.allocations[0].item_id for a in explanation.alternatives]
    assert sorted(listed) == sorted(c.item_id for c in charges[:2])
    assert all(a.score_millibits <= 0 for a in explanation.alternatives)
    assert explanation.margin_millibits is not None
    assert 0 <= explanation.margin_millibits < rules.classification.margin_min_millibits
    assert set(case.item_ids) == {c.item_id for c in charges[:2]}
    assert "no reading outscores leaving it unmatched" in explanation.headline


def test_netted_fee_without_reference_lists_the_fee_reading(rules: Ruleset) -> None:
    # A card-processor deposit with no invoice number, net of a 2.9% fee, among unrelated open
    # invoices of similar size. The fee reading scores below zero (no reference, amount only
    # within a rule's tolerance), so it is not proposed, but the reviewer is shown it.
    party = counterparty("Pine Point Properties Inc")
    other = counterparty("Other Holdings Ltd")
    invoice = item(party, "4621.83", doc_number="INV-100075", issued=-12)
    noise = [item(other, f"{3000 + 37 * n}.00", external_id=f"n{n}") for n in range(40)]
    payment = txn(
        "4487.50",
        "STRIPE TRANSFER PINE POINT PROPERTIES INC",
        booked=2,
        counterparty_name="PINE POINT PROPERTIES",
    )
    result = run(engine_input([payment], [invoice, *noise], [party, other]), rules)
    assert result.proposals == ()
    assert kinds(result) == [ExceptionKind.UNMATCHED_TRANSACTION]
    (case,) = result.exceptions
    best = case.alternatives[0]
    assert [(a.item_id, a.amount.minor, a.settles_item) for a in best.allocations] == [
        (invoice.item_id, 462183, True)
    ]
    assert [(a.kind, a.amount.minor) for a in best.adjustments] == [
        (AdjustmentKind.BANK_FEE, 13433)
    ]
    assert best.score_millibits <= 0
    headline = case.explanation.headline
    assert "no open item explains it" not in headline
    assert "none outscores leaving it unmatched" in headline and "INV-100075" in headline


def test_duplicate_invoice_is_quarantined(rules: Ruleset) -> None:
    party = counterparty("Granite Bay Partners")
    original = item(party, "640.00", doc_number="INV-7001", issued=-10)
    duplicate = item(party, "640.00", doc_number="INV-7001", issued=-9, external_id="INV-7001-dup")
    payment = txn("640.00", "GRANITE BAY PARTNERS INV-7001", booked=2)
    result = run(engine_input([payment], [original, duplicate], [party]), rules)
    assert kinds(result) == [ExceptionKind.DUPLICATE_ITEM_SUSPECTED]
    case = result.exceptions[0]
    assert set(case.item_ids) == {original.item_id, duplicate.item_id}
    # One of the pair is matched; the other is quarantined until a reviewer decides.
    p = result.proposals[0]
    (matched,) = [a.item_id for a in p.allocations]
    (held,) = {original.item_id, duplicate.item_id} - {matched}
    assert held in case.explanation.headline and "quarantined" in case.explanation.headline


def test_period_lock_blocks_matching(rules: Ruleset) -> None:
    acme = counterparty("Acme Supply Co")
    invoice = item(acme, "1250.00", doc_number="INV-1001", issued=-40)
    payment = txn("1250.00", "ACH CREDIT ACME SUPPLY CO INV-1001", booked=-5)
    ei = engine_input([payment], [invoice], [acme], period_locks=(PeriodLock(BASE_DATE),))
    result = run(ei, rules)
    assert result.proposals == ()
    assert kinds(result) == [ExceptionKind.PERIOD_LOCKED]
    assert result.exceptions[0].txn_ids == (payment.txn_id,)


def test_unsupported_currency_is_an_exception(rules: Ruleset) -> None:
    acme = counterparty("Acme Supply Co")
    invoice = item(acme, "1250.00", doc_number="INV-1001")
    # XTS is the ISO 4217 code reserved for testing: no rule set configures it.
    payment = replace(txn("12.00", "ACME SUPPLY CO INV-1001", booked=2), amount=Money(1200, "XTS"))
    result = run(engine_input([payment], [invoice], [acme]), rules)
    assert result.proposals == ()
    assert kinds(result) == [ExceptionKind.UNSUPPORTED_CURRENCY]


def test_forced_budget_exhaustion_is_reported_not_guessed(rules: Ruleset) -> None:
    builder = counterparty("Harbor Ridge Builders LLC")
    amounts = ["400.00", "250.00", "650.00", "150.00", "500.00", "100.00", "350.00", "300.00"]
    invoices = [
        item(builder, a, doc_number=f"INV-{9000 + n}", issued=-20) for n, a in enumerate(amounts)
    ]
    payments = []
    for k in range(6):
        group = [invoices[(k + j) % 8] for j in range(3)]
        total = sum(i.open_amount.minor for i in group)
        refs = " ".join(i.doc_number or "" for i in group)
        payments.append(
            txn(f"{total // 100}.{total % 100:02d}", f"HARBOR RIDGE BUILDERS {refs}", booked=3 + k)
        )
    starved = ruleset_with(
        rules,
        solver={
            "max_deterministic_time_per_component": "0.000000001",
            "fast_path_one_to_one": False,
        },
    )
    result = run(engine_input(payments, invoices, [builder]), starved)
    assert result.proposals == ()
    assert kinds(result) == [ExceptionKind.SOLVER_BUDGET_EXHAUSTED]
    case = result.exceptions[0]
    assert set(case.txn_ids) == {p.txn_id for p in payments}
    assert set(case.item_ids) == {i.item_id for i in invoices}
    assert dict(result.stats.solver_status).get("budget_exhausted") == 1
