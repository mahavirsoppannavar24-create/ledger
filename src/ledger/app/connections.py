"""Connected sources: Plaid bank feeds and QuickBooks Online.

Credentials live only in the store's encrypted credential rows; gateways are stateless and
receive tokens per call. Credential rows are locked in one order everywhere (access token
first, then refresh token) and always before the workspace chain head. No provider call is
made while the chain head is held: that lock serialises every writer of the workspace.

* QBO refresh tokens rotate and the previous one stops working, so ``qbo_access_token`` refreshes
  in its own short transaction holding both credential rows. A second worker blocks, then reads
  the rotated token. If the process dies after Intuit answered but before the commit, the
  rotated token is lost and the next refresh fails with ``invalid_grant``: the connection moves
  to ``reauthorization_required``. Intuit can also invalidate an access token before its stored
  expiry; a 401 forces one refresh and one retry (``with_qbo_access``).
* Syncs fetch from the provider outside any transaction, then apply in one short transaction
  that holds a credential row of the connection and re-reads the cursor. That makes concurrent
  syncs of one connection safe: a QuickBooks snapshot older than the one already applied is
  discarded (never applied over newer data, never closing items it could not have seen), and a
  Plaid drain whose starting cursor was advanced meanwhile is repeated from the new cursor. The
  cursor is stored in the transaction that stores the data, so a crash never advances it past
  unstored data.

Sync jobs are deduplicated per connection and minute: a webhook burst enqueues one job, while
an update arriving during a running sync still gets its own job (a deduplication key that also
matched the running job would swallow it). Two jobs of one connection may therefore run at the
same time; the apply rules above keep that harmless.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Final

from ledger.app.authz import Permission, require
from ledger.app.common import WORKER_ACTOR
from ledger.app.container import AppContainer
from ledger.contracts.providers import BankFeedSync, PlaidLinkToken, QboEntity, QboSnapshot
from ledger.contracts.store import (
    AccountMapping,
    BankAccountRecord,
    ConnectionRecord,
    ConnectionStatus,
    CredentialHandle,
    CredentialKind,
    EventType,
    JobKind,
    JobRecord,
    Lease,
    NewEvent,
    OAuthState,
    Provider,
    RunScope,
    SourceRejection,
    SourceRejectionRecord,
    Store,
    UnitOfWork,
)
from ledger.domain import Actor, OpenItem, SourceSystem
from ledger.errors import (
    ConflictError,
    InputError,
    LedgerError,
    NotFound,
    PermissionDenied,
    ProviderError,
    ReauthorizationRequired,
)

log = logging.getLogger("ledger.app.connections")

OAUTH_STATE_TTL: Final = timedelta(minutes=10)
ACCESS_TOKEN_MARGIN: Final = timedelta(minutes=5)
QBO_CDC_MAX_AGE: Final = timedelta(days=29)  # CDC looks back at most 30 days
QBO_CDC_OVERLAP: Final = timedelta(minutes=5)
PLAID_CURSOR_STREAM: Final = "transactions"
QBO_CURSOR_STREAM: Final = "qbo_changed_since"
MAX_ACCOUNT_DISCOVERY_PASSES: Final = 3
MAX_CURSOR_RACES: Final = 3
SYNC_DEDUPE_BUCKET_SECONDS: Final = 60
QBO_UNAUTHORIZED: Final = "unauthorized"  # provider_code of an HTTP 401 (integrations.qbo)
# Plaid error codes meaning the Item no longer exists for this access token: a removal that
# meets them has nothing left to remove.
PLAID_ITEM_GONE: Final = frozenset({"ITEM_NOT_FOUND", "INVALID_ACCESS_TOKEN"})
QBO_ITEM_ENTITIES: Final = frozenset(
    {QboEntity.INVOICE, QboEntity.BILL, QboEntity.CREDIT_MEMO, QboEntity.VENDOR_CREDIT}
)

CREDENTIAL_KINDS: Final = {
    Provider.PLAID: (CredentialKind.PLAID_ACCESS_TOKEN,),
    # Lock order: access token first, then refresh token.
    Provider.QBO: (CredentialKind.QBO_ACCESS_TOKEN, CredentialKind.QBO_REFRESH_TOKEN),
}


def _secret(handle: CredentialHandle) -> str | None:
    """The stored secret, or None when absent or purged."""
    current = handle.current
    if current is None or not current.value:
        return None
    return current.value


def sync_dedupe_key(connection_id: str, now: datetime) -> str:
    return f"sync:{connection_id}:{int(now.timestamp()) // SYNC_DEDUPE_BUCKET_SECONDS}"


def enqueue_sync(uow: UnitOfWork, connection: ConnectionRecord, now: datetime) -> JobRecord:
    kind = JobKind.SYNC_PLAID if connection.provider is Provider.PLAID else JobKind.SYNC_QBO
    return uow.jobs.enqueue(
        kind,
        {"connection_id": connection.connection_id},
        dedupe_key=sync_dedupe_key(connection.connection_id, now),
    )


def _connection(uow: UnitOfWork, connection_id: str) -> ConnectionRecord:
    connection = uow.connections.get(connection_id)
    if connection is None:
        raise NotFound(f"connection {connection_id} not found")
    return connection


def _require_usable(connection: ConnectionRecord) -> None:
    if connection.status is ConnectionStatus.REAUTHORIZATION_REQUIRED:
        raise ReauthorizationRequired(
            connection.provider.value,
            f"connection {connection.connection_id} must be re-authorised: "
            f"{connection.status_reason or 'credentials rejected'}",
        )
    if connection.status is ConnectionStatus.DISCONNECTED:
        raise ConflictError(f"connection {connection.connection_id} is disconnected")


# Appended to a Plaid connection's reauthorisation reason: linking the bank again would create a
# second Item whose history is imported again under new transaction ids.
PLAID_REAUTH_REMEDY: Final = (
    "; re-authenticate this connection through Plaid Link in update mode "
    "(plaid/update-link-token), not by linking the bank again"
)


def reauthorization_reason(provider: Provider, reason: str) -> str:
    """Status reason for a connection that needs a human, naming the remedy (500 chars max)."""
    if provider is Provider.PLAID:
        return reason[: 500 - len(PLAID_REAUTH_REMEDY)] + PLAID_REAUTH_REMEDY
    return reason[:500]


def mark_reauthorization_required(
    c: AppContainer, workspace_id: str, connection_id: str, reason: str
) -> None:
    """Separate transaction: the failing operation's own transaction is rolled back."""
    with c.require_store().unit_of_work(workspace_id, WORKER_ACTOR) as uow:
        connection = uow.connections.get(connection_id)
        if connection is not None and connection.status is ConnectionStatus.ACTIVE:
            uow.connections.set_status(
                connection_id,
                ConnectionStatus.REAUTHORIZATION_REQUIRED,
                reauthorization_reason(connection.provider, reason),
            )


