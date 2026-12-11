"""Connections and encrypted credentials: AES-256-GCM with row-binding AAD, key rotation,
row-locked rotation, OAuth state single use, cursors and account mappings."""

from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Any

import psycopg
import pytest

from ledger.config.settings import TokenKey
from ledger.contracts.store import (
    AccountMapping,
    ConnectionStatus,
    CredentialKind,
    EventType,
    OAuthState,
    Provider,
    SourceRejection,
)
from ledger.domain import SourceSystem
from ledger.errors import ConfigurationError, ConflictError, NotFound
from ledger.store import PostgresStore
from ledger.store.crypto import CredentialCipher, EncryptedValue, credential_aad
from store.kit import ADMIN, WORKER, StoreFactory, make_key, run_threads
from testkit.clock import FixedClock

ACCESS_TOKEN = "access-sandbox-0f3c1b7e-REDACTED-test-value"
REFRESH_TOKEN = "AB11-refresh-token-test-value"


# -- crypto (no database) ---------------------------------------------------------------------


def test_cipher_round_trip_and_binding() -> None:
    cipher = CredentialCipher((make_key("k1"),))
    aad = credential_aad("ws", "conn", "plaid_access_token")
    sealed = cipher.encrypt(ACCESS_TOKEN, aad=aad)
    assert sealed.key_id == "k1" and len(sealed.nonce) == 12
    assert ACCESS_TOKEN.encode() not in sealed.ciphertext
    assert cipher.decrypt(sealed, aad=aad) == ACCESS_TOKEN
    assert cipher.encrypt(ACCESS_TOKEN, aad=aad).nonce != sealed.nonce  # fresh nonce each time
    for other in (
        credential_aad("ws", "other-conn", "plaid_access_token"),
        credential_aad("ws", "conn", "qbo_refresh_token"),
    ):
        with pytest.raises(ConfigurationError, match="failed authentication"):
            cipher.decrypt(sealed, aad=other)
    flipped = EncryptedValue(
        sealed.key_id, sealed.nonce, bytes([sealed.ciphertext[0] ^ 1]) + sealed.ciphertext[1:]
    )
    with pytest.raises(ConfigurationError, match="LEDGER_TOKEN_KEYS"):
        cipher.decrypt(flipped, aad=aad)
    assert ACCESS_TOKEN not in repr(sealed)


def test_cipher_key_ring_rules() -> None:
    old, new = make_key("old"), make_key("new")
    sealed = CredentialCipher((old,)).encrypt("v", aad=b"a")
    assert CredentialCipher((new, old)).decrypt(sealed, aad=b"a") == "v"
    with pytest.raises(ConfigurationError, match="'old', which is not configured"):
        CredentialCipher((new,)).decrypt(sealed, aad=b"a")
    with pytest.raises(ConfigurationError, match="LEDGER_TOKEN_KEYS"):
        CredentialCipher(()).encrypt("v", aad=b"a")
    with pytest.raises(ConfigurationError, match="duplicate"):
        CredentialCipher((old, old))


# -- connections ------------------------------------------------------------------------------

pg = pytest.mark.postgres


@pg
def test_create_is_idempotent_and_exclusive(store: PostgresStore, workspace: str) -> None:
    with store.unit_of_work(workspace, ADMIN) as uow:
        a = uow.connections.create(Provider.PLAID, "item-123", "First Bank")
        assert uow.connections.create(Provider.PLAID, "item-123", None) == a
        assert uow.connections.get(a.connection_id) == a
        assert uow.connections.list() == [a]
        assert uow.connections.get("garbage") is None
    other = store.create_workspace("Other", ADMIN).workspace_id
    with (
        pytest.raises(ConflictError, match="another workspace"),
        store.unit_of_work(other, ADMIN) as uow,
    ):
        uow.connections.create(Provider.PLAID, "item-123", None)
    with store.system_unit_of_work() as uow:
        found = uow.connections.find_by_external(Provider.PLAID, "item-123")
        assert found is not None and found.workspace_id == workspace
        assert uow.connections.find_by_external(Provider.QBO, "item-123") is None


@pg
def test_status_changes(store: PostgresStore, workspace: str) -> None:
    with store.unit_of_work(workspace, ADMIN) as uow:
        c = uow.connections.create(Provider.QBO, "realm-9", None)
        r = uow.connections.set_status(
            c.connection_id, ConnectionStatus.REAUTHORIZATION_REQUIRED, "invalid_grant"
        )
        assert r.status is ConnectionStatus.REAUTHORIZATION_REQUIRED
        uow.connections.set_status(c.connection_id, ConnectionStatus.ACTIVE, None)
        uow.connections.set_status(c.connection_id, ConnectionStatus.DISCONNECTED, "removed")
        with pytest.raises(ConflictError):
            uow.connections.set_status(c.connection_id, ConnectionStatus.ACTIVE, None)
        changes = uow.events.list(event_type=EventType.CONNECTION_STATUS_CHANGED.value)
        assert len(changes) == 3


