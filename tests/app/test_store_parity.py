"""The store rules the use cases depend on, run against ``FakeStore`` and ``PostgresStore``.

The application tests use the in-memory fake. Where the fake is more permissive than
PostgreSQL, a use case can look correct in tests and fail in production (a retried run that
reloads its input, a disconnect that stores an empty credential). Each test here states one
rule of the store contract and runs it on both implementations; the PostgreSQL variant needs
``LEDGER_TEST_PG_ADMIN_DSN`` (``-m postgres``).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any

import pytest

from app.fakes import FakeStore
from app.support import ADMIN, RULESET_TEXT
from ledger.config.settings import DatabaseSettings, Secret
from ledger.contracts.store import (
    ConnectionStatus,
    CredentialKind,
    JobKind,
    JobStatus,
    Lease,
    Provider,
    RunScope,
    Store,
)
from ledger.domain import Actor
from ledger.errors import ConflictError, FencingError, InputError, NotFound
from testkit.builders import BASE_DATE
from testkit.clock import FixedClock

WORKER = Actor.system("worker")
LEASE_SECONDS = 60


@dataclass
class Subject:
    store: Store
    clock: FixedClock
    workspace_id: str
    ruleset_id: str


@pytest.fixture(params=["fake", pytest.param("postgres", marks=pytest.mark.postgres)])
def subject(request: pytest.FixtureRequest) -> Iterator[Subject]:
    clock = FixedClock()
    closer: Any = None
    store: Store
    if request.param == "fake":
        store = FakeStore(clock)
    else:
        from ledger.store import build_store
        from store.kit import make_key

        db = request.getfixturevalue("pg_database")
        pg = build_store(
            DatabaseSettings(url=Secret(db.dsn), pool_min_size=1, pool_max_size=4),
            clock=clock,
            token_keys=(make_key("parity"),),
        )
        store, closer = pg, pg.close
    try:
        workspace = store.create_workspace("Parity Co", ADMIN)
        with store.unit_of_work(workspace.workspace_id, ADMIN) as uow:
            ruleset = uow.rulesets.register(RULESET_TEXT)
            uow.rulesets.activate(ruleset.ruleset_id)
        yield Subject(store, clock, workspace.workspace_id, ruleset.ruleset_id)
    finally:
        if closer is not None:
            closer()


def _run_with_job(s: Subject, *, max_attempts: int = 3) -> str:
    with s.store.unit_of_work(s.workspace_id, ADMIN) as uow:
        run = uow.runs.create(s.ruleset_id, RunScope(account_ids=(), as_of=BASE_DATE), "full")
        uow.jobs.enqueue(
            JobKind.RUN_RECONCILIATION,
            {"run_id": run.run_id},
            dedupe_key=f"run:{run.run_id}",
            max_attempts=max_attempts,
        )
    return run.run_id


def _lease(s: Subject) -> Lease | None:
    with s.store.system_unit_of_work() as uow:
        return uow.jobs.lease("w1", [JobKind.RUN_RECONCILIATION], LEASE_SECONDS)


def test_input_snapshot_is_idempotent_and_never_replaced(subject: Subject) -> None:
    s = subject
    run_id = _run_with_job(s)
    lease = _lease(s)
    assert lease is not None
    with s.store.unit_of_work(s.workspace_id, WORKER) as uow:
        uow.runs.mark_running(run_id, lease.fence)
        with pytest.raises(NotFound):
            uow.runs.input_snapshot(run_id)
        engine_input = uow.runs.load_engine_input(RunScope(account_ids=(), as_of=BASE_DATE))
        digest = uow.runs.store_input_snapshot(run_id, engine_input)
    with s.store.unit_of_work(s.workspace_id, WORKER) as uow:
        assert uow.runs.store_input_snapshot(run_id, engine_input) == digest
    changed = replace(engine_input, as_of=BASE_DATE + timedelta(days=1))
    with (
        pytest.raises(ConflictError, match="different input snapshot"),
        s.store.unit_of_work(s.workspace_id, WORKER) as uow,
    ):
        uow.runs.store_input_snapshot(run_id, changed)
    with s.store.unit_of_work(s.workspace_id, WORKER) as uow:
        assert uow.runs.input_snapshot(run_id).as_of == BASE_DATE


def test_expired_lease_is_re_leased_with_a_new_fence_only_after_expiry(subject: Subject) -> None:
    s = subject
    _run_with_job(s, max_attempts=2)
    first = _lease(s)
    assert first is not None and first.job.attempts == 1
    s.clock.advance(seconds=LEASE_SECONDS)  # exactly at expiry: still held
    assert _lease(s) is None
    s.clock.advance(seconds=1)
    second = _lease(s)
    assert second is not None
    assert (second.job.attempts, second.fence) == (2, first.fence + 1)
    with pytest.raises(FencingError), s.store.system_unit_of_work() as uow:
        uow.jobs.complete(first.job.job_id, first.fence)


def test_a_lease_expiring_on_the_final_attempt_fails_the_job(subject: Subject) -> None:
    s = subject
    _run_with_job(s, max_attempts=1)
    lease = _lease(s)
    assert lease is not None
    s.clock.advance(seconds=LEASE_SECONDS + 1)
    assert _lease(s) is None
    # Observed through the contract: the lease is gone, and the job no longer occupies its
    # deduplication key (only queued and leased jobs do), so it is finished.
    with pytest.raises(FencingError), s.store.system_unit_of_work() as uow:
        uow.jobs.assert_fence(lease.job.job_id, lease.fence)
    with s.store.unit_of_work(s.workspace_id, ADMIN) as uow:
        again = uow.jobs.enqueue(
            JobKind.RUN_RECONCILIATION, dict(lease.job.payload), dedupe_key=lease.job.dedupe_key
        )
    assert again.job_id != lease.job.job_id
    assert again.status is JobStatus.QUEUED


def test_a_finished_run_cannot_be_restarted(subject: Subject) -> None:
    s = subject
    run_id = _run_with_job(s)
    lease = _lease(s)
    assert lease is not None
    with s.store.unit_of_work(s.workspace_id, WORKER) as uow:
        uow.runs.mark_running(run_id, lease.fence)
    with s.store.unit_of_work(s.workspace_id, WORKER) as uow:
        uow.runs.mark_running(run_id, lease.fence)  # re-entering running is allowed
    with s.store.unit_of_work(s.workspace_id, WORKER) as uow:
        uow.runs.mark_failed(run_id, "input_error: test", lease.fence)
    with pytest.raises(ConflictError), s.store.unit_of_work(s.workspace_id, WORKER) as uow:
        uow.runs.mark_running(run_id, lease.fence)


def test_credentials_cannot_be_emptied_and_disconnection_is_terminal(subject: Subject) -> None:
    s = subject
    with s.store.unit_of_work(s.workspace_id, ADMIN) as uow:
        connection = uow.connections.create(Provider.PLAID, "item-parity", None)
    with (
        pytest.raises(InputError, match="empty"),
        s.store.unit_of_work(s.workspace_id, ADMIN) as uow,
    ):
        uow.connections.lock_credential(
            connection.connection_id, CredentialKind.PLAID_ACCESS_TOKEN
        ).replace("", None)
    with s.store.unit_of_work(s.workspace_id, ADMIN) as uow:
        uow.connections.set_status(connection.connection_id, ConnectionStatus.DISCONNECTED, "test")
    with pytest.raises(ConflictError), s.store.unit_of_work(s.workspace_id, ADMIN) as uow:
        uow.connections.set_status(connection.connection_id, ConnectionStatus.ACTIVE, None)
