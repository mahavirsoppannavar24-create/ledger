"""Pattern enumeration: balance identity, score integrity, look-elsewhere amount evidence,
limits, modes."""

from __future__ import annotations

from decimal import Decimal, localcontext

import pytest
from hypothesis import given
from hypothesis import strategies as st

from engine.evidence.evidence_kit import (
    Scenario,
    context,
    nitem,
    ntxn,
    ref,
    resolution,
    scenarios,
    with_adjustments,
    with_rules,
)
from ledger.canonical import content_id
from ledger.config.ruleset import Ruleset, fs_weight_millibits
from ledger.contracts.engine import (
    BlockingKey,
    CandidateGraph,
    MatchContext,
    MatchMode,
    NormalizedItem,
    NormalizedTxn,
    Pattern,
    PipelineOptions,
    TxnPatterns,
)
from ledger.domain import (
    AdjustmentKind,
    Counterparty,
    CounterpartyRole,
    Direction,
    EvidenceSource,
    PatternKind,
    PaymentTerms,
    adjustment_sign,
)
from ledger.engine.candidates import build_candidate_generator
from ledger.engine.patterns import (
    build_pattern_enumerator,
    group_u,
    installment_level,
    single_item_u,
    spread_r,
)
from ledger.engine.scoring import build_edge_scorer
from testkit.builders import counterparty, example_ruleset, item, txn

ACME = counterparty("Acme Corp")
OTHER = counterparty("Other Ltd")
PAPER = counterparty("Paper Supply", role=CounterpartyRole.VENDOR)
TWO_TEN = PaymentTerms(discount_rate=Decimal("0.02"), discount_days=10, net_days=30)
FULL = PipelineOptions()
ONE_TO_ONE = PipelineOptions(mode=MatchMode.ONE_TO_ONE)


def enumerate_all(
    ruleset: Ruleset, ctx: MatchContext, options: PipelineOptions = FULL
) -> tuple[CandidateGraph, dict[str, TxnPatterns]]:
    graph = build_candidate_generator(ruleset, options).generate(ctx)
    scorer = build_edge_scorer(ruleset, options)
    enumerator = build_pattern_enumerator(ruleset, options)
    out: dict[str, TxnPatterns] = {}
    for comp in graph.components:
        patterns = enumerator.enumerate(comp, scorer.score(comp, ctx), ctx)
        assert patterns.component_id == comp.component_id
        assert set(patterns.by_txn) == set(comp.txn_ids)
        out.update(patterns.by_txn)
    return graph, out


def single(
    ruleset: Ruleset,
    t: NormalizedTxn,
    items: list[NormalizedItem],
    parties: list[Counterparty],
    *,
    matches: list[tuple[Counterparty, str]] | None = None,
    options: PipelineOptions = FULL,
) -> TxnPatterns:
    ctx = context(ruleset, [t], items, resolution(parties, {t.txn_id: matches or []}), options)
    _, by_txn = enumerate_all(ruleset, ctx, options)
    return by_txn[t.txn_id]


def alloc_map(p: Pattern) -> dict[str, tuple[int, bool]]:
    return {a.item_id: (a.amount.minor, a.settles_item) for a in p.allocations}


def amount_term(p: Pattern):  # type: ignore[no-untyped-def]
    (term,) = [t for t in p.terms if t.feature == "amount"]
    return term


# --------------------------------------------------------------------------------------------
# Invariants (property-based)
# --------------------------------------------------------------------------------------------


