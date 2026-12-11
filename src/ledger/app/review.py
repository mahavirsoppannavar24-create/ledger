"""Review: approvals, rejections, manual matches, exceptions and period locks.

Approval runs under row locks taken by ``lock_for_decision`` (proposal,
transaction, items, in id order), so two approvals of overlapping proposals serialise and the
second one sees the first one's effects. Checks, in order:

1. role ``approver`` (before any transaction is opened);
2. state is OPEN or PARTIALLY_APPROVED;
3. segregation of duties: the run requester or manual-match preparer cannot approve when the
   rule set separates the duties; a second approval must come from a different subject
   (also enforced by a unique index in the database);
4. staleness: the transaction changed or disappeared, an item changed or disappeared, an item's
   effective open balance is below its allocation, the transaction is already allocated, or the
   booking date is period-locked. A stale proposal is marked STALE in a committed transaction
   and the caller gets 409; it can never be approved later;
5. four-eyes: the first approval of a proposal that requires two moves it to
   PARTIALLY_APPROVED; the second (different subject) to APPROVED.

On APPROVED the allocations are applied (deferred database constraints reject double
allocation and over-allocation at commit) and the payer name is learned as an alias of the
item counterparty, citing the decision event.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Final

from ledger.app.authz import Permission, require
from ledger.app.common import active_ruleset, engine_normalizer, load_ruleset
from ledger.app.container import AppContainer
from ledger.canonical import content_id
from ledger.config.ruleset import ApprovalRules, Ruleset
from ledger.contracts.engine import PipelineOptions
from ledger.contracts.store import (
    DecisionKind,
    EventType,
    ExceptionRecord,
    ExceptionResolution,
    ExceptionState,
    LockedProposal,
    ProposalFilter,
    ProposalRecord,
    ProposalState,
    RunScope,
    UnitOfWork,
    requires_two_approvals,
)
from ledger.domain import (
    Actor,
    Adjustment,
    Alias,
    AliasSource,
    Allocation,
    Direction,
    Explanation,
    OpenItem,
    PatternKind,
    PeriodLock,
    Proposal,
    ScoreTerm,
    TxnStatus,
    adjustment_sign,
)
from ledger.engine.registry import build_stages
from ledger.errors import (
    ConflictError,
    DefectError,
    InputError,
    NotFound,
    PermissionDenied,
    StaleProposalError,
)
from ledger.money import Money

log = logging.getLogger("ledger.app.review")

MANUAL_FLAG: Final = "manual"
PREPARED_BY_PREFIX: Final = "prepared_by:"
RULESET_PREFIX: Final = "ruleset:"
MAX_REASON_LENGTH: Final = 2000
DECIDABLE: Final = frozenset({ProposalState.OPEN, ProposalState.PARTIALLY_APPROVED})


# ============================================================================================
# Queries
# ============================================================================================


def list_proposals(
    c: AppContainer, actor: Actor, workspace_id: str, flt: ProposalFilter
) -> Sequence[ProposalRecord]:
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        return list(uow.reviews.list_proposals(flt))


def get_proposal(
    c: AppContainer, actor: Actor, workspace_id: str, proposal_uuid: str
) -> ProposalRecord:
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        record = uow.reviews.get_proposal(proposal_uuid)
    if record is None:
        raise NotFound(f"proposal {proposal_uuid} not found")
    return record


# ============================================================================================
# Staleness and segregation of duties
# ============================================================================================


def _locked_by(txn_account: str, booked: date, locks: Sequence[PeriodLock]) -> PeriodLock | None:
    for lock in locks:
        if (lock.account_id is None or lock.account_id == txn_account) and (
            booked <= lock.locked_through
        ):
            return lock
    return None


def staleness_reasons(locked: LockedProposal) -> tuple[str, ...]:
    """Every reason the proposal can no longer be approved as computed (empty = fresh)."""
    proposal = locked.record.proposal
    reasons: list[str] = []
    txn = locked.current_txn
    if txn is None or txn.status is TxnStatus.REMOVED:
        reasons.append(f"transaction {proposal.txn_id} was removed at the source")
    else:
        if txn.version != proposal.txn_version:
            reasons.append(
                f"transaction {proposal.txn_id} changed since the proposal was computed "
                f"(version {proposal.txn_version} -> {txn.version})"
            )
        lock = _locked_by(txn.account_id, txn.booked_date, locked.period_locks)
        if lock is not None:
            reasons.append(
                f"booking date {txn.booked_date.isoformat()} is in a period locked through "
                f"{lock.locked_through.isoformat()}"
            )
    if locked.txn_already_allocated:
        reasons.append(f"transaction {proposal.txn_id} is already allocated by an approval")
    for allocation in proposal.allocations:
        item = locked.current_items.get(allocation.item_id)
        if item is None:
            reasons.append(f"item {allocation.item_id} no longer exists")
            continue
        if item.version != allocation.item_version:
            reasons.append(
                f"item {allocation.item_id} changed since the proposal was computed "
                f"(version {allocation.item_version} -> {item.version})"
            )
        if item.open_amount.currency != allocation.amount.currency:
            reasons.append(f"item {allocation.item_id} is now in {item.open_amount.currency}")
        elif item.open_amount < allocation.amount:
            reasons.append(
                f"item {allocation.item_id} effective open balance {item.open_amount} is below "
                f"the allocation {allocation.amount}"
            )
    return tuple(reasons)


def _flag_value(proposal: Proposal, prefix: str) -> str | None:
    for flag in proposal.flags:
        if flag.startswith(prefix):
            return flag[len(prefix) :]
    return None


def _approval_context(uow: UnitOfWork, record: ProposalRecord) -> tuple[Ruleset, str | None]:
    """(rule set the proposal was produced under, subject who prepared it)."""
    if record.manual:
        ruleset_id = _flag_value(record.proposal, RULESET_PREFIX)
        ruleset = load_ruleset(uow, ruleset_id) if ruleset_id else active_ruleset(uow)
        return ruleset, _flag_value(record.proposal, PREPARED_BY_PREFIX)
    run = uow.runs.get(record.run_id)
    if run is None:
        raise DefectError(f"proposal {record.proposal_uuid} references missing run {record.run_id}")
    return load_ruleset(uow, run.ruleset_id), run.requested_by


def _check_separation(
    actor: Actor, record: ProposalRecord, rules: ApprovalRules, preparer: str | None
) -> None:
    if rules.separate_preparer_and_approver:
        if preparer is None:
            # Fail safe: if we cannot establish who prepared it we cannot prove separation.
            raise PermissionDenied(
                "the preparer of this proposal cannot be established; approval refused",
                details={"reason": "preparer_unknown"},
            )
        if preparer == actor.subject:
            raise PermissionDenied(
                "the person who requested the run or prepared the match cannot approve it",
                details={"reason": "segregation_of_duties"},
            )
    approvers = {d.actor_subject for d in record.decisions if d.kind is DecisionKind.APPROVE}
    if actor.subject in approvers:
        raise PermissionDenied(
            "you have already approved this proposal; a second approver is required",
            details={"reason": "four_eyes_same_approver"},
        )


# ============================================================================================
# Decisions
# ============================================================================================


@dataclass(frozen=True, slots=True)
class ApprovalOutcome:
    record: ProposalRecord
    stage: int
    final: bool  # True when the proposal reached APPROVED
    learned_alias: Alias | None


def _clean_reason(reason: str | None, *, required: bool) -> str | None:
    text = (reason or "").strip()
    if required and not text:
        raise InputError("a reason is required")
    if len(text) > MAX_REASON_LENGTH:
        raise InputError(f"reason exceeds {MAX_REASON_LENGTH} characters")
    return text or None


def approve(
    c: AppContainer,
    actor: Actor,
    workspace_id: str,
    proposal_uuid: str,
    *,
    reason: str | None = None,
) -> ApprovalOutcome:
    require(actor, Permission.APPROVE)
    note = _clean_reason(reason, required=False)
    stale: tuple[str, ...] = ()
    outcome: ApprovalOutcome | None = None
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        locked = uow.reviews.lock_for_decision(proposal_uuid)
        record = locked.record
        if record.state not in DECIDABLE:
            raise ConflictError(
                f"proposal is {record.state.value}; only open or partially approved proposals "
                "can be approved",
                details={"state": record.state.value},
            )
        ruleset, preparer = _approval_context(uow, record)
        _check_separation(actor, record, ruleset.approval, preparer)
        stale = staleness_reasons(locked)
        if stale:
            uow.reviews.mark_stale(proposal_uuid, "; ".join(stale))
        else:
            approvals = sum(1 for d in record.decisions if d.kind is DecisionKind.APPROVE)
            stage = approvals + 1
            final = not record.requires_two_approvals or stage >= 2
            new_state = ProposalState.APPROVED if final else ProposalState.PARTIALLY_APPROVED
            updated = uow.reviews.record_decision(
                proposal_uuid, DecisionKind.APPROVE, stage, note, new_state
            )
            learned: Alias | None = None
            if final:
                uow.reviews.apply_allocations(proposal_uuid)
                learned = _learn_alias(c, uow, ruleset, locked, updated)
            outcome = ApprovalOutcome(updated, stage, final, learned)
    if stale:
        # Raised after the commit so the STALE transition is persisted.
        raise StaleProposalError(
            "proposal is stale and was withdrawn from review: " + "; ".join(stale),
            details={"reasons": list(stale)},
        )
    if outcome is None:
        raise DefectError("approval finished without an outcome")
    return outcome


def reject(
    c: AppContainer,
    actor: Actor,
    workspace_id: str,
    proposal_uuid: str,
    *,
    reason: str,
) -> ProposalRecord:
    require(actor, Permission.REJECT)
    note = _clean_reason(reason, required=True)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        locked = uow.reviews.lock_for_decision(proposal_uuid)
        record = locked.record
        if record.state not in DECIDABLE:
            raise ConflictError(
                f"proposal is {record.state.value}; only open or partially approved proposals "
                "can be rejected",
                details={"state": record.state.value},
            )
        approvals = sum(1 for d in record.decisions if d.kind is DecisionKind.APPROVE)
        return uow.reviews.record_decision(
            proposal_uuid, DecisionKind.REJECT, min(approvals + 1, 2), note, ProposalState.REJECTED
        )


# ============================================================================================
# Alias learning
# ============================================================================================


def _decision_provenance(uow: UnitOfWork, record: ProposalRecord) -> str:
    events = uow.events.list(
        event_type=EventType.PROPOSAL_DECIDED.value, subject_id=record.proposal_uuid, limit=100
    )
    if events:
        latest = max(events, key=lambda e: e.seq)
        return f"event:{latest.workspace_id}/{latest.seq}"
    decision = record.decisions[-1] if record.decisions else None
    return f"decision:{decision.decision_id}" if decision else f"proposal:{record.proposal_uuid}"


def _learn_alias(
    c: AppContainer,
    uow: UnitOfWork,
    ruleset: Ruleset,
    locked: LockedProposal,
    record: ProposalRecord,
) -> Alias | None:
    txn = locked.current_txn
    if txn is None:
        return None
    parties = {
        locked.current_items[a.item_id].counterparty_id
        for a in record.proposal.allocations
        if a.item_id in locked.current_items
    }
    if len(parties) != 1:
        # A payment settling items of several counterparties says nothing about whose name
        # the payer text is.
        return None
    normalized = engine_normalizer(ruleset, c.engine_overrides).normalize_transactions([txn], [])
    if len(normalized) != 1:
        raise DefectError("normalizer must return one result per transaction")
    payer = normalized[0].payer_name
    if not payer:
        return None
    alias = Alias(
        counterparty_id=next(iter(parties)),
        text=payer,
        source=AliasSource.LEARNED,
        provenance=_decision_provenance(uow, record),
    )
    uow.sources.add_aliases([alias])
    return alias


# ============================================================================================
# Manual matches
# ============================================================================================


@dataclass(frozen=True, slots=True)
class ManualAllocation:
    item_id: str
    amount: Money


@dataclass(frozen=True, slots=True)
class ManualAdjustment:
    rule_id: str  # adjustment rule id within the active rule set (unqualified)
    amount: Money
    item_id: str | None = None


def _pattern_kind(allocations: Sequence[Allocation]) -> PatternKind:
    partials = sum(1 for a in allocations if not a.settles_item)
    if partials > 1:
        raise InputError("at most one allocation may leave its item partially open")
    if len(allocations) == 1:
        return PatternKind.ONE_TO_ONE if partials == 0 else PatternKind.PARTIAL
    return PatternKind.ONE_TO_MANY if partials == 0 else PatternKind.ONE_TO_MANY_WITH_PARTIAL


def _open_item(uow: UnitOfWork, items: dict[str, OpenItem], item_id: str) -> OpenItem:
    item = items.get(item_id)
    if item is not None:
        return item
    if uow.sources.get_item(item_id) is None:
        raise NotFound(f"item {item_id} not found")
    raise ConflictError(f"item {item_id} has no effective open balance left")


# Score-integrity and threshold checks describe the engine's evidence model. A human match has
# no evidence score, so those checks are waived for it; every structural check (transaction,
# allocations, open balances, period locks, adjustments, balance identity) still applies.
MANUAL_WAIVED_CHECKS: Final = frozenset(
    {
        "adjustment_term",
        "amount_term",
        "amount_weight",
        "date_level",
        "group_size_term",
        "llm_clip",
        "margin_explanation",
        "margin_threshold",
        "prior",
        "score_explanation",
        "score_positive",
        "score_sum",
        "score_threshold",
        "term_item",
        "term_unknown",
        "term_weight",
    }
)


def create_manual_match(
    c: AppContainer,
    actor: Actor,
    workspace_id: str,
    *,
    txn_id: str,
    allocations: Sequence[ManualAllocation],
    adjustments: Sequence[ManualAdjustment] = (),
    note: str | None = None,
    exception_uuid: str | None = None,
) -> ProposalRecord:
    """Build a human match and run the engine's registered validator on it before it enters
    review as an OPEN manual proposal. Only rule-backed adjustments are accepted."""
    require(actor, Permission.MANUAL_MATCH)
    note = _clean_reason(note, required=False)
    if not allocations:
        raise InputError("a manual match needs at least one allocation")
    if len({a.item_id for a in allocations}) != len(allocations):
        raise InputError("each item may be allocated once per match")
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        ruleset = active_ruleset(uow)
        stored_txn = uow.sources.get_transaction(txn_id)
        if stored_txn is None:
            raise NotFound(f"transaction {txn_id} not found")
        if stored_txn.status is not TxnStatus.POSTED:
            raise ConflictError(f"transaction is {stored_txn.status.value}; only posted ones match")
        # The same input builder the engine uses: effective open balances, period locks,
        # counterparties. A transaction absent from it is already allocated.
        engine_input = uow.runs.load_engine_input(
            RunScope(
                account_ids=(stored_txn.account_id,),
                as_of=c.clock.now().date(),
                booked_from=stored_txn.booked_date,
                booked_to=stored_txn.booked_date,
            )
        )
        txn = next((t for t in engine_input.transactions if t.txn_id == txn_id), None)
        if txn is None:
            raise ConflictError(f"transaction {txn_id} is already allocated")
        if txn.amount.is_zero:
            raise InputError("a zero-amount transaction cannot be matched")
        direction = Direction.of_amount(txn.amount)
        currency = txn.amount.currency
        open_items = {i.item_id: i for i in engine_input.items}

        built_adjustments: list[Adjustment] = []
        for adj in adjustments:
            try:
                rule = ruleset.adjustment_rule(adj.rule_id)
            except KeyError:
                raise InputError(
                    f"no adjustment rule {adj.rule_id!r} in {ruleset.ruleset_id}"
                ) from None
            if adj.amount.currency != currency or adj.amount.minor <= 0:
                raise InputError(f"adjustment amounts must be positive {currency} amounts")
            if direction not in rule.directions:
                raise InputError(f"rule {adj.rule_id} does not apply to {direction.value} items")
            if adj.item_id is not None and adj.item_id not in {a.item_id for a in allocations}:
                raise InputError(f"adjustment item {adj.item_id} is not among the allocations")
            built_adjustments.append(
                Adjustment(
                    kind=rule.kind,
                    rule_id=ruleset.qualified_rule_id(adj.rule_id),
                    amount=adj.amount,
                    label=rule.label,
                    item_id=adj.item_id,
                )
            )

        # The engine's semantics (adjustments.decompose, the balance identity): an allocation is
        # the item value cleared, *including* any adjustment taken on that item. A 1000.00
        # invoice settled by a 997.00 receipt with a 3.00 write-off is allocated 1000.00. So an
        # item settles exactly when its allocation equals its open balance, and an item-level
        # adjustment only explains how a settled item was cleared, never a part-payment.
        adjusted_items = {a.item_id for a in built_adjustments if a.item_id is not None}
        built_allocations: list[Allocation] = []
        for alloc in allocations:
            item = _open_item(uow, open_items, alloc.item_id)
            if alloc.amount.currency != currency or alloc.amount.minor <= 0:
                raise InputError(f"allocation amounts must be positive {currency} amounts")
            if item.direction is not direction:
                raise InputError(
                    f"item {item.item_id} is {item.direction.value}; the transaction settles "
                    f"{direction.value} items"
                )
            if alloc.amount.minor > item.open_amount.minor:
                raise InputError(
                    f"allocation to {item.item_id} exceeds its effective open balance "
                    f"{item.open_amount}"
                )
            settles = alloc.amount.minor == item.open_amount.minor
            if item.item_id in adjusted_items and not settles:
                raise InputError(
                    f"an adjustment on item {item.item_id} settles it: allocate its whole "
                    f"effective open balance {item.open_amount} (the allocation includes the "
                    "adjustment)",
                    details={"item_id": item.item_id, "open_minor": item.open_amount.minor},
                )
            built_allocations.append(
                Allocation(
                    item_id=item.item_id,
                    item_version=item.version,
                    amount=alloc.amount,
                    settles_item=settles,
                )
            )

        allocated = sum(a.amount.minor for a in built_allocations)
        adjusted = sum(
            adjustment_sign(a.kind, direction) * a.amount.minor for a in built_adjustments
        )
        if allocated != abs(txn.amount.minor) + adjusted:
            raise InputError(
                "allocations do not balance: sum(allocations) must equal |amount| + "
                f"signed adjustments ({allocated} != {abs(txn.amount.minor)} + {adjusted} minor "
                "units)",
                details={
                    "allocated_minor": allocated,
                    "required_minor": abs(txn.amount.minor) + adjusted,
                },
            )
        built_allocations.sort(key=lambda a: a.item_id)
        built_adjustments.sort(key=lambda a: (a.kind.value, a.item_id or "", a.rule_id))
        kind = _pattern_kind(built_allocations)
        refs = ", ".join(open_items[a.item_id].doc_number or a.item_id for a in built_allocations)
        proposal = Proposal(
            proposal_id=content_id(
                "manual", txn.txn_id, txn.version, built_allocations, built_adjustments
            ),
            txn_id=txn.txn_id,
            txn_version=txn.version,
            txn_amount=txn.amount,
            kind=kind,
            allocations=tuple(built_allocations),
            adjustments=tuple(built_adjustments),
            score_millibits=0,
            margin_millibits=0,
            explanation=Explanation(
                headline=f"Manual match of {abs(txn.amount)} to {refs}",
                terms=(
                    ScoreTerm(
                        feature="manual",
                        level="human",
                        weight_millibits=0,
                        detail="prepared by a reviewer; no engine evidence score",
                    ),
                ),
                notes=(note,) if note else (),
            ),
            flags=(
                MANUAL_FLAG,
                f"{PREPARED_BY_PREFIX}{actor.subject}",
                f"{RULESET_PREFIX}{ruleset.ruleset_id}",
            ),
        )
        validator = build_stages(ruleset, PipelineOptions(), c.engine_overrides).validator
        report = validator.validate([proposal], engine_input, ruleset)
        if report.checked != 1:
            raise DefectError("validator must check the manual proposal")
        failures = [f for f in report.failures if f.check not in MANUAL_WAIVED_CHECKS]
        if failures:
            raise InputError(
                "the manual match failed validation",
                details={"failures": [{"check": f.check, "detail": f.detail} for f in failures]},
            )
        record = uow.reviews.create_manual_proposal(
            proposal, requires_two_approvals(proposal, ruleset.approval)
        )
        if exception_uuid is not None:
            exception = uow.reviews.get_exception(exception_uuid)
            if exception is None:
                raise NotFound(f"exception {exception_uuid} not found")
            if txn_id not in exception.case.txn_ids:
                raise InputError("the exception does not concern this transaction")
            if exception.state is ExceptionState.OPEN:
                uow.reviews.resolve_exception(
                    exception_uuid,
                    ExceptionResolution.MATCHED_MANUALLY,
                    f"manual proposal {record.proposal_uuid}",
                )
    return record


# ============================================================================================
# Exceptions and period locks
# ============================================================================================


def list_exceptions(
    c: AppContainer,
    actor: Actor,
    workspace_id: str,
    *,
    run_id: str | None = None,
    state: ExceptionState | None = ExceptionState.OPEN,
    limit: int = 100,
    offset: int = 0,
) -> Sequence[ExceptionRecord]:
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        return list(
            uow.reviews.list_exceptions(run_id=run_id, state=state, limit=limit, offset=offset)
        )


def get_exception(
    c: AppContainer, actor: Actor, workspace_id: str, exception_uuid: str
) -> ExceptionRecord:
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        record = uow.reviews.get_exception(exception_uuid)
    if record is None:
        raise NotFound(f"exception {exception_uuid} not found")
    return record


def resolve_exception(
    c: AppContainer,
    actor: Actor,
    workspace_id: str,
    exception_uuid: str,
    *,
    resolution: ExceptionResolution,
    note: str | None,
) -> ExceptionRecord:
    require(actor, Permission.RESOLVE_EXCEPTION)
    text = _clean_reason(note, required=resolution is not ExceptionResolution.DEFERRED)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        record = uow.reviews.get_exception(exception_uuid)
        if record is None:
            raise NotFound(f"exception {exception_uuid} not found")
        if record.state is not ExceptionState.OPEN:
            raise ConflictError(f"exception is {record.state.value}; only open ones resolve")
        return uow.reviews.resolve_exception(exception_uuid, resolution, text)


def lock_period(
    c: AppContainer,
    actor: Actor,
    workspace_id: str,
    *,
    locked_through: date,
    account_id: str | None = None,
) -> PeriodLock:
    require(actor, Permission.LOCK_PERIOD)
    if locked_through > c.clock.now().date():
        raise InputError("a period can only be locked through a date that has passed")
    lock = PeriodLock(locked_through=locked_through, account_id=account_id)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        if account_id is not None and account_id not in {
            a.account_id for a in uow.sources.list_bank_accounts()
        }:
            raise NotFound(f"bank account {account_id} not found")
        uow.reviews.lock_period(lock)
    return lock


def list_period_locks(c: AppContainer, actor: Actor, workspace_id: str) -> Sequence[PeriodLock]:
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        return list(uow.reviews.period_locks())
