"""Plaid and QuickBooks connections: setup, sync, account mapping, disconnect."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status
from fastapi.responses import RedirectResponse

from ledger.app import connections
from ledger.service.api.deps import ActorDep, ContainerDep, WorkspaceId
from ledger.service.api.schemas import (
    AccountMappingIn,
    AccountMappingOut,
    ConnectionOut,
    ConnectionSetupOut,
    JobOut,
    LinkTokenOut,
    PlaidExchangeIn,
    QboAccountsOut,
    QboCallbackOut,
    QboStartIn,
    QboStartOut,
    SourceRejectionOut,
)
from ledger.service.errors import PROBLEM_RESPONSES, Problem

router = APIRouter(
    responses={
        **PROBLEM_RESPONSES,
        404: {"model": Problem, "description": "Not found."},
        409: {"model": Problem, "description": "The connection is not in a usable state."},
        502: {"model": Problem, "description": "The provider returned an error."},
    },
    tags=["connections"],
)


@router.get("/workspaces/{workspace_id}/connections", response_model=list[ConnectionOut])
def list_connections(
    workspace_id: WorkspaceId, container: ContainerDep, actor: ActorDep
) -> list[ConnectionOut]:
    return [
        ConnectionOut.of(c)
        for c in connections.list_connections(container, actor, str(workspace_id))
    ]


@router.post("/workspaces/{workspace_id}/connections/plaid/link-token", response_model=LinkTokenOut)
def plaid_link_token(
    workspace_id: WorkspaceId, container: ContainerDep, actor: ActorDep
) -> LinkTokenOut:
    """Admin. A short-lived Plaid Link token for connecting a new bank. To repair an existing
    connection use its `plaid/update-link-token` instead."""
    token = connections.plaid_link_token(container, actor, str(workspace_id))
    return LinkTokenOut(link_token=token.link_token, expiration=token.expiration)


@router.post(
    "/workspaces/{workspace_id}/connections/{connection_id}/plaid/update-link-token",
    response_model=LinkTokenOut,
)
def plaid_update_link_token(
    workspace_id: WorkspaceId,
    connection_id: uuid.UUID,
    container: ContainerDep,
    actor: ActorDep,
) -> LinkTokenOut:
    """Admin. A Plaid Link token in update mode for this connection's Item: the remedy for
    `reauthorization_required` and for consent-expiry warnings. Re-authenticating keeps the
    Item, its accounts and its transaction ids; linking the bank anew would create a second
    Item whose history is imported again under new ids. After Link succeeds, call
    `.../plaid/update-complete`."""
    token = connections.plaid_update_link_token(
        container, actor, str(workspace_id), str(connection_id)
    )
    return LinkTokenOut(link_token=token.link_token, expiration=token.expiration)


@router.post(
    "/workspaces/{workspace_id}/connections/{connection_id}/plaid/update-complete",
    response_model=ConnectionSetupOut,
)
def plaid_update_complete(
    workspace_id: WorkspaceId,
    connection_id: uuid.UUID,
    container: ContainerDep,
    actor: ActorDep,
) -> ConnectionSetupOut:
    """Admin. Confirms with Plaid that the Item no longer reports an error, makes the
    connection active and queues a sync. 409 when Plaid still reports an Item error."""
    setup = connections.plaid_update_complete(
        container, actor, str(workspace_id), str(connection_id)
    )
    return ConnectionSetupOut(
        connection=ConnectionOut.of(setup.connection), sync_job=JobOut.of(setup.sync_job)
    )


@router.get(
    "/workspaces/{workspace_id}/connections/{connection_id}/rejections",
    response_model=list[SourceRejectionOut],
)
def list_rejections(
    workspace_id: WorkspaceId,
    connection_id: uuid.UUID,
    container: ContainerDep,
    actor: ActorDep,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> list[SourceRejectionOut]:
    """Provider records this connection's syncs could not import (for example an unofficial
    currency code, or an account ledger does not map), most recently seen first. The sync moved
    past them; these rows are what keeps them reviewable."""
    return [
        SourceRejectionOut.of(r)
        for r in connections.list_rejections(
            container, actor, str(workspace_id), str(connection_id), limit=limit
        )
    ]


@router.post(
    "/workspaces/{workspace_id}/connections/plaid/exchange",
    response_model=ConnectionSetupOut,
    status_code=status.HTTP_201_CREATED,
)
def plaid_exchange(
    workspace_id: WorkspaceId, body: PlaidExchangeIn, container: ContainerDep, actor: ActorDep
) -> ConnectionSetupOut:
    """Admin. Exchanges the Link public token; the access token is stored encrypted and never
    returned. The first sync is queued."""
    setup = connections.plaid_exchange(
        container,
        actor,
        str(workspace_id),
        public_token=body.public_token,
        display_name=body.display_name,
    )
    return ConnectionSetupOut(
        connection=ConnectionOut.of(setup.connection), sync_job=JobOut.of(setup.sync_job)
    )


@router.post("/workspaces/{workspace_id}/connections/qbo/start", response_model=QboStartOut)
def qbo_start(
    workspace_id: WorkspaceId, body: QboStartIn, container: ContainerDep, actor: ActorDep
) -> QboStartOut:
    """Admin. The Intuit authorization URL to send the browser to (single-use state)."""
    start = connections.qbo_start(container, actor, str(workspace_id), return_to=body.return_to)
    return QboStartOut(authorization_url=start.authorization_url, expires_at=start.expires_at)


@router.get(
    "/connections/qbo/callback",
    response_model=QboCallbackOut,
    responses={303: {"description": "Redirect to the relative return_to path given at start."}},
)
def qbo_callback(
    *,
    container: ContainerDep,
    actor: ActorDep,
    state: Annotated[str, Query(min_length=1, max_length=200)],
    code: Annotated[str | None, Query(max_length=2000)] = None,
    realm_id: Annotated[str | None, Query(alias="realmId", max_length=64)] = None,
    error: Annotated[str | None, Query(max_length=200)] = None,
) -> QboCallbackOut | RedirectResponse:
    """The OAuth redirect URI. The caller must be the admin who started the flow."""
    done = connections.qbo_callback(
        container, actor, state=state, code=code, realm_id=realm_id, error=error
    )
    if done.return_to:
        return RedirectResponse(done.return_to, status_code=status.HTTP_303_SEE_OTHER)
    return QboCallbackOut(
        connection=ConnectionOut.of(done.connection),
        sync_job=JobOut.of(done.sync_job),
        return_to=None,
    )


@router.post(
    "/workspaces/{workspace_id}/connections/{connection_id}/sync",
    response_model=JobOut,
    status_code=status.HTTP_202_ACCEPTED,
)
def request_sync(
    workspace_id: WorkspaceId,
    connection_id: uuid.UUID,
    container: ContainerDep,
    actor: ActorDep,
) -> JobOut:
    return JobOut.of(
        connections.request_sync(container, actor, str(workspace_id), str(connection_id))
    )


@router.get(
    "/workspaces/{workspace_id}/connections/{connection_id}/qbo-accounts",
    response_model=QboAccountsOut,
)
def qbo_accounts(
    workspace_id: WorkspaceId,
    connection_id: uuid.UUID,
    container: ContainerDep,
    actor: ActorDep,
) -> QboAccountsOut:
    """QuickBooks bank accounts seen at the last sync, for account mapping."""
    accounts = connections.qbo_accounts(container, actor, str(workspace_id), str(connection_id))
    return QboAccountsOut(accounts=[dict(a) for a in accounts])


@router.put(
    "/workspaces/{workspace_id}/connections/{connection_id}/account-mappings",
    response_model=AccountMappingOut,
)
def map_account(
    workspace_id: WorkspaceId,
    connection_id: uuid.UUID,
    body: AccountMappingIn,
    container: ContainerDep,
    actor: ActorDep,
) -> AccountMappingOut:
    """Admin. Map a ledger bank account to the QuickBooks bank account payments deposit to."""
    mapping = connections.map_account(
        container,
        actor,
        str(workspace_id),
        account_id=body.account_id,
        connection_id=str(connection_id),
        external_account_id=body.external_account_id,
        external_account_name=body.external_account_name,
    )
    return AccountMappingOut.of(mapping)


@router.post(
    "/workspaces/{workspace_id}/connections/{connection_id}/disconnect",
    response_model=ConnectionOut,
)
def disconnect(
    workspace_id: WorkspaceId,
    connection_id: uuid.UUID,
    container: ContainerDep,
    actor: ActorDep,
) -> ConnectionOut:
    """Admin. Marks the connection disconnected (no further syncs or postings), revokes access
    at the provider and purges the stored credentials. If the provider refuses or cannot be
    reached, the connection stays disconnected, its encrypted credentials are kept, the error
    is returned, and repeating the request retries the revocation."""
    return ConnectionOut.of(
        connections.disconnect(container, actor, str(workspace_id), str(connection_id))
    )
