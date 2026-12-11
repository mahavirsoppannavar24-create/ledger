"""Helpers for the PostgreSQL store tests: actors, a ``Seed`` that builds realistic workspace
state through the public repository API, and builders for engine results. Test-only code."""

from __future__ import annotations

import base64
import os
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ledger.canonical import content_id, digest
from ledger.config.settings import DatabaseSettings, Secret, TokenKey
from ledger.contracts.store import JobKind, ProposalFilter, RunScope
from ledger.domain import (
    Actor,
    Adjustment,
    AdjustmentKind,
    Allocation,
    BankTransaction,
    Counterparty,
    CounterpartyRole,
    EngineInput,
    ExceptionCase,
    ExceptionKind,
    Explanation,
    OpenItem,
    PatternKind,
    Proposal,
    Role,
    RunResult,
    RunStats,
)
from ledger.engine.pipeline import input_digest
from ledger.money import Money
from ledger.store import PostgresStore, build_store
from testkit import builders
from testkit.clock import FixedClock
from testkit.postgres import TestDatabase

ADMIN = Actor("user:admin", frozenset({Role.ADMIN, Role.PREPARER}))
PREPARER = Actor("user:pat", frozenset({Role.PREPARER}))
APPROVER_1 = Actor("user:alice", frozenset({Role.APPROVER}))
APPROVER_2 = Actor("user:bob", frozenset({Role.APPROVER}))
POSTER = Actor("user:paula", frozenset({Role.POSTER}))
WORKER = Actor.system("worker")


def make_key(key_id: str) -> TokenKey:
    return TokenKey(key_id, Secret(base64.b64encode(os.urandom(32)).decode()))


@dataclass
class StoreFactory:
    """Builds additional stores on the same database (different key rings, clocks)."""

    db: TestDatabase
    clock: FixedClock
    created: list[PostgresStore] = field(default_factory=list)

    def __call__(
        self, keys: Sequence[TokenKey] = (), *, clock: FixedClock | None = None
    ) -> PostgresStore:
        store = build_store(
            DatabaseSettings(
                url=Secret(self.db.dsn),
                pool_min_size=1,
                pool_max_size=8,
                statement_timeout_ms=20_000,
            ),
            clock=clock or self.clock,
            token_keys=tuple(keys),
        )
        self.created.append(store)
        return store


# ============================================================================================
# Seed data
# ============================================================================================


@dataclass
class World:
    """Ids of a seeded workspace: one USD account, two customers, items and transactions."""

    workspace_id: str
    ruleset_id: str
    account_id: str
    acme: Counterparty
    globex: Counterparty
    items: dict[str, OpenItem]
    txns: dict[str, BankTransaction]


class Seed:
    def __init__(self, store: PostgresStore, clock: FixedClock) -> None:
        self.store = store
        self.clock = clock
        self.job_ids: dict[str, str] = {}

    def ruleset_text(self) -> str:
        return builders.EXAMPLE_RULESET.read_text(encoding="utf-8")

    def world(self, workspace_id: str) -> World:
        acme = builders.counterparty("Acme Holdings LLC")
        globex = builders.counterparty("Globex Corporation")
        with self.store.unit_of_work(workspace_id, ADMIN) as uow:
            ruleset = uow.rulesets.register(self.ruleset_text())
            uow.rulesets.activate(ruleset.ruleset_id)
            account = uow.sources.ensure_bank_account(
                display_name="Operating account",
                currency="USD",
                source_system=builders.SourceSystem.FILE,
                external_id="acct-digest-0001",
            )
            uow.sources.upsert_counterparties([acme, globex])
            items = {
                "inv1": builders.item(acme, "1200.00", doc_number="INV-1001"),
                "inv2": builders.item(acme, "800.00", doc_number="INV-1002"),
                "inv3": builders.item(globex, "15000.00", doc_number="INV-2001"),
                "inv4": builders.item(globex, "300.00", doc_number="INV-2002"),
            }
            uow.sources.upsert_items(list(items.values()))
            acct = account.account_id
            txns = {
                "t1": builders.txn("1200.00", "ACH ACME HOLDINGS INV-1001", account_id=acct),
                "t2": builders.txn("800.00", "ACME HOLDINGS INV 1002", booked=1, account_id=acct),
                "t3": builders.txn("15000.00", "WIRE GLOBEX", booked=2, account_id=acct),
                "t4": builders.txn("295.00", "GLOBEX INV-2002", booked=3, account_id=acct),
                "t5": builders.txn(
                    "50.00",
                    "CARD PENDING",
                    booked=4,
                    account_id=acct,
                    status=builders.TxnStatus.PENDING,
                ),
            }
            uow.sources.upsert_transactions(list(txns.values()))
        return World(workspace_id, ruleset.ruleset_id, acct, acme, globex, items, txns)

    def scope(self, world: World) -> RunScope:
        return RunScope(account_ids=(world.account_id,), as_of=date(2026, 4, 30))

    def start_run(
        self,
        world: World,
        *,
        owner: str = "worker-1",
        snapshot: bool = True,
        max_attempts: int = 5,
    ) -> tuple[str, int, EngineInput]:
        """Create a run, enqueue and lease its job (60 s lease), mark it running, snapshot its
        input."""
        with self.store.unit_of_work(world.workspace_id, ADMIN) as uow:
            run = uow.runs.create(world.ruleset_id, self.scope(world), "full")
            uow.jobs.enqueue(
                JobKind.RUN_RECONCILIATION,
                {"run_id": run.run_id},
                dedupe_key=run.run_id,
                max_attempts=max_attempts,
            )
        with self.store.system_unit_of_work() as uow:
            lease = uow.jobs.lease(owner, [JobKind.RUN_RECONCILIATION], 60)
            assert lease is not None
            assert lease.job.payload["run_id"] == run.run_id
            self.job_ids[run.run_id] = lease.job.job_id
        with self.store.unit_of_work(world.workspace_id, WORKER) as uow:
            uow.runs.mark_running(run.run_id, lease.fence)
            engine_input = uow.runs.load_engine_input(self.scope(world))
            if snapshot:
                uow.runs.store_input_snapshot(run.run_id, engine_input)
        return run.run_id, lease.fence, engine_input

    def persist(
        self,
        world: World,
        proposals: Callable[[EngineInput], Sequence[Proposal]],
        exceptions: Sequence[ExceptionCase] = (),
    ) -> tuple[str, dict[str, str]]:
        """Run end to end with the given engine output; returns (run id, txn id -> proposal
        uuid). The job is completed, as a worker would after persisting."""
        run_id, fence, engine_input = self.start_run(world)
        result = run_result(world, engine_input, proposals(engine_input), exceptions)
        with self.store.unit_of_work(world.workspace_id, WORKER) as uow:
            uow.runs.persist_result(run_id, result, fence)
        with self.store.system_unit_of_work() as uow:
            uow.jobs.complete(self.job_ids[run_id], fence)
        with self.store.unit_of_work(world.workspace_id, ADMIN) as uow:
            records = uow.reviews.list_proposals(ProposalFilter(run_id=run_id, limit=500))
        return run_id, {r.proposal.txn_id: r.proposal_uuid for r in records}


