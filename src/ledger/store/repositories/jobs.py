"""Leased work queue with fencing tokens; expired leases are recovered by ``job_expiry``.

* ``lease`` picks the oldest runnable job with ``FOR UPDATE SKIP LOCKED``, so concurrent workers
  never block on, or double-lease, the same row. Leasing increments ``attempts`` and ``fence``.
* A lease that expired is runnable again; the new holder's fence is higher, so the previous
  holder's result writes (``assert_fence`` under the job row lock) fail with ``FencingError``.
* Time comes from the store's ``Clock`` rather than the database's ``now()`` so lease expiry is
  deterministic under test and consistent with every other timestamp the store writes.

* A job whose lease expired with no attempts left (the worker died on its final attempt) is
  not leased again. ``lease`` fails it, after the injected ``finalize_lost`` hook has closed the
  domain object the job left mid-way (``job_expiry``), in one savepoint so that the job and its
  run or export item can never disagree.

Jobs are operational state, not business state: they are not written to the audit chain. The
business effects a job produces (runs, syncs, exports) are.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Final

import psycopg

from ledger.contracts.store import JobKind, JobRecord, JobStatus, Lease
from ledger.errors import ConflictError, FencingError, InputError, LedgerError, NotFound
from ledger.store.repositories._base import (
    Row,
    StoreContext,
    clip,
    jsonb,
    parse_uuid,
    utc,
    utc_opt,
)

MAX_BACKOFF_SECONDS: Final = 900
MIN_LEASE_SECONDS: Final = 1
MAX_LEASE_SECONDS: Final = 3600
# Lost final attempts closed per lease call; bounds the work a lease call does before leasing.
MAX_LOST_PER_LEASE: Final = 16

log = logging.getLogger("ledger.store.jobs")

# (context of the leasing transaction, the lost job, failure message) -> None; raises when the
# domain object could not be finalised now.
LostJobFinalizer = Callable[[StoreContext, JobRecord, str], None]


def backoff_seconds(attempts: int) -> int:
    """Delay before retry number ``attempts + 1``: 2**attempts seconds, capped at 15 minutes."""
    return MAX_BACKOFF_SECONDS if attempts >= 10 else min(2**attempts, MAX_BACKOFF_SECONDS)


def lost_attempt_message(job: JobRecord) -> str:
    """Failure text for a job whose final attempt's lease expired (recorded on the job and on
    the run or export item it leaves failed)."""
    base = (
        f"lease expired on the final attempt ({job.attempts} of {job.max_attempts}): the "
        "worker stopped without reporting a result"
    )
    if job.kind is JobKind.POST_EXPORT:
        return (
            f"{base}; whether QuickBooks recorded the write is unknown, so check QuickBooks "
            "before exporting this proposal again"
        )
    return base


def _job(row: Row) -> JobRecord:
    return JobRecord(
        job_id=str(row["job_id"]),
        workspace_id=str(row["workspace_id"]),
        kind=JobKind(row["kind"]),
        payload=row["payload"],
        status=JobStatus(row["status"]),
        attempts=int(row["attempts"]),
        max_attempts=int(row["max_attempts"]),
        run_after=utc(row["run_after"]),
        dedupe_key=row["dedupe_key"],
        lease_owner=row["lease_owner"],
        lease_expires_at=utc_opt(row["lease_expires_at"]),
        fence=int(row["fence"]),
        last_error=row["last_error"],
    )


def _lease_seconds(value: int) -> int:
    if not MIN_LEASE_SECONDS <= value <= MAX_LEASE_SECONDS:
        raise InputError(f"lease_seconds must be in {MIN_LEASE_SECONDS}..{MAX_LEASE_SECONDS}")
    return value


class PostgresJobRepository:
    def __init__(self, ctx: StoreContext, *, finalize_lost: LostJobFinalizer) -> None:
        self._ctx = ctx
        self._finalize_lost = finalize_lost

    def _scope(self) -> dict[str, Any]:
        """Parameter for the workspace filter every job query carries: NULL on the system unit
        of work (all workspaces), the workspace otherwise."""
        return {"ws": self._ctx.workspace}

    def enqueue(
        self,
        kind: JobKind,
        payload: Mapping[str, Any],
        *,
        dedupe_key: str | None = None,
        max_attempts: int = 5,
        run_after: datetime | None = None,
    ) -> JobRecord:
        ctx = self._ctx
        if max_attempts < 1:
            raise InputError("max_attempts must be >= 1")
        now = ctx.now()
        params = {
            "id": uuid.uuid4(),
            "ws": ctx.ws,
            "kind": kind.value,
            "payload": jsonb(payload),
            "max": max_attempts,
            "after": now if run_after is None else utc(run_after),
            "key": dedupe_key,
            "now": now,
        }
        # Two attempts: the conflicting job can finish between our insert and our read.
        for _ in range(2):
            row = ctx.row(
                """INSERT INTO ledger.jobs (job_id, workspace_id, kind, payload, status, attempts,
                       max_attempts, run_after, dedupe_key, fence, created_at, updated_at)
                   VALUES (%(id)s, %(ws)s, %(kind)s, %(payload)s, 'queued', 0, %(max)s,
                       %(after)s, %(key)s, 0, %(now)s, %(now)s)
                   ON CONFLICT (workspace_id, kind, dedupe_key)
                     WHERE dedupe_key IS NOT NULL AND status IN ('queued', 'leased')
                   DO NOTHING
                   RETURNING *""",
                params,
            )
            if row is not None:
                return _job(row)
            existing = ctx.row(
                """SELECT * FROM ledger.jobs
                    WHERE workspace_id = %(ws)s AND kind = %(kind)s AND dedupe_key = %(key)s
                      AND status IN ('queued', 'leased')""",
                params,
            )
            if existing is not None:
                return _job(existing)
        raise ConflictError(f"could not enqueue deduplicated job {kind.value}/{dedupe_key}")

    def get(self, job_id: str) -> JobRecord | None:
        params = self._scope()
        row = self._ctx.row(
            "SELECT * FROM ledger.jobs WHERE job_id = %(id)s "
            "AND (%(ws)s::uuid IS NULL OR workspace_id = %(ws)s::uuid)",
            {**params, "id": parse_uuid(job_id, "job")},
        )
        return None if row is None else _job(row)

    def lease(self, owner: str, kinds: Sequence[JobKind], lease_seconds: int) -> Lease | None:
        ctx = self._ctx
        if not owner:
            raise InputError("lease owner is empty")
        if not kinds:
            return None
        now = ctx.now()
        expires = now + timedelta(seconds=_lease_seconds(lease_seconds))
        scope = self._scope()
        params = {**scope, "kinds": [k.value for k in kinds], "now": now}
        self._close_lost_final_attempts(params)
        row = ctx.row(
            """UPDATE ledger.jobs
                  SET status = 'leased', lease_owner = %(owner)s, lease_expires_at = %(expires)s,
                      attempts = attempts + 1, fence = fence + 1, updated_at = %(now)s
                WHERE job_id = (
                  SELECT job_id FROM ledger.jobs
                   WHERE kind = ANY(%(kinds)s)
                     AND ((status = 'queued' AND run_after <= %(now)s)
                          OR (status = 'leased' AND lease_expires_at < %(now)s
                              AND attempts < max_attempts))
                     AND (%(ws)s::uuid IS NULL OR workspace_id = %(ws)s::uuid)
                   ORDER BY run_after, created_at, job_id
                   LIMIT 1
                   FOR UPDATE SKIP LOCKED)
                RETURNING *""",
            {**params, "owner": owner, "expires": expires},
        )
        if row is None:
            return None
        job = _job(row)
        return Lease(job=job, fence=job.fence, expires_at=expires)

    def _close_lost_final_attempts(self, params: Mapping[str, Any]) -> None:
        """Fail jobs whose final attempt's lease expired, finalising what each left behind.

        Rows are taken in (workspace, job) order so that two leasing transactions that both
        finalise jobs of several workspaces take the workspace chain heads in the same order.
        A finalisation that fails (a lock that is busy, a transient database error) rolls back
        its savepoint only: the job stays leased and expired and is retried by the next lease
        call, rather than being failed with its run or export item left open.
        """
        ctx = self._ctx
        rows = ctx.rows(
            """SELECT * FROM ledger.jobs
                WHERE status = 'leased' AND lease_expires_at < %(now)s
                  AND attempts >= max_attempts AND kind = ANY(%(kinds)s)
                  AND (%(ws)s::uuid IS NULL OR workspace_id = %(ws)s::uuid)
                ORDER BY workspace_id, job_id
                LIMIT %(limit)s
                  FOR UPDATE SKIP LOCKED""",
            {**params, "limit": MAX_LOST_PER_LEASE},
        )
        for row in rows:
            job = _job(row)
            message = lost_attempt_message(job)
            try:
                with ctx.conn.transaction():
                    self._finalize_lost(ctx, job, message)
                    ctx.execute(
                        """UPDATE ledger.jobs
                              SET status = 'failed', lease_owner = NULL, lease_expires_at = NULL,
                                  last_error = %(err)s, updated_at = %(now)s
                            WHERE job_id = %(id)s""",
                        {"err": clip(message), "now": params["now"], "id": row["job_id"]},
                    )
            except (LedgerError, psycopg.Error) as exc:
                log.warning(
                    "could not finalise a job whose final attempt was lost; will retry",
                    exc_info=exc,
                    extra={"job_id": job.job_id, "kind": job.kind.value},
                )

    def _locked(self, job_id: str) -> Row:
        params = self._scope()
        row = self._ctx.row(
            "SELECT * FROM ledger.jobs WHERE job_id = %(id)s "
            "AND (%(ws)s::uuid IS NULL OR workspace_id = %(ws)s::uuid) FOR UPDATE",
            {**params, "id": parse_uuid(job_id, "job")},
        )
        if row is None:
            raise NotFound(f"job {job_id!r} not found")
        return row

    def _fenced(self, job_id: str, fence: int) -> Row:
        row = self._locked(job_id)
        if row["status"] != "leased" or int(row["fence"]) != fence:
            raise FencingError(
                f"job {job_id} lease lost: presented fence {fence}, current fence "
                f"{row['fence']} ({row['status']})",
                details={"job_id": job_id, "fence": fence, "current_fence": int(row["fence"])},
            )
        return row

    def heartbeat(self, job_id: str, fence: int, lease_seconds: int) -> datetime:
        ctx = self._ctx
        self._fenced(job_id, fence)
        expires = ctx.now() + timedelta(seconds=_lease_seconds(lease_seconds))
        ctx.execute(
            "UPDATE ledger.jobs SET lease_expires_at = %(exp)s, updated_at = %(now)s "
            "WHERE job_id = %(id)s",
            {"exp": expires, "now": ctx.now(), "id": parse_uuid(job_id, "job")},
        )
        return expires

    def assert_fence(self, job_id: str, fence: int) -> None:
        self._fenced(job_id, fence)

    def assert_run_fence(self, run_id: uuid.UUID, fence: int) -> None:
        """Fence check for the reconciliation job of a run (payload ``run_id``). Locks every
        job of the run so a concurrent re-lease cannot slip in between check and write."""
        ctx = self._ctx
        rows = ctx.rows(
            """SELECT job_id, status, fence FROM ledger.jobs
                WHERE workspace_id = %(ws)s AND kind = %(kind)s
                  AND payload->>'run_id' = %(run)s
                ORDER BY job_id
                  FOR UPDATE""",
            {"ws": ctx.ws, "kind": JobKind.RUN_RECONCILIATION.value, "run": str(run_id)},
        )
        if not any(r["status"] == "leased" and int(r["fence"]) == fence for r in rows):
            current = sorted(int(r["fence"]) for r in rows if r["status"] == "leased")
            raise FencingError(
                f"run {run_id}: no leased reconciliation job holds fence {fence} "
                f"(leased fences: {current or 'none'})",
                details={"run_id": str(run_id), "fence": fence},
            )

    def complete(self, job_id: str, fence: int) -> None:
        ctx = self._ctx
        self._fenced(job_id, fence)
        ctx.execute(
            """UPDATE ledger.jobs
                  SET status = 'succeeded', lease_owner = NULL, lease_expires_at = NULL,
                      updated_at = %(now)s
                WHERE job_id = %(id)s""",
            {"now": ctx.now(), "id": parse_uuid(job_id, "job")},
        )

    def fail(self, job_id: str, fence: int, error: str, *, retryable: bool) -> JobRecord:
        ctx = self._ctx
        row = self._fenced(job_id, fence)
        attempts = int(row["attempts"])
        now = ctx.now()
        if retryable and attempts < int(row["max_attempts"]):
            updated = ctx.row(
                """UPDATE ledger.jobs
                      SET status = 'queued', lease_owner = NULL, lease_expires_at = NULL,
                          run_after = %(after)s, last_error = %(err)s, updated_at = %(now)s
                    WHERE job_id = %(id)s RETURNING *""",
                {
                    "after": now + timedelta(seconds=backoff_seconds(attempts)),
                    "err": clip(error),
                    "now": now,
                    "id": row["job_id"],
                },
            )
        else:
            updated = ctx.row(
                """UPDATE ledger.jobs
                      SET status = 'failed', lease_owner = NULL, lease_expires_at = NULL,
                          last_error = %(err)s, updated_at = %(now)s
                    WHERE job_id = %(id)s RETURNING *""",
                {"err": clip(error), "now": now, "id": row["job_id"]},
            )
        if updated is None:
            raise NotFound(f"job {job_id!r} not found")
        return _job(updated)
