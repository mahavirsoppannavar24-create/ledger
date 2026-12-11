"""Leased job queue: dedupe, SKIP LOCKED exclusivity, expiry, fencing, backoff."""

from __future__ import annotations

from datetime import timedelta

import pytest

from ledger.contracts.store import JobKind, JobStatus
from ledger.errors import DefectError, FencingError, InputError
from ledger.store import PostgresStore
from ledger.store.repositories import backoff_seconds
from store.kit import ADMIN, run_threads
from testkit.clock import FixedClock

pytestmark = pytest.mark.postgres

SYNC = JobKind.SYNC_PLAID


def test_backoff_schedule() -> None:
    assert [backoff_seconds(a) for a in (0, 1, 2, 5, 9, 10, 40)] == [1, 2, 4, 32, 512, 900, 900]


def test_enqueue_dedupes_live_jobs(store: PostgresStore, workspace: str, clock: FixedClock) -> None:
    with store.unit_of_work(workspace, ADMIN) as uow:
        a = uow.jobs.enqueue(SYNC, {"connection_id": "c1"}, dedupe_key="c1")
        b = uow.jobs.enqueue(SYNC, {"connection_id": "c1", "x": 2}, dedupe_key="c1")
        assert a.job_id == b.job_id and b.payload == {"connection_id": "c1"}
    clock.advance(seconds=1)
    with store.unit_of_work(workspace, ADMIN) as uow:
        other_kind = uow.jobs.enqueue(JobKind.SYNC_QBO, {}, dedupe_key="c1")
        assert other_kind.job_id != a.job_id
        free = uow.jobs.enqueue(SYNC, {}), uow.jobs.enqueue(SYNC, {})
        assert free[0].job_id != free[1].job_id
    with store.system_unit_of_work() as uow:
        lease = uow.jobs.lease("w", [SYNC], 30)
        assert lease is not None and lease.job.job_id == a.job_id
        uow.jobs.complete(a.job_id, lease.fence)
    with store.unit_of_work(workspace, ADMIN) as uow:  # finished jobs no longer dedupe
        assert uow.jobs.enqueue(SYNC, {}, dedupe_key="c1").job_id != a.job_id


def test_enqueue_needs_a_workspace(store: PostgresStore) -> None:
    with pytest.raises(DefectError), store.system_unit_of_work() as uow:
        uow.jobs.enqueue(SYNC, {})


def test_lease_order_kinds_and_run_after(
    store: PostgresStore, workspace: str, clock: FixedClock
) -> None:
    with store.unit_of_work(workspace, ADMIN) as uow:
        later = uow.jobs.enqueue(SYNC, {"n": "later"}, run_after=clock.now() + timedelta(hours=1))
        first = uow.jobs.enqueue(SYNC, {"n": "first"})
        uow.jobs.enqueue(JobKind.EXTRACT_DOCUMENT, {"n": "other"})
    with store.system_unit_of_work() as uow:
        lease = uow.jobs.lease("w1", [SYNC], 30)
        assert lease is not None and lease.job.job_id == first.job_id
        assert lease.job.attempts == 1 and lease.fence == 1
        assert lease.job.lease_owner == "w1"
        assert lease.expires_at == clock.now() + timedelta(seconds=30)
        assert uow.jobs.lease("w1", [SYNC], 30) is None  # 'later' is not due yet
        assert uow.jobs.lease("w1", [], 30) is None
        with pytest.raises(InputError):
            uow.jobs.lease("w1", [SYNC], 0)
    with store.system_unit_of_work() as uow:
        uow.jobs.complete(first.job_id, lease.fence)
    clock.advance(hours=2)
    with store.system_unit_of_work() as uow:
        due = uow.jobs.lease("w1", [SYNC], 30)
        assert due is not None and due.job.job_id == later.job_id


def test_concurrent_lease_is_exclusive(store: PostgresStore, workspace: str) -> None:
    with store.unit_of_work(workspace, ADMIN) as uow:
        jobs = {uow.jobs.enqueue(SYNC, {"n": i}).job_id for i in range(12)}

    def worker(i: int) -> list[str]:
        got: list[str] = []
        while True:
            with store.system_unit_of_work() as uow:
                lease = uow.jobs.lease(f"worker-{i}", [SYNC], 60)
            if lease is None:
                return got
            got.append(lease.job.job_id)

    results = run_threads(4, worker)
    assert not any(isinstance(r, Exception) for r in results), results
    leased = [job for r in results for job in r]
    assert sorted(leased) == sorted(jobs)  # every job exactly once


def test_two_workers_race_for_one_job(store: PostgresStore, workspace: str) -> None:
    with store.unit_of_work(workspace, ADMIN) as uow:
        uow.jobs.enqueue(SYNC, {})

    def worker(i: int) -> int | None:
        with store.system_unit_of_work() as uow:
            lease = uow.jobs.lease(f"w{i}", [SYNC], 60)
            return None if lease is None else lease.fence

    results = run_threads(2, worker)
    assert sorted(results, key=lambda r: r or 0) == [None, 1]