def check_pattern(
    p: Pattern,
    ctx: MatchContext,
    graph: CandidateGraph,
    ruleset: Ruleset,
    *,
    offered: bool = True,
) -> None:
    bank = ctx.txns[p.txn_id].txn
    direction = Direction.of_amount(bank.amount)
    allocated = sum(a.amount.minor for a in p.allocations)
    signed = sum(adjustment_sign(a.kind, direction) * a.amount.minor for a in p.adjustments)
    assert allocated == abs(bank.amount.minor) + signed, "balance identity"
    assert p.score_millibits == sum(t.weight_millibits for t in p.terms)
    assert (p.score_millibits > 0) == offered
    assert p.pattern_id == content_id("pat", p.txn_id, p.allocations, p.adjustments)
    assert [a.item_id for a in p.allocations] == sorted(a.item_id for a in p.allocations)
    assert len(p.allocations) <= ruleset.patterns.max_group_size
    edges = {e.item_id: e for c in graph.components for e in c.edges if e.txn_id == p.txn_id}
    for a in p.allocations:
        open_minor = ctx.items[a.item_id].item.open_amount.minor
        assert a.amount.currency == bank.amount.currency
        assert 0 < a.amount.minor <= open_minor
        assert a.settles_item == (a.amount.minor == open_minor)
        assert a.item_version == ctx.items[a.item_id].item.version
        assert a.item_id in edges
        if len(p.allocations) > 1:
            assert edges[a.item_id].keys & {BlockingKey.REFERENCE, BlockingKey.ENTITY}
    partial = [a for a in p.allocations if not a.settles_item]
    expected_kind = {
        (1, 0): PatternKind.ONE_TO_ONE,
        (1, 1): PatternKind.PARTIAL,
    }.get((len(p.allocations), len(partial)))
    if expected_kind is None:
        expected_kind = (
            PatternKind.ONE_TO_MANY if not partial else PatternKind.ONE_TO_MANY_WITH_PARTIAL
        )
    assert p.kind is expected_kind
    assert len(partial) <= 1
    if partial:
        assert not p.adjustments
        assert all(edges[a.item_id].strong for a in partial)
        if p.kind is PatternKind.ONE_TO_MANY_WITH_PARTIAL:
            assert all(BlockingKey.REFERENCE in edges[a.item_id].keys for a in p.allocations)
    assert len(p.adjustments) <= 1
    for adj in p.adjustments:
        rule = ruleset.adjustment_rule(adj.rule_id.rsplit("/", 1)[1])
        assert direction in rule.directions and rule.kind is adj.kind
    features = [t.feature for t in p.terms]
    assert features.count("prior") == 1 and features.count("amount") == 1
    assert features.count("group_size") == 1 and features.count("adjustment") == len(p.adjustments)
    assert sum(f in ("reference", "date", "memo") for f in features) == 3 * len(p.allocations)
    clusters = {ctx.cluster_of_item(a.item_id) for a in p.allocations}
    assert features.count("entity") == len(clusters)


@given(scenarios())
def test_every_pattern_balances_and_scores_add_up(scenario: Scenario) -> None:
    ruleset = example_ruleset_cached()
    ctx = scenario.ctx(ruleset)
    graph, by_txn = enumerate_all(ruleset, ctx)
    for tp in by_txn.values():
        assert list(tp.patterns) == sorted(
            tp.patterns, key=lambda p: (-p.score_millibits, p.pattern_id)
        )
        assert len({p.pattern_id for p in tp.patterns}) == len(tp.patterns)
        assert len(tp.patterns) <= ruleset.patterns.max_patterns_per_transaction
        assert sorted(tp.feasible_counts) == list(range(1, ruleset.patterns.max_group_size + 1))
        for p in tp.patterns:
            assert p.txn_id == tp.txn_id
            check_pattern(p, ctx, graph, ruleset)
        below = tp.near_misses
        assert list(below) == sorted(below, key=lambda p: (-p.score_millibits, p.pattern_id))
        assert len(below) <= max(2, ruleset.classification.max_alternatives)
        assert not {p.pattern_id for p in below} & {p.pattern_id for p in tp.patterns}
        for p in below:
            assert p.txn_id == tp.txn_id
            check_pattern(p, ctx, graph, ruleset, offered=False)


