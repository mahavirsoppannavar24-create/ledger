"""Candidate graph: eligibility, blocking keys against brute force, caps, components."""

from __future__ import annotations

from collections import Counter
from datetime import timedelta

from hypothesis import given

from engine.evidence.evidence_kit import (
    Scenario,
    context,
    nitem,
    ntxn,
    ref,
    resolution,
    scenarios,
    with_rules,
)
from ledger.canonical import content_id
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    BlockingKey,
    CandidateGraph,
    MatchContext,
    NormalizedItem,
    NormalizedTxn,
    PipelineOptions,
)
from ledger.domain import Counterparty, Direction, ExceptionKind, OpenItem
from ledger.engine import reconcile
from ledger.engine.adjustments import envelope
from ledger.engine.candidates import build_candidate_generator
from ledger.engine.registry import DEFAULT_FACTORIES, resolve_factory
from testkit.builders import counterparty, engine_input, example_ruleset, item, txn

UNCAPPED = with_rules(
    example_ruleset(),
    candidates={
        "max_candidates_per_transaction": 10_000,
        "max_component_transactions": 10_000,
        "max_component_edges": 10_000,
    },
)
WIDE_WINDOWS = with_rules(
    UNCAPPED,
    candidates={
        "receivable_window": {"days_before_issue": 10_000, "days_after_due": 10_000},
        "payable_window": {"days_before_issue": 10_000, "days_after_due": 10_000},
    },
)


# --------------------------------------------------------------------------------------------
# Independent restatement of candidate eligibility (pairwise, no indexes)
# --------------------------------------------------------------------------------------------


def _digits(text: str) -> str:
    out = ""
    for ch in reversed(text):
        if not ch.isascii() or not ch.isdigit():
            break
        out = ch + out
    return out


def _reference_key(t: NormalizedTxn, i: NormalizedItem) -> bool:
    item_refs = {r.canonical for r in i.refs} | ({i.doc_ref} if i.doc_ref else set())
    for token in t.refs:
        if token.canonical in item_refs:
            return True
        for other in item_refs:
            a, b = _digits(token.canonical), _digits(other)
            short, long = sorted((a, b), key=len)
            if len(short) >= 4 and long.endswith(short):
                return True
    return False


def expected_keys(
    t: NormalizedTxn, i: NormalizedItem, ctx: MatchContext, ruleset: Ruleset
) -> frozenset[BlockingKey] | None:
    amount = t.txn.amount
    if amount.currency != i.item.open_amount.currency:
        return None
    if (amount.minor > 0) != (i.item.direction is Direction.RECEIVABLE):
        return None
    rules = ruleset.candidates
    window = (
        rules.receivable_window
        if i.item.direction is Direction.RECEIVABLE
        else rules.payable_window
    )
    due = i.item.due_date or i.item.issue_date + timedelta(days=rules.default_net_days)
    first = i.item.issue_date - timedelta(days=window.days_before_issue)
    last = due + timedelta(days=window.days_after_due)
    if not first <= t.txn.booked_date <= last:
        return None
    keys: set[BlockingKey] = set()
    if _reference_key(t, i):
        keys.add(BlockingKey.REFERENCE)
    clusters = {m.cluster_id for m in ctx.resolution.txn_matches.get(t.txn_id, ())}
    if ctx.cluster_of_item(i.item_id) in clusters:
        keys.add(BlockingKey.ENTITY)
    env = envelope(t.txn, ruleset)
    magnitude = abs(amount.minor)
    if magnitude - env.minus_minor <= i.item.open_amount.minor <= magnitude + env.plus_minor:
        keys.add(BlockingKey.AMOUNT)
    return frozenset(keys) if keys else None


def edges_of(graph: CandidateGraph) -> dict[tuple[str, str], frozenset[BlockingKey]]:
    return {(e.txn_id, e.item_id): e.keys for c in graph.components for e in c.edges}