# ============================================================================================
# Listing, triggering, mapping
# ============================================================================================


def list_connections(
    c: AppContainer, actor: Actor, workspace_id: str
) -> Sequence[ConnectionRecord]:
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        return list(uow.connections.list())


def list_rejections(
    c: AppContainer, actor: Actor, workspace_id: str, connection_id: str, *, limit: int = 200
) -> Sequence[SourceRejectionRecord]:
    """Provider records the connection's syncs could not import, most recently seen first."""
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        _connection(uow, connection_id)
        return list(uow.connections.list_rejections(connection_id, limit=limit))


def request_sync(c: AppContainer, actor: Actor, workspace_id: str, connection_id: str) -> JobRecord:
    require(actor, Permission.SYNC)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        connection = _connection(uow, connection_id)
        if connection.provider is Provider.PLAID:
            c.require_plaid()
        else:
            c.require_qbo()
        _require_usable(connection)
        return enqueue_sync(uow, connection, c.clock.now())


def map_account(
    c: AppContainer,
    actor: Actor,
    workspace_id: str,
    *,
    account_id: str,
    connection_id: str,
    external_account_id: str,
    external_account_name: str,
) -> AccountMapping:
    """Record which QuickBooks bank account a ledger bank account posts to (write-back)."""
    require(actor, Permission.MANAGE_CONNECTIONS)
    if not external_account_id.strip() or not external_account_name.strip():
        raise InputError("external account id and name are required")
    mapping = AccountMapping(
        account_id=account_id,
        connection_id=connection_id,
        external_account_id=external_account_id.strip(),
        external_account_name=external_account_name.strip(),
    )
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        connection = _connection(uow, connection_id)
        if connection.provider is not Provider.QBO:
            raise InputError("account mappings target a QuickBooks connection")
        if account_id not in {a.account_id for a in uow.sources.list_bank_accounts()}:
            raise NotFound(f"bank account {account_id} not found")
        uow.connections.map_account(mapping)
    return mapping


def qbo_accounts(
    c: AppContainer, actor: Actor, workspace_id: str, connection_id: str
) -> Sequence[dict[str, Any]]:
    """QuickBooks accounts as reported by the most recent sync (recorded in its audit event),
    so an administrator can choose mapping targets without another provider call."""
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        _connection(uow, connection_id)
        events = uow.events.list(
            event_type=EventType.SOURCE_SYNCED.value, subject_id=connection_id, limit=1000
        )
    for event in sorted(events, key=lambda e: e.seq, reverse=True):
        payload = _event_payload(event.body)
        accounts = payload.get("accounts")
        if isinstance(accounts, list):
            return [a for a in accounts if isinstance(a, dict)]
    return []


def _event_payload(body: str) -> dict[str, Any]:
    try:
        decoded = json.loads(body)
    except ValueError:
        return {}
    payload = decoded.get("payload") if isinstance(decoded, dict) else None
    return payload if isinstance(payload, dict) else {}


def _revoke_at_provider(
    c: AppContainer, provider: Provider, stored: dict[CredentialKind, str | None]
) -> None:
    if provider is Provider.PLAID:
        token = stored[CredentialKind.PLAID_ACCESS_TOKEN]
        if token is None:
            return
        try:
            c.require_plaid().remove_item(access_token=token)
        except ProviderError as exc:
            if exc.provider_code not in PLAID_ITEM_GONE:
                raise
        return
    # Revoking the refresh token revokes the whole grant, access tokens included; Intuit
    # answers success for a token that is already revoked.
    token = stored[CredentialKind.QBO_REFRESH_TOKEN] or stored[CredentialKind.QBO_ACCESS_TOKEN]
    if token is not None:
        c.require_qbo().revoke(token=token)


