"""Benchmark metrics.

Unit of evaluation: one bank transaction. A method's answer for a transaction is either an
allocation set ``{(item_id, amount_minor), ...}`` (it proposed a match) or nothing. Ground truth
is the true allocation set, or nothing for noise. A proposal is correct only when its allocation
set equals the true set exactly -- right items *and* right amounts -- so a payment applied to the
right invoice for the wrong amount counts as wrong.

* ``TP``: proposed and equal to the truth; ``FP``: proposed and not equal (including any
  proposal for a noise transaction); ``FN``: truth exists and no equal proposal (missed or
  wrong). Precision ``TP / (TP + FP)``, recall ``TP / (TP + FN)``, F1 their harmonic mean.
* Automation rate: share of evaluated transactions that received a proposal (no human needed to
  find the match; a human still approves it).
* Abstention quality: among transactions the full pipeline abstained on, the share where the
  one-to-one method without abstention was wrong -- how often abstaining avoided an error.
* Wilson score intervals (95% by default) for every binomial proportion; F1 is not a binomial
  proportion and gets no interval.

Ratios are exact ``Fraction`` values rounded half-even to four decimal places for reporting, so
reported numbers are reproducible; the Wilson z quantile comes from ``scipy.stats.norm.ppf``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from fractions import Fraction
from typing import Final

from scipy.stats import norm

AllocationSet = frozenset[tuple[str, int]]

_PLACES: Final = Decimal("0.0001")
DEFAULT_CONFIDENCE_PERCENT: Final = 95


def quantize(value: Fraction | Decimal) -> Decimal:
    """Exact rational -> Decimal with four places, half-even."""
    with localcontext() as ctx:
        ctx.prec = 40
        if isinstance(value, Fraction):
            dec = Decimal(value.numerator) / Decimal(value.denominator)
        else:
            dec = value
        return dec.quantize(_PLACES, rounding=ROUND_HALF_EVEN)


def ratio(numerator: int, denominator: int) -> Decimal | None:
    if denominator == 0:
        return None
    return quantize(Fraction(numerator, denominator))


@dataclass(frozen=True, slots=True)
class Interval:
    low: Decimal
    high: Decimal


def z_quantile(confidence_percent: int) -> Decimal:
    """Two-sided standard-normal quantile, e.g. 95 -> 1.959963984540054."""
    if not 0 < confidence_percent < 100:
        raise ValueError("confidence must be a percentage strictly between 0 and 100")
    tail = 1 - (1 - confidence_percent / 100) / 2
    return Decimal(repr(float(norm.ppf(tail))))


def wilson_interval(
    successes: int, trials: int, confidence_percent: int = DEFAULT_CONFIDENCE_PERCENT
) -> Interval | None:
    """Wilson score interval for ``successes / trials``; ``None`` when ``trials == 0``.

    centre = (p + z^2 / 2n) / (1 + z^2 / n),
    half   = z / (1 + z^2 / n) * sqrt(p (1 - p) / n + z^2 / 4n^2).
    """
    if trials == 0:
        return None
    if not 0 <= successes <= trials:
        raise ValueError("successes must lie in [0, trials]")
    z = z_quantile(confidence_percent)
    with localcontext() as ctx:
        ctx.prec = 40
        n = Decimal(trials)
        p = Decimal(successes) / n
        z2 = z * z
        denominator = 1 + z2 / n
        centre = (p + z2 / (2 * n)) / denominator
        half = z / denominator * (p * (1 - p) / n + z2 / (4 * n * n)).sqrt()
        low = max(Decimal(0), centre - half)
        high = min(Decimal(1), centre + half)
    return Interval(quantize(low), quantize(high))


@dataclass(frozen=True, slots=True)
class MatchMetrics:
    evaluated: int  # transactions in the dataset
    with_truth: int  # transactions with a true allocation set (not noise)
    proposed: int
    true_positive: int
    false_positive: int
    false_negative: int
    precision: Decimal | None
    precision_ci: Interval | None
    recall: Decimal | None
    recall_ci: Interval | None
    f1: Decimal | None
    automation_rate: Decimal | None
    automation_ci: Interval | None


def match_metrics(
    predictions: Mapping[str, AllocationSet],
    truth: Mapping[str, AllocationSet | None],
    confidence_percent: int = DEFAULT_CONFIDENCE_PERCENT,
) -> MatchMetrics:
    """``truth`` has one entry per evaluated transaction; predictions for transactions outside
    ``truth`` are an error (the method answered about something that was not asked)."""
    unknown = sorted(set(predictions) - set(truth))
    if unknown:
        raise ValueError(f"predictions for transactions without ground truth: {unknown[:5]}")
    tp = fp = fn = 0
    for txn_id, true_set in truth.items():
        predicted = predictions.get(txn_id)
        if predicted is not None:
            if predicted == true_set:
                tp += 1
            else:
                fp += 1
        if true_set is not None and predicted != true_set:
            fn += 1
    proposed = len(predictions)
    precision = Fraction(tp, tp + fp) if tp + fp else None
    recall = Fraction(tp, tp + fn) if tp + fn else None
    f1: Decimal | None = None
    if precision is not None and recall is not None and precision + recall > 0:
        f1 = quantize(2 * precision * recall / (precision + recall))
    elif precision is not None and recall is not None:
        f1 = quantize(Fraction(0))
    return MatchMetrics(
        evaluated=len(truth),
        with_truth=sum(1 for v in truth.values() if v is not None),
        proposed=proposed,
        true_positive=tp,
        false_positive=fp,
        false_negative=fn,
        precision=quantize(precision) if precision is not None else None,
        precision_ci=wilson_interval(tp, tp + fp, confidence_percent),
        recall=quantize(recall) if recall is not None else None,
        recall_ci=wilson_interval(tp, tp + fn, confidence_percent),
        f1=f1,
        automation_rate=ratio(proposed, len(truth)),
        automation_ci=wilson_interval(proposed, len(truth), confidence_percent),
    )


@dataclass(frozen=True, slots=True)
class AbstentionQuality:
    abstained: int  # transactions the full pipeline abstained on
    baseline_wrong: int  # of those, where the one-to-one method's answer differed from truth
    baseline_wrong_share: Decimal | None
    baseline_wrong_ci: Interval | None


def abstention_quality(
    abstained: frozenset[str],
    baseline_predictions: Mapping[str, AllocationSet],
    truth: Mapping[str, AllocationSet | None],
    confidence_percent: int = DEFAULT_CONFIDENCE_PERCENT,
) -> AbstentionQuality:
    """Share of abstained transactions on which the baseline was wrong.

    "Wrong" means the baseline's answer differs from the truth, treating "no proposal" as an
    answer: proposing for a noise transaction is wrong, staying silent on noise is right, and
    staying silent on a transaction that has a true match is wrong (a miss).
    """
    considered = sorted(t for t in abstained if t in truth)
    wrong = sum(1 for t in considered if baseline_predictions.get(t) != truth[t])
    return AbstentionQuality(
        abstained=len(considered),
        baseline_wrong=wrong,
        baseline_wrong_share=ratio(wrong, len(considered)),
        baseline_wrong_ci=wilson_interval(wrong, len(considered), confidence_percent),
    )


__all__ = [
    "DEFAULT_CONFIDENCE_PERCENT",
    "AbstentionQuality",
    "AllocationSet",
    "Interval",
    "MatchMetrics",
    "abstention_quality",
    "match_metrics",
    "quantize",
    "ratio",
    "wilson_interval",
    "z_quantile",
]
