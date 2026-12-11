"""Database-level invariants of migration 0001, checked against a real PostgreSQL server."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime

import psycopg
import pytest

from ledger.canonical import chain_hash, genesis_hash
from ledger.contracts.store import PROPOSAL_TRANSITIONS, EventType, NewEvent, event_body
from ledger.domain import Actor, AdjustmentKind, Direction, Role, adjustment_sign
from ledger.store.migrations import apply_migrations, list_migrations
from testkit.postgres import TestDatabase

pytestmark = pytest.mark.postgres

NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)


@pytest.fixture
def conn(pg_database: TestDatabase) -> Iterator[psycopg.Connection[tuple[object, ...]]]:
    with psycopg.connect(pg_database.dsn, autocommit=True) as connection:
        yield connection


def _workspace(conn: psycopg.Connection[tuple[object, ...]]) -> uuid.UUID:
    ws = uuid.uuid4()
    conn.execute(
        "INSERT INTO ledger.workspaces (workspace_id, name, created_at) VALUES (%s, %s, %s)",
        (ws, "Test workspace", NOW),
    )
    return ws


def _append(
    conn: psycopg.Connection[tuple[object, ...]],
    ws: uuid.UUID,
    seq: int,
    prev: bytes,
    *,
    corrupt: bool = False,
) -> bytes:
    event_id = uuid.uuid4()
    actor = Actor("user:alice", frozenset({Role.PREPARER}))
    body = event_body(
        workspace_id=str(ws),
        seq=seq,
        event_id=str(event_id),
        event=NewEvent(EventType.ALIAS_ADDED, {"text": "ACME"}, ("cp_1",)),
        actor=actor,
        occurred_at=NOW,
    )
    digest = chain_hash(prev, body)
    conn.execute(
        """INSERT INTO ledger.events (workspace_id, seq, event_id, event_type, actor_subject,
               occurred_at, subject_ids, body, payload, prev_hash, hash)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, '{}'::jsonb, %s, %s)""",
        (
            ws,
            seq,
            event_id,
            EventType.ALIAS_ADDED.value,
            actor.subject,
            NOW,
            ["cp_1"],
            body.decode(),
            prev,
            bytes(32) if corrupt else digest,
        ),
    )
    return digest


def test_migrations_are_idempotent(pg_database: TestDatabase) -> None:
    with psycopg.connect(pg_database.dsn, autocommit=True) as connection:
        assert apply_migrations(connection) == []
        names = [r[0] for r in connection.execute("SELECT name FROM ledger.schema_migrations")]
    assert names == [m.name for m in list_migrations()]


def test_audit_chain_links_and_is_append_only(conn: psycopg.Connection[tuple[object, ...]]) -> None:
    ws = _workspace(conn)
    head = conn.execute("SELECT seq, hash FROM ledger.chain_heads WHERE workspace_id = %s", (ws,))
    assert head.fetchone() == (0, genesis_hash(ws))

    h1 = _append(conn, ws, 1, genesis_hash(ws))
    h2 = _append(conn, ws, 2, h1)
    row = conn.execute(
        "SELECT payload, hash FROM ledger.events WHERE workspace_id = %s AND seq = 2", (ws,)
    ).fetchone()
    assert row == ({"text": "ACME"}, h2)

    with pytest.raises(psycopg.errors.RaiseException, match="hash does not match"):
        _append(conn, ws, 3, h2, corrupt=True)
    with pytest.raises(psycopg.errors.SerializationFailure):
        _append(conn, ws, 5, h2)  # gap in sequence
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("UPDATE ledger.events SET event_type = 'x' WHERE workspace_id = %s", (ws,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("DELETE FROM ledger.events WHERE workspace_id = %s", (ws,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("TRUNCATE ledger.events CASCADE")


def test_transition_table_matches_contract(conn: psycopg.Connection[tuple[object, ...]]) -> None:
    rows = set(conn.execute("SELECT from_state, to_state FROM ledger.proposal_transitions"))
    expected = {(a.value, b.value) for a, targets in PROPOSAL_TRANSITIONS.items() for b in targets}
    assert rows == expected


def test_adjustment_sign_matches_python(conn: psycopg.Connection[tuple[object, ...]]) -> None:
    for kind in AdjustmentKind:
        for direction in Direction:
            row = conn.execute(
                "SELECT ledger.adjustment_sign(%s, %s)", (kind.value, direction.value)
            ).fetchone()
            assert row is not None
            try:
                expected: int | None = adjustment_sign(kind, direction)
            except ValueError:
                expected = None
            assert row[0] == expected, (kind, direction)


def _source_rows(conn: psycopg.Connection[tuple[object, ...]], ws: uuid.UUID) -> None:
    conn.execute(
        """INSERT INTO ledger.bank_accounts (account_id, workspace_id, display_name, currency,
               source_system, external_id, created_at)
           VALUES ('acct_1', %s, 'Operating', 'USD', 'file', 'x1', %s)""",
        (ws, NOW),
    )
    for txn_id, amount in (("txn_1", 9_800), ("txn_2", 5_000)):
        conn.execute(
            """INSERT INTO ledger.bank_transactions (txn_id, workspace_id, account_id,
                   source_system, external_id, status, booked_date, amount_minor, currency,
                   current_version, record, first_seen_at, updated_at)
               VALUES (%s, %s, 'acct_1', 'file', %s, 'posted', %s, %s, 'USD', 'v1', '{}',
                       %s, %s)""",
            (txn_id, ws, txn_id, date(2026, 3, 1), amount, NOW, NOW),
        )
    conn.execute(
        """INSERT INTO ledger.counterparties (counterparty_id, workspace_id, display_name, role,
               record, updated_at) VALUES ('cp_1', %s, 'Acme', 'customer', '{}', %s)""",
        (ws, NOW),
    )
    conn.execute(
        """INSERT INTO ledger.open_items (item_id, workspace_id, source_system, source_scope,
               external_type, external_id, kind, direction, counterparty_id, currency,
               total_minor, source_open_minor, status, current_version, record, observed_at,
               updated_at)
           VALUES ('item_1', %s, 'file', 'items', 'invoice', 'INV-1', 'invoice', 'receivable',
                   'cp_1', 'USD', 10000, 10000, 'open', 'v1', '{}', %s, %s)""",
        (ws, NOW, NOW),
    )


def _proposal(
    conn: psycopg.Connection[tuple[object, ...]],
    ws: uuid.UUID,
    txn_id: str,
    txn_amount: int,
    lines: list[tuple[str, int, str | None]],
) -> uuid.UUID:
    pid = uuid.uuid4()
    with conn.transaction():
        conn.execute(
            """INSERT INTO ledger.proposals (proposal_uuid, workspace_id, run_id, content_key,
                   txn_id, txn_version, txn_amount_minor, currency, direction, state,
                   requires_two_approvals, manual, body, created_at, updated_at)
               VALUES (%s, %s, NULL, %s, %s, 'v1', %s, 'USD', 'receivable', 'open', false, true,
                       '{}', %s, %s)""",
            (pid, ws, f"manual_{pid.hex}", txn_id, txn_amount, NOW, NOW),
        )
        for n, (kind, amount, adjustment) in enumerate(lines, start=1):
            conn.execute(
                """INSERT INTO ledger.proposal_lines (proposal_uuid, line_no, line_kind, item_id,
                       item_version, adjustment_kind, rule_id, amount_minor, currency)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'USD')""",
                (
                    pid,
                    n,
                    kind,
                    "item_1" if kind == "allocation" else None,
                    "v1" if kind == "allocation" else None,
                    adjustment,
                    "default/fee" if adjustment else None,
                    amount,
                ),
            )
    return pid


def test_balance_identity_is_enforced(conn: psycopg.Connection[tuple[object, ...]]) -> None:
    ws = _workspace(conn)
    _source_rows(conn, ws)
    # 100.00 invoice paid as 98.00 with a 2.00 fee netted: 10000 = 9800 + (+1)(200).
    pid = _proposal(
        conn, ws, "txn_1", 9_800, [("allocation", 10_000, None), ("adjustment", 200, "bank_fee")]
    )
    with pytest.raises(psycopg.errors.CheckViolation, match="balance identity"):
        _proposal(conn, ws, "txn_1", 9_800, [("allocation", 10_000, None)])
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "UPDATE ledger.proposals SET state = 'posted' WHERE proposal_uuid = %s", (pid,)
        )
    conn.execute("UPDATE ledger.proposals SET state = 'approved' WHERE proposal_uuid = %s", (pid,))
    with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
        conn.execute(
            "UPDATE ledger.proposals SET txn_version = 'v2' WHERE proposal_uuid = %s", (pid,)
        )


def test_single_allocation_and_open_balance(conn: psycopg.Connection[tuple[object, ...]]) -> None:
    ws = _workspace(conn)
    _source_rows(conn, ws)
    p1 = _proposal(
        conn, ws, "txn_1", 9_800, [("allocation", 10_000, None), ("adjustment", 200, "bank_fee")]
    )
    p2 = _proposal(conn, ws, "txn_2", 5_000, [("allocation", 5_000, None)])
    conn.execute(
        "INSERT INTO ledger.approved_transactions VALUES ('txn_1', %s, %s, %s)", (ws, p1, NOW)
    )
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(
            "INSERT INTO ledger.approved_transactions VALUES ('txn_1', %s, %s, %s)", (ws, p2, NOW)
        )
    conn.execute(
        "INSERT INTO ledger.applied_allocations VALUES (%s, 'item_1', %s, 10000, 'USD', %s)",
        (p1, ws, NOW),
    )
    # The item is now fully allocated; a further allocation exceeds its open balance.
    with pytest.raises(psycopg.errors.CheckViolation, match="exceed the open balance"):
        conn.execute(
            "INSERT INTO ledger.applied_allocations VALUES (%s, 'item_1', %s, 5000, 'USD', %s)",
            (p2, ws, NOW),
        )
    effective = conn.execute(
        "SELECT effective_open_minor FROM ledger.item_effective_open WHERE item_id = 'item_1'"
    ).fetchone()
    assert effective == (0,)


def test_four_eyes_one_approval_per_actor(conn: psycopg.Connection[tuple[object, ...]]) -> None:
    ws = _workspace(conn)
    _source_rows(conn, ws)
    pid = _proposal(conn, ws, "txn_2", 5_000, [("allocation", 5_000, None)])
    insert = """INSERT INTO ledger.decisions (decision_id, workspace_id, proposal_uuid, kind,
                    stage, actor_subject, decided_at) VALUES (%s, %s, %s, 'approve', %s, %s, %s)"""
    conn.execute(insert, (uuid.uuid4(), ws, pid, 1, "user:alice", NOW))
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(insert, (uuid.uuid4(), ws, pid, 2, "user:alice", NOW))
    conn.execute(insert, (uuid.uuid4(), ws, pid, 2, "user:bob", NOW))
