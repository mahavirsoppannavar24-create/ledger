"""Closing out the business object of a job whose final attempt was lost.

A job handler finalises its own domain object when an attempt fails in-process on the last
try (``runs.mark_failed``, ``exports.mark_item(FAILED)``). A worker that dies on that attempt
(out of memory, killed, host lost) runs no handler code at all: its lease simply expires with no
attempts left. Failing only the job row would leave the run ``running`` with no ``run.failed``
event and the export item ``pending`` with its proposal stuck in ``exported``.

``PostgresJobRepository.lease`` therefore hands each such job to ``finalize_lost_job`` before it
marks the job failed, in one savepoint of the leasing transaction:

* RUN_RECONCILIATION: the run becomes ``failed`` and ``run.failed`` is appended. The job is
  still leased under its last fence at that point, so the ordinary fenced ``mark_failed`` path
  applies (a stalled worker that wakes up later presents the same fence but finds the job
  failed, and its writes are rejected).
* POST_EXPORT: a still-pending export item becomes ``failed``, which returns the proposal to
  ``approved`` and appends ``export.item_failed``. Whether QuickBooks recorded the write is
  unknown, and the error says so. A re-export carries the next idempotency key, and the
  posting path re-reads the linked records first, so a write that did land makes the re-export
  stale rather than duplicating it.
* The other kinds hold no domain object in an intermediate state (syncs and extractions write
  their results in one transaction or not at all), so failing the job is the whole outcome,
  exactly as for an in-process final failure.

Lock order (``_base``): the job row is locked first (by the caller), then the export item row
(another coordination row), then the workspace chain head. A live but stalled posting worker can
hold the export item row while it waits for the job row; the item is therefore locked NOWAIT,
and when it is busy this job is left for a later lease call instead of risking a deadlock.
"""

from __future__ import annotations

import uuid
from typing import Final

from ledger.contracts.store import ExportItemStatus, JobKind, JobRecord
from ledger.domain import Actor
from ledger.errors import NotFound
from ledger.store.repositories._base import StoreContext, try_uuid
from ledger.store.repositories.events import PostgresEventRepository
from ledger.store.repositories.exports import PostgresExportRepository
from ledger.store.repositories.jobs import PostgresJobRepository
from ledger.store.repositories.runs import PostgresRunRepository

EXPIRY_ACTOR: Final = Actor.system("lease-expiry")


def _workspace_context(ctx: StoreContext, workspace_id: str) -> StoreContext:
    """A workspace-scoped context on the caller's connection and transaction, so the domain
    change, its audit event and the job's failure commit together."""
    sub = StoreContext(
        ctx.conn,
        workspace_id=uuid.UUID(workspace_id),
        actor=EXPIRY_ACTOR,
        clock=ctx.clock,
        cipher=ctx.cipher,
    )
    sub.bind_events(PostgresEventRepository(sub))
    return sub


def _payload_uuid(job: JobRecord, key: str) -> str | None:
    value = job.payload.get(key)
    return str(value) if isinstance(value, str) and try_uuid(value) is not None else None


def finalize_lost_job(ctx: StoreContext, job: JobRecord, message: str) -> None:
    """Finalise the domain object ``job`` left behind. Returns normally when there is nothing
    to finalise; raises when finalisation could not be done now (the caller rolls back its
    savepoint and leaves the job for a later lease call)."""
    if job.kind is JobKind.RUN_RECONCILIATION:
        run_id = _payload_uuid(job, "run_id")
        if run_id is None:
            return
        sub = _workspace_context(ctx, job.workspace_id)
        runs = PostgresRunRepository(
            sub, PostgresJobRepository(sub, finalize_lost=finalize_lost_job)
        )
        try:
            runs.mark_failed(run_id, message, job.fence)
        except NotFound:
            return
    elif job.kind is JobKind.POST_EXPORT:
        export_id = _payload_uuid(job, "export_id")
        proposal_uuid = _payload_uuid(job, "proposal_uuid")
        if export_id is None or proposal_uuid is None:
            return
        sub = _workspace_context(ctx, job.workspace_id)
        # NOWAIT: see the lock-order note in the module docstring. LockNotAvailable propagates
        # and the caller retries on a later lease call.
        item = sub.row(
            """SELECT i.status FROM ledger.export_items i
                 JOIN ledger.exports e ON e.export_id = i.export_id
                WHERE i.export_id = %(e)s AND i.proposal_uuid = %(p)s AND e.workspace_id = %(ws)s
                  FOR UPDATE OF i NOWAIT""",
            {"e": uuid.UUID(export_id), "p": uuid.UUID(proposal_uuid), "ws": sub.ws},
        )
        if item is None or item["status"] != ExportItemStatus.PENDING.value:
            return
        PostgresExportRepository(sub).mark_item(
            export_id, proposal_uuid, ExportItemStatus.FAILED, error=message
        )