def check_structure(graph: CandidateGraph, ctx: MatchContext) -> None:
    seen_txns: set[str] = set()
    seen_items: set[str] = set()
    assert list(graph.components) == sorted(graph.components, key=lambda c: c.component_id)
    for comp in graph.components:
        assert comp.component_id == content_id("comp", comp.txn_ids, comp.item_ids)
        assert list(comp.edges) == sorted(comp.edges, key=lambda e: (e.txn_id, e.item_id))
        assert set(comp.txn_ids) == {e.txn_id for e in comp.edges}
        assert set(comp.item_ids) == {e.item_id for e in comp.edges}
        assert not (seen_txns & set(comp.txn_ids)) and not (seen_items & set(comp.item_ids))
        seen_txns |= set(comp.txn_ids)
        seen_items |= set(comp.item_ids)
    assert graph.isolated_txn_ids == tuple(sorted(set(ctx.txns) - seen_txns))
    assert graph.stats.edges_kept == sum(len(c.edges) for c in graph.components)
    sides_t = Counter((t.txn.amount.currency, t.txn.amount.minor > 0) for t in ctx.txns.values())
    sides_i = Counter(
        (i.item.open_amount.currency, i.item.direction is Direction.RECEIVABLE)
        for i in ctx.items.values()
    )
    assert graph.stats.pairs_possible == sum(n * sides_i[k] for k, n in sides_t.items())


# --------------------------------------------------------------------------------------------
# Properties
# --------------------------------------------------------------------------------------------


@given(scenarios())
def test_edges_equal_brute_force_when_uncapped(scenario: Scenario) -> None:
    ctx = scenario.ctx(UNCAPPED)
    graph = build_candidate_generator(UNCAPPED, PipelineOptions()).generate(ctx)
    expected = {}
    window_drops = 0
    for t in scenario.txns:
        for i in scenario.items:
            keys = expected_keys(t, i, ctx, UNCAPPED)
            if keys is not None:
                expected[(t.txn_id, i.item_id)] = keys
    for t in scenario.txns:
        for i in scenario.items:
            same_side = t.txn.amount.currency == i.item.open_amount.currency and (
                (t.txn.amount.minor > 0) == (i.item.direction is Direction.RECEIVABLE)
            )
            if same_side and (t.txn_id, i.item_id) not in expected:
                window_drops += expected_keys(t, i, ctx, WIDE_WINDOWS) is not None
    assert edges_of(graph) == expected
    assert graph.stats.edges_dropped_window == window_drops
    assert graph.stats.edges_dropped_topk == 0
    check_structure(graph, ctx)


@given(scenarios(max_items=12, max_txns=6))
def test_capped_graph_is_eligible_ranked_and_order_invariant(scenario: Scenario) -> None:
    ruleset = with_rules(
        UNCAPPED,
        candidates={
            "max_candidates_per_transaction": 2,
            "max_component_transactions": 2,
            "max_component_edges": 3,
        },
    )
    ctx = scenario.ctx(ruleset)
    generator = build_candidate_generator(ruleset, PipelineOptions())
    graph = generator.generate(ctx)
    assert graph == generator.generate(scenario.reversed_ctx(ruleset))
    check_structure(graph, ctx)
    full = edges_of(build_candidate_generator(UNCAPPED, PipelineOptions()).generate(ctx))
    kept = edges_of(graph)
    for pair, keys in kept.items():
        assert full[pair] == keys, "capping never invents edges or keys"
    per_txn = Counter(t for t, _ in kept)
    assert all(n <= 2 for n in per_txn.values())
    stats = graph.stats
    assert stats.edges_kept + stats.edges_dropped_topk + stats.edges_dropped_sparsify == len(full)
    for comp in graph.components:
        fits = len(comp.txn_ids) <= 2 and len(comp.edges) <= 3
        assert fits or comp.oversized
    if stats.edges_dropped_sparsify:
        assert stats.sparsify_rounds > 0
    assert 0 <= stats.edges_dropped_topk_in_envelope <= stats.edges_dropped_topk
    # Pruned = had a candidate item before sparsification and none after. The top-k cap of 2
    # always keeps a transaction's best edges, so any isolated transaction with an edge in the
    # uncapped graph lost it to sparsification.
    assert set(graph.pruned_txn_ids) <= set(graph.isolated_txn_ids)
    had_edges = {t for t, _ in full}
    assert set(graph.pruned_txn_ids) == set(graph.isolated_txn_ids) & had_edges


