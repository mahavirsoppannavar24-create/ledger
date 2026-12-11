"""Pattern enumeration and scoring.

A *pattern* is one complete explanation of a bank transaction: which items it settles (fully
or partly), which labelled adjustments bridge the difference, and a score. The solver later
picks at most one pattern per transaction subject to item capacities; everything it can choose
is enumerated and scored here.

For a transaction with magnitude ``|A|``, direction ``d`` and candidate items ``I_t``
(``EvidencePatternEnumerator``):

1. ``envelope`` gives the window ``[|A| - W-, |A| + W+]`` adjustments could bridge.
2. Full settlements: size 1 from any edge; sizes 2..``max_group_size`` only from REFERENCE or
   ENTITY edges (an amount coincidence alone never groups items), by exact subset search.
   Each subset's difference ``D = sum(open) - |A|`` gets the canonical single adjustment from
   ``adjustments.decompose``; subsets no rule explains are dropped.

   The group search is *score-aware* (algorithm 4). Before searching, an admissible upper
   bound ``B_k`` on the score of any size-``k`` group is computed from the terms a group can
   collect (see "Group score bounds" below). Only sizes with ``B_k > 0`` can yield a pattern
   the solver may select; they are searched exhaustively over the items that can belong to a
   positive group, and the search stops only on ``max_search_nodes_per_transaction``. Sizes
   with ``suggest_min <= B_k <= 0`` are searched with a result limit purely so a reviewer
   still sees group readings; that search can never make the enumeration incomplete, because
   nothing it could miss is selectable. Before algorithm 4 the search stopped after
   ``max_patterns_per_transaction`` *feasible* subsets whatever their score, so a payer with
   many open invoices inside the (wide) overpayment/discount window was flagged as overflowed,
   and held back every other payment of the payer, although none of the missing subsets could
   ever have been chosen.
3. Partials (``allow_partial``): one item on a strong edge with ``|A| < open``; consolidated +
   one partial: a full subset plus one part-paid item, every item on a REFERENCE edge, the
   remainder strictly between 0 and the part-paid item's open balance. A single-item partial
   is *not* generated when an adjustment rule of the rule set already explains the shortfall
   on that item (step 2 produced an adjusted size-1 settlement for it): the rule set is the
   business's declared policy for exactly that difference (processor fee, early-payment
   discount within terms, small write-off), and offering "part-paid, remainder still open" as
   a competing reading would make every such payment a near-tie and never proposable. A
   reviewer can still record a partial by rejecting the proposal and matching manually.
4. ``MatchMode.ONE_TO_ONE`` keeps only step 2's size-1 settlements.

Credit items (credit memos, vendor credits) only take part in single-item settlements: netting
a credit inside a group would need a negative allocation, which the balance identity and the
allocation contract (positive magnitudes) do not express.

Score of a pattern ``pi`` (log-odds in millibits that ``pi`` is right versus leaving ``t``
unmatched; every term is a visible ``ScoreTerm`` and ``score == sum(term weights)``):

* ``prior`` -- ``log2(lambda / (1 - lambda))``;
* ``amount`` -- agreement of allocations and bank amount, with the *look-elsewhere* correction:
  for ``exact`` / ``within_rule`` the u-probability is the chance that *some* item (size 1) or
  *some* k-subset (size k) of what was searched reaches the amount by coincidence:

  - size 1: ``u = (population_count(|A| - W, |A| + W) + 1) / (population_size + 1)``;
  - size k >= 2: ``p_k = min(1, (W + 1) / R_k)`` with ``R_k = (sum of k largest - sum of k
    smallest candidate amounts) + 1`` and ``u_k = 1 - (1 - p_k) ** C(n_t, k)``;

  then ``u_eff = min(u, u_cap)`` (``u_cap`` = the rule set's u) and weight ``log2(m / u_eff)``.
  ``W`` is 0 for exact patterns and the cap of the adjustment rule used otherwise. Decimal
  arithmetic at precision 50 (``exp``/``ln`` for the power). Partial patterns use the fixed
  levels ``partial_equal_installment`` (open = j x allocation, 2 <= j <= ``max_installments``)
  and ``partial_other``;
* the item terms (reference, date, memo) of every allocated item;
* the entity term once per distinct entity cluster;
* ``group_size`` -- ``log2(p_k / p_1)``;
* one ``adjustment`` term per adjustment, ``-penalty_millibits`` of its rule;
* ``llm_cap`` -- when language-model evidence in the pattern exceeds
  ``max_llm_evidence_millibits``, minus the excess.

Only patterns with a positive score are offered to the solver, sorted by ``(-score,
pattern_id)``: a non-positive score means the model prefers leaving the payment unmatched, and
the selection objective must never be asked to trade evidence for coverage.

Near misses. Under a conservative rule set a payment with candidate items can still have no
positive pattern: no reference (the ``absent`` weight), a low prior, and an amount that many
open items share (rent rolls) or that only fits within an adjustment rule (netted processor
fees, discounts) leave every reading below zero. Discarding those readings would hide from the
reviewer the items that were considered, so the best ``max(2, max_alternatives)`` non-positive
patterns are returned as ``near_misses`` (same ordering, fully scored, every term visible).
They are never selectable; the classifier decides whether to list them (its
``suggest_min_millibits``) and whether two of them are too close to call. Two is the minimum
kept because judging closeness needs the runner-up.

Group score bounds. For a group of ``k`` items drawn from a pool ``G`` (the transaction's
REFERENCE/ENTITY edges, credits excluded):

    B_k = prior + max_level amount_k + (sum of the k largest item-term sums over G)
          + (best entity weight over G's clusters + positive entity weights of the next
          k - 1 clusters) + log2(p_k / p_1)

``amount_k`` is the look-elsewhere weight with the narrowest window ``W = 0`` (``group_u`` grows
with ``W``), taken at the level with the larger ``m``; adjustment penalties (>= 0) and the LLM
clip (<= 0) are left out. Every omitted or maximised term can only raise the bound, so no group
of size ``k`` scores above ``B_k``. The same bound with one item forced in (its own item terms,
its own cluster's entity weight) decides whether that item can belong to a positive group at
all; items that cannot are left out of the exhaustive search. Consolidated payments with one
part-paid item are bounded the same way, with the larger of the two fixed partial amount
weights.

``TxnPatterns.claimable_item_ids`` records, for an overflowed transaction, the items a missing
*selectable* pattern could use: the pool of the search that was cut, or every candidate when
the final cut to ``max_patterns_per_transaction`` dropped positive patterns. The classifier
holds back other decisions only on those items.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext
from types import MappingProxyType

from ledger.canonical import content_id
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    FEATURE_ADJUSTMENT,
    FEATURE_AMOUNT,
    FEATURE_GROUP_SIZE,
    FEATURE_LLM_CAP,
    FEATURE_PRIOR,
    LEVEL_CLIPPED,
    LEVEL_PRIOR,
    BlockingKey,
    CandidateEdge,
    Component,
    EdgeEvidence,
    MatchContext,
    MatchMode,
    NormalizedItem,
    NormalizedTxn,
    Pattern,
    PatternEnumerator,
    PatternSet,
    PipelineOptions,
    TxnPatterns,
    group_size_level,
)
from ledger.domain import (
    Adjustment,
    Allocation,
    BankTransaction,
    Direction,
    OpenItem,
    PatternKind,
    ScoreTerm,
)
from ledger.engine.adjustments import (
    DECIMAL_PRECISION,
    ApplicableRule,
    check_adjustment_caps,
    decompose_with_rule,
    envelope,
    signed_adjustment_total,
)
from ledger.engine.subset_sum import find_subsets
from ledger.errors import DefectError
from ledger.money import Money

# ============================================================================================
# Look-elsewhere amount probabilities (pure functions; the validator re-derives them)
# ============================================================================================


def single_item_u(count_in_window: int, population_size: int) -> Decimal:
    """Term-frequency u for a size-1 amount agreement: ``(count + 1) / (n + 1)``."""
    if count_in_window < 0 or population_size < 0:
        raise ValueError("counts must be non-negative")
    with localcontext() as ctx:
        ctx.prec = DECIMAL_PRECISION
        return Decimal(count_in_window + 1) / Decimal(population_size + 1)


def spread_r(amounts: Sequence[int], k: int) -> int:
    """``R_k = (sum of k largest - sum of k smallest) + 1`` over the searched amounts."""
    if not 1 <= k <= len(amounts):
        raise ValueError(f"group size {k} outside 1..{len(amounts)}")
    ordered = sorted(amounts)
    return sum(ordered[-k:]) - sum(ordered[:k]) + 1


def group_u(window: int, spread: int, n_searched: int, k: int) -> Decimal:
    """Chance that at least one of the ``C(n, k)`` k-subsets lands in a window of width
    ``window + 1`` minor units by coincidence: ``1 - (1 - p_k) ** C(n, k)`` with
    ``p_k = min(1, (window + 1) / spread)``. Not capped (the caller applies ``u_cap``)."""
    if window < 0 or spread < 1 or not 1 <= k <= n_searched:
        raise ValueError("invalid look-elsewhere parameters")
    with localcontext() as ctx:
        ctx.prec = DECIMAL_PRECISION
        p = min(Decimal(1), Decimal(window + 1) / Decimal(spread))
        if p == 1:
            return Decimal(1)
        trials = Decimal(math.comb(n_searched, k))
        u = Decimal(1) - (trials * (Decimal(1) - p).ln()).exp()
        # exp() of a tiny negative number can round to exactly 1 at this precision; the
        # probability of at least one coincidence is never below that of a single trial.
        return max(u, p)


def installment_level(open_minor: int, allocated_minor: int, max_installments: int) -> str:
    if (
        allocated_minor > 0
        and open_minor % allocated_minor == 0
        and 2 <= open_minor // allocated_minor <= max_installments
    ):
        return "partial_equal_installment"
    return "partial_other"


# ============================================================================================
# Drafts
# ============================================================================================


@dataclass(frozen=True, slots=True)
class _Line:
    item: NormalizedItem
    amount_minor: int
    settles: bool


@dataclass(frozen=True, slots=True)
class _Draft:
    kind: PatternKind
    lines: tuple[_Line, ...]  # sorted by item id
    adjustments: tuple[Adjustment, ...]
    rule: ApplicableRule | None  # rule behind the adjustment (its cap is the amount band)


@dataclass(slots=True)
class _Search:
    """Per-transaction node budget and limit flags."""

    budget: int
    nodes: int = 0
    overflow: bool = False

    @property
    def remaining(self) -> int:
        return self.budget - self.nodes


def _rank(pattern: Pattern) -> tuple[int, str]:
    return (-pattern.score_millibits, pattern.pattern_id)


def _draft_key(draft: _Draft) -> tuple[tuple[str, int], ...]:
    """Canonical, cheap order among drafts of one transaction with equal scores (allocations
    determine the pattern up to its adjustment, which the amounts already fix)."""
    return tuple((line.item.item_id, line.amount_minor) for line in draft.lines)


class _Scored:
    """Scored drafts of one transaction. Positive drafts are all kept. Of the others only the
    best ``keep`` by ``(-score, allocations)`` are kept as near-miss candidates; the kept ones
    are then ordered by ``(-score, pattern_id)``. Choosing among equal scores by allocations
    rather than by pattern id avoids hashing every enumerated reading, and is just as
    canonical (independent of input order)."""

    __slots__ = ("_below", "_keep", "positive")

    def __init__(self, keep: int) -> None:
        self._keep = keep
        self.positive: list[tuple[_Draft, tuple[ScoreTerm, ...]]] = []
        self._below: list[
            tuple[int, tuple[tuple[str, int], ...], _Draft, tuple[ScoreTerm, ...]]
        ] = []

    def add(self, draft: _Draft, terms: tuple[ScoreTerm, ...]) -> int:
        score = sum(t.weight_millibits for t in terms)
        if score > 0:
            self.positive.append((draft, terms))
        else:
            self._below.append((score, _draft_key(draft), draft, terms))
            if len(self._below) > 8 * self._keep:
                self._prune()
        return score

    def _prune(self) -> None:
        self._below.sort(key=lambda entry: (-entry[0], entry[1]))
        del self._below[self._keep :]

    def near_misses(self) -> list[tuple[_Draft, tuple[ScoreTerm, ...]]]:
        self._prune()
        return [(draft, terms) for _, _, draft, terms in self._below]


@dataclass(frozen=True, slots=True)
class _Bounds:
    """Admissible upper bounds on the score of a group drawn from one pool (module docstring,
    "Group score bounds"). ``fixed[k]`` holds the size-dependent terms: prior, the best amount
    weight for size ``k`` and ``log2(p_k / p_1)``."""

    fixed: Mapping[int, int]
    item_mb: Mapping[str, int]  # item id -> sum of its item terms
    ranked: tuple[int, ...]  # item-term sums, descending
    prefix: tuple[int, ...]  # prefix[j] = sum of the j largest
    cluster_of: Mapping[str, str]
    entity: Mapping[str, int]  # cluster -> entity weight (one term per distinct cluster)

    @classmethod
    def build(
        cls,
        txn_id: str,
        pool: Sequence[NormalizedItem],
        evidence: Mapping[tuple[str, str], EdgeEvidence],
        *,
        amount: Mapping[int, int],
        prior: int,
        group_penalty: Mapping[int, int],
    ) -> _Bounds:
        item_mb: dict[str, int] = {}
        cluster_of: dict[str, str] = {}
        entity: dict[str, int] = {}
        for n in pool:
            ev = evidence[(txn_id, n.item_id)]
            item_mb[n.item_id] = ev.item_millibits
            cluster_of[n.item_id] = ev.cluster_id
            entity[ev.cluster_id] = ev.entity_term.weight_millibits
        ranked = tuple(sorted(item_mb.values(), reverse=True))
        prefix = [0]
        for value in ranked:
            prefix.append(prefix[-1] + value)
        fixed = {k: prior + amount[k] + group_penalty[k] for k in amount}
        return cls(fixed, item_mb, ranked, tuple(prefix), cluster_of, entity)

    def _entity(self, k: int, forced_cluster: str | None) -> int:
        """Best entity contribution of ``k`` items: one cluster's weight (``forced_cluster``'s
        when given, else the best) plus the positive weights of up to ``k - 1`` others."""
        if forced_cluster is None:
            weights = sorted(self.entity.values(), reverse=True)
            first, rest = weights[0], weights[1:]
        else:
            first = self.entity[forced_cluster]
            rest = sorted((w for c, w in self.entity.items() if c != forced_cluster), reverse=True)
        return first + sum(w for w in rest[: k - 1] if w > 0)

    def size(self, k: int) -> int:
        return self.fixed[k] + self.prefix[k] + self._entity(k, None)

    def forced(self, item: NormalizedItem, k: int) -> int:
        """Bound for size-``k`` groups that contain ``item``."""
        own = self.item_mb[item.item_id]
        # The k - 1 best other items: if ``own`` is among the k best values, the rest of those k;
        # otherwise the k - 1 best. Equal values make the choice immaterial.
        others = self.prefix[k] - own if own >= self.ranked[k - 1] else self.prefix[k - 1]
        return self.fixed[k] + own + others + self._entity(k, self.cluster_of[item.item_id])


# ============================================================================================
# Enumerator
# ============================================================================================


class EvidencePatternEnumerator:
    """``PatternEnumerator`` implementing the steps in the module docstring."""

    def __init__(self, ruleset: Ruleset, options: PipelineOptions) -> None:
        check_adjustment_caps(ruleset)
        self._ruleset = ruleset
        self._options = options
        self._prior = ScoreTerm(
            feature=FEATURE_PRIOR,
            level=LEVEL_PRIOR,
            weight_millibits=ruleset.prior_millibits,
            detail=f"prior match probability {ruleset.scoring.prior_match_probability}",
        )
        self._fixed_amount = {
            level: ruleset.weight(FEATURE_AMOUNT, level)
            for level in ("partial_equal_installment", "partial_other")
        }
        self._group_penalty = {
            k: ruleset.group_size_penalty_millibits(k)
            for k in range(1, ruleset.patterns.max_group_size + 1)
        }
        self._u_weights: dict[tuple[str, Decimal], int] = {}
        self._near_miss_limit = max(2, ruleset.classification.max_alternatives)

    # -- public ------------------------------------------------------------------------------

    def enumerate(
        self,
        component: Component,
        evidence: Mapping[tuple[str, str], EdgeEvidence],
        ctx: MatchContext,
    ) -> PatternSet:
        edges_by_txn: dict[str, list[CandidateEdge]] = {t: [] for t in component.txn_ids}
        for edge in component.edges:
            if edge.txn_id not in edges_by_txn:
                raise DefectError(f"edge transaction {edge.txn_id} is not in its component")
            edges_by_txn[edge.txn_id].append(edge)
        by_txn = {
            txn_id: self._for_txn(
                ctx.txns[txn_id],
                sorted(edges_by_txn[txn_id], key=lambda e: e.item_id),
                evidence,
                ctx,
            )
            for txn_id in component.txn_ids
        }
        return PatternSet(component_id=component.component_id, by_txn=MappingProxyType(by_txn))

    # -- per transaction ---------------------------------------------------------------------

    def _for_txn(
        self,
        txn: NormalizedTxn,
        edges: Sequence[CandidateEdge],
        evidence: Mapping[tuple[str, str], EdgeEvidence],
        ctx: MatchContext,
    ) -> TxnPatterns:
        ruleset = self._ruleset
        rules = ruleset.patterns
        bank = txn.txn
        magnitude = abs(bank.amount.minor)
        env = envelope(bank, ruleset)
        lo, hi = max(1, magnitude - env.minus_minor), magnitude + env.plus_minor
        limit = rules.max_patterns_per_transaction
        search = _Search(budget=rules.max_search_nodes_per_transaction)
        items = {e.item_id: ctx.items[e.item_id] for e in edges}
        for e in edges:
            if (e.txn_id, e.item_id) not in evidence:
                raise DefectError(f"no evidence for candidate edge ({e.txn_id}, {e.item_id})")

        feasible: dict[int, int] = {}
        claimable: set[str] = set()
        group_pool = [
            items[e.item_id]
            for e in edges
            if (BlockingKey.REFERENCE in e.keys or BlockingKey.ENTITY in e.keys)
            and not items[e.item_id].item.kind.is_credit
        ]
        group_amounts = [n.item.open_amount.minor for n in group_pool]
        scored = _Scored(self._near_miss_limit)
        amount_cache: dict[tuple[str, int, int], ScoreTerm] = {}

        def take(draft: _Draft) -> int:
            terms = self._terms(
                txn, draft, evidence, ctx, group_amounts=group_amounts, amount_cache=amount_cache
            )
            return scored.add(draft, terms)

        # Size 1, any edge.
        singles = 0
        adjusted_singles: set[str] = set()
        for e in edges:
            item = items[e.item_id]
            search.nodes += 1
            if lo <= item.item.open_amount.minor <= hi:
                singles += 1
                draft = self._full(bank, (item,), env.rules)
                if draft is not None:
                    take(draft)
                    if draft.adjustments:
                        adjusted_singles.add(item.item_id)
        feasible[1] = singles

        if self._options.mode is MatchMode.FULL:
            for k in range(2, rules.max_group_size + 1):
                feasible[k] = 0
            max_k = min(rules.max_group_size, len(group_pool))
            if max_k >= 2:
                bounds = _Bounds.build(
                    txn.txn_id,
                    group_pool,
                    evidence,
                    amount={
                        k: self._best_group_amount(group_amounts, k) for k in range(2, max_k + 1)
                    },
                    prior=self._prior.weight_millibits,
                    group_penalty=self._group_penalty,
                )
                by_id = {n.item_id: n for n in group_pool}
                selectable = frozenset(k for k in range(2, max_k + 1) if bounds.size(k) > 0)
                floor = ruleset.classification.suggest_min_millibits
                shown = frozenset(k for k in range(2, max_k + 1) if floor <= bounds.size(k) <= 0)

                def group(keys: tuple[str, ...], sizes: frozenset[int]) -> int | None:
                    if len(keys) not in sizes:
                        return None
                    feasible[len(keys)] += 1
                    draft = self._full(bank, tuple(by_id[k] for k in keys), env.rules)
                    return None if draft is None else take(draft)

                if selectable:
                    pool = [
                        n for n in group_pool if any(bounds.forced(n, k) > 0 for k in selectable)
                    ]
                    # Counts only positive groups: once more than ``limit`` exist the pattern
                    # list is cut below anyway, and further search cannot change that.
                    self._search(
                        pool,
                        lo,
                        hi,
                        min_size=min(selectable),
                        max_size=max(selectable),
                        limit=limit + 1,
                        search=search,
                        claim=claimable,
                        accept=lambda keys: (group(keys, selectable) or 0) > 0,
                    )
                if shown and search.remaining > 0:
                    # Reviewer suggestions only: nothing of these sizes can score above 0, so
                    # a truncated search here leaves the selection problem complete.
                    result = find_subsets(
                        [(n.item_id, n.item.open_amount.minor) for n in group_pool],
                        lo,
                        hi,
                        min_size=min(shown),
                        max_size=max(shown),
                        max_nodes=search.remaining,
                        max_results=limit,
                        accept=lambda keys: group(keys, shown) is not None,
                    )
                    search.nodes += result.nodes_explored
            if rules.allow_partial:
                for draft in self._partials(magnitude, edges, items, frozenset(adjusted_singles)):
                    take(draft)
                for draft in self._consolidated_partials(
                    txn.txn_id, magnitude, edges, items, evidence, search=search, claim=claimable
                ):
                    take(draft)

        ordered = sorted(
            {
                p.pattern_id: p
                for p in (self._materialize(txn, d, terms) for d, terms in scored.positive)
            }.values(),
            key=_rank,
        )
        overflow = search.overflow
        if len(ordered) > limit:
            # Positive patterns of every family may have been cut: any candidate is claimable.
            ordered, overflow = ordered[:limit], True
            claimable.update(e.item_id for e in edges)
        near = sorted(
            {
                p.pattern_id: p
                for p in (self._materialize(txn, d, terms) for d, terms in scored.near_misses())
            }.values(),
            key=_rank,
        )
        return TxnPatterns(
            txn_id=txn.txn_id,
            patterns=tuple(ordered),
            overflow=overflow,
            feasible_counts=MappingProxyType(dict(sorted(feasible.items()))),
            nodes_explored=search.nodes,
            near_misses=tuple(near[: self._near_miss_limit]),
            claimable_item_ids=frozenset(claimable) if overflow else frozenset(),
        )

    def _best_group_amount(self, amounts: Sequence[int], k: int) -> int:
        """Largest amount weight any size-``k`` full settlement of ``amounts`` can receive.

        ``group_u`` is smallest for the narrowest window (``W = 0``); the level with the larger
        ``m`` then gives the larger ``log2(m / u)``. An upper bound for both levels.
        """
        spread = spread_r(amounts, k)
        u = group_u(0, spread, len(amounts), k)
        best: int | None = None
        for level in ("exact", "within_rule"):
            weight = self._u_weight(level, min(u, self._ruleset.level(FEATURE_AMOUNT, level).u))
            best = weight if best is None else max(best, weight)
        assert best is not None
        return best

    def _search(
        self,
        pool: Sequence[NormalizedItem],
        lo: int,
        hi: int,
        *,
        min_size: int,
        max_size: int,
        limit: int | None,
        search: _Search,
        claim: set[str],
        accept: Callable[[tuple[str, ...]], bool] | None = None,
        also_claim: tuple[str, ...] = (),
    ) -> tuple[tuple[str, ...], ...]:
        """Exact subset search; ``limit=None`` stops only on the node budget.

        A search that runs out of nodes marks the transaction overflowed and every item of its
        pool claimable: a pattern it did not reach may use any of them. Stopping on ``limit``
        accepted subsets is left to the caller (the final cut to ``max_patterns`` claims every
        candidate).
        """
        if search.remaining <= 0:
            search.overflow = True
            claim.update(n.item_id for n in pool)
            claim.update(also_claim)
            return ()
        result = find_subsets(
            [(n.item_id, n.item.open_amount.minor) for n in pool],
            lo,
            hi,
            min_size=min_size,
            max_size=max_size,
            max_nodes=search.remaining,
            max_results=search.remaining if limit is None else limit,
            accept=accept,
        )
        search.nodes += result.nodes_explored
        if result.overflow_reason == "nodes":
            search.overflow = True
            claim.update(n.item_id for n in pool)
            claim.update(also_claim)
        return result.subsets

    def _full(
        self,
        bank: BankTransaction,
        group: tuple[NormalizedItem, ...],
        rules: Sequence[ApplicableRule],
    ) -> _Draft | None:
        pairs: list[tuple[OpenItem, Money]] = [(n.item, n.item.open_amount) for n in group]
        found = decompose_with_rule(pairs, bank, self._ruleset, rules=rules)
        if found is None:
            return None
        adjustments, rule = found
        lines = tuple(
            _Line(n, n.item.open_amount.minor, True) for n in sorted(group, key=lambda n: n.item_id)
        )
        kind = PatternKind.ONE_TO_ONE if len(group) == 1 else PatternKind.ONE_TO_MANY
        return _Draft(kind, lines, adjustments, rule)

    def _partials(
        self,
        magnitude: int,
        edges: Sequence[CandidateEdge],
        items: Mapping[str, NormalizedItem],
        covered: frozenset[str],
    ) -> list[_Draft]:
        """Single-item partials; ``covered`` items have a rule-backed settlement instead."""
        out: list[_Draft] = []
        for e in edges:
            item = items[e.item_id]
            if (
                e.strong
                and not item.item.kind.is_credit
                and magnitude < item.item.open_amount.minor
                and e.item_id not in covered
            ):
                out.append(_Draft(PatternKind.PARTIAL, (_Line(item, magnitude, False),), (), None))
        return out

    def _consolidated_partials(
        self,
        txn_id: str,
        magnitude: int,
        edges: Sequence[CandidateEdge],
        items: Mapping[str, NormalizedItem],
        evidence: Mapping[tuple[str, str], EdgeEvidence],
        *,
        search: _Search,
        claim: set[str],
    ) -> list[_Draft]:
        max_group = self._ruleset.patterns.max_group_size
        pool = [
            items[e.item_id]
            for e in edges
            if BlockingKey.REFERENCE in e.keys and not items[e.item_id].item.kind.is_credit
        ]
        if max_group < 2 or len(pool) < 2:
            return []
        max_k = min(max_group, len(pool))
        best_partial = max(self._fixed_amount.values())
        bounds = _Bounds.build(
            txn_id,
            pool,
            evidence,
            amount=dict.fromkeys(range(2, max_k + 1), best_partial),
            prior=self._prior.weight_millibits,
            group_penalty=self._group_penalty,
        )
        sizes = [k for k in range(2, max_k + 1) if bounds.size(k) > 0]
        if not sizes:
            return []  # no consolidated reading of these items can beat leaving t unmatched
        out: list[_Draft] = []
        for part in pool:
            if not any(bounds.forced(part, k) > 0 for k in sizes):
                continue
            part_open = part.item.open_amount.minor
            # Full subset S with 0 < |A| - sum(S) < open(part); |S| = k - 1.
            lo, hi = max(1, magnitude - part_open + 1), magnitude - 1
            others = [n for n in pool if n.item_id != part.item_id]
            max_size = min(sizes[-1] - 1, len(others))
            if lo > hi or max_size < 1:
                continue
            by_id = {n.item_id: n for n in others}
            for keys in self._search(
                others,
                lo,
                hi,
                min_size=sizes[0] - 1,
                max_size=max_size,
                limit=None,
                search=search,
                claim=claim,
                also_claim=(part.item_id,),
            ):
                if len(keys) + 1 not in sizes:
                    continue
                settled = [by_id[k] for k in keys]
                remainder = magnitude - sum(n.item.open_amount.minor for n in settled)
                lines = tuple(
                    sorted(
                        [_Line(n, n.item.open_amount.minor, True) for n in settled]
                        + [_Line(part, remainder, False)],
                        key=lambda line: line.item.item_id,
                    )
                )
                out.append(_Draft(PatternKind.ONE_TO_MANY_WITH_PARTIAL, lines, (), None))
        return out

    # -- scoring -----------------------------------------------------------------------------

    def _u_weight(self, level: str, u: Decimal) -> int:
        key = (level, u)
        weight = self._u_weights.get(key)
        if weight is None:
            weight = self._ruleset.weight_with_u(FEATURE_AMOUNT, level, u)
            self._u_weights[key] = weight
        return weight

    def _amount_term(
        self,
        txn: NormalizedTxn,
        draft: _Draft,
        ctx: MatchContext,
        group_amounts: Sequence[int],
        cache: dict[tuple[str, int, int], ScoreTerm],
    ) -> ScoreTerm:
        """Amount term; group terms depend only on (level, window, size) for one transaction
        and are cached per transaction (a Decimal power per group would dominate scoring)."""
        if draft.kind not in (PatternKind.PARTIAL, PatternKind.ONE_TO_MANY_WITH_PARTIAL) and (
            len(draft.lines) > 1
        ):
            level = "within_rule" if draft.adjustments else "exact"
            window = draft.rule.cap_minor if draft.rule is not None else 0
            key = (level, window, len(draft.lines))
            term = cache.get(key)
            if term is None:
                term = self._compute_amount_term(txn, draft, ctx, group_amounts)
                cache[key] = term
            return term
        return self._compute_amount_term(txn, draft, ctx, group_amounts)

    def _compute_amount_term(
        self,
        txn: NormalizedTxn,
        draft: _Draft,
        ctx: MatchContext,
        group_amounts: Sequence[int],
    ) -> ScoreTerm:
        ruleset = self._ruleset
        bank = txn.txn
        magnitude = abs(bank.amount.minor)
        currency = bank.amount.currency
        direction = Direction.of_amount(bank.amount)
        if draft.kind in (PatternKind.PARTIAL, PatternKind.ONE_TO_MANY_WITH_PARTIAL):
            part = next(line for line in draft.lines if not line.settles)
            open_minor = part.item.item.open_amount.minor
            level = installment_level(
                open_minor, part.amount_minor, ruleset.patterns.max_installments
            )
            lvl = ruleset.level(FEATURE_AMOUNT, level)
            return ScoreTerm(
                feature=FEATURE_AMOUNT,
                level=level,
                weight_millibits=self._fixed_amount[level],
                detail=f"{part.amount_minor} of open {open_minor} minor units on "
                f"{part.item.item_id}",
                m=lvl.m,
                u=lvl.u,
            )
        level = "within_rule" if draft.adjustments else "exact"
        window = draft.rule.cap_minor if draft.rule is not None else 0
        cap = ruleset.level(FEATURE_AMOUNT, level)
        k = len(draft.lines)
        if k == 1:
            n = ctx.population_size(currency, direction)
            count = ctx.population_count(
                currency, direction, magnitude - window, magnitude + window
            )
            u = single_item_u(count, n)
            detail = (
                f"size 1: {count} of {n} open {currency} {direction.value} amounts within "
                f"+/-{window} of {magnitude}; u=(count+1)/(n+1)"
            )
        else:
            spread = spread_r(group_amounts, k)
            u = group_u(window, spread, len(group_amounts), k)
            detail = (
                f"size {k}: n_t={len(group_amounts)}, R_k={spread}, W={window}; "
                f"u=1-(1-min(1,(W+1)/R_k))^C(n_t,k)"
            )
        u_eff = min(u, cap.u)
        return ScoreTerm(
            feature=FEATURE_AMOUNT,
            level=level,
            weight_millibits=self._u_weight(level, u_eff),
            detail=detail,
            m=cap.m,
            u=u_eff,
        )

    def _terms(
        self,
        txn: NormalizedTxn,
        draft: _Draft,
        evidence: Mapping[tuple[str, str], EdgeEvidence],
        ctx: MatchContext,
        *,
        group_amounts: Sequence[int],
        amount_cache: dict[tuple[str, int, int], ScoreTerm],
    ) -> tuple[ScoreTerm, ...]:
        """Every score term of a draft; the score is their sum (``_materialize``)."""
        ruleset = self._ruleset
        terms: list[ScoreTerm] = [
            self._prior,
            self._amount_term(txn, draft, ctx, group_amounts, amount_cache),
        ]
        entity: dict[str, ScoreTerm] = {}
        llm = 0
        for line in draft.lines:
            ev = evidence[(txn.txn_id, line.item.item_id)]
            terms.extend(ev.item_terms)
            entity.setdefault(ev.cluster_id, ev.entity_term)
            llm += ev.llm_millibits
        terms.extend(entity[cluster] for cluster in sorted(entity))
        size = len(draft.lines)
        terms.append(
            ScoreTerm(
                feature=FEATURE_GROUP_SIZE,
                level=group_size_level(size),
                weight_millibits=self._group_penalty[size],
                detail=f"log2(p_{size}/p_1) from group_size_probabilities",
            )
        )
        if draft.adjustments and draft.rule is None:
            raise DefectError(f"adjusted pattern for {txn.txn_id} carries no rule")
        for adjustment in draft.adjustments:
            assert draft.rule is not None
            rule = draft.rule.rule
            terms.append(
                ScoreTerm(
                    feature=FEATURE_ADJUSTMENT,
                    level=adjustment.kind.value,
                    weight_millibits=-rule.penalty_millibits,
                    detail=f"rule {rule.id}: {rule.label}",
                    item_id=adjustment.item_id,
                )
            )
        llm_cap = ruleset.scoring.max_llm_evidence_millibits
        if llm > llm_cap:
            terms.append(
                ScoreTerm(
                    feature=FEATURE_LLM_CAP,
                    level=LEVEL_CLIPPED,
                    weight_millibits=llm_cap - llm,
                    detail=f"language-model evidence {llm} millibits clipped to {llm_cap}",
                )
            )
        return tuple(terms)

    def _materialize(
        self, txn: NormalizedTxn, draft: _Draft, terms: tuple[ScoreTerm, ...]
    ) -> Pattern:
        bank = txn.txn
        currency = bank.amount.currency
        allocations = tuple(
            Allocation(
                item_id=line.item.item_id,
                item_version=line.item.item.version,
                amount=Money(line.amount_minor, currency),
                settles_item=line.settles,
            )
            for line in draft.lines
        )
        adjustments = tuple(
            sorted(draft.adjustments, key=lambda a: (a.kind.value, a.item_id or "", a.rule_id))
        )
        direction = Direction.of_amount(bank.amount)
        allocated = sum(a.amount.minor for a in allocations)
        if allocated != abs(bank.amount.minor) + signed_adjustment_total(adjustments, direction):
            raise DefectError(f"pattern for {txn.txn_id} violates the balance identity")
        return Pattern(
            pattern_id=content_id("pat", txn.txn_id, allocations, adjustments),
            txn_id=txn.txn_id,
            kind=draft.kind,
            allocations=allocations,
            adjustments=adjustments,
            terms=terms,
            score_millibits=sum(t.weight_millibits for t in terms),
        )


def build_pattern_enumerator(ruleset: Ruleset, options: PipelineOptions) -> PatternEnumerator:
    return EvidencePatternEnumerator(ruleset, options)


__all__ = [
    "FEATURE_ADJUSTMENT",
    "FEATURE_AMOUNT",
    "FEATURE_GROUP_SIZE",
    "FEATURE_LLM_CAP",
    "FEATURE_PRIOR",
    "EvidencePatternEnumerator",
    "build_pattern_enumerator",
    "group_u",
    "installment_level",
    "single_item_u",
    "spread_r",
]
