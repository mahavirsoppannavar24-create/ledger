"""QuickBooks OAuth flow, token refresh, wiring of the container and import guards."""

from __future__ import annotations

import base64
import json
import types
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.fakes import FakePlaidGateway, FakeQboGateway
from app.support import ADMIN, APPROVER_A, POSTER, PREPARER, VIEWER, make_world, settings
from ledger.app import connections, exports, imports, review, rulesets, worker
from ledger.app.wiring import build_container
from ledger.canonical import to_canonical
from ledger.config.settings import DatabaseSettings, QboSettings, Secret, TokenKey, Unavailable
from ledger.contracts.providers import (
    BankFeedSync,
    PlaidAccount,
    QboEntity,
    QboSnapshot,
    SkippedTransaction,
)
from ledger.contracts.store import (
    AccountMapping,
    ConnectionStatus,
    CredentialKind,
    EventType,
    ExportItemStatus,
    ExportKind,
    JobKind,
    JobStatus,
    Provider,
)
from ledger.domain import Actor, Counterparty, OpenItem, Role, SourceRef, SourceSystem
from ledger.errors import (
    ConfigurationError,
    ConflictError,
    InputError,
    IntegrationUnavailable,
    NotFound,
    PermissionDenied,
    ProviderError,
    ReauthorizationRequired,
)
from ledger.integrations.qbo.mapping import item_id as qbo_item_id
from testkit import builders

TEST_KEY = TokenKey("k1", Secret(base64.b64encode(b"\x01" * 32).decode()))


def _qbo_world():  # type: ignore[no-untyped-def]
    gateway = FakeQboGateway()
    w = make_world(qbo=gateway, settings=settings(token_keys=(TEST_KEY,)))
    return w, gateway


def test_qbo_oauth_round_trip_stores_tokens_and_queues_sync() -> None:
    w, gateway = _qbo_world()
    start = connections.qbo_start(w.c, ADMIN, w.workspace_id, return_to="/review")
    assert start.state.startswith(w.workspace_id + ".")
    assert "state=" in start.authorization_url
    done = connections.qbo_callback(
        w.c, ADMIN, state=start.state, code="auth-code", realm_id="realm-1"
    )
    assert done.return_to == "/review"
    assert done.connection.provider is Provider.QBO
    assert gateway.exchanged == [("auth-code", "realm-1")]
    ws = w.store.ws(w.workspace_id)
    stored = ws.credentials[(done.connection.connection_id, CredentialKind.QBO_REFRESH_TOKEN)]
    assert stored.value == "refresh-1"
    assert [j.kind for j in w.store.jobs()] == [JobKind.SYNC_QBO]
    # Single use.
    with pytest.raises(NotFound):
        connections.qbo_callback(w.c, ADMIN, state=start.state, code="again", realm_id="realm-1")


def test_qbo_callback_checks_initiator_denial_and_return_path() -> None:
    w, gateway = _qbo_world()
    other_admin = Actor("user:other-admin", frozenset({Role.ADMIN}))
    start = connections.qbo_start(w.c, ADMIN, w.workspace_id)
    with pytest.raises(PermissionDenied):
        connections.qbo_callback(w.c, other_admin, state=start.state, code="c", realm_id="r")

    denied = connections.qbo_start(w.c, ADMIN, w.workspace_id)
    with pytest.raises(InputError, match="not granted"):
        connections.qbo_callback(
            w.c, ADMIN, state=denied.state, code=None, realm_id=None, error="access_denied"
        )
    assert gateway.exchanged == []

    with pytest.raises(InputError):
        connections.qbo_start(w.c, ADMIN, w.workspace_id, return_to="https://evil.test/")
    with pytest.raises(InputError):
        connections.qbo_callback(w.c, ADMIN, state="not-a-state", code="c", realm_id="r")


def test_qbo_needs_credential_storage_and_admin() -> None:
    w = make_world(qbo=FakeQboGateway())
    with pytest.raises(IntegrationUnavailable) as err:
        connections.qbo_start(w.c, ADMIN, w.workspace_id)
    assert err.value.capability == "credential_storage"
    w2, _ = _qbo_world()
    with pytest.raises(PermissionDenied):
        connections.qbo_start(w2.c, PREPARER, w2.workspace_id)