@given(scenarios())
def test_one_to_one_mode_emits_only_single_full_settlements(scenario: Scenario) -> None:
    ruleset = example_ruleset_cached()
    ctx = scenario.ctx(ruleset, ONE_TO_ONE)
    graph, by_txn = enumerate_all(ruleset, ctx, ONE_TO_ONE)
    for tp in by_txn.values():
        assert list(tp.feasible_counts) == [1]
        for p in tp.patterns:
            assert p.kind is PatternKind.ONE_TO_ONE
            assert len(p.allocations) == 1 and p.allocations[0].settles_item
            check_pattern(p, ctx, graph, ruleset)
        for p in tp.near_misses:
            assert p.kind is PatternKind.ONE_TO_ONE
            check_pattern(p, ctx, graph, ruleset, offered=False)


@given(scenarios())
def test_patterns_are_invariant_to_input_order(scenario: Scenario) -> None:
    ruleset = example_ruleset_cached()
    _, forward = enumerate_all(ruleset, scenario.ctx(ruleset))
    _, backward = enumerate_all(ruleset, scenario.reversed_ctx(ruleset))
    assert forward == backward


_CACHED: list[Ruleset] = []


def example_ruleset_cached() -> Ruleset:
    if not _CACHED:
        _CACHED.append(example_ruleset())
    return _CACHED[0]


# --------------------------------------------------------------------------------------------
# Hand-computed cases
# --------------------------------------------------------------------------------------------


def test_exact_reference_match_and_its_amount_term(ruleset: Ruleset) -> None:
    inv = item(ACME, "1250.00", doc_number="INV-1001")
    noise = [item(OTHER, f"{100 + n}.00", external_id=f"n{n}") for n in range(9)]
    t = ntxn(txn("1250.00", "ACH CREDIT ACME"), refs=[ref("INV-1001")], payer="ACME")
    tp = single(
        ruleset,
        t,
        [nitem(inv)] + [nitem(i) for i in noise],
        [ACME, OTHER],
        matches=[(ACME, "alias_exact")],
    )
    best = tp.patterns[0]
    assert best.kind is PatternKind.ONE_TO_ONE
    assert alloc_map(best) == {inv.item_id: (125000, True)}
    term = amount_term(best)
    assert term.level == "exact"
    assert term.u == single_item_u(1, 10)  # (1 + 1) / (10 + 1)
    assert term.weight_millibits == fs_weight_millibits(Decimal("0.80"), single_item_u(1, 10))
    assert not tp.overflow


def test_consolidated_payment(ruleset: Ruleset) -> None:
    a = item(ACME, "400.00", doc_number="INV-1")
    b = item(ACME, "850.00", doc_number="INV-2")
    t = ntxn(txn("1250.00", "ACH CREDIT ACME"), refs=[ref("INV-1"), ref("INV-2")], payer="ACME")
    tp = single(ruleset, t, [nitem(a), nitem(b)], [ACME], matches=[(ACME, "strong")])
    groups = [p for p in tp.patterns if p.kind is PatternKind.ONE_TO_MANY]
    assert [alloc_map(p) for p in groups] == [{a.item_id: (40000, True), b.item_id: (85000, True)}]
    group = groups[0]
    assert [t.weight_millibits for t in group.terms if t.feature == "group_size"] == [
        ruleset.group_size_penalty_millibits(2)
    ]
    assert sum(t.feature == "entity" for t in group.terms) == 1  # one cluster, counted once
    assert sum(t.feature == "reference" for t in group.terms) == 2  # per item


