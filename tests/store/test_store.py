"""Store wiring: build_store, migrations, health, workspace creation, rule sets, secrecy."""

from __future__ import annotations

from typing import Any

import psycopg
import pytest

from ledger.config.settings import DatabaseSettings, Secret
from ledger.contracts.store import EventType
from ledger.errors import (
    ConfigurationError,
    InputError,
    IntegrationUnavailable,
    NotFound,
    RulesetError,
)
from ledger.store import PostgresStore, build_store
from ledger.store.migrations import list_migrations
from store.kit import ADMIN, Seed
from testkit.clock import FixedClock
from testkit.postgres import TestDatabase

pytestmark = pytest.mark.postgres


def test_ping_and_session_settings(store: PostgresStore, pg_database: TestDatabase) -> None:
    assert store.ping() is True
    assert pg_database.dsn not in repr(store)
    with store.system_unit_of_work() as uow:
        row = uow.events._ctx.row(  # session configuration as the store sets it
            "SELECT current_setting('transaction_isolation') AS iso, "
            "current_setting('statement_timeout') AS st, current_setting('TimeZone') AS tz, "
            "current_setting('application_name') AS app"
        )
    assert row == {"iso": "read committed", "st": "20s", "tz": "UTC", "app": "ledger"}


def test_migrate_is_idempotent(store: PostgresStore, superuser: psycopg.Connection[Any]) -> None:
    assert list(store.migrate()) == []
    names = [
        r[0]
        for r in superuser.execute(
            "SELECT name FROM ledger.schema_migrations ORDER BY name"
        ).fetchall()
    ]
    assert names == [m.name for m in list_migrations()]
    assert any(n.startswith("0002_") for n in names)


def test_migrate_without_schema_privileges_names_the_role_problem(
    store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Running migrations as the service role (which owns nothing) is a deployment mistake to
    # report as configuration, not a defect about append-only data.
    def refuse(conn: psycopg.Connection[Any]) -> list[str]:
        raise psycopg.errors.InsufficientPrivilege("permission denied for schema ledger")

    monkeypatch.setattr("ledger.store.postgres.apply_migrations", refuse)
    with pytest.raises(ConfigurationError, match="schema owner") as err:
        store.migrate()
    assert err.value.setting == "LEDGER_DATABASE_URL"
    assert "permission denied for schema ledger" in str(err.value)


def test_unreachable_database_is_integration_unavailable(clock: FixedClock) -> None:
    store = build_store(
        DatabaseSettings(
            url=Secret("postgresql://postgres@127.0.0.1:1/ledger_test_unreachable"),
            pool_min_size=0,
            pool_max_size=1,
            statement_timeout_ms=1000,
        ),
        clock=clock,
        token_keys=(),
    )
    try:
        with pytest.raises(IntegrationUnavailable):
            store.ping()
    finally:
        store.close()


def test_create_workspace_validation(store: PostgresStore) -> None:
    with pytest.raises(InputError):
        store.create_workspace("", ADMIN)
    with pytest.raises(InputError):
        store.create_workspace("x" * 201, ADMIN)


def test_rulesets(store: PostgresStore, workspace: str, seed: Seed) -> None:
    text = seed.ruleset_text()
    with store.unit_of_work(workspace, ADMIN) as uow:
        assert uow.rulesets.active() is None
        record = uow.rulesets.register(text)
        assert uow.rulesets.register(text) == record  # idempotent
        assert record.source_text == text and record.registered_by == ADMIN.subject
        assert uow.rulesets.get(record.ruleset_id) == record
        assert uow.rulesets.parsed(record.ruleset_id).ruleset_id == record.ruleset_id
        uow.rulesets.activate(record.ruleset_id)
        uow.rulesets.activate(record.ruleset_id)
        active = uow.rulesets.active()
        assert active is not None and active.ruleset_id == record.ruleset_id
        with pytest.raises(NotFound):
            uow.rulesets.activate("missing@1#000000000000")
        with pytest.raises(NotFound):
            uow.rulesets.parsed("missing@1#000000000000")
        assert len(uow.events.list(event_type=EventType.RULESET_REGISTERED.value)) == 1
    with pytest.raises(RulesetError), store.unit_of_work(workspace, ADMIN) as uow:
        uow.rulesets.register("this is not = [valid toml")
