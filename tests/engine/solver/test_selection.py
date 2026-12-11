"""Selection and margins: CP-SAT and the min-cost-flow fast path against exhaustive and SciPy
oracles, the tie-break independence theorem, budget exhaustion and model defects."""

from __future__ import annotations

import random
from decimal import Decimal

import numpy as np
import pytest
from hypothesis import given
from scipy.optimize import linear_sum_assignment

from engine.solver.solver_kit import (
    Instance,
    InstanceSpec,
    build_instance,
    general_instances,
    make_pattern,
    one_to_one_instances,
    oracle,
    ruleset_with,
)
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    ComponentSolution,
    MatchDecision,
    Outcome,
    PatternSet,
    PipelineOptions,
    SolveStatus,
    TxnPatterns,
)
from ledger.domain import ScoreTerm
from ledger.engine.margins import (
    MARGIN_LOWER_BOUND_REASON,
    RestrictedResult,
    compute_margins,
)
from ledger.engine.solver import (
    CpSatKernel,
    build_classifier,
    build_problem,
    build_solver,
    fast_path_applies,
)
from ledger.errors import SolverModelError

SEEDS = (0, 1, 97, 4242)


def _rules(ruleset: Ruleset, *, fast_path: bool = True, seed: int = 0, **solver: object) -> Ruleset:
    return ruleset_with(
        ruleset,
        solver={"fast_path_one_to_one": fast_path, "random_seed": seed, **solver},
    )


def _solve(instance: Instance, rules: Ruleset) -> ComponentSolution:
    return build_solver(rules, PipelineOptions()).solve(
        instance.component, instance.patterns, instance.ctx(rules)
    )


def _decide(
    instance: Instance, rules: Ruleset
) -> tuple[ComponentSolution, tuple[MatchDecision, ...]]:
    ctx = instance.ctx(rules)
    solution = build_solver(rules, PipelineOptions()).solve(
        instance.component, instance.patterns, ctx
    )
    decisions = build_classifier(rules, PipelineOptions()).classify(
        instance.component, instance.patterns, solution, ctx
    )
    return solution, decisions


def _proposals(
    decisions: tuple[MatchDecision, ...],
) -> list[tuple[str, str, int, tuple[str | None, ...]]]:
    return [
        (
            d.txn_id,
            d.pattern.pattern_id,  # type: ignore[union-attr]
            d.margin_millibits or 0,
            tuple(None if a is None else a.pattern_id for a in d.alternatives),
        )
        for d in decisions
        if d.outcome is Outcome.PROPOSE
    ]


def _permuted(instance: Instance, rng: random.Random) -> PatternSet:
    """Same pattern set, with every collection in a different order."""
    keys = list(instance.patterns.by_txn)
    rng.shuffle(keys)
    by_txn = {}
    for key in keys:
        tp = instance.patterns.by_txn[key]
        shuffled = list(tp.patterns)
        rng.shuffle(shuffled)
        by_txn[key] = TxnPatterns(
            tp.txn_id, tuple(shuffled), tp.overflow, tp.feasible_counts, tp.nodes_explored
        )
    return PatternSet(instance.patterns.component_id, by_txn)


# ============================================================================================
# Optimality
# ============================================================================================


@given(general_instances())
def test_cp_sat_optimum_margins_and_alternatives_equal_brute_force(
    ruleset: Ruleset, spec: InstanceSpec
) -> None:
    instance = build_instance(spec)
    rules = _rules(ruleset, fast_path=False)
    solution = _solve(instance, rules)
    truth = oracle(instance)

    if not any(tp.patterns for tp in instance.patterns.by_txn.values()):
        assert solution.status is SolveStatus.EMPTY
        return
    assert solution.status is SolveStatus.OPTIMAL
    assert solution.objective_millibits == truth.optimum
    chosen = {c.txn_id: c.pattern for c in solution.chosen}
    assert sum(p.score_millibits for p in chosen.values()) == truth.optimum
    assignment = tuple(chosen.get(t) for t in truth.txn_ids)
    assert assignment in [a for a, _ in truth.feasible]
    assert [c.txn_id for c in solution.chosen] == sorted(chosen)

    limit = rules.classification.max_alternatives
    for c in solution.chosen:
        exact = truth.optimum - truth.restricted_optimum(c.txn_id, {c.pattern.pattern_id})
        assert c.margin_millibits == exact
        assert [None if a is None else a.pattern_id for a in c.alternatives] == (
            truth.canonical_alternatives(c.txn_id, c.pattern, limit)
        )
    assert all(c.margin_exact for c in solution.chosen)
    assert solution.stats.get("margin_lower_bounds", 0) == 0


