"""Exact subset-sum enumeration: completeness against brute force, limits, determinism."""

from __future__ import annotations

import random
from itertools import combinations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ledger.engine.subset_sum import MITM_MAX_ITEMS, find_subsets

BIG = 10**9


def brute(
    items: list[tuple[str, int]], lo: int, hi: int, min_size: int, max_size: int
) -> set[tuple[str, ...]]:
    out: set[tuple[str, ...]] = set()
    for k in range(min_size, max_size + 1):
        for combo in combinations(items, k):
            if lo <= sum(a for _, a in combo) <= hi:
                out.add(tuple(sorted(key for key, _ in combo)))
    return out


@st.composite
def instances(draw: st.DrawFn) -> tuple[list[tuple[str, int]], int, int, int, int]:
    amounts = draw(st.lists(st.integers(1, 60), max_size=12))
    items = [(f"k{i:02d}", a) for i, a in enumerate(amounts)]
    lo = draw(st.integers(0, 250))
    hi = lo + draw(st.integers(0, 40))
    min_size = draw(st.integers(1, 3))
    max_size = draw(st.integers(min_size, 7))
    return items, lo, hi, min_size, max_size


@given(instances(), st.sampled_from(["meet_in_middle", "branch_and_bound", "auto"]))
def test_complete_against_brute_force(instance, method) -> None:  # type: ignore[no-untyped-def]
    items, lo, hi, min_size, max_size = instance
    result = find_subsets(
        items,
        lo,
        hi,
        min_size=min_size,
        max_size=max_size,
        max_nodes=BIG,
        max_results=BIG,
        method=method,
    )
    assert not result.overflow
    assert set(result.subsets) == brute(items, lo, hi, min_size, max_size)
    assert len(set(result.subsets)) == len(result.subsets), "every subset exactly once"
    assert list(result.subsets) == sorted(result.subsets, key=lambda s: (len(s), s))


@given(instances(), st.randoms(use_true_random=False))
def test_output_is_invariant_to_input_order(instance, rnd) -> None:  # type: ignore[no-untyped-def]
    items, lo, hi, min_size, max_size = instance
    shuffled = list(items)
    rnd.shuffle(shuffled)
    kwargs = {"min_size": min_size, "max_size": max_size, "max_nodes": 50, "max_results": 5}
    # Even under limits the result is a function of the item set, not of its order.
    assert find_subsets(items, lo, hi, **kwargs) == find_subsets(shuffled, lo, hi, **kwargs)


@given(instances(), st.integers(1, 40), st.integers(1, 6))
def test_limits_set_overflow_and_never_return_wrong_subsets(instance, nodes, results) -> None:  # type: ignore[no-untyped-def]
    items, lo, hi, min_size, max_size = instance
    full = brute(items, lo, hi, min_size, max_size)
    for method in ("meet_in_middle", "branch_and_bound"):
        limited = find_subsets(
            items,
            lo,
            hi,
            min_size=min_size,
            max_size=max_size,
            max_nodes=nodes,
            max_results=results,
            method=method,  # type: ignore[arg-type]
        )
        assert set(limited.subsets) <= full
        assert limited.nodes_explored <= nodes
        assert len(limited.subsets) <= results
        if not limited.overflow:
            assert set(limited.subsets) == full
        else:
            assert limited.overflow_reason in ("nodes", "results")


def test_result_cap_is_exact() -> None:
    items = [(f"k{i}", 10) for i in range(4)]  # C(4,2) = 6 pairs sum to 20
    exact = find_subsets(items, 20, 20, min_size=2, max_size=2, max_nodes=BIG, max_results=6)
    assert not exact.overflow and len(exact.subsets) == 6
    capped = find_subsets(items, 20, 20, min_size=2, max_size=2, max_nodes=BIG, max_results=5)
    assert capped.overflow and capped.overflow_reason == "results"
    assert len(capped.subsets) == 5


def test_tiny_node_budget_overflows_deterministically() -> None:
    items = [(f"k{i:02d}", 100 + i) for i in range(30)]
    runs = [
        find_subsets(items, 500, 520, min_size=2, max_size=6, max_nodes=25, max_results=BIG)
        for _ in range(3)
    ]
    assert runs[0].overflow and runs[0].overflow_reason == "nodes"
    assert runs[0].nodes_explored == 25
    assert runs[0] == runs[1] == runs[2]


def test_large_instances_use_branch_and_bound_and_find_planted_solutions() -> None:
    rng = random.Random(7)
    items = [(f"k{i:03d}", rng.randint(10_000, 90_000)) for i in range(MITM_MAX_ITEMS + 20)]
    planted = [items[3], items[17], items[44]]
    target = sum(a for _, a in planted)
    result = find_subsets(
        items, target, target, min_size=3, max_size=3, max_nodes=BIG, max_results=BIG
    )
    assert not result.overflow
    assert tuple(sorted(k for k, _ in planted)) in result.subsets
    amounts = dict(items)
    assert all(sum(amounts[k] for k in s) == target and len(s) == 3 for s in result.subsets)
    # Same answer as meet-in-the-middle on the same instance restricted to sizes it handles.
    mitm = find_subsets(
        items[:40],
        target,
        target,
        min_size=3,
        max_size=3,
        max_nodes=BIG,
        max_results=BIG,
        method="meet_in_middle",
    )
    dfs = find_subsets(
        items[:40],
        target,
        target,
        min_size=3,
        max_size=3,
        max_nodes=BIG,
        max_results=BIG,
        method="branch_and_bound",
    )
    assert mitm.subsets == dfs.subsets


def test_int64_scale_amounts_are_exact() -> None:
    big = 2**62
    items = [("a", big), ("b", big + 1), ("c", 3), ("d", 2**63 - 1)]
    for method in ("meet_in_middle", "branch_and_bound"):
        result = find_subsets(
            items,
            2 * big + 1,
            2 * big + 1,
            min_size=1,
            max_size=4,
            max_nodes=BIG,
            max_results=BIG,
            method=method,  # type: ignore[arg-type]
        )
        assert result.subsets == (("a", "b"),)


def test_degenerate_windows_and_invalid_input() -> None:
    assert (
        find_subsets([], 0, 10, min_size=1, max_size=3, max_nodes=10, max_results=10).subsets == ()
    )
    assert (
        find_subsets(
            [("a", 5)], 10, 1, min_size=1, max_size=1, max_nodes=10, max_results=10
        ).subsets
        == ()
    )
    with pytest.raises(ValueError, match="unique"):
        find_subsets([("a", 1), ("a", 2)], 0, 3, min_size=1, max_size=2, max_nodes=9, max_results=9)
    with pytest.raises(ValueError, match="positive"):
        find_subsets([("a", 0)], 0, 3, min_size=1, max_size=2, max_nodes=9, max_results=9)
    with pytest.raises(ValueError, match="min_size"):
        find_subsets([("a", 1)], 0, 3, min_size=0, max_size=2, max_nodes=9, max_results=9)
