"""CONTESTED is raised only for items an overflowed transaction could still use.

An overflowed transaction's enumeration is incomplete. The items its *missing* patterns could
use are those of full-settlement groups in its amount window (REFERENCE/ENTITY edges), of
consolidated payments with one part-paid item (REFERENCE edges), or any of its candidates when
its pattern list may have been cut at the per-transaction limit. Its other candidates must not
hold back anyone else's decision.
"""

from __future__ import annotations

import itertools
from collections.abc import Sequence

from hypothesis import given
from hypothesis import strategies as st

from engine.solver.solver_kit import make_ctx, make_pattern, ruleset_with
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    BlockingKey,
    CandidateEdge,
    ChosenPattern,
    Component,
    ComponentSolution,
    MatchDecision,
    Outcome,
    Pattern,
    PatternSet,
    PipelineOptions,
    SolveStatus,
    TxnPatterns,
)
from ledger.domain import BankTransaction, Counterparty, OpenItem
from ledger.engine.adjustments import envelope
from ledger.engine.margins import overflow_claims
from ledger.engine.solver import build_classifier
from testkit.builders import counterparty, item, txn
from testkit.builders import example_ruleset as _example_ruleset

REF = frozenset({BlockingKey.REFERENCE})
ENTITY = frozenset({BlockingKey.ENTITY})
AMOUNT = frozenset({BlockingKey.AMOUNT})

ACME = counterparty("Acme Corp")
LUMP = txn("1000.00", "ACH CREDIT ACME CORP", booked=1)


def _window(ruleset: Ruleset, bank: BankTransaction = LUMP) -> tuple[int, int]:
    magnitude = abs(bank.amount.minor)
    env = envelope(bank, ruleset)
    return max(1, magnitude - env.minus_minor), magnitude + env.plus_minor


def _minor(party: Counterparty, minor: int, n: int) -> OpenItem:
    return item(party, f"{minor // 100}.{minor % 100:02d}", doc_number=f"INV-{n:03d}")


def _classify(
    ruleset: Ruleset,
    *,
    txns: Sequence[BankTransaction],
    items: Sequence[OpenItem],
    edges: Sequence[tuple[BankTransaction, OpenItem, frozenset[BlockingKey]]],
    patterns: dict[str, list[Pattern]],
    chosen: dict[str, Pattern],
    overflowed: frozenset[str],
    claimable: frozenset[str] | None = None,
) -> dict[str, MatchDecision]:
    txn_ids = tuple(sorted(t.txn_id for t in txns))
    component = Component(
        component_id="comp_test",
        txn_ids=txn_ids,
        item_ids=tuple(sorted(i.item_id for i in items)),
        edges=tuple(
            sorted(
                (
                    CandidateEdge(t.txn_id, i.item_id, keys, BlockingKey.AMOUNT not in keys)
                    for t, i, keys in edges
                ),
                key=lambda e: (e.txn_id, e.item_id),
            )
        ),
    )
    pattern_set = PatternSet(
        component.component_id,
        {
            t: TxnPatterns(
                txn_id=t,
                patterns=tuple(
                    sorted(patterns.get(t, ()), key=lambda p: (-p.score_millibits, p.pattern_id))
                ),
                overflow=t in overflowed,
                feasible_counts={},
                nodes_explored=1,
                claimable_item_ids=claimable if t in overflowed else None,
            )
            for t in txn_ids
        },
    )
    picks = tuple(
        ChosenPattern(t, p, p.score_millibits, (None,)) for t, p in sorted(chosen.items())
    )
    solution = ComponentSolution(
        component_id=component.component_id,
        status=SolveStatus.OPTIMAL,
        objective_millibits=sum(c.pattern.score_millibits for c in picks),
        chosen=picks,
    )
    classifier = build_classifier(ruleset, PipelineOptions())
    ctx = make_ctx(ruleset, txns, items, [ACME])
    return {d.txn_id: d for d in classifier.classify(component, pattern_set, solution, ctx)}


def _scenario(
    ruleset: Ruleset, claimable: frozenset[str] | None = None
) -> tuple[dict[str, MatchDecision], dict[str, str]]:
    """``LUMP`` overflowed. Its candidates:

    * ``big``: entity edge, open balance above the group window -> no missing pattern uses it;
    * ``amt``: amount-only edge -> only a size-1 settlement, which is always enumerated;
    * ``small``: entity edge, joins ``rest`` in a group inside the window -> claimable.

    Three other transactions each pay one of ``big``, ``amt``, ``small`` exactly.
    """
    _, hi = _window(ruleset)
    magnitude = abs(LUMP.amount.minor)
    big = _minor(ACME, hi + 1, 1)
    amt = _minor(ACME, magnitude, 2)
    small = _minor(ACME, 40_000, 3)
    rest = _minor(ACME, magnitude - 40_000, 4)
    pays_big = txn(f"{big.open_amount.minor // 100}.{big.open_amount.minor % 100:02d}", "ACME 1")
    pays_amt = txn("1000.00", "ACME 2", booked=2)
    pays_small = txn("400.00", "ACME 3")
    payers = {pays_big.txn_id: "big", pays_amt.txn_id: "amt", pays_small.txn_id: "small"}
    exact = {
        pays_big.txn_id: make_pattern(pays_big, [(big, big.open_amount.minor)], 9000),
        pays_amt.txn_id: make_pattern(pays_amt, [(amt, amt.open_amount.minor)], 9000),
        pays_small.txn_id: make_pattern(pays_small, [(small, small.open_amount.minor)], 9000),
    }
    group = make_pattern(
        LUMP, [(small, small.open_amount.minor), (rest, rest.open_amount.minor)], 5000
    )
    decisions = _classify(
        ruleset,
        txns=[LUMP, pays_big, pays_amt, pays_small],
        items=[big, amt, small, rest],
        edges=[
            (LUMP, big, ENTITY),
            (LUMP, amt, AMOUNT),
            (LUMP, small, ENTITY),
            (LUMP, rest, ENTITY),
            (pays_big, big, ENTITY),
            (pays_amt, amt, ENTITY),
            (pays_small, small, ENTITY),
        ],
        patterns={LUMP.txn_id: [group], **{t: [p] for t, p in exact.items()}},
        chosen=exact,
        overflowed=frozenset({LUMP.txn_id}),
        claimable=claimable,
    )
    return decisions, {payers[t]: t for t in payers}