@given(one_to_one_instances())
def test_fast_path_equals_cp_sat_and_scipy_assignment(ruleset: Ruleset, spec: InstanceSpec) -> None:
    instance = build_instance(spec)
    problem = build_problem(instance.component, instance.patterns, instance.ctx(ruleset))
    assert fast_path_applies(problem)

    flow_rules = _rules(ruleset, fast_path=True)
    sat_rules = _rules(ruleset, fast_path=False)
    flow_solution, flow_decisions = _decide(instance, flow_rules)
    sat_solution, sat_decisions = _decide(instance, sat_rules)

    if not problem.patterns:
        assert flow_solution.status is SolveStatus.EMPTY
        return
    assert flow_solution.status is SolveStatus.OPTIMAL_FAST_PATH
    assert sat_solution.status is SolveStatus.OPTIMAL

    # SciPy oracle: rows = transactions, columns = items plus one "unmatched" column per
    # transaction (weight 0), so leaving a transaction unmatched is always possible.
    txn_ids = list(instance.component.txn_ids)
    item_ids = list(instance.component.item_ids)
    weights = np.zeros((len(txn_ids), len(item_ids) + len(txn_ids)), dtype=np.int64)
    for r, t in enumerate(txn_ids):
        for p in instance.patterns.by_txn[t].patterns:
            col = item_ids.index(p.allocations[0].item_id)
            weights[r, col] = max(weights[r, col], p.score_millibits)
    rows, cols = linear_sum_assignment(weights, maximize=True)
    scipy_value = int(weights[rows, cols].sum())

    assert flow_solution.objective_millibits == sat_solution.objective_millibits == scipy_value
    assert oracle(instance).optimum == scipy_value
    # Margins are properties of the problem (not of the optimum returned) and alternatives use
    # canonical tie-breaking, so wherever both kernels make the same choice they report the same
    # margin and alternatives.
    sat_by_txn = {c.txn_id: c for c in sat_solution.chosen}
    for c in flow_solution.chosen:
        other = sat_by_txn.get(c.txn_id)
        if other is not None and other.pattern == c.pattern:
            assert (other.margin_millibits, other.alternatives) == (
                c.margin_millibits,
                c.alternatives,
            )
    assert _proposals(flow_decisions) == _proposals(sat_decisions)


# ============================================================================================
# Tie-break independence
# ============================================================================================


@given(general_instances(max_txns=5))
def test_proposals_independent_of_seed_and_input_order(
    ruleset: Ruleset, spec: InstanceSpec
) -> None:
    instance = build_instance(spec)
    truth = oracle(instance)
    reference: list[tuple[str, str, int, tuple[str | None, ...]]] | None = None
    rng = random.Random(7)
    for fast_path in (False, True):
        for seed in SEEDS:
            rules = _rules(ruleset, fast_path=fast_path, seed=seed)
            for permute in (False, True):
                patterns = _permuted(instance, rng) if permute else instance.patterns
                ctx = instance.ctx(rules)
                solution = build_solver(rules, PipelineOptions()).solve(
                    instance.component, patterns, ctx
                )
                decisions = build_classifier(rules, PipelineOptions()).classify(
                    instance.component, patterns, solution, ctx
                )
                got = _proposals(decisions)
                if reference is None:
                    reference = got
                assert got == reference

    # The theorem itself: every proposed pattern is chosen by *every* optimal assignment.
    optimal = truth.optimal()
    for txn_id, pattern_id, margin, _ in reference or []:
        assert margin >= ruleset.classification.margin_min_millibits
        t = truth.txn_ids.index(txn_id)
        assert all(a[t] is not None and a[t].pattern_id == pattern_id for a in optimal)  # type: ignore[union-attr]