@given(scenarios())
def test_strong_edges(scenario: Scenario) -> None:
    for mode in ("reference", "reference_or_entity"):
        ruleset = with_rules(UNCAPPED, patterns={"partial_requires": mode})
        ctx = scenario.ctx(ruleset)
        graph = build_candidate_generator(ruleset, PipelineOptions()).generate(ctx)
        for comp in graph.components:
            for e in comp.edges:
                levels = {
                    m.level
                    for m in ctx.resolution.txn_matches.get(e.txn_id, ())
                    if m.cluster_id == ctx.cluster_of_item(e.item_id)
                }
                strong_entity = mode == "reference_or_entity" and bool(
                    levels & {"alias_exact", "strong"}
                )
                assert e.strong == (BlockingKey.REFERENCE in e.keys or strong_entity)
                if e.keys == {BlockingKey.AMOUNT}:
                    assert not e.strong


# --------------------------------------------------------------------------------------------
# Examples
# --------------------------------------------------------------------------------------------


def test_top_k_prefers_reference_then_entity_then_date(ruleset: Ruleset) -> None:
    acme, other = counterparty("Acme"), counterparty("Other")
    items = [
        item(acme, "100.00", doc_number="INV-1", issued=-30, external_id="a"),
        item(other, "100.00", issued=-30, external_id="b"),  # amount only, due day 0
        item(acme, "100.00", issued=-60, external_id="c"),  # entity, due day -30
        item(other, "100.00", issued=-90, external_id="d"),  # amount only, due day -60
    ]
    t = ntxn(txn("100.00", "ACH"), refs=[ref("INV-1")], payer="ACME")
    nitems = [nitem(i) for i in items]
    res = resolution([acme, other], {t.txn_id: [(acme, "good")]})
    rs = with_rules(ruleset, candidates={"max_candidates_per_transaction": 3})
    graph = build_candidate_generator(rs, PipelineOptions()).generate(context(rs, [t], nitems, res))
    kept = {e.item_id for c in graph.components for e in c.edges}
    assert kept == {items[0].item_id, items[2].item_id, items[1].item_id}
    assert graph.stats.edges_dropped_topk == 1
    # The dropped item matches the amount exactly: counted as a cut that could have explained it.
    assert graph.stats.edges_dropped_topk_in_envelope == 1


def _large_payer(count: int, exact_issued: int) -> tuple[Counterparty, list[OpenItem], OpenItem]:
    """``count`` open invoices of one customer, 1000.00 .. 1000.00 + count - 1; the largest
    (the one a 1000.00 + count - 1 payment settles exactly) is the oldest."""
    party = counterparty("Harborview Property Group")
    invoices = [
        item(
            party,
            f"{1000 + n}.00",
            doc_number=f"INV-{50000 + n}",
            issued=exact_issued if n == count - 1 else -10,
            external_id=f"h{n}",
        )
        for n in range(count)
    ]
    return party, invoices, invoices[-1]


def test_top_k_keeps_the_exact_amount_item_of_a_payer_with_many_open_items(
    ruleset: Ruleset,
) -> None:
    # 450 open invoices of one customer, far more than the default cap of 60; the payment cites
    # no reference. Ranked by date alone, the exact-amount invoice (the oldest) was cut.
    party, invoices, exact = _large_payer(450, exact_issued=-150)
    t = ntxn(txn("1449.00", "ACH CREDIT HARBORVIEW PROPERTY GROUP", booked=2), payer="HARBORVIEW")
    res = resolution([party], {t.txn_id: [(party, "strong")]})
    ctx = context(ruleset, [t], [nitem(i) for i in invoices], res)
    graph = build_candidate_generator(ruleset, PipelineOptions()).generate(ctx)
    kept = edges_of(graph)
    cap = ruleset.candidates.max_candidates_per_transaction
    assert len(kept) == cap and graph.stats.edges_dropped_topk == 450 - cap
    assert kept[(t.txn_id, exact.item_id)] == {BlockingKey.ENTITY, BlockingKey.AMOUNT}
    # The kept edges are the in-envelope invoices nearest the payment amount.
    kept_amounts = sorted(ctx.items[i].item.open_amount.minor for _, i in kept)
    assert kept_amounts == list(range(144900 - (cap - 1) * 100, 144900 + 1, 100))


