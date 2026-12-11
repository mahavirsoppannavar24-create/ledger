"""Provider connections, encrypted credentials, sync cursors, OAuth states, account mappings,
source rejections."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final, LiteralString

from ledger.contracts.store import (
    AccountMapping,
    ConnectionRecord,
    ConnectionStatus,
    CredentialKind,
    CredentialValue,
    EventType,
    OAuthState,
    Provider,
    SourceRejection,
    SourceRejectionRecord,
)
from ledger.errors import ConflictError, InputError, NotFound
from ledger.store.crypto import EncryptedValue, credential_aad
from ledger.store.repositories._base import (
    Row,
    StoreContext,
    advisory_key,
    jsonb,
    parse_uuid,
    try_uuid,
    utc,
    utc_opt,
)

MIN_STATE_LENGTH: Final = 32
MAX_REJECTION_DETAIL: Final = 500

# Connection rows with their rejection count (the connection's warning).
_SELECT_CONNECTION: Final[LiteralString] = """
    SELECT c.*,
           (SELECT count(*) FROM ledger.source_rejections r
             WHERE r.connection_id = c.connection_id) AS rejected_records
      FROM ledger.connections c"""


def _connection(row: Row) -> ConnectionRecord:
    return ConnectionRecord(
        connection_id=str(row["connection_id"]),
        workspace_id=str(row["workspace_id"]),
        provider=Provider(row["provider"]),
        external_id=row["external_id"],
        status=ConnectionStatus(row["status"]),
        status_reason=row["status_reason"],
        created_at=utc(row["created_at"]),
        display_name=row["display_name"],
        rejected_records=int(row.get("rejected_records") or 0),
    )


def _clean_details(details: Any) -> dict[str, Any]:
    """Only short scalar values: a rejection row identifies a record, it is not a payload copy."""
    out: dict[str, Any] = {}
    if not isinstance(details, dict):
        return out
    for key, value in sorted(details.items()):
        if not isinstance(key, str) or isinstance(value, bool):
            continue
        if isinstance(value, str):
            out[key[:64]] = value[:MAX_REJECTION_DETAIL]
        elif isinstance(value, int) or value is None:
            out[key[:64]] = value
    return out


class PostgresCredentialHandle:
    """Holds ``SELECT ... FOR UPDATE`` on the credential row for the rest of the transaction.

    The row lock alone cannot serialise the *first* store of a credential (there is no row to
    lock yet), so ``lock_credential`` first takes a transaction-scoped advisory lock keyed by
    (connection, kind). Both locks belong to the coordination tier of the lock order: they are
    taken before the workspace chain head, never after it.
    """

    def __init__(
        self,
        ctx: StoreContext,
        connection_id: uuid.UUID,
        kind: CredentialKind,
        row: Row | None,
    ) -> None:
        self._ctx = ctx
        self._connection_id = connection_id
        self._kind = kind
        self._row = row
        self._cached: CredentialValue | None = None

    def __repr__(self) -> str:
        return f"CredentialHandle(connection={self._connection_id}, kind={self._kind.value})"

    def _aad(self) -> bytes:
        return credential_aad(self._ctx.ws_text, str(self._connection_id), self._kind.value)

    @property
    def current(self) -> CredentialValue | None:
        if self._row is None or self._row["purged_at"] is not None:
            return None
        if self._cached is None:
            stored = EncryptedValue(
                key_id=self._row["key_id"],
                nonce=bytes(self._row["nonce"]),
                ciphertext=bytes(self._row["ciphertext"]),
            )
            self._cached = CredentialValue(
                kind=self._kind,
                value=self._ctx.cipher.decrypt(stored, aad=self._aad()),
                expires_at=utc_opt(self._row["expires_at"]),
                version=int(self._row["version"]),
            )
        return self._cached

    def replace(self, value: str, expires_at: datetime | None) -> CredentialValue:
        ctx = self._ctx
        if not value:
            raise InputError("credential value is empty")
        sealed = ctx.cipher.encrypt(value, aad=self._aad())
        ctx.lock_workspace()
        now = ctx.now()
        params = {
            "conn": self._connection_id,
            "kind": self._kind.value,
            "key_id": sealed.key_id,
            "nonce": sealed.nonce,
            "ct": sealed.ciphertext,
            "exp": utc_opt(expires_at),
            "now": now,
        }
        if self._row is None:
            row = ctx.row(
                """INSERT INTO ledger.connection_credentials (connection_id, kind, key_id, nonce,
                       ciphertext, expires_at, version, updated_at)
                   VALUES (%(conn)s, %(kind)s, %(key_id)s, %(nonce)s, %(ct)s, %(exp)s, 1, %(now)s)
                   RETURNING *""",
                params,
            )
        else:
            row = ctx.row(
                """UPDATE ledger.connection_credentials
                      SET key_id = %(key_id)s, nonce = %(nonce)s, ciphertext = %(ct)s,
                          expires_at = %(exp)s, version = version + 1, updated_at = %(now)s,
                          purged_at = NULL
                    WHERE connection_id = %(conn)s AND kind = %(kind)s
                    RETURNING *""",
                params,
            )
        if row is None:
            raise NotFound("credential row disappeared while locked")
        self._row = row
        self._cached = CredentialValue(
            kind=self._kind,
            value=value,
            expires_at=utc_opt(row["expires_at"]),
            version=int(row["version"]),
        )
        # Never the value, never the ciphertext: which credential, which key, which version.
        ctx.emit(
            EventType.CREDENTIAL_ROTATED,
            {
                "connection_id": str(self._connection_id),
                "kind": self._kind.value,
                "version": int(row["version"]),
                "key_id": sealed.key_id,
                "expires_at": utc_opt(row["expires_at"]),
            },
            (str(self._connection_id),),
        )
        return self._cached

    def purge(self) -> bool:
        ctx = self._ctx
        if self._row is None or self._row["purged_at"] is not None:
            return False
        ctx.lock_workspace()
        row = ctx.row(
            """UPDATE ledger.connection_credentials
                  SET key_id = NULL, nonce = NULL, ciphertext = NULL, expires_at = NULL,
                      purged_at = %(now)s, version = version + 1, updated_at = %(now)s
                WHERE connection_id = %(conn)s AND kind = %(kind)s
                RETURNING *""",
            {"conn": self._connection_id, "kind": self._kind.value, "now": ctx.now()},
        )
        if row is None:
            raise NotFound("credential row disappeared while locked")
        self._row = row
        self._cached = None
        ctx.emit(
            EventType.CREDENTIAL_PURGED,
            {
                "connection_id": str(self._connection_id),
                "kind": self._kind.value,
                "version": int(row["version"]),
            },
            (str(self._connection_id),),
        )
        return True


class PostgresConnectionRepository:
    def __init__(self, ctx: StoreContext) -> None:
        self._ctx = ctx

    def _require(self, connection_id: str, *, lock: bool = False) -> Row:
        ctx = self._ctx
        conn_uuid = parse_uuid(connection_id, "connection")
        query = (
            "SELECT * FROM ledger.connections WHERE connection_id = %(id)s "
            "AND workspace_id = %(ws)s FOR NO KEY UPDATE"
            if lock
            else "SELECT * FROM ledger.connections WHERE connection_id = %(id)s "
            "AND workspace_id = %(ws)s"
        )
        row = ctx.row(query, {"id": conn_uuid, "ws": ctx.ws})
        if row is None:
            raise NotFound(f"connection {connection_id!r} not found")
        return row

    def create(
        self, provider: Provider, external_id: str, display_name: str | None
    ) -> ConnectionRecord:
        ctx = self._ctx
        ctx.lock_workspace()
        if not external_id:
            raise InputError("connection external id is empty")
        now = ctx.now()
        row = ctx.row(
            """INSERT INTO ledger.connections (connection_id, workspace_id, provider, external_id,
                   display_name, status, status_reason, created_at, updated_at)
               VALUES (%(id)s, %(ws)s, %(provider)s, %(ext)s, %(name)s, 'active', NULL, %(now)s,
                   %(now)s)
               ON CONFLICT (provider, external_id) WHERE status <> 'disconnected' DO NOTHING
               RETURNING *""",
            {
                "id": uuid.uuid4(),
                "ws": ctx.ws,
                "provider": provider.value,
                "ext": external_id,
                "name": display_name,
                "now": now,
            },
        )
        if row is not None:
            record = _connection(row)
            # Reconnecting a provider account this workspace disconnected earlier: write-back
            # mappings follow the account to its new connection (sync cursors do not: the new
            # connection starts with a full sync).
            predecessor = ctx.row(
                """SELECT connection_id FROM ledger.connections
                    WHERE provider = %(p)s AND external_id = %(e)s AND workspace_id = %(ws)s
                      AND status = 'disconnected'
                    ORDER BY created_at DESC, connection_id DESC LIMIT 1""",
                {"p": provider.value, "e": external_id, "ws": ctx.ws},
            )
            moved: list[str] = []
            if predecessor is not None:
                moved = [
                    r["account_id"]
                    for r in ctx.rows(
                        """UPDATE ledger.account_mappings SET connection_id = %(new)s
                            WHERE connection_id = %(old)s RETURNING account_id""",
                        {"new": row["connection_id"], "old": predecessor["connection_id"]},
                    )
                ]
            ctx.emit(
                EventType.CONNECTION_CREATED,
                {
                    "connection_id": record.connection_id,
                    "provider": provider.value,
                    "external_id": external_id,
                    "display_name": display_name,
                    "replaces": str(predecessor["connection_id"]) if predecessor else None,
                    "account_mappings_moved": sorted(moved),
                },
                (record.connection_id,),
            )
            return record
        existing = ctx.row(
            _SELECT_CONNECTION + " WHERE c.provider = %(p)s AND c.external_id = %(e)s"
            " AND c.status <> 'disconnected'",
            {"p": provider.value, "e": external_id},
        )
        if existing is None:
            raise ConflictError("connection was created and disconnected concurrently; retry")
        if existing["workspace_id"] != ctx.ws:
            # One provider account (Plaid item, QBO company) feeds exactly one workspace at a
            # time, so webhook routing by external id is unambiguous.
            raise ConflictError(
                f"this {provider.value} account is already connected to another workspace"
            )
        return _connection(existing)

    def get(self, connection_id: str) -> ConnectionRecord | None:
        conn_uuid = try_uuid(connection_id)
        if conn_uuid is None:
            return None
        row = self._ctx.row(
            _SELECT_CONNECTION + " WHERE c.connection_id = %(id)s AND c.workspace_id = %(ws)s",
            {"id": conn_uuid, "ws": self._ctx.ws},
        )
        return None if row is None else _connection(row)

    def find_by_external(self, provider: Provider, external_id: str) -> ConnectionRecord | None:
        row = self._ctx.row(
            _SELECT_CONNECTION
            + """ WHERE c.provider = %(p)s AND c.external_id = %(e)s
                  ORDER BY (c.status <> 'disconnected') DESC, c.created_at DESC,
                           c.connection_id DESC
                  LIMIT 1""",
            {"p": provider.value, "e": external_id},
        )
        return None if row is None else _connection(row)

    def list(self) -> Sequence[ConnectionRecord]:
        rows = self._ctx.rows(
            _SELECT_CONNECTION
            + " WHERE c.workspace_id = %(ws)s ORDER BY c.created_at, c.connection_id",
            {"ws": self._ctx.ws},
        )
        return [_connection(r) for r in rows]

    def set_status(
        self, connection_id: str, status: ConnectionStatus, reason: str | None
    ) -> ConnectionRecord:
        ctx = self._ctx
        ctx.lock_workspace()
        row = self._require(connection_id, lock=True)
        current = ConnectionStatus(row["status"])
        if current is ConnectionStatus.DISCONNECTED and status is not ConnectionStatus.DISCONNECTED:
            raise ConflictError("a disconnected connection cannot be reactivated; connect again")
        if current is status and row["status_reason"] == reason:
            return _connection(row)
        updated = ctx.row(
            """UPDATE ledger.connections
                  SET status = %(status)s, status_reason = %(reason)s, updated_at = %(now)s
                WHERE connection_id = %(id)s RETURNING *""",
            {
                "status": status.value,
                "reason": reason,
                "now": ctx.now(),
                "id": row["connection_id"],
            },
        )
        if updated is None:
            raise NotFound(f"connection {connection_id!r} not found")
        ctx.emit(
            EventType.CONNECTION_STATUS_CHANGED,
            {
                "connection_id": str(row["connection_id"]),
                "from": current.value,
                "to": status.value,
                "reason": reason,
            },
            (str(row["connection_id"]),),
        )
        return _connection(updated)

    def lock_credential(self, connection_id: str, kind: CredentialKind) -> PostgresCredentialHandle:
        ctx = self._ctx
        conn_uuid = parse_uuid(connection_id, "connection")
        self._require(connection_id)
        query = (
            "SELECT * FROM ledger.connection_credentials WHERE connection_id = %(c)s "
            "AND kind = %(k)s FOR UPDATE"
        )
        params = {"c": conn_uuid, "k": kind.value}
        ctx.execute(
            "SELECT pg_advisory_xact_lock(%(key)s)",
            {"key": advisory_key("credential", str(conn_uuid), kind.value)},
        )
        row = ctx.row(query, params)
        return PostgresCredentialHandle(ctx, conn_uuid, kind, row)

    def get_cursor(self, connection_id: str, stream: str) -> str | None:
        self._require(connection_id)
        row = self._ctx.row(
            "SELECT cursor FROM ledger.sync_cursors WHERE connection_id = %(c)s AND stream = %(s)s",
            {"c": parse_uuid(connection_id, "connection"), "s": stream},
        )
        return None if row is None else str(row["cursor"])

    def set_cursor(self, connection_id: str, stream: str, cursor: str) -> None:
        ctx = self._ctx
        ctx.lock_workspace()
        self._require(connection_id)
        ctx.execute(
            """INSERT INTO ledger.sync_cursors (connection_id, stream, cursor, updated_at)
               VALUES (%(c)s, %(s)s, %(cursor)s, %(now)s)
               ON CONFLICT (connection_id, stream)
               DO UPDATE SET cursor = EXCLUDED.cursor, updated_at = EXCLUDED.updated_at""",
            {
                "c": parse_uuid(connection_id, "connection"),
                "s": stream,
                "cursor": cursor,
                "now": ctx.now(),
            },
        )
        # The cursor value itself is an opaque provider token and stays out of the log.
        ctx.emit(
            EventType.SOURCE_CURSOR_ADVANCED,
            {"connection_id": connection_id, "stream": stream},
            (connection_id,),
        )

    def create_oauth_state(self, state: OAuthState) -> None:
        """Not audited: a state is an ephemeral CSRF secret, and the connection it leads to is."""
        ctx = self._ctx
        if len(state.state) < MIN_STATE_LENGTH:
            raise InputError(f"OAuth state must be at least {MIN_STATE_LENGTH} characters")
        if state.workspace_id != ctx.ws_text:
            raise ConflictError("OAuth state belongs to a different workspace")
        ctx.execute(
            """INSERT INTO ledger.oauth_states (state, provider, workspace_id, created_by,
                   expires_at, return_to)
               VALUES (%(state)s, %(provider)s, %(ws)s, %(by)s, %(exp)s, %(ret)s)""",
            {
                "state": state.state,
                "provider": state.provider.value,
                "ws": ctx.ws,
                "by": state.created_by,
                "exp": utc(state.expires_at),
                "ret": state.return_to,
            },
        )

    def consume_oauth_state(self, state: str, now: datetime) -> OAuthState:
        """Works on the system unit of work too: the OAuth callback learns its workspace from
        the state. The row is deleted in the same statement that reads it, so a state is usable
        exactly once even under concurrent callbacks."""
        ctx = self._ctx
        row = ctx.row(
            """DELETE FROM ledger.oauth_states
                WHERE state = %(state)s
                  AND (%(ws)s::uuid IS NULL OR workspace_id = %(ws)s::uuid)
                RETURNING *""",
            {"state": state, "ws": ctx.workspace},
        )
        if row is None:
            raise NotFound("OAuth state not found or already used")
        expires_at = utc(row["expires_at"])
        if expires_at <= utc(now):
            raise NotFound("OAuth state expired")
        return OAuthState(
            state=row["state"],
            provider=Provider(row["provider"]),
            workspace_id=str(row["workspace_id"]),
            created_by=row["created_by"],
            expires_at=expires_at,
            return_to=row["return_to"],
        )

    def map_account(self, mapping: AccountMapping) -> None:
        ctx = self._ctx
        ctx.lock_workspace()
        self._require(mapping.connection_id)
        account = ctx.row(
            "SELECT 1 FROM ledger.bank_accounts WHERE account_id = %(a)s AND workspace_id = %(ws)s",
            {"a": mapping.account_id, "ws": ctx.ws},
        )
        if account is None:
            raise NotFound(f"bank account {mapping.account_id!r} not found")
        ctx.execute(
            """INSERT INTO ledger.account_mappings (account_id, connection_id, external_account_id,
                   external_account_name, created_at)
               VALUES (%(a)s, %(c)s, %(ext)s, %(name)s, %(now)s)
               ON CONFLICT (account_id) DO UPDATE
                 SET connection_id = EXCLUDED.connection_id,
                     external_account_id = EXCLUDED.external_account_id,
                     external_account_name = EXCLUDED.external_account_name""",
            {
                "a": mapping.account_id,
                "c": parse_uuid(mapping.connection_id, "connection"),
                "ext": mapping.external_account_id,
                "name": mapping.external_account_name,
                "now": ctx.now(),
            },
        )
        ctx.emit(
            EventType.ACCOUNT_MAPPED,
            {
                "account_id": mapping.account_id,
                "connection_id": mapping.connection_id,
                "external_account_id": mapping.external_account_id,
                "external_account_name": mapping.external_account_name,
            },
            (mapping.account_id, mapping.connection_id),
        )

    def account_mapping(self, account_id: str) -> AccountMapping | None:
        row = self._ctx.row(
            """SELECT m.* FROM ledger.account_mappings m
                 JOIN ledger.bank_accounts a ON a.account_id = m.account_id
                WHERE m.account_id = %(a)s AND a.workspace_id = %(ws)s""",
            {"a": account_id, "ws": self._ctx.ws},
        )
        if row is None:
            return None
        return AccountMapping(
            account_id=row["account_id"],
            connection_id=str(row["connection_id"]),
            external_account_id=row["external_account_id"],
            external_account_name=row["external_account_name"],
        )

    def record_rejections(self, connection_id: str, rejections: Sequence[SourceRejection]) -> int:
        ctx = self._ctx
        if not rejections:
            return 0
        ctx.lock_workspace()
        row = self._require(connection_id)
        by_id: dict[str, SourceRejection] = {}
        for rejection in rejections:
            if not rejection.external_id:
                raise InputError("a rejected record needs its provider id")
            by_id[rejection.external_id] = rejection  # last report of a record wins
        now = ctx.now()
        new_ids = [
            r["external_id"]
            for r in ctx.rows(
                """INSERT INTO ledger.source_rejections AS s (workspace_id, connection_id,
                       provider, external_id, reason, details, first_seen_at, last_seen_at)
                   SELECT %(ws)s, %(conn)s, %(provider)s, x.external_id, x.reason, x.details,
                          %(now)s, %(now)s
                     FROM jsonb_to_recordset(%(rows)s)
                          AS x(external_id text, reason text, details jsonb)
                   ON CONFLICT (connection_id, external_id) DO UPDATE
                     SET reason = EXCLUDED.reason, details = EXCLUDED.details,
                         last_seen_at = EXCLUDED.last_seen_at
                   RETURNING s.external_id, (s.xmax = 0) AS created""",
                {
                    "ws": ctx.ws,
                    "conn": row["connection_id"],
                    "provider": row["provider"],
                    "now": now,
                    "rows": jsonb(
                        [
                            {
                                "external_id": r.external_id,
                                "reason": r.reason[:MAX_REJECTION_DETAIL],
                                "details": _clean_details(dict(r.details)),
                            }
                            for _, r in sorted(by_id.items())
                        ]
                    ),
                },
            )
            if r["created"]
        ]
        if new_ids:
            ctx.emit(
                EventType.SOURCE_RECORD_REJECTED,
                {
                    "connection_id": connection_id,
                    "provider": row["provider"],
                    "rejected": [
                        {"id": eid, "reason": by_id[eid].reason[:MAX_REJECTION_DETAIL]}
                        for eid in sorted(new_ids)
                    ],
                },
                (connection_id,),
            )
        return len(new_ids)

    def list_rejections(
        self, connection_id: str, *, limit: int = 200
    ) -> Sequence[SourceRejectionRecord]:
        row = self._require(connection_id)
        rows = self._ctx.rows(
            """SELECT * FROM ledger.source_rejections WHERE connection_id = %(c)s
                ORDER BY last_seen_at DESC, external_id LIMIT %(limit)s""",
            {"c": row["connection_id"], "limit": max(1, min(limit, 1000))},
        )
        return [
            SourceRejectionRecord(
                connection_id=str(r["connection_id"]),
                provider=Provider(r["provider"]),
                external_id=r["external_id"],
                reason=r["reason"],
                details=dict(r["details"]),
                first_seen_at=utc(r["first_seen_at"]),
                last_seen_at=utc(r["last_seen_at"]),
            )
            for r in rows
        ]
