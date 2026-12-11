"""Run comparison and re-derivation.

``diff_results`` compares two ``RunResult`` values field by field; ``rederive`` re-runs the engine
on a stored input and rule set and reports whether the stored result is reproduced bit for bit.

Both are pure and deterministic, and their reports are frozen dataclasses made of strings,
integers, booleans and tuples only, so ``ledger.canonical`` serialises them and ``ledger.codec``
decodes them back. Values inside a field-level change are carried as canonical JSON text:
``None`` means "absent on this side", the text ``"null"`` means "present and null".

Keys:

* proposals are keyed by ``txn_id`` (a run proposes at most one allocation per transaction, so
  this pairs "what did each run conclude about this payment"); proposal ids are content ids
  that change whenever anything upstream changes, so they would make every change look like a
  removal plus an addition;
* exceptions are keyed by ``(kind, txn_ids)``; transaction-less exceptions (duplicate items)
  are keyed by ``(kind, item_ids)`` instead, marked with an ``items:`` prefix.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from ledger.canonical import canonical_json, to_canonical
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import PipelineOptions
from ledger.domain import EngineInput, ExceptionCase, Proposal, RunResult
from ledger.engine import input_digest, reconcile
from ledger.engine.registry import StageFactory

# Bound on leaves reported per changed proposal, so one pathological proposal cannot make a
# report unreadable; ``ProposalChange.truncated`` says when it applied.
_MAX_CHANGES_PER_PROPOSAL: Final = 200


@dataclass(frozen=True, slots=True)
class FieldChange:
    """One differing leaf. ``path`` uses dotted field names and ``[i]`` indices."""

    path: str
    before: str | None  # canonical JSON text; None = absent in the first run
    after: str | None  # canonical JSON text; None = absent in the second run


@dataclass(frozen=True, slots=True)
class ProposalChange:
    txn_id: str
    before_proposal_id: str
    after_proposal_id: str
    changes: tuple[FieldChange, ...]  # sorted by path
    truncated: bool  # more than the reported number of leaves differ


@dataclass(frozen=True, slots=True)
class ProposalRef:
    txn_id: str
    proposal_id: str
    score_millibits: int


@dataclass(frozen=True, slots=True)
class ExceptionRef:
    kind: str
    key: str  # "txns:<id>,<id>" or "items:<id>,<id>"
    exception_id: str


@dataclass(frozen=True, slots=True)
class RunDiff:
    equal: bool  # output digests match
    a_output_digest: str
    b_output_digest: str
    header_changes: tuple[FieldChange, ...]  # versions, rule set id, input digest
    proposals_added: tuple[ProposalRef, ...]  # in b, not in a; sorted by txn_id
    proposals_removed: tuple[ProposalRef, ...]  # in a, not in b
    proposals_changed: tuple[ProposalChange, ...]
    proposals_unchanged: int
    exceptions_added: tuple[ExceptionRef, ...]  # sorted by (kind, key)
    exceptions_removed: tuple[ExceptionRef, ...]
    exceptions_unchanged: int
    stats_changes: tuple[FieldChange, ...]  # deterministic statistics (timings excluded)


@dataclass(frozen=True, slots=True)
class RederivationReport:
    """Outcome of re-running a stored run.

    ``reproduced`` is true exactly when the recomputed input digest equals the stored one, the rule
    set id is the stored run's, and the re-derived output digest equals the stored output
    digest. Engine and algorithm version differences are reported in ``notes``; they do not by
    themselves fail reproduction when the output is identical.
    """

    reproduced: bool
    input_digest_expected: str
    input_digest_actual: str
    input_matches: bool
    ruleset_matches: bool
    ruleset_id_expected: str
    ruleset_id_actual: str
    engine_version_expected: str
    engine_version_actual: str
    algorithm_version_expected: str
    algorithm_version_actual: str
    output_digest_expected: str
    output_digest_actual: str
    diff: RunDiff
    notes: tuple[str, ...]


# ============================================================================================
# Structural diff of canonical values
# ============================================================================================


def _text(value: Any) -> str:
    return canonical_json(value).decode("utf-8")


def _leaf_changes(before: Any, after: Any, path: str, out: list[FieldChange]) -> None:
    """Append leaf differences between two canonical (plain JSON) values."""
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before) | set(after)):
            sub = f"{path}.{key}" if path else key
            if key not in after:
                out.append(FieldChange(sub, _text(before[key]), None))
            elif key not in before:
                out.append(FieldChange(sub, None, _text(after[key])))
            else:
                _leaf_changes(before[key], after[key], sub, out)
        return
    if isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for index, (b, a) in enumerate(zip(before, after, strict=True)):
            _leaf_changes(b, a, f"{path}[{index}]", out)
        return
    if before != after:
        out.append(FieldChange(path, _text(before), _text(after)))


def _changes(before: Any, after: Any) -> list[FieldChange]:
    out: list[FieldChange] = []
    _leaf_changes(to_canonical(before), to_canonical(after), "", out)
    return sorted(out, key=lambda c: c.path)


# ============================================================================================
# diff_results
# ============================================================================================


def _exception_key(exception: ExceptionCase) -> tuple[str, str]:
    if exception.txn_ids:
        return exception.kind.value, "txns:" + ",".join(sorted(exception.txn_ids))
    return exception.kind.value, "items:" + ",".join(sorted(exception.item_ids))


def _proposal_index(result: RunResult) -> dict[str, Proposal]:
    index: dict[str, Proposal] = {}
    for proposal in result.proposals:
        if proposal.txn_id in index:
            # A run with two proposals for one transaction violates the validator's invariant;
            # comparing it by transaction would silently drop one of them.
            raise ValueError(f"run proposes transaction {proposal.txn_id} more than once")
        index[proposal.txn_id] = proposal
    return index


def _exception_index(result: RunResult) -> dict[tuple[str, str], ExceptionCase]:
    index: dict[tuple[str, str], ExceptionCase] = {}
    for exception in result.exceptions:
        key = _exception_key(exception)
        # Two exceptions with the same kind and subjects are one finding for comparison; keep
        # the smallest id so the choice does not depend on input order.
        current = index.get(key)
        if current is None or exception.exception_id < current.exception_id:
            index[key] = exception
    return index


def _ref(proposal: Proposal) -> ProposalRef:
    return ProposalRef(proposal.txn_id, proposal.proposal_id, proposal.score_millibits)


def diff_results(a: RunResult, b: RunResult) -> RunDiff:
    """Compare run ``a`` (before) with run ``b`` (after)."""
    header = _changes(
        {
            "engine_version": a.engine_version,
            "algorithm_version": a.algorithm_version,
            "ruleset_id": a.ruleset_id,
            "input_digest": a.input_digest,
        },
        {
            "engine_version": b.engine_version,
            "algorithm_version": b.algorithm_version,
            "ruleset_id": b.ruleset_id,
            "input_digest": b.input_digest,
        },
    )

    pa, pb = _proposal_index(a), _proposal_index(b)
    added = tuple(_ref(pb[t]) for t in sorted(set(pb) - set(pa)))
    removed = tuple(_ref(pa[t]) for t in sorted(set(pa) - set(pb)))
    changed: list[ProposalChange] = []
    unchanged = 0
    for txn_id in sorted(set(pa) & set(pb)):
        leaves = _changes(pa[txn_id], pb[txn_id])
        if not leaves:
            unchanged += 1
            continue
        changed.append(
            ProposalChange(
                txn_id=txn_id,
                before_proposal_id=pa[txn_id].proposal_id,
                after_proposal_id=pb[txn_id].proposal_id,
                changes=tuple(leaves[:_MAX_CHANGES_PER_PROPOSAL]),
                truncated=len(leaves) > _MAX_CHANGES_PER_PROPOSAL,
            )
        )

    ea, eb = _exception_index(a), _exception_index(b)
    exc_added = tuple(
        ExceptionRef(k[0], k[1], eb[k].exception_id) for k in sorted(set(eb) - set(ea))
    )
    exc_removed = tuple(
        ExceptionRef(k[0], k[1], ea[k].exception_id) for k in sorted(set(ea) - set(eb))
    )

    return RunDiff(
        equal=a.output_digest == b.output_digest,
        a_output_digest=a.output_digest,
        b_output_digest=b.output_digest,
        header_changes=tuple(header),
        proposals_added=added,
        proposals_removed=removed,
        proposals_changed=tuple(changed),
        proposals_unchanged=unchanged,
        exceptions_added=exc_added,
        exceptions_removed=exc_removed,
        exceptions_unchanged=len(set(ea) & set(eb)),
        stats_changes=tuple(_changes(a.stats, b.stats)),  # timings are not canonical fields
    )


# ============================================================================================
# rederive
# ============================================================================================


def rederive(
    engine_input: EngineInput,
    ruleset: Ruleset,
    expected: RunResult,
    *,
    options: PipelineOptions | None = None,
    overrides: Mapping[str, StageFactory] | None = None,
) -> RederivationReport:
    """Re-run ``reconcile`` on a stored input and compare with the stored result.

    The options are not part of ``RunResult``; the caller must pass the options the stored run
    used (benchmark methods differ only in options). Engine defects raised while re-running
    (``DefectError``, ``ValidationDefect``) propagate: a stored run that can no longer be
    computed is a defect, not a difference.
    """
    actual_input_digest = input_digest(engine_input)
    actual = reconcile(engine_input, ruleset, options=options, overrides=overrides)
    diff = diff_results(expected, actual)

    notes: list[str] = []
    input_matches = actual_input_digest == expected.input_digest
    if not input_matches:
        notes.append("the supplied input is not the stored run's input (input digests differ)")
    ruleset_matches = ruleset.ruleset_id == expected.ruleset_id
    if not ruleset_matches:
        notes.append(
            f"rule set {ruleset.ruleset_id} differs from the stored run's {expected.ruleset_id}"
        )
    if actual.engine_version != expected.engine_version:
        notes.append(
            f"engine version {actual.engine_version} differs from the stored run's "
            f"{expected.engine_version}"
        )
    if actual.algorithm_version != expected.algorithm_version:
        notes.append(
            f"algorithm version {actual.algorithm_version} differs from the stored run's "
            f"{expected.algorithm_version}"
        )
    reproduced = input_matches and ruleset_matches and diff.equal
    if input_matches and ruleset_matches and not diff.equal:
        notes.append("same input, different output: see the diff for what changed")

    return RederivationReport(
        reproduced=reproduced,
        input_digest_expected=expected.input_digest,
        input_digest_actual=actual_input_digest,
        input_matches=input_matches,
        ruleset_matches=ruleset_matches,
        ruleset_id_expected=expected.ruleset_id,
        ruleset_id_actual=ruleset.ruleset_id,
        engine_version_expected=expected.engine_version,
        engine_version_actual=actual.engine_version,
        algorithm_version_expected=expected.algorithm_version,
        algorithm_version_actual=actual.algorithm_version,
        output_digest_expected=expected.output_digest,
        output_digest_actual=actual.output_digest,
        diff=diff,
        notes=tuple(notes),
    )


__all__ = [
    "ExceptionRef",
    "FieldChange",
    "ProposalChange",
    "ProposalRef",
    "RederivationReport",
    "RunDiff",
    "diff_results",
    "rederive",
]