def test_entity_edges_are_searched_for_groups(ruleset: Ruleset) -> None:
    a = item(ACME, "400.00", doc_number="INV-1")
    b = item(ACME, "850.00", doc_number="INV-2")
    t = ntxn(txn("1250.00", "ACH CREDIT ACME"), payer="ACME")
    # With only a name match and a two-item candidate set (R_2 = 1, so the amount is no
    # evidence at all) no pair can score above 0, nor even reach suggest_min: the bound says so
    # before any search, and nothing is enumerated or flagged.
    tp = single(ruleset, t, [nitem(a), nitem(b)], [ACME], matches=[(ACME, "strong")])
    assert tp.feasible_counts[2] == 0 and not tp.overflow
    assert tp.patterns == ()
    # With a suggestion floor low enough to show it, the pair is found and kept as a near miss.
    shown = with_rules(ruleset, classification={"suggest_min_millibits": -20000})
    tp = single(shown, t, [nitem(a), nitem(b)], [ACME], matches=[(ACME, "strong")])
    assert tp.feasible_counts[2] == 1
    assert tp.patterns == ()
    assert {a.item_id for p in tp.near_misses for a in p.allocations} >= {a.item_id, b.item_id}


def test_installments_and_partials(ruleset: Ruleset) -> None:
    inv = item(ACME, "1200.00", doc_number="INV-7")
    for amount, level in (("300.00", "partial_equal_installment"), ("250.00", "partial_other")):
        t = ntxn(txn(amount, "ACH"), refs=[ref("INV-7")])
        tp = single(ruleset, t, [nitem(inv)], [ACME])
        (partial,) = [p for p in tp.patterns if p.kind is PatternKind.PARTIAL]
        assert alloc_map(partial) == {inv.item_id: (int(Decimal(amount) * 100), False)}
        assert amount_term(partial).level == level
        assert amount_term(partial).weight_millibits == ruleset.weight("amount", level)
    # A payment equal to the open balance is a full settlement, never a partial.
    t = ntxn(txn("1200.00", "ACH"), refs=[ref("INV-7")])
    tp = single(ruleset, t, [nitem(inv)], [ACME])
    assert [p.kind for p in tp.patterns] == [PatternKind.ONE_TO_ONE]
    assert installment_level(120000, 30000, 12) == "partial_equal_installment"
    assert installment_level(120000, 120000, 12) == "partial_other"
    assert installment_level(120000, 1000, 12) == "partial_other"  # 120 installments > 12


def test_partials_need_strong_edges(ruleset: Ruleset) -> None:
    inv = item(ACME, "1200.00", doc_number="INV-7", memo=None)
    t = ntxn(txn("300.00", "ACH"), payer="ACME", memo=("UNIT", "4B"))
    inv_n = nitem(inv, memo=("UNIT", "4B"))
    weak = single(ruleset, t, [inv_n], [ACME], matches=[(ACME, "good")])
    assert not [p for p in weak.patterns if p.kind is PatternKind.PARTIAL]
    strong = single(ruleset, t, [inv_n], [ACME], matches=[(ACME, "alias_exact")])
    assert [p.kind for p in strong.patterns] == [PatternKind.PARTIAL]


def test_consolidated_with_one_partial(ruleset: Ruleset) -> None:
    a = item(ACME, "500.00", doc_number="INV-A1")
    b = item(ACME, "800.00", doc_number="INV-B2")
    t = ntxn(txn("900.00", "ACH"), refs=[ref("INV-A1"), ref("INV-B2")])
    tp = single(ruleset, t, [nitem(a), nitem(b)], [ACME])
    mixed = sorted(
        (alloc_map(p) for p in tp.patterns if p.kind is PatternKind.ONE_TO_MANY_WITH_PARTIAL),
        key=lambda m: sorted(m.items()),
    )
    assert {a.item_id: (50000, True), b.item_id: (40000, False)} in mixed
    assert {a.item_id: (10000, False), b.item_id: (80000, True)} in mixed


