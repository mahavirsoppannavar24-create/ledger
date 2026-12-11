"""Workspaces, rule sets, audit events and chain verification."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, status

from ledger.app import audit, rulesets, workspaces
from ledger.service.api.deps import ActorDep, ContainerDep, WorkspaceId
from ledger.service.api.schemas import (
    ActivateRulesetIn,
    ChainVerificationOut,
    EventOut,
    RulesetIn,
    RulesetOut,
    WorkspaceIn,
    WorkspaceOut,
)
from ledger.service.errors import PROBLEM_RESPONSES

router = APIRouter(responses=PROBLEM_RESPONSES)


@router.get("/workspaces", response_model=list[WorkspaceOut], tags=["workspaces"])
def list_workspaces(container: ContainerDep, actor: ActorDep) -> list[WorkspaceOut]:
    return [WorkspaceOut.of(w) for w in workspaces.list_workspaces(container, actor)]


@router.post(
    "/workspaces",
    response_model=WorkspaceOut,
    status_code=status.HTTP_201_CREATED,
    tags=["workspaces"],
)
def create_workspace(body: WorkspaceIn, container: ContainerDep, actor: ActorDep) -> WorkspaceOut:
    """Admin. The configured default rule set is registered and activated in it."""
    return WorkspaceOut.of(workspaces.create_workspace(container, actor, name=body.name))


@router.post(
    "/workspaces/{workspace_id}/rulesets",
    response_model=RulesetOut,
    status_code=status.HTTP_201_CREATED,
    tags=["rulesets"],
)
def register_ruleset(
    workspace_id: WorkspaceId, body: RulesetIn, container: ContainerDep, actor: ActorDep
) -> RulesetOut:
    """Admin. Registering the same text again returns the existing rule set."""
    record = rulesets.register_ruleset(
        container, actor, str(workspace_id), source_text=body.source_text, activate=body.activate
    )
    return RulesetOut.of(record)


@router.get(
    "/workspaces/{workspace_id}/rulesets/active", response_model=RulesetOut, tags=["rulesets"]
)
def active_ruleset(
    workspace_id: WorkspaceId, container: ContainerDep, actor: ActorDep
) -> RulesetOut:
    return RulesetOut.of(
        rulesets.active_ruleset(container, actor, str(workspace_id)), with_source=True
    )


@router.post(
    "/workspaces/{workspace_id}/rulesets/activate", response_model=RulesetOut, tags=["rulesets"]
)
def activate_ruleset(
    workspace_id: WorkspaceId, body: ActivateRulesetIn, container: ContainerDep, actor: ActorDep
) -> RulesetOut:
    """Admin. New runs use the active rule set; existing runs keep theirs."""
    return RulesetOut.of(
        rulesets.activate_ruleset(container, actor, str(workspace_id), ruleset_id=body.ruleset_id)
    )


@router.get(
    "/workspaces/{workspace_id}/rulesets/{ruleset_id}", response_model=RulesetOut, tags=["rulesets"]
)
def get_ruleset(
    workspace_id: WorkspaceId, ruleset_id: str, container: ContainerDep, actor: ActorDep
) -> RulesetOut:
    """``ruleset_id`` is ``name@version#hash``; percent-encode the ``#``."""
    return RulesetOut.of(
        rulesets.get_ruleset(container, actor, str(workspace_id), ruleset_id), with_source=True
    )


@router.get("/workspaces/{workspace_id}/events", response_model=list[EventOut], tags=["audit"])
def list_events(
    *,
    workspace_id: WorkspaceId,
    container: ContainerDep,
    actor: ActorDep,
    after_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    event_type: Annotated[str | None, Query(max_length=100)] = None,
    subject_id: Annotated[str | None, Query(max_length=200)] = None,
) -> list[EventOut]:
    """The workspace's audit log in sequence order."""
    events = audit.list_events(
        container,
        actor,
        str(workspace_id),
        after_seq=after_seq,
        limit=limit,
        event_type=event_type,
        subject_id=subject_id,
    )
    return [EventOut.of(e) for e in events]


@router.get(
    "/workspaces/{workspace_id}/audit/verify", response_model=ChainVerificationOut, tags=["audit"]
)
def verify_chain(
    workspace_id: WorkspaceId, container: ContainerDep, actor: ActorDep
) -> ChainVerificationOut:
    """Recompute the workspace's hash chain and report the first break, if any."""
    return ChainVerificationOut.of(audit.verify_chain(container, actor, str(workspace_id)))
