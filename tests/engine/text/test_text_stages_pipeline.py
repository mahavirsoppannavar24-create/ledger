"""The three text stages inside the real pipeline (other stages: test-kit fakes)."""

from __future__ import annotations

from dataclasses import replace

from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    DuplicateDetector,
    EntityResolver,
    Normalizer,
    PipelineOptions,
    Stages,
)
from ledger.domain import BankTransaction, CounterpartyRole, EngineInput, ExceptionKind, OpenItem
from ledger.engine.duplicates import RuleDuplicateDetector
from ledger.engine.entities import ClusteringEntityResolver
from ledger.engine.normalize import RuleNormalizer
from ledger.engine.pipeline import run_pipeline
from ledger.engine.registry import DEFAULT_FACTORIES, build_stages, resolve_factory
from testkit.builders import counterparty, engine_input, item, txn
from testkit.fake_stages import fake_factories, fake_stages

_MINE = ("normalizer", "entity_resolver", "duplicate_detector")


def _scenario() -> tuple[EngineInput, tuple[OpenItem, OpenItem, BankTransaction]]:
    acme = counterparty("Acme Corp")
    acme_alt = counterparty("ACME Corporation")
    supplier = counterparty("Paper Supply", role=CounterpartyRole.VENDOR)
    inv = item(acme, "1250.00", doc_number="INV-1001", issued=-30)
    inv_dup = item(acme_alt, "1250.00", doc_number="1001", issued=-28)
    bill = item(supplier, "310.20", doc_number="B-77")
    t_in = txn("1250.00", "ACH CREDIT ACME CORP INV-1001", booked=2)
    t_out = txn("-310.20", "BILL PAY PAPER SUPPLY", booked=3)
    t_none = txn("99.99", "UNKNOWN DEPOSIT", booked=4)
    t_twice = txn("99.99", "UNKNOWN DEPOSIT", booked=5)
    return engine_input(
        [t_in, t_out, t_none, t_twice],
        [inv, inv_dup, bill],
        [acme, acme_alt, supplier],
    ), (inv, inv_dup, t_in)


def _stages(ruleset: Ruleset) -> Stages:
    options = PipelineOptions()
    built = {
        stage: resolve_factory(stage, DEFAULT_FACTORIES[stage])(ruleset, options) for stage in _MINE
    }
    return fake_stages(**built)


def test_factories_resolve_through_the_registry_and_satisfy_the_protocols(
    ruleset: Ruleset,
) -> None:
    overrides = {k: v for k, v in fake_factories().items() if k not in _MINE}
    stages = build_stages(ruleset, PipelineOptions(), overrides)  # type: ignore[arg-type]
    assert isinstance(stages.normalizer, RuleNormalizer)
    assert isinstance(stages.entity_resolver, ClusteringEntityResolver)
    assert isinstance(stages.duplicate_detector, RuleDuplicateDetector)
    normalizer: Normalizer = stages.normalizer
    resolver: EntityResolver = stages.entity_resolver
    detector: DuplicateDetector = stages.duplicate_detector
    assert normalizer and resolver and detector


def test_pipeline_runs_with_the_real_text_stages(ruleset: Ruleset) -> None:
    inp, (inv, inv_dup, t_in) = _scenario()
    result = run_pipeline(inp, ruleset, _stages(ruleset), PipelineOptions())
    # The later duplicate invoice is quarantined, so the payment goes to the original.
    (proposal_in,) = [p for p in result.proposals if p.txn_id == t_in.txn_id]
    assert [a.item_id for a in proposal_in.allocations] == [inv.item_id]
    assert all(inv_dup.item_id not in {a.item_id for a in p.allocations} for p in result.proposals)
    assert result.stats.proposals == 2
    assert result.stats.exceptions[ExceptionKind.UNMATCHED_TRANSACTION.value] == 2


def test_pipeline_output_is_independent_of_input_order(ruleset: Ruleset) -> None:
    inp, _ = _scenario()
    shuffled = replace(
        inp,
        transactions=tuple(reversed(inp.transactions)),
        items=tuple(reversed(inp.items)),
        counterparties=tuple(reversed(inp.counterparties)),
    )
    a = run_pipeline(inp, ruleset, _stages(ruleset), PipelineOptions())
    b = run_pipeline(shuffled, ruleset, _stages(ruleset), PipelineOptions())
    assert a.output_digest == b.output_digest


def test_stage_outputs_are_identical_across_runs(ruleset: Ruleset) -> None:
    inp, _ = _scenario()
    stages = _stages(ruleset)
    txns = stages.normalizer.normalize_transactions(inp.transactions, ())
    items = stages.normalizer.normalize_items(
        inp.items, {c.counterparty_id: c for c in inp.counterparties}, ()
    )
    first = stages.entity_resolver.resolve(txns, items, inp.counterparties, ())
    second = stages.entity_resolver.resolve(txns, items, inp.counterparties, ())
    assert first == second
    findings = stages.duplicate_detector.detect(txns, items, first)
    assert [f.kind for f in findings] == ["item", "transaction"]
