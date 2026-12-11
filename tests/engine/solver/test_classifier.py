"""Classification order, table-driven: the first matching rule wins (``ThresholdClassifier``)."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from engine.solver.solver_kit import (
    Instance,
    InstanceSpec,
    build_instance,
    make_component,
    ruleset_with,
)
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    ChosenPattern,
    ComponentSolution,
    MatchDecision,
    Outcome,
    PipelineOptions,
    SolveStatus,
)
from ledger.engine.margins import MARGIN_LOWER_BOUND_REASON
from ledger.engine.solver import build_classifier

# Items A, B, C (open 500 each).
#   t0: A 9000, B 5000      t1: C 9000      t2: B 7000
SPEC = InstanceSpec(
    item_open=(500, 500, 500),
    txn_patterns=(
        ((((0, 500),), 9000, 0), (((1, 500),), 5000, 0)),
        ((((2, 500),), 9000, 0),),
        ((((1, 500),), 7000, 0),),
    ),
)


@pytest.fixture
def ruleset(ruleset: Ruleset) -> Ruleset:
    """The rows below were written for a 6000 mb proposal threshold (rule set 1.2.0); pin it so
    they test the classification order, not the shipped default."""
    return ruleset_with(ruleset, classification={"propose_min_millibits": 6000})


@dataclass(frozen=True)
class Row:
    name: str
    chosen: dict[int, tuple[int, int]]  # txn index -> (pattern rank, margin)
    expected: tuple[Outcome, Outcome, Outcome]
    status: SolveStatus = SolveStatus.OPTIMAL
    overflow: frozenset[int] = frozenset()
    abstention: bool = True
    lower_bound: frozenset[int] = field(default_factory=frozenset)


ROWS = [
    Row(
        "budget exhausted beats everything",
        {0: (0, 0), 1: (0, 9000)},
        (Outcome.BUDGET_EXHAUSTED,) * 3,
        status=SolveStatus.BUDGET_EXHAUSTED,
        overflow=frozenset({0}),
    ),
    Row(
        "overflow is combinatorial; items it could claim are contested",
        {0: (0, 9000), 1: (0, 9000), 2: (0, 7000)},
        (Outcome.COMBINATORIAL, Outcome.PROPOSE, Outcome.CONTESTED),
        overflow=frozenset({0}),
    ),
    Row(
        "contested even when abstention is disabled",
        {1: (0, 9000), 2: (0, 7000)},
        (Outcome.COMBINATORIAL, Outcome.PROPOSE, Outcome.CONTESTED),
        overflow=frozenset({0}),
        abstention=False,
    ),
    Row(
        "abstention disabled proposes a weak, tied choice",
        {0: (1, 0), 1: (0, 0)},
        (Outcome.PROPOSE, Outcome.PROPOSE, Outcome.UNMATCHED),
        abstention=False,
    ),
    Row(
        "thresholds are inclusive",
        {1: (0, 3000)},
        (Outcome.UNMATCHED, Outcome.PROPOSE, Outcome.UNMATCHED),
    ),
    Row(
        "margin one millibit short is ambiguous",
        {1: (0, 2999)},
        (Outcome.UNMATCHED, Outcome.AMBIGUOUS, Outcome.UNMATCHED),
    ),
    Row(
        "low score with a clear margin is low confidence",
        {0: (1, 5000)},
        (Outcome.LOW_CONFIDENCE, Outcome.UNMATCHED, Outcome.UNMATCHED),
    ),
    Row(
        "margin test precedes the score test",
        {0: (1, 100)},
        (Outcome.AMBIGUOUS, Outcome.UNMATCHED, Outcome.UNMATCHED),
    ),
    Row(
        "a lower-bound margin is reported in the reasons",
        {1: (0, 4000)},
        (Outcome.UNMATCHED, Outcome.PROPOSE, Outcome.UNMATCHED),
        lower_bound=frozenset({1}),
    ),
]


def _classify(ruleset: Ruleset, instance: Instance, row: Row) -> tuple[MatchDecision, ...]:
    txn_ids = [t.txn_id for t in instance.txns]
    component, patterns = make_component(
        instance.txns,
        instance.items,
        instance.pattern_lists,
        frozenset(txn_ids[i] for i in row.overflow),
    )
    chosen = tuple(
        sorted(
            (
                ChosenPattern(
                    txn_ids[i],
                    instance.pattern_lists[txn_ids[i]][rank],
                    margin,
                    (None,),
                    margin_exact=i not in row.lower_bound,
                )
                for i, (rank, margin) in row.chosen.items()
            ),
            key=lambda c: c.txn_id,
        )
    )
    solution = ComponentSolution(
        component_id=component.component_id,
        status=row.status,
        objective_millibits=sum(c.pattern.score_millibits for c in chosen),
        chosen=chosen,
    )
    classifier = build_classifier(ruleset, PipelineOptions(abstention=row.abstention))
    return classifier.classify(component, patterns, solution, instance.ctx(ruleset))


@pytest.mark.parametrize("row", ROWS, ids=[r.name for r in ROWS])
def test_classification_order(ruleset: Ruleset, row: Row) -> None:
    instance = build_instance(SPEC)
    decisions = _classify(ruleset, instance, row)
    by_txn = {d.txn_id: d for d in decisions}
    txn_ids = [t.txn_id for t in instance.txns]
    assert [d.txn_id for d in decisions] == sorted(txn_ids)
    assert tuple(by_txn[t].outcome for t in txn_ids) == row.expected
    for i, t in enumerate(txn_ids):
        flagged = MARGIN_LOWER_BOUND_REASON in by_txn[t].reasons
        assert flagged == (i in row.lower_bound)
        assert by_txn[t].margin_exact == (i not in row.lower_bound)
    # Same input, same reasons: no clocks, no iteration-order dependence.
    assert _classify(ruleset, instance, row) == decisions


def test_unmatched_suggestions_respect_threshold_and_limit(ruleset: Ruleset) -> None:
    instance = build_instance(SPEC)
    t0 = instance.txns[0].txn_id
    row = Row("none chosen", {}, (Outcome.UNMATCHED,) * 3)
    decisions = {d.txn_id: d for d in _classify(ruleset, instance, row)}
    assert decisions[t0].suggestions == tuple(instance.pattern_lists[t0])
    assert decisions[t0].reasons[0] == "not selected by the optimal assignment of the component"

    strict = ruleset_with(ruleset, classification={"suggest_min_millibits": 6000})
    decisions = {d.txn_id: d for d in _classify(strict, instance, row)}
    assert decisions[t0].suggestions == (instance.pattern_lists[t0][0],)

    one = ruleset_with(ruleset, classification={"max_alternatives": 1})
    decisions = {d.txn_id: d for d in _classify(one, instance, row)}
    assert len(decisions[t0].suggestions) == 1


def test_contested_names_the_overflowed_transaction(ruleset: Ruleset) -> None:
    instance = build_instance(SPEC)
    row = ROWS[1]
    t0, _, t2 = (t.txn_id for t in instance.txns)
    decisions = {d.txn_id: d for d in _classify(ruleset, instance, row)}
    assert t0 in decisions[t2].reasons[0]
    assert decisions[t2].pattern == instance.pattern_lists[t2][0]
