"""Review: decisions, four-eyes, allocation application under concurrency, effective open
balances, manual matches, exceptions and period locks."""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from ledger.canonical import digest
from ledger.contracts.store import (
    DecisionKind,
    EventType,
    ExceptionResolution,
    ExceptionState,
    ProposalFilter,
    ProposalState,
)
from ledger.domain import ExceptionKind, PeriodLock
from ledger.errors import ConflictError, InputError, NotFound
from ledger.store import PostgresStore
from store.kit import (
    ADMIN,
    APPROVER_1,
    APPROVER_2,
    PREPARER,
    Seed,
    World,
    exception_case,
    money,
    proposal,
    run_threads,
)
from testkit.clock import FixedClock

pytestmark = pytest.mark.postgres


def _approve(store: PostgresStore, world: World, proposal_uuid: str, apply: bool = True) -> None:
    with store.unit_of_work(world.workspace_id, APPROVER_1) as uow:
        uow.reviews.lock_for_decision(proposal_uuid)
        uow.reviews.record_decision(
            proposal_uuid, DecisionKind.APPROVE, 1, None, ProposalState.APPROVED
        )
        if apply:
            uow.reviews.apply_allocations(proposal_uuid)


def _effective_open(store: PostgresStore, world: World, item_id: str) -> str:
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        item = uow.sources.get_item(item_id)
    assert item is not None
    return f"{item.open_amount.minor / 100:.2f}"


def test_lock_for_decision_view(seed: Seed, store: PostgresStore, world: World) -> None:
    _, ids = seed.persist(
        world, lambda _: [proposal(world.txns["t1"], [(world.items["inv1"], "1200.00")])]
    )
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        uow.reviews.lock_period(PeriodLock(date(2026, 1, 31)))
        uow.reviews.lock_period(PeriodLock(date(2026, 2, 28), world.account_id))
        locked = uow.reviews.lock_for_decision(ids[world.txns["t1"].txn_id])
    assert locked.current_txn == world.txns["t1"]
    assert list(locked.current_items) == [world.items["inv1"].item_id]
    assert not locked.txn_already_allocated
    assert locked.period_locks == (
        PeriodLock(date(2026, 1, 31)),
        PeriodLock(date(2026, 2, 28), world.account_id),
    )
    with pytest.raises(NotFound), store.unit_of_work(world.workspace_id, ADMIN) as uow:
        uow.reviews.lock_for_decision("00000000-0000-4000-8000-000000000001")


def test_single_approval_applies_and_reduces_effective_open(
    seed: Seed, store: PostgresStore, world: World
) -> None:
    t, i = world.txns, world.items
    _, ids = seed.persist(world, lambda _: [proposal(t["t2"], [(i["inv2"], "800.00")])])
    _approve(store, world, ids[t["t2"].txn_id])
    assert _effective_open(store, world, i["inv2"].item_id) == "0.00"
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        record = uow.reviews.get_proposal(ids[t["t2"].txn_id])
        assert record is not None and record.state is ProposalState.APPROVED
        (decision,) = record.decisions
        assert decision.actor_subject == APPROVER_1.subject and decision.stage == 1
        locked = uow.reviews.lock_for_decision(ids[t["t2"].txn_id])
        assert locked.txn_already_allocated
        (event,) = uow.events.list(event_type=EventType.PROPOSAL_DECIDED.value)
        assert ids[t["t2"].txn_id] in event.body
        # Approved transactions and fully allocated items leave the next run's input.
        engine_input = uow.runs.load_engine_input(seed.scope(world))
    assert t["t2"].txn_id not in {x.txn_id for x in engine_input.transactions}
    assert i["inv2"].item_id not in {x.item_id for x in engine_input.items}


