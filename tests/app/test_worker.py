"""Worker: dispatch, fencing, failure classification, retries; run execution and re-derivation."""

from __future__ import annotations

import threading

import httpx
import psycopg
import pytest
from psycopg import errors as pgerrors
from psycopg_pool import PoolTimeout

from app.support import APPROVER_A, PREPARER, VIEWER, make_world
from ledger.app import runs, worker
from ledger.app.failures import failure_message, is_defect, is_retryable
from ledger.contracts.store import JobKind, JobStatus, RunStatus
from ledger.errors import (
    ConfigurationError,
    ConflictError,
    DefectError,
    FencingError,
    InputError,
    IntegrationUnavailable,
    LedgerError,
    PermissionDenied,
    ProviderError,
    ReauthorizationRequired,
    TransientStoreError,
)
from ledger.store.repositories import translate_error
from testkit.builders import txn
from testkit.fake_stages import fake_factories


def _world():  # type: ignore[no-untyped-def]
    w = make_world(engine_overrides=fake_factories())
    w.seed_sources()
    return w


def _job(w, kind=JobKind.RUN_RECONCILIATION):  # type: ignore[no-untyped-def]
    jobs = w.store.jobs(kind)
    assert len(jobs) == 1
    return jobs[0]


def test_requested_run_is_executed_by_the_worker_and_rederives() -> None:
    w = _world()
    run = runs.request_run(w.c, PREPARER, w.workspace_id)
    assert run.status is RunStatus.QUEUED
    assert worker.process_one(w.c, owner="w1") is True
    done = runs.get_run(w.c, VIEWER, w.workspace_id, run.run_id)
    assert done.status is RunStatus.SUCCEEDED
    assert done.output_digest and done.input_digest
    assert _job(w).status is JobStatus.SUCCEEDED
    assert worker.process_one(w.c, owner="w1") is False

    outcome = runs.rederive(w.c, APPROVER_A, w.workspace_id, run.run_id)
    assert outcome.report.reproduced
    assert outcome.report.output_digest_actual == done.output_digest


def test_rederive_requires_a_succeeded_run_and_the_right_role() -> None:
    w = _world()
    run = runs.request_run(w.c, PREPARER, w.workspace_id)
    with pytest.raises(ConflictError):
        runs.rederive(w.c, APPROVER_A, w.workspace_id, run.run_id)
    with pytest.raises(PermissionDenied):
        runs.rederive(w.c, VIEWER, w.workspace_id, run.run_id)


def test_viewer_cannot_request_runs() -> None:
    w = _world()
    with pytest.raises(PermissionDenied):
        runs.request_run(w.c, VIEWER, w.workspace_id)
    assert w.store.jobs() == []


def test_worker_with_a_taken_over_lease_writes_nothing() -> None:
    w = _world()
    run = runs.request_run(w.c, PREPARER, w.workspace_id)
    with w.store.system_unit_of_work() as uow:
        stale = uow.jobs.lease("w1", [JobKind.RUN_RECONCILIATION], 60)
    assert stale is not None
    w.clock.advance(seconds=61)  # the lease expires; another worker takes the job over
    with w.store.system_unit_of_work() as uow:
        current = uow.jobs.lease("w2", [JobKind.RUN_RECONCILIATION], 60)
    assert current is not None and current.fence == stale.fence + 1

    with pytest.raises(FencingError):
        runs.execute_run(w.c, stale)
    ws = w.store.ws(w.workspace_id)
    assert ws.runs[run.run_id].status is RunStatus.QUEUED
    assert not ws.proposals

    runs.execute_run(w.c, current)
    assert ws.runs[run.run_id].status is RunStatus.SUCCEEDED


def test_fencing_error_in_a_handler_leaves_the_job_to_its_new_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world()
    runs.request_run(w.c, PREPARER, w.workspace_id)

    def lost(c, lease):  # type: ignore[no-untyped-def]
        raise FencingError("taken over")

    monkeypatch.setitem(worker.HANDLERS, JobKind.RUN_RECONCILIATION, lost)  # type: ignore[arg-type]
    assert worker.process_one(w.c, owner="w1")
    job = _job(w)
    assert job.status is JobStatus.LEASED
    assert job.last_error is None


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (ProviderError("plaid", "rate limited", status=429, retryable=True), JobStatus.QUEUED),
        (httpx.ConnectError("refused"), JobStatus.QUEUED),
        (TimeoutError("slow"), JobStatus.QUEUED),
        (ProviderError("qbo", "bad request", status=400), JobStatus.FAILED),
        (InputError("bad payload"), JobStatus.FAILED),
        (ReauthorizationRequired("qbo", "refresh token expired"), JobStatus.FAILED),
        (IntegrationUnavailable("plaid", "not configured"), JobStatus.FAILED),
        (DefectError("bug"), JobStatus.FAILED),
    ],
)
def test_handler_failures_are_classified(
    monkeypatch: pytest.MonkeyPatch, error: Exception, status: JobStatus
) -> None:
    w = _world()
    runs.request_run(w.c, PREPARER, w.workspace_id)

    def failing(c, lease):  # type: ignore[no-untyped-def]
        raise error

    monkeypatch.setitem(worker.HANDLERS, JobKind.RUN_RECONCILIATION, failing)  # type: ignore[arg-type]
    worker.process_one(w.c, owner="w1")
    job = _job(w)
    assert job.status is status
    assert job.attempts == 1
    assert job.last_error
    if status is JobStatus.QUEUED:
        assert job.run_after > w.clock.now()


