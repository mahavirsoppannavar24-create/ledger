"""Bounded exact subset-sum enumeration.

Find every subset of ``k`` items, ``min_size <= k <= max_size``, whose amounts (positive integers,
minor units) sum into ``[lo, hi]``. This is the combinatorial core of 1:N matching: a
consolidated payment is explained by a set of open items whose balances reach the bank amount
within the adjustment envelope.

Two exact methods, chosen by size:

* **Meet in the middle** (``n <= MITM_MAX_ITEMS``): split the canonically ordered items into two
  halves, enumerate each half's subsets with ``sum <= hi`` and ``size <= max_size`` (sizes and
  bitmasks kept), bucket the second half by size and sort by sum, then for every first-half
  subset binary-search the sums that complete it into the window. Every subset splits uniquely
  into its two half-parts, so each is found exactly once.
* **Depth-first branch and bound** (larger ``n``): combinations in canonical order (amount
  descending, key ascending) with three exact prunes: the running sum already exceeds ``hi``
  (amounts are positive); even the largest remaining items cannot reach ``lo`` (monotone in the
  branch position, so the loop stops); even the smallest remaining items needed to reach
  ``min_size`` overshoot ``hi``.

Both count *nodes* (half-subsets generated, window hits examined, search-tree nodes visited)
against ``max_nodes`` and stop collecting at ``max_results``; exceeding either sets
``overflow`` and the caller must treat the result as incomplete. Without overflow the result is
complete. Results are returned sorted by ``(size, keys)`` so output never depends on input
order; under overflow which subsets were found is deterministic for a given input set because
the search always runs over the canonical order.
"""

from __future__ import annotations

import bisect
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final, Literal

MITM_MAX_ITEMS: Final = 40

Method = Literal["auto", "meet_in_middle", "branch_and_bound"]


@dataclass(frozen=True, slots=True)
class SubsetSearchResult:
    subsets: tuple[tuple[str, ...], ...]  # each sorted by key; list sorted by (size, keys)
    overflow: bool
    overflow_reason: Literal["nodes", "results"] | None
    nodes_explored: int


class _Stop(Exception):
    def __init__(self, reason: Literal["nodes", "results"]) -> None:
        super().__init__(reason)
        self.reason: Literal["nodes", "results"] = reason


class _Budget:
    __slots__ = ("accept", "max_nodes", "max_results", "nodes", "results")

    def __init__(
        self,
        max_nodes: int,
        max_results: int,
        accept: Callable[[tuple[str, ...]], bool] | None,
    ) -> None:
        self.max_nodes = max_nodes
        self.max_results = max_results
        self.accept = accept
        self.nodes = 0
        self.results: list[tuple[str, ...]] = []

    def charge(self, count: int = 1) -> None:
        self.nodes += count
        if self.nodes > self.max_nodes:
            # Report exactly the budget, not how far past it the last batch went.
            self.nodes = self.max_nodes
            raise _Stop("nodes")

    def emit(self, keys: tuple[str, ...]) -> None:
        if self.accept is not None and not self.accept(keys):
            return
        if len(self.results) >= self.max_results:
            raise _Stop("results")
        self.results.append(keys)


def find_subsets(
    items: Sequence[tuple[str, int]],
    lo: int,
    hi: int,
    *,
    min_size: int,
    max_size: int,
    max_nodes: int,
    max_results: int,
    method: Method = "auto",
    accept: Callable[[tuple[str, ...]], bool] | None = None,
) -> SubsetSearchResult:
    """Subsets of ``items`` (``(key, amount)`` pairs) with sizes and sums in range.

    ``keys`` must be unique and amounts positive. ``method`` exists so tests can exercise both
    algorithms on the same instances; production callers leave it at ``auto``.

    ``accept``, when given, is called once for every subset in range (keys sorted); only the
    subsets it accepts are returned and count towards ``max_results``. Pattern enumeration
    uses it to stop after enough *selectable* subsets rather than enough feasible ones.
    """
    keys = [k for k, _ in items]
    if len(set(keys)) != len(keys):
        raise ValueError("subset search keys must be unique")
    if any(type(a) is not int or a <= 0 for _, a in items):
        raise ValueError("subset search amounts must be positive integers")
    if min_size < 1:
        raise ValueError("min_size must be at least 1")
    if max_nodes < 1 or max_results < 1:
        raise ValueError("max_nodes and max_results must be positive")
    max_size = min(max_size, len(items))
    if lo > hi or max_size < min_size or hi < 1:
        return SubsetSearchResult((), False, None, 0)

    ordered = sorted(items, key=lambda kv: (-kv[1], kv[0]))
    budget = _Budget(max_nodes, max_results, accept)
    use_mitm = method == "meet_in_middle" or (method == "auto" and len(ordered) <= MITM_MAX_ITEMS)
    reason: Literal["nodes", "results"] | None = None
    try:
        if use_mitm:
            _meet_in_middle(ordered, lo, hi, min_size=min_size, max_size=max_size, budget=budget)
        else:
            _branch_and_bound(ordered, lo, hi, min_size=min_size, max_size=max_size, budget=budget)
    except _Stop as stop:
        reason = stop.reason
    subsets = tuple(sorted(budget.results, key=lambda s: (len(s), s)))
    return SubsetSearchResult(subsets, reason is not None, reason, budget.nodes)


