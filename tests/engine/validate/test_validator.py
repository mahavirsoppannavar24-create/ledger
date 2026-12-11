"""Independent validator: valid proposals pass, every injected corruption is caught by the
check responsible for it (mutation testing), and the formulas it re-derives match hand values."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal, localcontext

import pytest
from hypothesis import given
from hypothesis import strategies as st

from engine.validate.validate_kit import (
    Scenario,
    build_proposal,
    full,
    in_currency,
    replace_proposal,
    rescored,
    scenario,
)
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import MatchMode, PipelineOptions, ProposalValidator
from ledger.domain import (
    Adjustment,
    AdjustmentKind,
    Allocation,
    EngineInput,
    PatternKind,
    PeriodLock,
    Proposal,
    ScoreTerm,
)
from ledger.engine.registry import DEFAULT_FACTORIES, resolve_factory
from ledger.engine.validate import (
    IndependentValidator,
    adjustment_cap_minor,
    build_validator,
    group_amount_u,
    single_item_amount_u,
)
from ledger.money import Money
from testkit.builders import BASE_DATE, counterparty, engine_input, item, money, txn

Mutation = Callable[[Scenario], tuple[tuple[Proposal, ...], EngineInput, str]]


@pytest.fixture(scope="module")
def sc(ruleset: Ruleset) -> Scenario:
    return scenario(ruleset)


def check(
    proposals: tuple[Proposal, ...] | list[Proposal],
    data: EngineInput,
    ruleset: Ruleset,
    options: PipelineOptions | None = None,
    **kwargs: object,
) -> set[tuple[str, str]]:
    validator = IndependentValidator(options or PipelineOptions())
    report = validator.validate(tuple(proposals), data, ruleset, **kwargs)  # type: ignore[arg-type]
    assert report.checked == len(proposals)
    return {(f.proposal_id, f.check) for f in report.failures}


# ============================================================================================
# Baseline
# ============================================================================================


def test_hand_built_proposals_pass(sc: Scenario) -> None:
    report = build_validator(sc.ruleset, PipelineOptions()).validate(
        sc.proposals, sc.engine_input, sc.ruleset
    )
    assert report.ok, report.failures
    assert report.checked == 6


def test_validator_resolves_through_registry(ruleset: Ruleset) -> None:
    factory = resolve_factory("validator", DEFAULT_FACTORIES["validator"])
    assert factory is build_validator
    validator = factory(ruleset, PipelineOptions())
    assert isinstance(validator, IndependentValidator)
    as_protocol: ProposalValidator = validator
    assert as_protocol.validate((), engine_input([], [], []), ruleset).checked == 0


# ============================================================================================
# Mutations: each must be caught by its specific check
# ============================================================================================


def _amount_off_by_one(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    p = sc.proposal("lumped")
    a0 = p.allocations[0]
    bad = replace(p, allocations=(replace(a0, amount=a0.amount - money("0.01")), p.allocations[1]))
    return replace_proposal(sc.proposals, bad), sc.engine_input, "balance_identity"


def _wrong_currency(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    p = sc.proposal("exact")
    a0 = p.allocations[0]
    bad = replace(p, allocations=(replace(a0, amount=in_currency(a0.amount, "CAD")),))
    return replace_proposal(sc.proposals, bad), sc.engine_input, "currency"


def _stale_item_version(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    p = sc.proposal("exact")
    bad = replace(p, allocations=(replace(p.allocations[0], item_version="0" * 16),))
    return replace_proposal(sc.proposals, bad), sc.engine_input, "allocation_item_version"


def _over_allocation(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    # A second, individually valid-looking partial on the item the exact proposal settles.
    inv1 = sc.items["inv1"]
    spare = sc.txns["spare"]
    extra = build_proposal(
        sc.ruleset,
        sc.engine_input,
        spare,
        PatternKind.PARTIAL,
        (Allocation(inv1.item_id, inv1.version, money("300.00"), settles_item=False),),
    )
    return (*sc.proposals, extra), sc.engine_input, "item_over_allocated"


def _txn_twice(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    p = sc.proposal("bill")
    twin = replace(p, proposal_id=p.proposal_id + "_twin")
    return (*sc.proposals, twin), sc.engine_input, "txn_single_proposal"


def _period_locked(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    locked = replace(sc.engine_input, period_locks=(PeriodLock(locked_through=BASE_DATE),))
    return sc.proposals, locked, "txn_period_locked"


def _adjustment_over_cap(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    # Fee of 300.00 on a 1700.00 deposit: above both the 250.00 and the 4% cap. The bank
    # transaction is replaced consistently so the balance identity still holds.
    old = sc.txns["fee"]
    new_txn = txn("1700.00", old.description, external_id="fee-variant")
    data = replace(
        sc.engine_input,
        transactions=(
            *tuple(t for t in sc.engine_input.transactions if t.txn_id != old.txn_id),
            new_txn,
        ),
    )
    rule = sc.ruleset.adjustment_rule("card-processor-fee")
    fee = Adjustment(
        rule.kind, sc.ruleset.qualified_rule_id(rule.id), money("300.00"), rule.label, None
    )
    bad = build_proposal(
        sc.ruleset,
        data,
        new_txn,
        PatternKind.ONE_TO_ONE,
        (full(sc.items["fee"]),),
        adjustments=(fee,),
        window=6800,
    )
    proposals = (*tuple(p for p in sc.proposals if p.txn_id != old.txn_id), bad)
    return proposals, data, "adjustment_cap"


def _writeoff_on_payable(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    p = sc.proposal("bill")
    rule = sc.ruleset.adjustment_rule("short-pay-writeoff")
    writeoff = Adjustment(
        rule.kind, sc.ruleset.qualified_rule_id(rule.id), money("1.00"), rule.label, None
    )
    bad = replace(p, adjustments=(writeoff,))
    return replace_proposal(sc.proposals, bad), sc.engine_input, "adjustment_direction"


def _unknown_rule(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    p = sc.proposal("disc")
    adj = replace(p.adjustments[0], rule_id="other@9.9.9#000000000000/early-payment-discount")
    bad = replace(p, adjustments=(adj,))
    return replace_proposal(sc.proposals, bad), sc.engine_input, "adjustment_rule_unknown"


def _tampered_term_weight(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    p = sc.proposal("exact")
    terms = tuple(
        replace(t, weight_millibits=t.weight_millibits + 250) if t.feature == "reference" else t
        for t in p.explanation.terms
    )
    return replace_proposal(sc.proposals, rescored(p, terms)), sc.engine_input, "term_weight"


def _score_not_sum(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    p = sc.proposal("exact")
    bad = replace(p, score_millibits=p.score_millibits + 1)
    return replace_proposal(sc.proposals, bad), sc.engine_input, "score_sum"


def _discount_off_terms(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    # 2% of 1000.00 is 20.00; claiming 25.00 (with a matching bank amount) is not per terms.
    old = sc.txns["disc"]
    new_txn = txn("975.00", old.description, external_id="disc-variant")
    data = replace(
        sc.engine_input,
        transactions=(
            *tuple(t for t in sc.engine_input.transactions if t.txn_id != old.txn_id),
            new_txn,
        ),
    )
    rule = sc.ruleset.adjustment_rule("early-payment-discount")
    adj = Adjustment(
        rule.kind,
        sc.ruleset.qualified_rule_id(rule.id),
        money("25.00"),
        rule.label,
        sc.items["disc"].item_id,
    )
    bad = build_proposal(
        sc.ruleset,
        data,
        new_txn,
        PatternKind.ONE_TO_ONE,
        (full(sc.items["disc"]),),
        adjustments=(adj,),
        window=4875,
    )
    proposals = (*tuple(p for p in sc.proposals if p.txn_id != old.txn_id), bad)
    return proposals, data, "discount_amount"


def _amount_weight_inflated(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    # Amount evidence claiming an implausibly rare amount (u far below the population estimate).
    p = sc.proposal("exact")
    strong = sc.ruleset.weight_with_u("amount", "exact", Decimal("0.0001"))
    terms = tuple(
        replace(t, weight_millibits=strong) if t.feature == "amount" else t
        for t in p.explanation.terms
    )
    return replace_proposal(sc.proposals, rescored(p, terms)), sc.engine_input, "amount_weight"


def _wrong_date_level(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    p = sc.proposal("exact")
    late = sc.ruleset.weight("date", "late_short")
    terms = tuple(
        replace(t, level="late_short", weight_millibits=late) if t.feature == "date" else t
        for t in p.explanation.terms
    )
    return replace_proposal(sc.proposals, rescored(p, terms)), sc.engine_input, "date_level"


def _prior_tampered(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    p = sc.proposal("lumped")
    terms = tuple(
        replace(t, weight_millibits=0) if t.feature == "prior" else t for t in p.explanation.terms
    )
    return replace_proposal(sc.proposals, rescored(p, terms)), sc.engine_input, "prior"


def _settles_flag_wrong(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    p = sc.proposal("inst")
    bad = replace(p, allocations=(replace(p.allocations[0], settles_item=True),))
    return replace_proposal(sc.proposals, bad), sc.engine_input, "allocation_settles"


def _direction_wrong(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    # The outflow is pointed at a receivable item.
    p = sc.proposal("bill")
    inv3 = sc.items["inv3"]
    bad = replace(p, allocations=(full(inv3),))
    return replace_proposal(sc.proposals, bad), sc.engine_input, "allocation_direction"


def _missing_item(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    p = sc.proposal("exact")
    bad = replace(p, allocations=(replace(p.allocations[0], item_id="item_does_not_exist"),))
    return replace_proposal(sc.proposals, bad), sc.engine_input, "allocation_item_exists"


def _settling_allocation_net_of_discount(
    sc: Scenario,
) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    # The discounted invoice "settled" by an allocation of open - discount, with the discount
    # line naming the item. A second reading of the same proposal, with a different effect on
    # the item's effective open balance: a settling allocation must carry the full open amount.
    p = sc.proposal("disc")
    a0 = p.allocations[0]
    bad = replace(p, allocations=(replace(a0, amount=a0.amount - p.adjustments[0].amount),))
    return replace_proposal(sc.proposals, bad), sc.engine_input, "allocation_settles"


def _adjustment_on_a_partial(sc: Scenario) -> tuple[tuple[Proposal, ...], EngineInput, str]:
    # An item-level adjustment on an item this proposal only partly pays.
    p = sc.proposal("inst")
    rule = sc.ruleset.adjustment_rule("early-payment-discount")
    adj = Adjustment(
        rule.kind,
        sc.ruleset.qualified_rule_id(rule.id),
        money("1.00"),
        rule.label,
        p.allocations[0].item_id,
    )
    bad = replace(p, adjustments=(adj,))
    return replace_proposal(sc.proposals, bad), sc.engine_input, "adjustment_item"


MUTATIONS: dict[str, Mutation] = {
    "settling allocation net of its discount": _settling_allocation_net_of_discount,
    "item adjustment on a partial allocation": _adjustment_on_a_partial,
    "amount off by one minor unit": _amount_off_by_one,
    "wrong currency": _wrong_currency,
    "stale item_version": _stale_item_version,
    "over-allocation across two proposals": _over_allocation,
    "transaction proposed twice": _txn_twice,
    "period-locked transaction": _period_locked,
    "adjustment over cap": _adjustment_over_cap,
    "writeoff on payable": _writeoff_on_payable,
    "unknown rule id": _unknown_rule,
    "tampered term weight": _tampered_term_weight,
    "score != sum of terms": _score_not_sum,
    "discount not per terms": _discount_off_terms,
    "inflated amount evidence": _amount_weight_inflated,
    "wrong date level": _wrong_date_level,
    "tampered prior": _prior_tampered,
    "partial marked as settling": _settles_flag_wrong,
    "direction mismatch": _direction_wrong,
    "unknown item": _missing_item,
}


@pytest.mark.parametrize("name", sorted(MUTATIONS))
def test_mutation_is_caught_by_its_check(name: str, sc: Scenario) -> None:
    proposals, data, expected = MUTATIONS[name](sc)
    failures = check(proposals, data, sc.ruleset)
    assert expected in {c for _, c in failures}, failures
    # The corruption is attributed to proposals that exist in the run.
    assert {pid for pid, _ in failures} <= {p.proposal_id for p in proposals}


@given(
    index=st.integers(min_value=0, max_value=5),
    delta=st.integers(min_value=-10_000_000, max_value=10_000_000).filter(lambda d: d != 0),
)
def test_any_allocation_amount_change_is_detected(index: int, delta: int, ruleset: Ruleset) -> None:
    sc = scenario(ruleset)
    p = sc.proposals[index]
    a0 = p.allocations[0]
    if a0.amount.minor + delta <= 0:
        delta = -a0.amount.minor  # zero allocation: still a corruption
    bad = replace(
        p,
        allocations=(replace(a0, amount=Money(a0.amount.minor + delta, "USD")), *p.allocations[1:]),
    )
    failures = check(replace_proposal(sc.proposals, bad), sc.engine_input, ruleset)
    assert any(pid == bad.proposal_id for pid, _ in failures)


# ============================================================================================
# Options-dependent checks
# ============================================================================================


def test_thresholds_apply_only_with_abstention(sc: Scenario) -> None:
    p = replace(sc.proposal("exact"), margin_millibits=10)
    p = replace(p, explanation=replace(p.explanation, margin_millibits=10))
    proposals = replace_proposal(sc.proposals, p)
    assert "margin_threshold" in {c for _, c in check(proposals, sc.engine_input, sc.ruleset)}
    without = check(proposals, sc.engine_input, sc.ruleset, PipelineOptions(abstention=False))
    assert not without


def test_one_to_one_mode_rejects_groups_and_partials(sc: Scenario) -> None:
    opts = PipelineOptions(mode=MatchMode.ONE_TO_ONE, abstention=False)
    failures = check(sc.proposals, sc.engine_input, sc.ruleset, opts)
    flagged = {pid for pid, c in failures if c == "mode"}
    assert flagged == {sc.proposal("lumped").proposal_id, sc.proposal("inst").proposal_id}


def test_explanation_score_must_agree(sc: Scenario) -> None:
    p = sc.proposal("exact")
    bad = replace(p, explanation=replace(p.explanation, score_millibits=p.score_millibits + 5))
    failures = check(replace_proposal(sc.proposals, bad), sc.engine_input, sc.ruleset)
    assert (bad.proposal_id, "score_explanation") in failures


def test_llm_evidence_above_cap_needs_its_clip(ruleset: Ruleset) -> None:
    sc = scenario(ruleset)
    no_thresholds = PipelineOptions(abstention=False)  # weaker evidence: below propose_min
    p = sc.proposal("lumped")
    llm = ruleset.weight("reference", "remittance_llm")  # two items: 2 x llm > cap
    terms = tuple(
        replace(t, level="remittance_llm", weight_millibits=llm) if t.feature == "reference" else t
        for t in p.explanation.terms
    )
    unclipped = rescored(p, terms)
    failures = check(
        replace_proposal(sc.proposals, unclipped), sc.engine_input, ruleset, no_thresholds
    )
    assert (unclipped.proposal_id, "llm_clip") in failures
    cap = ruleset.scoring.max_llm_evidence_millibits
    assert 2 * llm > cap
    clip = ScoreTerm("llm_cap", "clipped", cap - 2 * llm, "test")
    clipped = rescored(p, (*terms, clip))
    assert not check(
        replace_proposal(sc.proposals, clipped), sc.engine_input, ruleset, no_thresholds
    )


# ============================================================================================
# Quarantined duplicates and the amount population
# ============================================================================================


def _duplicate_scenario(ruleset: Ruleset) -> tuple[EngineInput, Proposal, str, Proposal]:
    """One invoice, a re-entered duplicate of it, and an exact payment of the original.

    Returns the input, the proposal scored with the full population, the duplicate's id and the
    proposal scored with the duplicate removed from the population."""
    party = counterparty("Harbor Stone Interiors")
    original = item(party, "640.00", doc_number="INV-777", issued=-12)
    duplicate = item(party, "640.00", doc_number="INV-777", issued=-10, external_id="dup")
    others = [
        item(party, f"{100 + 37 * n}.00", doc_number=f"INV-{900 + 11 * n}", issued=-12)
        for n in range(8)
    ]
    bank = txn("640.00", "ACH CREDIT HARBOR STONE INTERIORS INV-777")
    data = engine_input([bank], [original, duplicate, *others], [party])
    with_dup = build_proposal(ruleset, data, bank, PatternKind.ONE_TO_ONE, (full(original),))
    no_dup_data = replace(data, items=(original, *others))
    without_dup = build_proposal(
        ruleset, no_dup_data, bank, PatternKind.ONE_TO_ONE, (full(original),)
    )
    return data, with_dup, duplicate.item_id, without_dup


def test_quarantine_unknown_accepts_any_consistent_population(ruleset: Ruleset) -> None:
    data, with_dup, _, without_dup = _duplicate_scenario(ruleset)
    assert with_dup.score_millibits != without_dup.score_millibits
    assert not check([with_dup], data, ruleset)
    assert not check([without_dup], data, ruleset)


def test_quarantine_known_is_exact_and_forbids_use(ruleset: Ruleset) -> None:
    data, with_dup, dup_id, without_dup = _duplicate_scenario(ruleset)
    assert not check([without_dup], data, ruleset, quarantined_item_ids={dup_id})
    failures = check([with_dup], data, ruleset, quarantined_item_ids={dup_id})
    assert {c for _, c in failures} == {"amount_weight"}
    dup = next(i for i in data.items if i.item_id == dup_id)
    using_dup = replace(without_dup, allocations=(full(dup),))
    checks = {c for _, c in check([using_dup], data, ruleset, quarantined_item_ids={dup_id})}
    assert "allocation_quarantined" in checks


def test_amount_check_is_exact_without_possible_duplicates(sc: Scenario) -> None:
    p = sc.proposal("exact")
    for delta in (-1, 1):
        terms = tuple(
            replace(t, weight_millibits=t.weight_millibits + delta) if t.feature == "amount" else t
            for t in p.explanation.terms
        )
        bad = rescored(p, terms)
        failures = check(replace_proposal(sc.proposals, bad), sc.engine_input, sc.ruleset)
        assert (bad.proposal_id, "amount_weight") in failures


# ============================================================================================
# Re-derived formulas against hand values
# ============================================================================================


def test_single_item_u_hand_value() -> None:
    # Amounts within +/-5 of 100: 96, 100, 105 -> (3 + 1) / (6 + 1).
    with localcontext() as ctx:
        ctx.prec = 50
        expected = Decimal(4) / Decimal(7)
    assert single_item_amount_u((50, 96, 100, 105, 106, 300), 100, 5) == expected


def test_group_u_hand_value() -> None:
    # p = (0 + 1) / 100; three candidates, pairs C(3, 2) = 3: u = 1 - 0.99^3 = 0.029701.
    u = group_amount_u(2, 0, 100, 3, Decimal("0.5"))
    with localcontext() as ctx:
        ctx.prec = 30
        assert +u == Decimal("0.029701")
    assert group_amount_u(2, 0, 100, 3, Decimal("0.02")) == Decimal("0.02")  # capped
    assert group_amount_u(3, 999, 10, 5, Decimal("0.5")) == Decimal("0.5")  # p_k = 1


def test_group_u_rejects_invalid_arguments() -> None:
    with pytest.raises(ValueError, match="two or more"):
        group_amount_u(1, 0, 10, 3, Decimal("0.5"))
    with pytest.raises(ValueError, match="candidates"):
        group_amount_u(3, 0, 10, 2, Decimal("0.5"))


def test_adjustment_caps_hand_values(ruleset: Ruleset) -> None:
    registry = ruleset.currency_registry
    fee = ruleset.adjustment_rule("card-processor-fee")
    assert adjustment_cap_minor(fee, "USD", 194_000, registry) == 7_760  # 4% of 1940.00
    assert adjustment_cap_minor(fee, "USD", 10_000_000, registry) == 25_000  # 250.00 absolute
    assert adjustment_cap_minor(fee, "JPY", 10_000, registry) is None  # no cap for JPY
    wire = ruleset.adjustment_rule("wire-fee-in")
    assert adjustment_cap_minor(wire, "USD", 1, registry) == 5_000  # no rate cap


def test_adjustment_kind_must_match_rule(sc: Scenario) -> None:
    p = sc.proposal("fee")
    adj = replace(p.adjustments[0], kind=AdjustmentKind.SHORT_PAY_WRITEOFF)
    bad = replace(p, adjustments=(adj,))
    checks = {c for _, c in check(replace_proposal(sc.proposals, bad), sc.engine_input, sc.ruleset)}
    assert "adjustment_rule_kind" in checks


def test_description_rule_must_match(sc: Scenario) -> None:
    # The card-processor fee rule applies only to processor deposits.
    old = sc.txns["fee"]
    plain = txn("1940.00", "ACH CREDIT CEDAR RIDGE BUILDERS INV-5005", external_id="plain")
    data = replace(
        sc.engine_input,
        transactions=(
            *tuple(t for t in sc.engine_input.transactions if t.txn_id != old.txn_id),
            plain,
        ),
    )
    p = sc.proposal("fee")
    bad = build_proposal(
        sc.ruleset,
        data,
        plain,
        PatternKind.ONE_TO_ONE,
        p.allocations,
        adjustments=p.adjustments,
        window=7760,
    )
    proposals = (*tuple(x for x in sc.proposals if x.txn_id != old.txn_id), bad)
    checks = {c for _, c in check(proposals, data, sc.ruleset)}
    assert "adjustment_description" in checks