def test_four_eyes(seed: Seed, store: PostgresStore, world: World) -> None:
    t, i = world.txns, world.items
    _, ids = seed.persist(world, lambda _: [proposal(t["t3"], [(i["inv3"], "15000.00")])])
    p = ids[t["t3"].txn_id]
    with store.unit_of_work(world.workspace_id, APPROVER_1) as uow:
        with pytest.raises(ConflictError, match="two approvals"):
            uow.reviews.record_decision(p, DecisionKind.APPROVE, 1, None, ProposalState.APPROVED)
        uow.reviews.record_decision(
            p, DecisionKind.APPROVE, 1, None, ProposalState.PARTIALLY_APPROVED
        )
    with (
        pytest.raises(ConflictError, match="different person"),
        store.unit_of_work(world.workspace_id, APPROVER_1) as uow,
    ):
        uow.reviews.record_decision(p, DecisionKind.APPROVE, 2, None, ProposalState.APPROVED)
    with pytest.raises(ConflictError), store.unit_of_work(world.workspace_id, APPROVER_1) as uow:
        uow.reviews.apply_allocations(p)  # not yet approved
    with store.unit_of_work(world.workspace_id, APPROVER_2) as uow:
        done = uow.reviews.record_decision(
            p, DecisionKind.APPROVE, 2, "checked remittance", ProposalState.APPROVED
        )
        uow.reviews.apply_allocations(p)
    assert done.state is ProposalState.APPROVED
    assert [d.actor_subject for d in done.decisions] == [APPROVER_1.subject, APPROVER_2.subject]


def test_reject_and_invalid_transitions(seed: Seed, store: PostgresStore, world: World) -> None:
    t, i = world.txns, world.items
    _, ids = seed.persist(world, lambda _: [proposal(t["t1"], [(i["inv1"], "1200.00")])])
    p = ids[t["t1"].txn_id]
    with store.unit_of_work(world.workspace_id, APPROVER_1) as uow:
        with pytest.raises(ConflictError):
            uow.reviews.record_decision(p, DecisionKind.REJECT, 1, "no", ProposalState.APPROVED)
        with pytest.raises(InputError):
            uow.reviews.record_decision(p, DecisionKind.APPROVE, 3, None, ProposalState.APPROVED)
        rejected = uow.reviews.record_decision(
            p, DecisionKind.REJECT, 1, "wrong customer", ProposalState.REJECTED
        )
        assert rejected.state is ProposalState.REJECTED
    with pytest.raises(ConflictError), store.unit_of_work(world.workspace_id, APPROVER_2) as uow:
        uow.reviews.record_decision(p, DecisionKind.APPROVE, 1, None, ProposalState.APPROVED)


def test_concurrent_approvals_of_the_same_transaction(
    seed: Seed, store: PostgresStore, world: World
) -> None:
    """An engine proposal and a manual match for one transaction, approved at the same time:
    exactly one allocation is applied."""
    t, i = world.txns, world.items
    _, ids = seed.persist(world, lambda _: [proposal(t["t1"], [(i["inv1"], "1200.00")])])
    with store.unit_of_work(world.workspace_id, PREPARER) as uow:
        manual = uow.reviews.create_manual_proposal(
            proposal(t["t1"], [(i["inv1"], "1200.00")], tag="manual"), False
        )
    uuids = [ids[t["t1"].txn_id], manual.proposal_uuid]

    def approve(n: int) -> None:
        _approve(store, world, uuids[n])

    results = run_threads(2, approve)
    errors = [r for r in results if isinstance(r, Exception)]
    assert len(errors) == 1 and isinstance(errors[0], ConflictError), results
    assert "already allocated" in str(errors[0])
    assert _effective_open(store, world, i["inv1"].item_id) == "0.00"


def test_concurrent_approvals_overlapping_an_item(
    seed: Seed, store: PostgresStore, world: World
) -> None:
    """Two different transactions each claiming most of one invoice: the second approval would
    over-allocate it and is refused, whichever commits first."""
    t, i = world.txns, world.items
    with store.unit_of_work(world.workspace_id, PREPARER) as uow:
        a = uow.reviews.create_manual_proposal(proposal(t["t1"], [(i["inv1"], "1200.00")]), False)
        b = uow.reviews.create_manual_proposal(proposal(t["t2"], [(i["inv1"], "800.00")]), False)
    uuids = [a.proposal_uuid, b.proposal_uuid]
    results = run_threads(2, lambda n: _approve(store, world, uuids[n]))
    errors = [r for r in results if isinstance(r, Exception)]
    assert len(errors) == 1 and isinstance(errors[0], ConflictError), results
    assert "exceed the open balance" in str(errors[0])
    remaining = _effective_open(store, world, i["inv1"].item_id)
    assert remaining in ("0.00", "400.00")