def test_access_token_refresh_rotates_and_reauth_marks_connection() -> None:
    w, gateway = _qbo_world()
    start = connections.qbo_start(w.c, ADMIN, w.workspace_id)
    done = connections.qbo_callback(w.c, ADMIN, state=start.state, code="c", realm_id="realm-1")
    conn_id = done.connection.connection_id

    assert connections.qbo_access_token(w.c, w.workspace_id, conn_id) == ("access-1", "realm-1")
    w.clock.advance(minutes=58)  # inside the refresh margin
    assert connections.qbo_access_token(w.c, w.workspace_id, conn_id) == ("access-2", "realm-1")
    assert gateway.refreshed == ["refresh-1"]

    w.clock.advance(hours=2)
    gateway.refresh_error = ReauthorizationRequired("qbo", "invalid_grant")
    with pytest.raises(ReauthorizationRequired):
        connections.qbo_access_token(w.c, w.workspace_id, conn_id)
    status = w.store.ws(w.workspace_id).connections[conn_id].status
    assert status is ConnectionStatus.REAUTHORIZATION_REQUIRED


# -- QuickBooks sync job --------------------------------------------------------------------


def _qbo_invoice(realm: str, party: Counterparty, qbo_id: str, amount: str) -> OpenItem:
    base = builders.item(party, amount, doc_number=f"Q-{qbo_id}")
    return replace(
        base,
        item_id=qbo_item_id(realm, QboEntity.INVOICE, qbo_id),
        source=SourceRef(SourceSystem.QBO, realm, QboEntity.INVOICE.value, qbo_id),
        version="0",
    )


def _snapshot(
    items: tuple[OpenItem, ...],
    parties: tuple[Counterparty, ...],
    *,
    as_of: datetime = datetime(2026, 3, 2, 12, 0, tzinfo=UTC),
    **kw: Any,
) -> QboSnapshot:
    return QboSnapshot(
        items=items,
        counterparties=parties,
        accounts=(),
        deleted=(),
        closed_item_ids=(),
        as_of=as_of,
        **kw,
    )


def test_full_qbo_sync_closes_absent_items_but_not_unrepresentable_ones() -> None:
    w, gateway = _qbo_world()
    start = connections.qbo_start(w.c, ADMIN, w.workspace_id)
    done = connections.qbo_callback(w.c, ADMIN, state=start.state, code="c", realm_id="realm-1")
    party = builders.counterparty("Harbor Ridge")
    a, b, c = (_qbo_invoice("realm-1", party, n, "100.00") for n in ("11", "12", "13"))
    gateway.snapshots.append(_snapshot((a, b, c), (party,)))
    assert worker.process_one(w.c, owner="w1") is True
    ws = w.store.ws(w.workspace_id)
    assert {a.item_id, b.item_id, c.item_id} <= set(ws.items)

    # Next full snapshot: 11 still open, 12 now unrepresentable (skipped), 13 gone.
    w.clock.advance(days=40)  # beyond the CDC window: a full fetch
    connections.request_sync(w.c, PREPARER, w.workspace_id, done.connection.connection_id)
    gateway.snapshots.append(
        _snapshot(
            (a,),
            (party,),
            as_of=w.clock.now(),
            skipped=((QboEntity.INVOICE, "12", "currency XAU"),),
        )
    )
    assert worker.process_one(w.c, owner="w1") is True
    assert gateway.fetched == [("full", "realm-1"), ("full", "realm-1")]
    assert ws.items[a.item_id].open_amount.minor == 10000
    assert ws.items[b.item_id].open_amount.minor == 10000  # left as it was, not closed
    assert ws.items[c.item_id].open_amount.is_zero
    synced = [
        payload
        for e in ws.events
        if e.event_type == EventType.SOURCE_SYNCED.value
        and "mode" in (payload := json.loads(e.body)["payload"])
    ]
    assert synced[-1]["items_closed"] == 1
    assert synced[-1]["skipped"] == [{"entity": "Invoice", "id": "12", "reason": "currency XAU"}]


# -- Plaid sync job -------------------------------------------------------------------------


