"""Fixtures for the PostgreSQL store tests (helpers live in ``store.kit``)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from ledger.config.settings import TokenKey
from ledger.store import PostgresStore
from store.kit import ADMIN, Seed, StoreFactory, World, make_key
from testkit.clock import FixedClock
from testkit.postgres import TestDatabase


@pytest.fixture(scope="session")
def token_keys() -> tuple[TokenKey, ...]:
    return (make_key("k2026"),)


@pytest.fixture
def store_factory(pg_database: TestDatabase, clock: FixedClock) -> Iterator[StoreFactory]:
    factory = StoreFactory(pg_database, clock)
    try:
        yield factory
    finally:
        for store in factory.created:
            store.close()


@pytest.fixture
def store(store_factory: StoreFactory, token_keys: tuple[TokenKey, ...]) -> PostgresStore:
    return store_factory(token_keys)


@pytest.fixture
def superuser(pg_database: TestDatabase) -> Iterator[psycopg.Connection[tuple[Any, ...]]]:
    """Direct connection to the disposable test database, for tampering and inspection."""
    with psycopg.connect(pg_database.dsn, autocommit=True, connect_timeout=10) as conn:
        yield conn


@pytest.fixture
def workspace(store: PostgresStore) -> str:
    return store.create_workspace("Northwind Property Management", ADMIN).workspace_id


@pytest.fixture
def seed(store: PostgresStore, clock: FixedClock) -> Seed:
    return Seed(store, clock)


@pytest.fixture
def world(seed: Seed, workspace: str) -> World:
    return seed.world(workspace)