@pytest.mark.parametrize("fast_path", [False, True])
@pytest.mark.parametrize("seed", SEEDS)
def test_two_identical_invoices_one_payment_abstains(
    ruleset: Ruleset, fast_path: bool, seed: int
) -> None:
    spec = InstanceSpec(
        item_open=(1250, 1250), txn_patterns=(((((0, 1250),), 9000, 0), (((1, 1250),), 9000, 0)),)
    )
    instance = build_instance(spec)
    _, decisions = _decide(instance, _rules(ruleset, fast_path=fast_path, seed=seed))
    (decision,) = decisions
    assert decision.outcome is Outcome.AMBIGUOUS
    assert decision.margin_millibits == 0
    assert "an alternative explains the evidence equally well" in decision.reasons
    # The alternative is the other invoice, then leaving the payment unmatched.
    other = next(
        p for p in instance.patterns.by_txn[decision.txn_id].patterns if p != decision.pattern
    )
    assert decision.alternatives == (other, None)


@pytest.mark.parametrize("fast_path", [False, True])
def test_symmetric_two_by_two_tie_abstains_for_both(ruleset: Ruleset, fast_path: bool) -> None:
    both = ((((0, 500),), 9000, 0), (((1, 500),), 9000, 0))
    instance = build_instance(InstanceSpec(item_open=(500, 500), txn_patterns=(both, both)))
    solution, decisions = _decide(instance, _rules(ruleset, fast_path=fast_path))
    assert solution.objective_millibits == 18000
    assert [d.outcome for d in decisions] == [Outcome.AMBIGUOUS, Outcome.AMBIGUOUS]
    assert all(d.margin_millibits == 0 for d in decisions)


# ============================================================================================
# Margins
# ============================================================================================


def test_margin_without_contention_is_exact_and_needs_no_resolve(ruleset: Ruleset) -> None:
    spec = InstanceSpec(
        item_open=(900, 900, 400),
        txn_patterns=(
            ((((0, 900),), 9000, 0), (((1, 900),), 4000, 0)),  # t1: 9000 vs 4000
            ((((2, 400),), 7000, 0),),  # t2: alone on item 3
        ),
    )
    instance = build_instance(spec)
    rules = _rules(ruleset, fast_path=False)
    solution = _solve(instance, rules)
    by_txn = {c.txn_id: c for c in solution.chosen}
    t1, t2 = (t.txn_id for t in instance.txns)
    assert by_txn[t1].margin_millibits == 5000
    assert by_txn[t1].alternatives == (instance.pattern_lists[t1][1], None)
    assert by_txn[t2].margin_millibits == 7000  # best other = leave unmatched (0)
    assert by_txn[t2].alternatives == (None,)
    assert solution.stats["restricted_solves"] == 0


@pytest.mark.parametrize("fast_path", [False, True])
def test_contended_margin_from_restricted_resolve(ruleset: Ruleset, fast_path: bool) -> None:
    # t1 can only take A (10000). t2 prefers A (8000) but can take B (3000).
    # OPT = t1:A + t2:B = 13000.
    spec = InstanceSpec(
        item_open=(700, 500),
        txn_patterns=(
            ((((0, 700),), 10000, 0),),
            ((((0, 700),), 8000, 0), (((1, 500),), 3000, 0)),
        ),
    )
    instance = build_instance(spec)
    solution = _solve(instance, _rules(ruleset, fast_path=fast_path))
    t1, t2 = (t.txn_id for t in instance.txns)
    by_txn = {c.txn_id: c for c in solution.chosen}
    assert solution.objective_millibits == 13000
    # Forbid t1:A -> t2:A alone = 8000, so t1's margin is 5000 and its alternative is unmatched.
    assert by_txn[t1].margin_millibits == 5000
    assert by_txn[t1].alternatives == (None,)
    # Forbid t2:B -> t1:A alone = 10000; margin 3000; t2 stays unmatched in that optimum.
    assert by_txn[t2].margin_millibits == 3000
    assert by_txn[t2].alternatives == (None,)
    assert solution.stats["restricted_solves"] >= 2