def disconnect(
    c: AppContainer, actor: Actor, workspace_id: str, connection_id: str
) -> ConnectionRecord:
    """Stop using a connection, revoke its access at the provider, purge the stored secrets.

    1. One transaction, holding the credential rows: the connection becomes DISCONNECTED and
       the secrets needed for revocation are read. From that commit on no sync, webhook,
       refresh or posting uses the connection (each re-checks the status under the same rows).
    2. Outside any transaction: the provider revokes (Plaid ``/item/remove``; Intuit token
       revocation). An Item Plaid no longer knows counts as removed.
    3. One transaction: the credentials are purged and the status reason records the outcome.

    If revocation fails the connection stays DISCONNECTED, its encrypted credentials are kept
    (they are the only means to revoke the grant), the status reason says so and the provider
    error is raised. Repeating the request retries the revocation and completes the purge; once
    purged, repeating it is a no-op.
    """
    require(actor, Permission.MANAGE_CONNECTIONS)
    store = c.require_store()
    with store.unit_of_work(workspace_id, actor) as uow:
        connection = _connection(uow, connection_id)
        provider = connection.provider
        if provider is Provider.PLAID:
            c.require_plaid()
        else:
            c.require_qbo()
        stored = {
            kind: _secret(uow.connections.lock_credential(connection_id, kind))
            for kind in CREDENTIAL_KINDS[provider]
        }
        if all(value is None for value in stored.values()):
            if connection.status is ConnectionStatus.DISCONNECTED:
                return connection
            return uow.connections.set_status(
                connection_id,
                ConnectionStatus.DISCONNECTED,
                f"disconnected by {actor.subject}; no credentials were stored",
            )
        uow.connections.set_status(
            connection_id,
            ConnectionStatus.DISCONNECTED,
            f"disconnected by {actor.subject}; revoking access at {provider.value}",
        )
    try:
        _revoke_at_provider(c, provider, stored)
    except LedgerError as exc:
        reason = (
            f"disconnected by {actor.subject}; revoking access at {provider.value} failed "
            f"({exc.code}); the encrypted credentials are kept until revocation succeeds: "
            "disconnect again to retry"
        )
        with store.unit_of_work(workspace_id, actor) as uow:
            uow.connections.set_status(connection_id, ConnectionStatus.DISCONNECTED, reason[:500])
        log.warning(
            "provider revocation failed; connection disconnected, credentials kept",
            extra={"connection_id": connection_id, "provider": provider.value, "error": exc.code},
        )
        raise
    with store.unit_of_work(workspace_id, actor) as uow:
        for kind in CREDENTIAL_KINDS[provider]:
            uow.connections.lock_credential(connection_id, kind).purge()
        return uow.connections.set_status(
            connection_id,
            ConnectionStatus.DISCONNECTED,
            f"disconnected by {actor.subject}; access revoked at {provider.value} and stored "
            "credentials purged",
        )


# ============================================================================================
# Plaid Link
# ============================================================================================


def _plaid_user(workspace_id: str, actor: Actor) -> str:
    # Plaid's client_user_id identifies the end user without personal data.
    return hashlib.sha256(f"{workspace_id}|{actor.subject}".encode()).hexdigest()[:32]


def plaid_link_token(c: AppContainer, actor: Actor, workspace_id: str) -> PlaidLinkToken:
    """A Link token for connecting a new bank (a new Plaid Item).

    Not for repairing an existing connection: a second Item for the same bank login gets new
    account and transaction ids, so its history would be imported again as different bank
    movements. A connection that needs re-authentication uses ``plaid_update_link_token``.
    """
    require(actor, Permission.MANAGE_CONNECTIONS)
    plaid = c.require_plaid()
    c.require_credential_storage()
    with c.require_store().unit_of_work(workspace_id, actor):
        pass  # proves the workspace exists before a provider call is made
    return plaid.create_link_token(client_user_id=_plaid_user(workspace_id, actor))


def _plaid_access_token(c: AppContainer, workspace_id: str, connection_id: str) -> str:
    """The stored access token of a Plaid connection that is not disconnected."""
    with c.require_store().unit_of_work(workspace_id, WORKER_ACTOR) as uow:
        handle = uow.connections.lock_credential(connection_id, CredentialKind.PLAID_ACCESS_TOKEN)
        connection = _connection(uow, connection_id)
        if connection.provider is not Provider.PLAID:
            raise InputError(f"connection {connection_id} is not a Plaid connection")
        if connection.status is ConnectionStatus.DISCONNECTED:
            raise ConflictError(
                f"connection {connection_id} is disconnected; link the bank again to create a "
                "new connection"
            )
        token = _secret(handle)
    if token is None:
        raise ConflictError(f"connection {connection_id} has no stored access token")
    return token


def plaid_update_link_token(
    c: AppContainer, actor: Actor, workspace_id: str, connection_id: str
) -> PlaidLinkToken:
    """A Link token in update mode for an existing connection's Item.

    This is Plaid's remedy for ITEM_LOGIN_REQUIRED (credentials changed, MFA expired) and for
    PENDING_EXPIRATION / PENDING_DISCONNECT (consent about to lapse): the account holder
    re-authenticates and the Item keeps its item id, account ids, transaction ids and access
    token, so the bank history stays one set of records. After Link reports success the client
    calls ``plaid_update_complete``; there is no public token to exchange.
    """
    require(actor, Permission.MANAGE_CONNECTIONS)
    plaid = c.require_plaid()
    c.require_credential_storage()
    token = _plaid_access_token(c, workspace_id, connection_id)
    try:
        return plaid.create_link_token(
            client_user_id=_plaid_user(workspace_id, actor), access_token=token
        )
    except ProviderError as exc:
        if exc.provider_code in PLAID_ITEM_GONE:
            mark_plaid_item_gone(c, workspace_id, connection_id, exc.provider_code or "")
        raise


