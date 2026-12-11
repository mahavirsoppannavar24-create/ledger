"""Disposable PostgreSQL databases for tests.

Tests marked ``postgres`` need ``LEDGER_TEST_PG_ADMIN_DSN`` (a role allowed to CREATE DATABASE,
e.g. ``postgresql://postgres@127.0.0.1:5432/postgres``). Each pytest worker builds one migrated
template database (``ledger_test_tpl_<hex>``); each test gets a fresh copy
(``ledger_test_<hex>``) and drops it afterwards. Only databases this module created are dropped.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

import psycopg
from psycopg import sql

from ledger.store.migrations import apply_migrations

ADMIN_DSN_ENV = "LEDGER_TEST_PG_ADMIN_DSN"
PREFIX = "ledger_test_"


@dataclass(frozen=True, slots=True)
class TestDatabase:
    __test__ = False  # not a pytest test class

    name: str
    dsn: str


def admin_dsn() -> str | None:
    value = os.environ.get(ADMIN_DSN_ENV, "").strip()
    return value or None


def _dsn_for(admin: str, database: str) -> str:
    parts = urlsplit(admin)
    return urlunsplit(parts._replace(path=f"/{database}"))


def _admin_connection(admin: str) -> psycopg.Connection[tuple[object, ...]]:
    return psycopg.connect(admin, autocommit=True, connect_timeout=10)


def create_database(
    admin: str, *, template: str | None = None, migrate: bool = False
) -> TestDatabase:
    name = f"{PREFIX}{'tpl_' if migrate else ''}{uuid.uuid4().hex[:12]}"
    with _admin_connection(admin) as conn:
        if template is None:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        else:
            conn.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    sql.Identifier(name), sql.Identifier(template)
                )
            )
    db = TestDatabase(name=name, dsn=_dsn_for(admin, name))
    if migrate:
        with psycopg.connect(db.dsn, autocommit=True, connect_timeout=10) as conn:
            apply_migrations(conn)
    return db


def drop_database(admin: str, db: TestDatabase) -> None:
    if not db.name.startswith(PREFIX):
        raise ValueError(f"refusing to drop {db.name!r}: not created by the test kit")
    with _admin_connection(admin) as conn:
        conn.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db.name))
        )


@contextmanager
def temporary_database(admin: str, *, template: str | None = None) -> Iterator[TestDatabase]:
    db = create_database(admin, template=template)
    try:
        yield db
    finally:
        drop_database(admin, db)