def test_plaid_sync_creates_accounts_stores_transactions_and_advances_the_cursor() -> None:
    gateway = FakePlaidGateway()
    w = make_world(plaid=gateway, settings=settings(token_keys=(TEST_KEY,)))
    setup = connections.plaid_exchange(w.c, ADMIN, w.workspace_id, public_token="pub-1")
    accounts = (
        PlaidAccount("plaid-acc-1", "Operating", "1234", "USD", "depository", "checking"),
        PlaidAccount("plaid-acc-2", "Crypto", None, None, "other", None),
    )

    def feed(mapping: Mapping[str, str], cursor: str | None) -> BankFeedSync:
        # The drain runs with no unit of work open: account creation between passes takes the
        # workspace lock and must never hold it across a provider call.
        assert w.store.open_transactions == 0
        # Transactions of unmapped accounts are not returned, as with the real gateway.
        added = ()
        if "plaid-acc-1" in mapping:
            added = (builders.txn("125.00", "ACH DEPOSIT ACME", account_id=mapping["plaid-acc-1"]),)
        return BankFeedSync(
            added=added,
            modified=(),
            removed=(),
            accounts=accounts,
            next_cursor="cursor-1",
            update_status="HISTORICAL_UPDATE_COMPLETE",
            pages=1,
            restarts=0,
            skipped=(
                SkippedTransaction(
                    plaid_transaction_id="plaid-txn-9",
                    plaid_account_id="plaid-acc-1",
                    date="2026-11-30",
                    amount_text="-42.10",
                    currency_code="BTC",
                    description="TRANSFER FROM EXCHANGE",
                    reason="unofficial currency code",
                ),
            ),
        )

    gateway.feed = feed
    assert worker.process_one(w.c, owner="w1") is True
    # Discovery pass, then the drain repeated from the same cursor once the account exists.
    assert gateway.sync_calls == [
        ("access-for-pub-1", None, "plaid-item-1"),
        ("access-for-pub-1", None, "plaid-item-1"),
    ]
    ws = w.store.ws(w.workspace_id)
    (account,) = [a for a in ws.accounts.values() if a.external_id == "plaid-acc-1"]
    assert account.connection_id == setup.connection.connection_id
    assert not [a for a in ws.accounts.values() if a.external_id == "plaid-acc-2"]
    assert [t.account_id for t in ws.txns.values()] == [account.account_id]
    assert ws.cursors[(setup.connection.connection_id, connections.PLAID_CURSOR_STREAM)] == (
        "cursor-1"
    )
    (synced,) = [
        payload
        for e in ws.events
        if e.event_type == EventType.SOURCE_SYNCED.value
        and "mode" in (payload := json.loads(e.body)["payload"])
    ]
    assert synced["mode"] == "initial"
    assert synced["accounts_unmappable"] == [
        {"plaid_account_id": "plaid-acc-2", "reason": "no ISO currency code"}
    ]
    assert synced["skipped"] == [{"id": "plaid-txn-9", "reason": "unofficial currency code"}]
    assert synced["created"] == 1
    # The reject outlives the event: the cursor moved past it, so it is kept as a row a
    # reviewer can act on, and counted on the connection.
    (rejection,) = connections.list_rejections(
        w.c, PREPARER, w.workspace_id, setup.connection.connection_id
    )
    assert rejection.external_id == "plaid-txn-9"
    assert rejection.reason == "unofficial currency code"
    assert rejection.details["amount_text"] == "-42.10"
    assert rejection.details["currency_code"] == "BTC"
    assert rejection.details["description"] == "TRANSFER FROM EXCHANGE"
    (listed,) = connections.list_connections(w.c, PREPARER, w.workspace_id)
    assert listed.rejected_records == 1


def _plaid_connected():  # type: ignore[no-untyped-def]
    gateway = FakePlaidGateway()
    w = make_world(plaid=gateway, settings=settings(token_keys=(TEST_KEY,)))
    setup = connections.plaid_exchange(w.c, ADMIN, w.workspace_id, public_token="pub-1")
    return w, gateway, setup.connection.connection_id


def _empty_feed(next_cursor: str) -> BankFeedSync:
    return BankFeedSync(
        added=(),
        modified=(),
        removed=(),
        accounts=(),
        next_cursor=next_cursor,
        update_status="HISTORICAL_UPDATE_COMPLETE",
        pages=1,
        restarts=0,
    )


