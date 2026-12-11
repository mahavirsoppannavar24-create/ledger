"""Reconciliation runs: request, execute (worker), inspect, re-derive.

Execution protocol: the request transaction creates the run and enqueues its
job atomically. The worker, holding a lease with fence ``f``:

1. marks the run running, loads the engine input from current source state and stores the
   canonical snapshot (one transaction, so the snapshot is exactly what the engine will see).
   A retried attempt (crash, lost lease, transient failure) reuses the snapshot an earlier
   attempt stored instead of reloading, so every attempt reconciles the same input;
2. reconciles outside any transaction (CPU-bound; no locks held);
3. persists the result with fence ``f`` and completes the job in one transaction. A worker
   whose lease was taken over gets ``FencingError`` there and writes nothing.

A failure that another attempt cannot fix (defect, invalid input, broken configuration) marks
the run failed; a defect is logged with an incident id that also appears in the run's error.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from ledger.app.authz import Permission, require
from ledger.app.common import WORKER_ACTOR, load_ruleset, new_incident_id
from ledger.app.container import AppContainer
from ledger.app.failures import failure_message, is_defect, is_retryable
from ledger.codec import decode
from ledger.contracts.engine import MatchMode, PipelineOptions
from ledger.contracts.store import (
    ExceptionRecord,
    JobKind,
    Lease,
    ProposalFilter,
    ProposalRecord,
    ProposalState,
    RunRecord,
    RunScope,
    RunStatus,
    UnitOfWork,
)
from ledger.domain import Actor, EngineInput, RunResult, RunStats
from ledger.engine import diff, reconcile
from ledger.errors import (
    ConflictError,
    DefectError,
    FencingError,
    InputError,
    NotFound,
)

log = logging.getLogger("ledger.app.runs")

PAGE = 500


def run_dedupe_key(run_id: str) -> str:
    return f"run:{run_id}"


def request_run(
    c: AppContainer,
    actor: Actor,
    workspace_id: str,
    *,
    account_ids: Sequence[str] = (),
    as_of: date | None = None,
    booked_from: date | None = None,
    booked_to: date | None = None,
    mode: MatchMode = MatchMode.FULL,
) -> RunRecord:
    """Create a queued run against the active rule set and enqueue its job atomically."""
    require(actor, Permission.REQUEST_RUN)
    if booked_from and booked_to and booked_from > booked_to:
        raise InputError("booked_from must not be after booked_to")
    scope = RunScope(
        account_ids=tuple(sorted(set(account_ids))),
        as_of=as_of or c.clock.now().date(),
        booked_from=booked_from,
        booked_to=booked_to,
    )
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        active = uow.rulesets.active()
        if active is None:
            raise ConflictError(
                "this workspace has no active rule set; register and activate one first",
                details={"reason": "no_active_ruleset"},
            )
        if scope.account_ids:
            known = {a.account_id for a in uow.sources.list_bank_accounts()}
            unknown = sorted(set(scope.account_ids) - known)
            if unknown:
                raise NotFound(f"unknown bank account(s) {unknown}", details={"unknown": unknown})
        run = uow.runs.create(active.ruleset_id, scope, mode.value)
        uow.jobs.enqueue(
            JobKind.RUN_RECONCILIATION,
            {"run_id": run.run_id},
            dedupe_key=run_dedupe_key(run.run_id),
            max_attempts=3,
        )
    return run


def get_run(c: AppContainer, actor: Actor, workspace_id: str, run_id: str) -> RunRecord:
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        run = uow.runs.get(run_id)
    if run is None:
        raise NotFound(f"run {run_id} not found")
    return run


def list_runs(
    c: AppContainer, actor: Actor, workspace_id: str, *, limit: int = 50, offset: int = 0
) -> Sequence[RunRecord]:
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        return list(uow.runs.list(limit=limit, offset=offset))


@dataclass(frozen=True, slots=True)
class RunResultView:
    run: RunRecord
    proposals: tuple[ProposalRecord, ...]
    exceptions: tuple[ExceptionRecord, ...]


_ALL_PROPOSAL_STATES = tuple(ProposalState)


def _all_proposals(uow: UnitOfWork, run_id: str) -> list[ProposalRecord]:
    out: list[ProposalRecord] = []
    offset = 0
    while True:
        page = uow.reviews.list_proposals(
            ProposalFilter(run_id=run_id, states=_ALL_PROPOSAL_STATES, limit=PAGE, offset=offset)
        )
        out.extend(page)
        if len(page) < PAGE:
            return out
        offset += PAGE


def _all_exceptions(uow: UnitOfWork, run_id: str) -> list[ExceptionRecord]:
    out: list[ExceptionRecord] = []
    offset = 0
    while True:
        page = uow.reviews.list_exceptions(run_id=run_id, state=None, limit=PAGE, offset=offset)
        out.extend(page)
        if len(page) < PAGE:
            return out
        offset += PAGE


def run_result(
    c: AppContainer,
    actor: Actor,
    workspace_id: str,
    run_id: str,
    *,
    limit: int = 100,
    offset: int = 0,
) -> RunResultView:
    """Proposals (every state) and exceptions (every state) produced by one run, paged."""
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        run = uow.runs.get(run_id)
        if run is None:
            raise NotFound(f"run {run_id} not found")
        proposals = uow.reviews.list_proposals(
            ProposalFilter(run_id=run_id, states=_ALL_PROPOSAL_STATES, limit=limit, offset=offset)
        )
        exceptions = uow.reviews.list_exceptions(
            run_id=run_id, state=None, limit=limit, offset=offset
        )
    return RunResultView(run=run, proposals=tuple(proposals), exceptions=tuple(exceptions))


# ============================================================================================
# Worker side
# ============================================================================================


def _run_input(uow: UnitOfWork, run: RunRecord) -> EngineInput:
    """The run's input: the snapshot an earlier attempt already stored, else current state.

    The snapshot commits before the engine starts, so an attempt that dies afterwards (worker
    crash, lost lease, a transient failure while persisting) leaves it behind. The retry must
    reconcile exactly that input: reloading would see whatever synced, imported or was approved
    in between, and the store refuses a second, different snapshot for the same run. Reusing it
    also keeps the run reproducible from what it recorded.
    """
    try:
        return uow.runs.input_snapshot(run.run_id)
    except NotFound:
        pass
    engine_input = uow.runs.load_engine_input(run.scope)
    uow.runs.store_input_snapshot(run.run_id, engine_input)
    return engine_input


def execute_run(c: AppContainer, lease: Lease) -> None:
    """Job handler for RUN_RECONCILIATION. Completes the job itself on success and on final
    failure; re-raises transient failures for the worker to re-queue."""
    job = lease.job
    run_id = str(job.payload["run_id"])
    store = c.require_store()
    try:
        with store.unit_of_work(job.workspace_id, WORKER_ACTOR) as uow:
            run = uow.runs.mark_running(run_id, lease.fence)
            engine_input = _run_input(uow, run)
            ruleset = load_ruleset(uow, run.ruleset_id)
        result = reconcile(
            engine_input,
            ruleset,
            options=PipelineOptions(mode=MatchMode(run.mode)),
            overrides=c.engine_overrides,
        )
        with store.unit_of_work(job.workspace_id, WORKER_ACTOR) as uow:
            uow.runs.persist_result(run_id, result, lease.fence)
            uow.jobs.complete(job.job_id, lease.fence)
    except FencingError:
        raise
    except Exception as exc:
        final = not is_retryable(exc) or job.attempts >= job.max_attempts
        if not final:
            raise
        incident = new_incident_id() if is_defect(exc) else None
        message = failure_message(exc, incident)
        if incident is not None:
            log.error(
                "run failed with a defect",
                exc_info=exc,
                extra={"incident_id": incident, "run_id": run_id, "job_id": job.job_id},
            )
        else:
            log.warning(
                "run failed", extra={"run_id": run_id, "job_id": job.job_id, "error": message}
            )
        with store.unit_of_work(job.workspace_id, WORKER_ACTOR) as uow:
            uow.runs.mark_failed(run_id, message, lease.fence)
            uow.jobs.fail(job.job_id, lease.fence, message, retryable=False)


# ============================================================================================
# Re-derivation
# ============================================================================================


@dataclass(frozen=True, slots=True)
class RederiveOutcome:
    """A stored run re-computed from its input snapshot and rule set and compared with what was
    stored (``ledger.engine.diff``). ``report.reproduced`` is the reproducibility claim."""

    run_id: str
    mode: str
    report: diff.RederivationReport


def _stored_result(uow: UnitOfWork, run: RunRecord) -> RunResult:
    """The stored run as a ``RunResult``: every proposal and exception it produced, whatever
    their review state since (states are not part of the engine output)."""
    if (
        run.engine_version is None
        or run.algorithm_version is None
        or run.input_digest is None
        or run.output_digest is None
        or run.stats is None
    ):
        raise DefectError(f"succeeded run {run.run_id} has no stored result header")
    proposals = sorted(
        (r.proposal for r in _all_proposals(uow, run.run_id)), key=lambda p: p.proposal_id
    )
    exceptions = sorted(
        (r.case for r in _all_exceptions(uow, run.run_id)), key=lambda e: e.exception_id
    )
    return RunResult(
        engine_version=run.engine_version,
        algorithm_version=run.algorithm_version,
        ruleset_id=run.ruleset_id,
        input_digest=run.input_digest,
        output_digest=run.output_digest,
        proposals=tuple(proposals),
        exceptions=tuple(exceptions),
        stats=decode(RunStats, run.stats),
    )


def rederive(c: AppContainer, actor: Actor, workspace_id: str, run_id: str) -> RederiveOutcome:
    require(actor, Permission.REDERIVE)
    store = c.require_store()
    with store.unit_of_work(workspace_id, actor) as uow:
        run = uow.runs.get(run_id)
        if run is None:
            raise NotFound(f"run {run_id} not found")
        if run.status is not RunStatus.SUCCEEDED:
            raise ConflictError(
                f"run {run_id} is {run.status.value}; only succeeded runs re-derive"
            )
        engine_input = uow.runs.input_snapshot(run_id)
        ruleset = load_ruleset(uow, run.ruleset_id)
        expected = _stored_result(uow, run)
    report = diff.rederive(
        engine_input,
        ruleset,
        expected,
        options=PipelineOptions(mode=MatchMode(run.mode)),
        overrides=c.engine_overrides,
    )
    return RederiveOutcome(run_id=run_id, mode=run.mode, report=report)