def proposal(
    txn: BankTransaction,
    allocations: Sequence[tuple[OpenItem, str]],
    *,
    adjustments: Sequence[Adjustment] = (),
    score: int = 9000,
    margin: int = 4000,
    tag: str = "",
) -> Proposal:
    allocs = tuple(
        Allocation(
            item_id=i.item_id,
            item_version=i.version,
            amount=builders.money(amount, txn.amount.currency),
            settles_item=builders.money(amount, txn.amount.currency) == i.open_amount,
        )
        for i, amount in allocations
    )
    kind = PatternKind.ONE_TO_ONE if len(allocs) == 1 else PatternKind.ONE_TO_MANY
    return Proposal(
        proposal_id=content_id("prop", txn.txn_id, [a.item_id for a in allocs], tag),
        txn_id=txn.txn_id,
        txn_version=txn.version,
        txn_amount=txn.amount,
        kind=kind,
        allocations=allocs,
        adjustments=tuple(adjustments),
        score_millibits=score,
        margin_millibits=margin,
        explanation=Explanation(
            headline=f"{txn.amount.format()} matches {len(allocs)} item(s)", terms=()
        ),
    )


def fee(ruleset_id: str, amount: str, currency: str = "USD") -> Adjustment:
    return Adjustment(
        kind=AdjustmentKind.BANK_FEE,
        rule_id=f"{ruleset_id}/card_processor_fee",
        amount=builders.money(amount, currency),
        label="Processor fee",
    )


def exception_case(
    kind: ExceptionKind, txn_ids: Sequence[str] = (), item_ids: Sequence[str] = (), tag: str = ""
) -> ExceptionCase:
    return ExceptionCase(
        exception_id=content_id("exc", kind.value, sorted(txn_ids), sorted(item_ids), tag),
        kind=kind,
        txn_ids=tuple(txn_ids),
        item_ids=tuple(item_ids),
        explanation=Explanation(headline=kind.value, terms=()),
    )


def run_result(
    world: World,
    engine_input: EngineInput,
    proposals: Sequence[Proposal] = (),
    exceptions: Sequence[ExceptionCase] = (),
) -> RunResult:
    stats = RunStats(
        transactions_in=len(engine_input.transactions),
        items_in=len(engine_input.items),
        transactions_excluded={},
        pairs_possible=0,
        edges=0,
        components=0,
        largest_component_transactions=0,
        largest_component_items=0,
        patterns=0,
        solver_status={},
        proposals=len(proposals),
        exceptions={},
        timings_ms={"total": 12},
    )
    ordered_p = tuple(sorted(proposals, key=lambda p: p.proposal_id))
    ordered_e = tuple(sorted(exceptions, key=lambda e: e.exception_id))
    return RunResult(
        engine_version="0.1.0",
        algorithm_version="1",
        ruleset_id=world.ruleset_id,
        input_digest=input_digest(engine_input),
        output_digest=digest({"p": ordered_p, "e": ordered_e, "s": stats}),
        proposals=ordered_p,
        exceptions=ordered_e,
        stats=stats,
    )


def run_threads(n: int, target: Callable[[int], Any]) -> list[Any]:
    """Run ``target(i)`` in ``n`` threads released together; returns results or exceptions."""
    barrier = threading.Barrier(n)
    results: list[Any] = [None] * n

    def body(i: int) -> None:
        barrier.wait(timeout=30)
        try:
            results[i] = target(i)
        except Exception as exc:  # collected and asserted on by the caller
            results[i] = exc

    threads = [threading.Thread(target=body, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
        assert not t.is_alive(), "worker thread did not finish"
    return results


def money(amount: str, currency: str = "USD") -> Money:
    return builders.money(amount, currency)


__all__ = [
    "ADMIN",
    "APPROVER_1",
    "APPROVER_2",
    "POSTER",
    "PREPARER",
    "WORKER",
    "CounterpartyRole",
    "Seed",
    "StoreFactory",
    "World",
    "exception_case",
    "fee",
    "make_key",
    "money",
    "proposal",
    "run_result",
    "run_threads",
]