def test_plaid_drain_is_repeated_when_another_sync_moved_the_cursor() -> None:
    w, gateway, conn_id = _plaid_connected()

    def feed(mapping: Mapping[str, str], cursor: str | None) -> BankFeedSync:
        if cursor is None:
            # Another sync of the same connection commits its drain while this one runs.
            with w.store.unit_of_work(w.workspace_id, ADMIN) as uow:
                uow.connections.set_cursor(conn_id, connections.PLAID_CURSOR_STREAM, "cursor-B")
            return _empty_feed("cursor-A")
        return _empty_feed("cursor-C")

    gateway.feed = feed
    assert worker.process_one(w.c, owner="w1")
    assert [cursor for _, cursor, _ in gateway.sync_calls] == [None, "cursor-B"]
    ws = w.store.ws(w.workspace_id)
    assert ws.cursors[(conn_id, connections.PLAID_CURSOR_STREAM)] == "cursor-C"
    assert w.store.jobs(JobKind.SYNC_PLAID)[0].status is JobStatus.SUCCEEDED


# -- disconnect -----------------------------------------------------------------------------


def _stored(w, conn_id: str, kind: CredentialKind) -> str | None:  # type: ignore[no-untyped-def]
    value = w.store.ws(w.workspace_id).credentials.get((conn_id, kind))
    return None if value is None or not value.value else value.value


def test_plaid_disconnect_removes_the_item_purges_the_token_and_stops_syncs() -> None:
    w, gateway, conn_id = _plaid_connected()
    record = connections.disconnect(w.c, ADMIN, w.workspace_id, conn_id)
    assert record.status is ConnectionStatus.DISCONNECTED
    assert record.status_reason is not None and "purged" in record.status_reason
    assert gateway.removed == ["access-for-pub-1"]
    assert _stored(w, conn_id, CredentialKind.PLAID_ACCESS_TOKEN) is None

    # Idempotent: nothing left to revoke.
    again = connections.disconnect(w.c, ADMIN, w.workspace_id, conn_id)
    assert again.status is ConnectionStatus.DISCONNECTED
    assert gateway.removed == ["access-for-pub-1"]

    # The sync queued at connection time no longer touches the provider.
    gateway.feed = lambda mapping, cursor: _empty_feed("never")
    assert worker.process_one(w.c, owner="w1")
    assert gateway.sync_calls == []
    assert w.store.jobs(JobKind.SYNC_PLAID)[0].status is JobStatus.FAILED
    with pytest.raises(ConflictError):
        connections.request_sync(w.c, PREPARER, w.workspace_id, conn_id)


def test_failed_plaid_removal_keeps_the_connection_disconnected_and_can_be_retried() -> None:
    w, gateway, conn_id = _plaid_connected()
    gateway.remove_error = ProviderError(
        "plaid", "API_ERROR/INTERNAL_SERVER_ERROR", provider_code="INTERNAL_SERVER_ERROR"
    )
    with pytest.raises(ProviderError):
        connections.disconnect(w.c, ADMIN, w.workspace_id, conn_id)
    connection = w.store.ws(w.workspace_id).connections[conn_id]
    assert connection.status is ConnectionStatus.DISCONNECTED
    assert connection.status_reason is not None and "disconnect again" in connection.status_reason
    # Kept: it is the only means to remove the Item at Plaid.
    assert _stored(w, conn_id, CredentialKind.PLAID_ACCESS_TOKEN) == "access-for-pub-1"

    gateway.remove_error = None
    done = connections.disconnect(w.c, ADMIN, w.workspace_id, conn_id)
    assert gateway.removed == ["access-for-pub-1"]
    assert done.status_reason is not None and "purged" in done.status_reason
    assert _stored(w, conn_id, CredentialKind.PLAID_ACCESS_TOKEN) is None


def test_plaid_item_already_gone_counts_as_removed() -> None:
    w, gateway, conn_id = _plaid_connected()
    gateway.remove_error = ProviderError(
        "plaid", "ITEM_ERROR/ITEM_NOT_FOUND", provider_code="ITEM_NOT_FOUND"
    )
    connections.disconnect(w.c, ADMIN, w.workspace_id, conn_id)
    assert _stored(w, conn_id, CredentialKind.PLAID_ACCESS_TOKEN) is None


def test_qbo_disconnect_revokes_the_grant_and_purges_both_tokens() -> None:
    w, gateway = _qbo_world()
    start = connections.qbo_start(w.c, ADMIN, w.workspace_id)
    done = connections.qbo_callback(w.c, ADMIN, state=start.state, code="c", realm_id="realm-1")
    conn_id = done.connection.connection_id
    record = connections.disconnect(w.c, ADMIN, w.workspace_id, conn_id)
    assert record.status is ConnectionStatus.DISCONNECTED
    assert gateway.revoked == ["refresh-1"]
    for kind in (CredentialKind.QBO_ACCESS_TOKEN, CredentialKind.QBO_REFRESH_TOKEN):
        assert _stored(w, conn_id, kind) is None
    with pytest.raises(ConflictError):
        connections.qbo_access_token(w.c, w.workspace_id, conn_id)
    assert gateway.refreshed == []


