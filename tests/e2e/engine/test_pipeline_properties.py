"""Whole-pipeline properties on SYNTHETIC datasets from ``ledger.bench``:

* the independent validator accepts every proposal of every run;
* the output digest is a function of the input's content: repeated runs and permutations of
  the input order give the same digest;
* the one-to-one fast path gives exactly the proposals and exceptions of the CP-SAT model.
"""

from __future__ import annotations

import random
from dataclasses import replace

import pytest

from engine.solver.solver_kit import ruleset_with
from ledger.bench.generator import ScenarioConfig, generate
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import MatchMode, PipelineOptions
from ledger.domain import Direction, EngineInput, RunResult, adjustment_sign
from ledger.engine import reconcile
from ledger.engine.registry import build_stages
from testkit.builders import example_ruleset

SEEDS = (11, 23, 47)

SMALL = ScenarioConfig(customers=14, vendors=5, noise_transactions=8, rent_roll_tenants=3)


@pytest.fixture(scope="module")
def rules() -> Ruleset:
    return example_ruleset()


def _dataset(seed: int) -> EngineInput:
    return generate(SMALL, seed).engine_input


def _shuffled(ei: EngineInput, seed: int) -> EngineInput:
    rng = random.Random(seed)

    def mix[T](values: tuple[T, ...]) -> tuple[T, ...]:
        out = list(values)
        rng.shuffle(out)
        return tuple(out)

    return replace(
        ei,
        transactions=mix(ei.transactions),
        items=mix(ei.items),
        counterparties=mix(ei.counterparties),
        aliases=mix(ei.aliases),
    )


@pytest.mark.parametrize("seed", SEEDS)
def test_validator_accepts_every_proposal(rules: Ruleset, seed: int) -> None:
    ei = _dataset(seed)
    for options in (
        PipelineOptions(),
        PipelineOptions(mode=MatchMode.ONE_TO_ONE),
        PipelineOptions(abstention=False),
    ):
        result = reconcile(ei, rules, options=options)
        report = build_stages(rules, options).validator.validate(result.proposals, ei, rules)
        assert report.checked == len(result.proposals)
        assert report.failures == ()
        for p in result.proposals:
            direction = Direction.of_amount(p.txn_amount)
            allocated = sum(a.amount.minor for a in p.allocations)
            adjusted = sum(
                adjustment_sign(a.kind, direction) * a.amount.minor for a in p.adjustments
            )
            assert allocated == abs(p.txn_amount.minor) + adjusted


@pytest.mark.parametrize("seed", SEEDS)
def test_output_digest_is_stable_across_runs_and_input_order(rules: Ruleset, seed: int) -> None:
    ei = _dataset(seed)
    first = reconcile(ei, rules)
    assert first.proposals, "the dataset should produce proposals"
    assert reconcile(ei, rules).output_digest == first.output_digest
    for shuffle_seed in (1, 2):
        shuffled = reconcile(_shuffled(ei, shuffle_seed), rules)
        assert shuffled.input_digest == first.input_digest
        assert shuffled.output_digest == first.output_digest


def _decisions(result: RunResult) -> tuple[set[tuple[object, ...]], set[tuple[object, ...]]]:
    """Proposals and exceptions without the rule-set id: toggling a solver setting changes the
    rule set's content hash, which qualifies adjustment rule ids and proposal ids."""
    proposals = {
        (
            p.txn_id,
            p.kind,
            p.allocations,
            tuple(
                (a.kind, a.amount, a.item_id, a.rule_id.rsplit("/", 1)[-1]) for a in p.adjustments
            ),
            p.score_millibits,
            p.margin_millibits,
            tuple((t.feature, t.level, t.weight_millibits, t.item_id) for t in p.explanation.terms),
        )
        for p in result.proposals
    }
    exceptions = {(e.kind, e.txn_ids, e.item_ids) for e in result.exceptions}
    return proposals, exceptions


@pytest.mark.parametrize("seed", SEEDS)
def test_one_to_one_fast_path_equals_the_cp_sat_model(rules: Ruleset, seed: int) -> None:
    ei = _dataset(seed)
    options = PipelineOptions(mode=MatchMode.ONE_TO_ONE)
    fast = reconcile(
        ei, ruleset_with(rules, solver={"fast_path_one_to_one": True}), options=options
    )
    model = reconcile(
        ei, ruleset_with(rules, solver={"fast_path_one_to_one": False}), options=options
    )
    assert dict(fast.stats.solver_status).get("optimal_fast_path", 0) > 0
    assert dict(model.stats.solver_status).get("optimal_fast_path", 0) == 0
    assert fast.proposals
    assert _decisions(fast) == _decisions(model)


def test_generated_datasets_exercise_more_than_one_to_one() -> None:
    """The property datasets contain lumps, installments, fees, discounts and rent rolls."""
    dataset = generate(SMALL, SEEDS[0])
    assert len(dataset.engine_input.transactions) > 40
    shown = {str(t.behaviour) for t in dataset.truth}
    assert {"exact", "lumped", "installment", "processor_fee", "rent"} <= shown
