"""Shared plumbing for the PostgreSQL repositories: the per-transaction context, row helpers,
error translation and the workspace write lock.

Lock ordering (the reason this module exists as much as for convenience). Every unit of work
that writes to a workspace appends to its hash chain, which needs the chain-head row lock until
commit. To make writers deadlock-free the store acquires locks in one global order:

1. coordination rows that may be held across provider calls: a job row (fencing), a
   connection credential row, an export item row;
2. the workspace chain head (``StoreContext.lock_workspace``), taken by every mutating
   repository method and by ``lock_for_decision`` *before* it touches any data row;
3. data rows (proposals, transactions, items, ...) in id order.

Writers to one workspace therefore serialise on the chain head; writers to different
workspaces never contend. Readers never take the head.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, LiteralString

import psycopg
from psycopg import errors as pgerrors
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from ledger.canonical import to_canonical
from ledger.contracts.store import Clock, EventType, NewEvent
from ledger.domain import Actor
from ledger.errors import (
    ConflictError,
    DefectError,
    InputError,
    IntegrationUnavailable,
    LedgerError,
    NotFound,
    TransientStoreError,
    is_transient_sqlstate,
)
from ledger.store.crypto import CredentialCipher

if TYPE_CHECKING:
    from ledger.store.repositories.events import PostgresEventRepository

Row = dict[str, Any]
MAX_ERROR_TEXT: Final = 4000


def parse_uuid(value: str, what: str) -> uuid.UUID:
    """Parse an id received from a caller; malformed ids are simply not found."""
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        raise NotFound(f"{what} {value!r} not found") from None


def try_uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


def utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise DefectError("naive datetime read from or written to the database")
    return value.astimezone(UTC)


def utc_opt(value: datetime | None) -> datetime | None:
    return None if value is None else utc(value)


def jsonb(value: Any) -> Jsonb:
    """Canonical (float-free, sorted) JSON for a jsonb column."""
    return Jsonb(to_canonical(value))


def clip(text: str, limit: int = MAX_ERROR_TEXT) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


# ============================================================================================
# Error translation
# ============================================================================================


def translate_error(exc: psycopg.Error) -> LedgerError:
    """Map a database error to the ledger error taxonomy.

    Constraint violations become ``ConflictError`` naming the constraint, so API clients get a
    409 they can act on; serialisation failures and deadlocks are conflicts the caller retries;
    attempts to mutate insert-only data are defects (the application must never try).
    """
    diag = exc.diag
    constraint = diag.constraint_name
    primary = diag.message_primary or str(exc).strip()
    where = f" (constraint {constraint})" if constraint else ""
    if isinstance(exc, pgerrors.UniqueViolation | pgerrors.ExclusionViolation):
        return ConflictError(f"conflicts with existing data{where}: {primary}")
    if isinstance(
        exc,
        pgerrors.CheckViolation | pgerrors.ForeignKeyViolation | pgerrors.NotNullViolation,
    ):
        return ConflictError(f"rejected by a database constraint{where}: {primary}")
    if isinstance(exc, pgerrors.SerializationFailure | pgerrors.DeadlockDetected):
        return TransientStoreError(f"concurrent update, retry the operation: {primary}")
    if isinstance(exc, pgerrors.LockNotAvailable | pgerrors.QueryCanceled):
        return TransientStoreError(
            f"database statement timed out waiting for locks or work: {primary}"
        )
    if isinstance(exc, pgerrors.InFailedSqlTransaction):
        return DefectError(
            "the unit of work was used after one of its operations failed; a failed unit of "
            "work rolls back as a whole, so start a new one"
        )
    if isinstance(exc, pgerrors.InsufficientPrivilege):
        return DefectError(f"attempted to modify append-only data: {primary}")
    if isinstance(exc, psycopg.OperationalError):
        return IntegrationUnavailable(
            "database", clip(primary, 500), transient=is_transient_sqlstate(exc.sqlstate)
        )
    if isinstance(exc, psycopg.DataError):
        return InputError(f"invalid value for the database: {primary}")
    return DefectError(f"database error {diag.sqlstate or type(exc).__name__}: {primary}")


# ============================================================================================
# Per-transaction context
# ============================================================================================


class StoreContext:
    """One database transaction, its workspace (``None`` for the system unit of work), the
    acting principal and the clock. Repositories hold a reference to it; nothing commits here."""

    def __init__(
        self,
        conn: psycopg.Connection[Any],
        *,
        workspace_id: uuid.UUID | None,
        actor: Actor,
        clock: Clock,
        cipher: CredentialCipher,
    ) -> None:
        self.conn = conn
        self.workspace = workspace_id
        self.actor = actor
        self.clock = clock
        self.cipher = cipher
        self.closed = False
        self._head_locked = False
        self._events: PostgresEventRepository | None = None

    # -- identity ---------------------------------------------------------------------------

    @property
    def ws(self) -> uuid.UUID:
        if self.workspace is None:
            raise DefectError(
                "this operation needs a workspace-scoped unit of work; the system unit of work "
                "only supports job leasing and webhook routing"
            )
        return self.workspace

    @property
    def ws_text(self) -> str:
        return str(self.ws)

    def now(self) -> datetime:
        current = self.clock.now()
        if current.tzinfo is None:
            raise DefectError("Clock.now() returned a naive datetime")
        return current.astimezone(UTC)

    # -- statements ---------------------------------------------------------------------------

    def _check_open(self) -> None:
        if self.closed:
            raise DefectError("unit of work already ended; repositories cannot be used after it")

    def rows(self, query: LiteralString, params: Mapping[str, Any] | None = None) -> list[Row]:
        self._check_open()
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(query, params)
            return cur.fetchall() if cur.description is not None else []

    def row(self, query: LiteralString, params: Mapping[str, Any] | None = None) -> Row | None:
        result = self.rows(query, params)
        if len(result) > 1:
            raise DefectError("query expected at most one row")
        return result[0] if result else None

    def execute(self, query: LiteralString, params: Mapping[str, Any] | None = None) -> int:
        self._check_open()
        with self.conn.cursor() as cur:
            cur.execute(query, params)
            return cur.rowcount

    def executemany(self, query: LiteralString, params: Sequence[Mapping[str, Any]]) -> None:
        self._check_open()
        if not params:
            return
        with self.conn.cursor() as cur:
            cur.executemany(query, params)

    def check_deferred(self, *constraints: LiteralString) -> None:
        """Fire the named deferred constraint triggers now (and re-defer them), so violations
        surface inside the repository call that caused them instead of at commit."""
        for name in constraints:
            self.execute("SET CONSTRAINTS " + name + " IMMEDIATE")
            self.execute("SET CONSTRAINTS " + name + " DEFERRED")

    # -- workspace write lock and audit ---------------------------------------------------------

    def lock_workspace(self) -> None:
        """Take the chain-head row lock (step 2 of the lock order). Idempotent per transaction."""
        if self._head_locked:
            return
        found = self.row(
            "SELECT seq FROM ledger.chain_heads WHERE workspace_id = %(ws)s FOR UPDATE",
            {"ws": self.ws},
        )
        if found is None:
            raise DefectError(f"workspace {self.ws} has no chain head")
        self._head_locked = True

    def bind_events(self, events: PostgresEventRepository) -> None:
        self._events = events

    def emit(
        self,
        event_type: EventType,
        payload: Mapping[str, Any],
        subject_ids: Iterable[str] = (),
    ) -> None:
        """Append one audit event in this transaction (payloads never carry secrets)."""
        if self._events is None:
            raise DefectError("store context has no event repository bound")
        self._events.append(NewEvent(event_type, dict(payload), tuple(dict.fromkeys(subject_ids))))


def advisory_key(*parts: str) -> int:
    """Signed 64-bit key for ``pg_advisory_xact_lock`` derived from ``parts`` (collisions only
    over-serialise; they never let two holders in at once)."""
    raw = hashlib.sha256("|".join(("ledger", *parts)).encode()).digest()
    return int.from_bytes(raw[:8], "big", signed=True)


def require_found[T](value: T | None, what: str) -> T:
    if value is None:
        raise NotFound(f"{what} not found")
    return value