def test_qbo_company_can_be_connected_again_after_a_disconnect() -> None:
    w, _, old_id = _qbo_connected()
    ws = w.store.ws(w.workspace_id)
    ws.mappings["acct-1"] = AccountMapping("acct-1", old_id, "35", "Checking")
    connections.disconnect(w.c, ADMIN, w.workspace_id, old_id)
    start = connections.qbo_start(w.c, ADMIN, w.workspace_id)
    again = connections.qbo_callback(w.c, ADMIN, state=start.state, code="c2", realm_id="realm-1")
    # A new connection for the same company; the disconnected one stays final.
    assert again.connection.connection_id != old_id
    assert again.connection.status is ConnectionStatus.ACTIVE
    assert ws.connections[old_id].status is ConnectionStatus.DISCONNECTED
    # Write-back mappings follow the company; webhooks route to the live connection.
    assert ws.mappings["acct-1"].connection_id == again.connection.connection_id
    with w.store.system_unit_of_work() as uow:
        routed = uow.connections.find_by_external(Provider.QBO, "realm-1")
    assert routed is not None and routed.connection_id == again.connection.connection_id


# -- Plaid: re-authentication in Link update mode -------------------------------------------


def _plaid_needing_reauth():  # type: ignore[no-untyped-def]
    w, gateway, conn_id = _plaid_connected()
    with w.store.unit_of_work(w.workspace_id, ADMIN) as uow:
        uow.connections.set_status(
            conn_id, ConnectionStatus.REAUTHORIZATION_REQUIRED, "Plaid reported ITEM_LOGIN_REQUIRED"
        )
    return w, gateway, conn_id


def test_plaid_reauthorisation_uses_update_mode_on_the_same_item() -> None:
    w, gateway, conn_id = _plaid_needing_reauth()
    token = connections.plaid_update_link_token(w.c, ADMIN, w.workspace_id, conn_id)
    assert token.link_token
    # Update mode: the Item's own access token, so Plaid keeps item, account and transaction ids.
    assert gateway.link_tokens[-1][1] == "access-for-pub-1"

    # Link has not been completed yet: Plaid still reports the error, nothing changes.
    gateway.item_error = "ITEM_LOGIN_REQUIRED"
    with pytest.raises(ConflictError, match="ITEM_LOGIN_REQUIRED"):
        connections.plaid_update_complete(w.c, ADMIN, w.workspace_id, conn_id)
    ws = w.store.ws(w.workspace_id)
    assert ws.connections[conn_id].status is ConnectionStatus.REAUTHORIZATION_REQUIRED

    gateway.item_error = None
    done = connections.plaid_update_complete(w.c, ADMIN, w.workspace_id, conn_id)
    assert done.connection.connection_id == conn_id  # no second connection, no new Item
    assert done.connection.status is ConnectionStatus.ACTIVE
    assert done.connection.status_reason is None
    assert done.sync_job.kind is JobKind.SYNC_PLAID
    assert done.sync_job.payload["connection_id"] == conn_id
    assert len(ws.connections) == 1


def test_plaid_update_mode_is_admin_only_and_not_for_disconnected_connections() -> None:
    w, _, conn_id = _plaid_needing_reauth()
    with pytest.raises(PermissionDenied):
        connections.plaid_update_link_token(w.c, PREPARER, w.workspace_id, conn_id)
    connections.disconnect(w.c, ADMIN, w.workspace_id, conn_id)
    with pytest.raises(ConflictError, match="disconnected"):
        connections.plaid_update_link_token(w.c, ADMIN, w.workspace_id, conn_id)


