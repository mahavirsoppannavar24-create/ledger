"""Runs: lifecycle, fencing, snapshots, idempotent result persistence and superseding."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from typing import Any

import psycopg
import pytest

from ledger.contracts.store import (
    DecisionKind,
    EventType,
    ExceptionState,
    JobKind,
    JobStatus,
    ProposalFilter,
    ProposalState,
    RunScope,
    RunStatus,
)
from ledger.domain import ExceptionKind, PeriodLock
from ledger.engine.pipeline import canonicalize_input, input_digest
from ledger.errors import ConflictError, DefectError, FencingError, NotFound
from ledger.store import PostgresStore
from ledger.store.snapshot import decode_snapshot, encode_snapshot
from store.kit import (
    ADMIN,
    APPROVER_1,
    WORKER,
    Seed,
    World,
    exception_case,
    fee,
    proposal,
    run_result,
)
from testkit.clock import FixedClock

pytestmark = pytest.mark.postgres

ALL_STATES = tuple(ProposalState)


def _count(conn: psycopg.Connection[tuple[Any, ...]], table: str) -> int:
    row = conn.execute(f"SELECT count(*) FROM ledger.{table}").fetchone()
    assert row is not None
    return int(row[0])


def test_create_get_list(store: PostgresStore, world: World, seed: Seed) -> None:
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        run = uow.runs.create(world.ruleset_id, seed.scope(world), "full")
        assert run.status is RunStatus.QUEUED and run.requested_by == ADMIN.subject
        assert uow.runs.get(run.run_id) == run
        assert uow.runs.get("nope") is None
        assert [r.run_id for r in uow.runs.list()] == [run.run_id]
        (event,) = uow.events.list(event_type=EventType.RUN_REQUESTED.value)
        assert run.run_id in event.body
        with pytest.raises(NotFound):
            uow.runs.create("missing@1#000000000000", seed.scope(world), "full")
        with pytest.raises(NotFound):
            uow.runs.create(world.ruleset_id, RunScope(("acct_x",), date(2026, 4, 1)), "full")


def test_engine_input_contents(store: PostgresStore, world: World, seed: Seed) -> None:
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        uow.reviews.lock_period(PeriodLock(date(2026, 2, 28)))
        uow.reviews.lock_period(PeriodLock(date(2026, 3, 1), world.account_id))
        engine_input = uow.runs.load_engine_input(seed.scope(world))
    assert {t.txn_id for t in engine_input.transactions} == {t.txn_id for t in world.txns.values()}
    assert {i.item_id for i in engine_input.items} == {i.item_id for i in world.items.values()}
    assert {c.counterparty_id for c in engine_input.counterparties} == {
        world.acme.counterparty_id,
        world.globex.counterparty_id,
    }
    assert engine_input.period_locks == (
        PeriodLock(date(2026, 2, 28)),
        PeriodLock(date(2026, 3, 1), world.account_id),
    )
    # Scope filters: booked window and as_of.
    narrow = RunScope((world.account_id,), as_of=date(2026, 3, 3))
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        assert len(uow.runs.load_engine_input(narrow).transactions) == 2


def test_snapshot_round_trip_matches_engine_digest(
    store: PostgresStore, world: World, seed: Seed
) -> None:
    run_id, _, engine_input = seed.start_run(world, snapshot=False)
    with store.unit_of_work(world.workspace_id, WORKER) as uow:
        stored = uow.runs.store_input_snapshot(run_id, engine_input)
        assert stored == input_digest(engine_input)
        assert uow.runs.store_input_snapshot(run_id, engine_input) == stored  # idempotent
        with pytest.raises(ConflictError, match="different input snapshot"):
            uow.runs.store_input_snapshot(
                run_id, replace(engine_input, transactions=engine_input.transactions[1:])
            )
    with store.unit_of_work(world.workspace_id, WORKER) as uow:
        assert uow.runs.input_snapshot(run_id) == canonicalize_input(engine_input)


def test_snapshot_decode_rejects_altered_body(
    world: World, seed: Seed, store: PostgresStore
) -> None:
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        engine_input = uow.runs.load_engine_input(seed.scope(world))
    snap = encode_snapshot(engine_input)
    assert decode_snapshot(snap.body, snap.digest) == canonicalize_input(engine_input)
    with pytest.raises(DefectError, match="altered"):
        decode_snapshot(snap.body.replace("ACME", "ACMF"), snap.digest)


def test_persist_result(
    store: PostgresStore,
    world: World,
    seed: Seed,
    superuser: psycopg.Connection[tuple[Any, ...]],
) -> None:
    run_id, fence, engine_input = seed.start_run(world)
    t, i = world.txns, world.items
    p1 = proposal(t["t1"], [(i["inv1"], "1200.00")])
    p3 = proposal(t["t3"], [(i["inv3"], "15000.00")])
    p4 = proposal(t["t4"], [(i["inv4"], "300.00")], adjustments=[fee(world.ruleset_id, "5.00")])
    e2 = exception_case(ExceptionKind.AMBIGUOUS_MATCH, [t["t2"].txn_id], [i["inv2"].item_id])
    result = run_result(world, engine_input, [p1, p3, p4], [e2])
    with store.unit_of_work(world.workspace_id, WORKER) as uow:
        record = uow.runs.persist_result(run_id, result, fence)
    assert record.status is RunStatus.SUCCEEDED
    assert record.output_digest == result.output_digest
    assert record.input_digest == input_digest(engine_input)
    assert record.stats is not None and "timings_ms" not in record.stats
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        stored = {r.proposal.txn_id: r for r in uow.reviews.list_proposals(ProposalFilter())}
        assert {k: v.proposal for k, v in stored.items()} == {p.txn_id: p for p in (p1, p3, p4)}
        # Four-eyes from the run's rule set: 15,000 USD >= the 10,000 USD threshold.
        assert stored[t["t3"].txn_id].requires_two_approvals
        assert not stored[t["t1"].txn_id].requires_two_approvals
        (exc,) = uow.reviews.list_exceptions(run_id=run_id)
        assert exc.case == e2 and exc.state is ExceptionState.OPEN
        (succeeded,) = uow.events.list(event_type=EventType.RUN_SUCCEEDED.value)
        assert result.output_digest in succeeded.body
    lines = superuser.execute(
        """SELECT line_no, line_kind, amount_minor FROM ledger.proposal_lines l
             JOIN ledger.proposals p USING (proposal_uuid)
            WHERE p.txn_id = %s ORDER BY line_no""",
        (t["t4"].txn_id,),
    ).fetchall()
    assert lines == [(1, "allocation", 30000), (2, "adjustment", 500)]


def test_persist_result_is_idempotent(
    store: PostgresStore,
    world: World,
    seed: Seed,
    superuser: psycopg.Connection[tuple[Any, ...]],
) -> None:
    run_id, fence, engine_input = seed.start_run(world)
    result = run_result(
        world, engine_input, [proposal(world.txns["t1"], [(world.items["inv1"], "1200.00")])]
    )
    with store.unit_of_work(world.workspace_id, WORKER) as uow:
        first = uow.runs.persist_result(run_id, result, fence)
    events_before = _count(superuser, "events")
    with store.unit_of_work(world.workspace_id, WORKER) as uow:
        again = uow.runs.persist_result(run_id, result, fence)
    assert again == first
    assert _count(superuser, "proposals") == 1
    assert _count(superuser, "events") == events_before
    other = run_result(world, engine_input, [])
    with (
        pytest.raises(ConflictError, match="different result"),
        store.unit_of_work(world.workspace_id, WORKER) as uow,
    ):
        uow.runs.persist_result(run_id, other, fence)


def test_stale_worker_writes_nothing(
    store: PostgresStore,
    world: World,
    seed: Seed,
    clock: FixedClock,
    superuser: psycopg.Connection[tuple[Any, ...]],
) -> None:
    run_id, stale_fence, engine_input = seed.start_run(world, owner="worker-1")
    clock.advance(seconds=61)  # worker-1 stalls past its 60 s lease
    with store.system_unit_of_work() as uow:
        takeover = uow.jobs.lease("worker-2", [JobKind.RUN_RECONCILIATION], 60)
        assert takeover is not None and takeover.fence == stale_fence + 1
    result = run_result(
        world, engine_input, [proposal(world.txns["t1"], [(world.items["inv1"], "1200.00")])]
    )
    events_before = _count(superuser, "events")
    with pytest.raises(FencingError), store.unit_of_work(world.workspace_id, WORKER) as uow:
        uow.runs.persist_result(run_id, result, stale_fence)
    with pytest.raises(FencingError), store.unit_of_work(world.workspace_id, WORKER) as uow:
        uow.runs.mark_failed(run_id, "late failure report", stale_fence)
    assert _count(superuser, "proposals") == 0
    assert _count(superuser, "events") == events_before
    with store.unit_of_work(world.workspace_id, WORKER) as uow:
        current = uow.runs.get(run_id)
        assert current is not None and current.status is RunStatus.RUNNING
        uow.runs.mark_running(run_id, takeover.fence)
        assert uow.runs.persist_result(run_id, result, takeover.fence).status is RunStatus.SUCCEEDED


def test_worker_lost_on_final_attempt_fails_the_run(
    store: PostgresStore,
    world: World,
    seed: Seed,
    clock: FixedClock,
) -> None:
    """A worker that dies on the last attempt runs no handler code: the lease expiry itself must
    fail the run and audit it, or the run stays ``running`` forever."""
    run_id, fence, engine_input = seed.start_run(world, max_attempts=1)
    clock.advance(seconds=61)  # the worker was killed (e.g. out of memory) and never reported
    with store.system_unit_of_work() as uow:
        assert uow.jobs.lease("worker-2", [JobKind.RUN_RECONCILIATION], 60) is None
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        run = uow.runs.get(run_id)
        assert run is not None and run.status is RunStatus.FAILED
        assert run.error is not None and "final attempt (1 of 1)" in run.error
        (event,) = uow.events.list(event_type=EventType.RUN_FAILED.value)
        assert event.actor_subject == "system:lease-expiry"
        assert json.loads(event.body)["payload"]["run_id"] == run_id
        job = uow.jobs.get(seed.job_ids[run_id])
        assert job is not None and job.status is JobStatus.FAILED
        assert job.last_error == run.error
        assert uow.events.verify().ok
    # The lost worker, if it was only stalled, can no longer write a result.
    result = run_result(world, engine_input, [])
    with pytest.raises(FencingError), store.unit_of_work(world.workspace_id, WORKER) as uow:
        uow.runs.persist_result(run_id, result, fence)


def test_lost_final_attempt_of_an_unknown_run_still_fails_the_job(
    store: PostgresStore, world: World, clock: FixedClock
) -> None:
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        job = uow.jobs.enqueue(
            JobKind.RUN_RECONCILIATION,
            {"run_id": "00000000-0000-4000-8000-0000000000aa"},
            max_attempts=1,
        )
    with store.system_unit_of_work() as uow:
        assert uow.jobs.lease("w1", [JobKind.RUN_RECONCILIATION], 30) is not None
    clock.advance(seconds=31)
    with store.system_unit_of_work() as uow:
        assert uow.jobs.lease("w2", [JobKind.RUN_RECONCILIATION], 30) is None
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        record = uow.jobs.get(job.job_id)
        assert record is not None and record.status is JobStatus.FAILED
        assert uow.events.list(event_type=EventType.RUN_FAILED.value) == []


def test_mark_failed(store: PostgresStore, world: World, seed: Seed) -> None:
    run_id, fence, _ = seed.start_run(world)
    with pytest.raises(FencingError), store.unit_of_work(world.workspace_id, WORKER) as uow:
        uow.runs.mark_running(run_id, fence + 7)
    with store.unit_of_work(world.workspace_id, WORKER) as uow:
        failed = uow.runs.mark_failed(run_id, "solver crashed", fence)
        assert failed.status is RunStatus.FAILED and failed.error == "solver crashed"
        assert uow.runs.mark_failed(run_id, "again", fence) == failed
        with pytest.raises(ConflictError):
            uow.runs.mark_running(run_id, fence)
        assert len(uow.events.list(event_type=EventType.RUN_FAILED.value)) == 1


def test_result_must_match_snapshot_and_ruleset(
    store: PostgresStore, world: World, seed: Seed
) -> None:
    run_id, fence, engine_input = seed.start_run(world)
    good = run_result(world, engine_input, [])
    with (
        pytest.raises(DefectError, match="snapshot"),
        store.unit_of_work(world.workspace_id, WORKER) as uow,
    ):
        uow.runs.persist_result(run_id, replace(good, input_digest="0" * 64), fence)
    with (
        pytest.raises(DefectError, match="rule set"),
        store.unit_of_work(world.workspace_id, WORKER) as uow,
    ):
        uow.runs.persist_result(run_id, replace(good, ruleset_id="other@1#abc"), fence)


def test_unbalanced_engine_output_is_a_defect_and_rolls_back(
    store: PostgresStore,
    world: World,
    seed: Seed,
    superuser: psycopg.Connection[tuple[Any, ...]],
) -> None:
    run_id, fence, engine_input = seed.start_run(world)
    bad = proposal(world.txns["t1"], [(world.items["inv1"], "1100.00")])  # 1100 != 1200
    with (
        pytest.raises(DefectError, match="balance identity"),
        store.unit_of_work(world.workspace_id, WORKER) as uow,
    ):
        uow.runs.persist_result(run_id, run_result(world, engine_input, [bad]), fence)
    assert _count(superuser, "proposals") == 0


def _approve_stage_one(store: PostgresStore, world: World, proposal_uuid: str) -> None:
    with store.unit_of_work(world.workspace_id, APPROVER_1) as uow:
        uow.reviews.lock_for_decision(proposal_uuid)
        uow.reviews.record_decision(
            proposal_uuid, DecisionKind.APPROVE, 1, None, ProposalState.PARTIALLY_APPROVED
        )


def test_newer_run_supersedes_older_output(
    store: PostgresStore,
    world: World,
    seed: Seed,
    superuser: psycopg.Connection[tuple[Any, ...]],
) -> None:
    t, i = world.txns, world.items
    run1, fence1, input1 = seed.start_run(world)
    old_p1 = proposal(t["t1"], [(i["inv1"], "1200.00")])
    old_p3 = proposal(t["t3"], [(i["inv3"], "15000.00")])
    old_unmatched = exception_case(ExceptionKind.UNMATCHED_TRANSACTION, [t["t4"].txn_id])
    old_dup = exception_case(ExceptionKind.DUPLICATE_ITEM_SUSPECTED, (), [i["inv4"].item_id])
    with store.unit_of_work(world.workspace_id, WORKER) as uow:
        uow.runs.persist_result(
            run1, run_result(world, input1, [old_p1, old_p3], [old_unmatched, old_dup]), fence1
        )
        uow.jobs.complete(_job_of(superuser, run1), fence1)
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        by_txn = {r.proposal.txn_id: r for r in uow.reviews.list_proposals(ProposalFilter())}
    _approve_stage_one(store, world, by_txn[t["t3"].txn_id].proposal_uuid)

    run2, fence2, input2 = seed.start_run(world)
    new_p1 = proposal(t["t1"], [(i["inv1"], "1200.00")], tag="run2")
    new_amb = exception_case(ExceptionKind.AMBIGUOUS_MATCH, [t["t3"].txn_id], tag="run2")
    new_dup = exception_case(
        ExceptionKind.DUPLICATE_ITEM_SUSPECTED, (), [i["inv4"].item_id], tag="2"
    )
    with store.unit_of_work(world.workspace_id, WORKER) as uow:
        uow.runs.persist_result(
            run2, run_result(world, input2, [new_p1], [new_amb, new_dup]), fence2
        )
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        states = {
            (r.run_id, r.proposal.txn_id): r.state
            for r in uow.reviews.list_proposals(ProposalFilter(states=ALL_STATES))
        }
        assert states == {
            (run1, t["t1"].txn_id): ProposalState.SUPERSEDED,
            (run1, t["t3"].txn_id): ProposalState.STALE,  # half-approved: voided, not superseded
            (run2, t["t1"].txn_id): ProposalState.OPEN,
        }
        exceptions = {
            (e.run_id, e.case.kind): e.state for e in uow.reviews.list_exceptions(state=None)
        }
        assert exceptions == {
            (run1, ExceptionKind.UNMATCHED_TRANSACTION): ExceptionState.OPEN,  # t4 not re-decided
            (run1, ExceptionKind.DUPLICATE_ITEM_SUSPECTED): ExceptionState.SUPERSEDED,
            (run2, ExceptionKind.AMBIGUOUS_MATCH): ExceptionState.OPEN,
            (run2, ExceptionKind.DUPLICATE_ITEM_SUSPECTED): ExceptionState.OPEN,
        }
        (stale,) = uow.events.list(event_type=EventType.PROPOSAL_STALE.value)
        assert run2 in stale.body


def _job_of(conn: psycopg.Connection[tuple[Any, ...]], run_id: str) -> str:
    row = conn.execute(
        "SELECT job_id FROM ledger.jobs WHERE payload->>'run_id' = %s", (run_id,)
    ).fetchone()
    assert row is not None
    return str(row[0])


def test_older_run_finishing_late_does_not_supersede_newer(
    store: PostgresStore, world: World, seed: Seed, clock: FixedClock
) -> None:
    t, i = world.txns, world.items
    old_run, old_fence, old_input = seed.start_run(world, owner="slow")
    clock.advance(seconds=1)
    new_run, new_fence, new_input = seed.start_run(world, owner="fast")
    new_p = proposal(t["t1"], [(i["inv1"], "1200.00")], tag="new")
    old_p = proposal(t["t1"], [(i["inv1"], "1200.00")], tag="old")
    with store.unit_of_work(world.workspace_id, WORKER) as uow:
        uow.runs.persist_result(new_run, run_result(world, new_input, [new_p]), new_fence)
    with store.unit_of_work(world.workspace_id, WORKER) as uow:
        uow.runs.persist_result(old_run, run_result(world, old_input, [old_p]), old_fence)
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        states = {
            r.run_id: r.state for r in uow.reviews.list_proposals(ProposalFilter(states=ALL_STATES))
        }
    assert states == {new_run: ProposalState.OPEN, old_run: ProposalState.SUPERSEDED}


def test_mark_running_is_audited_with_its_fence(
    store: PostgresStore, world: World, seed: Seed
) -> None:
    run_id, fence, _ = seed.start_run(world)  # start_run marks the run running
    with store.unit_of_work(world.workspace_id, WORKER) as uow:
        (started,) = uow.events.list(event_type=EventType.RUN_STARTED.value)
    body = json.loads(started.body)
    assert body["payload"] == {"run_id": run_id, "fence": fence}
    assert run_id in body["subject_ids"]
