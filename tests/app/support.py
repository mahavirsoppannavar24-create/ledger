"""A small world for use-case tests: a fake store, a container, actors, seeded records."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from app.fakes import FakeStore
from ledger.app.container import AppContainer
from ledger.canonical import content_id
from ledger.config.settings import HttpSettings, Settings, Unavailable
from ledger.contracts.engine import NormalizedTxn
from ledger.contracts.store import (
    ProposalRecord,
    ProposalState,
    RunScope,
    RunStatus,
    requires_two_approvals,
)
from ledger.domain import (
    Actor,
    Adjustment,
    Allocation,
    BankTransaction,
    Counterparty,
    Explanation,
    OpenItem,
    PatternKind,
    Proposal,
    Role,
    SourceSystem,
)
from testkit.builders import BASE_DATE, EXAMPLE_RULESET, counterparty, item, txn
from testkit.clock import FixedClock

RULESET_TEXT = EXAMPLE_RULESET.read_text(encoding="utf-8")

PREPARER = Actor("user:preparer", frozenset({Role.PREPARER}))
APPROVER_A = Actor("user:approver-a", frozenset({Role.APPROVER}))
APPROVER_B = Actor("user:approver-b", frozenset({Role.APPROVER}))
POSTER = Actor("user:poster", frozenset({Role.POSTER}))
ADMIN = Actor("user:admin", frozenset({Role.ADMIN}))
VIEWER = Actor("user:viewer", frozenset({Role.VIEWER}))
# Holds both roles, to show that segregation of duties is by person, not by role.
PREPARER_APPROVER = Actor("user:both", frozenset({Role.PREPARER, Role.APPROVER}))

UNAVAILABLE = Unavailable("not configured in this test")


def settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "http": HttpSettings(max_upload_bytes=4096),
        "database": UNAVAILABLE,
        "oidc": UNAVAILABLE,
        "token_keys": (),
        "plaid": UNAVAILABLE,
        "qbo": UNAVAILABLE,
        "azure_di": UNAVAILABLE,
        "anthropic": UNAVAILABLE,
    }
    base.update(overrides)
    return Settings(**base)


def container(
    store: FakeStore | Unavailable,
    clock: FixedClock,
    *,
    engine_overrides: Mapping[str, Any] | None = None,
    **parts: Any,
) -> AppContainer:
    values: dict[str, Any] = {
        "settings": settings(),
        "clock": clock,
        "store": store,
        "statement_parser": UNAVAILABLE,
        "profiles": UNAVAILABLE,
        "plaid": UNAVAILABLE,
        "qbo": UNAVAILABLE,
        "invoice_extractor": UNAVAILABLE,
        "remittance_interpreter": UNAVAILABLE,
        "default_ruleset_source": RULESET_TEXT,
        "engine_overrides": engine_overrides,
    }
    values.update(parts)
    return AppContainer(**values)


class FakePayerNormalizer:
    """Engine normalizer stand-in whose payer name is the transaction's structured name."""

    def normalize_transactions(self, txns: Sequence[BankTransaction], remittances: Any) -> Any:
        return tuple(
            NormalizedTxn(
                txn=t,
                cleaned_text=t.description.upper(),
                payer_name=(t.counterparty_name or "").upper() or None,
                payer_tokens=(),
                refs=(),
                memo_tokens=frozenset(),
            )
            for t in txns
        )

    def normalize_items(self, items: Any, counterparties: Any, documents: Any) -> Any:
        return ()

    def normalize_name(self, text: str) -> str:
        return text.upper()


def payer_normalizer_overrides() -> dict[str, Any]:
    normalizer = FakePayerNormalizer()
    return {"normalizer": lambda ruleset, options: normalizer}