@pytest.mark.parametrize("code", ["ITEM_NOT_FOUND", "INVALID_ACCESS_TOKEN"])
def test_plaid_item_gone_during_sync_is_terminal(code: str) -> None:
    w, gateway, conn_id = _plaid_connected()
    gateway.sync_error = ProviderError("plaid", f"ITEM_ERROR/{code}", provider_code=code)
    assert worker.process_one(w.c, owner="w1") is True
    connection = w.store.ws(w.workspace_id).connections[conn_id]
    assert connection.status is ConnectionStatus.DISCONNECTED
    assert connection.status_reason is not None and code in connection.status_reason
    assert _stored(w, conn_id, CredentialKind.PLAID_ACCESS_TOKEN) is None
    with pytest.raises(ConflictError):
        connections.request_sync(w.c, PREPARER, w.workspace_id, conn_id)


# -- QuickBooks: concurrent syncs and rejected access tokens --------------------------------


def _qbo_connected():  # type: ignore[no-untyped-def]
    w, gateway = _qbo_world()
    start = connections.qbo_start(w.c, ADMIN, w.workspace_id)
    done = connections.qbo_callback(w.c, ADMIN, state=start.state, code="c", realm_id="realm-1")
    return w, gateway, done.connection.connection_id


def test_older_qbo_snapshot_never_overwrites_a_newer_one() -> None:
    """Sync A fetches at T1; sync B fetches at T2 > T1 and applies first (invoice 11 paid,
    invoice 14 created). A must not reopen 11, close 14, or move the cursor back."""
    w, gateway, conn_id = _qbo_connected()
    party = builders.counterparty("Harbor Ridge")
    inv11 = _qbo_invoice("realm-1", party, "11", "100.00")
    inv14 = _qbo_invoice("realm-1", party, "14", "250.00")
    gateway.snapshots.append(_snapshot((inv11,), (party,), as_of=w.clock.now()))
    assert worker.process_one(w.c, owner="w1")  # the callback's initial sync

    w.clock.advance(days=40)  # both syncs below are full fetches
    connections.request_sync(w.c, PREPARER, w.workspace_id, conn_id)
    t1 = w.clock.now()
    w.clock.advance(seconds=61)
    connections.request_sync(w.c, PREPARER, w.workspace_id, conn_id)
    t2 = w.clock.now()
    gateway.snapshots.append(_snapshot((inv11,), (party,), as_of=t1))  # A: 11 still open
    gateway.snapshots.append(_snapshot((inv14,), (party,), as_of=t2))  # B: 11 paid, 14 new
    # B runs to completion while A is between its fetch and its apply.
    gateway.after_fetch = lambda: worker.process_one(w.c, owner="w2")
    assert worker.process_one(w.c, owner="w1")

    ws = w.store.ws(w.workspace_id)
    assert ws.items[inv11.item_id].open_amount.is_zero
    assert ws.items[inv14.item_id].open_amount.minor == 25_000
    assert ws.cursors[(conn_id, connections.QBO_CURSOR_STREAM)] == t2.isoformat()
    assert [j.status for j in w.store.jobs(JobKind.SYNC_QBO)] == [JobStatus.SUCCEEDED] * 3
    discarded = [
        payload
        for e in ws.events
        if e.event_type == EventType.SOURCE_SYNCED.value
        and (payload := json.loads(e.body)["payload"]).get("discarded")
    ]
    assert [(d["as_of"], d["applied_as_of"]) for d in discarded] == [
        (to_canonical(t1), to_canonical(t2))
    ]


def test_qbo_401_forces_one_refresh_and_retries_the_fetch() -> None:
    w, gateway, conn_id = _qbo_connected()
    party = builders.counterparty("Harbor Ridge")
    gateway.snapshots.append(_snapshot((_qbo_invoice("realm-1", party, "11", "1.00"),), (party,)))
    # Intuit invalidated the access token although its stored expiry is an hour away.
    gateway.rejected_tokens = {"access-1"}
    assert worker.process_one(w.c, owner="w1")
    assert gateway.refreshed == ["refresh-1"]
    assert gateway.fetch_tokens == ["access-2"]
    assert w.store.jobs(JobKind.SYNC_QBO)[0].status is JobStatus.SUCCEEDED
    ws = w.store.ws(w.workspace_id)
    assert ws.connections[conn_id].status is ConnectionStatus.ACTIVE


def test_qbo_401_after_a_refresh_requires_reauthorization() -> None:
    w, gateway, conn_id = _qbo_connected()
    gateway.rejected_tokens = {"access-1", "access-2"}
    assert worker.process_one(w.c, owner="w1")
    assert gateway.refreshed == ["refresh-1"]
    job = w.store.jobs(JobKind.SYNC_QBO)[0]
    assert job.status is JobStatus.FAILED
    assert job.last_error is not None and job.last_error.startswith("reauthorization_required")
    connection = w.store.ws(w.workspace_id).connections[conn_id]
    assert connection.status is ConnectionStatus.REAUTHORIZATION_REQUIRED


