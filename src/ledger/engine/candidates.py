"""Candidate generation: a sparse bipartite graph of plausible (transaction, item) pairs.

The exact methods downstream (subset search, CP-SAT) are only feasible on small components, so
this stage never considers all pairs. Each transaction looks up items through three indexes and
keeps a pair only when at least one *blocking key* holds:

* ``REFERENCE`` -- a transaction reference equals an item reference (doc number or any
  canonical item reference), or their trailing digit runs agree on >= 4 digits;
* ``ENTITY`` -- the item's entity cluster is among the transaction's entity matches (every
  match the resolver reports is at least ``weak``);
* ``AMOUNT`` -- the item's open amount lies in the transaction's adjustment envelope
  ``[|A| - W-, |A| + W+]`` (sorted amounts per (currency, direction), two binary searches).

A keyed pair becomes an edge only if it is *eligible*: same currency, the item's direction is
the one the bank amount settles (``Direction.of_amount``), and the booked date lies in the
direction's window ``[issue - days_before_issue, due + days_after_due]`` (due = ``due_date`` or
issue + ``default_net_days``). Each transaction then keeps its best
``max_candidates_per_transaction`` edges ranked by

    (has REFERENCE, entity level, open amount outside the envelope,
     |open - |A|| when inside it, |booked - due|, item id)

The first two components order edges by the evidence weights that dominate a pattern's score.
The amount components matter for a payer with more open items than the cap (a tenant with a
long rent ledger, a general contractor with many progress bills): only an item whose open
amount lies in the envelope can settle the payment alone, so those items, nearest amount first,
are kept ahead of items that merely fit by date and could only take part in a group or a
partial. An exact-amount item can therefore be cut only by at least ``cap`` edges with a
reference, a stronger entity level, or the same tier and an amount at least as close. Union-find
over the edges yields connected components, solved independently downstream.

Oversized components are sparsified: every edge gets an upper bound on the score of any
single-item pattern it can support (prior + its exact reference/date/memo/entity weights + the
largest amount weight a single item can earn, u >= 2/(n+1) because the item itself is in the
population); edges below a threshold are dropped, the threshold rising in steps of
``sparsify_step_millibits``, and the remainder re-split. Group patterns are not bounded per edge
(their amount evidence depends on the whole group), so sparsification can remove a group
explanation; that is the documented price of making an oversized component tractable. A
component that cannot be brought under the caps without dropping every edge is emitted with
``oversized=True`` and the solver's deterministic budget decides (exhaustion -> abstention).

Statistics: ``pairs_possible`` is the number of same-currency, same-direction pairs, computed
arithmetically; ``edges_dropped_window`` counts keyed same-currency/direction pairs outside the
date window; ``edges_dropped_topk`` and ``edges_dropped_sparsify`` count the other two prunes;
``edges_dropped_topk_in_envelope`` counts top-k drops of items that could have settled the
payment alone. ``pruned_txn_ids`` names transactions that had edges and lost all of them to
sparsification, so the pipeline can report them as not considered rather than unmatched.
"""

from __future__ import annotations

import bisect
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, localcontext

from ledger.canonical import content_id
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    BlockingKey,
    CandidateEdge,
    CandidateGenerator,
    CandidateGraph,
    CandidateStats,
    Component,
    MatchContext,
    NormalizedItem,
    NormalizedTxn,
    PipelineOptions,
)
from ledger.domain import Direction
from ledger.engine.adjustments import DECIMAL_PRECISION, check_adjustment_caps, envelope
from ledger.engine.scoring import (
    ENTITY_RANK,
    ENTITY_RANK_NONE,
    EvidenceTables,
    ReferenceIndex,
    cluster_map,
    due_date,
    edge_evidence,
)

STRONG_ENTITY_LEVELS = frozenset({"alias_exact", "strong"})


# ============================================================================================
# Eligibility
# ============================================================================================


def date_window(item: NormalizedItem, ruleset: Ruleset) -> tuple[date, date]:
    rules = ruleset.candidates
    window = (
        rules.receivable_window
        if item.item.direction is Direction.RECEIVABLE
        else rules.payable_window
    )
    due = due_date(item.item, rules.default_net_days)
    return (
        item.item.issue_date - timedelta(days=window.days_before_issue),
        due + timedelta(days=window.days_after_due),
    )


