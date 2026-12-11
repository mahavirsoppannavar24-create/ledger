"""Approval rules: segregation of duties, four-eyes, staleness, alias learning, manual matches."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from app.support import (
    ADMIN,
    APPROVER_A,
    APPROVER_B,
    POSTER,
    PREPARER,
    PREPARER_APPROVER,
    VIEWER,
    World,
    make_world,
    payer_normalizer_overrides,
)
from ledger.app import review, runs, worker
from ledger.app.review import ManualAdjustment, ManualAllocation
from ledger.contracts.store import (
    EventType,
    ExceptionRecord,
    ExceptionResolution,
    ExceptionState,
    LockedProposal,
    ProposalFilter,
    ProposalState,
    RunScope,
)
from ledger.domain import (
    AdjustmentKind,
    AliasSource,
    BankTransaction,
    ExceptionCase,
    ExceptionKind,
    Explanation,
    OpenItem,
    PaymentTerms,
    PeriodLock,
    TxnStatus,
)
from ledger.errors import (
    ConflictError,
    InputError,
    NotFound,
    PermissionDenied,
    StaleProposalError,
)
from ledger.money import Money
from testkit.builders import BASE_DATE, item, txn


def test_viewer_and_poster_cannot_approve() -> None:
    w = make_world()
    t, i = w.seed_sources()
    record = w.add_proposal(t, [i])
    for actor in (VIEWER, POSTER, PREPARER, ADMIN):
        with pytest.raises(PermissionDenied):
            review.approve(w.c, actor, w.workspace_id, record.proposal_uuid)
    assert w.store.ws(w.workspace_id).proposals[record.proposal_uuid].state is ProposalState.OPEN


def test_run_requester_cannot_approve_its_proposals() -> None:
    w = make_world()
    t, i = w.seed_sources()
    record = w.add_proposal(t, [i], run_id=w.add_run(requested_by=PREPARER_APPROVER.subject))
    with pytest.raises(PermissionDenied) as err:
        review.approve(w.c, PREPARER_APPROVER, w.workspace_id, record.proposal_uuid)
    assert err.value.details["reason"] == "segregation_of_duties"


def test_manual_match_preparer_cannot_approve_and_unknown_preparer_fails_safe() -> None:
    w = make_world()
    t, i = w.seed_sources()
    own = w.add_proposal(t, [i], manual_by=PREPARER_APPROVER.subject)
    with pytest.raises(PermissionDenied):
        review.approve(w.c, PREPARER_APPROVER, w.workspace_id, own.proposal_uuid)

    anonymous = w.add_proposal(t, [i])
    anonymous = replace(anonymous, manual=True, run_id="")
    w.store.ws(w.workspace_id).proposals[anonymous.proposal_uuid] = anonymous
    with pytest.raises(PermissionDenied) as err:
        review.approve(w.c, APPROVER_A, w.workspace_id, anonymous.proposal_uuid)
    assert err.value.details["reason"] == "preparer_unknown"


def test_single_approval_below_threshold_applies_allocations() -> None:
    w = make_world()
    t, i = w.seed_sources(amount="1000.00")
    record = w.add_proposal(t, [i])
    assert not record.requires_two_approvals
    outcome = review.approve(w.c, APPROVER_A, w.workspace_id, record.proposal_uuid, reason="ok")
    assert outcome.final and outcome.stage == 1
    assert outcome.record.state is ProposalState.APPROVED
    ws = w.store.ws(w.workspace_id)
    assert t.txn_id in ws.approved_txns
    assert ws.allocated[i.item_id] == i.open_amount.minor


def test_four_eyes_needs_two_distinct_approvers() -> None:
    w = make_world()
    t, i = w.seed_sources(amount="25000.00")
    record = w.add_proposal(t, [i])
    assert record.requires_two_approvals

    first = review.approve(w.c, APPROVER_A, w.workspace_id, record.proposal_uuid)
    assert (first.stage, first.final) == (1, False)
    assert first.record.state is ProposalState.PARTIALLY_APPROVED
    assert t.txn_id not in w.store.ws(w.workspace_id).approved_txns

    with pytest.raises(PermissionDenied) as err:
        review.approve(w.c, APPROVER_A, w.workspace_id, record.proposal_uuid)
    assert err.value.details["reason"] == "four_eyes_same_approver"

    second = review.approve(w.c, APPROVER_B, w.workspace_id, record.proposal_uuid)
    assert (second.stage, second.final) == (2, True)
    assert second.record.state is ProposalState.APPROVED
    assert {d.actor_subject for d in second.record.decisions} == {
        APPROVER_A.subject,
        APPROVER_B.subject,
    }


def test_decided_proposal_cannot_be_approved_again() -> None:
    w = make_world()
    t, i = w.seed_sources()
    record = w.add_proposal(t, [i])
    review.reject(w.c, APPROVER_A, w.workspace_id, record.proposal_uuid, reason="wrong item")
    with pytest.raises(ConflictError):
        review.approve(w.c, APPROVER_B, w.workspace_id, record.proposal_uuid)


def test_reject_requires_reason_and_preparer_may_reject() -> None:
    w = make_world()
    t, i = w.seed_sources()
    record = w.add_proposal(t, [i])
    with pytest.raises(InputError):
        review.reject(w.c, PREPARER, w.workspace_id, record.proposal_uuid, reason="  ")
    rejected = review.reject(w.c, PREPARER, w.workspace_id, record.proposal_uuid, reason="dup")
    assert rejected.state is ProposalState.REJECTED
    with pytest.raises(PermissionDenied):
        review.reject(w.c, VIEWER, w.workspace_id, record.proposal_uuid, reason="x")


# -- staleness --------------------------------------------------------------------------------


def _locked(w, t, i):  # type: ignore[no-untyped-def]
    record = w.add_proposal(t, [i])
    return LockedProposal(
        record=record,
        current_txn=t,
        current_items={i.item_id: i},
        txn_already_allocated=False,
        period_locks=(),
    )


def test_fresh_proposal_has_no_staleness_reasons() -> None:
    w = make_world()
    t, i = w.seed_sources()
    assert review.staleness_reasons(_locked(w, t, i)) == ()


@pytest.mark.parametrize(
    ("cause", "fragment"),
    [
        ("txn_removed", "removed at the source"),
        ("txn_status_removed", "removed at the source"),
        ("txn_changed", "changed since the proposal"),
        ("period_locked", "locked through"),
        ("account_period_locked", "locked through"),
        ("already_allocated", "already allocated"),
        ("item_missing", "no longer exists"),
        ("item_changed", "changed since the proposal"),
        ("item_currency", "is now in EUR"),
        ("item_open_below", "below the allocation"),
    ],
)
def test_each_staleness_cause_is_reported(cause: str, fragment: str) -> None:
    w = make_world()
    t, i = w.seed_sources()
    locked = _locked(w, t, i)
    if cause == "txn_removed":
        locked = replace(locked, current_txn=None)
    elif cause == "txn_status_removed":
        locked = replace(locked, current_txn=replace(t, status=TxnStatus.REMOVED))
    elif cause == "txn_changed":
        locked = replace(locked, current_txn=replace(t, version="v2"))
    elif cause == "period_locked":
        locked = replace(locked, period_locks=(PeriodLock(t.booked_date),))
    elif cause == "account_period_locked":
        locked = replace(locked, period_locks=(PeriodLock(t.booked_date, t.account_id),))
    elif cause == "already_allocated":
        locked = replace(locked, txn_already_allocated=True)
    elif cause == "item_missing":
        locked = replace(locked, current_items={})
    elif cause == "item_changed":
        locked = replace(locked, current_items={i.item_id: replace(i, version="v2")})
    elif cause == "item_currency":
        moved = replace(i, open_amount=Money(i.open_amount.minor, "EUR"))
        locked = replace(locked, current_items={i.item_id: moved})
    elif cause == "item_open_below":
        lower = replace(i, open_amount=Money(i.open_amount.minor - 1, "USD"))
        locked = replace(locked, current_items={i.item_id: lower})
    reasons = review.staleness_reasons(locked)
    assert len(reasons) == 1
    assert fragment in reasons[0]


def test_lock_on_another_account_or_earlier_date_is_not_stale() -> None:
    w = make_world()
    t, i = w.seed_sources()
    locked = replace(
        _locked(w, t, i),
        period_locks=(
            PeriodLock(t.booked_date, "other-account"),
            PeriodLock(date(2020, 1, 1)),
        ),
    )
    assert review.staleness_reasons(locked) == ()


def test_stale_approval_marks_proposal_stale_and_commits_it() -> None:
    w = make_world()
    t, i = w.seed_sources()
    record = w.add_proposal(t, [i])
    ws = w.store.ws(w.workspace_id)
    ws.txns[t.txn_id] = replace(t, version="changed-at-source")
    with pytest.raises(StaleProposalError) as err:
        review.approve(w.c, APPROVER_A, w.workspace_id, record.proposal_uuid)
    assert "changed since" in err.value.details["reasons"][0]
    assert ws.proposals[record.proposal_uuid].state is ProposalState.STALE
    assert t.txn_id not in ws.approved_txns
    assert [e.event_type for e in ws.events][-1] == EventType.PROPOSAL_STALE.value


def test_second_proposal_for_an_allocated_transaction_goes_stale() -> None:
    w = make_world()
    t, i = w.seed_sources()
    first = w.add_proposal(t, [i])
    second = w.add_proposal(t, [i])
    review.approve(w.c, APPROVER_A, w.workspace_id, first.proposal_uuid)
    with pytest.raises(StaleProposalError) as err:
        review.approve(w.c, APPROVER_A, w.workspace_id, second.proposal_uuid)
    reasons = " ".join(err.value.details["reasons"])
    assert "already allocated" in reasons
    assert "below the allocation" in reasons


# -- alias learning ---------------------------------------------------------------------------


def test_final_approval_learns_the_payer_alias_with_event_provenance() -> None:
    w = make_world(engine_overrides=payer_normalizer_overrides())
    t, i = w.seed_sources(payer="Acme Corporation Ltd")
    record = w.add_proposal(t, [i])
    outcome = review.approve(w.c, APPROVER_A, w.workspace_id, record.proposal_uuid)
    alias = outcome.learned_alias
    assert alias is not None
    assert alias.text == "ACME CORPORATION LTD"
    assert alias.counterparty_id == w.party.counterparty_id
    assert alias.source is AliasSource.LEARNED
    ws = w.store.ws(w.workspace_id)
    decided = [e for e in ws.events if e.event_type == EventType.PROPOSAL_DECIDED.value][-1]
    assert alias.provenance == f"event:{w.workspace_id}/{decided.seq}"
    assert alias in ws.aliases


def test_no_alias_without_payer_name_or_before_final_approval() -> None:
    w = make_world(engine_overrides=payer_normalizer_overrides())
    t, i = w.seed_sources(payer=None)
    record = w.add_proposal(t, [i])
    assert (
        review.approve(w.c, APPROVER_A, w.workspace_id, record.proposal_uuid).learned_alias is None
    )

    w2 = make_world(engine_overrides=payer_normalizer_overrides())
    t2, i2 = w2.seed_sources(amount="25000.00")
    big = w2.add_proposal(t2, [i2])
    partial = review.approve(w2.c, APPROVER_A, w2.workspace_id, big.proposal_uuid)
    assert partial.learned_alias is None
    assert w2.store.ws(w2.workspace_id).aliases == []


# -- manual matches ---------------------------------------------------------------------------


def test_manual_match_is_validated_and_enters_review() -> None:
    w = make_world()
    t, i = w.seed_sources(amount="1000.00")
    record = review.create_manual_match(
        w.c,
        PREPARER,
        w.workspace_id,
        txn_id=t.txn_id,
        allocations=[ManualAllocation(i.item_id, i.open_amount)],
        note="customer called",
    )
    assert record.manual
    assert record.state is ProposalState.OPEN
    assert f"prepared_by:{PREPARER.subject}" in record.proposal.flags
    # The preparer is recorded, so the separation rule holds for manual matches too.
    approved = review.approve(w.c, APPROVER_A, w.workspace_id, record.proposal_uuid)
    assert approved.final


def test_manual_match_that_does_not_balance_is_rejected() -> None:
    w = make_world()
    t, i = w.seed_sources(amount="1000.00")
    with pytest.raises(InputError):
        review.create_manual_match(
            w.c,
            PREPARER,
            w.workspace_id,
            txn_id=t.txn_id,
            allocations=[ManualAllocation(i.item_id, Money(50_000, "USD"))],
        )
    assert not w.store.ws(w.workspace_id).proposals


def test_manual_match_requires_preparer_and_known_transaction() -> None:
    w = make_world()
    t, i = w.seed_sources()
    with pytest.raises(PermissionDenied):
        review.create_manual_match(
            w.c,
            APPROVER_A,
            w.workspace_id,
            txn_id=t.txn_id,
            allocations=[ManualAllocation(i.item_id, i.open_amount)],
        )
    with pytest.raises(NotFound):
        review.create_manual_match(
            w.c,
            PREPARER,
            w.workspace_id,
            txn_id="txn_missing",
            allocations=[ManualAllocation(i.item_id, i.open_amount)],
        )


# -- item-level adjustments: one meaning on the manual and the engine path ---------------------
#
# An allocation is the item value cleared *including* any adjustment taken on that item (the
# engine's decomposition and the balance identity). A 1000.00 invoice paid with 997.00 and a
# 3.00 write-off is allocated 1000.00; allocating 997.00 would leave 3.00 open on an item
# reported as settled.

TWO_TEN_NET_30 = PaymentTerms(Decimal("0.02"), 10, 30)


def _seed_payment(
    w: World,
    *,
    received: str,
    invoice: str = "1000.00",
    booked: int = 0,
    terms: PaymentTerms | None = None,
    description: str = "ACH DEPOSIT ACME",
) -> tuple[BankTransaction, OpenItem]:
    seeded_txn, seeded_item = w.seed_sources(amount=invoice)
    ws = w.store.ws(w.workspace_id)
    del ws.txns[seeded_txn.txn_id]
    del ws.items[seeded_item.item_id]
    t = txn(
        received,
        description,
        booked=booked,
        counterparty_name="ACME CORPORATION",
        account_id=seeded_txn.account_id,
    )
    i = item(w.party, invoice, doc_number="INV-1001", terms=terms)
    ws.txns[t.txn_id] = t
    ws.items[i.item_id] = i
    return t, i


def _effective_open(w: World, item_id: str) -> int:
    with w.store.unit_of_work(w.workspace_id, VIEWER) as uow:
        current = uow.runs.load_engine_input(RunScope(account_ids=(), as_of=BASE_DATE))
    return next((i.open_amount.minor for i in current.items if i.item_id == item_id), 0)


def _approve_fully(w: World, proposal_uuid: str) -> None:
    first = review.approve(w.c, APPROVER_A, w.workspace_id, proposal_uuid)
    if not first.final:
        assert review.approve(w.c, APPROVER_B, w.workspace_id, proposal_uuid).final


def test_manual_write_off_on_an_item_allocates_the_whole_open_balance() -> None:
    w = make_world()
    t, i = _seed_payment(w, received="997.00")
    writeoff = ManualAdjustment("short-pay-writeoff", Money(300, "USD"), item_id=i.item_id)
    record = review.create_manual_match(
        w.c,
        PREPARER,
        w.workspace_id,
        txn_id=t.txn_id,
        allocations=[ManualAllocation(i.item_id, Money(100_000, "USD"))],
        adjustments=[writeoff],
    )
    (allocation,) = record.proposal.allocations
    assert (allocation.amount.minor, allocation.settles_item) == (100_000, True)
    assert [(a.kind, a.amount.minor) for a in record.proposal.adjustments] == [
        (AdjustmentKind.SHORT_PAY_WRITEOFF, 300)
    ]
    _approve_fully(w, record.proposal_uuid)
    assert _effective_open(w, i.item_id) == 0


def test_manual_item_adjustment_cannot_explain_part_of_the_shortfall() -> None:
    """The reported defect: 997.00 allocated + a 3.00 item write-off was accepted as settling a
    1000.00 invoice paid with 994.00, leaving 3.00 open behind a 'settled' flag."""
    w = make_world()
    t, i = _seed_payment(w, received="994.00")
    with pytest.raises(InputError, match="allocate its whole"):
        review.create_manual_match(
            w.c,
            PREPARER,
            w.workspace_id,
            txn_id=t.txn_id,
            allocations=[ManualAllocation(i.item_id, Money(99_700, "USD"))],
            adjustments=[
                ManualAdjustment("short-pay-writeoff", Money(300, "USD"), item_id=i.item_id)
            ],
        )
    assert not w.store.ws(w.workspace_id).proposals


def test_manual_early_payment_discount_allocates_the_invoice_amount() -> None:
    w = make_world()
    t, i = _seed_payment(w, received="980.00", booked=-24, terms=TWO_TEN_NET_30)
    discount = ManualAdjustment("early-payment-discount", Money(2_000, "USD"), item_id=i.item_id)
    with pytest.raises(InputError):
        review.create_manual_match(
            w.c,
            PREPARER,
            w.workspace_id,
            txn_id=t.txn_id,
            allocations=[ManualAllocation(i.item_id, Money(98_000, "USD"))],
            adjustments=[discount],
        )
    record = review.create_manual_match(
        w.c,
        PREPARER,
        w.workspace_id,
        txn_id=t.txn_id,
        allocations=[ManualAllocation(i.item_id, Money(100_000, "USD"))],
        adjustments=[discount],
    )
    assert record.proposal.allocations[0].settles_item
    _approve_fully(w, record.proposal_uuid)
    assert _effective_open(w, i.item_id) == 0


def test_engine_discount_proposal_has_the_same_allocation_semantics() -> None:
    w = make_world()
    t, i = _seed_payment(
        w,
        received="980.00",
        booked=-24,
        terms=TWO_TEN_NET_30,
        description="ACH CREDIT ACME CORP INV-1001",
    )
    run = runs.request_run(w.c, PREPARER, w.workspace_id)
    assert worker.process_one(w.c, owner="w1")
    (record,) = review.list_proposals(
        w.c, VIEWER, w.workspace_id, ProposalFilter(run_id=run.run_id)
    )
    proposal = record.proposal
    assert proposal.txn_id == t.txn_id
    (allocation,) = proposal.allocations
    (discount,) = proposal.adjustments
    assert (allocation.amount.minor, allocation.settles_item) == (100_000, True)
    assert (discount.kind, discount.amount.minor, discount.item_id) == (
        AdjustmentKind.EARLY_PAYMENT_DISCOUNT,
        2_000,
        i.item_id,
    )
    _approve_fully(w, record.proposal_uuid)
    assert _effective_open(w, i.item_id) == 0


# -- exceptions and period locks --------------------------------------------------------------


def test_resolve_exception_needs_note_unless_deferred() -> None:
    w = make_world()
    case = ExceptionCase(
        exception_id="exc-1",
        kind=ExceptionKind.AMBIGUOUS_MATCH,
        txn_ids=("t",),
        item_ids=(),
        explanation=Explanation(headline="two candidates", terms=()),
    )
    ws = w.store.ws(w.workspace_id)
    for key in ("e1", "e2"):
        ws.exceptions[key] = ExceptionRecord(key, "run", case, ExceptionState.OPEN, w.clock.now())
    with pytest.raises(InputError):
        review.resolve_exception(
            w.c,
            PREPARER,
            w.workspace_id,
            "e1",
            resolution=ExceptionResolution.NOT_A_MATCH,
            note=None,
        )
    deferred = review.resolve_exception(
        w.c, PREPARER, w.workspace_id, "e2", resolution=ExceptionResolution.DEFERRED, note=None
    )
    assert deferred.state is ExceptionState.RESOLVED
    assert deferred.resolved_by == PREPARER.subject


def test_period_lock_is_admin_only_and_rejects_future_dates() -> None:
    w = make_world()
    with pytest.raises(PermissionDenied):
        review.lock_period(w.c, APPROVER_A, w.workspace_id, locked_through=BASE_DATE)
    with pytest.raises(InputError):
        review.lock_period(w.c, ADMIN, w.workspace_id, locked_through=date(2030, 1, 1))
    lock = review.lock_period(w.c, ADMIN, w.workspace_id, locked_through=BASE_DATE)
    assert review.list_period_locks(w.c, VIEWER, w.workspace_id) == [lock]