def test_same_item_with_and_without_adjustment(ruleset: Ruleset) -> None:
    # Two readings of one payment against one invoice: exact (9000) or with a fee (8500).
    spec = InstanceSpec(
        item_open=(500,),
        txn_patterns=(((((0, 500),), 9000, 0), (((0, 500),), 8500, 25)),),
    )
    instance = build_instance(spec)
    for fast_path in (False, True):
        solution = _solve(instance, _rules(ruleset, fast_path=fast_path))
        (chosen,) = solution.chosen
        assert chosen.pattern.adjustments == ()
        assert chosen.margin_millibits == 500
        assert chosen.alternatives[0] is not None and chosen.alternatives[0].adjustments
    contested = InstanceSpec(
        item_open=(500,),
        txn_patterns=(
            ((((0, 500),), 9000, 0), (((0, 500),), 8500, 25)),
            ((((0, 500),), 2000, 0),),
        ),
    )
    instance = build_instance(contested)
    flow = _solve(instance, _rules(ruleset, fast_path=True))
    sat = _solve(instance, _rules(ruleset, fast_path=False))
    assert flow.status is SolveStatus.OPTIMAL_FAST_PATH
    for solution in (flow, sat):
        (chosen,) = solution.chosen
        # Forbidding the exact reading leaves the fee reading on the same arc: margin 500.
        assert chosen.margin_millibits == 500
        assert chosen.alternatives[0] is not None and chosen.alternatives[0].adjustments


class FakeRestrictedSolve:
    """Restricted solver double returning a fixed, unproven upper bound."""

    def __init__(self, upper_bound: int, proven: bool) -> None:
        self.upper_bound = upper_bound
        self.proven = proven
        self.calls = 0

    def __call__(
        self, forbidden: frozenset[int], focus: str, hint: frozenset[int]
    ) -> RestrictedResult:
        self.calls += 1
        return RestrictedResult(self.proven, self.upper_bound, False, None)


def test_unproven_restricted_bound_only_lowers_margins(ruleset: Ruleset) -> None:
    spec = InstanceSpec(
        item_open=(700, 500),
        txn_patterns=(
            ((((0, 700),), 10000, 0),),
            ((((0, 700),), 8000, 0), (((1, 500),), 3000, 0)),
        ),
    )
    instance = build_instance(spec)
    problem = build_problem(instance.component, instance.patterns, instance.ctx(ruleset))
    t1, t2 = (t.txn_id for t in instance.txns)
    wanted = {instance.pattern_lists[t1][0].pattern_id, instance.pattern_lists[t2][1].pattern_id}
    selection = frozenset(k for k, p in enumerate(problem.patterns) if p.pattern_id in wanted)
    assert problem.value(selection) == 13000
    for upper, expected in ((12000, 1000), (13000, 0), (99999, 0)):
        resolve = FakeRestrictedSolve(upper, proven=False)
        result = compute_margins(problem, selection, 13000, resolve, 3)
        assert [c.margin_millibits for c in result.chosen] == [expected, expected]
        assert result.lower_bound_txns == frozenset(problem.txn_ids)
        assert all(c.alternatives == () for c in result.chosen)  # nothing found, nothing shown