@pg
def test_credential_store_read_rotate(
    store: PostgresStore,
    workspace: str,
    superuser: psycopg.Connection[tuple[Any, ...]],
    clock: FixedClock,
) -> None:
    with store.unit_of_work(workspace, ADMIN) as uow:
        c = uow.connections.create(Provider.QBO, "realm-1", None)
        handle = uow.connections.lock_credential(c.connection_id, CredentialKind.QBO_REFRESH_TOKEN)
        assert handle.current is None
        stored = handle.replace(REFRESH_TOKEN, clock.now() + timedelta(days=100))
        assert stored.version == 1 and handle.current == stored
    with store.unit_of_work(workspace, WORKER) as uow:
        handle = uow.connections.lock_credential(c.connection_id, CredentialKind.QBO_REFRESH_TOKEN)
        assert handle.current is not None and handle.current.value == REFRESH_TOKEN
        rotated = handle.replace(REFRESH_TOKEN + "-2", None)
        assert rotated.version == 2
        assert REFRESH_TOKEN not in repr(handle.current)
    row = superuser.execute(
        "SELECT ciphertext, key_id FROM ledger.connection_credentials WHERE connection_id = %s",
        (c.connection_id,),
    ).fetchone()
    assert row is not None and REFRESH_TOKEN.encode() not in bytes(row[0])
    # Secrets never reach the audit log.
    bodies = superuser.execute("SELECT body FROM ledger.events").fetchall()
    assert all(REFRESH_TOKEN not in str(b[0]) for b in bodies)
    with store.unit_of_work(workspace, ADMIN) as uow:
        rotations = uow.events.list(event_type=EventType.CREDENTIAL_ROTATED.value)
        assert [r.actor_subject for r in rotations] == [ADMIN.subject, WORKER.subject]


@pg
def test_ciphertext_moved_to_another_row_does_not_decrypt(
    store: PostgresStore, workspace: str, superuser: psycopg.Connection[tuple[Any, ...]]
) -> None:
    with store.unit_of_work(workspace, ADMIN) as uow:
        a = uow.connections.create(Provider.PLAID, "item-a", None)
        b = uow.connections.create(Provider.PLAID, "item-b", None)
        uow.connections.lock_credential(a.connection_id, CredentialKind.PLAID_ACCESS_TOKEN).replace(
            ACCESS_TOKEN, None
        )
        uow.connections.lock_credential(b.connection_id, CredentialKind.PLAID_ACCESS_TOKEN).replace(
            "access-other", None
        )
    superuser.execute(
        """UPDATE ledger.connection_credentials dst
              SET nonce = src.nonce, ciphertext = src.ciphertext
             FROM ledger.connection_credentials src
            WHERE src.connection_id = %s AND dst.connection_id = %s""",
        (a.connection_id, b.connection_id),
    )
    with store.unit_of_work(workspace, ADMIN) as uow:
        handle = uow.connections.lock_credential(b.connection_id, CredentialKind.PLAID_ACCESS_TOKEN)
        with pytest.raises(ConfigurationError, match="failed authentication"):
            _ = handle.current


@pg
def test_key_rotation(
    store_factory: StoreFactory, workspace: str, token_keys: tuple[TokenKey, ...]
) -> None:
    (old,) = token_keys
    new = make_key("k2027")
    with store_factory((old,)).unit_of_work(workspace, ADMIN) as uow:
        conn = uow.connections.create(Provider.PLAID, "item-rot", None)
        uow.connections.lock_credential(
            conn.connection_id, CredentialKind.PLAID_ACCESS_TOKEN
        ).replace(ACCESS_TOKEN, None)
    rotating = store_factory((new, old))
    with rotating.unit_of_work(workspace, WORKER) as uow:
        handle = uow.connections.lock_credential(
            conn.connection_id, CredentialKind.PLAID_ACCESS_TOKEN
        )
        current = handle.current
        assert current is not None and current.value == ACCESS_TOKEN  # decrypted with old key
        handle.replace(current.value, current.expires_at)  # re-encrypted with the first key
    with store_factory((new,)).unit_of_work(workspace, WORKER) as uow:
        handle = uow.connections.lock_credential(
            conn.connection_id, CredentialKind.PLAID_ACCESS_TOKEN
        )
        assert handle.current is not None and handle.current.value == ACCESS_TOKEN
        assert handle.current.version == 2
    with store_factory((old,)).unit_of_work(workspace, WORKER) as uow:
        handle = uow.connections.lock_credential(
            conn.connection_id, CredentialKind.PLAID_ACCESS_TOKEN
        )
        with pytest.raises(ConfigurationError, match="'k2027', which is not configured"):
            _ = handle.current
    with (
        pytest.raises(ConfigurationError, match="LEDGER_TOKEN_KEYS"),
        store_factory(()).unit_of_work(workspace, WORKER) as uow,
    ):
        uow.connections.lock_credential(
            conn.connection_id, CredentialKind.QBO_ACCESS_TOKEN
        ).replace("x", None)


