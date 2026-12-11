"""Reconciliation runs, their results and re-derivation."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status

from ledger.app import runs
from ledger.service.api.deps import ActorDep, ContainerDep, WorkspaceId
from ledger.service.api.schemas import RederiveOut, RunIn, RunOut, RunResultOut
from ledger.service.errors import PROBLEM_RESPONSES

router = APIRouter(responses=PROBLEM_RESPONSES, tags=["runs"])


@router.post(
    "/workspaces/{workspace_id}/runs", response_model=RunOut, status_code=status.HTTP_202_ACCEPTED
)
def request_run(
    workspace_id: WorkspaceId, body: RunIn, container: ContainerDep, actor: ActorDep
) -> RunOut:
    """Preparer. Queues a run with the active rule set; a worker executes it."""
    record = runs.request_run(
        container,
        actor,
        str(workspace_id),
        account_ids=tuple(body.account_ids),
        as_of=body.as_of,
        booked_from=body.booked_from,
        booked_to=body.booked_to,
        mode=body.mode,
    )
    return RunOut.of(record)


@router.get("/workspaces/{workspace_id}/runs", response_model=list[RunOut])
def list_runs(
    workspace_id: WorkspaceId,
    container: ContainerDep,
    actor: ActorDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[RunOut]:
    return [
        RunOut.of(r)
        for r in runs.list_runs(container, actor, str(workspace_id), limit=limit, offset=offset)
    ]


@router.get("/workspaces/{workspace_id}/runs/{run_id}", response_model=RunOut)
def get_run(
    workspace_id: WorkspaceId, run_id: uuid.UUID, container: ContainerDep, actor: ActorDep
) -> RunOut:
    return RunOut.of(runs.get_run(container, actor, str(workspace_id), str(run_id)))


@router.get("/workspaces/{workspace_id}/runs/{run_id}/result", response_model=RunResultOut)
def run_result(
    *,
    workspace_id: WorkspaceId,
    run_id: uuid.UUID,
    container: ContainerDep,
    actor: ActorDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> RunResultOut:
    """Proposals and exceptions the run produced (every review state), paged."""
    view = runs.run_result(
        container, actor, str(workspace_id), str(run_id), limit=limit, offset=offset
    )
    return RunResultOut.of(view)


@router.post("/workspaces/{workspace_id}/runs/{run_id}/rederive", response_model=RederiveOut)
def rederive(
    workspace_id: WorkspaceId, run_id: uuid.UUID, container: ContainerDep, actor: ActorDep
) -> RederiveOut:
    """Re-run a succeeded run from its stored input snapshot and rule set and compare."""
    return RederiveOut.of(runs.rederive(container, actor, str(workspace_id), str(run_id)))