def test_discount_pattern_carries_rule_band_and_penalty(ruleset: Ruleset) -> None:
    inv = item(ACME, "1000.00", doc_number="INV-9", issued=-5, terms=TWO_TEN)
    noise = [item(OTHER, f"{5000 + 10 * n}.00", external_id=f"n{n}") for n in range(30)]
    t = ntxn(txn("980.00", "ACH"), refs=[ref("INV-9")])
    tp = single(ruleset, t, [nitem(inv)] + [nitem(i) for i in noise], [ACME, OTHER])
    best = tp.patterns[0]
    (adj,) = best.adjustments
    assert adj.kind is AdjustmentKind.EARLY_PAYMENT_DISCOUNT and adj.item_id == inv.item_id
    assert amount_term(best).level == "within_rule"
    assert "+/-4900" in amount_term(best).detail  # cap: 5% of 980.00
    assert amount_term(best).u == single_item_u(1, 31)
    # The rule explains the shortfall, so no competing part-payment reading is enumerated.
    assert [p.kind for p in tp.patterns] == [PatternKind.ONE_TO_ONE]
    (penalty,) = [x for x in best.terms if x.feature == "adjustment"]
    assert (
        penalty.weight_millibits
        == -ruleset.adjustment_rule("early-payment-discount").penalty_millibits
    )


def test_overpayment_and_payable_fee_on_top(ruleset: Ruleset) -> None:
    inv = item(ACME, "1000.00", doc_number="INV-9")
    t = ntxn(txn("1050.00", "ACH"), refs=[ref("INV-9")], payer="ACME")
    tp = single(ruleset, t, [nitem(inv)], [ACME], matches=[(ACME, "alias_exact")])
    assert tp.patterns[0].adjustments[0].kind is AdjustmentKind.OVERPAYMENT
    bill = item(PAPER, "1000.00", doc_number="B-9")
    t = ntxn(txn("-1025.00", "WIRE OUT"), refs=[ref("B-9")], payer="PAPER")
    tp = single(ruleset, t, [nitem(bill)], [PAPER], matches=[(PAPER, "alias_exact")])
    (adj,) = tp.patterns[0].adjustments
    assert adj.kind is AdjustmentKind.BANK_FEE and adj.rule_id.endswith("/wire-fee-out")


def test_llm_evidence_is_clipped_visibly(ruleset: Ruleset) -> None:
    rs = with_rules(ruleset, scoring={"max_llm_evidence_millibits": 1000})
    inv = item(ACME, "1000.00", doc_number="INV-9")
    t = ntxn(
        txn("1000.00", "ACH"), refs=[ref("INV-9", EvidenceSource.LLM_INTERPRETED)], payer="ACME"
    )
    best = single(rs, t, [nitem(inv)], [ACME], matches=[(ACME, "alias_exact")]).patterns[0]
    llm_weight = rs.weight("reference", "remittance_llm")
    (clip,) = [x for x in best.terms if x.feature == "llm_cap"]
    assert clip.weight_millibits == 1000 - llm_weight
    assert best.score_millibits == sum(x.weight_millibits for x in best.terms)


def test_credit_items_only_settle_alone(ruleset: Ruleset) -> None:
    from ledger.domain import ItemKind

    credit = item(
        ACME, "300.00", doc_number="CM-1", kind=ItemKind.CREDIT_MEMO, direction=Direction.PAYABLE
    )
    bill = item(ACME, "700.00", doc_number="CM-2", direction=Direction.PAYABLE)
    t = ntxn(txn("-1000.00", "ACH"), refs=[ref("CM-1"), ref("CM-2")], payer="ACME")
    tp = single(ruleset, t, [nitem(credit), nitem(bill)], [ACME], matches=[(ACME, "alias_exact")])
    assert all(credit.item_id not in alloc_map(p) or len(p.allocations) == 1 for p in tp.patterns)
    assert tp.feasible_counts[2] == 0  # 300 + 700 = 1000, but credits are not grouped


