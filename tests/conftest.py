"""Root fixtures shared by every test package."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from hypothesis import HealthCheck, settings

from ledger.config.ruleset import Ruleset
from testkit.builders import example_ruleset
from testkit.clock import FixedClock
from testkit.postgres import TestDatabase, admin_dsn, create_database, drop_database

# Property tests: deterministic in CI (derandomize), more examples when HYPOTHESIS_PROFILE=deep.
settings.register_profile(
    "default", deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow]
)
settings.register_profile("deep", deadline=None, max_examples=2000)
settings.load_profile("default")


@pytest.fixture(scope="session")
def ruleset() -> Ruleset:
    return example_ruleset()


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


@pytest.fixture(scope="session")
def pg_admin_dsn() -> str:
    dsn = admin_dsn()
    if dsn is None:
        pytest.skip("LEDGER_TEST_PG_ADMIN_DSN is not set; PostgreSQL tests not run")
    return dsn


@pytest.fixture(scope="session")
def pg_template(pg_admin_dsn: str) -> Iterator[TestDatabase]:
    """A migrated template database, built once per test session (per xdist worker)."""
    db = create_database(pg_admin_dsn, migrate=True)
    try:
        yield db
    finally:
        drop_database(pg_admin_dsn, db)


@pytest.fixture
def pg_database(pg_admin_dsn: str, pg_template: TestDatabase) -> Iterator[TestDatabase]:
    """A fresh migrated database for one test."""
    db = create_database(pg_admin_dsn, template=pg_template.name)
    try:
        yield db
    finally:
        drop_database(pg_admin_dsn, db)
