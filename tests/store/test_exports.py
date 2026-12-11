"""Exports: approved -> exported, idempotency keys, item outcomes and manual posting marks."""

from __future__ import annotations

import pytest

from ledger.contracts.store import (
    DecisionKind,
    EventType,
    ExportItemStatus,
    ExportKind,
    JobKind,
    JobStatus,
    ProposalState,
    export_idempotency_key,
)
from ledger.errors import ConflictError, InputError, NotFound
from ledger.store import PostgresStore
from store.kit import APPROVER_1, POSTER, WORKER, Seed, World, fee, proposal
from testkit.clock import FixedClock

pytestmark = pytest.mark.postgres


def _approved(seed: Seed, store: PostgresStore, world: World, *, with_fee: bool = False) -> str:
    t, i = world.txns, world.items
    if with_fee:  # 295.00 received against a 300.00 invoice, 5.00 processor fee
        made = proposal(
            t["t4"], [(i["inv4"], "300.00")], adjustments=[fee(world.ruleset_id, "5.00")]
        )
    else:
        made = proposal(t["t1"], [(i["inv1"], "1200.00")])
    _, ids = seed.persist(world, lambda _: [made])
    p = ids[made.txn_id]
    with store.unit_of_work(world.workspace_id, APPROVER_1) as uow:
        uow.reviews.lock_for_decision(p)
        uow.reviews.record_decision(p, DecisionKind.APPROVE, 1, None, ProposalState.APPROVED)
        uow.reviews.apply_allocations(p)
    return p


def _state(store: PostgresStore, world: World, p: str) -> ProposalState:
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        record = uow.reviews.get_proposal(p)
    assert record is not None
    return record.state


def test_export_post_via_api(seed: Seed, store: PostgresStore, world: World) -> None:
    p = _approved(seed, store, world)
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        export = uow.exports.create(ExportKind.QBO_API, [p])
        (item,) = export.items
        assert item.idempotency_key == export_idempotency_key(p, ExportKind.QBO_API)
        assert item.status is ExportItemStatus.PENDING
        assert uow.exports.get(export.export_id) == export
    assert _state(store, world, p) is ProposalState.EXPORTED
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        assert uow.exports.lock_item(export.export_id, p) == item
        with pytest.raises(InputError, match="external reference"):
            uow.exports.mark_item(export.export_id, p, ExportItemStatus.POSTED)
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        posted = uow.exports.mark_item(
            export.export_id, p, ExportItemStatus.POSTED, external_ref="qbo-payment-981"
        )
        assert posted.status is ExportItemStatus.POSTED and posted.attempts == 1
        # A replay of the same outcome (worker retried after a crash) is a no-op.
        assert (
            uow.exports.mark_item(
                export.export_id, p, ExportItemStatus.POSTED, external_ref="qbo-payment-981"
            )
            == posted
        )
        with pytest.raises(ConflictError):
            uow.exports.mark_item(export.export_id, p, ExportItemStatus.FAILED, error="late")
    assert _state(store, world, p) is ProposalState.POSTED
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        assert len(uow.events.list(event_type=EventType.EXPORT_CREATED.value)) == 1
        assert len(uow.events.list(event_type=EventType.EXPORT_ITEM_POSTED.value)) == 1
    with pytest.raises(ConflictError), store.unit_of_work(world.workspace_id, POSTER) as uow:
        uow.exports.mark_posted_manually(p, "double")


def test_failed_item_returns_proposal_to_approved(
    seed: Seed, store: PostgresStore, world: World
) -> None:
    p = _approved(seed, store, world)
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        export = uow.exports.create(ExportKind.FILE, [p])
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        failed = uow.exports.mark_item(
            export.export_id, p, ExportItemStatus.STALE, error="SyncToken changed"
        )
        assert failed.status is ExportItemStatus.STALE and failed.error == "SyncToken changed"
    assert _state(store, world, p) is ProposalState.APPROVED
    # A retry after a failed attempt gets a fresh idempotency key (attempt 1), so it is not
    # collapsed onto the stale attempt at the accounting system.
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        retry = uow.exports.create(ExportKind.FILE, [p])
    assert retry.export_id != export.export_id
    (first,) = export.items
    (second,) = retry.items
    assert second.idempotency_key == export_idempotency_key(p, ExportKind.FILE, 1)
    assert first.idempotency_key == export_idempotency_key(p, ExportKind.FILE, 0)
    assert second.idempotency_key != first.idempotency_key
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        listed = uow.exports.list(limit=10)
    # Newest first; the test clock gives both the same timestamp, so only membership is checked.
    assert sorted(e.export_id for e in listed) == sorted([retry.export_id, export.export_id])


def test_export_rules(seed: Seed, store: PostgresStore, world: World) -> None:
    p = _approved(seed, store, world)
    with pytest.raises(InputError), store.unit_of_work(world.workspace_id, POSTER) as uow:
        uow.exports.create(ExportKind.FILE, [])
    with pytest.raises(NotFound), store.unit_of_work(world.workspace_id, POSTER) as uow:
        uow.exports.create(ExportKind.FILE, ["00000000-0000-4000-8000-00000000000a"])
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        uow.exports.create(ExportKind.FILE, [p])
    with pytest.raises(ConflictError), store.unit_of_work(world.workspace_id, POSTER) as uow:
        uow.exports.create(ExportKind.FILE, [p])  # no longer approved
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        assert uow.exports.get("00000000-0000-4000-8000-00000000000b") is None