def test_qbo_posting_401_refreshes_and_resends_the_same_request_id() -> None:
    gateway = FakeQboGateway()
    qbo = QboSettings(
        client_id="test-client",
        client_secret=Secret("test-secret"),
        redirect_uri="https://ledger.test/api/v1/connections/qbo/callback",
        environment="sandbox",
        writeback_enabled=True,
    )
    w = make_world(qbo=gateway, settings=settings(token_keys=(TEST_KEY,), qbo=qbo))
    start = connections.qbo_start(w.c, ADMIN, w.workspace_id)
    done = connections.qbo_callback(w.c, ADMIN, state=start.state, code="c", realm_id="realm-1")
    w.party = replace(w.party, source=SourceRef(SourceSystem.QBO, "realm-1", "Customer", "58"))
    t, i = w.seed_sources(source_system=SourceSystem.QBO, scope="realm-1")
    record = w.add_proposal(t, [i])
    review.approve(w.c, APPROVER_A, w.workspace_id, record.proposal_uuid)
    with w.store.unit_of_work(w.workspace_id, ADMIN) as uow:
        uow.connections.map_account(
            AccountMapping(t.account_id, done.connection.connection_id, "35", "Checking")
        )
    export = exports.create_export(
        w.c, POSTER, w.workspace_id, kind=ExportKind.QBO_API, proposal_uuids=[record.proposal_uuid]
    )
    gateway.rejected_tokens = {"access-1"}
    assert worker.process_one(w.c, owner="w1", kinds=(JobKind.POST_EXPORT,))
    key = export.items[0].idempotency_key
    assert gateway.posted == [("access-2", key)]
    (item,) = w.store.ws(w.workspace_id).exports[export.export_id].items
    assert item.status is ExportItemStatus.POSTED


# -- wiring ----------------------------------------------------------------------------------


def test_container_reports_unconfigured_capabilities_without_fallbacks() -> None:
    c = build_container(settings())
    assert isinstance(c.store, Unavailable)
    assert isinstance(c.plaid, Unavailable)
    with pytest.raises(IntegrationUnavailable):
        c.require_store()
    names = {cap.name: cap.available for cap in c.capabilities()}
    assert names["database"] is False
    assert names["statement_import"] is True
    assert names["csv_profiles"] is False


def test_missing_implementation_module_is_a_configuration_error() -> None:
    def importer(name: str) -> types.ModuleType:
        raise ModuleNotFoundError(name=name)

    database = DatabaseSettings(url=Secret("postgresql://ledger_test@127.0.0.1:5432/ledger_none"))
    with pytest.raises(ConfigurationError):
        build_container(settings(database=database), importer=importer)


# -- guards ----------------------------------------------------------------------------------


def test_profile_names_cannot_escape_the_profile_directory() -> None:
    from ledger.app.container import ProfileLoaders
    from ledger.ingest import build_statement_parser
    from ledger.ingest.profiles import load_bank_profile, load_items_profile
    from testkit.builders import REPO_ROOT

    w = make_world(
        settings=settings(profile_dir=REPO_ROOT / "examples" / "profiles"),
        statement_parser=build_statement_parser(),
        profiles=ProfileLoaders(load_bank_profile, load_items_profile),
    )
    for name in ("../etc", "/etc/passwd", "items-ar-invoices/../../x", "missing-profile"):
        with pytest.raises((InputError, NotFound)):
            imports.import_items(
                w.c, PREPARER, w.workspace_id, filename="x.csv", content=b"a", profile_name=name
            )


def test_ruleset_registration_is_admin_only_and_validated() -> None:
    w = make_world()
    with pytest.raises(PermissionDenied):
        rulesets.register_ruleset(w.c, VIEWER, w.workspace_id, source_text="x", activate=False)
    with pytest.raises(InputError):
        rulesets.register_ruleset(
            w.c, ADMIN, w.workspace_id, source_text="not = [valid toml", activate=False
        )
    active = rulesets.active_ruleset(w.c, VIEWER, w.workspace_id)
    assert active.ruleset_id == w.ruleset_id
    assert w.clock.now() - active.registered_at < timedelta(seconds=1)