def _hard_instance(n_txns: int = 40, n_items: int = 24, seed: int = 3) -> Instance:
    """Many overlapping installment patterns with binding capacities (a set-packing instance)."""
    rng = random.Random(seed)
    item_open = tuple(rng.choice([900, 1200, 1500]) for _ in range(n_items))
    txn_patterns = []
    for _ in range(n_txns):
        specs = []
        for _ in range(4):
            idx = sorted(rng.sample(range(n_items), 2))
            specs.append(
                (
                    tuple((i, item_open[i] // rng.choice([2, 3])) for i in idx),
                    rng.randint(1000, 9000),
                    0,
                )
            )
        txn_patterns.append(tuple(specs))
    return build_instance(InstanceSpec(item_open, tuple(txn_patterns)))


def test_budget_exhaustion_abstains_for_the_whole_component(ruleset: Ruleset) -> None:
    instance = _hard_instance()
    rules = _rules(
        ruleset, fast_path=False, max_deterministic_time_per_component=Decimal("0.000001")
    )
    solution, decisions = _decide(instance, rules)
    assert solution.status is SolveStatus.BUDGET_EXHAUSTED
    assert all(c.margin_millibits == 0 and c.alternatives == () for c in solution.chosen)
    assert [d.outcome for d in decisions] == [Outcome.BUDGET_EXHAUSTED] * len(instance.txns)
    # Deterministic: the same budget gives the same answer.
    again, _ = _decide(instance, rules)
    assert again == solution


def test_tiny_margin_budget_yields_flagged_lower_bounds(ruleset: Ruleset) -> None:
    instance = _hard_instance(n_txns=24, n_items=14, seed=11)
    rules = _rules(
        ruleset,
        fast_path=False,
        max_deterministic_time_per_margin=Decimal("0.000000001"),
    )
    exact_rules = _rules(ruleset, fast_path=False)
    solution, decisions = _decide(instance, rules)
    exact, _ = _decide(instance, exact_rules)
    assert solution.status is SolveStatus.OPTIMAL
    assert solution.objective_millibits == exact.objective_millibits
    flagged = {c.txn_id for c in solution.chosen if not c.margin_exact}
    assert solution.stats["margin_lower_bounds"] == len(flagged)
    assert flagged, "expected at least one unproven restricted solve"
    exact_margin = {c.txn_id: c.margin_millibits for c in exact.chosen}
    for c in solution.chosen:
        assert c.margin_millibits <= exact_margin[c.txn_id]  # a lower bound never overstates
        if c.txn_id not in flagged:
            assert c.margin_millibits == exact_margin[c.txn_id]
    for d in decisions:
        assert (MARGIN_LOWER_BOUND_REASON in d.reasons) == (d.txn_id in flagged)
        assert d.margin_exact == (d.txn_id not in flagged)


# ============================================================================================
# Model defects and edge cases
# ============================================================================================


def test_empty_component(ruleset: Ruleset) -> None:
    instance = build_instance(InstanceSpec(item_open=(500,), txn_patterns=((), ())))
    solution, decisions = _decide(instance, ruleset)
    assert solution.status is SolveStatus.EMPTY
    assert solution.chosen == () and solution.objective_millibits == 0
    assert [d.outcome for d in decisions] == [Outcome.UNMATCHED, Outcome.UNMATCHED]
    assert all(
        d.reasons[0] == "no candidate reading could be formed from the candidate items"
        for d in decisions
    )


def test_upstream_contract_violations_raise_solver_model_error(ruleset: Ruleset) -> None:
    instance = build_instance(
        InstanceSpec(item_open=(500,), txn_patterns=(((((0, 500),), 9000, 0),),))
    )
    t = instance.txns[0]
    ctx = instance.ctx(ruleset)
    solver = build_solver(ruleset, PipelineOptions())

    def with_patterns(*patterns: object) -> PatternSet:
        return PatternSet(
            instance.component.component_id,
            {t.txn_id: TxnPatterns(t.txn_id, patterns, False, {}, 0)},  # type: ignore[arg-type]
        )

    zero = make_pattern(
        t, [(instance.items[0], 500)], 0, terms=(ScoreTerm("amount", "exact", 0, "x"),)
    )
    with pytest.raises(SolverModelError, match="non-positive score"):
        solver.solve(instance.component, with_patterns(zero), ctx)
    over = make_pattern(t, [(instance.items[0], 600)], 9000)
    with pytest.raises(SolverModelError, match="outside"):
        solver.solve(instance.component, with_patterns(over), ctx)
    with pytest.raises(SolverModelError, match="does not belong"):
        solver.solve(instance.component, PatternSet("comp_other", instance.patterns.by_txn), ctx)


@pytest.mark.parametrize("status_name", ["INFEASIBLE", "MODEL_INVALID"])
def test_infeasible_or_invalid_cp_sat_status_is_a_defect(
    ruleset: Ruleset, monkeypatch: pytest.MonkeyPatch, status_name: str
) -> None:
    from ortools.sat.python import cp_model

    status = getattr(cp_model, status_name)

    def fake_solve(self: object, model: object, *args: object) -> object:
        return status

    monkeypatch.setattr(cp_model.CpSolver, "solve", fake_solve)
    instance = build_instance(
        InstanceSpec(item_open=(500,), txn_patterns=(((((0, 250),), 9000, 0),),))
    )
    problem = build_problem(instance.component, instance.patterns, instance.ctx(ruleset))
    with pytest.raises(SolverModelError, match=status_name):
        CpSatKernel(0, Decimal(1)).solve(problem)


def test_solver_is_deterministic_across_repeated_runs(ruleset: Ruleset) -> None:
    instance = _hard_instance(n_txns=12, n_items=8, seed=5)
    rules = _rules(ruleset, fast_path=False)
    first = _solve(instance, rules)
    assert first.status is SolveStatus.OPTIMAL
    for _ in range(3):
        assert _solve(instance, rules) == first
