"""Pipeline orchestration contract, exercised with the fake stages from the test kit."""

from __future__ import annotations

from dataclasses import replace

import pytest

from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    Component,
    ComponentSolution,
    DuplicateFinding,
    MatchContext,
    MatchDecision,
    PatternSet,
    PipelineOptions,
)
from ledger.domain import (
    CounterpartyRole,
    ExceptionKind,
    PeriodLock,
    TxnStatus,
)
from ledger.engine import reconcile
from ledger.engine.pipeline import run_pipeline
from ledger.engine.registry import build_stages
from ledger.errors import ConfigurationError, DefectError, EngineInputError, ValidationDefect
from testkit.builders import BASE_DATE, counterparty, engine_input, item, txn
from testkit.fake_stages import (
    FakeClassifier,
    FakeDuplicateDetector,
    FakeValidator,
    fake_factories,
    fake_stages,
)


def _scenario():  # type: ignore[no-untyped-def]
    acme = counterparty("Acme Corp")
    supplier = counterparty("Paper Supply", role=CounterpartyRole.VENDOR)
    inv = item(acme, "1250.00", doc_number="INV-1001")
    bill = item(supplier, "310.20", doc_number="B-77")
    t_in = txn("1250.00", "ACH CREDIT ACME CORP", booked=2)
    t_out = txn("-310.20", "BILL PAY PAPER SUPPLY", booked=3)
    t_none = txn("99.99", "UNKNOWN DEPOSIT", booked=4)
    return engine_input([t_in, t_out, t_none], [inv, bill], [acme, supplier]), (t_in, t_out, t_none)


def test_pipeline_produces_proposals_exceptions_and_stats(ruleset: Ruleset) -> None:
    inp, (t_in, t_out, t_none) = _scenario()
    result = run_pipeline(inp, ruleset, fake_stages(), PipelineOptions())
    assert sorted(p.txn_id for p in result.proposals) == sorted([t_in.txn_id, t_out.txn_id])
    assert [e.kind for e in result.exceptions] == [ExceptionKind.UNMATCHED_TRANSACTION]
    assert result.exceptions[0].txn_ids == (t_none.txn_id,)
    assert result.stats.proposals == 2
    assert result.stats.exceptions[ExceptionKind.UNMATCHED_TRANSACTION.value] == 1
    assert result.ruleset_id == ruleset.ruleset_id


def test_output_is_independent_of_input_order(ruleset: Ruleset) -> None:
    inp, _ = _scenario()
    shuffled = replace(
        inp,
        transactions=tuple(reversed(inp.transactions)),
        items=tuple(reversed(inp.items)),
        counterparties=tuple(reversed(inp.counterparties)),
    )
    a = run_pipeline(inp, ruleset, fake_stages(), PipelineOptions())
    b = run_pipeline(shuffled, ruleset, fake_stages(), PipelineOptions())
    assert a.input_digest == b.input_digest
    assert a.output_digest == b.output_digest
    assert a.proposals == b.proposals


def test_exclusions_before_matching(ruleset: Ruleset) -> None:
    acme = counterparty("Acme Corp")
    inv = item(acme, "50.00")
    pending = txn("50.00", "PENDING DEPOSIT", status=TxnStatus.PENDING)
    locked = txn("50.00", "OLD DEPOSIT", booked=-10)
    foreign = (
        txn("50.00", "FX DEPOSIT", currency="XTS") if "XTS" in ruleset.currency_registry else None
    )
    inp = engine_input(
        [t for t in (pending, locked, foreign) if t is not None],
        [inv],
        [acme],
        period_locks=(PeriodLock(locked_through=BASE_DATE),),
    )
    result = run_pipeline(inp, ruleset, fake_stages(), PipelineOptions())
    assert result.proposals == ()
    assert result.stats.transactions_excluded == {"pending": 1, "period_locked": 1}
    assert [e.kind for e in result.exceptions] == [ExceptionKind.PERIOD_LOCKED]


def test_quarantined_duplicate_items_are_not_matchable(ruleset: Ruleset) -> None:
    inp, (t_in, _, _) = _scenario()
    inv = next(i for i in inp.items if i.doc_number == "INV-1001")
    finding = DuplicateFinding("item", "item_other", (inv.item_id,), ("same amount",), True)
    stages = fake_stages(duplicate_detector=FakeDuplicateDetector((finding,)))
    result = run_pipeline(inp, ruleset, stages, PipelineOptions())
    assert t_in.txn_id not in {p.txn_id for p in result.proposals}


def test_validator_failure_is_a_defect(ruleset: Ruleset) -> None:
    inp, _ = _scenario()
    with pytest.raises(ValidationDefect):
        run_pipeline(
            inp, ruleset, fake_stages(validator=FakeValidator(fail_all=True)), PipelineOptions()
        )


def test_stage_contract_violations_are_defects(ruleset: Ruleset) -> None:
    class DroppingClassifier(FakeClassifier):
        def classify(
            self,
            component: Component,
            patterns: PatternSet,
            solution: ComponentSolution,
            ctx: MatchContext,
        ) -> tuple[MatchDecision, ...]:
            return super().classify(component, patterns, solution, ctx)[1:]

    inp, _ = _scenario()
    with pytest.raises(DefectError, match="classifier"):
        run_pipeline(inp, ruleset, fake_stages(classifier=DroppingClassifier()), PipelineOptions())


def test_structural_input_errors(ruleset: Ruleset) -> None:
    inp, (t_in, _, _) = _scenario()
    with pytest.raises(EngineInputError, match="duplicate transaction"):
        run_pipeline(
            replace(inp, transactions=(*inp.transactions, t_in)),
            ruleset,
            fake_stages(),
            PipelineOptions(),
        )
    orphan = item(counterparty("Nobody"), "1.00")
    with pytest.raises(EngineInputError, match="unknown counterparty"):
        run_pipeline(
            replace(inp, items=(*inp.items, orphan)), ruleset, fake_stages(), PipelineOptions()
        )


def test_reconcile_with_injected_factories(ruleset: Ruleset) -> None:
    inp, _ = _scenario()
    result = reconcile(inp, ruleset, overrides=fake_factories())  # type: ignore[arg-type]
    assert result.stats.proposals == 2


def test_missing_stage_implementation_is_a_configuration_error(ruleset: Ruleset) -> None:
    # Until a stage package exists its factory cannot be resolved; the error names the stage.
    try:
        build_stages(ruleset, PipelineOptions())
    except ConfigurationError as exc:
        assert "engine stage" in str(exc)
    with pytest.raises(ConfigurationError, match="unknown stage"):
        build_stages(ruleset, PipelineOptions(), {"nonsense": lambda r, o: None})