def plaid_update_complete(
    c: AppContainer, actor: Actor, workspace_id: str, connection_id: str
) -> ConnectionSetup:
    """Record that Link in update mode finished: confirm with ``/item/get`` that Plaid no
    longer reports an Item error, make the connection active (clearing any expiry warning) and
    queue a sync. If Plaid still reports an error the connection is left as it is and the error
    is returned: a client's word that Link succeeded is not evidence that the Item works."""
    require(actor, Permission.MANAGE_CONNECTIONS)
    plaid = c.require_plaid()
    token = _plaid_access_token(c, workspace_id, connection_id)
    try:
        status = plaid.item_status(access_token=token)
    except ProviderError as exc:
        if exc.provider_code in PLAID_ITEM_GONE:
            mark_plaid_item_gone(c, workspace_id, connection_id, exc.provider_code or "")
        raise
    if status.error_code is not None:
        raise ConflictError(
            f"Plaid still reports {status.error_code} for this connection; complete Link in "
            "update mode first"
        )
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        uow.connections.lock_credential(connection_id, CredentialKind.PLAID_ACCESS_TOKEN)
        connection = _connection(uow, connection_id)
        if connection.status is ConnectionStatus.DISCONNECTED:
            raise ConflictError(f"connection {connection_id} was disconnected meanwhile")
        if connection.external_id != status.item_id:
            raise ConflictError("the stored access token belongs to a different Plaid Item")
        connection = uow.connections.set_status(connection_id, ConnectionStatus.ACTIVE, None)
        job = enqueue_sync(uow, connection, c.clock.now())
    return ConnectionSetup(connection, job)


def mark_plaid_item_gone(c: AppContainer, workspace_id: str, connection_id: str, code: str) -> None:
    """Plaid no longer knows the Item for the stored access token (removed at the bank or in
    Plaid's dashboard, or the token is invalid): nothing can repair it, not even update mode.
    The connection becomes DISCONNECTED (final) and the useless token is purged, in a separate
    transaction from the failing operation. Linking the bank again creates a new connection."""
    with c.require_store().unit_of_work(workspace_id, WORKER_ACTOR) as uow:
        handle = uow.connections.lock_credential(connection_id, CredentialKind.PLAID_ACCESS_TOKEN)
        connection = uow.connections.get(connection_id)
        if connection is None or connection.status is ConnectionStatus.DISCONNECTED:
            return
        handle.purge()
        uow.connections.set_status(
            connection_id,
            ConnectionStatus.DISCONNECTED,
            f"Plaid reported {code}: the Item no longer exists for the stored access token; "
            "link the bank again",
        )


@dataclass(frozen=True, slots=True)
class ConnectionSetup:
    connection: ConnectionRecord
    sync_job: JobRecord


def plaid_exchange(
    c: AppContainer,
    actor: Actor,
    workspace_id: str,
    *,
    public_token: str,
    display_name: str | None = None,
) -> ConnectionSetup:
    """Exchange a Link public token, store the access token encrypted, enqueue the first sync.

    The exchange happens before the transaction (no lock held across the provider call). If the
    process dies between the two the Item exists at Plaid without a ledger connection; linking
    again creates a new Item, so nothing is corrupted.
    """
    require(actor, Permission.MANAGE_CONNECTIONS)
    plaid = c.require_plaid()
    c.require_credential_storage()
    if not public_token.strip():
        raise InputError("public_token is required")
    store = c.require_store()
    with store.unit_of_work(workspace_id, actor):
        pass  # workspace exists
    credentials = plaid.exchange_public_token(public_token.strip())
    with store.unit_of_work(workspace_id, actor) as uow:
        connection = uow.connections.create(Provider.PLAID, credentials.item_id, display_name)
        handle = uow.connections.lock_credential(
            connection.connection_id, CredentialKind.PLAID_ACCESS_TOKEN
        )
        handle.replace(credentials.access_token, None)
        if connection.status is not ConnectionStatus.ACTIVE:
            connection = uow.connections.set_status(
                connection.connection_id, ConnectionStatus.ACTIVE, None
            )
        job = enqueue_sync(uow, connection, c.clock.now())
    return ConnectionSetup(connection, job)


# ============================================================================================
# QuickBooks OAuth
# ============================================================================================


@dataclass(frozen=True, slots=True)
class OAuthStart:
    authorization_url: str
    state: str
    expires_at: datetime


def _safe_return_to(return_to: str | None) -> str | None:
    """Only same-origin relative paths: the callback must never become an open redirect."""
    if return_to is None or not return_to.strip():
        return None
    value = return_to.strip()
    if not value.startswith("/") or value.startswith("//") or "\\" in value or len(value) > 500:
        raise InputError("return_to must be a relative path on this site")
    return value


