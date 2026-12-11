"""Global selection of patterns per component: CP-SAT, with a min-cost-flow fast path.

Model (one per component). For every kept pattern ``pi`` a boolean ``x_pi``:

    sum_{pi in P_t} x_pi <= 1                      for every transaction t
    sum_pi alloc(pi, i) * x_pi <= open(i)          for every item i (allows N:1 installments)
    maximise sum_pi S(pi) * x_pi                   (integer millibits)

``x = 0`` is always feasible, so INFEASIBLE or MODEL_INVALID can only mean a bug and raise
``SolverModelError``.

Determinism. Variables and constraints are created in a canonical order; CP-SAT runs with one
worker, the rule set's seed and a *deterministic-time* budget (never wall-clock), so the same
input yields the same model and the same answer on any machine. The objective is recomputed from
the integer variable values; CP-SAT's floating-point ``objective_value`` is never read.

Fast path. When every pattern of a component is a size-1 full settlement whose allocation equals
the item's open amount, two patterns of different transactions can never share an item, and the
model is exactly a maximum-weight bipartite matching with the option of leaving a transaction
unmatched. That is solved as a min-cost flow (``SimpleMinCostFlow``) with integer costs.

Margins (see ``ledger.engine.margins``) are computed by re-solving with the chosen pattern
forbidden, using whichever kernel solved the component.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from ortools.graph.python import min_cost_flow
from ortools.sat.python import cp_model

from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    ChosenPattern,
    Classifier,
    Component,
    ComponentSolution,
    ComponentSolver,
    MatchContext,
    Pattern,
    PatternSet,
    PipelineOptions,
    SolveStatus,
)
from ledger.domain import PatternKind
from ledger.engine.margins import (
    RestrictedResult,
    SelectionProblem,
    ThresholdClassifier,
    compute_margins,
)
from ledger.errors import DefectError, SolverModelError

# Every objective coefficient and every partial sum must be exactly representable as a binary64
# value, because CP-SAT reports its objective bound as a double. Integers up to 2**53 are exact,
# so ``math.floor`` of the reported bound is exact too.
_EXACT_FLOAT_LIMIT: Final = 2**53
# Capacity sums stay far below CP-SAT's int64 domain limit.
_CAPACITY_LIMIT: Final = 2**62


# ============================================================================================
# Problem construction
# ============================================================================================


def build_problem(
    component: Component, patterns: PatternSet, ctx: MatchContext
) -> SelectionProblem:
    """Index the component's patterns and check every upstream invariant the model relies on.

    Violations are defects of an upstream stage and raise ``SolverModelError``.
    """
    if patterns.component_id != component.component_id:
        raise SolverModelError(
            f"pattern set {patterns.component_id} does not belong to {component.component_id}"
        )
    component_txns = set(component.txn_ids)
    component_items = set(component.item_ids)
    stray = sorted(set(patterns.by_txn) - component_txns)
    if stray:
        raise SolverModelError(f"patterns for transactions outside the component: {stray[:5]}")

    ordered: list[Pattern] = []
    for txn_id in sorted(patterns.by_txn):
        tp = patterns.by_txn[txn_id]
        if tp.txn_id != txn_id:
            raise SolverModelError(f"pattern set entry {txn_id} is labelled {tp.txn_id}")
        ranked = sorted(tp.patterns, key=lambda p: (-p.score_millibits, p.pattern_id))
        ids = [p.pattern_id for p in ranked]
        if len(set(ids)) != len(ids):
            raise SolverModelError(f"transaction {txn_id} has duplicate pattern ids")
        for p in ranked:
            if p.txn_id != txn_id:
                raise SolverModelError(f"pattern {p.pattern_id} filed under {txn_id}")
            if p.score_millibits <= 0:
                raise SolverModelError(
                    f"pattern {p.pattern_id} has non-positive score {p.score_millibits}; only "
                    "patterns better than leaving the transaction unmatched may be offered"
                )
            if not p.allocations:
                raise SolverModelError(f"pattern {p.pattern_id} allocates nothing")
        ordered.extend(ranked)

    capacity: dict[str, int] = {}
    usage: list[tuple[tuple[str, int], ...]] = []
    for p in ordered:
        rows: dict[str, int] = {}
        for allocation in p.allocations:
            item_id = allocation.item_id
            if item_id not in component_items:
                raise SolverModelError(
                    f"pattern {p.pattern_id} allocates to item {item_id} outside the component"
                )
            normalized = ctx.items.get(item_id)
            if normalized is None:
                raise SolverModelError(f"pattern {p.pattern_id} uses unmatchable item {item_id}")
            open_amount = normalized.item.open_amount
            if allocation.amount.currency != open_amount.currency:
                raise SolverModelError(
                    f"pattern {p.pattern_id}: allocation currency {allocation.amount.currency} "
                    f"differs from item {item_id} currency {open_amount.currency}"
                )
            if not 0 < allocation.amount.minor <= open_amount.minor:
                raise SolverModelError(
                    f"pattern {p.pattern_id}: allocation {allocation.amount.minor} to item "
                    f"{item_id} outside (0, open {open_amount.minor}]"
                )
            if item_id in rows:
                raise SolverModelError(f"pattern {p.pattern_id} allocates to {item_id} twice")
            rows[item_id] = allocation.amount.minor
            capacity[item_id] = open_amount.minor
        usage.append(tuple(sorted(rows.items())))

    total_score = sum(p.score_millibits for p in ordered)
    # The margin re-solve multiplies scores by (|P_t| + 1) for its canonical tie-break.
    widest = max((len(tp.patterns) for tp in patterns.by_txn.values()), default=0) + 1
    if total_score * widest >= _EXACT_FLOAT_LIMIT:
        raise SolverModelError(
            f"objective of component {component.component_id} ({total_score} mb x {widest}) "
            "exceeds the exactly representable range"
        )

    by_txn: dict[str, list[int]] = {}
    rank: list[int] = []
    for index, p in enumerate(ordered):
        own = by_txn.setdefault(p.txn_id, [])
        rank.append(len(own))
        own.append(index)

    load: dict[str, int] = {}
    users: dict[str, set[str]] = {}
    for p, rows_ in zip(ordered, usage, strict=True):
        for item_id, minor in rows_:
            load[item_id] = load.get(item_id, 0) + minor
            users.setdefault(item_id, set()).add(p.txn_id)
    if any(total >= _CAPACITY_LIMIT for total in load.values()):
        raise SolverModelError(f"allocation sums of {component.component_id} overflow")
    binding = tuple(sorted(i for i, total in load.items() if total > capacity[i]))
    contended = frozenset(
        txn for txn_users in users.values() if len(txn_users) > 1 for txn in txn_users
    )
    return SelectionProblem(
        component_id=component.component_id,
        txn_ids=tuple(sorted(by_txn)),
        patterns=tuple(ordered),
        by_txn={t: tuple(ix) for t, ix in by_txn.items()},
        rank=tuple(rank),
        usage=tuple(usage),
        capacity=capacity,
        binding_items=binding,
        contended=contended,
    )


def fast_path_applies(problem: SelectionProblem) -> bool:
    """Size-1 full settlements whose allocation equals the open amount.

    Under this condition no item can host two patterns, so the capacity constraints reduce to
    "each item at most once" and the model is an assignment problem.
    """
    for p, rows in zip(problem.patterns, problem.usage, strict=True):
        if p.kind is not PatternKind.ONE_TO_ONE or len(p.allocations) != 1:
            return False
        if not p.allocations[0].settles_item:
            return False
        item_id, minor = rows[0]
        if minor != problem.capacity[item_id]:
            return False
    return True


# ============================================================================================
# Kernels
# ============================================================================================


@dataclass(frozen=True, slots=True)
class _KernelResult:
    proven: bool
    found: bool
    selection: frozenset[int]  # pattern indices of the best solution found
    value: int  # combined objective of that solution
    upper_bound: int  # >= combined optimum; equals value when proven


def _coefficients(
    problem: SelectionProblem, active: list[int], focus: str | None
) -> tuple[list[int], int]:
    """Objective coefficients; with a focus transaction, scores are scaled and the focus's
    patterns get a rank bonus so its choice among equal optima is canonical."""
    if focus is None:
        return [problem.score(k) for k in active], 1
    weight = problem.tie_break_multiplier(focus)
    coefs = [
        problem.score(k) * weight
        + (problem.tie_break_bonus(focus, k) if problem.txn_of(k) == focus else 0)
        for k in active
    ]
    return coefs, weight


class CpSatKernel:
    def __init__(self, random_seed: int, max_deterministic_time: Decimal) -> None:
        self._seed = random_seed
        # The only place a float enters: a solver *parameter*, never a decision value.
        self._budget = float(max_deterministic_time)

    def solve(
        self,
        problem: SelectionProblem,
        *,
        forbidden: frozenset[int] = frozenset(),
        focus: str | None = None,
        hint: frozenset[int] | None = None,
    ) -> _KernelResult:
        active = [k for k in range(len(problem.patterns)) if k not in forbidden]
        coefs, _ = _coefficients(problem, active, focus)
        trivial_bound = sum(c for c in coefs if c > 0)

        model = cp_model.CpModel()
        x = {k: model.new_bool_var(f"x{k}") for k in active}
        for txn in problem.txn_ids:
            literals = [x[k] for k in problem.by_txn[txn] if k in x]
            if len(literals) > 1:
                model.add_at_most_one(literals)
        for item_id in problem.binding_items:
            rows = [
                (x[k], minor) for k in active for used, minor in problem.usage[k] if used == item_id
            ]
            if sum(minor for _, minor in rows) > problem.capacity[item_id]:
                model.add(
                    cp_model.LinearExpr.weighted_sum(
                        [var for var, _ in rows], [minor for _, minor in rows]
                    )
                    <= problem.capacity[item_id]
                )
        model.maximize(cp_model.LinearExpr.weighted_sum([x[k] for k in active], coefs))
        if hint is not None:
            for k in active:
                model.add_hint(x[k], 1 if k in hint else 0)

        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        solver.parameters.random_seed = self._seed
        solver.parameters.max_deterministic_time = self._budget
        status = solver.solve(model)

        if status in (cp_model.INFEASIBLE, cp_model.MODEL_INVALID):
            raise SolverModelError(
                f"CP-SAT returned {solver.status_name(status)} for component "
                f"{problem.component_id}; the empty selection is always feasible, so the model "
                "is malformed"
            )
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE, cp_model.UNKNOWN):
            raise SolverModelError(f"unexpected CP-SAT status {solver.status_name(status)}")

        found = status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
        selection = (
            frozenset(k for k in active if solver.boolean_value(x[k])) if found else frozenset()
        )
        weight_of = dict(zip(active, coefs, strict=True))
        value = sum(weight_of[k] for k in selection)
        if found and not problem.is_feasible(selection):
            raise DefectError(f"CP-SAT returned an infeasible selection for {problem.component_id}")
        if status == cp_model.OPTIMAL:
            return _KernelResult(True, True, selection, value, value)
        upper = trivial_bound
        if status == cp_model.FEASIBLE:
            # The only float read from the solver. Coefficients are integers below 2**53, so the
            # reported bound is an exactly represented integer and floor() is exact; it is still
            # never allowed below the incumbent (which would overstate a margin) nor above the
            # trivial bound. Under UNKNOWN the reported bound is not meaningful (CP-SAT 9.15
            # reports 0.0 before presolve completes) and the trivial bound is used.
            reported = solver.best_objective_bound
            if math.isfinite(reported):
                upper = min(trivial_bound, max(value, math.floor(reported)))
        return _KernelResult(False, found, selection, value, upper)


class MinCostFlowKernel:
    """Assignment by min-cost flow. Always proves optimality (or raises), so ``hint`` is accepted
    for interface symmetry with ``CpSatKernel`` and ignored."""

    def solve(
        self,
        problem: SelectionProblem,
        *,
        forbidden: frozenset[int] = frozenset(),
        focus: str | None = None,
        hint: frozenset[int] | None = None,
    ) -> _KernelResult:
        active = [k for k in range(len(problem.patterns)) if k not in forbidden]
        coefs, _ = _coefficients(problem, active, focus)
        weight_of = dict(zip(active, coefs, strict=True))

        # One arc per (txn, item): the best-ranked remaining pattern. A lower-ranked pattern on
        # the same item (e.g. the same invoice with a different adjustment) can never beat it in
        # an assignment, but becomes the arc when the better one is forbidden.
        arc_pattern: dict[tuple[str, str], int] = {}
        for k in active:  # active is in (txn, rank) order, so the first seen is the best
            item_id = problem.usage[k][0][0]
            arc_pattern.setdefault((problem.txn_of(k), item_id), k)

        txns = list(problem.txn_ids)
        items = sorted({item for _, item in arc_pattern})
        source, sink = 0, 1
        txn_node = {t: 2 + n for n, t in enumerate(txns)}
        item_node = {i: 2 + len(txns) + n for n, i in enumerate(items)}

        flow = min_cost_flow.SimpleMinCostFlow()
        for t in txns:
            flow.add_arc_with_capacity_and_unit_cost(source, txn_node[t], 1, 0)
        match_arcs: list[tuple[int, int]] = []
        for (t, i), k in sorted(arc_pattern.items()):
            arc = flow.add_arc_with_capacity_and_unit_cost(
                txn_node[t], item_node[i], 1, -weight_of[k]
            )
            match_arcs.append((arc, k))
        for t in txns:
            flow.add_arc_with_capacity_and_unit_cost(txn_node[t], sink, 1, 0)  # leave unmatched
        for i in items:
            flow.add_arc_with_capacity_and_unit_cost(item_node[i], sink, 1, 0)
        flow.set_node_supply(source, len(txns))
        flow.set_node_supply(sink, -len(txns))

        status = flow.solve()
        if status != flow.OPTIMAL:
            raise SolverModelError(
                f"min-cost flow returned {status} for component {problem.component_id}; the "
                "unmatched arcs make every instance feasible, so the network is malformed"
            )
        selection = frozenset(k for arc, k in match_arcs if flow.flow(arc) == 1)
        value = sum(weight_of[k] for k in selection)
        if -int(flow.optimal_cost()) != value or not problem.is_feasible(selection):
            raise DefectError(f"min-cost flow solution inconsistent for {problem.component_id}")
        return _KernelResult(True, True, selection, value, value)


# ============================================================================================
# Stage
# ============================================================================================


class SelectionSolver:
    """``ComponentSolver``: optimal selection plus a margin and alternatives per choice."""

    def __init__(self, ruleset: Ruleset, options: PipelineOptions) -> None:
        rules = ruleset.solver
        self._fast_path = rules.fast_path_one_to_one
        self._component_kernel = CpSatKernel(
            rules.random_seed, rules.max_deterministic_time_per_component
        )
        self._margin_kernel = CpSatKernel(
            rules.random_seed, rules.max_deterministic_time_per_margin
        )
        self._flow_kernel = MinCostFlowKernel()
        self._max_alternatives = ruleset.classification.max_alternatives

    def solve(
        self, component: Component, patterns: PatternSet, ctx: MatchContext
    ) -> ComponentSolution:
        problem = build_problem(component, patterns, ctx)
        base_stats = {
            "patterns": len(problem.patterns),
            "transactions_with_patterns": len(problem.txn_ids),
            "binding_item_constraints": len(problem.binding_items),
            "contended_transactions": len(problem.contended),
        }
        if not problem.patterns:
            return ComponentSolution(
                component.component_id, SolveStatus.EMPTY, 0, (), {**base_stats}
            )

        use_flow = self._fast_path and fast_path_applies(problem)
        if use_flow:
            main = self._flow_kernel.solve(problem)
        else:
            main = self._component_kernel.solve(problem)

        if not main.proven:
            # Budget exhausted: report the incumbent (if any) for reviewers, but with the trivial
            # margin lower bound 0 (OPT(restricted) <= OPT always) and no alternatives. The
            # classifier makes the whole component abstain.
            chosen = tuple(
                ChosenPattern(problem.txn_of(k), problem.patterns[k], 0, (), margin_exact=False)
                for k in sorted(main.selection, key=problem.txn_of)
            )
            exhausted_stats = {
                **base_stats,
                "objective_upper_bound": main.upper_bound,
            }
            return ComponentSolution(
                component.component_id,
                SolveStatus.BUDGET_EXHAUSTED,
                main.value,
                chosen,
                exhausted_stats,
            )

        restricted_kernel = self._flow_kernel if use_flow else self._margin_kernel

        def resolve(
            forbidden: frozenset[int], focus: str, hint: frozenset[int]
        ) -> RestrictedResult:
            result = restricted_kernel.solve(problem, forbidden=forbidden, focus=focus, hint=hint)
            weight = problem.tie_break_multiplier(focus)
            choice = next((k for k in result.selection if problem.txn_of(k) == focus), None)
            # Combined objective = weight * score + bonus with 0 <= bonus < weight, so floor
            # division recovers an upper bound on the restricted score optimum exactly.
            return RestrictedResult(
                proven=result.proven,
                upper_bound=result.upper_bound // weight,
                found=result.found,
                choice=choice,
            )

        margins = compute_margins(
            problem, main.selection, main.value, resolve, self._max_alternatives
        )
        stats: dict[str, int] = {
            **base_stats,
            "restricted_solves": margins.restricted_solves,
            "margin_lower_bounds": len(margins.lower_bound_txns),
        }
        return ComponentSolution(
            component_id=component.component_id,
            status=SolveStatus.OPTIMAL_FAST_PATH if use_flow else SolveStatus.OPTIMAL,
            objective_millibits=main.value,
            chosen=margins.chosen,
            stats=stats,
        )


def build_solver(ruleset: Ruleset, options: PipelineOptions) -> ComponentSolver:
    return SelectionSolver(ruleset, options)


def build_classifier(ruleset: Ruleset, options: PipelineOptions) -> Classifier:
    return ThresholdClassifier(ruleset, options)


__all__ = [
    "CpSatKernel",
    "MinCostFlowKernel",
    "SelectionSolver",
    "build_classifier",
    "build_problem",
    "build_solver",
    "fast_path_applies",
]