@dataclass
class World:
    store: FakeStore
    clock: FixedClock
    c: AppContainer
    workspace_id: str
    ruleset_id: str
    party: Counterparty = field(default_factory=lambda: counterparty("Acme Corp"))

    def seed_sources(
        self,
        *,
        amount: str = "1000.00",
        payer: str | None = "ACME CORPORATION",
        source_system: SourceSystem = SourceSystem.FILE,
        scope: str = "items",
    ) -> tuple[BankTransaction, OpenItem]:
        ws = self.store.ws(self.workspace_id)
        account = "acct_test"
        from ledger.contracts.store import BankAccountRecord

        ws.accounts[account] = BankAccountRecord(
            account_id=account,
            workspace_id=self.workspace_id,
            display_name="Operating",
            currency="USD",
            source_system=SourceSystem.FILE,
            external_id="op",
        )
        t = txn(amount, "ACH DEPOSIT ACME", counterparty_name=payer, account_id=account)
        i = item(self.party, amount, doc_number="INV-1001")
        if source_system is not SourceSystem.FILE:
            i = replace(i, source=replace(i.source, system=source_system, scope=scope))
        ws.txns[t.txn_id] = t
        ws.counterparties[self.party.counterparty_id] = self.party
        ws.items[i.item_id] = i
        return t, i

    def add_run(self, requested_by: str = PREPARER.subject) -> str:
        from ledger.contracts.store import RunRecord

        run_id = str(uuid.uuid4())
        self.store.ws(self.workspace_id).runs[run_id] = RunRecord(
            run_id=run_id,
            workspace_id=self.workspace_id,
            status=RunStatus.SUCCEEDED,
            ruleset_id=self.ruleset_id,
            scope=RunScope(account_ids=(), as_of=BASE_DATE),
            mode="full",
            requested_by=requested_by,
            created_at=self.clock.now(),
        )
        return run_id

    def add_proposal(
        self,
        t: BankTransaction,
        items: Sequence[OpenItem],
        *,
        run_id: str | None = None,
        manual_by: str | None = None,
        adjustments: tuple[Adjustment, ...] = (),
        state: ProposalState = ProposalState.OPEN,
    ) -> ProposalRecord:
        allocations = tuple(
            Allocation(i.item_id, i.version, i.open_amount, settles_item=True) for i in items
        )
        flags: tuple[str, ...] = ()
        if manual_by is not None:
            flags = ("manual", f"prepared_by:{manual_by}", f"ruleset:{self.ruleset_id}")
        proposal = Proposal(
            proposal_id=content_id("prop", t.txn_id, *(i.item_id for i in items)),
            txn_id=t.txn_id,
            txn_version=t.version,
            txn_amount=t.amount,
            kind=PatternKind.ONE_TO_ONE if len(items) == 1 else PatternKind.ONE_TO_MANY,
            allocations=allocations,
            adjustments=adjustments,
            score_millibits=12000,
            margin_millibits=8000,
            explanation=Explanation(headline="test", terms=()),
            flags=flags,
        )
        from ledger.config.ruleset import parse_ruleset

        approval = parse_ruleset(RULESET_TEXT).approval
        record = ProposalRecord(
            proposal_uuid=str(uuid.uuid4()),
            run_id="" if manual_by else (run_id or self.add_run()),
            proposal=proposal,
            state=state,
            requires_two_approvals=requires_two_approvals(proposal, approval),
            created_at=self.clock.now(),
            manual=manual_by is not None,
        )
        self.store.ws(self.workspace_id).proposals[record.proposal_uuid] = record
        return record


def make_world(
    clock: FixedClock | None = None,
    *,
    engine_overrides: Mapping[str, Any] | None = None,
    **parts: Any,
) -> World:
    clk = clock or FixedClock()
    store = FakeStore(clk)
    c = container(store, clk, engine_overrides=engine_overrides, **parts)
    from ledger.app import workspaces

    ws = workspaces.create_workspace(c, ADMIN, name="Test Co")
    ruleset_id = store.ws(ws.workspace_id).active_ruleset
    assert ruleset_id is not None
    return World(store, clk, c, ws.workspace_id, ruleset_id)