def test_out_of_window_and_amount_only_candidates_do_not_contest(ruleset: Ruleset) -> None:
    decisions, by_name = _scenario(ruleset)
    assert decisions[LUMP.txn_id].outcome is Outcome.COMBINATORIAL
    assert decisions[by_name["big"]].outcome is Outcome.PROPOSE
    assert decisions[by_name["amt"]].outcome is Outcome.PROPOSE
    contested = decisions[by_name["small"]]
    assert contested.outcome is Outcome.CONTESTED
    lo, hi = _window(ruleset)
    # The exception names the overflowed transaction and the window that makes the item
    # contestable.
    assert LUMP.txn_id in contested.reasons[0]
    assert any(f"[{lo}, {hi}] minor units" in r and LUMP.txn_id in r for r in contested.reasons)


def test_enumerator_claimable_set_narrows_claims(ruleset: Ruleset) -> None:
    # Regression (algorithm 4): the enumerator knows which items a missing pattern that could
    # score above 0 may use. ``small`` is inside the group window but outside that set (it
    # cannot be part of any selectable group), so it is not contested and its own exact match
    # is proposed.
    decisions, by_name = _scenario(ruleset, claimable=frozenset())
    assert decisions[LUMP.txn_id].outcome is Outcome.COMBINATORIAL
    for name in ("big", "amt", "small"):
        assert decisions[by_name[name]].outcome is Outcome.PROPOSE


def test_a_possibly_truncated_pattern_list_claims_every_candidate(ruleset: Ruleset) -> None:
    # One kept pattern at a limit of one: lower-scored patterns of any family may have been cut.
    capped = ruleset_with(ruleset, patterns={"max_patterns_per_transaction": 1})
    decisions, by_name = _scenario(capped)
    for name in ("big", "amt", "small"):
        assert decisions[by_name[name]].outcome is Outcome.CONTESTED
        assert "per-transaction limit" in decisions[by_name[name]].reasons[1]


def test_consolidated_partial_claims_reference_items_only(ruleset: Ruleset) -> None:
    magnitude = abs(LUMP.amount.minor)
    _, hi = _window(ruleset)
    part = _minor(ACME, 3 * hi, 1)  # too large for any group; could be the part-paid item
    settled = _minor(ACME, magnitude // 4, 2)  # could be settled alongside it
    beyond = _minor(ACME, 3 * hi + 7, 3)  # entity edge only: no consolidated pattern uses it
    edges = [
        CandidateEdge(LUMP.txn_id, part.item_id, REF, True),
        CandidateEdge(LUMP.txn_id, settled.item_id, REF, True),
        CandidateEdge(LUMP.txn_id, beyond.item_id, ENTITY, True),
    ]
    ctx = make_ctx(ruleset, [LUMP], [part, settled, beyond], [ACME])
    tp = TxnPatterns(LUMP.txn_id, (), True, {}, 1)
    claimed = {c.item_id: c.reason for c in overflow_claims(LUMP.txn_id, edges, tp, ctx)}
    assert set(claimed) == {part.item_id, settled.item_id}
    assert "consolidated payment" in claimed[part.item_id]

    no_partials = ruleset_with(ruleset, patterns={"allow_partial": False})
    ctx = make_ctx(no_partials, [LUMP], [part, settled, beyond], [ACME])
    assert overflow_claims(LUMP.txn_id, edges, tp, ctx) == ()


_RULESET = _example_ruleset()
_LO, _HI = _window(_RULESET)


@given(
    amounts=st.lists(
        st.one_of(st.integers(1, _HI + 500), st.integers(_LO // 3, _HI // 2)),
        min_size=1,
        max_size=7,
    ),
    max_group=st.integers(2, 4),
)
def test_group_claims_equal_brute_force_membership(amounts: list[int], max_group: int) -> None:
    """With entity edges only, the claimed set is exactly the set of items that belong to some
    subset of size 2..max_group whose open balances sum into the window."""
    probabilities = _RULESET.patterns.group_size_probabilities[:max_group]
    ruleset = ruleset_with(
        _RULESET,
        patterns={"max_group_size": max_group, "group_size_probabilities": probabilities},
    )
    items = [_minor(ACME, a, n) for n, a in enumerate(amounts)]
    edges = [CandidateEdge(LUMP.txn_id, i.item_id, ENTITY, True) for i in items]
    ctx = make_ctx(ruleset, [LUMP], items, [ACME])
    tp = TxnPatterns(LUMP.txn_id, (), True, {}, 1)
    claimed = {c.item_id for c in overflow_claims(LUMP.txn_id, edges, tp, ctx)}
    expected: set[str] = set()
    for k in range(2, min(max_group, len(items)) + 1):
        for group in itertools.combinations(items, k):
            if _LO <= sum(i.open_amount.minor for i in group) <= _HI:
                expected.update(i.item_id for i in group)
    assert claimed == expected