def same_side(txn: NormalizedTxn, item: NormalizedItem) -> bool:
    amount = txn.txn.amount
    return (
        amount.currency == item.item.open_amount.currency
        and amount.minor != 0
        and item.item.direction is Direction.of_amount(amount)
    )


def eligible(txn: NormalizedTxn, item: NormalizedItem, ruleset: Ruleset) -> bool:
    """Currency, direction and date-window eligibility of a pair."""
    if not same_side(txn, item):
        return False
    first, last = date_window(item, ruleset)
    return first <= txn.txn.booked_date <= last


# ============================================================================================
# Indexes
# ============================================================================================


@dataclass(frozen=True, slots=True)
class _AmountIndex:
    amounts: tuple[int, ...]  # ascending
    item_ids: tuple[str, ...]  # parallel to amounts; ties ordered by id

    def between(self, lo: int, hi: int) -> Sequence[str]:
        return self.item_ids[
            bisect.bisect_left(self.amounts, lo) : bisect.bisect_right(self.amounts, hi)
        ]


def _amount_indexes(
    items: Sequence[NormalizedItem],
) -> dict[tuple[str, Direction], _AmountIndex]:
    buckets: dict[tuple[str, Direction], list[tuple[int, str]]] = {}
    for n in items:
        key = (n.item.open_amount.currency, n.item.direction)
        buckets.setdefault(key, []).append((n.item.open_amount.minor, n.item_id))
    out: dict[tuple[str, Direction], _AmountIndex] = {}
    for key, entries in buckets.items():
        entries.sort()
        out[key] = _AmountIndex(tuple(a for a, _ in entries), tuple(i for _, i in entries))
    return out


# ============================================================================================
# Union-find
# ============================================================================================


class _UnionFind:
    __slots__ = ("parent",)

    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        parent = self.parent
        parent.setdefault(x, x)
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:  # path compression
            parent[x], x = root, parent[x]
        return root

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            # Deterministic orientation keeps the structure independent of edge order.
            if rb < ra:
                ra, rb = rb, ra
            self.parent[rb] = ra


def split_components(edges: Iterable[CandidateEdge]) -> list[list[CandidateEdge]]:
    """Connected components of the bipartite edge set, each sorted by (txn_id, item_id)."""
    ordered = sorted(edges, key=lambda e: (e.txn_id, e.item_id))
    uf = _UnionFind()
    for e in ordered:
        uf.union("t:" + e.txn_id, "i:" + e.item_id)
    groups: dict[str, list[CandidateEdge]] = {}
    for e in ordered:
        groups.setdefault(uf.find("t:" + e.txn_id), []).append(e)
    return [groups[root] for root in sorted(groups)]


def make_component(edges: Sequence[CandidateEdge], *, oversized: bool = False) -> Component:
    txn_ids = tuple(sorted({e.txn_id for e in edges}))
    item_ids = tuple(sorted({e.item_id for e in edges}))
    return Component(
        component_id=content_id("comp", txn_ids, item_ids),
        txn_ids=txn_ids,
        item_ids=item_ids,
        edges=tuple(sorted(edges, key=lambda e: (e.txn_id, e.item_id))),
        oversized=oversized,
    )


# ============================================================================================
# Generator
# ============================================================================================


@dataclass(slots=True)
class _Counters:
    window: int = 0
    topk: int = 0
    topk_in_envelope: int = 0
    sparsify: int = 0
    rounds: int = 0


