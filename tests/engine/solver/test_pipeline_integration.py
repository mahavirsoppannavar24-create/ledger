"""The real solver, classifier and explainer inside ``run_pipeline``, resolved through the stage
registry, with the test kit's fake stages upstream (normalise .. patterns) and a fake validator.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from engine.solver.solver_kit import ruleset_with
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import DuplicateFinding, PipelineOptions, Stages
from ledger.domain import (
    CounterpartyRole,
    EngineInput,
    ExceptionKind,
    PeriodLock,
    Proposal,
    TxnStatus,
)
from ledger.engine import reconcile
from ledger.engine.explain import EvidenceExplainer
from ledger.engine.margins import ThresholdClassifier
from ledger.engine.pipeline import run_pipeline
from ledger.engine.registry import build_stages
from ledger.engine.solver import SelectionSolver
from testkit.builders import BASE_DATE, counterparty, engine_input, item, txn
from testkit.fake_stages import FakeDuplicateDetector, fake_factories

MINE = ("solver", "classifier", "explainer")


def _rules(ruleset: Ruleset, **solver: object) -> Ruleset:
    # The fake edge scorer gives every exact-amount edge 4000 mb; lower the proposal threshold
    # so a lone exact match can be proposed.
    return ruleset_with(
        ruleset, classification={"propose_min_millibits": 3000}, solver=dict(solver)
    )


def _stages(ruleset: Ruleset, options: PipelineOptions, **fakes: object) -> Stages:
    overrides = {k: v for k, v in fake_factories(**fakes).items() if k not in MINE}
    return build_stages(ruleset, options, overrides)  # type: ignore[arg-type]


def _substance(proposals: tuple[Proposal, ...]) -> list[Proposal]:
    return sorted((replace(p, proposal_id="") for p in proposals), key=lambda p: p.txn_id)


def _scenario() -> EngineInput:
    acme = counterparty("Acme Corp")
    globex = counterparty("Globex")
    supplier = counterparty("Paper Supply", role=CounterpartyRole.VENDOR)
    return engine_input(
        [
            txn("1250.00", "ACH CREDIT ACME CORP", booked=2),
            txn("-310.20", "BILL PAY PAPER SUPPLY", booked=3),
            txn("99.99", "UNKNOWN DEPOSIT", booked=4),
            txn("800.00", "GLOBEX RENT", booked=5),  # two identical open charges -> tie
            txn("50.00", "PENDING", booked=6, status=TxnStatus.PENDING),
            txn("75.00", "OLD DEPOSIT", booked=-40),
        ],
        [
            item(acme, "1250.00", doc_number="INV-1001"),
            item(supplier, "310.20", doc_number="B-77"),
            item(globex, "800.00", doc_number="R-1"),
            item(globex, "800.00", doc_number="R-2"),
        ],
        [acme, globex, supplier],
        period_locks=(PeriodLock(locked_through=BASE_DATE - timedelta(days=10)),),
    )


def test_registry_resolves_the_real_stages(ruleset: Ruleset) -> None:
    stages = _stages(ruleset, PipelineOptions())
    assert isinstance(stages.solver, SelectionSolver)
    assert isinstance(stages.classifier, ThresholdClassifier)
    assert isinstance(stages.explainer, EvidenceExplainer)


def test_pipeline_end_to_end(ruleset: Ruleset) -> None:
    rules = _rules(ruleset)
    inp = _scenario()
    result = run_pipeline(inp, rules, _stages(rules, PipelineOptions()), PipelineOptions())

    assert sorted(p.explanation.headline for p in result.proposals) == [
        "Payment of 310.20 USD to PAPER SUPPLY settles B-77",
        "Receipt of 1,250.00 USD from ACME CORP settles INV-1001",
    ]
    assert all(p.margin_millibits == 4000 for p in result.proposals)
    kinds = sorted(e.kind for e in result.exceptions)
    assert kinds == sorted(
        [
            ExceptionKind.AMBIGUOUS_MATCH,  # Globex rent: two identical charges
            ExceptionKind.UNMATCHED_TRANSACTION,  # unknown deposit (isolated)
            ExceptionKind.PERIOD_LOCKED,  # pending produces no exception
        ]
    )
    ambiguous = next(e for e in result.exceptions if e.kind is ExceptionKind.AMBIGUOUS_MATCH)
    assert len(ambiguous.item_ids) == 2
    assert result.stats.solver_status == {"optimal_fast_path": 3}


def test_output_is_identical_for_permuted_input(ruleset: Ruleset) -> None:
    rules = _rules(ruleset)
    inp = _scenario()
    shuffled = replace(
        inp,
        transactions=tuple(reversed(inp.transactions)),
        items=tuple(reversed(inp.items)),
        counterparties=tuple(reversed(inp.counterparties)),
    )
    a = run_pipeline(inp, rules, _stages(rules, PipelineOptions()), PipelineOptions())
    b = run_pipeline(shuffled, rules, _stages(rules, PipelineOptions()), PipelineOptions())
    assert a.output_digest == b.output_digest
    assert a.proposals == b.proposals and a.exceptions == b.exceptions


@pytest.mark.parametrize("fast_path", [True, False])
def test_proposals_identical_across_seeds_and_kernels(ruleset: Ruleset, fast_path: bool) -> None:
    inp = _scenario()
    baseline = run_pipeline(
        inp,
        _rules(ruleset),
        _stages(_rules(ruleset), PipelineOptions()),
        PipelineOptions(),
    )
    for seed in (1, 31, 977):
        rules = _rules(ruleset, random_seed=seed, fast_path_one_to_one=fast_path)
        result = run_pipeline(inp, rules, _stages(rules, PipelineOptions()), PipelineOptions())
        # Ids embed the rule-set id (which includes the seed); compare the substance.
        assert _substance(result.proposals) == _substance(baseline.proposals)


def test_abstention_disabled_proposes_the_tie_representative(ruleset: Ruleset) -> None:
    rules = _rules(ruleset)
    options = PipelineOptions(abstention=False)
    result = run_pipeline(_scenario(), rules, _stages(rules, options), options)
    assert len(result.proposals) == 3
    assert ExceptionKind.AMBIGUOUS_MATCH not in {e.kind for e in result.exceptions}


def test_duplicate_findings_become_exceptions(ruleset: Ruleset) -> None:
    rules = _rules(ruleset)
    inp = _scenario()
    r1, r2 = sorted(
        (i for i in inp.items if i.doc_number in {"R-1", "R-2"}), key=lambda i: i.item_id
    )
    finding = DuplicateFinding("item", r1.item_id, (r2.item_id,), ("same amount and entity",), True)
    stages = _stages(rules, PipelineOptions(), duplicate_detector=FakeDuplicateDetector((finding,)))
    result = run_pipeline(inp, rules, stages, PipelineOptions())
    kinds = {e.kind for e in result.exceptions}
    assert ExceptionKind.DUPLICATE_ITEM_SUSPECTED in kinds
    # With the duplicate quarantined, the rent receipt has a single candidate and is proposed.
    assert ExceptionKind.AMBIGUOUS_MATCH not in kinds
    assert len(result.proposals) == 3


def test_reconcile_uses_registry_defaults_for_these_stages(ruleset: Ruleset) -> None:
    rules = _rules(ruleset)
    overrides = {k: v for k, v in fake_factories().items() if k not in MINE}
    result = reconcile(_scenario(), rules, overrides=overrides)  # type: ignore[arg-type]
    assert result.stats.proposals == 2
