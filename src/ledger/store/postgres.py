"""PostgreSQL implementation of ``ledger.contracts.store.Store``.

Transactions: one unit of work is one READ COMMITTED transaction on a pooled connection.
Correctness under concurrency comes from explicit row locks taken in a fixed order (see
``ledger.store.repositories._base``) and from database constraints, not from SERIALIZABLE
retries: writers to one workspace serialise on its audit-chain head, which they must lock to
append their events anyway.

Timeouts: every session runs with ``statement_timeout`` from settings (lock waits included),
``idle_in_transaction_session_timeout`` so an abandoned transaction cannot hold the workspace
lock indefinitely, a connect timeout, and a bounded wait for a pooled connection.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any, Final, Literal

import psycopg
from psycopg import IsolationLevel
from psycopg_pool import ConnectionPool, PoolTimeout

from ledger.config.settings import DatabaseSettings, TokenKey
from ledger.contracts.store import (
    Clock,
    ConnectionRepository,
    DocumentRepository,
    EventRepository,
    EventType,
    ExportRepository,
    JobRepository,
    ReviewRepository,
    RulesetRepository,
    RunRepository,
    SourceRepository,
    Store,
    WorkspaceRecord,
)
from ledger.domain import Actor
from ledger.errors import (
    ConfigurationError,
    DefectError,
    InputError,
    IntegrationUnavailable,
    LedgerError,
    NotFound,
)
from ledger.store.crypto import CredentialCipher
from ledger.store.migrations import apply_migrations
from ledger.store.repositories import (
    PostgresConnectionRepository,
    PostgresDocumentRepository,
    PostgresEventRepository,
    PostgresExportRepository,
    PostgresJobRepository,
    PostgresReviewRepository,
    PostgresRulesetRepository,
    PostgresRunRepository,
    PostgresSourceRepository,
    StoreContext,
    translate_error,
)
from ledger.store.repositories._base import try_uuid, utc
from ledger.store.repositories.job_expiry import finalize_lost_job

CONNECT_TIMEOUT_SECONDS: Final = 10
PING_WAIT_SECONDS: Final = 5.0
POOL_WAIT_SECONDS: Final = 30.0
IDLE_IN_TRANSACTION_TIMEOUT_MS: Final = 300_000
APPLICATION_NAME: Final = "ledger"
SYSTEM_ACTOR: Final = Actor.system("store")


class PostgresUnitOfWork:
    """Implements ``UnitOfWork``. ``workspace_id`` is ``""`` for the system unit of work."""

    # Declared with the protocol types so mypy checks each repository against its contract.
    workspace_id: str
    actor: Actor
    events: EventRepository
    sources: SourceRepository
    documents: DocumentRepository
    connections: ConnectionRepository
    rulesets: RulesetRepository
    runs: RunRepository
    reviews: ReviewRepository
    exports: ExportRepository
    jobs: JobRepository

    def __init__(self, ctx: StoreContext) -> None:
        self._ctx = ctx
        self.workspace_id = "" if ctx.workspace is None else str(ctx.workspace)
        self.actor = ctx.actor
        events = PostgresEventRepository(ctx)
        ctx.bind_events(events)
        jobs = PostgresJobRepository(ctx, finalize_lost=finalize_lost_job)
        self.events = events
        self.sources = PostgresSourceRepository(ctx)
        self.documents = PostgresDocumentRepository(ctx)
        self.connections = PostgresConnectionRepository(ctx)
        self.rulesets = PostgresRulesetRepository(ctx)
        self.jobs = jobs
        self.runs = PostgresRunRepository(ctx, jobs)
        self.reviews = PostgresReviewRepository(ctx)
        self.exports = PostgresExportRepository(ctx)


class PostgresStore:
    def __init__(
        self,
        pool: ConnectionPool[psycopg.Connection[Any]],
        *,
        conninfo: str,
        connect_kwargs: dict[str, Any],
        clock: Clock,
        cipher: CredentialCipher,
    ) -> None:
        self._pool = pool
        self._conninfo = conninfo
        self._connect_kwargs = connect_kwargs
        self._clock = clock
        self._cipher = cipher

    def __repr__(self) -> str:  # never show the connection string (it may hold a password)
        return f"PostgresStore(pool={self._pool.name!r})"

    def close(self) -> None:
        self._pool.close()

    def __enter__(self) -> PostgresStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- transactions -------------------------------------------------------------------------

    @contextmanager
    def _transaction(
        self, workspace: uuid.UUID | None, actor: Actor, *, wait: float = POOL_WAIT_SECONDS
    ) -> Iterator[tuple[StoreContext, PostgresUnitOfWork]]:
        try:
            with self._pool.connection(timeout=wait) as conn:
                ctx = StoreContext(
                    conn,
                    workspace_id=workspace,
                    actor=actor,
                    clock=self._clock,
                    cipher=self._cipher,
                )
                try:
                    with conn.transaction():
                        yield ctx, PostgresUnitOfWork(ctx)
                finally:
                    ctx.closed = True
        except PoolTimeout as exc:
            raise IntegrationUnavailable(
                "database", f"no connection available within {wait:.0f}s", transient=True
            ) from exc
        except psycopg.Error as exc:
            # Errors raised at commit (deferred constraints) and anything a repository did not
            # translate itself.
            raise translate_error(exc) from exc

    @contextmanager
    def unit_of_work(self, workspace_id: str, actor: Actor) -> Iterator[PostgresUnitOfWork]:
        ws = try_uuid(workspace_id)
        if ws is None:
            raise NotFound(f"workspace {workspace_id!r} not found")
        with self._transaction(ws, actor) as (ctx, uow):
            if (
                ctx.row("SELECT 1 FROM ledger.workspaces WHERE workspace_id = %(ws)s", {"ws": ws})
                is None
            ):
                raise NotFound(f"workspace {workspace_id!r} not found")
            yield uow

    @contextmanager
    def system_unit_of_work(self) -> Iterator[PostgresUnitOfWork]:
        with self._transaction(None, SYSTEM_ACTOR) as (_, uow):
            yield uow

    # -- workspaces ---------------------------------------------------------------------------

    def create_workspace(self, name: str, actor: Actor) -> WorkspaceRecord:
        if not 1 <= len(name) <= 200:
            raise InputError("workspace name must be 1..200 characters")
        ws = uuid.uuid4()
        with self._transaction(ws, actor) as (ctx, _):
            row = ctx.row(
                """INSERT INTO ledger.workspaces (workspace_id, name, created_at)
                   VALUES (%(ws)s, %(name)s, %(now)s) RETURNING *""",
                {"ws": ws, "name": name, "now": ctx.now()},
            )
            if row is None:
                raise DefectError("workspace insert returned no row")
            ctx.emit(EventType.WORKSPACE_CREATED, {"name": name}, (str(ws),))
            return WorkspaceRecord(str(ws), row["name"], utc(row["created_at"]))

    def list_workspaces(self) -> Sequence[WorkspaceRecord]:
        with self._transaction(None, SYSTEM_ACTOR) as (ctx, _):
            return [
                WorkspaceRecord(str(r["workspace_id"]), r["name"], utc(r["created_at"]))
                for r in ctx.rows(
                    "SELECT * FROM ledger.workspaces ORDER BY created_at, workspace_id"
                )
            ]

    # -- operations ---------------------------------------------------------------------------

    def migrate(self) -> Sequence[str]:
        """Apply pending migrations on a dedicated autocommit connection (the runner manages
        its own per-migration transactions and the advisory lock)."""
        try:
            with psycopg.connect(self._conninfo, autocommit=True, **self._connect_kwargs) as conn:
                return apply_migrations(conn)
        except LedgerError:
            raise
        except psycopg.errors.InsufficientPrivilege as exc:
            # Migrations create and alter schema objects. Without that privilege the URL names
            # the wrong role (typically the service role, which owns nothing): a deployment
            # mistake the operator fixes, not an attempt to modify append-only data.
            primary = exc.diag.message_primary or str(exc).strip()
            raise ConfigurationError(
                "LEDGER_DATABASE_URL",
                f"the role cannot apply migrations ({primary}); run `ledger migrate` with the "
                "schema owner's credentials",
            ) from exc
        except psycopg.Error as exc:
            raise translate_error(exc) from exc

    def ping(self) -> Literal[True]:
        # A health check answers quickly rather than queueing behind a saturated pool.
        with self._transaction(None, SYSTEM_ACTOR, wait=PING_WAIT_SECONDS) as (ctx, _):
            row = ctx.row("SELECT 1 AS ok")
            if row is None or row["ok"] != 1:
                raise IntegrationUnavailable("database", "health query returned no row")
            return True


def _session_options(settings: DatabaseSettings) -> str:
    return " ".join(
        (
            f"-c statement_timeout={settings.statement_timeout_ms}",
            f"-c idle_in_transaction_session_timeout={IDLE_IN_TRANSACTION_TIMEOUT_MS}",
            "-c timezone=UTC",
        )
    )


def _configure(conn: psycopg.Connection[Any]) -> None:
    conn.isolation_level = IsolationLevel.READ_COMMITTED


def build_store(
    settings: DatabaseSettings, *, clock: Clock, token_keys: tuple[TokenKey, ...]
) -> PostgresStore:
    """Create the store and start its pool. Connections are opened in the background, so the
    process starts even while the database is unreachable; operations then fail with
    ``IntegrationUnavailable('database', ...)`` after a bounded wait."""
    cipher = CredentialCipher(token_keys)
    connect_kwargs: dict[str, Any] = {
        "connect_timeout": CONNECT_TIMEOUT_SECONDS,
        "options": _session_options(settings),
        "application_name": APPLICATION_NAME,
    }
    conninfo = settings.url.reveal()
    pool: ConnectionPool[psycopg.Connection[Any]] = ConnectionPool(
        conninfo,
        min_size=settings.pool_min_size,
        max_size=max(settings.pool_max_size, settings.pool_min_size, 1),
        kwargs=connect_kwargs,
        configure=_configure,
        check=ConnectionPool.check_connection,
        timeout=POOL_WAIT_SECONDS,
        name="ledger-store",
        open=False,
    )
    pool.open(wait=False)
    return PostgresStore(
        pool, conninfo=conninfo, connect_kwargs=connect_kwargs, clock=clock, cipher=cipher
    )


def _conformance(store: PostgresStore) -> Store:
    """Static check (mypy strict) that the implementation satisfies the store contract,
    including every repository protocol reached through ``UnitOfWork``."""
    return store