def _half_subsets(
    half: Sequence[tuple[str, int]], hi: int, max_size: int, budget: _Budget
) -> list[tuple[int, int, int]]:
    """All ``(sum, size, mask)`` of ``half`` with ``sum <= hi`` and ``size <= max_size``."""
    out = [(0, 0, 0)]
    for index, (_, amount) in enumerate(half):
        bit = 1 << index
        grown = [
            (s + amount, c + 1, m | bit) for s, c, m in out if c < max_size and s + amount <= hi
        ]
        budget.charge(len(grown))
        out.extend(grown)
    return out


def _keys(half: Sequence[tuple[str, int]], mask: int) -> list[str]:
    return [half[i][0] for i in range(len(half)) if mask >> i & 1]


def _meet_in_middle(
    ordered: Sequence[tuple[str, int]],
    lo: int,
    hi: int,
    *,
    min_size: int,
    max_size: int,
    budget: _Budget,
) -> None:
    middle = len(ordered) // 2
    left, right = ordered[:middle], ordered[middle:]
    left_subsets = sorted(_half_subsets(left, hi, max_size, budget))
    by_size: dict[int, tuple[list[int], list[int]]] = {}
    for s, c, m in sorted(_half_subsets(right, hi, max_size, budget)):
        sums, masks = by_size.setdefault(c, ([], []))
        sums.append(s)
        masks.append(m)
    for s_left, c_left, m_left in left_subsets:
        for c_right in range(max(0, min_size - c_left), max_size - c_left + 1):
            bucket = by_size.get(c_right)
            if bucket is None:
                continue
            sums, masks = bucket
            start = bisect.bisect_left(sums, lo - s_left)
            stop = bisect.bisect_right(sums, hi - s_left)
            for position in range(start, stop):
                budget.charge()
                chosen = _keys(left, m_left) + _keys(right, masks[position])
                budget.emit(tuple(sorted(chosen)))


def _branch_and_bound(
    ordered: Sequence[tuple[str, int]],
    lo: int,
    hi: int,
    *,
    min_size: int,
    max_size: int,
    budget: _Budget,
) -> None:
    amounts = [a for _, a in ordered]
    negated = [-a for a in amounts]  # ascending, for bisect over the descending amounts
    n = len(amounts)
    prefix = [0] * (n + 1)
    for i, a in enumerate(amounts):
        prefix[i + 1] = prefix[i] + a
    chosen: list[int] = []

    def visit(start: int, total: int) -> None:
        budget.charge()
        size = len(chosen)
        if size >= min_size and lo <= total <= hi:
            budget.emit(tuple(sorted(ordered[i][0] for i in chosen)))
        if size == max_size:
            return
        room = max_size - size - 1  # items still allowed after the next one
        need = max(0, min_size - size - 1)  # items still required after the next one
        smallest_needed = prefix[n] - prefix[n - need] if need else 0
        # First position whose amount still fits under hi; earlier ones overshoot.
        first = bisect.bisect_left(negated, total - hi, lo=start)
        for j in range(first, n):
            if n - j - 1 < need:
                break
            amount = amounts[j]
            largest_after = prefix[min(n, j + 1 + room)] - prefix[j + 1]
            if total + amount + largest_after < lo:
                break  # later positions have smaller amounts and smaller tails
            if total + amount + smallest_needed > hi:
                continue  # later positions are smaller and may fit
            chosen.append(j)
            visit(j + 1, total + amount)
            chosen.pop()

    visit(0, 0)


__all__ = ["MITM_MAX_ITEMS", "Method", "SubsetSearchResult", "find_subsets"]