def qbo_start(
    c: AppContainer, actor: Actor, workspace_id: str, *, return_to: str | None = None
) -> OAuthStart:
    require(actor, Permission.MANAGE_CONNECTIONS)
    qbo = c.require_qbo()
    c.require_credential_storage()
    # The workspace id is carried in the state (not secret) so the callback, which arrives on a
    # workspace-independent URL, can find the single-use state row; the random part is the
    # unguessable CSRF token.
    state = f"{workspace_id}.{secrets.token_urlsafe(32)}"
    expires = c.clock.now() + OAUTH_STATE_TTL
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        uow.connections.create_oauth_state(
            OAuthState(
                state=state,
                provider=Provider.QBO,
                workspace_id=workspace_id,
                created_by=actor.subject,
                expires_at=expires,
                return_to=_safe_return_to(return_to),
            )
        )
    return OAuthStart(qbo.authorization_url(state=state), state, expires)


@dataclass(frozen=True, slots=True)
class OAuthCompletion:
    connection: ConnectionRecord
    sync_job: JobRecord
    return_to: str | None


def workspace_of_state(state: str) -> str:
    workspace_id, sep, token = state.partition(".")
    try:
        uuid.UUID(workspace_id)
    except ValueError:
        raise InputError("malformed OAuth state") from None
    if not sep or len(token) < 32:
        raise InputError("malformed OAuth state")
    return workspace_id


def qbo_callback(
    c: AppContainer,
    actor: Actor,
    *,
    state: str,
    code: str | None,
    realm_id: str | None,
    error: str | None = None,
) -> OAuthCompletion:
    require(actor, Permission.MANAGE_CONNECTIONS)
    qbo = c.require_qbo()
    c.require_credential_storage()
    workspace_id = workspace_of_state(state)
    store = c.require_store()
    # Consume first, in its own transaction: the state is single-use even if what follows fails.
    with store.unit_of_work(workspace_id, actor) as uow:
        oauth = uow.connections.consume_oauth_state(state, c.clock.now())
    if oauth.provider is not Provider.QBO or oauth.workspace_id != workspace_id:
        raise InputError("OAuth state does not belong to a QuickBooks authorisation")
    if oauth.created_by != actor.subject:
        raise PermissionDenied("this authorisation was started by another user")
    if error:
        raise InputError(f"QuickBooks authorisation was not granted: {error[:200]}")
    if not code or not realm_id:
        raise InputError("callback is missing code or realmId")
    tokens = qbo.exchange_code(code=code, realm_id=realm_id)
    with store.unit_of_work(workspace_id, actor) as uow:
        connection = uow.connections.create(Provider.QBO, realm_id, None)
        access = uow.connections.lock_credential(
            connection.connection_id, CredentialKind.QBO_ACCESS_TOKEN
        )
        refresh = uow.connections.lock_credential(
            connection.connection_id, CredentialKind.QBO_REFRESH_TOKEN
        )
        refresh.replace(tokens.refresh_token, tokens.refresh_expires_at)
        access.replace(tokens.access_token, tokens.access_expires_at)
        if connection.status is not ConnectionStatus.ACTIVE:
            connection = uow.connections.set_status(
                connection.connection_id, ConnectionStatus.ACTIVE, None
            )
        job = enqueue_sync(uow, connection, c.clock.now())
    return OAuthCompletion(connection, job, oauth.return_to)


def qbo_access_token(
    c: AppContainer, workspace_id: str, connection_id: str, *, rejected: str | None = None
) -> tuple[str, str]:
    """A valid access token and the realm id, refreshing (and rotating the refresh token) under
    the credential row locks when the stored access token is missing or about to expire.

    ``rejected`` is a token QuickBooks just answered 401 for: a refresh is forced unless the
    stored token already differs from it (another worker refreshed meanwhile), so concurrent
    401s cause one rotation, not one per worker.
    """
    qbo = c.require_qbo()
    try:
        with c.require_store().unit_of_work(workspace_id, WORKER_ACTOR) as uow:
            access = uow.connections.lock_credential(connection_id, CredentialKind.QBO_ACCESS_TOKEN)
            # Status is read under the credential row, which disconnect also holds while it
            # marks the connection: no refresh can slip in after a disconnect.
            connection = _connection(uow, connection_id)
            if connection.provider is not Provider.QBO:
                raise InputError(f"connection {connection_id} is not a QuickBooks connection")
            _require_usable(connection)
            current = access.current
            value = _secret(access)
            now = c.clock.now()
            if (
                current is not None
                and value is not None
                and value != rejected
                and current.expires_at is not None
                and current.expires_at - now > ACCESS_TOKEN_MARGIN
            ):
                return value, connection.external_id
            refresh = uow.connections.lock_credential(
                connection_id, CredentialKind.QBO_REFRESH_TOKEN
            )
            refresh_token = _secret(refresh)
            if refresh_token is None:
                raise ReauthorizationRequired("qbo", "no refresh token is stored")
            tokens = qbo.refresh(refresh_token=refresh_token)
            refresh.replace(tokens.refresh_token, tokens.refresh_expires_at)
            access.replace(tokens.access_token, tokens.access_expires_at)
            return tokens.access_token, connection.external_id
    except ReauthorizationRequired as exc:
        mark_reauthorization_required(c, workspace_id, connection_id, str(exc))
        raise