@pg
def test_first_credential_store_serialises(store: PostgresStore, workspace: str) -> None:
    """Two workers storing the first token of a connection: no unique violation, versions 1
    and 2, and the second worker saw the first one's value."""
    with store.unit_of_work(workspace, ADMIN) as uow:
        c = uow.connections.create(Provider.QBO, "realm-race", None)

    def worker(i: int) -> str | None:
        with store.unit_of_work(workspace, WORKER) as uow:
            handle = uow.connections.lock_credential(
                c.connection_id, CredentialKind.QBO_REFRESH_TOKEN
            )
            seen = None if handle.current is None else handle.current.value
            handle.replace(f"token-{i}", None)
            return seen

    seen = run_threads(2, worker)
    assert not any(isinstance(s, Exception) for s in seen), seen
    assert seen.count(None) == 1  # exactly one worker stored the first token
    (later,) = [s for s in seen if s is not None]
    assert later in ("token-0", "token-1")  # the other read it before rotating
    with store.unit_of_work(workspace, ADMIN) as uow:
        handle = uow.connections.lock_credential(c.connection_id, CredentialKind.QBO_REFRESH_TOKEN)
        assert handle.current is not None and handle.current.version == 2


@pg
def test_oauth_state_single_use(store: PostgresStore, workspace: str, clock: FixedClock) -> None:
    state = secrets.token_urlsafe(32)
    expired = secrets.token_urlsafe(32)
    with store.unit_of_work(workspace, ADMIN) as uow:
        for value, ttl in ((state, 10), (expired, -1)):
            uow.connections.create_oauth_state(
                OAuthState(
                    state=value,
                    provider=Provider.QBO,
                    workspace_id=workspace,
                    created_by=ADMIN.subject,
                    expires_at=clock.now() + timedelta(minutes=ttl),
                    return_to="/connections",
                )
            )
    with store.system_unit_of_work() as uow:  # the callback does not know its workspace yet
        consumed = uow.connections.consume_oauth_state(state, clock.now())
        assert consumed.workspace_id == workspace and consumed.return_to == "/connections"
    with pytest.raises(NotFound, match="already used"), store.system_unit_of_work() as uow:
        uow.connections.consume_oauth_state(state, clock.now())
    with pytest.raises(NotFound, match="expired"), store.system_unit_of_work() as uow:
        uow.connections.consume_oauth_state(expired, clock.now())


@pg
def test_cursors_and_mappings(store: PostgresStore, workspace: str) -> None:
    with store.unit_of_work(workspace, ADMIN) as uow:
        c = uow.connections.create(Provider.PLAID, "item-cur", None)
        assert uow.connections.get_cursor(c.connection_id, "transactions") is None
        uow.connections.set_cursor(c.connection_id, "transactions", "cursor-opaque-1")
        uow.connections.set_cursor(c.connection_id, "transactions", "cursor-opaque-2")
        assert uow.connections.get_cursor(c.connection_id, "transactions") == "cursor-opaque-2"
        account = uow.sources.ensure_bank_account(
            display_name="Plaid checking",
            currency="USD",
            source_system=SourceSystem.PLAID,
            external_id="plaid-acct-1",
            connection_id=c.connection_id,
        )
        assert account.connection_id == c.connection_id
        qbo = uow.connections.create(Provider.QBO, "realm-map", None)
        mapping = AccountMapping(account.account_id, qbo.connection_id, "35", "Checking")
        uow.connections.map_account(mapping)
        assert uow.connections.account_mapping(account.account_id) == mapping
        assert uow.connections.account_mapping("acct_unknown") is None
        bodies = [e.body for e in uow.events.list(limit=1000)]
        assert not any("cursor-opaque" in b for b in bodies)