def test_expired_lease_is_taken_over_and_old_fence_rejected(
    store: PostgresStore, workspace: str, clock: FixedClock
) -> None:
    with store.unit_of_work(workspace, ADMIN) as uow:
        job = uow.jobs.enqueue(SYNC, {})
    with store.system_unit_of_work() as uow:
        first = uow.jobs.lease("w1", [SYNC], 30)
        assert first is not None
        assert uow.jobs.lease("w2", [SYNC], 30) is None  # still held
        extended = uow.jobs.heartbeat(job.job_id, first.fence, 120)
        assert extended == clock.now() + timedelta(seconds=120)
    clock.advance(seconds=121)
    with store.system_unit_of_work() as uow:
        second = uow.jobs.lease("w2", [SYNC], 30)
        assert second is not None and second.fence == first.fence + 1
        assert second.job.attempts == 2
    for call in (
        lambda uow: uow.jobs.heartbeat(job.job_id, first.fence, 30),
        lambda uow: uow.jobs.assert_fence(job.job_id, first.fence),
        lambda uow: uow.jobs.complete(job.job_id, first.fence),
        lambda uow: uow.jobs.fail(job.job_id, first.fence, "boom", retryable=True),
    ):
        with pytest.raises(FencingError), store.system_unit_of_work() as uow:
            call(uow)
    with store.unit_of_work(workspace, ADMIN) as uow:  # workspace-scoped completion
        uow.jobs.complete(job.job_id, second.fence)
        done = uow.jobs.get(job.job_id)
        assert done is not None and done.status is JobStatus.SUCCEEDED
        assert done.lease_owner is None
    with pytest.raises(FencingError), store.system_unit_of_work() as uow:
        uow.jobs.complete(job.job_id, second.fence)  # not leased any more


def test_retryable_failure_backs_off_then_exhausts(
    store: PostgresStore, workspace: str, clock: FixedClock
) -> None:
    with store.unit_of_work(workspace, ADMIN) as uow:
        job = uow.jobs.enqueue(SYNC, {}, max_attempts=3)
    for attempt in (1, 2):
        with store.system_unit_of_work() as uow:
            lease = uow.jobs.lease("w", [SYNC], 30)
            assert lease is not None and lease.job.attempts == attempt
            failed = uow.jobs.fail(job.job_id, lease.fence, f"timeout {attempt}", retryable=True)
            assert failed.status is JobStatus.QUEUED
            assert failed.run_after == clock.now() + timedelta(seconds=2**attempt)
            assert uow.jobs.lease("w", [SYNC], 30) is None  # backing off
        clock.advance(seconds=2**attempt)
    with store.system_unit_of_work() as uow:
        lease = uow.jobs.lease("w", [SYNC], 30)
        assert lease is not None
        final = uow.jobs.fail(job.job_id, lease.fence, "timeout 3", retryable=True)
        assert final.status is JobStatus.FAILED and final.last_error == "timeout 3"


def test_non_retryable_failure_and_error_truncation(store: PostgresStore, workspace: str) -> None:
    with store.unit_of_work(workspace, ADMIN) as uow:
        job = uow.jobs.enqueue(SYNC, {})
    with store.system_unit_of_work() as uow:
        lease = uow.jobs.lease("w", [SYNC], 30)
        assert lease is not None
        failed = uow.jobs.fail(job.job_id, lease.fence, "x" * 10_000, retryable=False)
        assert failed.status is JobStatus.FAILED
        assert failed.last_error is not None and len(failed.last_error) == 4000


def test_crash_on_final_attempt_fails_the_job(
    store: PostgresStore, workspace: str, clock: FixedClock
) -> None:
    with store.unit_of_work(workspace, ADMIN) as uow:
        job = uow.jobs.enqueue(SYNC, {}, max_attempts=1)
    with store.system_unit_of_work() as uow:
        assert uow.jobs.lease("w1", [SYNC], 30) is not None
    clock.advance(seconds=31)  # the worker died without reporting
    with store.system_unit_of_work() as uow:
        assert uow.jobs.lease("w2", [SYNC], 30) is None
    with store.unit_of_work(workspace, ADMIN) as uow:
        record = uow.jobs.get(job.job_id)
        assert record is not None and record.status is JobStatus.FAILED
        assert record.attempts == 1 and record.lease_owner is None
        assert record.last_error is not None
        assert record.last_error.startswith("lease expired on the final attempt (1 of 1)")


def test_workspace_unit_of_work_leases_only_its_jobs(store: PostgresStore, workspace: str) -> None:
    other = store.create_workspace("Other", ADMIN).workspace_id
    with store.unit_of_work(other, ADMIN) as uow:
        uow.jobs.enqueue(SYNC, {})
    with store.unit_of_work(workspace, ADMIN) as uow:
        assert uow.jobs.lease("w", [SYNC], 30) is None
    with store.system_unit_of_work() as uow:
        assert uow.jobs.lease("w", [SYNC], 30) is not None