def with_qbo_access[T](
    c: AppContainer,
    workspace_id: str,
    connection_id: str,
    call: Callable[[str, str], T],
) -> T:
    """``call(access_token, realm_id)``; on HTTP 401 one forced refresh and one retry.

    Intuit can invalidate an access token before its stored expiry (the app reconnected in
    QuickBooks, a revocation, another deployment refreshing with the same grant, clock skew).
    The transport reports that as ``ProviderError(provider_code="unauthorized")``. The forced
    refresh either yields a working token or, when the grant itself is gone, fails with
    ``invalid_grant`` and marks the connection ``reauthorization_required``. A 401 for a token
    refreshed a moment ago means the grant does not reach this company: also
    ``reauthorization_required``, so the operator sees a re-authorise prompt instead of opaque
    failures. Retrying is safe: reads are idempotent and writes carry a ``requestid``.
    """
    token, realm_id = qbo_access_token(c, workspace_id, connection_id)
    try:
        return call(token, realm_id)
    except ProviderError as exc:
        if exc.provider_code != QBO_UNAUTHORIZED:
            raise
        log.info(
            "QuickBooks rejected the access token; refreshing once",
            extra={"connection_id": connection_id, "request_id": exc.request_id},
        )
    token, realm_id = qbo_access_token(c, workspace_id, connection_id, rejected=token)
    try:
        return call(token, realm_id)
    except ProviderError as exc:
        if exc.provider_code != QBO_UNAUTHORIZED:
            raise
        reason = (
            "QuickBooks rejected a freshly refreshed access token (HTTP 401); the connection "
            "must be re-authorised"
        )
        mark_reauthorization_required(c, workspace_id, connection_id, reason)
        raise ReauthorizationRequired(
            "qbo",
            reason,
            status=exc.status,
            provider_code=QBO_UNAUTHORIZED,
            request_id=exc.request_id,
        ) from exc


# ============================================================================================
# Worker: synchronisation
# ============================================================================================


def _plaid_accounts(uow: UnitOfWork, connection_id: str) -> dict[str, str]:
    return {
        a.external_id: a.account_id
        for a in uow.sources.list_bank_accounts()
        if a.connection_id == connection_id
        and a.source_system is SourceSystem.PLAID
        and a.external_id
    }


@dataclass
class _PlaidDrain:
    sync: BankFeedSync
    created: list[BankAccountRecord]
    unmappable: dict[str, str]


def _usable_plaid(uow: UnitOfWork, connection_id: str) -> ConnectionRecord:
    connection = _connection(uow, connection_id)
    if connection.provider is not Provider.PLAID:
        raise InputError(f"connection {connection_id} is not a Plaid connection")
    _require_usable(connection)
    return connection


def _drain_plaid(
    c: AppContainer,
    store: Store,
    workspace_id: str,
    connection: ConnectionRecord,
    access_token: str,
    *,
    cursor: str | None,
    drain: _PlaidDrain | None,
) -> _PlaidDrain:
    """Drain ``/transactions/sync`` from ``cursor`` with no transaction open.

    Transactions of accounts ledger does not know yet are not returned as records, so when the
    drain reports new accounts they are created in a short transaction of their own and the
    drain is repeated from the same cursor. The cursor is never advanced past transactions that
    were not stored.
    """
    plaid = c.require_plaid()
    connection_id = connection.connection_id
    created = drain.created if drain else []
    unmappable = drain.unmappable if drain else {}
    for _ in range(MAX_ACCOUNT_DISCOVERY_PASSES):
        with store.unit_of_work(workspace_id, WORKER_ACTOR) as uow:
            mapping = _plaid_accounts(uow, connection_id)
        sync = plaid.sync_transactions(
            access_token=access_token,
            cursor=cursor,
            ledger_account_ids=mapping,
            item_id=connection.external_id,
        )
        new = [
            a
            for a in sync.accounts
            if a.account_id not in mapping and a.account_id not in unmappable
        ]
        if not new:
            return _PlaidDrain(sync, created, unmappable)
        with store.unit_of_work(workspace_id, WORKER_ACTOR) as uow:
            _usable_plaid(uow, connection_id)
            for account in new:
                if account.currency is None:
                    unmappable[account.account_id] = "no ISO currency code"
                    continue
                label = account.name + (f" ({account.mask})" if account.mask else "")
                created.append(
                    uow.sources.ensure_bank_account(
                        display_name=label,
                        currency=account.currency,
                        source_system=SourceSystem.PLAID,
                        external_id=account.account_id,
                        connection_id=connection_id,
                    )
                )
    raise ProviderError(
        "plaid",
        "new accounts kept appearing during synchronisation; will retry",
        retryable=True,
    )