@pg
def test_purge_destroys_the_secret_and_keeps_the_row_final(
    store: PostgresStore,
    workspace: str,
    superuser: psycopg.Connection[tuple[Any, ...]],
    clock: FixedClock,
) -> None:
    with store.unit_of_work(workspace, ADMIN) as uow:
        c = uow.connections.create(Provider.PLAID, "item-purge", None)
        handle = uow.connections.lock_credential(c.connection_id, CredentialKind.PLAID_ACCESS_TOKEN)
        assert handle.purge() is False  # nothing stored yet
        handle.replace(ACCESS_TOKEN, clock.now() + timedelta(days=1))
        assert handle.purge() is True
        assert handle.current is None
        assert handle.purge() is False  # idempotent
    row = superuser.execute(
        "SELECT key_id, nonce, ciphertext, expires_at, purged_at"
        " FROM ledger.connection_credentials WHERE connection_id = %s",
        (c.connection_id,),
    ).fetchone()
    assert row is not None
    assert row[:4] == (None, None, None, None) and row[4] is not None
    with store.unit_of_work(workspace, WORKER) as uow:
        handle = uow.connections.lock_credential(c.connection_id, CredentialKind.PLAID_ACCESS_TOKEN)
        assert handle.current is None
        purges = uow.events.list(event_type=EventType.CREDENTIAL_PURGED.value)
        assert len(purges) == 1
    with pytest.raises(psycopg.errors.CheckViolation):
        superuser.execute(
            "UPDATE ledger.connection_credentials SET expires_at = now() WHERE connection_id = %s",
            (c.connection_id,),
        )
    superuser.rollback()


@pg
def test_a_disconnected_company_can_be_connected_again(
    store: PostgresStore, workspace: str, clock: FixedClock
) -> None:
    with store.unit_of_work(workspace, ADMIN) as uow:
        old = uow.connections.create(Provider.QBO, "realm-again", "Books")
        account = uow.sources.ensure_bank_account(
            display_name="Operating",
            currency="USD",
            source_system=SourceSystem.FILE,
            external_id="acct-again",
            connection_id=None,
        )
        uow.connections.map_account(
            AccountMapping(account.account_id, old.connection_id, "35", "Checking")
        )
        uow.connections.set_status(old.connection_id, ConnectionStatus.DISCONNECTED, "removed")
    clock.advance(minutes=1)
    with store.unit_of_work(workspace, ADMIN) as uow:
        new = uow.connections.create(Provider.QBO, "realm-again", "Books")
        assert new.connection_id != old.connection_id
        assert new.status is ConnectionStatus.ACTIVE
        assert uow.connections.create(Provider.QBO, "realm-again", None) == new  # idempotent
        mapping = uow.connections.account_mapping(account.account_id)
        assert mapping is not None and mapping.connection_id == new.connection_id
        old_now = uow.connections.get(old.connection_id)
        assert old_now is not None and old_now.status is ConnectionStatus.DISCONNECTED
        (created,) = [
            e
            for e in uow.events.list(event_type=EventType.CONNECTION_CREATED.value)
            if new.connection_id in e.body
        ]
        assert old.connection_id in created.body
    with store.system_unit_of_work() as uow:
        routed = uow.connections.find_by_external(Provider.QBO, "realm-again")
        assert routed is not None and routed.connection_id == new.connection_id
    # The live row is still exclusive across workspaces.
    other = store.create_workspace("Other", ADMIN).workspace_id
    with (
        pytest.raises(ConflictError, match="another workspace"),
        store.unit_of_work(other, ADMIN) as uow,
    ):
        uow.connections.create(Provider.QBO, "realm-again", None)


@pg
def test_rejected_source_records_are_kept_and_counted(
    store: PostgresStore, workspace: str, clock: FixedClock
) -> None:
    with store.unit_of_work(workspace, WORKER) as uow:
        c = uow.connections.create(Provider.PLAID, "item-rej", None)
        first = [
            SourceRejection("txn-1", "unofficial_currency:XBT", {"amount_text": "0.0001"}),
            SourceRejection("txn-2", "account_not_mapped", {"plaid_account_id": "acc-9"}),
        ]
        assert uow.connections.record_rejections(c.connection_id, first) == 2
        assert uow.connections.record_rejections(c.connection_id, []) == 0
    clock.advance(minutes=3)
    with store.unit_of_work(workspace, WORKER) as uow:
        # Seen again: not new, last_seen moves, reason may change.
        again = [SourceRejection("txn-1", "unofficial_currency:XBT", {"amount_text": "0.0002"})]
        assert uow.connections.record_rejections(c.connection_id, again) == 0
        rows = {r.external_id: r for r in uow.connections.list_rejections(c.connection_id)}
        assert set(rows) == {"txn-1", "txn-2"}
        assert rows["txn-1"].last_seen_at > rows["txn-1"].first_seen_at
        assert rows["txn-1"].details == {"amount_text": "0.0002"}
        assert rows["txn-2"].provider is Provider.PLAID
        record = uow.connections.get(c.connection_id)
        assert record is not None and record.rejected_records == 2
        assert [r.rejected_records for r in uow.connections.list()] == [2]
        events = uow.events.list(event_type=EventType.SOURCE_RECORD_REJECTED.value)
        assert len(events) == 1
        with pytest.raises(NotFound):
            uow.connections.list_rejections("00000000-0000-4000-8000-000000000009")