def test_exact_amount_item_of_a_large_payer_reaches_the_decision(ruleset: Ruleset) -> None:
    """Same situation through the shipped pipeline: the exact invoice is the explanation the
    engine selects and hands to a reviewer, instead of an unmatched payment. (With a name match,
    no reference and a very late payment the evidence stays below the default rule set's
    thresholds, so it is an exception, not a proposal.)"""
    party, invoices, exact = _large_payer(450, exact_issued=-150)
    payment = txn("1449.00", "ACH CREDIT HARBORVIEW PROPERTY GROUP", booked=2)
    result = reconcile(engine_input([payment], invoices, [party]), ruleset)
    assert result.proposals == ()
    (case,) = result.exceptions
    assert case.kind is not ExceptionKind.UNMATCHED_TRANSACTION
    assert case.item_ids == (exact.item_id,)
    assert "INV-50449" in case.explanation.headline


def test_top_k_ranks_amount_fit_within_an_entity_tier(ruleset: Ruleset) -> None:
    acme = counterparty("Acme")
    items = [
        item(acme, "100.00", issued=-150, due_days=0, external_id="exact"),  # exact, very late
        item(acme, "103.00", issued=-100, due_days=0, external_id="near"),  # in envelope
        item(acme, "40.00", issued=-1, external_id="recent"),  # group/partial only, on time
        item(acme, "60.00", issued=-60, external_id="older"),  # group/partial only, 30 days
    ]
    t = ntxn(txn("100.00", "ACH"), payer="ACME")
    res = resolution([acme], {t.txn_id: [(acme, "strong")]})
    rs = with_rules(ruleset, candidates={"max_candidates_per_transaction": 3})
    nitems = [nitem(i) for i in items]
    graph = build_candidate_generator(rs, PipelineOptions()).generate(context(rs, [t], nitems, res))
    kept = {e.item_id for c in graph.components for e in c.edges}
    # Both in-envelope items outrank the on-time items that can only take part in a group;
    # among the latter the date gap decides.
    assert kept == {items[0].item_id, items[1].item_id, items[2].item_id}
    assert graph.stats.edges_dropped_topk == 1
    assert graph.stats.edges_dropped_topk_in_envelope == 0  # 60.00 could only join a group


def test_window_and_isolation(ruleset: Ruleset) -> None:
    acme = counterparty("Acme")
    old = item(acme, "100.00", doc_number="INV-9", issued=-400, due_days=30)
    t = ntxn(txn("100.00", "ACH"), refs=[ref("INV-9")])
    graph = build_candidate_generator(ruleset, PipelineOptions()).generate(
        context(ruleset, [t], [nitem(old)], resolution([acme]))
    )
    assert graph.components == ()
    assert graph.isolated_txn_ids == (t.txn_id,)
    assert graph.stats.edges_dropped_window == 1
    assert graph.stats.pairs_possible == 1


def test_no_items_means_everything_is_isolated(ruleset: Ruleset) -> None:
    t = ntxn(txn("10.00", "ACH"))
    graph = build_candidate_generator(ruleset, PipelineOptions()).generate(
        context(ruleset, [t], [], resolution([]))
    )
    assert graph.isolated_txn_ids == (t.txn_id,)
    assert graph.stats.pairs_possible == 0 and graph.stats.edges_kept == 0


def test_rent_roll_component_that_cannot_be_split_is_oversized(ruleset: Ruleset) -> None:
    landlord_tenant = counterparty("Tenant")
    items = [item(landlord_tenant, "1500.00", issued=-10, external_id=f"r{n}") for n in range(6)]
    txns = [ntxn(txn("1500.00", "DEPOSIT", external_id=f"t{n}")) for n in range(4)]
    rs = with_rules(
        ruleset,
        candidates={"max_component_transactions": 2, "max_component_edges": 100},
    )
    graph = build_candidate_generator(rs, PipelineOptions()).generate(
        context(rs, txns, [nitem(i) for i in items], resolution([landlord_tenant]))
    )
    # Every edge has the same bound: no threshold separates them.
    assert len(graph.components) == 1 and graph.components[0].oversized
    assert graph.stats.edges_dropped_sparsify == 0


