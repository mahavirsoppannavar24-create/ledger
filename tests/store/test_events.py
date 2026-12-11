"""Audit chain: appends, listing, independent verification, tamper detection, concurrency."""

from __future__ import annotations

import itertools
import json
import uuid
from typing import Any

import psycopg
import pytest

from ledger.canonical import chain_hash, genesis_hash
from ledger.contracts.store import EventType, NewEvent
from ledger.errors import DefectError, NotFound
from ledger.store import PostgresStore
from store.kit import ADMIN, run_threads

pytestmark = pytest.mark.postgres


def _append_many(store: PostgresStore, workspace: str, n: int, tag: str = "") -> None:
    for i in range(n):
        with store.unit_of_work(workspace, ADMIN) as uow:
            uow.events.append(
                NewEvent(EventType.WEBHOOK_RECEIVED, {"i": i, "tag": tag}, (f"subject-{i % 3}",))
            )


def test_create_workspace_starts_the_chain(store: PostgresStore, workspace: str) -> None:
    with store.unit_of_work(workspace, ADMIN) as uow:
        events = uow.events.list()
        assert [e.event_type for e in events] == [EventType.WORKSPACE_CREATED.value]
        first = events[0]
        assert first.seq == 1
        assert first.prev_hash == genesis_hash(uuid.UUID(workspace)).hex()
        assert first.actor_subject == ADMIN.subject
        assert first.actor_roles == ("admin", "preparer")
        assert json.loads(first.body)["payload"] == {"name": "Northwind Property Management"}
    assert [w.workspace_id for w in store.list_workspaces()] == [workspace]


def test_unknown_workspace_is_not_found(store: PostgresStore) -> None:
    with pytest.raises(NotFound), store.unit_of_work("not-a-uuid", ADMIN):
        pass
    with pytest.raises(NotFound), store.unit_of_work("00000000-0000-4000-8000-000000000000", ADMIN):
        pass


def test_many_appends_link_and_verify(store: PostgresStore, workspace: str) -> None:
    _append_many(store, workspace, 40)
    with store.unit_of_work(workspace, ADMIN) as uow:
        result = uow.events.verify()
        assert result.ok, result
        assert result.events_checked == 41
        assert result.head_seq == 41
        events = uow.events.list(limit=1000)
        for prev, cur in itertools.pairwise(events):
            assert cur.prev_hash == prev.hash
            assert bytes.fromhex(cur.hash) == chain_hash(
                bytes.fromhex(prev.hash), cur.body.encode()
            )
        assert result.head_hash == events[-1].hash


def test_list_filters(store: PostgresStore, workspace: str) -> None:
    _append_many(store, workspace, 9)
    with store.unit_of_work(workspace, ADMIN) as uow:
        assert len(uow.events.list(event_type=EventType.WEBHOOK_RECEIVED.value)) == 9
        assert [e.seq for e in uow.events.list(subject_id="subject-1")] == [3, 6, 9]
        page = uow.events.list(after_seq=5, limit=2)
        assert [e.seq for e in page] == [6, 7]


def test_rollback_leaves_no_event_and_no_gap(store: PostgresStore, workspace: str) -> None:
    with pytest.raises(RuntimeError), store.unit_of_work(workspace, ADMIN) as uow:
        uow.events.append(NewEvent(EventType.WEBHOOK_RECEIVED, {"x": 1}))
        raise RuntimeError("abort")
    _append_many(store, workspace, 1)
    with store.unit_of_work(workspace, ADMIN) as uow:
        assert [e.seq for e in uow.events.list()] == [1, 2]
        assert uow.events.verify().ok


def test_system_unit_of_work_cannot_append(store: PostgresStore) -> None:
    with pytest.raises(DefectError), store.system_unit_of_work() as uow:
        uow.events.append(NewEvent(EventType.WEBHOOK_RECEIVED, {}))


def test_concurrent_appends_are_gap_free(store: PostgresStore, workspace: str) -> None:
    threads, per_thread = 6, 15

    def worker(i: int) -> None:
        _append_many(store, workspace, per_thread, tag=f"t{i}")

    results = run_threads(threads, worker)
    assert all(r is None for r in results), results
    with store.unit_of_work(workspace, ADMIN) as uow:
        events = uow.events.list(limit=1000)
        assert [e.seq for e in events] == list(range(1, threads * per_thread + 2))
        tags = [json.loads(e.body)["payload"].get("tag") for e in events[1:]]
        assert sorted(set(tags)) == [f"t{i}" for i in range(threads)]
        assert uow.events.verify().ok


