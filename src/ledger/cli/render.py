"""Text renderings of engine results, explanations, diffs and capabilities.

Every function returns a string and is a pure function of its arguments: no clock, no
environment, ordering documented per listing. Amounts use ``Money.format`` (no locale), weights
are shown in bits with three decimals (the engine stores integer millibits).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from ledger.cli._core import fmt_bits, fmt_decimal, fmt_money, fmt_signed_money, short_id, table
from ledger.config.settings import Capability
from ledger.domain import (
    Adjustment,
    Allocation,
    Alternative,
    ExceptionCase,
    Explanation,
    Proposal,
    RunResult,
    ScoreTerm,
)
from ledger.engine.diff import FieldChange, RederivationReport, RunDiff


def _nonzero(counts: dict[str, int] | Iterable[tuple[str, int]]) -> list[tuple[str, int]]:
    items = counts.items() if isinstance(counts, dict) else counts
    return sorted((k, v) for k, v in items if v)


def _counts(pairs: list[tuple[str, int]]) -> str:
    return ", ".join(f"{k} {v}" for k, v in pairs) if pairs else "none"


def run_summary(
    result: RunResult,
    *,
    mode: str,
    abstention: bool,
    as_of: str,
    warnings: Sequence[str] = (),
    timings: bool = False,
) -> str:
    stats = result.stats
    excluded = _nonzero(dict(stats.transactions_excluded))
    exceptions = _nonzero(dict(stats.exceptions))
    statuses = _nonzero(dict(stats.solver_status))
    out = [
        "Reconciliation",
        f"  rule set        {result.ruleset_id}",
        f"  engine          {result.engine_version} (algorithm {result.algorithm_version})",
        f"  mode            {mode}, abstention {'on' if abstention else 'off'}",
        f"  as of           {as_of}",
        f"  input digest    {result.input_digest}",
        f"  output digest   {result.output_digest}",
        "",
        f"  transactions    {stats.transactions_in} (excluded: {_counts(excluded)})",
        f"  open items      {stats.items_in}",
        f"  candidate edges {stats.edges} of {stats.pairs_possible} possible pairs",
        f"  components      {stats.components} (largest {stats.largest_component_transactions}"
        f" transactions x {stats.largest_component_items} items)",
        f"  solver          {_counts(statuses)}",
        f"  proposals       {stats.proposals}",
        f"  exceptions      {sum(v for _, v in exceptions)} ({_counts(exceptions)})",
    ]
    if timings:
        out.append(
            "  timings ms      "
            + ", ".join(f"{k} {v}" for k, v in sorted(stats.timings_ms.items()))
        )
    text = "\n".join(out) + "\n"
    if warnings:
        text += "\nWarnings\n" + "".join(f"  {w}\n" for w in warnings)
    if result.proposals:
        rows = [
            [
                short_id(p.txn_id, 16),
                fmt_signed_money(p.txn_amount),
                p.kind.value,
                fmt_bits(p.score_millibits),
                fmt_bits(p.margin_millibits),
                p.explanation.headline,
            ]
            for p in sorted(result.proposals, key=lambda p: p.txn_id)
        ]
        text += "\nProposals (by transaction id)\n" + table(
            ["TRANSACTION", "AMOUNT", "PATTERN", "SCORE BITS", "MARGIN BITS", "EXPLANATION"], rows
        )
    if result.exceptions:
        rows = [
            [
                e.kind.value,
                ",".join(short_id(t, 16) for t in e.txn_ids) or "-",
                e.explanation.headline,
            ]
            for e in sorted(result.exceptions, key=lambda e: (e.kind.value, e.exception_id))
        ]
        text += "\nExceptions (by kind)\n" + table(["KIND", "TRANSACTIONS", "EXPLANATION"], rows)
    return text


# ============================================================================================
# Explanations
# ============================================================================================


def _allocation_lines(allocations: Sequence[Allocation]) -> list[str]:
    return [
        f"    allocate {fmt_money(a.amount):>18} to {a.item_id}"
        f" ({'settles' if a.settles_item else 'part-pays'}; item version {a.item_version})"
        for a in allocations
    ]


def _adjustment_lines(adjustments: Sequence[Adjustment]) -> list[str]:
    return [
        f"    adjust   {fmt_money(a.amount):>18} {a.kind.value}: {a.label}"
        f" [rule {a.rule_id}]" + (f" on {a.item_id}" if a.item_id else "")
        for a in adjustments
    ]


def terms_table(terms: Sequence[ScoreTerm]) -> str:
    rows = [
        [
            t.feature,
            t.level,
            fmt_bits(t.weight_millibits),
            fmt_decimal(t.m),
            fmt_decimal(t.u),
            t.item_id or "-",
            t.detail,
        ]
        for t in terms
    ]
    return table(["FEATURE", "LEVEL", "BITS", "M", "U", "ITEM", "DETAIL"], rows, indent="    ")


def _alternative_lines(alternatives: Sequence[Alternative]) -> list[str]:
    lines: list[str] = []
    for rank, alt in enumerate(alternatives, start=1):
        lines.append(f"    {rank}. {alt.label} (score {fmt_bits(alt.score_millibits)} bits)")
        lines.extend("  " + line for line in _allocation_lines(alt.allocations))
        lines.extend("  " + line for line in _adjustment_lines(alt.adjustments))
    return lines


def explanation_block(explanation: Explanation) -> str:
    out = [f"  {explanation.headline}"]
    if explanation.score_millibits is not None:
        out.append(f"  score  {fmt_bits(explanation.score_millibits)} bits")
    if explanation.margin_millibits is not None:
        out.append(f"  margin {fmt_bits(explanation.margin_millibits)} bits")
    text = "\n".join(out) + "\n"
    if explanation.terms:
        text += "  Evidence terms (weights add up to the score)\n" + terms_table(explanation.terms)
    if explanation.alternatives:
        text += (
            "  Alternatives (best first)\n"
            + "\n".join(_alternative_lines(explanation.alternatives))
            + "\n"
        )
    if explanation.notes:
        text += "  Notes\n" + "".join(f"    {n}\n" for n in explanation.notes)
    if explanation.citations:
        text += "  Evidence citations\n"
        for c in explanation.citations:
            text += f"    {c.description}\n"
            p = c.provenance
            if p is not None:
                where = ", ".join(
                    part
                    for part in (
                        f"source {p.source.value}",
                        f"extractor {p.extractor} {p.extractor_version}",
                        f"document {p.document_id}" if p.document_id else "",
                        f"page {p.page}" if p.page is not None else "",
                        f"span {p.span_offset}+{p.span_length}"
                        if p.span_offset is not None
                        else "",
                        f"confidence {fmt_decimal(p.confidence)}"
                        if p.confidence is not None
                        else "",
                    )
                    if part
                )
                text += f"      provenance: {where}\n"
    return text


def explain_proposal(p: Proposal) -> str:
    head = [
        f"Proposal {p.proposal_id}",
        f"  transaction {p.txn_id} ({fmt_signed_money(p.txn_amount)}, version {p.txn_version})",
        f"  pattern {p.kind.value}" + (f"; flags {', '.join(p.flags)}" if p.flags else ""),
        "  Balance identity: sum(allocations) = |amount| + signed adjustments",
    ]
    lines = head + _allocation_lines(p.allocations) + _adjustment_lines(p.adjustments)
    return "\n".join(lines) + "\n" + explanation_block(p.explanation)


def explain_exception(e: ExceptionCase) -> str:
    head = [
        f"Exception {e.exception_id} ({e.kind.value})",
        f"  transactions {', '.join(e.txn_ids) or '-'}",
        f"  items {', '.join(e.item_ids) or '-'}",
    ]
    text = "\n".join(head) + "\n" + explanation_block(e.explanation)
    extra = [a for a in e.alternatives if a not in e.explanation.alternatives]
    if extra:
        text += "  Candidate explanations\n" + "\n".join(_alternative_lines(extra)) + "\n"
    return text


# ============================================================================================
# Diff and re-derivation
# ============================================================================================


def _changes(changes: Sequence[FieldChange], indent: str = "    ") -> str:
    return "".join(
        f"{indent}{c.path}: {c.before if c.before is not None else '(absent)'} -> "
        f"{c.after if c.after is not None else '(absent)'}\n"
        for c in changes
    )


def run_diff(diff: RunDiff) -> str:
    text = (
        f"Runs are {'identical' if diff.equal else 'different'}\n"
        f"  A output digest {diff.a_output_digest}\n"
        f"  B output digest {diff.b_output_digest}\n"
    )
    if diff.header_changes:
        text += "Header changes\n" + _changes(diff.header_changes)
    text += (
        f"Proposals: {len(diff.proposals_added)} added, {len(diff.proposals_removed)} removed, "
        f"{len(diff.proposals_changed)} changed, {diff.proposals_unchanged} unchanged\n"
    )
    for ref in diff.proposals_added:
        text += f"  + {ref.txn_id} {ref.proposal_id} ({fmt_bits(ref.score_millibits)} bits)\n"
    for ref in diff.proposals_removed:
        text += f"  - {ref.txn_id} {ref.proposal_id} ({fmt_bits(ref.score_millibits)} bits)\n"
    for change in diff.proposals_changed:
        text += f"  ~ {change.txn_id} {change.before_proposal_id} -> {change.after_proposal_id}\n"
        text += _changes(change.changes, "      ")
        if change.truncated:
            text += "      (more differences not shown)\n"
    text += (
        f"Exceptions: {len(diff.exceptions_added)} added, {len(diff.exceptions_removed)} "
        f"removed, {diff.exceptions_unchanged} unchanged\n"
    )
    for e in diff.exceptions_added:
        text += f"  + {e.kind} {e.key}\n"
    for e in diff.exceptions_removed:
        text += f"  - {e.kind} {e.key}\n"
    if diff.stats_changes:
        text += "Statistics changes\n" + _changes(diff.stats_changes)
    return text


def rederivation(report: RederivationReport) -> str:
    verdict = "reproduced" if report.reproduced else "NOT reproduced"
    text = (
        f"Stored run {verdict}\n"
        f"  input digest   expected {report.input_digest_expected}\n"
        f"                 actual   {report.input_digest_actual}\n"
        f"  rule set       expected {report.ruleset_id_expected}\n"
        f"                 actual   {report.ruleset_id_actual}\n"
        f"  engine         expected {report.engine_version_expected} "
        f"(algorithm {report.algorithm_version_expected})\n"
        f"                 actual   {report.engine_version_actual} "
        f"(algorithm {report.algorithm_version_actual})\n"
        f"  output digest  expected {report.output_digest_expected}\n"
        f"                 actual   {report.output_digest_actual}\n"
    )
    if report.notes:
        text += "Notes\n" + "".join(f"  {n}\n" for n in report.notes)
    if not report.diff.equal:
        text += run_diff(report.diff)
    return text


# ============================================================================================
# Capabilities
# ============================================================================================


def capabilities(caps: Sequence[Capability]) -> str:
    rows = [
        [c.name, "available" if c.available else "unavailable", c.reason or "-"]
        for c in sorted(caps, key=lambda c: c.name)
    ]
    return table(["CAPABILITY", "STATE", "REASON"], rows)
