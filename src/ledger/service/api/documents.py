"""Supporting documents and remittance text."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, File, Form, Request, UploadFile, status
from fastapi.responses import Response

from ledger.app import documents
from ledger.service.api.deps import ActorDep, ContainerDep, WorkspaceId, read_upload
from ledger.service.api.schemas import (
    DocumentLinkIn,
    DocumentOut,
    DocumentUploadOut,
    RemittanceIn,
)
from ledger.service.errors import PROBLEM_RESPONSES, Problem

router = APIRouter(
    responses={
        **PROBLEM_RESPONSES,
        404: {"model": Problem, "description": "Not found."},
        413: {"model": Problem, "description": "The upload exceeds the size limit."},
    },
    tags=["documents"],
)


def _document_id(value: str) -> str:
    return value.lower()


@router.post(
    "/workspaces/{workspace_id}/documents",
    response_model=DocumentUploadOut,
    status_code=status.HTTP_201_CREATED,
)
def upload_document(
    *,
    request: Request,
    workspace_id: WorkspaceId,
    container: ContainerDep,
    actor: ActorDep,
    file: Annotated[UploadFile, File(description="Invoice, bill or other supporting document.")],
    item_id: Annotated[str | None, Form(max_length=200)] = None,
    txn_id: Annotated[str | None, Form(max_length=200)] = None,
) -> DocumentUploadOut:
    """Preparer. An invoice linked to an item is queued for extraction when Azure Document
    Intelligence is configured; otherwise the response says extraction is unavailable."""
    content = read_upload(request, file)
    upload = documents.upload_document(
        container,
        actor,
        str(workspace_id),
        filename=file.filename or "document",
        media_type=file.content_type or "application/octet-stream",
        content=content,
        item_id=item_id,
        txn_id=txn_id,
    )
    return DocumentUploadOut.of(upload)


@router.get("/workspaces/{workspace_id}/documents/{document_id}", response_model=DocumentOut)
def get_document(
    workspace_id: WorkspaceId, document_id: str, container: ContainerDep, actor: ActorDep
) -> DocumentOut:
    record, _ = documents.get_document(
        container, actor, str(workspace_id), _document_id(document_id)
    )
    return DocumentOut.of(record)


@router.get(
    "/workspaces/{workspace_id}/documents/{document_id}/content",
    response_class=Response,
    responses={200: {"content": {"application/octet-stream": {}}, "description": "The bytes."}},
)
def document_content(
    workspace_id: WorkspaceId, document_id: str, container: ContainerDep, actor: ActorDep
) -> Response:
    """Always served as an attachment, never rendered inline."""
    record, content = documents.get_document(
        container, actor, str(workspace_id), _document_id(document_id)
    )
    safe_name = "".join(ch for ch in record.filename if ch.isalnum() or ch in "._-") or "document"
    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.post(
    "/workspaces/{workspace_id}/documents/{document_id}/links",
    response_model=DocumentUploadOut,
)
def link_document(
    workspace_id: WorkspaceId,
    document_id: str,
    body: DocumentLinkIn,
    container: ContainerDep,
    actor: ActorDep,
) -> DocumentUploadOut:
    """Link a stored document to one item or one transaction."""
    upload = documents.link_document(
        container,
        actor,
        str(workspace_id),
        _document_id(document_id),
        item_id=body.item_id,
        txn_id=body.txn_id,
    )
    return DocumentUploadOut.of(upload)


@router.post(
    "/workspaces/{workspace_id}/remittances",
    response_model=DocumentUploadOut,
    status_code=status.HTTP_202_ACCEPTED,
)
def interpret_remittance(
    workspace_id: WorkspaceId, body: RemittanceIn, container: ContainerDep, actor: ActorDep
) -> DocumentUploadOut:
    """Preparer. Stores remittance text for a transaction and queues its interpretation (503
    when the interpreter is not enabled)."""
    upload = documents.interpret_remittance(
        container, actor, str(workspace_id), txn_id=body.txn_id, text=body.text
    )
    return DocumentUploadOut.of(upload)
