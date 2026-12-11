"""Pipeline orchestration.

This module owns the order of stages, input canonicalisation, exclusion rules, the shared
``MatchContext``, defect checks between stages, digests and statistics. It contains no matching
logic: every decision is made by a stage implementation (see ``ledger.contracts.engine``).

Determinism: the input is canonicalised (every collection sorted by id) before any stage sees
it, components are processed in ``component_id`` order, and digests use canonical JSON. Two
runs over the same input -- in any order -- with the same rule set and options produce
byte-identical canonical output (timings aside, which are excluded from digests).
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from types import MappingProxyType
from typing import Final

from ledger import __version__
from ledger.canonical import digest
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    DuplicateFinding,
    ExcludedTxn,
    ExclusionReason,
    MatchContext,
    MatchDecision,
    NormalizedItem,
    Outcome,
    PipelineOptions,
    Stages,
)
from ledger.domain import (
    BankTransaction,
    Direction,
    EngineInput,
    ExceptionKind,
    OpenItem,
    PeriodLock,
    RunResult,
    RunStats,
    TxnStatus,
)
from ledger.errors import DefectError, EngineInputError, ValidationDefect

# Bump when a change alters which proposals or exceptions a given input produces.
# 2: a single-item partial reading is no longer enumerated when an adjustment rule explains the
#    shortfall on that item (processor fees, early-payment discounts, small write-offs).
# 3: per-transaction candidate caps rank amount fit within the adjustment envelope; CONTESTED
#    is limited to items an overflowed transaction could still use in a pattern it did not
#    enumerate; a transaction with no positive pattern lists its best non-positive readings and
#    is AMBIGUOUS when the best two are closer than the margin threshold.
# 4: group and consolidated-partial enumeration is score-aware: subsets that provably cannot
#    score above 0 are neither listed nor counted towards the pattern limit, so a transaction
#    overflows only when a pattern that could be selected may be missing, and CONTESTED claims
#    only items such a pattern could use. A match that uses an item with an indistinguishable
#    quarantined twin (same issue date, amount, document number, due date, terms, references)
#    is AMBIGUOUS instead of proposed.
ALGORITHM_VERSION: Final = "4"


def _profile(n: NormalizedItem) -> tuple[object, ...]:
    item = n.item
    return (
        item.issue_date,
        item.open_amount,
        n.doc_ref,
        item.due_date,
        item.terms,
        tuple(sorted(item.references)),
    )


def _indistinguishable(
    findings: Iterable[DuplicateFinding], items: Mapping[str, NormalizedItem]
) -> dict[str, tuple[str, ...]]:
    """Kept item id -> its quarantined duplicates that no record field distinguishes from it
    (``ledger.engine.duplicates``, "Indistinguishable twins"). Only quarantining item findings
    count: a duplicate that stays matchable competes in matching and needs no special case."""
    out: dict[str, tuple[str, ...]] = {}
    for finding in findings:
        if finding.kind != "item" or not finding.quarantine:
            continue
        keep = items.get(finding.keep_id)
        if keep is None:
            continue
        profile = _profile(keep)
        twins = tuple(
            d for d in finding.duplicate_ids if d in items and _profile(items[d]) == profile
        )
        if twins:
            out[finding.keep_id] = twins
    return out


def canonicalize_input(engine_input: EngineInput) -> EngineInput:
    """Return the input with every collection in canonical (id-sorted) order."""
    return replace(
        engine_input,
        transactions=tuple(sorted(engine_input.transactions, key=lambda t: t.txn_id)),
        items=tuple(sorted(engine_input.items, key=lambda i: i.item_id)),
        counterparties=tuple(sorted(engine_input.counterparties, key=lambda c: c.counterparty_id)),
        aliases=tuple(
            sorted(engine_input.aliases, key=lambda a: (a.counterparty_id, a.text, a.source))
        ),
        remittances=tuple(sorted(engine_input.remittances, key=digest)),
        documents=tuple(sorted(engine_input.documents, key=lambda d: (d.item_id, d.document_id))),
        period_locks=tuple(
            sorted(
                engine_input.period_locks,
                key=lambda p: (p.account_id or "", p.locked_through),
            )
        ),
    )


def input_digest(engine_input: EngineInput) -> str:
    """Digest of the canonicalised input. Order of the original collections is irrelevant."""
    return digest(canonicalize_input(engine_input))


def _check_input(engine_input: EngineInput) -> None:
    """Structural preconditions. Violations are caller errors, reported precisely."""

    def unique(ids: Sequence[str], what: str) -> None:
        dupes = sorted(k for k, n in Counter(ids).items() if n > 1)
        if dupes:
            raise EngineInputError(f"duplicate {what} ids: {dupes[:5]}")

    unique([t.txn_id for t in engine_input.transactions], "transaction")
    unique([i.item_id for i in engine_input.items], "item")
    unique([c.counterparty_id for c in engine_input.counterparties], "counterparty")
    known_cp = {c.counterparty_id for c in engine_input.counterparties}
    for item in engine_input.items:
        if item.counterparty_id not in known_cp:
            raise EngineInputError(
                f"item {item.item_id} references unknown counterparty {item.counterparty_id}"
            )
        if item.total.currency != item.open_amount.currency:
            raise EngineInputError(f"item {item.item_id}: total and open amount currencies differ")
        if item.open_amount.minor < 0 or item.total.minor <= 0:
            raise EngineInputError(f"item {item.item_id}: amounts must be positive magnitudes")
        if item.open_amount.minor > item.total.minor:
            raise EngineInputError(f"item {item.item_id}: open amount exceeds total")
    for alias in engine_input.aliases:
        if alias.counterparty_id not in known_cp:
            raise EngineInputError(
                f"alias {alias.text!r} references unknown counterparty {alias.counterparty_id}"
            )
    known_txn = {t.txn_id for t in engine_input.transactions}
    for remittance in engine_input.remittances:
        if remittance.txn_id not in known_txn:
            raise EngineInputError(f"remittance references unknown transaction {remittance.txn_id}")
    known_items = {i.item_id for i in engine_input.items}
    for document in engine_input.documents:
        if document.item_id not in known_items:
            raise EngineInputError(f"document {document.document_id} references unknown item")


def _locked(txn: BankTransaction, locks: Sequence[PeriodLock]) -> PeriodLock | None:
    for lock in locks:
        if (lock.account_id is None or lock.account_id == txn.account_id) and (
            txn.booked_date <= lock.locked_through
        ):
            return lock
    return None


def _partition_transactions(
    txns: Sequence[BankTransaction], ruleset: Ruleset, locks: Sequence[PeriodLock]
) -> tuple[list[BankTransaction], list[ExcludedTxn]]:
    matchable: list[BankTransaction] = []
    excluded: list[ExcludedTxn] = []
    registry = ruleset.currency_registry
    for txn in txns:
        if txn.status is TxnStatus.PENDING:
            excluded.append(ExcludedTxn(txn.txn_id, ExclusionReason.PENDING, "pending"))
        elif txn.status is TxnStatus.REMOVED:
            excluded.append(ExcludedTxn(txn.txn_id, ExclusionReason.REMOVED, "removed at source"))
        elif txn.amount.minor == 0:
            excluded.append(ExcludedTxn(txn.txn_id, ExclusionReason.ZERO_AMOUNT, "zero amount"))
        elif txn.amount.currency not in registry:
            excluded.append(
                ExcludedTxn(
                    txn.txn_id,
                    ExclusionReason.UNSUPPORTED_CURRENCY,
                    f"currency {txn.amount.currency} is not registered in the rule set",
                )
            )
        elif (lock := _locked(txn, locks)) is not None:
            excluded.append(
                ExcludedTxn(
                    txn.txn_id,
                    ExclusionReason.PERIOD_LOCKED,
                    f"booked {txn.booked_date.isoformat()} on or before lock "
                    f"{lock.locked_through.isoformat()}",
                )
            )
        else:
            matchable.append(txn)
    return matchable, excluded


def _matchable_items(items: Sequence[OpenItem], ruleset: Ruleset) -> list[OpenItem]:
    registry = ruleset.currency_registry
    return [i for i in items if i.open_amount.minor > 0 and i.open_amount.currency in registry]


def _population(items: Sequence[NormalizedItem]) -> dict[tuple[str, Direction], tuple[int, ...]]:
    buckets: dict[tuple[str, Direction], list[int]] = {}
    for n in items:
        key = (n.item.open_amount.currency, n.item.direction)
        buckets.setdefault(key, []).append(n.item.open_amount.minor)
    return {key: tuple(sorted(values)) for key, values in sorted(buckets.items())}


class _Timer:
    def __init__(self) -> None:
        self.ms: dict[str, int] = {}

    def lap(self, name: str, start_ns: int) -> int:
        now = time.perf_counter_ns()
        self.ms[name] = self.ms.get(name, 0) + (now - start_ns) // 1_000_000
        return now


def run_pipeline(
    engine_input: EngineInput,
    ruleset: Ruleset,
    stages: Stages,
    options: PipelineOptions,
) -> RunResult:
    timer = _Timer()
    t0 = time.perf_counter_ns()

    canonical = canonicalize_input(engine_input)
    _check_input(canonical)
    in_digest = digest(canonical)

    matchable_txns, excluded = _partition_transactions(
        canonical.transactions, ruleset, canonical.period_locks
    )
    matchable_ids = {t.txn_id for t in matchable_txns}
    items = _matchable_items(canonical.items, ruleset)
    counterparties = {c.counterparty_id: c for c in canonical.counterparties}
    remittances = [r for r in canonical.remittances if r.txn_id in matchable_ids]
    item_ids = {i.item_id for i in items}
    documents = [d for d in canonical.documents if d.item_id in item_ids]
    t0 = timer.lap("prepare", t0)

    norm_txns = stages.normalizer.normalize_transactions(matchable_txns, remittances)
    norm_items = stages.normalizer.normalize_items(items, counterparties, documents)
    if [n.txn_id for n in norm_txns] != [t.txn_id for t in matchable_txns]:
        raise DefectError("normalizer must return one result per transaction in input order")
    if [n.item_id for n in norm_items] != [i.item_id for i in items]:
        raise DefectError("normalizer must return one result per item in input order")
    t0 = timer.lap("normalize", t0)

    resolution = stages.entity_resolver.resolve(
        norm_txns, norm_items, canonical.counterparties, canonical.aliases
    )
    t0 = timer.lap("entities", t0)

    duplicates = stages.duplicate_detector.detect(norm_txns, norm_items, resolution)
    quarantined = {
        dup_id
        for finding in duplicates
        if finding.kind == "item" and finding.quarantine
        for dup_id in finding.duplicate_ids
    }
    matchable_items = [n for n in norm_items if n.item_id not in quarantined]
    t0 = timer.lap("duplicates", t0)

    ctx = MatchContext(
        ruleset=ruleset,
        options=options,
        as_of=canonical.as_of,
        txns={n.txn_id: n for n in norm_txns},
        items={n.item_id: n for n in matchable_items},
        resolution=resolution,
        population=_population(matchable_items),
        twins=MappingProxyType(_indistinguishable(duplicates, {n.item_id: n for n in norm_items})),
    )

    graph = stages.candidate_generator.generate(ctx)
    t0 = timer.lap("candidates", t0)

    decisions: list[MatchDecision] = []
    solver_status: Counter[str] = Counter()
    solver_counts: Counter[str] = Counter()
    pattern_count = overflowed = 0
    largest_txns = largest_items = 0
    for component in sorted(graph.components, key=lambda c: c.component_id):
        largest_txns = max(largest_txns, len(component.txn_ids))
        largest_items = max(largest_items, len(component.item_ids))
        evidence = stages.edge_scorer.score(component, ctx)
        t0 = timer.lap("scoring", t0)
        patterns = stages.pattern_enumerator.enumerate(component, evidence, ctx)
        pattern_count += sum(len(tp.patterns) for tp in patterns.by_txn.values())
        overflowed += sum(1 for tp in patterns.by_txn.values() if tp.overflow)
        t0 = timer.lap("patterns", t0)
        solution = stages.solver.solve(component, patterns, ctx)
        solver_status[solution.status.value] += 1
        for key in ("restricted_solves", "margin_lower_bounds"):
            solver_counts[key] += int(solution.stats.get(key, 0))
        t0 = timer.lap("solve", t0)
        component_decisions = stages.classifier.classify(component, patterns, solution, ctx)
        if [d.txn_id for d in component_decisions] != list(component.txn_ids):
            raise DefectError(
                f"classifier must return one decision per transaction of {component.component_id}"
            )
        decisions.extend(component_decisions)
        t0 = timer.lap("classify", t0)

    pruned = set(graph.pruned_txn_ids)
    if not pruned <= set(graph.isolated_txn_ids):
        raise DefectError("pruned transactions must be reported as isolated")
    decisions.extend(
        MatchDecision(
            txn_id=txn_id,
            outcome=Outcome.PRUNED,
            component_id=None,
            reasons=(
                "every candidate item of this transaction was dropped while sparsifying an "
                "oversized component; the transaction was not considered by the solver",
            ),
        )
        if txn_id in pruned
        else MatchDecision(
            txn_id=txn_id,
            outcome=Outcome.UNMATCHED,
            component_id=None,
            reasons=("no open item passed the candidate filters",),
        )
        for txn_id in graph.isolated_txn_ids
    )
    decided = sorted(d.txn_id for d in decisions)
    if decided != sorted(matchable_ids):
        raise DefectError("every matchable transaction must receive exactly one decision")

    proposals, exceptions = stages.explainer.build(decisions, duplicates, excluded, ctx, in_digest)
    proposed = sorted(d.txn_id for d in decisions if d.outcome is Outcome.PROPOSE)
    if sorted(p.txn_id for p in proposals) != proposed:
        raise DefectError("explainer must emit exactly one proposal per PROPOSE decision")
    t0 = timer.lap("explain", t0)

    report = stages.validator.validate(
        proposals, canonical, ruleset, quarantined_item_ids=frozenset(quarantined)
    )
    if report.checked != len(proposals):
        raise DefectError("validator must check every proposal")
    if not report.ok:
        raise ValidationDefect(
            [
                {"proposal_id": f.proposal_id, "check": f.check, "detail": f.detail}
                for f in report.failures
            ]
        )
    timer.lap("validate", t0)

    exception_counts: Counter[str] = Counter(e.kind.value for e in exceptions)
    stats = RunStats(
        transactions_in=len(canonical.transactions),
        items_in=len(canonical.items),
        transactions_excluded=dict(sorted(Counter(e.reason.value for e in excluded).items())),
        pairs_possible=graph.stats.pairs_possible,
        edges=graph.stats.edges_kept,
        components=len(graph.components),
        largest_component_transactions=largest_txns,
        largest_component_items=largest_items,
        patterns=pattern_count,
        solver_status=dict(sorted(solver_status.items())),
        proposals=len(proposals),
        exceptions={k.value: exception_counts.get(k.value, 0) for k in ExceptionKind},
        edges_dropped={
            "sparsify": graph.stats.edges_dropped_sparsify,
            "top_k": graph.stats.edges_dropped_topk,
            "top_k_in_envelope": graph.stats.edges_dropped_topk_in_envelope,
            "window": graph.stats.edges_dropped_window,
        },
        sparsify_rounds=graph.stats.sparsify_rounds,
        oversized_components=sum(1 for c in graph.components if c.oversized),
        pruned_transactions=len(pruned),
        overflowed_transactions=overflowed,
        restricted_solves=solver_counts["restricted_solves"],
        margin_lower_bounds=solver_counts["margin_lower_bounds"],
        timings_ms=dict(timer.ms),
    )
    sorted_proposals = tuple(sorted(proposals, key=lambda p: p.proposal_id))
    sorted_exceptions = tuple(sorted(exceptions, key=lambda e: e.exception_id))
    output_digest = digest(
        {"proposals": sorted_proposals, "exceptions": sorted_exceptions, "stats": stats}
    )
    return RunResult(
        engine_version=__version__,
        algorithm_version=ALGORITHM_VERSION,
        ruleset_id=ruleset.ruleset_id,
        input_digest=in_digest,
        output_digest=output_digest,
        proposals=sorted_proposals,
        exceptions=sorted_exceptions,
        stats=stats,
    )
