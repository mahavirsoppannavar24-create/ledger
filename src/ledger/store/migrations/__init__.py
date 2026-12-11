"""Schema migrations: ordered SQL files ``NNNN_name.sql`` in this package.

Applied by ``apply_migrations`` under a session advisory lock (so concurrent service and worker
start-ups do not race), each file in its own transaction, recorded with a checksum. A file whose
checksum changed after it was applied is a defect: migrations are append-only, like the data.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from importlib import resources
from typing import Any, Final

import psycopg

from ledger.errors import DefectError

_NAME: Final = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
# Arbitrary fixed key for pg_advisory_lock; identifies "ledger schema migration" sessions.
_LOCK_KEY: Final = 7_406_150_001

BOOTSTRAP_SQL: Final = """
CREATE SCHEMA IF NOT EXISTS ledger;
CREATE TABLE IF NOT EXISTS ledger.schema_migrations (
  name text PRIMARY KEY,
  checksum text NOT NULL,
  applied_at timestamptz NOT NULL DEFAULT now()
);
"""


@dataclass(frozen=True, slots=True)
class Migration:
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


def list_migrations() -> list[Migration]:
    package = resources.files(__name__)
    migrations = [
        Migration(entry.name, entry.read_text(encoding="utf-8"))
        for entry in package.iterdir()
        if entry.is_file() and _NAME.match(entry.name)
    ]
    migrations.sort(key=lambda m: m.name)
    numbers = [m.name[:4] for m in migrations]
    if len(set(numbers)) != len(numbers):
        raise DefectError(f"duplicate migration numbers in {numbers}")
    return migrations


def apply_migrations(conn: psycopg.Connection[Any]) -> list[str]:
    """Apply pending migrations; returns the names applied. ``conn`` must be in autocommit
    mode so that each migration runs in its own explicit transaction."""
    if not conn.autocommit:
        raise DefectError("apply_migrations requires an autocommit connection")
    applied_now: list[str] = []
    conn.execute("SELECT pg_advisory_lock(%s)", (_LOCK_KEY,))
    try:
        conn.execute(BOOTSTRAP_SQL)
        rows = conn.execute("SELECT name, checksum FROM ledger.schema_migrations").fetchall()
        applied = {str(name): str(checksum) for name, checksum in rows}
        for migration in list_migrations():
            recorded = applied.get(migration.name)
            if recorded is not None:
                if recorded != migration.checksum:
                    raise DefectError(
                        f"migration {migration.name} changed after it was applied "
                        f"(recorded {recorded[:12]}, file {migration.checksum[:12]})"
                    )
                continue
            with conn.transaction():
                conn.execute(migration.sql.encode("utf-8"))
                conn.execute(
                    "INSERT INTO ledger.schema_migrations (name, checksum) VALUES (%s, %s)",
                    (migration.name, migration.checksum),
                )
            applied_now.append(migration.name)
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_KEY,))
    return applied_now
