"""Benchmark runner: methods (a), (b), (c), risk-coverage sweep, runtime scaling.

All three methods see the identical ``EngineInput`` of one ``SyntheticDataset``:

* (a) ``greedy``: ``ledger.bench.baselines.greedy_match``;
* (b) ``one_to_one``: ``reconcile(..., PipelineOptions(mode=ONE_TO_ONE, abstention=False))``;
* (c) ``full``: ``reconcile(..., PipelineOptions())`` -- groups, partials, margins, abstention.

The sweep re-runs (c) with ``classification.propose_min_millibits`` varied and records precision,
recall, F1 and wrong proposals at each value: the risk-coverage curve of the abstention
threshold. Each point uses a rule set rebuilt with ``Ruleset.model_validate`` from the updated
dump, so it is validated exactly like a loaded rule set and carries its own rule set id.

Every run also reports the recall ceiling of a method that does not guess and each method's
results split by case type (``ledger.bench.cases``). The scaling harness generates datasets of
increasing size from one scenario and seed and records wall time and the pipeline's per-stage
``RunStats.timings_ms``.

Stage ``overrides`` (``ledger.engine.reconcile``) are accepted for tests of this plumbing. Runs
made with overrides are not benchmark results of the engine, and the results record that.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any, Final

from ledger import __version__
from ledger.bench.baselines import GreedyConfig, greedy_match
from ledger.bench.baselines import predictions as greedy_predictions
from ledger.bench.cases import CaseRow, RecallCeiling, case_rows, recall_ceiling, unknowable
from ledger.bench.generator import (
    GENERATOR_VERSION,
    NAME_CAPACITY,
    ScenarioConfig,
    SyntheticDataset,
    generate,
)
from ledger.bench.metrics import (
    DEFAULT_CONFIDENCE_PERCENT,
    AbstentionQuality,
    AllocationSet,
    Interval,
    MatchMetrics,
    abstention_quality,
    match_metrics,
    ratio,
    wilson_interval,
)
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import MatchMode, PipelineOptions
from ledger.domain import ExceptionKind, RunResult
from ledger.engine import ALGORITHM_VERSION, reconcile
from ledger.engine.registry import StageFactory


class Method(StrEnum):
    GREEDY = "a"
    ONE_TO_ONE = "b"
    FULL = "c"


METHOD_DESCRIPTIONS: Final[Mapping[Method, str]] = {
    Method.GREEDY: "greedy rules: exact reference, then exact amount and name, first come first "
    "served by date",
    Method.ONE_TO_ONE: "engine, optimal one-to-one assignment, no abstention",
    Method.FULL: "engine, full pipeline: group and partial patterns, margins, abstention",
}

METHOD_OPTIONS: Final[Mapping[Method, PipelineOptions]] = {
    Method.ONE_TO_ONE: PipelineOptions(mode=MatchMode.ONE_TO_ONE, abstention=False),
    Method.FULL: PipelineOptions(mode=MatchMode.FULL, abstention=True),
}

# Exception kinds that mean "the engine saw candidates but declined to decide".
ABSTENTION_KINDS: Final = frozenset(
    {
        ExceptionKind.AMBIGUOUS_MATCH,
        ExceptionKind.LOW_CONFIDENCE_MATCH,
        ExceptionKind.COMBINATORIAL_AMBIGUITY,
        ExceptionKind.CONTESTED_MATCH,
        ExceptionKind.SOLVER_BUDGET_EXHAUSTED,
        ExceptionKind.CANDIDATES_PRUNED,
    }
)


# ============================================================================================
# Result records (canonical-JSON serialisable; decoded by ``ledger.codec``)
# ============================================================================================


@dataclass(frozen=True, slots=True)
class DatasetSummary:
    label: str
    generator_version: str
    numpy_version: str
    seed: int
    digest: str
    transactions: int
    items: int
    counterparties: int
    with_truth: int
    noise: int
    duplicate_items: int
    unpaid_items: int
    behaviours: Mapping[str, int]  # truth behaviour -> transactions
    fallbacks: Mapping[str, int]
    config: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class MethodResult:
    method: str
    description: str
    metrics: MatchMetrics
    exceptions_by_kind: Mapping[str, int]
    abstained: int
    runtime_ms: int
    stage_timings_ms: Mapping[str, int]
    output_digest: str | None  # engine methods only
    run_stats: Mapping[str, int]  # selected deterministic engine statistics


@dataclass(frozen=True, slots=True)
class SweepPoint:
    propose_min_millibits: int
    ruleset_id: str
    proposed: int
    correct: int
    coverage: Decimal | None
    coverage_ci: Interval | None
    risk: Decimal | None  # share of proposals that are wrong
    risk_ci: Interval | None
    wrong: int = 0
    precision: Decimal | None = None
    recall: Decimal | None = None  # correct / transactions with a true reading
    f1: Decimal | None = None


@dataclass(frozen=True, slots=True)
class ScalingPoint:
    target_transactions: int
    transactions: int
    items: int
    dataset_digest: str
    method: str
    runtime_ms: int
    stage_timings_ms: Mapping[str, int]
    run_stats: Mapping[str, int]


@dataclass(frozen=True, slots=True)
class BenchmarkResults:
    label: str
    command: tuple[str, ...]
    confidence_percent: int
    engine_version: str
    algorithm_version: str
    generator_version: str
    ruleset_id: str
    stage_overrides: tuple[str, ...]  # non-empty: not a measurement of the shipped engine
    dataset: DatasetSummary
    methods: tuple[MethodResult, ...]
    abstention: AbstentionQuality | None
    sweep: tuple[SweepPoint, ...]
    scaling_seed: int | None
    scaling: tuple[ScalingPoint, ...]
    ceiling: RecallCeiling | None = None
    cases: tuple[CaseRow, ...] = ()


# ============================================================================================
# Running methods
# ============================================================================================


@dataclass(frozen=True, slots=True)
class MethodRun:
    method: Method
    predictions: Mapping[str, AllocationSet]
    abstained: frozenset[str]
    exceptions_by_kind: Mapping[str, int]
    runtime_ms: int
    result: RunResult | None


def _engine_predictions(result: RunResult) -> dict[str, AllocationSet]:
    return {
        p.txn_id: frozenset((a.item_id, a.amount.minor) for a in p.allocations)
        for p in result.proposals
    }


def _elapsed_ms(start_ns: int) -> int:
    return (time.perf_counter_ns() - start_ns) // 1_000_000


def run_method(
    method: Method,
    dataset: SyntheticDataset,
    ruleset: Ruleset,
    *,
    overrides: Mapping[str, StageFactory] | None = None,
    greedy: GreedyConfig | None = None,
) -> MethodRun:
    start = time.perf_counter_ns()
    if method is Method.GREEDY:
        matches = greedy_match(dataset.engine_input, greedy)
        elapsed = _elapsed_ms(start)
        predicted = greedy_predictions(matches)
        unmatched = len(dataset.engine_input.transactions) - len(predicted)
        return MethodRun(
            method=method,
            predictions=predicted,
            abstained=frozenset(),
            exceptions_by_kind={ExceptionKind.UNMATCHED_TRANSACTION.value: unmatched},
            runtime_ms=elapsed,
            result=None,
        )
    result = reconcile(
        dataset.engine_input, ruleset, options=METHOD_OPTIONS[method], overrides=overrides
    )
    elapsed = _elapsed_ms(start)
    abstained = frozenset(
        txn_id for e in result.exceptions if e.kind in ABSTENTION_KINDS for txn_id in e.txn_ids
    )
    counts = Counter(e.kind.value for e in result.exceptions)
    return MethodRun(
        method=method,
        predictions=_engine_predictions(result),
        abstained=abstained,
        exceptions_by_kind={k.value: counts.get(k.value, 0) for k in ExceptionKind},
        runtime_ms=elapsed,
        result=result,
    )


def _run_stats(result: RunResult | None) -> dict[str, int]:
    if result is None:
        return {}
    s = result.stats
    return {
        "pairs_possible": s.pairs_possible,
        "edges": s.edges,
        "components": s.components,
        "largest_component_transactions": s.largest_component_transactions,
        "largest_component_items": s.largest_component_items,
        "patterns": s.patterns,
        "proposals": s.proposals,
        **{f"edges_dropped_{rule}": n for rule, n in sorted(s.edges_dropped.items())},
        "sparsify_rounds": s.sparsify_rounds,
        "oversized_components": s.oversized_components,
        "pruned_transactions": s.pruned_transactions,
        "overflowed_transactions": s.overflowed_transactions,
        "margin_lower_bounds": s.margin_lower_bounds,
    }


def _method_result(
    run: MethodRun, truth: Mapping[str, AllocationSet | None], z: int
) -> MethodResult:
    return MethodResult(
        method=run.method.value,
        description=METHOD_DESCRIPTIONS[run.method],
        metrics=match_metrics(run.predictions, truth, z),
        exceptions_by_kind=dict(run.exceptions_by_kind),
        abstained=len(run.abstained),
        runtime_ms=run.runtime_ms,
        stage_timings_ms=dict(sorted(run.result.stats.timings_ms.items()))
        if run.result is not None
        else {},
        output_digest=run.result.output_digest if run.result is not None else None,
        run_stats=_run_stats(run.result),
    )


# ============================================================================================
# Risk-coverage sweep
# ============================================================================================


def with_propose_threshold(ruleset: Ruleset, propose_min_millibits: int) -> Ruleset:
    """The rule set with ``classification.propose_min_millibits`` replaced (and the suggestion
    threshold lowered with it when needed, since suggest <= propose is a rule-set invariant)."""
    data = ruleset.model_dump(mode="python")
    classification = dict(data["classification"])
    classification["propose_min_millibits"] = propose_min_millibits
    classification["suggest_min_millibits"] = min(
        classification["suggest_min_millibits"], propose_min_millibits
    )
    data["classification"] = classification
    return Ruleset.model_validate(data)


def risk_coverage_sweep(
    dataset: SyntheticDataset,
    ruleset: Ruleset,
    thresholds: Sequence[int],
    *,
    overrides: Mapping[str, StageFactory] | None = None,
    confidence_percent: int = DEFAULT_CONFIDENCE_PERCENT,
) -> tuple[SweepPoint, ...]:
    truth = dataset.truth_sets()
    points: list[SweepPoint] = []
    for threshold in sorted(set(thresholds)):
        variant = with_propose_threshold(ruleset, threshold)
        run = run_method(Method.FULL, dataset, variant, overrides=overrides)
        metrics = match_metrics(run.predictions, truth, confidence_percent)
        correct = metrics.true_positive
        proposed = len(run.predictions)
        wrong = proposed - correct
        points.append(
            SweepPoint(
                propose_min_millibits=threshold,
                ruleset_id=variant.ruleset_id,
                proposed=proposed,
                correct=correct,
                coverage=ratio(proposed, len(truth)),
                coverage_ci=wilson_interval(proposed, len(truth), confidence_percent),
                risk=ratio(wrong, proposed),
                risk_ci=wilson_interval(wrong, proposed, confidence_percent),
                wrong=wrong,
                precision=metrics.precision,
                recall=metrics.recall,
                f1=metrics.f1,
            )
        )
    return tuple(points)


# ============================================================================================
# Runtime scaling
# ============================================================================================


def _scaled(count: int, numerator: int, denominator: int) -> int:
    if count == 0:
        return 0
    return max(1, (count * numerator + denominator // 2) // denominator)


def scale_config(
    config: ScenarioConfig, target_transactions: int, probe_transactions: int
) -> ScenarioConfig:
    """Scale party and noise counts by ``target / probe`` (integer arithmetic, half-up)."""
    if target_transactions <= 0 or probe_transactions <= 0:
        raise ValueError("transaction counts must be positive")
    update = {
        name: _scaled(getattr(config, name), target_transactions, probe_transactions)
        for name in ("customers", "vendors", "rent_roll_tenants", "noise_transactions")
    }
    if update["customers"] + update["vendors"] + update["rent_roll_tenants"] > NAME_CAPACITY:
        raise ValueError(
            f"{target_transactions} transactions need more than {NAME_CAPACITY} parties; "
            "raise invoices per party instead"
        )
    return ScenarioConfig.model_validate({**config.model_dump(), **update})


def scaling_harness(
    config: ScenarioConfig,
    sizes: Sequence[int],
    seed: int,
    ruleset: Ruleset,
    *,
    methods: Sequence[Method] = (Method.FULL,),
    overrides: Mapping[str, StageFactory] | None = None,
) -> tuple[ScalingPoint, ...]:
    probe = len(generate(config, seed).engine_input.transactions)
    points: list[ScalingPoint] = []
    for size in sorted(set(sizes)):
        dataset = generate(scale_config(config, size, probe), seed)
        for method in methods:
            run = run_method(method, dataset, ruleset, overrides=overrides)
            points.append(
                ScalingPoint(
                    target_transactions=size,
                    transactions=len(dataset.engine_input.transactions),
                    items=len(dataset.engine_input.items),
                    dataset_digest=dataset.digest,
                    method=method.value,
                    runtime_ms=run.runtime_ms,
                    stage_timings_ms=dict(sorted(run.result.stats.timings_ms.items()))
                    if run.result is not None
                    else {},
                    run_stats=_run_stats(run.result),
                )
            )
    return tuple(points)


# ============================================================================================
# Whole benchmark
# ============================================================================================


def summarize_dataset(dataset: SyntheticDataset) -> DatasetSummary:
    behaviours = Counter(t.behaviour.value for t in dataset.truth)
    noise = sum(1 for t in dataset.truth if t.is_noise)
    return DatasetSummary(
        label=dataset.label,
        generator_version=dataset.generator_version,
        numpy_version=dataset.numpy_version,
        seed=dataset.seed,
        digest=dataset.digest,
        transactions=len(dataset.engine_input.transactions),
        items=len(dataset.engine_input.items),
        counterparties=len(dataset.engine_input.counterparties),
        with_truth=len(dataset.truth) - noise,
        noise=noise,
        duplicate_items=len(dataset.duplicate_item_ids),
        unpaid_items=len(dataset.unpaid_item_ids),
        behaviours=dict(sorted(behaviours.items())),
        fallbacks=dict(dataset.fallbacks),
        config=dict(dataset.config),
    )


def run_benchmark(
    dataset: SyntheticDataset,
    ruleset: Ruleset,
    *,
    command: Sequence[str],
    methods: Sequence[Method] = (Method.GREEDY, Method.ONE_TO_ONE, Method.FULL),
    sweep_thresholds: Sequence[int] = (),
    scaling_sizes: Sequence[int] = (),
    scaling_config: ScenarioConfig | None = None,
    scaling_seed: int | None = None,
    overrides: Mapping[str, StageFactory] | None = None,
    greedy: GreedyConfig | None = None,
    confidence_percent: int = DEFAULT_CONFIDENCE_PERCENT,
) -> BenchmarkResults:
    """Run the requested methods (and optionally sweep and scaling) on one dataset."""
    if dataset.label != "SYNTHETIC":
        raise ValueError("the benchmark only runs on datasets labelled SYNTHETIC")
    if sweep_thresholds and Method.FULL not in methods:
        raise ValueError("the risk-coverage sweep varies method c; include it in methods")
    truth = dataset.truth_sets()
    runs = {
        m: run_method(m, dataset, ruleset, overrides=overrides, greedy=greedy)
        for m in sorted(set(methods), key=lambda m: m.value)
    }
    abstention = None
    if Method.ONE_TO_ONE in runs and Method.FULL in runs:
        abstention = abstention_quality(
            runs[Method.FULL].abstained,
            runs[Method.ONE_TO_ONE].predictions,
            truth,
            confidence_percent,
        )
    sweep = (
        risk_coverage_sweep(
            dataset,
            ruleset,
            sweep_thresholds,
            overrides=overrides,
            confidence_percent=confidence_percent,
        )
        if sweep_thresholds
        else ()
    )
    scaling: tuple[ScalingPoint, ...] = ()
    if scaling_sizes:
        base = scaling_config or ScenarioConfig.model_validate(dataset.config)
        seed = dataset.seed if scaling_seed is None else scaling_seed
        scaling_seed = seed
        scaling = scaling_harness(
            base,
            scaling_sizes,
            seed,
            ruleset,
            methods=[m for m in runs if m is not Method.GREEDY] or [Method.FULL],
            overrides=overrides,
        )
    unknown = unknowable(dataset)
    return BenchmarkResults(
        label=dataset.label,
        command=tuple(command),
        confidence_percent=confidence_percent,
        engine_version=__version__,
        algorithm_version=ALGORITHM_VERSION,
        generator_version=GENERATOR_VERSION,
        ruleset_id=ruleset.ruleset_id,
        stage_overrides=tuple(sorted(overrides or {})),
        dataset=summarize_dataset(dataset),
        methods=tuple(_method_result(runs[m], truth, confidence_percent) for m in runs),
        abstention=abstention,
        sweep=sweep,
        scaling_seed=scaling_seed if scaling_sizes else None,
        scaling=scaling,
        ceiling=recall_ceiling(dataset, unknown),
        cases=case_rows(dataset, {m.value: runs[m].predictions for m in runs}, unknown),
    )


__all__ = [
    "ABSTENTION_KINDS",
    "METHOD_DESCRIPTIONS",
    "BenchmarkResults",
    "DatasetSummary",
    "Method",
    "MethodResult",
    "MethodRun",
    "ScalingPoint",
    "SweepPoint",
    "risk_coverage_sweep",
    "run_benchmark",
    "run_method",
    "scale_config",
    "scaling_harness",
    "summarize_dataset",
    "with_propose_threshold",
]