def test_effective_open_until_source_reflects_posting(
    seed: Seed, store: PostgresStore, world: World, clock: FixedClock
) -> None:
    t, i = world.txns, world.items
    inv1 = i["inv1"]
    with store.unit_of_work(world.workspace_id, PREPARER) as uow:
        partial = uow.reviews.create_manual_proposal(proposal(t["t2"], [(inv1, "800.00")]), False)
    _approve(store, world, partial.proposal_uuid)
    assert _effective_open(store, world, inv1.item_id) == "400.00"
    clock.advance(minutes=5)
    # A source refresh from before the payment is posted still shows 1,200 open: not reflected.
    stale_copy = replace(inv1, memo="touched")
    stale_copy = replace(stale_copy, version=digest(replace(stale_copy, version=""))[:16])
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        uow.sources.upsert_items([stale_copy])
    assert _effective_open(store, world, inv1.item_id) == "400.00"
    clock.advance(minutes=5)
    with store.unit_of_work(world.workspace_id, APPROVER_1) as uow:
        uow.exports.mark_posted_manually(partial.proposal_uuid, "keyed into QuickBooks")
        record = uow.reviews.get_proposal(partial.proposal_uuid)
        assert record is not None and record.state is ProposalState.POSTED
    assert _effective_open(store, world, inv1.item_id) == "400.00"  # source not refreshed yet
    clock.advance(minutes=5)
    reflected = replace(inv1, open_amount=money("400.00"))
    reflected = replace(reflected, version=digest(replace(reflected, version=""))[:16])
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        uow.sources.upsert_items([reflected])
    assert _effective_open(store, world, inv1.item_id) == "400.00"  # not double-counted


def _source_version(store: PostgresStore, world: World, item, open_amount: str, memo: str):  # type: ignore[no-untyped-def]
    """Import a new version of ``item`` (as a re-exported file would) with this open balance."""
    copy = replace(item, open_amount=money(open_amount), memo=memo)
    copy = replace(copy, version=digest(replace(copy, version=""))[:16])
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        uow.sources.upsert_items([copy])
    return copy


def _post(store: PostgresStore, world: World, proposal_uuid: str) -> None:
    with store.unit_of_work(world.workspace_id, APPROVER_1) as uow:
        uow.exports.mark_posted_manually(proposal_uuid, "keyed into the accounting system")


def test_a_new_source_version_without_the_reduction_is_not_reflection(
    seed: Seed, store: PostgresStore, world: World, clock: FixedClock
) -> None:
    # The file workflow: an AR export taken before the payment was keyed in, imported after the
    # posting mark, differing only in an unrelated field. It must not release the allocation.
    t, i = world.txns, world.items
    inv1 = i["inv1"]
    with store.unit_of_work(world.workspace_id, PREPARER) as uow:
        partial = uow.reviews.create_manual_proposal(proposal(t["t2"], [(inv1, "800.00")]), False)
    _approve(store, world, partial.proposal_uuid)
    clock.advance(minutes=5)
    _post(store, world, partial.proposal_uuid)
    clock.advance(minutes=5)
    _source_version(store, world, inv1, "1200.00", "due date moved")
    assert _effective_open(store, world, inv1.item_id) == "400.00"
    clock.advance(minutes=5)
    _source_version(store, world, inv1, "400.00", "payment applied")
    assert _effective_open(store, world, inv1.item_id) == "400.00"
    # Once shown, the reduction stays attributed: a later edit raising the balance in the
    # source is the source's own correction.
    clock.advance(minutes=5)
    _source_version(store, world, inv1, "450.00", "late fee added")
    assert _effective_open(store, world, inv1.item_id) == "450.00"


def test_posted_allocations_on_one_item_are_released_cumulatively(
    seed: Seed, store: PostgresStore, world: World, clock: FixedClock
) -> None:
    t, i = world.txns, world.items
    inv1 = i["inv1"]
    with store.unit_of_work(world.workspace_id, PREPARER) as uow:
        first = uow.reviews.create_manual_proposal(proposal(t["t2"], [(inv1, "800.00")]), False)
        second = uow.reviews.create_manual_proposal(proposal(t["t4"], [(inv1, "295.00")]), False)
    _approve(store, world, first.proposal_uuid)
    _approve(store, world, second.proposal_uuid)
    assert _effective_open(store, world, inv1.item_id) == "105.00"
    clock.advance(minutes=5)
    _post(store, world, first.proposal_uuid)
    clock.advance(minutes=5)
    _post(store, world, second.proposal_uuid)
    clock.advance(minutes=5)
    # The source shows the first payment only. Judged one allocation at a time against the
    # balance at its own posting (1,200), the 295.00 would look reflected too (400 <= 905) and
    # the item would offer 400.00 again: 295.00 could be allocated twice.
    _source_version(store, world, inv1, "400.00", "first payment applied")
    assert _effective_open(store, world, inv1.item_id) == "105.00"
    clock.advance(minutes=5)
    _source_version(store, world, inv1, "105.00", "second payment applied")
    assert _effective_open(store, world, inv1.item_id) == "105.00"