def execute_plaid_sync(c: AppContainer, lease: Lease) -> None:
    """Drain outside any transaction, then store everything and the new cursor in one short
    transaction that holds the access-token row and re-reads the cursor.

    If another sync of the connection stored a newer cursor meanwhile, this drain started from
    stale state (its added/modified/removed are relative to the old cursor and may predate the
    other sync's data), so it is discarded and repeated from the stored cursor.
    """
    job = lease.job
    connection_id = str(job.payload["connection_id"])
    c.require_plaid()
    store = c.require_store()
    drain: _PlaidDrain | None = None
    try:
        for _ in range(MAX_CURSOR_RACES):
            with store.unit_of_work(job.workspace_id, WORKER_ACTOR) as uow:
                handle = uow.connections.lock_credential(
                    connection_id, CredentialKind.PLAID_ACCESS_TOKEN
                )
                connection = _usable_plaid(uow, connection_id)
                access_token = _secret(handle)
                if access_token is None:
                    raise ReauthorizationRequired("plaid", "no access token is stored")
                cursor = uow.connections.get_cursor(connection_id, PLAID_CURSOR_STREAM)
            drain = _drain_plaid(
                c, store, job.workspace_id, connection, access_token, cursor=cursor, drain=drain
            )
            with store.unit_of_work(job.workspace_id, WORKER_ACTOR) as uow:
                uow.connections.lock_credential(connection_id, CredentialKind.PLAID_ACCESS_TOKEN)
                _usable_plaid(uow, connection_id)
                if uow.connections.get_cursor(connection_id, PLAID_CURSOR_STREAM) != cursor:
                    log.info(
                        "another sync advanced the Plaid cursor; draining again",
                        extra={"connection_id": connection_id, "job_id": job.job_id},
                    )
                    continue
                _store_plaid_drain(uow, connection_id, cursor, drain)
                uow.jobs.complete(job.job_id, lease.fence)
                return
        raise ProviderError(
            "plaid",
            "other synchronisations of this connection kept advancing the cursor; will retry",
            retryable=True,
        )
    except ReauthorizationRequired as exc:
        mark_reauthorization_required(c, job.workspace_id, connection_id, str(exc))
        raise
    except ProviderError as exc:
        if exc.provider_code in PLAID_ITEM_GONE:
            mark_plaid_item_gone(c, job.workspace_id, connection_id, exc.provider_code or "")
        raise


def _plaid_rejections(sync: BankFeedSync) -> list[SourceRejection]:
    return [
        SourceRejection(
            external_id=s.plaid_transaction_id,
            reason=s.reason,
            details={
                "plaid_account_id": s.plaid_account_id,
                "date": s.date,
                "amount_text": s.amount_text,
                "currency_code": s.currency_code,
                "description": s.description,
            },
        )
        for s in sync.skipped
    ]


def _store_plaid_drain(
    uow: UnitOfWork, connection_id: str, cursor: str | None, drain: _PlaidDrain
) -> None:
    sync = drain.sync
    summary = uow.sources.upsert_transactions([*sync.added, *sync.modified])
    removed = uow.sources.mark_transactions_removed(list(sync.removed))
    # Rejected records are stored with the cursor: the cursor moves past them (Plaid will not
    # send them again unless they change), so this row is what keeps them reviewable.
    rejected = uow.connections.record_rejections(connection_id, _plaid_rejections(sync))
    uow.connections.set_cursor(connection_id, PLAID_CURSOR_STREAM, sync.next_cursor)
    uow.events.append(
        NewEvent(
            EventType.SOURCE_SYNCED,
            {
                "provider": Provider.PLAID.value,
                "connection_id": connection_id,
                # Marks this as the job's summary (see EventType): the first sync of a
                # connection drains from no cursor, later ones continue from the cursor.
                "mode": "initial" if cursor is None else "incremental",
                "added": len(sync.added),
                "modified": len(sync.modified),
                "removed": len(sync.removed),
                "created": summary.created,
                "updated": summary.updated,
                "unchanged": summary.unchanged,
                "marked_removed": removed.removed,
                "pages": sync.pages,
                "restarts": sync.restarts,
                "update_status": sync.update_status,
                "accounts_created": [a.account_id for a in drain.created],
                "accounts_unmappable": [
                    {"plaid_account_id": k, "reason": v}
                    for k, v in sorted(drain.unmappable.items())
                ],
                "skipped": [
                    {"id": r.plaid_transaction_id, "reason": r.reason} for r in sync.skipped
                ],
                "rejections_new": rejected,
            },
            subject_ids=(connection_id,),
        )
    )


def _find_qbo_item(
    uow: UnitOfWork, realm_id: str, entity: QboEntity, external_id: str
) -> OpenItem | None:
    """QuickBooks numbers each entity type separately (Invoice 12 and Bill 12 can coexist), so
    the lookup always names the type."""
    return uow.sources.find_item_by_source(
        SourceSystem.QBO, realm_id, external_id, external_type=entity.value
    )


