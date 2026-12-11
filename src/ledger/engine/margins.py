"""Per-decision margins, alternatives and classification.

A component's selection problem is a weighted set packing with item capacities: choose at most
one pattern per transaction, never allocate more than an item's open balance, maximise the sum of
pattern scores. For a transaction ``t`` whose optimal choice is ``pi*`` the *margin* is

    margin_t = OPT - OPT(pi* forbidden)

i.e. how much total evidence the best explanation that does not use ``pi*`` gives up.

Tie-break independence: if ``margin_t > 0`` every optimal solution chooses ``pi*`` for ``t``
(an optimum avoiding ``pi*`` would be feasible for the restricted problem, forcing
``OPT(pi* forbidden) >= OPT``). Proposals require ``margin >= margin_min_millibits > 0``, so the
set of proposals does not depend on which optimum the solver happens to return, nor on its seed.

Exact ties therefore never propose: the margin is 0 and the transaction is AMBIGUOUS.

When a restricted re-solve is not proven optimal within its deterministic budget, the margin is
computed from the solver's upper bound on the restricted optimum, which makes it a *lower bound*
on the true margin. A lower bound can only make the classifier abstain more, never propose
something the exact margin would not.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    BlockingKey,
    CandidateEdge,
    ChosenPattern,
    Component,
    ComponentSolution,
    MatchContext,
    MatchDecision,
    MatchMode,
    Outcome,
    Pattern,
    PatternSet,
    PipelineOptions,
    SolveStatus,
    TxnPatterns,
)
from ledger.engine.adjustments import envelope
from ledger.engine.subset_sum import find_subsets

# Leads every reason of an AMBIGUOUS decision taken because the chosen match uses an item with
# an indistinguishable quarantined twin (ledger.engine.duplicates, "Indistinguishable twins").
TWIN_REASON_PREFIX: Final = "item"
TWIN_REASON_MARKER: Final = "the records cannot tell which one this payment settles"

# Reason attached to decisions whose margin is a lower bound (``margin_exact`` False); the
# explainer turns the flag into a note and a proposal flag.
MARGIN_LOWER_BOUND_REASON: Final = (
    "margin is a lower bound: the restricted re-solve was not proven optimal within its "
    "deterministic budget"
)


# ============================================================================================
# Indexed selection problem
# ============================================================================================


@dataclass(frozen=True, slots=True)
class SelectionProblem:
    """A component's patterns in solver order, with the data both optimisation kernels need.

    Patterns are indexed ``0..n-1`` in the order ``(txn_id, -score, pattern_id)``; that order is
    the variable-creation order of the CP-SAT model and the arc order of the flow network, so the
    same input always builds the same model.
    """

    component_id: str
    txn_ids: tuple[str, ...]  # sorted; only transactions with at least one pattern
    patterns: tuple[Pattern, ...]
    by_txn: Mapping[str, tuple[int, ...]]  # pattern indices of each txn, best rank first
    rank: tuple[int, ...]  # position of each pattern within its txn's ranking
    usage: tuple[tuple[tuple[str, int], ...], ...]  # per pattern: (item_id, minor) sorted
    capacity: Mapping[str, int]  # item_id -> open amount in minor units
    # Items whose capacity constraint can bind (sum of all allocations exceeds the open amount).
    binding_items: tuple[str, ...]
    # Transactions that share at least one item with another transaction's pattern.
    contended: frozenset[str]

    def score(self, index: int) -> int:
        return self.patterns[index].score_millibits

    def txn_of(self, index: int) -> str:
        return self.patterns[index].txn_id

    def value(self, selection: frozenset[int]) -> int:
        """Objective of a selection, in exact integer millibits."""
        return sum(self.patterns[k].score_millibits for k in selection)

    def is_feasible(self, selection: frozenset[int]) -> bool:
        seen: set[str] = set()
        load: dict[str, int] = {}
        for k in selection:
            txn = self.txn_of(k)
            if txn in seen:
                return False
            seen.add(txn)
            for item_id, minor in self.usage[k]:
                load[item_id] = load.get(item_id, 0) + minor
        return all(load[i] <= self.capacity[i] for i in load)

    def tie_break_bonus(self, focus: str, index: int) -> int:
        """Bonus that makes the focus transaction's choice canonical among equal optima.

        ``len(P_t) - rank``: the best-ranked pattern earns the most, leaving ``t`` unmatched
        earns 0. Always ``< len(P_t) + 1``, the multiplier applied to scores, so the bonus can
        never outweigh a single millibit of evidence.
        """
        return len(self.by_txn[focus]) - self.rank[index]

    def tie_break_multiplier(self, focus: str) -> int:
        return len(self.by_txn[focus]) + 1


@dataclass(frozen=True, slots=True)
class RestrictedResult:
    """Outcome of re-solving with some patterns forbidden, focusing on one transaction."""

    proven: bool  # optimality of the restricted problem proven
    upper_bound: int  # >= restricted optimum (equal when proven), integer millibits
    found: bool  # a solution was found (choice is meaningful)
    choice: int | None  # focus txn's pattern in that solution; None = left unmatched


# (forbidden pattern indices, focus txn, feasible hint) -> restricted result
RestrictedSolve = Callable[[frozenset[int], str, frozenset[int]], RestrictedResult]


@dataclass(frozen=True, slots=True)
class MarginResult:
    chosen: tuple[ChosenPattern, ...]  # sorted by txn_id
    lower_bound_txns: frozenset[str]  # margins that are lower bounds
    restricted_solves: int


def _ranked_alternatives(
    problem: SelectionProblem, chosen: int, max_alternatives: int
) -> tuple[Pattern | None, ...]:
    """Alternatives of an uncontended transaction: its other patterns by rank, then unmatched.

    Equal to the restricted-optimum sequence: with no other transaction touching its items, the
    transaction's best remaining option is its best-ranked remaining pattern (all scores are
    positive, so any pattern beats leaving it unmatched).
    """
    txn = problem.txn_of(chosen)
    options: list[Pattern | None] = [
        problem.patterns[k] for k in problem.by_txn[txn] if k != chosen
    ]
    options.append(None)
    return tuple(options[:max_alternatives])


def compute_margins(
    problem: SelectionProblem,
    selection: frozenset[int],
    optimum: int,
    resolve: RestrictedSolve,
    max_alternatives: int,
) -> MarginResult:
    """Margins and alternatives for every chosen pattern of a proven-optimal selection."""
    chosen: list[ChosenPattern] = []
    lower_bounds: set[str] = set()
    solves = 0
    for index in sorted(selection, key=problem.txn_of):
        txn = problem.txn_of(index)
        pattern = problem.patterns[index]
        if txn not in problem.contended:
            # Separable: no other transaction can use t's items, so forbidding pi* changes only
            # t's own term. Exact, no solve needed.
            best_other = next((problem.score(k) for k in problem.by_txn[txn] if k != index), 0)
            margin = pattern.score_millibits - max(0, best_other)
            alternatives = _ranked_alternatives(problem, index, max_alternatives)
        else:
            forbidden = frozenset({index})
            first = resolve(forbidden, txn, selection - forbidden)
            solves += 1
            # OPT(restricted) <= OPT always (smaller feasible set), so 0 is a valid lower bound;
            # an unproven bound can only lower the margin, never raise it.
            margin = max(0, optimum - first.upper_bound)
            if not first.proven:
                lower_bounds.add(txn)
            found: list[Pattern | None] = []
            result = first
            while result.found and len(found) < max_alternatives:
                if result.choice is None:
                    found.append(None)
                    break
                found.append(problem.patterns[result.choice])
                if len(found) >= max_alternatives:
                    break
                forbidden = forbidden | {result.choice}
                result = resolve(forbidden, txn, selection - forbidden)
                solves += 1
            alternatives = tuple(found)
        chosen.append(
            ChosenPattern(txn, pattern, margin, alternatives, margin_exact=txn not in lower_bounds)
        )
    return MarginResult(tuple(chosen), frozenset(lower_bounds), solves)


# ============================================================================================
# Overflow claims (which items an incompletely enumerated transaction may still use)
# ============================================================================================


@dataclass(frozen=True, slots=True)
class OverflowClaim:
    """An item that an overflowed transaction might use in a pattern it did not enumerate."""

    txn_id: str  # the overflowed transaction
    item_id: str
    reason: str  # which unenumerated pattern family, with its amount window


def overflow_claims(
    txn_id: str,
    edges: Sequence[CandidateEdge],
    patterns: TxnPatterns,
    ctx: MatchContext,
) -> tuple[OverflowClaim, ...]:
    """Items an overflowed transaction ``t`` could still use in a pattern it never enumerated.

    An overflow means that some pattern of ``t`` may be missing from the selection problem, so
    a decision that took one of the items of that missing pattern could be displaced by it.
    The enumerator (``ledger.engine.patterns``) generates five families of patterns; which
    ones can be missing depends on where the overflow happened:

    * size-1 full settlements and single-item partials are produced by a loop over all edges
      with no search limit, so they are complete. AMOUNT-only items appear in nothing else;
    * full-settlement groups (sizes 2..``max_group_size``, REFERENCE/ENTITY edges, no credits)
      come from a bounded subset search and may be missing. Item ``i`` can belong to a missing
      group only if some subset of the *other* pool items of size 1..K-1 sums into
      ``[lo - open(i), hi - open(i)]``. This is decided by an exact subset search with ``i``
      forced; an item whose open amount alone exceeds ``hi`` is therefore never claimed;
    * consolidated payments with one part-paid item (REFERENCE edges only) come from bounded
      searches too. Necessary conditions are used, which keeps the set a superset: a settled
      item needs ``open(i) < |A|``; the part-paid item needs another REFERENCE item below
      ``|A|``;
    * the final cut to ``max_patterns_per_transaction`` drops patterns of every family. When
      ``t`` kept exactly that many patterns this cut may have happened, and every item on
      ``t``'s edges is claimed.

    Every test is a necessary condition for membership in an unenumerated pattern, or an exact
    one. The result is therefore a superset of the items that a missing pattern can use. A
    feasibility search that runs out of its node budget is also treated as a claim.
    """
    ruleset = ctx.ruleset
    rules = ruleset.patterns
    limit = rules.max_patterns_per_transaction
    if len(patterns.patterns) >= limit:
        reason = (
            f"{txn_id} kept {len(patterns.patterns)} patterns, the per-transaction limit; "
            "lower-scored patterns on any of its candidates may have been cut"
        )
        return tuple(OverflowClaim(txn_id, e.item_id, reason) for e in edges)
    if ctx.options.mode is not MatchMode.FULL:
        # Only size-1 settlements exist in this mode, and they are never cut short by a search.
        return ()

    bank = ctx.txns[txn_id].txn
    magnitude = abs(bank.amount.minor)
    env = envelope(bank, ruleset)
    lo, hi = max(1, magnitude - env.minus_minor), magnitude + env.plus_minor
    max_group = rules.max_group_size
    claims: dict[str, str] = {}

    def open_minor(item_id: str) -> int:
        return ctx.items[item_id].item.open_amount.minor

    def eligible(edge: CandidateEdge, keys: frozenset[BlockingKey]) -> bool:
        return bool(edge.keys & keys) and not ctx.items[edge.item_id].item.kind.is_credit

    group_pool = [
        (e.item_id, open_minor(e.item_id))
        for e in edges
        if eligible(e, frozenset({BlockingKey.REFERENCE, BlockingKey.ENTITY}))
    ]
    max_k = min(max_group, len(group_pool))
    if max_k >= 2:
        budget = rules.max_search_nodes_per_transaction
        for item_id, amount in group_pool:
            others = [(k, a) for k, a in group_pool if k != item_id]
            # Depth-first search stops after the second hit; meet in the middle would build
            # every half-sum before answering what is only a yes/no question.
            found = find_subsets(
                others,
                lo - amount,
                hi - amount,
                min_size=1,
                max_size=max_k - 1,
                max_nodes=budget,
                max_results=1,
                method="branch_and_bound",
            )
            window = f"[{lo}, {hi}] minor units"
            if found.subsets:
                claims[item_id] = (
                    f"{txn_id} could settle it in a group of 2 to {max_k} items summing to {window}"
                )
            elif found.overflow:
                claims[item_id] = (
                    f"{txn_id} might settle it in a group summing to {window}; the check did "
                    f"not finish within {budget} nodes"
                )

    if rules.allow_partial and max_group >= 2:
        ref_pool = [
            (e.item_id, open_minor(e.item_id))
            for e in edges
            if eligible(e, frozenset({BlockingKey.REFERENCE}))
        ]
        if len(ref_pool) >= 2:
            for item_id, amount in ref_pool:
                as_settled = amount < magnitude
                as_part = any(a < magnitude for k, a in ref_pool if k != item_id)
                if (as_settled or as_part) and item_id not in claims:
                    claims[item_id] = (
                        f"{txn_id} could use it in a consolidated payment of {magnitude} minor "
                        "units with one part-paid item"
                    )
    return tuple(OverflowClaim(txn_id, item_id, claims[item_id]) for item_id in sorted(claims))


# ============================================================================================
# Classification
# ============================================================================================


def _suggestions(
    patterns: Sequence[Pattern], minimum: int, limit: int, exclude: str | None = None
) -> tuple[Pattern, ...]:
    ranked = sorted(patterns, key=lambda p: (-p.score_millibits, p.pattern_id))
    return tuple(p for p in ranked if p.score_millibits >= minimum and p.pattern_id != exclude)[
        :limit
    ]


class ThresholdClassifier:
    """Classification in the fixed order of the algorithm (first matching rule wins):

    1. component budget exhausted            -> BUDGET_EXHAUSTED (whole component abstains)
    2. transaction's enumeration overflowed  -> COMBINATORIAL
    3. chosen pattern uses an item that an overflowed transaction could still use in a pattern
       it did not enumerate (``overflow_claims``) -> CONTESTED
    4. abstention disabled and chosen        -> PROPOSE

    Rule 3 is a direct-conflict test: it holds back every decision whose own items a missing
    pattern could take. It does not follow chains of displacement through third transactions
    (a missing pattern takes item z, which moves transaction v onto item x chosen by u); the
    margins of the enumerated problem are the only protection there. Candidates of the
    overflowed transaction that no missing pattern can use (an amount-only candidate, or an
    item whose open balance alone exceeds the group window) do not hold back anything.
    5. chosen, score >= propose_min and margin >= margin_min -> PROPOSE
    6. chosen, margin < margin_min           -> AMBIGUOUS
    7. chosen, score < propose_min           -> LOW_CONFIDENCE
    8. not chosen, no positive pattern, the best two near misses (score <= 0, >= suggest_min)
       closer than margin_min                -> AMBIGUOUS with no chosen pattern
    9. not chosen                            -> UNMATCHED (suggestions >= suggest_min: positive
       patterns first, then near misses)
    """

    def __init__(self, ruleset: Ruleset, options: PipelineOptions) -> None:
        self._rules = ruleset.classification
        self._budget = ruleset.solver.max_deterministic_time_per_component
        self._abstention = options.abstention

    def classify(
        self,
        component: Component,
        patterns: PatternSet,
        solution: ComponentSolution,
        ctx: MatchContext,
    ) -> tuple[MatchDecision, ...]:
        chosen = {c.txn_id: c for c in solution.chosen}
        claims: dict[str, list[OverflowClaim]] = {}
        if solution.status is not SolveStatus.BUDGET_EXHAUSTED:
            edges_by_txn: dict[str, list[CandidateEdge]] = {}
            for edge in component.edges:
                edges_by_txn.setdefault(edge.txn_id, []).append(edge)
            for txn_id in component.txn_ids:
                tp = patterns.by_txn.get(txn_id)
                if tp is None or not tp.overflow:
                    continue
                # Both sets are supersets of the items a missing selectable pattern can use:
                # the window test here, and the enumerator's score-aware set when it gave one.
                allowed = tp.claimable_item_ids
                for claim in overflow_claims(txn_id, edges_by_txn.get(txn_id, ()), tp, ctx):
                    if allowed is None or claim.item_id in allowed:
                        claims.setdefault(claim.item_id, []).append(claim)
        decisions = [
            self._decide(
                txn_id,
                component,
                patterns=patterns,
                solution=solution,
                pick=chosen.get(txn_id),
                claims=claims,
                ctx=ctx,
            )
            for txn_id in component.txn_ids
        ]
        return tuple(decisions)

    def _decide(
        self,
        txn_id: str,
        component: Component,
        *,
        patterns: PatternSet,
        solution: ComponentSolution,
        pick: ChosenPattern | None,
        claims: Mapping[str, Sequence[OverflowClaim]],
        ctx: MatchContext,
    ) -> MatchDecision:
        rules = self._rules
        tp = patterns.by_txn.get(txn_id)
        own = tp.patterns if tp is not None else ()
        suggestions = _suggestions(
            own,
            rules.suggest_min_millibits,
            rules.max_alternatives,
            exclude=pick.pattern.pattern_id if pick else None,
        )
        margin_exact = pick.margin_exact if pick else True
        bound_note: tuple[str, ...] = () if margin_exact else (MARGIN_LOWER_BOUND_REASON,)

        def decision(
            outcome: Outcome, reasons: tuple[str, ...], *, suggest: bool = False
        ) -> MatchDecision:
            return MatchDecision(
                txn_id=txn_id,
                outcome=outcome,
                component_id=component.component_id,
                pattern=pick.pattern if pick else None,
                margin_millibits=pick.margin_millibits if pick else None,
                alternatives=pick.alternatives if pick else (),
                suggestions=suggestions if suggest else (),
                reasons=reasons,
                margin_exact=margin_exact,
            )

        if solution.status is SolveStatus.BUDGET_EXHAUSTED:
            return decision(
                Outcome.BUDGET_EXHAUSTED,
                (
                    "optimality of the component was not proven within the deterministic "
                    f"budget of {self._budget} units; the whole component abstains",
                ),
                suggest=True,
            )
        if tp is not None and tp.overflow:
            return decision(
                Outcome.COMBINATORIAL,
                (
                    f"pattern enumeration reached its search limit ({tp.nodes_explored} nodes, "
                    f"{len(own)} patterns kept); not every grouping of candidate items was "
                    "considered",
                ),
                suggest=True,
            )
        if pick is not None and (shared := sorted(pick.pattern.item_ids & claims.keys())):
            held = [c for item_id in shared for c in claims[item_id]]
            claimants = sorted({c.txn_id for c in held})
            return decision(
                Outcome.CONTESTED,
                (
                    f"uses item(s) {', '.join(shared)} that transaction(s) "
                    f"{', '.join(claimants)} could still claim in a pattern their incomplete "
                    "enumeration did not reach",
                    *(f"{c.item_id}: {c.reason}" for c in held),
                    *bound_note,
                ),
            )
        if pick is None:
            return self._unchosen(txn_id, component, tp, suggestions)
        if self._abstention and (
            twinned := sorted(i for i in pick.pattern.item_ids if i in ctx.twins)
        ):
            return decision(
                Outcome.AMBIGUOUS,
                (
                    *(
                        f"{TWIN_REASON_PREFIX} {item_id} and quarantined suspected duplicate(s) "
                        f"{', '.join(ctx.twins[item_id])} agree on issue date, amount, document "
                        "number, due date, terms and references: the records cannot tell "
                        "which one this payment settles"
                        for item_id in twinned
                    ),
                    *bound_note,
                ),
                suggest=True,
            )
        score, margin = pick.pattern.score_millibits, pick.margin_millibits
        score_ok = score >= rules.propose_min_millibits
        margin_ok = margin >= rules.margin_min_millibits
        score_text = (
            f"score {score} mb {'>=' if score_ok else '<'} propose threshold "
            f"{rules.propose_min_millibits} mb"
        )
        margin_text = (
            f"margin {margin} mb {'>=' if margin_ok else '<'} margin threshold "
            f"{rules.margin_min_millibits} mb"
        )
        if not self._abstention:
            return decision(
                Outcome.PROPOSE,
                (
                    "abstention disabled: the optimal choice is proposed without threshold tests",
                    score_text,
                    margin_text,
                    *bound_note,
                ),
            )
        if score_ok and margin_ok:
            return decision(Outcome.PROPOSE, (score_text, margin_text, *bound_note))
        if not margin_ok:
            tie = ("an alternative explains the evidence equally well",) if margin == 0 else ()
            return decision(Outcome.AMBIGUOUS, (margin_text, *tie, score_text, *bound_note))
        return decision(Outcome.LOW_CONFIDENCE, (score_text, margin_text, *bound_note))

    def _unchosen(
        self,
        txn_id: str,
        component: Component,
        tp: TxnPatterns | None,
        positive: tuple[Pattern, ...],
    ) -> MatchDecision:
        """Decision for a transaction the optimal assignment leaves unmatched.

        Two cases differ. A transaction with a positive pattern lost its items to better uses
        elsewhere in the component; its suggestions are those patterns. A transaction with no
        positive pattern had every reading scored at or below 0 mb (leaving it unmatched is the
        model's preferred reading); its near misses at or above ``suggest_min_millibits`` are
        listed, and when the best two of them are closer than ``margin_min_millibits`` the
        transaction is AMBIGUOUS rather than UNMATCHED: the reviewer is shown that evidence
        points at a specific set of items without singling one out. Near misses are never
        chosen, so neither outcome can create a proposal.
        """
        rules = self._rules
        own = tp.patterns if tp is not None else ()
        near = tuple(
            p
            for p in (tp.near_misses if tp is not None else ())
            if p.score_millibits >= rules.suggest_min_millibits
        )
        listed = (*positive, *near)[: rules.max_alternatives]
        count = f"{len(listed)} suggestion(s) with score >= {rules.suggest_min_millibits} mb"
        if own:
            return MatchDecision(
                txn_id=txn_id,
                outcome=Outcome.UNMATCHED,
                component_id=component.component_id,
                suggestions=listed,
                reasons=("not selected by the optimal assignment of the component", count),
            )
        if self._abstention and len(near) >= 2:
            gap = near[0].score_millibits - near[1].score_millibits
            if gap < rules.margin_min_millibits:
                return MatchDecision(
                    txn_id=txn_id,
                    outcome=Outcome.AMBIGUOUS,
                    component_id=component.component_id,
                    margin_millibits=gap,
                    alternatives=near[: rules.max_alternatives],
                    reasons=(
                        "no reading outscores leaving the payment unmatched; the best two "
                        f"differ by {gap} mb < margin threshold {rules.margin_min_millibits} mb",
                        f"best reading scores {near[0].score_millibits} mb",
                    ),
                )
        why = (
            "every candidate reading scored at or below 0 mb"
            if tp is not None and tp.near_misses
            else "no candidate reading could be formed from the candidate items"
        )
        return MatchDecision(
            txn_id=txn_id,
            outcome=Outcome.UNMATCHED,
            component_id=component.component_id,
            suggestions=listed,
            reasons=(why, count),
        )


__all__ = [
    "MARGIN_LOWER_BOUND_REASON",
    "TWIN_REASON_MARKER",
    "MarginResult",
    "OverflowClaim",
    "RestrictedResult",
    "RestrictedSolve",
    "SelectionProblem",
    "ThresholdClassifier",
    "compute_margins",
    "overflow_claims",
]
