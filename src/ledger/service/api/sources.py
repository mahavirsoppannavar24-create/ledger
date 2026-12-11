"""File imports, bank accounts and transactions."""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, File, Form, Query, Request, UploadFile, status

from ledger.app import imports
from ledger.service.api.deps import ActorDep, ContainerDep, WorkspaceId, read_upload
from ledger.service.api.schemas import (
    BankAccountOut,
    ItemsImportOut,
    StatementImportOut,
    TransactionOut,
)
from ledger.service.errors import PROBLEM_RESPONSES, Problem

router = APIRouter(
    responses={
        **PROBLEM_RESPONSES,
        413: {"model": Problem, "description": "The upload exceeds the size limit."},
    }
)

ProfileName = Annotated[str | None, Form(max_length=64)]


@router.post(
    "/workspaces/{workspace_id}/imports/statements",
    response_model=list[StatementImportOut],
    status_code=status.HTTP_201_CREATED,
    tags=["imports"],
)
def import_statement(
    *,
    request: Request,
    workspace_id: WorkspaceId,
    container: ContainerDep,
    actor: ActorDep,
    file: Annotated[UploadFile, File(description="OFX/QFX, CAMT.053 or CSV statement.")],
    profile: ProfileName = None,
    account_reference: Annotated[
        str | None,
        Form(
            max_length=64,
            description="CSV only: label of the account the file belongs to (CSV files carry "
            "no account number).",
        ),
    ] = None,
) -> list[StatementImportOut]:
    """Preparer. CSV statements need a bank profile name from the profile directory. Every
    statement in the file (CAMT.053 and OFX may hold several) is imported atomically; one
    result per statement, in file order."""
    content = read_upload(request, file)
    results = imports.import_statement(
        container,
        actor,
        str(workspace_id),
        filename=file.filename or "statement",
        content=content,
        profile_name=profile,
        account_reference=account_reference,
    )
    return [StatementImportOut.of(r) for r in results]


@router.post(
    "/workspaces/{workspace_id}/imports/items",
    response_model=ItemsImportOut,
    status_code=status.HTTP_201_CREATED,
    tags=["imports"],
)
def import_items(
    *,
    request: Request,
    workspace_id: WorkspaceId,
    container: ContainerDep,
    actor: ActorDep,
    file: Annotated[UploadFile, File(description="Open invoices/bills CSV.")],
    profile: Annotated[str, Form(min_length=1, max_length=64)],
) -> ItemsImportOut:
    """Preparer. Open items and their counterparties from a CSV export, via an items profile."""
    content = read_upload(request, file)
    result = imports.import_items(
        container,
        actor,
        str(workspace_id),
        filename=file.filename or "items.csv",
        content=content,
        profile_name=profile,
    )
    return ItemsImportOut.of(result)


@router.get(
    "/workspaces/{workspace_id}/bank-accounts",
    response_model=list[BankAccountOut],
    tags=["imports"],
)
def list_bank_accounts(
    workspace_id: WorkspaceId, container: ContainerDep, actor: ActorDep
) -> list[BankAccountOut]:
    return [
        BankAccountOut.of(a)
        for a in imports.list_bank_accounts(container, actor, str(workspace_id))
    ]


@router.get(
    "/workspaces/{workspace_id}/transactions",
    response_model=list[TransactionOut],
    tags=["imports"],
)
def list_transactions(
    *,
    workspace_id: WorkspaceId,
    container: ContainerDep,
    actor: ActorDep,
    account_id: Annotated[str | None, Query(max_length=200)] = None,
    booked_from: date | None = None,
    booked_to: date | None = None,
    unmatched_only: bool = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[TransactionOut]:
    txns = imports.list_transactions(
        container,
        actor,
        str(workspace_id),
        account_id=account_id,
        booked_from=booked_from,
        booked_to=booked_to,
        unmatched_only=unmatched_only,
        limit=limit,
        offset=offset,
    )
    return [TransactionOut.of(t) for t in txns]
