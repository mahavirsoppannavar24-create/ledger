"""Runner plumbing with the test kit's fake stages, plus one end-to-end run of the real engine
at small scale (structure only: quality numbers come from the bench command, not tests)."""

from __future__ import annotations

import pytest

from ledger.bench.generator import ScenarioConfig, generate
from ledger.bench.runner import (
    Method,
    run_benchmark,
    run_method,
    scale_config,
    scaling_harness,
    with_propose_threshold,
)
from ledger.config.ruleset import Ruleset
from ledger.domain import ExceptionKind
from testkit.fake_stages import fake_factories

TINY = ScenarioConfig(
    customers=6, vendors=2, invoices_per_customer=3, bills_per_vendor=2, noise_transactions=3
)


@pytest.fixture(scope="module")
def dataset():  # type: ignore[no-untyped-def]
    return generate(TINY, 21)


def test_engine_methods_use_their_options(dataset, ruleset: Ruleset) -> None:  # type: ignore[no-untyped-def]
    seen = []

    def recording_solver(rs, options):  # type: ignore[no-untyped-def]
        seen.append(options)
        return fake_factories()["solver"](rs, options)  # type: ignore[operator]

    overrides = {**fake_factories(), "solver": recording_solver}
    run_method(Method.ONE_TO_ONE, dataset, ruleset, overrides=overrides)  # type: ignore[arg-type]
    run_method(Method.FULL, dataset, ruleset, overrides=overrides)  # type: ignore[arg-type]
    assert [(o.mode.value, o.abstention) for o in seen] == [
        ("one_to_one", False),
        ("full", True),
    ]


def test_fake_engine_predictions_are_exact_amount_matches(dataset, ruleset: Ruleset) -> None:  # type: ignore[no-untyped-def]
    run = run_method(Method.FULL, dataset, ruleset, overrides=fake_factories())  # type: ignore[arg-type]
    txns = {t.txn_id: t for t in dataset.engine_input.transactions}
    items = {i.item_id: i for i in dataset.engine_input.items}
    assert run.predictions
    for txn_id, allocation in run.predictions.items():
        ((item_id, amount),) = allocation
        assert amount == abs(txns[txn_id].amount.minor) == items[item_id].open_amount.minor
    assert run.result is not None
    assert run.exceptions_by_kind[ExceptionKind.UNMATCHED_TRANSACTION.value] == len(
        [e for e in run.result.exceptions if e.kind is ExceptionKind.UNMATCHED_TRANSACTION]
    )


def test_benchmark_with_fakes_records_everything(dataset, ruleset: Ruleset) -> None:  # type: ignore[no-untyped-def]
    results = run_benchmark(
        dataset,
        ruleset,
        command=["ledger", "bench", "run", "--seed", "21"],
        sweep_thresholds=(9000, 0, 3000),
        scaling_sizes=(30, 60),
        overrides=fake_factories(),  # type: ignore[arg-type]
    )
    assert results.label == "SYNTHETIC"
    assert results.command == ("ledger", "bench", "run", "--seed", "21")
    assert results.stage_overrides == tuple(sorted(fake_factories()))
    assert [m.method for m in results.methods] == ["a", "b", "c"]
    assert results.ruleset_id == ruleset.ruleset_id
    assert results.dataset.seed == 21 and results.dataset.digest == dataset.digest
    for m in results.methods:
        assert m.metrics.evaluated == len(dataset.truth)
    assert results.abstention is not None
    # Sweep: sorted thresholds, distinct rule set ids, each validated.
    assert [p.propose_min_millibits for p in results.sweep] == [0, 3000, 9000]
    assert len({p.ruleset_id for p in results.sweep}) == 3
    # Scaling: one point per size and engine method, larger sizes produce more transactions.
    assert {(p.target_transactions, p.method) for p in results.scaling} == {
        (30, "b"),
        (30, "c"),
        (60, "b"),
        (60, "c"),
    }
    by_size = {p.target_transactions: p.transactions for p in results.scaling}
    assert by_size[60] > by_size[30]
    assert all("validate" in p.stage_timings_ms for p in results.scaling)


def test_with_propose_threshold_revalidates(ruleset: Ruleset) -> None:
    floor = ruleset.classification.suggest_min_millibits
    lowered = with_propose_threshold(ruleset, floor - 5000)
    assert lowered.classification.propose_min_millibits == floor - 5000
    assert lowered.classification.suggest_min_millibits == floor - 5000  # kept <= propose
    assert lowered.ruleset_id != ruleset.ruleset_id
    shipped = ruleset.classification.propose_min_millibits
    assert with_propose_threshold(ruleset, shipped).ruleset_id == ruleset.ruleset_id


def test_scale_config_is_proportional() -> None:
    scaled = scale_config(TINY, 300, 100)
    assert (scaled.customers, scaled.vendors, scaled.noise_transactions) == (18, 6, 9)
    assert scaled.rent_roll_tenants == 0
    with pytest.raises(ValueError, match="parties"):
        scale_config(TINY, 10_000_000, 10)


def test_sweep_requires_method_c(dataset, ruleset: Ruleset) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError, match="method c"):
        run_benchmark(
            dataset, ruleset, command=["x"], methods=[Method.GREEDY], sweep_thresholds=(1,)
        )


def test_scaling_harness_is_seeded(ruleset: Ruleset) -> None:
    first = scaling_harness(TINY, (40,), 3, ruleset, overrides=fake_factories())  # type: ignore[arg-type]
    second = scaling_harness(TINY, (40,), 3, ruleset, overrides=fake_factories())  # type: ignore[arg-type]
    assert first[0].dataset_digest == second[0].dataset_digest


def test_real_engine_small_benchmark(ruleset: Ruleset) -> None:
    # The pipeline's independent validator runs inside every reconcile call: a defect raises.
    data = generate(TINY.model_copy(update={"rent_roll_tenants": 4}), 4)
    results = run_benchmark(data, ruleset, command=["test"], sweep_thresholds=(6000, 12000))
    assert results.stage_overrides == ()
    c = next(m for m in results.methods if m.method == "c")
    assert c.output_digest is not None
    q = c.metrics
    assert q.true_positive + q.false_positive == q.proposed
    assert q.true_positive + q.false_negative == q.with_truth
    assert results.sweep[1].proposed <= results.sweep[0].proposed  # higher bar, fewer proposals