def test_manual_proposal_validation(store: PostgresStore, world: World) -> None:
    t, i = world.txns, world.items
    with (
        pytest.raises(InputError, match="balance identity"),
        store.unit_of_work(world.workspace_id, PREPARER) as uow,
    ):
        uow.reviews.create_manual_proposal(proposal(t["t1"], [(i["inv1"], "1000.00")]), False)
    with pytest.raises(NotFound), store.unit_of_work(world.workspace_id, PREPARER) as uow:
        uow.reviews.create_manual_proposal(
            replace(proposal(t["t1"], [(i["inv1"], "1200.00")]), txn_id="txn_missing"), False
        )
    with store.unit_of_work(world.workspace_id, PREPARER) as uow:
        made = uow.reviews.create_manual_proposal(proposal(t["t1"], [(i["inv1"], "1200.00")]), True)
        assert made.manual and made.run_id == "" and made.requires_two_approvals
        (event,) = uow.events.list(event_type=EventType.MANUAL_MATCH_CREATED.value)
        assert event.actor_subject == PREPARER.subject


def test_mark_stale(seed: Seed, store: PostgresStore, world: World) -> None:
    t, i = world.txns, world.items
    _, ids = seed.persist(world, lambda _: [proposal(t["t1"], [(i["inv1"], "1200.00")])])
    p = ids[t["t1"].txn_id]
    with store.unit_of_work(world.workspace_id, APPROVER_1) as uow:
        uow.reviews.mark_stale(p, "transaction changed at source")
        uow.reviews.mark_stale(p, "again")  # idempotent
        record = uow.reviews.get_proposal(p)
        assert record is not None and record.state is ProposalState.STALE
        assert len(uow.events.list(event_type=EventType.PROPOSAL_STALE.value)) == 1
        assert uow.reviews.list_proposals(ProposalFilter()) == []


def test_exceptions(seed: Seed, store: PostgresStore, world: World) -> None:
    t = world.txns
    unmatched = exception_case(ExceptionKind.UNMATCHED_TRANSACTION, [t["t3"].txn_id])
    run_id, _ = seed.persist(world, lambda _: [], [unmatched])
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        (record,) = uow.reviews.list_exceptions(run_id=run_id)
        assert uow.reviews.get_exception(record.exception_uuid) == record
        assert uow.reviews.list_exceptions(run_id="00000000-0000-4000-8000-000000000009") == []
        resolved = uow.reviews.resolve_exception(
            record.exception_uuid, ExceptionResolution.NOT_A_MATCH, "owner transfer"
        )
        assert resolved.state is ExceptionState.RESOLVED
        assert resolved.resolved_by == ADMIN.subject
        with pytest.raises(ConflictError):
            uow.reviews.resolve_exception(record.exception_uuid, ExceptionResolution.DEFERRED, None)
        with pytest.raises(NotFound):
            uow.reviews.resolve_exception("nope", ExceptionResolution.DEFERRED, None)
        assert uow.reviews.list_exceptions() == []
        assert len(uow.events.list(event_type=EventType.EXCEPTION_RESOLVED.value)) == 1


def test_period_locks(store: PostgresStore, world: World) -> None:
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        uow.reviews.lock_period(PeriodLock(date(2026, 2, 28)))
        uow.reviews.lock_period(PeriodLock(date(2026, 2, 28)))
        with pytest.raises(NotFound):
            uow.reviews.lock_period(PeriodLock(date(2026, 2, 28), "acct_missing"))
        assert list(uow.reviews.period_locks()) == [PeriodLock(date(2026, 2, 28))]
        assert len(uow.events.list(event_type=EventType.PERIOD_LOCKED.value)) >= 1
