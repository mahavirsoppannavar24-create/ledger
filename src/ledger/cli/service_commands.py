"""Service-side commands: serve, worker, migrate, verify-chain, check-config.

Settings come from the environment (``ledger.config.settings.Settings.from_env``); nothing here
reads a configuration file of its own. A command that needs the database exits with code 3 when
``LEDGER_DATABASE_URL`` is not set, before anything is started.

``migrate`` and ``verify-chain`` are operator commands: whoever runs them holds the database
credentials directly (the migration role for ``migrate``), so they act as the system actor
``system:cli`` instead of an OIDC user. ``verify-chain`` only reads.
"""

from __future__ import annotations

import os
import signal
import socket
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from types import FrameType

import click

from ledger.app.container import AppContainer
from ledger.app.wiring import build_container
from ledger.cli import render
from ledger.cli._core import EXIT_CONFIGURATION, EXIT_DEFECT, EXIT_RUNTIME, emit, fail
from ledger.config.settings import DatabaseSettings, Settings, Unavailable
from ledger.contracts.store import Store
from ledger.domain import Actor
from ledger.errors import ConfigurationError, LedgerError

CLI_ACTOR = Actor.system("cli")


def _settings() -> Settings:
    return Settings.from_env(os.environ)


def _require_database(settings: Settings) -> DatabaseSettings:
    if isinstance(settings.database, Unavailable):
        raise ConfigurationError("LEDGER_DATABASE_URL", settings.database.reason)
    return settings.database


def _close(store: object) -> None:
    close = getattr(store, "close", None)
    if callable(close):
        close()


@contextmanager
def _container(settings: Settings) -> Iterator[AppContainer]:
    container = build_container(settings)
    try:
        yield container
    finally:
        if not isinstance(container.store, Unavailable):
            _close(container.store)


@contextmanager
def _store(settings: Settings) -> Iterator[Store]:
    _require_database(settings)
    with _container(settings) as container:
        yield container.require_store()


@click.command()
@click.option("--host", help="Bind address (default LEDGER_HTTP_HOST or 127.0.0.1).")
@click.option(
    "--port", type=click.IntRange(1, 65535), help="Port (default LEDGER_HTTP_PORT or 18400)."
)
def serve(host: str | None, port: int | None) -> None:
    """Run the HTTP service: JSON API under /api/v1 and the review interface under /ui."""
    import uvicorn  # noqa: PLC0415 - the server is only needed by this command

    from ledger.service.app import create_app  # noqa: PLC0415
    from ledger.service.ui import build_ui_router  # noqa: PLC0415

    settings = _settings()
    container = build_container(settings)
    app = create_app(container, extra_routers=[build_ui_router(container)])
    try:
        uvicorn.run(
            app,
            host=host or settings.http.host,
            port=port or settings.http.port,
            log_config=None,  # the service configures structured logging itself
            proxy_headers=False,  # identity comes from the bearer token, never from headers
            server_header=False,
        )
    finally:
        if not isinstance(container.store, Unavailable):
            _close(container.store)


@click.command()
@click.option("--owner", help="Lease owner id (default hostname:pid).")
@click.option(
    "--poll-seconds", type=click.FloatRange(min=0.05, max=60.0), default=1.0, show_default=True
)
def worker(owner: str | None, poll_seconds: float) -> None:
    """Process queued jobs (runs, syncs, extractions, exports) until SIGINT or SIGTERM."""
    from ledger.app.worker import run_worker  # noqa: PLC0415

    settings = _settings()
    _require_database(settings)
    stop = threading.Event()

    def _stop(signum: int, frame: FrameType | None) -> None:
        stop.set()

    previous = {sig: signal.signal(sig, _stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        with _container(settings) as container:
            run_worker(
                container,
                owner=owner or f"{socket.gethostname()}:{os.getpid()}",
                stop=stop,
                poll_seconds=poll_seconds,
            )
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


@click.command()
def migrate() -> None:
    """Apply pending schema migrations (run as the schema owner role)."""
    with _store(_settings()) as store:
        applied = store.migrate()
    if applied:
        emit("Applied migrations:\n" + "".join(f"  {name}\n" for name in applied))
    else:
        emit("Schema is up to date; no migrations applied.\n")


@click.command(name="verify-chain")
@click.option("--workspace", "workspace_id", required=True, help="Workspace id (uuid).")
def verify_chain(workspace_id: str) -> None:
    """Recompute the workspace's audit hash chain from the stored event bodies.

    Exit 0 when every link verifies, 4 when the chain is broken (tampering or a defect)."""
    with _store(_settings()) as store, store.unit_of_work(workspace_id, CLI_ACTOR) as uow:
        result = uow.events.verify()
    lines = [
        f"Workspace {result.workspace_id}",
        f"  events checked  {result.events_checked}",
        f"  head            seq {result.head_seq}, hash {result.head_hash}",
        f"  chain           {'intact' if result.ok else 'BROKEN'}",
    ]
    if not result.ok:
        lines.append(f"  first bad seq   {result.first_bad_seq}")
        lines.append(f"  problem         {result.problem}")
    emit("\n".join(lines) + "\n")
    if not result.ok:
        raise click.exceptions.Exit(EXIT_DEFECT)


@click.command(name="check-config")
@click.option(
    "--require",
    "required",
    multiple=True,
    help="Capability that must be available (repeatable); exit 3 otherwise.",
)
def check_config(required: Sequence[str]) -> None:
    """Validate the environment settings and list every capability with its state.

    Malformed values exit 3 naming the variable. Unconfigured integrations are listed as
    unavailable with the reason; they fail the command only when named with --require."""
    settings = _settings()
    with _container(settings) as container:
        caps = container.capabilities()
        ping = _ping(container)
    emit(render.capabilities(caps))
    if ping is not None:
        emit(f"\nDatabase ping: {ping}\n")
    by_name = {c.name: c for c in caps}
    unknown = sorted(set(required) - set(by_name))
    if unknown:
        raise click.BadParameter(
            f"unknown capability {', '.join(unknown)}; known: {', '.join(sorted(by_name))}",
            param_hint="--require",
        )
    missing = [name for name in required if not by_name[name].available]
    if missing:
        fail(EXIT_CONFIGURATION, f"required capability unavailable: {', '.join(sorted(missing))}")
    if "database" in required and ping != "ok":
        fail(EXIT_RUNTIME, "the database is configured but does not answer")


def _ping(container: AppContainer) -> str | None:
    """``ok``, the failure, or None when no database is configured. A configured but
    unreachable database is a runtime problem, not a configuration error."""
    if isinstance(container.store, Unavailable):
        return None
    try:
        container.store.ping()
    except LedgerError as exc:
        return f"failed ({exc.code}: {exc.message})"
    return "ok"