class BlockedCandidateGenerator:
    """``CandidateGenerator`` with reference, entity and amount blocking."""

    def __init__(self, ruleset: Ruleset, options: PipelineOptions) -> None:
        check_adjustment_caps(ruleset)
        self._ruleset = ruleset
        self._tables = EvidenceTables.build(ruleset)
        # Best single-item amount weight by population size (a pure function of n).
        self._amount_bounds: dict[int, int] = {}

    # -- public ------------------------------------------------------------------------------

    def generate(self, ctx: MatchContext) -> CandidateGraph:
        txns = [ctx.txns[k] for k in sorted(ctx.txns)]
        items = [ctx.items[k] for k in sorted(ctx.items)]
        clusters = cluster_map(ctx)
        ref_index = ReferenceIndex.build(items)
        amount_index = _amount_indexes(items)
        by_cluster: dict[str, list[str]] = {}
        for n in items:
            cluster = clusters.get(n.item_id)
            if cluster is not None:
                by_cluster.setdefault(cluster, []).append(n.item_id)

        counters = _Counters()
        edges: list[CandidateEdge] = []
        for txn in txns:
            edges.extend(
                self._edges_for(
                    txn,
                    ctx,
                    ref_index=ref_index,
                    amount_index=amount_index,
                    by_cluster=by_cluster,
                    clusters=clusters,
                    counters=counters,
                )
            )

        kept: list[Component] = []
        for group in split_components(edges):
            kept.extend(self._fit(group, ctx, ref_index, clusters, counters))
        kept.sort(key=lambda c: c.component_id)
        connected = {t for c in kept for t in c.txn_ids}
        had_edges = {e.txn_id for e in edges}

        txn_sides = Counter(
            (t.txn.amount.currency, Direction.of_amount(t.txn.amount)) for t in txns
        )
        item_sides = Counter((n.item.open_amount.currency, n.item.direction) for n in items)
        pairs_possible = sum(count * item_sides.get(side, 0) for side, count in txn_sides.items())
        return CandidateGraph(
            components=tuple(kept),
            isolated_txn_ids=tuple(t.txn_id for t in txns if t.txn_id not in connected),
            pruned_txn_ids=tuple(
                t.txn_id for t in txns if t.txn_id in had_edges and t.txn_id not in connected
            ),
            stats=CandidateStats(
                pairs_possible=pairs_possible,
                edges_kept=sum(len(c.edges) for c in kept),
                edges_dropped_window=counters.window,
                edges_dropped_topk=counters.topk,
                edges_dropped_sparsify=counters.sparsify,
                sparsify_rounds=counters.rounds,
                edges_dropped_topk_in_envelope=counters.topk_in_envelope,
            ),
        )

    # -- per transaction ---------------------------------------------------------------------

    def _edges_for(
        self,
        txn: NormalizedTxn,
        ctx: MatchContext,
        *,
        ref_index: ReferenceIndex,
        amount_index: Mapping[tuple[str, Direction], _AmountIndex],
        by_cluster: Mapping[str, Sequence[str]],
        clusters: Mapping[str, str],
        counters: _Counters,
    ) -> list[CandidateEdge]:
        ruleset = self._ruleset
        amount = txn.txn.amount
        direction = Direction.of_amount(amount)
        magnitude = abs(amount.minor)
        env = envelope(txn.txn, ruleset)
        lo, hi = magnitude - env.minus_minor, magnitude + env.plus_minor

        keys: dict[str, set[BlockingKey]] = {}
        for token in txn.refs:
            for item_id in ref_index.exact_items(token.canonical):
                keys.setdefault(item_id, set()).add(BlockingKey.REFERENCE)
            for item_id in ref_index.suffix_items(token.canonical):
                keys.setdefault(item_id, set()).add(BlockingKey.REFERENCE)
        entity_level: dict[str, str] = {}
        for match in ctx.resolution.txn_matches.get(txn.txn_id, ()):
            # Matches are ranked best-first; keep the first level seen per cluster.
            entity_level.setdefault(match.cluster_id, match.level)
            for item_id in by_cluster.get(match.cluster_id, ()):
                keys.setdefault(item_id, set()).add(BlockingKey.ENTITY)
        index = amount_index.get((amount.currency, direction))
        if index is not None:
            for item_id in index.between(lo, hi):
                keys.setdefault(item_id, set()).add(BlockingKey.AMOUNT)

        ranked: list[tuple[tuple[int, int, int, int, int, str], CandidateEdge]] = []
        for item_id in sorted(keys):
            item = ctx.items[item_id]
            if not same_side(txn, item):
                continue  # not a possible pair at all (other currency or direction)
            if not eligible(txn, item, ruleset):
                counters.window += 1
                continue
            edge_keys = keys[item_id]
            open_minor = item.item.open_amount.minor
            in_envelope = lo <= open_minor <= hi
            if in_envelope:
                edge_keys.add(BlockingKey.AMOUNT)
            level = entity_level.get(clusters.get(item_id, ""))
            strong = BlockingKey.REFERENCE in edge_keys or (
                ruleset.patterns.partial_requires == "reference_or_entity"
                and level in STRONG_ENTITY_LEVELS
            )
            gap = abs(
                (
                    txn.txn.booked_date - due_date(item.item, ruleset.candidates.default_net_days)
                ).days
            )
            rank = (
                0 if BlockingKey.REFERENCE in edge_keys else 1,
                ENTITY_RANK.get(level, ENTITY_RANK_NONE) if level else ENTITY_RANK_NONE,
                # Within one evidence tier, items that can settle the payment on their own
                # (open amount in the adjustment envelope) come first, closest amount first, so
                # an exact-amount item is never cut in favour of items that only fit by date.
                0 if in_envelope else 1,
                abs(open_minor - magnitude) if in_envelope else 0,
                gap,
                item_id,
            )
            ranked.append((rank, CandidateEdge(txn.txn_id, item_id, frozenset(edge_keys), strong)))
        ranked.sort(key=lambda pair: pair[0])
        cap = ruleset.candidates.max_candidates_per_transaction
        counters.topk += max(0, len(ranked) - cap)
        counters.topk_in_envelope += sum(
            1 for _, edge in ranked[cap:] if BlockingKey.AMOUNT in edge.keys
        )
        return [edge for _, edge in ranked[:cap]]

    # -- component size caps -----------------------------------------------------------------

    def _fits(self, edges: Sequence[CandidateEdge]) -> bool:
        rules = self._ruleset.candidates
        txn_count = len({e.txn_id for e in edges})
        return (
            txn_count <= rules.max_component_transactions
            and len(edges) <= rules.max_component_edges
        )

    def _fit(
        self,
        group: list[CandidateEdge],
        ctx: MatchContext,
        ref_index: ReferenceIndex,
        clusters: Mapping[str, str],
        counters: _Counters,
    ) -> list[Component]:
        if self._fits(group):
            return [make_component(group)]
        step = self._ruleset.candidates.sparsify_step_millibits
        bounds = {
            (e.txn_id, e.item_id): self.edge_bound(e, ctx, ref_index, clusters) for e in group
        }
        out: list[Component] = []
        work: list[list[CandidateEdge]] = [group]
        while work:
            current = work.pop()
            if self._fits(current):
                out.append(make_component(current))
                continue
            values = [bounds[(e.txn_id, e.item_id)] for e in current]
            # Smallest multiple of the step above the weakest edge: every round drops something.
            threshold = (min(values) // step + 1) * step
            if threshold > max(values):
                # Raising the threshold further would drop every edge of the component.
                out.append(make_component(current, oversized=True))
                continue
            kept = [e for e in current if bounds[(e.txn_id, e.item_id)] >= threshold]
            counters.sparsify += len(current) - len(kept)
            counters.rounds += 1
            work.extend(split_components(kept))
        return out

    def edge_bound(
        self,
        edge: CandidateEdge,
        ctx: MatchContext,
        ref_index: ReferenceIndex,
        clusters: Mapping[str, str],
    ) -> int:
        """Upper bound (millibits) on the score of any single-item pattern on ``edge``."""
        txn = ctx.txns[edge.txn_id]
        item = ctx.items[edge.item_id]
        evidence = edge_evidence(
            txn, item, ctx, tables=self._tables, index=ref_index, cluster_of_item=clusters
        )
        return (
            self._tables.prior_millibits
            + evidence.item_millibits
            + evidence.entity_term.weight_millibits
            + self._best_single_amount(ctx, item)
        )

    def _best_single_amount(self, ctx: MatchContext, item: NormalizedItem) -> int:
        n = ctx.population_size(item.item.open_amount.currency, item.item.direction)
        cached = self._amount_bounds.get(n)
        if cached is not None:
            return cached
        with localcontext() as dctx:
            dctx.prec = DECIMAL_PRECISION
            u_floor = Decimal(2) / Decimal(n + 1)
        computed = max(
            self._ruleset.weight_with_u("amount", level, u_floor)
            for level in ("exact", "within_rule")
        )
        bound = max(
            computed,
            self._tables.best("amount", ("partial_equal_installment", "partial_other")),
        )
        self._amount_bounds[n] = bound
        return bound


def build_candidate_generator(ruleset: Ruleset, options: PipelineOptions) -> CandidateGenerator:
    return BlockedCandidateGenerator(ruleset, options)


__all__ = [
    "STRONG_ENTITY_LEVELS",
    "BlockedCandidateGenerator",
    "build_candidate_generator",
    "date_window",
    "eligible",
    "make_component",
    "same_side",
    "split_components",
]
