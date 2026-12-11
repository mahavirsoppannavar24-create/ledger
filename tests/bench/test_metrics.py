"""Benchmark metrics against hand-computed values."""

from __future__ import annotations

from decimal import Decimal

import pytest

from ledger.bench.metrics import (
    Interval,
    abstention_quality,
    match_metrics,
    wilson_interval,
    z_quantile,
)

A = frozenset({("i1", 100)})
B = frozenset({("i2", 200)})
AB = frozenset({("i1", 100), ("i2", 200)})


def test_precision_recall_f1_by_hand() -> None:
    truth = {"t1": A, "t2": B, "t3": AB, "t4": None, "t5": A}
    predictions = {
        "t1": A,  # correct
        "t2": B,  # correct
        "t3": A,  # wrong items: FP and FN
        "t4": B,  # proposal on noise: FP
        # t5 missed: FN
    }
    m = match_metrics(predictions, truth)
    assert (m.true_positive, m.false_positive, m.false_negative) == (2, 2, 2)
    assert (m.evaluated, m.with_truth, m.proposed) == (5, 4, 4)
    assert m.precision == Decimal("0.5000")
    assert m.recall == Decimal("0.5000")
    assert m.f1 == Decimal("0.5000")
    assert m.automation_rate == Decimal("0.8000")


def test_wrong_amount_is_not_a_match() -> None:
    m = match_metrics({"t1": frozenset({("i1", 99)})}, {"t1": A})
    assert (m.true_positive, m.false_positive, m.false_negative) == (0, 1, 1)
    assert m.f1 == Decimal("0.0000")


def test_empty_denominators_are_none() -> None:
    m = match_metrics({}, {"t1": None})
    assert m.precision is None and m.precision_ci is None
    assert m.recall is None and m.f1 is None
    assert m.automation_rate == Decimal("0.0000")


def test_predictions_without_truth_are_rejected() -> None:
    with pytest.raises(ValueError, match="without ground truth"):
        match_metrics({"tx": A}, {"t1": A})


def test_z_quantile() -> None:
    assert abs(z_quantile(95) - Decimal("1.959963984540054")) < Decimal("1e-12")
    with pytest.raises(ValueError):
        z_quantile(100)


def test_wilson_reference_values() -> None:
    # Published Wilson 95% intervals: 8/10 -> [0.4902, 0.9433]; 0/10 -> [0, 0.2775];
    # 10/10 -> [0.7225, 1].
    assert wilson_interval(8, 10) == Interval(Decimal("0.4902"), Decimal("0.9433"))
    assert wilson_interval(0, 10) == Interval(Decimal("0.0000"), Decimal("0.2775"))
    assert wilson_interval(10, 10) == Interval(Decimal("0.7225"), Decimal("1.0000"))
    assert wilson_interval(0, 0) is None
    with pytest.raises(ValueError):
        wilson_interval(3, 2)


def test_wilson_narrows_with_more_trials() -> None:
    small = wilson_interval(8, 10)
    large = wilson_interval(800, 1000)
    assert small is not None and large is not None
    assert large.high - large.low < small.high - small.low
    assert large.low <= Decimal("0.8") <= large.high


def test_abstention_quality_by_hand() -> None:
    truth = {"t1": A, "t2": B, "t3": None, "t4": AB}
    baseline = {"t1": A, "t2": A, "t3": B}  # right, wrong, wrong (noise), t4 missed: wrong
    q = abstention_quality(frozenset({"t1", "t2", "t3", "t4"}), baseline, truth)
    assert (q.abstained, q.baseline_wrong) == (4, 3)
    assert q.baseline_wrong_share == Decimal("0.7500")
    silent_on_noise = abstention_quality(frozenset({"t3"}), {}, truth)
    assert silent_on_noise.baseline_wrong == 0
