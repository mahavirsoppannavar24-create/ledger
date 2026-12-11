"""Proposals, manual matches, exceptions and period locks."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status

from ledger.app import exports, review
from ledger.app.review import ManualAdjustment, ManualAllocation
from ledger.contracts.store import ExceptionState, ProposalFilter, ProposalState
from ledger.service.api.deps import ActorDep, ContainerDep, WorkspaceId
from ledger.service.api.schemas import (
    ApprovalOut,
    DecisionIn,
    ExceptionOut,
    ManualMatchIn,
    MarkPostedIn,
    PeriodLockIn,
    PeriodLockOut,
    ProposalOut,
    RejectIn,
    ResolveExceptionIn,
)
from ledger.service.errors import PROBLEM_RESPONSES, Problem

router = APIRouter(
    responses={
        **PROBLEM_RESPONSES,
        404: {"model": Problem, "description": "Not found."},
        409: {"model": Problem, "description": "Conflict, e.g. a stale proposal."},
    }
)

DEFAULT_STATES = (ProposalState.OPEN, ProposalState.PARTIALLY_APPROVED)


@router.get(
    "/workspaces/{workspace_id}/proposals", response_model=list[ProposalOut], tags=["review"]
)
def list_proposals(
    *,
    workspace_id: WorkspaceId,
    container: ContainerDep,
    actor: ActorDep,
    run_id: uuid.UUID | None = None,
    state: Annotated[list[ProposalState] | None, Query()] = None,
    account_id: Annotated[str | None, Query(max_length=200)] = None,
    min_score_millibits: int | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[ProposalOut]:
    """Default: proposals awaiting a decision (open, partially approved)."""
    flt = ProposalFilter(
        run_id=str(run_id) if run_id else None,
        states=tuple(state) if state else DEFAULT_STATES,
        account_id=account_id,
        min_score_millibits=min_score_millibits,
        limit=limit,
        offset=offset,
    )
    return [
        ProposalOut.of(p) for p in review.list_proposals(container, actor, str(workspace_id), flt)
    ]


@router.get(
    "/workspaces/{workspace_id}/proposals/{proposal_uuid}",
    response_model=ProposalOut,
    tags=["review"],
)
def get_proposal(
    workspace_id: WorkspaceId, proposal_uuid: uuid.UUID, container: ContainerDep, actor: ActorDep
) -> ProposalOut:
    return ProposalOut.of(
        review.get_proposal(container, actor, str(workspace_id), str(proposal_uuid))
    )


@router.post(
    "/workspaces/{workspace_id}/proposals/{proposal_uuid}/approve",
    response_model=ApprovalOut,
    tags=["review"],
)
def approve(
    workspace_id: WorkspaceId,
    proposal_uuid: uuid.UUID,
    body: DecisionIn,
    container: ContainerDep,
    actor: ActorDep,
) -> ApprovalOut:
    """Approver, never the preparer. Proposals above the four-eyes threshold need two distinct
    approvers. A proposal whose inputs changed is marked stale and answered with 409."""
    outcome = review.approve(
        container, actor, str(workspace_id), str(proposal_uuid), reason=body.reason
    )
    return ApprovalOut.of(outcome)


@router.post(
    "/workspaces/{workspace_id}/proposals/{proposal_uuid}/reject",
    response_model=ProposalOut,
    tags=["review"],
)
def reject(
    workspace_id: WorkspaceId,
    proposal_uuid: uuid.UUID,
    body: RejectIn,
    container: ContainerDep,
    actor: ActorDep,
) -> ProposalOut:
    """Preparer or approver; a reason is required."""
    return ProposalOut.of(
        review.reject(container, actor, str(workspace_id), str(proposal_uuid), reason=body.reason)
    )


@router.post(
    "/workspaces/{workspace_id}/proposals/{proposal_uuid}/mark-posted",
    response_model=ProposalOut,
    tags=["exports"],
)
def mark_posted(
    workspace_id: WorkspaceId,
    proposal_uuid: uuid.UUID,
    body: MarkPostedIn,
    container: ContainerDep,
    actor: ActorDep,
) -> ProposalOut:
    """Poster. Records that an approved/exported match was entered in the books by hand."""
    return ProposalOut.of(
        exports.mark_posted(container, actor, str(workspace_id), str(proposal_uuid), note=body.note)
    )


@router.post(
    "/workspaces/{workspace_id}/manual-matches",
    response_model=ProposalOut,
    status_code=status.HTTP_201_CREATED,
    tags=["review"],
)
def create_manual_match(
    workspace_id: WorkspaceId, body: ManualMatchIn, container: ContainerDep, actor: ActorDep
) -> ProposalOut:
    """Preparer. The match is validated like an engine proposal and enters review; its
    preparer cannot approve it."""
    record = review.create_manual_match(
        container,
        actor,
        str(workspace_id),
        txn_id=body.txn_id,
        allocations=[ManualAllocation(a.item_id, a.amount.to_money()) for a in body.allocations],
        adjustments=[
            ManualAdjustment(a.rule_id, a.amount.to_money(), a.item_id) for a in body.adjustments
        ],
        note=body.note,
        exception_uuid=body.exception_uuid,
    )
    return ProposalOut.of(record)


@router.get(
    "/workspaces/{workspace_id}/exceptions", response_model=list[ExceptionOut], tags=["review"]
)
def list_exceptions(
    *,
    workspace_id: WorkspaceId,
    container: ContainerDep,
    actor: ActorDep,
    run_id: uuid.UUID | None = None,
    state: ExceptionState | None = ExceptionState.OPEN,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[ExceptionOut]:
    records = review.list_exceptions(
        container,
        actor,
        str(workspace_id),
        run_id=str(run_id) if run_id else None,
        state=state,
        limit=limit,
        offset=offset,
    )
    return [ExceptionOut.of(e) for e in records]


@router.get(
    "/workspaces/{workspace_id}/exceptions/{exception_uuid}",
    response_model=ExceptionOut,
    tags=["review"],
)
def get_exception(
    workspace_id: WorkspaceId, exception_uuid: uuid.UUID, container: ContainerDep, actor: ActorDep
) -> ExceptionOut:
    return ExceptionOut.of(
        review.get_exception(container, actor, str(workspace_id), str(exception_uuid))
    )


@router.post(
    "/workspaces/{workspace_id}/exceptions/{exception_uuid}/resolve",
    response_model=ExceptionOut,
    tags=["review"],
)
def resolve_exception(
    workspace_id: WorkspaceId,
    exception_uuid: uuid.UUID,
    body: ResolveExceptionIn,
    container: ContainerDep,
    actor: ActorDep,
) -> ExceptionOut:
    record = review.resolve_exception(
        container,
        actor,
        str(workspace_id),
        str(exception_uuid),
        resolution=body.resolution,
        note=body.note,
    )
    return ExceptionOut.of(record)


@router.get(
    "/workspaces/{workspace_id}/period-locks",
    response_model=list[PeriodLockOut],
    tags=["review"],
)
def list_period_locks(
    workspace_id: WorkspaceId, container: ContainerDep, actor: ActorDep
) -> list[PeriodLockOut]:
    return [
        PeriodLockOut.of(p) for p in review.list_period_locks(container, actor, str(workspace_id))
    ]


@router.post(
    "/workspaces/{workspace_id}/period-locks",
    response_model=PeriodLockOut,
    status_code=status.HTTP_201_CREATED,
    tags=["review"],
)
def lock_period(
    workspace_id: WorkspaceId, body: PeriodLockIn, container: ContainerDep, actor: ActorDep
) -> PeriodLockOut:
    """Admin. Closes everything dated on or before ``locked_through`` (one account or all)."""
    lock = review.lock_period(
        container,
        actor,
        str(workspace_id),
        locked_through=body.locked_through,
        account_id=body.account_id,
    )
    return PeriodLockOut.of(lock)