def _tamper(conn: psycopg.Connection[tuple[Any, ...]], statement: str, *params: Any) -> None:
    """Bypass the append-only trigger, which only this disposable test database allows."""
    conn.execute("ALTER TABLE ledger.events DISABLE TRIGGER events_immutable")
    try:
        conn.execute(statement, params)  # type: ignore[arg-type]
    finally:
        conn.execute("ALTER TABLE ledger.events ENABLE TRIGGER events_immutable")


def test_verify_detects_an_edited_body(
    store: PostgresStore, workspace: str, superuser: psycopg.Connection[tuple[Any, ...]]
) -> None:
    _append_many(store, workspace, 6)
    _tamper(
        superuser,
        """UPDATE ledger.events SET body = replace(body, '"i":2', '"i":7')
            WHERE workspace_id = %s AND seq = 4""",
        workspace,
    )
    with store.unit_of_work(workspace, ADMIN) as uow:
        result = uow.events.verify()
    assert not result.ok
    assert result.first_bad_seq == 4
    assert result.problem is not None and "hash" in result.problem
    assert result.events_checked == 3


def test_verify_detects_a_rehashed_forgery(
    store: PostgresStore, workspace: str, superuser: psycopg.Connection[tuple[Any, ...]]
) -> None:
    """An attacker who also recomputes the edited event's hash breaks the next link."""
    _append_many(store, workspace, 6)
    row = superuser.execute(
        "SELECT body, prev_hash FROM ledger.events WHERE workspace_id = %s AND seq = 4",
        (workspace,),
    ).fetchone()
    assert row is not None
    forged = str(row[0]).replace('"i":2', '"i":7')
    _tamper(
        superuser,
        "UPDATE ledger.events SET body = %s, hash = %s WHERE workspace_id = %s AND seq = 4",
        forged,
        chain_hash(bytes(row[1]), forged.encode()),
        workspace,
    )
    with store.unit_of_work(workspace, ADMIN) as uow:
        result = uow.events.verify()
    assert not result.ok
    assert result.first_bad_seq == 5
    assert result.problem == "prev_hash does not link to the previous event"


def test_verify_detects_truncation_and_column_mismatch(
    store: PostgresStore, workspace: str, superuser: psycopg.Connection[tuple[Any, ...]]
) -> None:
    _append_many(store, workspace, 4)
    _tamper(superuser, "DELETE FROM ledger.events WHERE workspace_id = %s AND seq = 5", workspace)
    with store.unit_of_work(workspace, ADMIN) as uow:
        result = uow.events.verify()
    assert not result.ok and result.first_bad_seq == 5
    assert result.problem is not None and "chain head" in result.problem

    _tamper(
        superuser,
        "UPDATE ledger.events SET actor_subject = 'user:mallory' WHERE workspace_id = %s "
        "AND seq = 2",
        workspace,
    )
    with store.unit_of_work(workspace, ADMIN) as uow:
        result = uow.events.verify()
    assert result.first_bad_seq == 2
    assert result.problem == "row columns disagree with the hashed body"


def test_database_rejects_out_of_band_mutation(
    store: PostgresStore, workspace: str, superuser: psycopg.Connection[tuple[Any, ...]]
) -> None:
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        superuser.execute("DELETE FROM ledger.events WHERE workspace_id = %s", (workspace,))


def test_verify_detects_a_manipulated_head(
    store: PostgresStore, workspace: str, superuser: psycopg.Connection[tuple[Any, ...]]
) -> None:
    """Advancing the head out of band lets the trigger accept a non-contiguous next event; the
    independent verifier still reports the gap."""
    _append_many(store, workspace, 2)
    superuser.execute(
        "UPDATE ledger.chain_heads SET seq = seq + 5 WHERE workspace_id = %s", (workspace,)
    )
    _append_many(store, workspace, 1)
    with store.unit_of_work(workspace, ADMIN) as uow:
        result = uow.events.verify()
    assert not result.ok
    assert result.first_bad_seq == 4
    assert result.problem == "sequence gap: expected 4"