def test_sparsification_drops_weak_edges_first(ruleset: Ruleset) -> None:
    acme, other = counterparty("Acme"), counterparty("Other")
    strong_items = [
        item(acme, "100.00", doc_number=f"INV-{n}", issued=-10, external_id=f"s{n}")
        for n in range(2)
    ]
    weak = item(other, "100.00", issued=-170, due_days=0, external_id="w")  # very late
    txns = [
        ntxn(txn("100.00", "ACH", external_id=f"t{n}"), refs=[ref(f"INV-{n}")]) for n in range(2)
    ]
    rs = with_rules(ruleset, candidates={"max_component_transactions": 1})
    nitems = [nitem(i) for i in [*strong_items, weak]]
    graph = build_candidate_generator(rs, PipelineOptions()).generate(
        context(rs, txns, nitems, resolution([acme, other]))
    )
    assert graph.stats.edges_dropped_sparsify >= 2
    assert graph.stats.sparsify_rounds >= 1
    pairs = {(e.txn_id, e.item_id) for c in graph.components for e in c.edges}
    assert pairs == {(txns[n].txn_id, strong_items[n].item_id) for n in range(2)}
    assert not any(c.oversized for c in graph.components)


def _pruning_case(ruleset: Ruleset) -> tuple[Ruleset, list[OpenItem], list[Counterparty], list]:  # type: ignore[type-arg]
    """Two payments citing their invoices, and a third payment of the same amount with no
    reference or payer: its only candidate items are amount-only edges, which sparsifying the
    oversized component removes first."""
    acme, other = counterparty("Acme"), counterparty("Other")
    invoices = [
        item(acme, "100.00", doc_number=f"INV-{n}", issued=-10, external_id=f"s{n}")
        for n in range(2)
    ]
    payments = [txn("100.00", "ACH", external_id=f"t{n}", reference=f"INV-{n}") for n in range(2)]
    payments.append(txn("100.00", "DEPOSIT", external_id="t-anon"))
    rs = with_rules(ruleset, candidates={"max_component_transactions": 1})
    return rs, invoices, [acme, other], payments


def test_sparsification_reports_the_transactions_it_cut_off(ruleset: Ruleset) -> None:
    rs, invoices, parties, payments = _pruning_case(ruleset)
    acme, other = parties
    txns = [
        ntxn(payments[0], refs=[ref("INV-0")]),
        ntxn(payments[1], refs=[ref("INV-1")]),
        ntxn(payments[2]),
    ]
    graph = build_candidate_generator(rs, PipelineOptions()).generate(
        context(rs, txns, [nitem(i) for i in invoices], resolution([acme, other]))
    )
    assert graph.pruned_txn_ids == (txns[2].txn_id,)
    assert txns[2].txn_id in graph.isolated_txn_ids


def test_pruned_transactions_are_reported_not_called_unmatched(ruleset: Ruleset) -> None:
    rs, invoices, parties, payments = _pruning_case(ruleset)
    result = reconcile(engine_input(payments, invoices, parties), rs)
    anon = payments[2].txn_id
    (case,) = [e for e in result.exceptions if e.kind is ExceptionKind.CANDIDATES_PRUNED]
    assert case.txn_ids == (anon,)
    # Not reported as an unmatched payment: no reading was ever scored for it.
    assert not [e for e in result.exceptions if e.kind is ExceptionKind.UNMATCHED_TRANSACTION]
    assert "pruned" in case.explanation.headline
    stats = result.stats
    assert stats.pruned_transactions == 1
    assert stats.edges_dropped["sparsify"] >= 2
    assert stats.sparsify_rounds >= 1


def test_factory_resolves_through_registry(ruleset: Ruleset) -> None:
    for stage in ("candidate_generator", "edge_scorer", "pattern_enumerator"):
        factory = resolve_factory(stage, DEFAULT_FACTORIES[stage])
        assert factory(ruleset, PipelineOptions()) is not None
