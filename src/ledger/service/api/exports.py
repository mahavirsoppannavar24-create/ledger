"""Exports of approved matches: file packages and QuickBooks write-back."""

from __future__ import annotations

import uuid
from enum import StrEnum

from fastapi import APIRouter, status
from fastapi.responses import Response

from ledger.app import exports
from ledger.service.api.deps import ActorDep, ContainerDep, WorkspaceId
from ledger.service.api.schemas import ExportIn, ExportOut
from ledger.service.errors import PROBLEM_RESPONSES, Problem

router = APIRouter(
    responses={
        **PROBLEM_RESPONSES,
        404: {"model": Problem, "description": "Not found."},
        409: {"model": Problem, "description": "A proposal cannot be exported in its state."},
    },
    tags=["exports"],
)


class PackageFormat(StrEnum):
    CSV = "csv"
    JSON = "json"


@router.post(
    "/workspaces/{workspace_id}/exports",
    response_model=ExportOut,
    status_code=status.HTTP_201_CREATED,
)
def create_export(
    workspace_id: WorkspaceId, body: ExportIn, container: ContainerDep, actor: ActorDep
) -> ExportOut:
    """Poster. ``file`` builds a downloadable package; ``qbo_api`` queues the write-back of
    each match to QuickBooks (when write-back is enabled), with a stable idempotency key."""
    record = exports.create_export(
        container, actor, str(workspace_id), kind=body.kind, proposal_uuids=body.proposal_uuids
    )
    return ExportOut.of(record)


@router.get("/workspaces/{workspace_id}/exports/{export_id}", response_model=ExportOut)
def get_export(
    workspace_id: WorkspaceId, export_id: uuid.UUID, container: ContainerDep, actor: ActorDep
) -> ExportOut:
    return ExportOut.of(exports.get_export(container, actor, str(workspace_id), str(export_id)))


@router.get(
    "/workspaces/{workspace_id}/exports/{export_id}/download",
    response_class=Response,
    responses={
        200: {
            "content": {"text/csv": {}, "application/json": {}},
            "description": "The export package (deterministic bytes).",
        }
    },
)
def download_export(
    workspace_id: WorkspaceId,
    export_id: uuid.UUID,
    container: ContainerDep,
    actor: ActorDep,
    format: PackageFormat = PackageFormat.CSV,
) -> Response:
    package = exports.export_package(container, actor, str(workspace_id), str(export_id))
    if format is PackageFormat.CSV:
        content, media = package.csv, "text/csv; charset=utf-8"
    else:
        content, media = package.json, "application/json"
    filename = f"ledger-export-{package.export_id}.{format.value}"
    return Response(
        content=content,
        media_type=media,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