def test_run_defect_fails_run_and_job_with_incident_id(monkeypatch: pytest.MonkeyPatch) -> None:
    w = _world()
    run = runs.request_run(w.c, PREPARER, w.workspace_id)

    def broken(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise DefectError("invariant violated")

    monkeypatch.setattr(runs, "reconcile", broken)
    worker.process_one(w.c, owner="w1")
    failed = w.store.ws(w.workspace_id).runs[run.run_id]
    assert failed.status is RunStatus.FAILED
    assert failed.error is not None and "incident" in failed.error
    assert _job(w).status is JobStatus.FAILED


def test_transient_run_failure_is_retried_then_final(monkeypatch: pytest.MonkeyPatch) -> None:
    w = _world()
    run = runs.request_run(w.c, PREPARER, w.workspace_id)

    def flaky(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise TimeoutError("database timed out")

    monkeypatch.setattr(runs, "reconcile", flaky)
    for attempt in range(1, 4):
        assert worker.process_one(w.c, owner="w1")
        job = _job(w)
        assert job.attempts == attempt
        w.clock.advance(seconds=3600)
    assert _job(w).status is JobStatus.FAILED
    assert w.store.ws(w.workspace_id).runs[run.run_id].status is RunStatus.FAILED


def _from_driver(exc: psycopg.Error) -> LedgerError:
    """What the PostgreSQL store raises for a driver error: the translation, ``from`` it."""
    try:
        raise translate_error(exc) from exc
    except LedgerError as translated:
        return translated


def _pool_exhausted() -> LedgerError:
    # ledger.store.postgres: PoolTimeout -> transient IntegrationUnavailable("database").
    try:
        raise IntegrationUnavailable(
            "database", "no connection available within 30s", transient=True
        ) from (PoolTimeout("couldn't get a connection after 30.00 sec"))
    except LedgerError as translated:
        return translated


@pytest.mark.parametrize(
    "error",
    [
        _from_driver(psycopg.OperationalError("server closed the connection unexpectedly")),
        _from_driver(pgerrors.AdminShutdown("terminating connection due to administrator")),
        _from_driver(pgerrors.DeadlockDetected("deadlock detected")),
        _from_driver(pgerrors.SerializationFailure("could not serialize access")),
        # statement_timeout while waiting for the workspace chain head
        _from_driver(pgerrors.QueryCanceled("canceling statement due to statement timeout")),
        _from_driver(pgerrors.LockNotAvailable("could not obtain lock on row")),
        _from_driver(pgerrors.TooManyConnections("too many clients already")),
        _pool_exhausted(),
    ],
    ids=lambda e: f"{type(e).__name__}<-{type(e.__cause__).__name__}",
)
def test_transient_database_failures_from_the_store_are_retried(error: LedgerError) -> None:
    # Typed by the store, so the type alone decides; the cause chain is not needed.
    assert isinstance(error, TransientStoreError) or (
        isinstance(error, IntegrationUnavailable) and error.transient
    )
    assert is_retryable(error)
    assert not is_defect(error)


def test_typed_transient_failures_need_no_driver_cause() -> None:
    # What a store without psycopg underneath (or a wrapper that drops the chain) raises.
    assert is_retryable(TransientStoreError("deadlock detected"))
    assert is_retryable(IntegrationUnavailable("database", "connection lost", transient=True))
    assert not is_retryable(IntegrationUnavailable("database", "not configured"))


def test_contention_is_typed_apart_from_constraint_conflicts() -> None:
    contention = _from_driver(pgerrors.SerializationFailure("could not serialize access"))
    constraint = _from_driver(pgerrors.UniqueViolation("duplicate key value"))
    assert isinstance(contention, TransientStoreError)
    assert isinstance(constraint, ConflictError)
    assert not isinstance(constraint, TransientStoreError)


@pytest.mark.parametrize(
    "error",
    [
        _from_driver(pgerrors.UniqueViolation("duplicate key value")),
        _from_driver(pgerrors.CheckViolation("violates check constraint")),
        _from_driver(pgerrors.InsufficientPrivilege("permission denied for table events")),
        _from_driver(pgerrors.ProgramLimitExceeded("index row size exceeds maximum")),
        _from_driver(pgerrors.InvalidTextRepresentation("invalid input syntax")),
        IntegrationUnavailable("database", "LEDGER_DATABASE_URL: not configured"),
        # A rejected password is an OperationalError too, but no retry will fix it.
        _from_driver(pgerrors.InvalidPassword("password authentication failed")),
    ],
    ids=lambda e: f"{type(e).__name__}<-{type(e.__cause__).__name__}",
)
def test_deterministic_database_failures_are_final(error: LedgerError) -> None:
    assert not is_retryable(error)


def test_run_that_hits_a_lock_timeout_while_persisting_is_retried_and_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world()
    run = runs.request_run(w.c, PREPARER, w.workspace_id)
    from app.fakes import FakeRunRepository

    real_persist = FakeRunRepository.persist_result
    calls = 0

    def persist(self, run_id, result, fence):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _from_driver(pgerrors.QueryCanceled("canceling statement due to timeout"))
        return real_persist(self, run_id, result, fence)

    monkeypatch.setattr(FakeRunRepository, "persist_result", persist)
    assert worker.process_one(w.c, owner="w1")
    job = _job(w)
    assert job.status is JobStatus.QUEUED
    assert w.store.ws(w.workspace_id).runs[run.run_id].status is RunStatus.RUNNING
    w.clock.advance(seconds=10)
    assert worker.process_one(w.c, owner="w1")
    assert _job(w).status is JobStatus.SUCCEEDED
    assert w.store.ws(w.workspace_id).runs[run.run_id].status is RunStatus.SUCCEEDED


def test_rerun_after_a_lost_lease_reconciles_the_stored_snapshot_despite_new_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first attempt stores its snapshot and dies in the engine; sources change before the
    lease expires; the retry reconciles the recorded input instead of failing on a conflict."""
    w = _world()
    run = runs.request_run(w.c, PREPARER, w.workspace_id)
    real_reconcile = runs.reconcile

    def crash(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise SystemExit("worker process killed")

    monkeypatch.setattr(runs, "reconcile", crash)
    with w.store.system_unit_of_work() as uow:
        first = uow.jobs.lease("w1", [JobKind.RUN_RECONCILIATION], 60)
    assert first is not None
    with pytest.raises(SystemExit):
        runs.execute_run(w.c, first)
    ws = w.store.ws(w.workspace_id)
    recorded = ws.snapshots[run.run_id]

    # A sync lands meanwhile: the current state differs from the recorded snapshot.
    late = txn("75.00", "ACH DEPOSIT LATE ARRIVAL", account_id="acct_test")
    ws.txns[late.txn_id] = late

    monkeypatch.setattr(runs, "reconcile", real_reconcile)
    w.clock.advance(seconds=61)
    assert worker.process_one(w.c, owner="w2")
    done = ws.runs[run.run_id]
    assert done.status is RunStatus.SUCCEEDED, done.error
    assert _job(w).status is JobStatus.SUCCEEDED
    assert ws.snapshots[run.run_id] is recorded
    assert late.txn_id not in {t.txn_id for t in recorded.transactions}


def test_failure_classification_rules() -> None:
    assert is_retryable(ProviderError("x", "y", retryable=True))
    assert not is_retryable(ProviderError("x", "y"))
    assert not is_retryable(ConfigurationError("LEDGER_X", "missing"))
    assert not is_retryable(FencingError("stale"))
    assert is_retryable(OSError("reset"))
    assert is_defect(DefectError("bug"))
    assert is_defect(KeyError("k"))
    assert not is_defect(InputError("bad"))
    assert len(failure_message(InputError("x" * 5000), None)) <= 2000
    assert "abc123" in failure_message(KeyError("secret detail"), "abc123")


def test_run_worker_processes_until_stopped() -> None:
    w = _world()
    run = runs.request_run(w.c, PREPARER, w.workspace_id)
    stop = threading.Event()
    thread = threading.Thread(
        target=worker.run_worker,
        args=(w.c,),
        kwargs={"owner": "w1", "stop": stop, "poll_seconds": 0.01},
    )
    thread.start()
    try:
        for _ in range(500):
            if w.store.ws(w.workspace_id).runs[run.run_id].status is RunStatus.SUCCEEDED:
                break
            stop.wait(0.01)
    finally:
        stop.set()
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert w.store.ws(w.workspace_id).runs[run.run_id].status is RunStatus.SUCCEEDED


def test_run_worker_rejects_blank_owner_and_missing_store() -> None:
    w = _world()
    with pytest.raises(ValueError):
        worker.run_worker(w.c, owner=" ", stop=threading.Event())
    from app.support import UNAVAILABLE, container

    with pytest.raises(IntegrationUnavailable):
        worker.run_worker(container(UNAVAILABLE, w.clock), owner="w", stop=threading.Event())