def test_api_export_refuses_adjustments(seed: Seed, store: PostgresStore, world: World) -> None:
    p = _approved(seed, store, world, with_fee=True)
    with pytest.raises(ConflictError), store.unit_of_work(world.workspace_id, POSTER) as uow:
        uow.exports.create(ExportKind.QBO_API, [p])
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        export = uow.exports.create(ExportKind.FILE, [p])
        assert export.kind is ExportKind.FILE


def test_mark_posted_manually(seed: Seed, store: PostgresStore, world: World) -> None:
    p = _approved(seed, store, world)
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        uow.exports.mark_posted_manually(p, "entered by hand")
        (event,) = uow.events.list(event_type=EventType.POSTING_MARKED.value)
        assert event.actor_subject == POSTER.subject
    assert _state(store, world, p) is ProposalState.POSTED


def _post_job_lost_on_final_attempt(
    store: PostgresStore, world: World, clock: FixedClock, export_id: str, p: str
) -> str:
    """Enqueue the posting job with one attempt, lease it, and let the lease expire."""
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        job = uow.jobs.enqueue(
            JobKind.POST_EXPORT, {"export_id": export_id, "proposal_uuid": p}, max_attempts=1
        )
    with store.system_unit_of_work() as uow:
        assert uow.jobs.lease("w1", [JobKind.POST_EXPORT], 30) is not None
    clock.advance(seconds=31)  # the posting worker died mid-call
    return job.job_id


def test_posting_worker_lost_on_final_attempt_returns_proposal_to_review(
    seed: Seed, store: PostgresStore, world: World, clock: FixedClock
) -> None:
    p = _approved(seed, store, world)
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        export = uow.exports.create(ExportKind.QBO_API, [p])
    job_id = _post_job_lost_on_final_attempt(store, world, clock, export.export_id, p)
    with store.system_unit_of_work() as uow:
        assert uow.jobs.lease("w2", [JobKind.POST_EXPORT], 30) is None
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        refreshed = uow.exports.get(export.export_id)
        assert refreshed is not None
        (item,) = refreshed.items
        assert item.status is ExportItemStatus.FAILED
        assert item.error is not None and "unknown" in item.error
        (event,) = uow.events.list(event_type=EventType.EXPORT_ITEM_FAILED.value)
        assert event.actor_subject == "system:lease-expiry"
        job = uow.jobs.get(job_id)
        assert job is not None and job.status is JobStatus.FAILED
        assert uow.events.verify().ok
    assert _state(store, world, p) is ProposalState.APPROVED


def test_lost_posting_job_waits_while_its_export_item_is_held(
    seed: Seed, store: PostgresStore, world: World, clock: FixedClock
) -> None:
    """A stalled (not dead) worker may hold the export item row while it waits for the job row;
    expiry handling must not block on it (deadlock), and must not fail the job without
    finalising the item either."""
    p = _approved(seed, store, world)
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        export = uow.exports.create(ExportKind.QBO_API, [p])
    job_id = _post_job_lost_on_final_attempt(store, world, clock, export.export_id, p)
    with store.unit_of_work(world.workspace_id, WORKER) as holder:
        holder.exports.lock_item(export.export_id, p)
        with store.system_unit_of_work() as uow:
            assert uow.jobs.lease("w2", [JobKind.POST_EXPORT], 30) is None
        with store.unit_of_work(world.workspace_id, POSTER) as uow:
            job = uow.jobs.get(job_id)
            assert job is not None and job.status is JobStatus.LEASED
    with store.system_unit_of_work() as uow:  # the item is free again: finalised now
        assert uow.jobs.lease("w2", [JobKind.POST_EXPORT], 30) is None
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        job = uow.jobs.get(job_id)
        assert job is not None and job.status is JobStatus.FAILED
    assert _state(store, world, p) is ProposalState.APPROVED


def test_lost_posting_job_for_a_settled_item_only_fails_the_job(
    seed: Seed, store: PostgresStore, world: World, clock: FixedClock
) -> None:
    p = _approved(seed, store, world)
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        export = uow.exports.create(ExportKind.QBO_API, [p])
        uow.exports.mark_item(
            export.export_id, p, ExportItemStatus.POSTED, external_ref="qbo-payment-77"
        )
    job_id = _post_job_lost_on_final_attempt(store, world, clock, export.export_id, p)
    with store.system_unit_of_work() as uow:
        assert uow.jobs.lease("w2", [JobKind.POST_EXPORT], 30) is None
    with store.unit_of_work(world.workspace_id, POSTER) as uow:
        job = uow.jobs.get(job_id)
        assert job is not None and job.status is JobStatus.FAILED
        assert uow.events.list(event_type=EventType.EXPORT_ITEM_FAILED.value) == []
    assert _state(store, world, p) is ProposalState.POSTED