def _apply_qbo_snapshot(
    uow: UnitOfWork,
    connection: ConnectionRecord,
    snapshot: QboSnapshot,
    *,
    full: bool,
    today: date,
) -> dict[str, int]:
    parties = uow.sources.upsert_counterparties(snapshot.counterparties)
    items = uow.sources.upsert_items(snapshot.items)
    to_close = set(snapshot.closed_item_ids)
    for entity, external_id in snapshot.deleted:
        if entity not in QBO_ITEM_ENTITIES:
            continue  # parties stay: history refers to them
        found = _find_qbo_item(uow, connection.external_id, entity, external_id)
        if found is not None:
            to_close.add(found.item_id)
    if full:
        # A full snapshot lists open items only: an item of this company that is open in the
        # ledger but absent from it was settled or deleted in QuickBooks meanwhile. Items the
        # gateway could not represent are absent for another reason and stay as they are.
        present = {i.item_id for i in snapshot.items}
        unrepresentable = {
            found.item_id
            for entity, eid, _ in snapshot.skipped
            if (found := _find_qbo_item(uow, connection.external_id, entity, eid)) is not None
        }
        current = uow.runs.load_engine_input(
            RunScope(account_ids=(), as_of=today, booked_from=today, booked_to=today)
        )
        for item in current.items:
            if (
                item.source.system is SourceSystem.QBO
                and item.source.scope == connection.external_id
                and item.item_id not in present
                and item.item_id not in unrepresentable
            ):
                to_close.add(item.item_id)
    closed = uow.sources.close_items(sorted(to_close))
    rejected = uow.connections.record_rejections(
        connection.connection_id,
        [
            SourceRejection(
                external_id=f"{entity.value}:{eid}",
                reason=reason,
                details={"entity": entity.value, "id": eid},
            )
            for entity, eid, reason in snapshot.skipped
        ],
    )
    return {
        "rejections_new": rejected,
        "counterparties_created": parties.created,
        "counterparties_updated": parties.updated,
        "items_created": items.created,
        "items_updated": items.updated,
        "items_unchanged": items.unchanged,
        "items_closed": closed.updated,
        "items_skipped": len(snapshot.skipped),
    }


def _cursor_time(cursor: str | None) -> datetime | None:
    return datetime.fromisoformat(cursor) if cursor else None


def execute_qbo_sync(c: AppContainer, lease: Lease) -> None:
    """Fetch outside any transaction (CDC since the stored cursor, or a full snapshot), then
    apply in one transaction that holds the refresh-token row of the connection.

    That row serialises the appliers of one connection (and their refreshes). Under it the
    stored cursor is re-read: a snapshot not newer than the one already applied is discarded
    and recorded, never applied. Applying it would put older item versions over newer ones
    (reopening a paid invoice), move the cursor back, and in full mode close every item created
    after the snapshot was taken.
    """
    job = lease.job
    connection_id = str(job.payload["connection_id"])
    qbo = c.require_qbo()
    store = c.require_store()
    with store.unit_of_work(job.workspace_id, WORKER_ACTOR) as uow:
        cursor = uow.connections.get_cursor(connection_id, QBO_CURSOR_STREAM)
    now = c.clock.now()
    since = _cursor_time(cursor)

    def fetch(access_token: str, realm_id: str) -> tuple[str, QboSnapshot]:
        if since is None or now - since > QBO_CDC_MAX_AGE:
            return "full", qbo.fetch_full(realm_id=realm_id, access_token=access_token)
        try:
            return "changes", qbo.fetch_changes(
                realm_id=realm_id,
                access_token=access_token,
                changed_since=since - QBO_CDC_OVERLAP,
            )
        except ProviderError as exc:
            if exc.provider_code != "cdc_window_exceeded":
                raise
        return "full", qbo.fetch_full(realm_id=realm_id, access_token=access_token)

    try:
        mode, snapshot = with_qbo_access(c, job.workspace_id, connection_id, fetch)
    except ReauthorizationRequired as exc:
        mark_reauthorization_required(c, job.workspace_id, connection_id, str(exc))
        raise
    with store.unit_of_work(job.workspace_id, WORKER_ACTOR) as uow:
        uow.connections.lock_credential(connection_id, CredentialKind.QBO_REFRESH_TOKEN)
        connection = _connection(uow, connection_id)
        _require_usable(connection)
        applied = _cursor_time(uow.connections.get_cursor(connection_id, QBO_CURSOR_STREAM))
        if applied is not None and snapshot.as_of <= applied:
            log.info(
                "QuickBooks snapshot is not newer than the applied one; discarded",
                extra={"connection_id": connection_id, "job_id": job.job_id},
            )
            uow.events.append(
                NewEvent(
                    EventType.SOURCE_SYNCED,
                    {
                        "provider": Provider.QBO.value,
                        "connection_id": connection_id,
                        "mode": mode,
                        "as_of": snapshot.as_of,
                        "discarded": True,
                        "applied_as_of": applied,
                        "reason": "a snapshot at least as new was applied by another sync",
                    },
                    subject_ids=(connection_id,),
                )
            )
            uow.jobs.complete(job.job_id, lease.fence)
            return
        counts = _apply_qbo_snapshot(
            uow, connection, snapshot, full=mode == "full", today=now.date()
        )
        uow.connections.set_cursor(connection_id, QBO_CURSOR_STREAM, snapshot.as_of.isoformat())
        uow.events.append(
            NewEvent(
                EventType.SOURCE_SYNCED,
                {
                    "provider": Provider.QBO.value,
                    "connection_id": connection_id,
                    "mode": mode,
                    "as_of": snapshot.as_of,
                    **counts,
                    "deleted": len(snapshot.deleted),
                    # Records QuickBooks holds that ledger cannot represent: listed here for a
                    # reviewer instead of being dropped silently.
                    "skipped": [
                        {"entity": entity.value, "id": eid, "reason": reason}
                        for entity, eid, reason in snapshot.skipped
                    ],
                    "accounts": [
                        {
                            "account_id": a.account_id,
                            "name": a.name,
                            "account_type": a.account_type,
                            "currency": a.currency,
                            "active": a.active,
                        }
                        for a in snapshot.accounts
                    ],
                },
                subject_ids=(connection_id,),
            )
        )
        uow.jobs.complete(job.job_id, lease.fence)
