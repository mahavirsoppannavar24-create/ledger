"""Benchmark results files and the Markdown report rendered from them.

The results JSON is the record of a run; the Markdown report is a pure function of it. Every
number in the report is formatted from a field of ``BenchmarkResults`` (decimals through their
canonical text, so the report shows exactly the digits stored in the JSON), and the report
states the command, seed, rule set id, engine, algorithm and generator versions and the dataset
label. Static text in the template contains no figures.
"""

from __future__ import annotations

import json
import os
import shlex
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path

from ledger.bench.metrics import Interval
from ledger.bench.runner import BenchmarkResults, MethodResult
from ledger.canonical import to_canonical
from ledger.codec import DecodeError, decode
from ledger.errors import InputError


def results_json(results: BenchmarkResults) -> str:
    """Deterministic, human-readable JSON (sorted keys, two-space indent, decimals as strings)."""
    return json.dumps(to_canonical(results), sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def write_text_atomic(path: Path, text: str) -> None:
    """Write via a temporary sibling and rename, so readers never see a partial file. Missing
    parent directories are created; the temporary file is removed if the write fails."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_results(results: BenchmarkResults, path: Path) -> None:
    write_text_atomic(path, results_json(results))


def load_results(path: Path) -> BenchmarkResults:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"), parse_float=_reject_float)
        results = decode(BenchmarkResults, raw)
    except (OSError, ValueError, DecodeError) as exc:
        raise InputError(f"{path}: not a benchmark results file: {exc}") from exc
    if results.label != "SYNTHETIC":
        raise InputError(f"{path}: results are not labelled SYNTHETIC")
    return results


def _reject_float(text: str) -> Decimal:
    raise ValueError(f"binary float literal {text!r} in results file")


# ============================================================================================
# Markdown
# ============================================================================================


def _fmt(value: object) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, Decimal):
        return str(to_canonical(value))
    if isinstance(value, Interval):
        return f"[{_fmt(value.low)}, {_fmt(value.high)}]"
    return str(value)


def _table(header: Sequence[str], rows: Iterable[Sequence[object]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines.extend("| " + " | ".join(_fmt(c) for c in row) + " |" for row in rows)
    return lines


def _timings(timings: Mapping[str, int]) -> str:
    if not timings:
        return "n/a"
    return ", ".join(f"{stage} {ms}" for stage, ms in sorted(timings.items()))


def _method_label(method: str) -> str:
    return f"({method})"


def render_markdown(results: BenchmarkResults) -> str:
    r = results
    d = r.dataset
    command = " ".join(shlex.quote(part) for part in r.command)
    out: list[str] = [
        "# Ledger matching benchmark on synthetic data",
        "",
        f"Dataset label: **{d.label}**. Every transaction, open item and party in this benchmark "
        "was produced by the seeded generator in `ledger.bench.generator`; none describes a real "
        "business. All figures below are rendered from the results file written by the command "
        "under Provenance; none is entered by hand.",
        "",
    ]
    if r.stage_overrides:
        out += [
            "**Engine stages were replaced for this run** ("
            + ", ".join(f"`{s}`" for s in r.stage_overrides)
            + "): these results do not measure the shipped engine.",
            "",
        ]
    out += ["## Provenance", ""]
    out += _table(
        ("Field", "Value"),
        [
            ("Command", f"`{command}`"),
            ("Dataset label", d.label),
            ("Seed", d.seed),
            ("Dataset digest", f"`{d.digest}`"),
            ("Rule set", f"`{r.ruleset_id}`"),
            ("Engine version", r.engine_version),
            ("Algorithm version", r.algorithm_version),
            ("Generator version", r.generator_version),
            ("NumPy version (generator stream)", d.numpy_version),
            ("Interval confidence (percent)", r.confidence_percent),
        ],
    )
    out += ["", "## Dataset", ""]
    out += _table(
        (
            "Transactions",
            "Open items",
            "Counterparties",
            "With a true match",
            "Noise",
            "Duplicate items",
            "Unpaid items",
        ),
        [
            (
                d.transactions,
                d.items,
                d.counterparties,
                d.with_truth,
                d.noise,
                d.duplicate_items,
                d.unpaid_items,
            )
        ],
    )
    out += ["", "Transactions by generated behaviour:", ""]
    out += _table(("Behaviour", "Transactions"), sorted(d.behaviours.items()))
    if d.fallbacks:
        out += ["", "Behaviours that fell back to an exact payment (adjustment above a limit):", ""]
        out += _table(("Behaviour", "Fallbacks"), sorted(d.fallbacks.items()))

    out += ["", "## Methods", ""]
    out += [f"- **{_method_label(m.method)}** {m.description}" for m in r.methods]
    out += [
        "",
        "A proposal is correct only when its allocation set (items and amounts) equals the "
        "ground truth exactly. Precision is correct proposals over proposals; recall is correct "
        "proposals over transactions with a true match; automation rate is proposals over all "
        "transactions. Intervals are Wilson score intervals.",
        "",
        "## Match quality",
        "",
    ]
    out += _table(
        (
            "Method",
            "Proposed",
            "Correct",
            "Wrong",
            "Missed",
            "Precision",
            "Precision interval",
            "Recall",
            "Recall interval",
            "F1",
            "Automation rate",
            "Automation interval",
        ),
        [_quality_row(m) for m in r.methods],
    )
    if r.ceiling is not None:
        c = r.ceiling
        out += [
            "",
            "### Recall ceiling for a method that does not guess",
            "",
            "True matches the records cannot identify: any proposal there is a guess between "
            "readings no record field distinguishes, so a method that does not guess abstains "
            "and its recall is at most the knowable share. Criteria (`ledger.bench.cases`): "
            "U1 a true item has a same-day identical copy; U2 a partial payment without a usable "
            "reference and another open item of the payer it could part-pay; U3 a one-to-one "
            "payment without a reference and another open item of the payer with the same "
            "amount; U4 a lumped payment without a reference and another subset of the payer's "
            "items with the same total. The criteria are narrow, so the ceiling is an upper "
            "bound.",
            "",
        ]
        out += _table(
            ("With a true match", "U1", "U2", "U3", "U4", "Knowable", "Recall ceiling"),
            [
                (
                    c.with_truth,
                    *(c.unknowable.get(k, 0) for k in ("U1", "U2", "U3", "U4")),
                    c.knowable,
                    c.ceiling,
                )
            ],
        )
    if r.cases:
        methods = [m.method for m in r.methods]
        header = (
            "Case",
            "Transactions",
            "With a true match",
            "Unknowable",
            *(
                f"{_method_label(m)} {col}"
                for m in methods
                for col in ("correct", "wrong", "recall")
            ),
        )
        for dimension, title in (
            ("behaviour", "Results by generated behaviour"),
            ("reference", "Results by how the payment shows the reference"),
        ):
            rows = [row for row in r.cases if row.dimension == dimension]
            if not rows:
                continue
            out += ["", f"### {title}", ""]
            out += _table(
                header,
                [
                    (
                        row.case,
                        row.transactions,
                        row.with_truth,
                        row.unknowable,
                        *(
                            value
                            for m in methods
                            for value in (
                                row.by_method[m].correct,
                                row.by_method[m].wrong,
                                row.by_method[m].recall,
                            )
                        ),
                    )
                    for row in rows
                ],
            )
        out += [
            "",
            "Wrong counts proposals whose allocation set differs from the truth (noise rows: any "
            "proposal). Recall is correct proposals over transactions with a true match in the "
            "row.",
        ]

    kinds = sorted({k for m in r.methods for k in m.exceptions_by_kind})
    out += ["", "## Exceptions by kind", ""]
    out += _table(
        ("Kind", *(_method_label(m.method) for m in r.methods)),
        [(k, *(m.exceptions_by_kind.get(k, "n/a") for m in r.methods)) for k in kinds],
    )
    out += [
        "",
        "Method (a) produces no typed exceptions; its row counts transactions it left unmatched.",
    ]

    if r.abstention is not None:
        a = r.abstention
        out += [
            "",
            "## Abstention quality",
            "",
            "Transactions on which the full pipeline abstained, and how often the one-to-one "
            "method without abstention answered them wrongly.",
            "",
        ]
        out += _table(
            ("Abstained", "Wrong without abstention", "Share", "Interval"),
            [(a.abstained, a.baseline_wrong, a.baseline_wrong_share, a.baseline_wrong_ci)],
        )

    if r.sweep:
        out += [
            "",
            "## Risk and coverage",
            "",
            "Method (c) re-run with the abstention threshold `propose_min_millibits` varied "
            "(`margin_min_millibits` unchanged): precision and recall across the threshold. "
            "Coverage is proposals over all transactions; risk is wrong proposals over proposals "
            "(1 - precision).",
            "",
        ]
        out += _table(
            (
                "propose_min_millibits",
                "Rule set",
                "Proposed",
                "Correct",
                "Wrong",
                "Precision",
                "Recall",
                "F1",
                "Coverage",
                "Coverage interval",
                "Risk",
                "Risk interval",
            ),
            [
                (
                    p.propose_min_millibits,
                    f"`{p.ruleset_id}`",
                    p.proposed,
                    p.correct,
                    p.wrong,
                    p.precision,
                    p.recall,
                    p.f1,
                    p.coverage,
                    p.coverage_ci,
                    p.risk,
                    p.risk_ci,
                )
                for p in r.sweep
            ],
        )

    out += [
        "",
        "## Runtime",
        "",
        "Wall-clock milliseconds on the machine that ran the command; timings are excluded from "
        "run digests and vary between machines.",
        "",
    ]
    out += _table(
        ("Method", "Wall time (ms)", "Stage timings (ms)"),
        [(_method_label(m.method), m.runtime_ms, _timings(m.stage_timings_ms)) for m in r.methods],
    )
    stats_rows = [
        (_method_label(m.method), _timings(m.run_stats)) for m in r.methods if m.run_stats
    ]
    if stats_rows:
        out += ["", "Engine statistics (deterministic):", ""]
        out += _table(("Method", "Statistics"), stats_rows)

    if r.scaling:
        out += ["", "## Runtime scaling", "", f"Datasets generated with seed {r.scaling_seed}.", ""]
        out += _table(
            (
                "Target transactions",
                "Transactions",
                "Open items",
                "Method",
                "Wall time (ms)",
                "Stage timings (ms)",
                "Dataset digest",
            ),
            [
                (
                    p.target_transactions,
                    p.transactions,
                    p.items,
                    _method_label(p.method),
                    p.runtime_ms,
                    _timings(p.stage_timings_ms),
                    f"`{p.dataset_digest}`",
                )
                for p in r.scaling
            ],
        )
    return "\n".join(out) + "\n"


def _quality_row(m: MethodResult) -> tuple[object, ...]:
    q = m.metrics
    return (
        _method_label(m.method),
        q.proposed,
        q.true_positive,
        q.false_positive,
        q.false_negative,
        q.precision,
        q.precision_ci,
        q.recall,
        q.recall_ci,
        q.f1,
        q.automation_rate,
        q.automation_ci,
    )


def write_report(results: BenchmarkResults, path: Path) -> str:
    text = render_markdown(results)
    write_text_atomic(path, text)
    return text


__all__ = [
    "load_results",
    "render_markdown",
    "results_json",
    "write_report",
    "write_results",
    "write_text_atomic",
]