def test_unselectable_subsets_do_not_overflow(ruleset: Ruleset) -> None:
    # Regression (algorithm 4): C(20, 5) = 15504 subsets of identical charges reach 500.00, far
    # more than max_patterns_per_transaction. None of them can score above 0 (identical amounts
    # carry no amount evidence and nothing else singles a subset out), so the selection problem
    # is complete although the subsets were not listed: the transaction is not overflowed and
    # claims nothing, and other payments of this payer are not held back.
    rent = [item(ACME, "100.00", external_id=f"r{n:02d}") for n in range(20)]
    t = ntxn(txn("500.00", "ACH"), payer="ACME")
    items = [nitem(i) for i in rent]
    tp = single(ruleset, t, items, [ACME], matches=[(ACME, "strong")])
    assert not tp.overflow and tp.patterns == ()
    assert tp.claimable_item_ids == frozenset()


def test_limits_set_overflow_deterministically(ruleset: Ruleset) -> None:
    # A prior high enough to make every subset positive: C(16, 4) = 1820 positive patterns
    # exceed the per-transaction limit, so the list is cut and every candidate is claimable.
    eager = with_rules(ruleset, scoring={"prior_match_probability": Decimal("0.999999")})
    rent = [item(ACME, "100.00", external_id=f"r{n:02d}") for n in range(16)]
    t = ntxn(txn("400.00", "ACH"), payer="ACME")
    items = [nitem(i) for i in rent]
    many = single(eager, t, items, [ACME], matches=[(ACME, "strong")])
    assert many.overflow
    assert len(many.patterns) == eager.patterns.max_patterns_per_transaction
    assert many.claimable_item_ids == frozenset(i.item_id for i in items)
    tiny = with_rules(eager, patterns={"max_search_nodes_per_transaction": 5})
    runs = [single(tiny, t, items, [ACME], matches=[(ACME, "strong")]) for _ in range(2)]
    assert runs[0].overflow and runs[0] == runs[1]
    assert runs[0].nodes_explored <= 5 + len(items)


