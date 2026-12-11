"""The validator against real engine output: the engine's proposals on a synthetic dataset pass
(the pipeline would raise ``ValidationDefect`` otherwise), and corrupting any of them is caught.

This crosses package boundaries on purpose: two independent implementations of the same
specification (pattern scoring and the validator) must agree on every proposal.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from ledger.bench.generator import ScenarioConfig, generate
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import MatchMode, PipelineOptions
from ledger.domain import RunResult
from ledger.engine import reconcile
from ledger.engine.validate import IndependentValidator

SMALL = ScenarioConfig(
    customers=12,
    vendors=4,
    invoices_per_customer=4,
    bills_per_vendor=3,
    rent_roll_tenants=4,
    noise_transactions=6,
    duplicate_item_permille=80,
)


@pytest.fixture(scope="module", params=[MatchMode.FULL, MatchMode.ONE_TO_ONE])
def engine_run(
    request: pytest.FixtureRequest, ruleset: Ruleset
) -> tuple[RunResult, PipelineOptions]:
    options = PipelineOptions(mode=request.param, abstention=request.param is MatchMode.FULL)
    dataset = generate(SMALL, 11)
    return reconcile(dataset.engine_input, ruleset, options=options), options


def test_engine_proposals_validate(
    engine_run: tuple[RunResult, PipelineOptions], ruleset: Ruleset
) -> None:
    result, options = engine_run
    assert result.proposals, "the scenario should produce proposals"
    dataset = generate(SMALL, 11)
    report = IndependentValidator(options).validate(result.proposals, dataset.engine_input, ruleset)
    assert report.ok, report.failures[:5]


def test_corrupted_engine_proposals_are_caught(
    engine_run: tuple[RunResult, PipelineOptions], ruleset: Ruleset
) -> None:
    result, options = engine_run
    dataset = generate(SMALL, 11)
    validator = IndependentValidator(options)
    for proposal in result.proposals:
        first = proposal.allocations[0]
        corrupted = replace(
            proposal,
            allocations=(
                replace(first, amount=first.amount + first.amount),
                *proposal.allocations[1:],
            ),
        )
        proposals = tuple(corrupted if p is proposal else p for p in result.proposals)
        report = validator.validate(proposals, dataset.engine_input, ruleset)
        assert any(f.proposal_id == proposal.proposal_id for f in report.failures)
