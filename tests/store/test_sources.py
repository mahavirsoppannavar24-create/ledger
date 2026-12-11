"""Source data: accounts, versioned transactions and items, counterparties, aliases."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Any

import psycopg
import pytest

from ledger.canonical import digest
from ledger.contracts.store import EventType, UpsertSummary
from ledger.domain import AliasSource, SourceSystem, TxnStatus
from ledger.errors import ConflictError, InputError, NotFound
from ledger.store import PostgresStore
from store.kit import ADMIN, World
from testkit import builders

pytestmark = pytest.mark.postgres


def _revise[R](record: R, **changes: Any) -> R:
    updated = replace(record, **changes)  # type: ignore[type-var]
    return replace(updated, version=digest(replace(updated, version=""))[:16])  # type: ignore[type-var]


def test_bank_account_is_idempotent_and_audited(store: PostgresStore, workspace: str) -> None:
    with store.unit_of_work(workspace, ADMIN) as uow:
        a = uow.sources.ensure_bank_account(
            display_name="Ops",
            currency="USD",
            source_system=SourceSystem.FILE,
            external_id="digest-1",
        )
        b = uow.sources.ensure_bank_account(
            display_name="Ops (renamed)",
            currency="USD",
            source_system=SourceSystem.FILE,
            external_id="digest-1",
        )
        assert a == b
        with pytest.raises(ConflictError, match="currency"):
            uow.sources.ensure_bank_account(
                display_name="Ops",
                currency="EUR",
                source_system=SourceSystem.FILE,
                external_id="digest-1",
            )
    with store.unit_of_work(workspace, ADMIN) as uow:
        assert [x.account_id for x in uow.sources.list_bank_accounts()] == [a.account_id]
        registered = uow.events.list(event_type=EventType.BANK_ACCOUNT_REGISTERED.value)
        assert len(registered) == 1
        assert "digest-1" not in registered[0].body  # account identifiers stay out of the log


def test_transactions_are_versioned(
    store: PostgresStore, world: World, superuser: psycopg.Connection[tuple[Any, ...]]
) -> None:
    t1 = world.txns["t1"]
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        assert uow.sources.upsert_transactions([t1]) == UpsertSummary(unchanged=1)
        changed = _revise(t1, description="ACH ACME HOLDINGS INV-1001 REF 77")
        assert uow.sources.upsert_transactions([changed, world.txns["t2"]]) == UpsertSummary(
            updated=1, unchanged=1
        )
        assert uow.sources.get_transaction(t1.txn_id) == changed
    versions = superuser.execute(
        "SELECT version_no, version FROM ledger.bank_transaction_versions WHERE txn_id = %s "
        "ORDER BY version_no",
        (t1.txn_id,),
    ).fetchall()
    assert versions == [(1, t1.version), (2, changed.version)]


def test_pending_to_removed_and_back(store: PostgresStore, world: World) -> None:
    pending = world.txns["t5"]
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        summary = uow.sources.mark_transactions_removed([pending.txn_id, "txn_never_seen"])
        assert summary == UpsertSummary(removed=1)
        removed = uow.sources.get_transaction(pending.txn_id)
        assert removed is not None and removed.status is TxnStatus.REMOVED
        assert removed.version != pending.version
        assert uow.sources.mark_transactions_removed([pending.txn_id]) == UpsertSummary(unchanged=1)
        # The provider re-sends the original content: that is a change, not a no-op.
        assert uow.sources.upsert_transactions([pending]) == UpsertSummary(updated=1)
        restored = uow.sources.get_transaction(pending.txn_id)
        assert restored == pending


def test_transaction_validation(store: PostgresStore, world: World) -> None:
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        with pytest.raises(NotFound):
            uow.sources.upsert_transactions([builders.txn("1.00", "x", account_id="acct_none")])
        with pytest.raises(InputError, match="EUR"):
            uow.sources.upsert_transactions(
                [builders.txn("1.00", "x", currency="EUR", account_id=world.account_id)]
            )
        with pytest.raises(InputError, match="duplicate"):
            uow.sources.upsert_transactions([world.txns["t1"], world.txns["t1"]])


def test_ids_are_workspace_private(store: PostgresStore, world: World) -> None:
    other = store.create_workspace("Other books", ADMIN).workspace_id
    with store.unit_of_work(other, ADMIN) as uow:
        assert uow.sources.get_transaction(world.txns["t1"].txn_id) is None
        assert uow.sources.get_item(world.items["inv1"].item_id) is None
        assert uow.sources.list_transactions() == []
        with pytest.raises(ConflictError, match="another workspace"):
            uow.sources.upsert_counterparties([world.acme])


def test_items_versions_and_effective_open(store: PostgresStore, world: World) -> None:
    inv1 = world.items["inv1"]
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        assert uow.sources.get_item(inv1.item_id) == inv1
        partly_paid = _revise(inv1, open_amount=builders.money("200.00"))
        assert uow.sources.upsert_items([partly_paid]) == UpsertSummary(updated=1)
        got = uow.sources.get_item(inv1.item_id)
        assert got is not None and got.open_amount == builders.money("200.00")
        with pytest.raises(InputError, match="exceeds total"):
            uow.sources.upsert_items([_revise(inv1, open_amount=builders.money("5000.00"))])


def test_item_validation_and_lookup(store: PostgresStore, world: World) -> None:
    stranger = builders.counterparty("Unknown Party")
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        with pytest.raises(NotFound, match="counterparty"):
            uow.sources.upsert_items([builders.item(stranger, "10.00")])
        inv2 = world.items["inv2"]
        found = uow.sources.find_item_by_source(SourceSystem.FILE, "items", "INV-1002")
        assert found == inv2
        assert uow.sources.find_item_by_source(SourceSystem.FILE, "items", "nope") is None
        # QuickBooks numbers entity types separately: Invoice 77 and Bill 77 can coexist.
        invoice = builders.item(world.acme, "10.00", external_id="77")
        bill = builders.item(
            world.acme, "10.00", external_id="77", kind=builders.ItemKind.CREDIT_MEMO
        )
        uow.sources.upsert_items([invoice, bill])
        with pytest.raises(ConflictError, match="external_type"):
            uow.sources.find_item_by_source(SourceSystem.FILE, "items", "77")
        assert (
            uow.sources.find_item_by_source(
                SourceSystem.FILE, "items", "77", external_type="credit_memo"
            )
            == bill
        )


def test_counterparties_and_aliases(store: PostgresStore, world: World) -> None:
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        assert uow.sources.upsert_counterparties([world.acme]) == UpsertSummary(unchanged=1)
        renamed = replace(world.acme, display_name="Acme Holdings")
        assert uow.sources.upsert_counterparties([renamed]) == UpsertSummary(updated=1)
        aliases = [
            builders.alias(world.acme, "ACME HLDGS"),
            builders.alias(world.acme, "ACME HLDGS"),
            builders.alias(world.acme, "ACME HLDGS", AliasSource.LEARNED),
        ]
        assert uow.sources.add_aliases(aliases) == 2
        assert uow.sources.add_aliases(aliases) == 0
        with pytest.raises(NotFound):
            uow.sources.add_aliases([builders.alias(builders.counterparty("Nobody"), "N")])
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        added = uow.events.list(event_type=EventType.ALIAS_ADDED.value)
        assert len(added) == 1  # the no-op second call wrote nothing


def test_list_transactions_filters(store: PostgresStore, world: World) -> None:
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        everything = uow.sources.list_transactions()
        assert len(everything) == 5
        assert [t.booked_date for t in everything] == sorted(t.booked_date for t in everything)
        window = uow.sources.list_transactions(
            booked_from=date(2026, 3, 3), booked_to=date(2026, 3, 4)
        )
        assert {t.txn_id for t in window} == {world.txns["t2"].txn_id, world.txns["t3"].txn_id}
        assert uow.sources.list_transactions(account_id="acct_other") == []
        assert len(uow.sources.list_transactions(limit=2, offset=4)) == 1


def test_every_mutation_is_audited(store: PostgresStore, world: World) -> None:
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        types = [e.event_type for e in uow.events.list(limit=1000)]
        assert uow.events.verify().ok
    assert types == [
        EventType.WORKSPACE_CREATED,
        EventType.RULESET_REGISTERED,
        EventType.RULESET_ACTIVATED,
        EventType.BANK_ACCOUNT_REGISTERED,
        EventType.COUNTERPARTY_UPSERTED,
        EventType.ITEMS_IMPORTED,
        EventType.STATEMENT_IMPORTED,
    ]


def test_get_counterparty_finds_parties_without_open_items(
    store: PostgresStore, world: World
) -> None:
    idle = builders.counterparty("Idle Partner")
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        uow.sources.upsert_counterparties([idle])
        assert uow.sources.get_counterparty(idle.counterparty_id) == idle
        assert uow.sources.get_counterparty(world.acme.counterparty_id) == world.acme
        assert uow.sources.get_counterparty("cp_" + "0" * 24) is None


def test_close_items_zeroes_balance_with_a_new_reproducible_version(
    store: PostgresStore, world: World
) -> None:
    inv1 = world.items["inv1"]
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        assert uow.sources.close_items([inv1.item_id]) == UpsertSummary(updated=1)
        closed = uow.sources.get_item(inv1.item_id)
        assert closed is not None
        assert closed.open_amount.is_zero
        assert closed.version != inv1.version
        # Closing again changes nothing, nor does an id the workspace does not hold.
        assert uow.sources.close_items([inv1.item_id]) == UpsertSummary(unchanged=1)
        assert uow.sources.close_items(["item_" + "0" * 24]) == UpsertSummary(unchanged=1)
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        again = uow.sources.get_item(inv1.item_id)
        assert again is not None and again.version == closed.version
