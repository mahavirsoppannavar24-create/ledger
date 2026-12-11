"""Job worker: lease, dispatch, heartbeat, complete or fail.

Correctness does not depend on the worker being the only one, or on it staying alive:

* ``lease`` takes the oldest runnable job with ``FOR UPDATE SKIP LOCKED`` and increments its
  fence. A worker that stalls past its lease loses the job to the next lease, and every write
  the stale worker attempts afterwards carries the old fence and is rejected (``FencingError``)
  -- the handler writes results and completes the job in one fenced transaction, so a lost
  lease means nothing was written.
* A heartbeat thread extends the lease while a long job runs. If the heartbeat discovers the
  lease is gone it stops; the handler's own fenced write is what guarantees safety, the
  heartbeat only avoids needless takeovers.
* Failures are classified (``ledger.app.failures``): retryable ones re-queue with exponential
  backoff until ``max_attempts``; final ones fail the job with a message (and an incident id
  in the log for defects).

Stopping is graceful: ``stop`` is checked between jobs, a running job finishes.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from types import TracebackType
from typing import Final

from ledger.app.common import WORKER_ACTOR, new_incident_id
from ledger.app.connections import execute_plaid_sync, execute_qbo_sync
from ledger.app.container import AppContainer
from ledger.app.documents import execute_extract_document, execute_interpret_remittance
from ledger.app.exports import execute_post_export
from ledger.app.failures import failure_message, is_defect, is_retryable
from ledger.app.runs import execute_run
from ledger.contracts.store import JobKind, Lease
from ledger.errors import FencingError

log = logging.getLogger("ledger.app.worker")

Handler = Callable[[AppContainer, Lease], None]

HANDLERS: Final[Mapping[JobKind, Handler]] = {
    JobKind.RUN_RECONCILIATION: execute_run,
    JobKind.SYNC_PLAID: execute_plaid_sync,
    JobKind.SYNC_QBO: execute_qbo_sync,
    JobKind.EXTRACT_DOCUMENT: execute_extract_document,
    JobKind.INTERPRET_REMITTANCE: execute_interpret_remittance,
    JobKind.POST_EXPORT: execute_post_export,
}

DEFAULT_LEASE_SECONDS: Final = 120
MAX_IDLE_BACKOFF_SECONDS: Final = 30.0


class _Heartbeat:
    """Extends the lease every third of its duration until the job finishes."""

    def __init__(self, container: AppContainer, lease: Lease, lease_seconds: int) -> None:
        self._container = container
        self._lease = lease
        self._lease_seconds = lease_seconds
        self._done = threading.Event()
        self.lost = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name=f"heartbeat-{lease.job.job_id}", daemon=True
        )

    def __enter__(self) -> _Heartbeat:
        self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._done.set()
        self._thread.join(timeout=self._lease_seconds)

    def _run(self) -> None:
        interval = max(self._lease_seconds / 3, 0.05)
        job = self._lease.job
        store = self._container.require_store()
        while not self._done.wait(interval):
            try:
                with store.unit_of_work(job.workspace_id, WORKER_ACTOR) as uow:
                    uow.jobs.heartbeat(job.job_id, self._lease.fence, self._lease_seconds)
            except FencingError:
                self.lost.set()
                log.warning("lease lost during job", extra={"job_id": job.job_id})
                return
            except Exception:
                # Transient (e.g. database restart): keep trying; if the lease expires the
                # fenced writes protect the outcome.
                log.warning("heartbeat failed", exc_info=True, extra={"job_id": job.job_id})


def _fail(container: AppContainer, lease: Lease, exc: BaseException) -> None:
    job = lease.job
    retryable = is_retryable(exc)
    incident = new_incident_id() if is_defect(exc) else None
    message = failure_message(exc, incident)
    if incident is not None:
        log.error(
            "job failed with a defect",
            exc_info=exc,
            extra={"incident_id": incident, "job_id": job.job_id, "kind": job.kind.value},
        )
    else:
        log.warning(
            "job failed",
            extra={
                "job_id": job.job_id,
                "kind": job.kind.value,
                "retryable": retryable,
                "attempt": job.attempts,
                "error": message,
            },
        )
    try:
        with container.require_store().unit_of_work(job.workspace_id, WORKER_ACTOR) as uow:
            uow.jobs.fail(job.job_id, lease.fence, message, retryable=retryable)
    except FencingError:
        log.warning("lease lost before the failure was recorded", extra={"job_id": job.job_id})
    except Exception:
        # The lease will expire and the job will be leased again.
        log.exception("could not record job failure", extra={"job_id": job.job_id})


def process_one(
    container: AppContainer,
    *,
    owner: str,
    kinds: tuple[JobKind, ...] = tuple(JobKind),
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> bool:
    """Lease and process at most one job. Returns whether a job was leased."""
    store = container.require_store()
    with store.system_unit_of_work() as uow:
        lease = uow.jobs.lease(owner, kinds, lease_seconds)
    if lease is None:
        return False
    job = lease.job
    handler = HANDLERS[job.kind]
    log.info(
        "job leased",
        extra={"job_id": job.job_id, "kind": job.kind.value, "attempt": job.attempts},
    )
    with _Heartbeat(container, lease, lease_seconds):
        try:
            handler(container, lease)
        except FencingError:
            log.warning("lease lost; results discarded", extra={"job_id": job.job_id})
        except Exception as exc:
            _fail(container, lease, exc)
        else:
            log.info("job finished", extra={"job_id": job.job_id, "kind": job.kind.value})
    return True


def run_worker(
    container: AppContainer,
    *,
    owner: str,
    stop: threading.Event,
    poll_seconds: float = 1.0,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> None:
    """Process jobs until ``stop`` is set. ``owner`` identifies this worker in lease rows."""
    if not owner.strip():
        raise ValueError("worker owner must be a non-empty identifier")
    container.require_store()
    log.info("worker started", extra={"owner": owner})
    idle = poll_seconds
    while not stop.is_set():
        try:
            leased = process_one(container, owner=owner, lease_seconds=lease_seconds)
        except Exception:
            log.exception("job lease failed", extra={"owner": owner})
            idle = min(max(idle, poll_seconds) * 2, MAX_IDLE_BACKOFF_SECONDS)
            stop.wait(idle)
            continue
        idle = poll_seconds
        if not leased:
            stop.wait(poll_seconds)
    log.info("worker stopped", extra={"owner": owner})