def test_group_bounds_are_admissible_and_prune_nothing_selectable(
    ruleset: Ruleset, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every positive pattern found with the bound-guided search is also found by a search with
    # no pruning at all (all sizes, all items), and no pattern the unpruned search scores above
    # 0 is missing: pruning only ever removes subsets that cannot score > 0.
    from ledger.engine import patterns as patterns_module

    a = item(ACME, "400.00", doc_number="INV-1")
    b = item(ACME, "850.00", doc_number="INV-2")
    c = item(ACME, "300.00", doc_number="INV-3")
    d = item(ACME, "550.00", doc_number="INV-4")
    noise = [item(ACME, f"{101 + 37 * n}.13", external_id=f"z{n}") for n in range(8)]
    t = ntxn(txn("1250.00", "ACH"), refs=[ref("INV-1"), ref("INV-2")], payer="ACME")
    pool = [nitem(x) for x in (a, b, c, d, *noise)]
    guided = single(ruleset, t, pool, [ACME], matches=[(ACME, "strong")])
    monkeypatch.setattr(patterns_module._Bounds, "size", lambda self, k: 1)
    monkeypatch.setattr(patterns_module._Bounds, "forced", lambda self, item, k: 1)
    exhaustive = single(ruleset, t, pool, [ACME], matches=[(ACME, "strong")])
    assert guided.patterns == exhaustive.patterns
    assert guided.patterns  # {INV-1, INV-2} with both references is selectable


def test_no_pattern_when_nothing_fits(ruleset: Ruleset) -> None:
    inv = item(ACME, "1000.00", doc_number="INV-9")
    t = ntxn(txn("10.00", "ACH"), payer="ACME")  # entity edge, amount far off
    tp = single(ruleset, t, [nitem(inv)], [ACME], matches=[(ACME, "good")])
    assert tp.patterns == () and not tp.overflow
    assert tp.feasible_counts[1] == 0
    assert tp.near_misses == ()  # nothing was enumerated, so nothing was near


def test_rent_payment_without_reference_keeps_both_charges_as_near_misses(
    ruleset: Ruleset,
) -> None:
    # Two identical monthly charges of one tenant; the payment names the tenant and cites
    # nothing. Under the default rule set neither reading beats leaving the payment unmatched
    # (no reference, 1% prior, an amount every charge shares), but both are kept, scored.
    tenant = counterparty("Birch Hollow Studio LLC")
    february = item(tenant, "1450.00", issued=-31, external_id="R-4B-02")
    march = item(tenant, "1450.00", issued=-1, external_id="R-4B-03")
    t = ntxn(txn("1450.00", "ZELLE FROM BIRCH HOLLOW STUDIO", booked=1), payer="BIRCH HOLLOW")
    tp = single(ruleset, t, [nitem(february), nitem(march)], [tenant], matches=[(tenant, "strong")])
    assert tp.patterns == ()
    below = tp.near_misses
    assert [alloc_map(p) for p in below] == [
        {march.item_id: (145000, True)},  # paid within terms
        {february.item_id: (145000, True)},  # one day late
    ]
    assert all(p.score_millibits <= 0 for p in below)
    assert all(p.score_millibits == sum(x.weight_millibits for x in p.terms) for p in below)
    # The two readings differ only by the date term: too close to call by the rule set's own
    # margin threshold.
    gap = below[0].score_millibits - below[1].score_millibits
    assert gap == ruleset.weight("date", "within_terms") - ruleset.weight("date", "late_short")
    assert 0 < gap < ruleset.classification.margin_min_millibits


def test_netted_processor_fee_without_reference_is_a_near_miss(ruleset: Ruleset) -> None:
    party = counterparty("Pine Point Properties Inc")
    invoice = item(party, "4621.83", doc_number="INV-100075", issued=-12)
    noise = [item(OTHER, f"{3000 + 37 * n}.00", external_id=f"n{n}") for n in range(40)]
    t = ntxn(
        txn("4487.50", "STRIPE TRANSFER PINE POINT PROPERTIES INC", booked=2),
        payer="PINE POINT PROPERTIES",
    )
    tp = single(
        ruleset,
        t,
        [nitem(invoice)] + [nitem(i) for i in noise],
        [party, OTHER],
        matches=[(party, "strong")],
    )
    assert tp.patterns == ()
    best = tp.near_misses[0]
    assert alloc_map(best) == {invoice.item_id: (462183, True)}
    (fee,) = best.adjustments
    assert fee.kind is AdjustmentKind.BANK_FEE and fee.amount.minor == 13433
    assert fee.rule_id.endswith("/card-processor-fee")
    assert amount_term(best).level == "within_rule"
    assert best.score_millibits <= 0


def test_near_misses_default_to_empty() -> None:
    plain = TxnPatterns("txn_x", (), False, {}, 0)
    assert plain.near_misses == ()


def test_exponent_zero_three_and_int64_amounts(ruleset: Ruleset) -> None:
    for amount, currency in (("125000", "JPY"), ("12.345", "KWD"), ("92233720368547758.07", "USD")):
        inv = item(ACME, amount, doc_number="INV-1", currency=currency)
        t = ntxn(txn(amount, "ACH", currency=currency), refs=[ref("INV-1")])
        best = single(ruleset, t, [nitem(inv)], [ACME]).patterns[0]
        assert best.allocations[0].amount == inv.open_amount
        assert best.adjustments == ()


# --------------------------------------------------------------------------------------------
# Look-elsewhere correction
# --------------------------------------------------------------------------------------------


@given(
    window=st.integers(0, 5000),
    spread=st.integers(1, 10**12),
    n=st.integers(1, 40),
    k=st.integers(1, 8),
    more=st.integers(0, 10),
    wider=st.integers(0, 5000),
)
def test_group_u_is_monotone_and_bounded(*, window, spread, n, k, more, wider) -> None:  # type: ignore[no-untyped-def]
    if k > n:
        return
    u = group_u(window, spread, n, k)
    with localcontext() as dctx:
        dctx.prec = 50
        p = min(Decimal(1), Decimal(window + 1) / Decimal(spread))
    assert p <= u <= 1
    assert group_u(window, spread, n + more, k) >= u  # more subsets searched -> more chance
    assert group_u(window + wider, spread, n, k) >= u  # wider window -> more chance


@given(count=st.integers(0, 500), extra=st.integers(0, 500), n=st.integers(500, 5000))
def test_single_item_u_grows_with_matches_in_window(*, count, extra, n) -> None:  # type: ignore[no-untyped-def]
    assert single_item_u(count + extra, n) >= single_item_u(count, n)
    assert 0 < single_item_u(count, n) <= 1


def test_wider_rule_band_means_weaker_amount_evidence(ruleset: Ruleset) -> None:
    amounts = [n * 1000 for n in range(1, 30)]
    exact = group_u(0, spread_r(amounts, 2), len(amounts), 2)
    banded = group_u(5000, spread_r(amounts, 2), len(amounts), 2)
    assert banded > exact


def test_rent_roll_gives_weak_amount_evidence(ruleset: Ruleset) -> None:
    tenants = [counterparty(f"Tenant {n}") for n in range(50)]
    rents = [item(tp, "1500.00", external_id=f"rent{n}") for n, tp in enumerate(tenants)]
    t = ntxn(txn("1500.00", "DEPOSIT"))
    tp = single(ruleset, t, [nitem(r) for r in rents], tenants)
    assert tp.patterns == ()  # identical amounts and no other evidence: nothing to propose
    rs = with_rules(ruleset, scoring={"prior_match_probability": Decimal("0.99")})
    tp = single(rs, t, [nitem(r) for r in rents], tenants)
    bound = fs_weight_millibits(Decimal("0.80"), Decimal("0.50"))  # u capped at the rule set's u
    assert all(amount_term(p).weight_millibits <= bound < 700 for p in tp.patterns)
    assert tp.patterns


def test_unique_amount_in_large_population_is_strong_evidence(ruleset: Ruleset) -> None:
    pop = [item(OTHER, f"{1000 + n}.37", external_id=f"p{n}") for n in range(400)]
    target = item(ACME, "777.77", doc_number="INV-77")
    t = ntxn(txn("777.77", "ACH"), refs=[ref("INV-77")])
    best = single(ruleset, t, [nitem(target)] + [nitem(i) for i in pop], [ACME, OTHER]).patterns[0]
    assert amount_term(best).weight_millibits > 7000  # log2(0.8 * 401 / 2) ~ 7.3 bits


def test_lumped_coincidence_is_discounted_by_candidate_count(ruleset: Ruleset) -> None:
    # No adjustment rules: the window is exactly the bank amount. Noise amounts end in .01, so
    # no subset containing noise reaches 1250.00 and {a, b} is the only feasible group; the
    # noise only widens the set of subsets that *could* have matched by coincidence.
    rs = with_adjustments(ruleset, [])

    def group_weight(noise_count: int) -> int:
        a = item(ACME, "400.00", doc_number="INV-1")
        b = item(ACME, "850.00", doc_number="INV-2")
        c = item(ACME, "845.01", doc_number="INV-3")
        noise = [item(ACME, f"{401 + 26 * n}.01", external_id=f"z{n}") for n in range(noise_count)]
        t = ntxn(txn("1250.00", "ACH"), refs=[ref("INV-1"), ref("INV-2")], payer="ACME")
        tp = single(rs, t, [nitem(x) for x in (a, b, c, *noise)], [ACME], matches=[(ACME, "weak")])
        assert tp.feasible_counts[2] == 1 and not tp.overflow
        (pattern,) = [p for p in tp.patterns if set(alloc_map(p)) == {a.item_id, b.item_id}]
        return int(amount_term(pattern).weight_millibits)

    few, many = group_weight(0), group_weight(17)
    assert many < few
