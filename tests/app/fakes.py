"""In-memory fakes for application-layer tests. Test-only; never used by shipped code.

``FakeStore`` implements the store contract (``ledger.contracts.store``) closely enough for the
use cases: a unit of work is a snapshot of the whole state, restored when the block raises
(rollback); repositories append their own audit events; job leases carry fences and every
fenced write checks them. One re-entrant lock serialises units of work, which is what the
row locks of the real store guarantee for the code paths under test.

Where the PostgreSQL store refuses something (a second, different input snapshot for a run;
an empty credential value; reactivating a disconnected connection; leasing a job whose
attempts are used up; restarting a finished run), the fake refuses it with the same error
type. ``tests/app/test_store_parity.py`` runs those rules against both implementations.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from ledger.canonical import content_id, to_canonical
from ledger.config.ruleset import parse_ruleset
from ledger.contracts.providers import (
    BankFeedSync,
    PlaidItemCredentials,
    PlaidItemStatus,
    PlaidLinkToken,
    PlaidWebhook,
    PostingRequest,
    PostingResult,
    QboSnapshot,
    QboTokens,
    QboWebhookEvent,
)
from ledger.contracts.store import (
    AccountMapping,
    BankAccountRecord,
    ChainVerification,
    ConnectionRecord,
    ConnectionStatus,
    CredentialKind,
    CredentialValue,
    DecisionKind,
    DecisionRecord,
    DocumentRecord,
    EventRecord,
    EventType,
    ExceptionRecord,
    ExceptionResolution,
    ExceptionState,
    ExportItemRecord,
    ExportItemStatus,
    ExportKind,
    ExportRecord,
    ExtractionRecord,
    JobKind,
    JobRecord,
    JobStatus,
    Lease,
    LockedProposal,
    NewEvent,
    OAuthState,
    ProposalFilter,
    ProposalRecord,
    ProposalState,
    Provider,
    RulesetRecord,
    RunRecord,
    RunScope,
    RunStatus,
    SourceRejection,
    SourceRejectionRecord,
    UpsertSummary,
    WorkspaceRecord,
    check_transition,
    event_body,
    export_idempotency_key,
    requires_two_approvals,
)
from ledger.domain import (
    Actor,
    Alias,
    BankTransaction,
    Counterparty,
    EngineInput,
    OpenItem,
    PeriodLock,
    Proposal,
    RunResult,
    SourceSystem,
    TxnStatus,
)
from ledger.engine.pipeline import input_digest
from ledger.errors import (
    ConflictError,
    FencingError,
    InputError,
    NotFound,
    ProviderError,
    WebhookVerificationError,
)
from ledger.money import Money

# ============================================================================================
# State
# ============================================================================================


@dataclass
class FakeWorkspaceState:
    workspace: WorkspaceRecord
    events: list[EventRecord] = field(default_factory=list)
    accounts: dict[str, BankAccountRecord] = field(default_factory=dict)
    txns: dict[str, BankTransaction] = field(default_factory=dict)
    items: dict[str, OpenItem] = field(default_factory=dict)  # source open amounts
    counterparties: dict[str, Counterparty] = field(default_factory=dict)
    aliases: list[Alias] = field(default_factory=list)
    documents: dict[str, tuple[DocumentRecord, bytes]] = field(default_factory=dict)
    links: set[tuple[str, str, str]] = field(default_factory=set)  # (document, kind, target)
    extractions: list[tuple[ExtractionRecord, str | None]] = field(default_factory=list)
    connections: dict[str, ConnectionRecord] = field(default_factory=dict)
    credentials: dict[tuple[str, CredentialKind], CredentialValue] = field(default_factory=dict)
    cursors: dict[tuple[str, str], str] = field(default_factory=dict)
    mappings: dict[str, AccountMapping] = field(default_factory=dict)
    rejections: dict[tuple[str, str], SourceRejectionRecord] = field(default_factory=dict)
    rulesets: dict[str, RulesetRecord] = field(default_factory=dict)
    active_ruleset: str | None = None
    runs: dict[str, RunRecord] = field(default_factory=dict)
    snapshots: dict[str, EngineInput] = field(default_factory=dict)
    proposals: dict[str, ProposalRecord] = field(default_factory=dict)
    approved_txns: set[str] = field(default_factory=set)
    allocated: dict[str, int] = field(default_factory=dict)  # item -> approved, unposted minor
    exceptions: dict[str, ExceptionRecord] = field(default_factory=dict)
    period_locks: list[PeriodLock] = field(default_factory=list)
    exports: dict[str, ExportRecord] = field(default_factory=dict)


@dataclass
class FakeState:
    workspaces: dict[str, FakeWorkspaceState] = field(default_factory=dict)
    jobs: dict[str, JobRecord] = field(default_factory=dict)
    job_order: list[str] = field(default_factory=list)
    oauth_states: dict[str, OAuthState] = field(default_factory=dict)


# ============================================================================================
# Repositories
# ============================================================================================


class _Ctx:
    def __init__(self, store: FakeStore, ws: FakeWorkspaceState | None, actor: Actor) -> None:
        self.store = store
        self.ws_state = ws
        self.actor = actor

    @property
    def ws(self) -> FakeWorkspaceState:
        if self.ws_state is None:
            raise ConflictError("this operation needs a workspace unit of work")
        return self.ws_state

    @property
    def state(self) -> FakeState:
        return self.store.state

    def now(self) -> datetime:
        return self.store.clock.now()

    def emit(
        self, event_type: EventType, payload: Mapping[str, Any], subjects: Sequence[str]
    ) -> None:
        FakeEventRepository(self).append(NewEvent(event_type, dict(payload), tuple(subjects)))

    def effective(self, item: OpenItem) -> OpenItem:
        open_minor = item.open_amount.minor - self.ws.allocated.get(item.item_id, 0)
        return replace(item, open_amount=Money(open_minor, item.open_amount.currency))


class FakeEventRepository:
    def __init__(self, ctx: _Ctx) -> None:
        self._ctx = ctx

    def append(self, event: NewEvent) -> EventRecord:
        ws = self._ctx.ws
        prev = ws.events[-1].hash if ws.events else "0" * 64
        seq = len(ws.events) + 1
        event_id = str(uuid.uuid4())
        occurred_at = self._ctx.now()
        # Same body bytes as the PostgreSQL store, so consumers of EventRecord.body behave alike.
        body = event_body(
            workspace_id=ws.workspace.workspace_id,
            seq=seq,
            event_id=event_id,
            event=event,
            actor=self._ctx.actor,
            occurred_at=occurred_at,
        ).decode()
        record = EventRecord(
            workspace_id=ws.workspace.workspace_id,
            seq=seq,
            event_id=event_id,
            event_type=event.event_type.value,
            actor_subject=self._ctx.actor.subject,
            actor_roles=tuple(sorted(r.value for r in self._ctx.actor.roles)),
            occurred_at=occurred_at,
            body=body,
            prev_hash=prev,
            hash=hashlib.sha256((prev + body).encode()).hexdigest(),
        )
        ws.events.append(record)
        self._ctx.store.subjects[(record.workspace_id, seq)] = event.subject_ids
        return record

    def list(
        self,
        *,
        after_seq: int = 0,
        limit: int = 100,
        event_type: str | None = None,
        subject_id: str | None = None,
    ) -> Sequence[EventRecord]:
        ws = self._ctx.ws
        out = [
            e
            for e in ws.events
            if e.seq > after_seq
            and (event_type is None or e.event_type == event_type)
            and (
                subject_id is None
                or subject_id in self._ctx.store.subjects.get((e.workspace_id, e.seq), ())
            )
        ]
        return out[:limit]

    def verify(self) -> ChainVerification:
        ws = self._ctx.ws
        prev = "0" * 64
        for e in ws.events:
            if (
                e.prev_hash != prev
                or e.hash != hashlib.sha256((prev + e.body).encode()).hexdigest()
            ):
                return ChainVerification(
                    ws.workspace.workspace_id, e.seq, e.seq, e.hash, False, e.seq, "hash mismatch"
                )
            prev = e.hash
        head = ws.events[-1] if ws.events else None
        return ChainVerification(
            ws.workspace.workspace_id,
            len(ws.events),
            head.seq if head else 0,
            head.hash if head else prev,
            True,
        )


class FakeSourceRepository:
    def __init__(self, ctx: _Ctx) -> None:
        self._ctx = ctx

    def ensure_bank_account(
        self,
        *,
        display_name: str,
        currency: str,
        source_system: SourceSystem,
        external_id: str | None,
        connection_id: str | None = None,
    ) -> BankAccountRecord:
        ws = self._ctx.ws
        for account in ws.accounts.values():
            if account.source_system is source_system and account.external_id == external_id:
                return account
        record = BankAccountRecord(
            account_id=content_id(
                "acct", ws.workspace.workspace_id, source_system.value, external_id or display_name
            ),
            workspace_id=ws.workspace.workspace_id,
            display_name=display_name,
            currency=currency,
            source_system=source_system,
            external_id=external_id,
            connection_id=connection_id,
        )
        ws.accounts[record.account_id] = record
        return record

    def list_bank_accounts(self) -> Sequence[BankAccountRecord]:
        return sorted(self._ctx.ws.accounts.values(), key=lambda a: a.account_id)

    def upsert_transactions(self, txns: Sequence[BankTransaction]) -> UpsertSummary:
        ws = self._ctx.ws
        created = updated = unchanged = 0
        for t in txns:
            if t.account_id not in ws.accounts:
                raise NotFound(f"bank account {t.account_id} not found")
            old = ws.txns.get(t.txn_id)
            if old is None:
                created += 1
            elif old == t:
                unchanged += 1
                continue
            else:
                updated += 1
            ws.txns[t.txn_id] = t
        if created or updated:
            self._ctx.emit(
                EventType.SOURCE_SYNCED,
                {"change": "transactions_upserted", "created": created, "updated": updated},
                [t.txn_id for t in txns],
            )
        return UpsertSummary(created, updated, unchanged)

    def mark_transactions_removed(self, txn_ids: Sequence[str]) -> UpsertSummary:
        ws = self._ctx.ws
        removed = 0
        for txn_id in txn_ids:
            t = ws.txns.get(txn_id)
            if t is not None and t.status is not TxnStatus.REMOVED:
                ws.txns[txn_id] = replace(t, status=TxnStatus.REMOVED, version=t.version + "-r")
                removed += 1
        return UpsertSummary(removed=removed)

    def upsert_items(self, items: Sequence[OpenItem]) -> UpsertSummary:
        ws = self._ctx.ws
        created = updated = unchanged = 0
        for i in items:
            if i.counterparty_id not in ws.counterparties:
                raise NotFound(f"counterparty {i.counterparty_id} not found")
            old = ws.items.get(i.item_id)
            if old is None:
                created += 1
            elif old == i:
                unchanged += 1
                continue
            else:
                updated += 1
            ws.items[i.item_id] = i
        return UpsertSummary(created, updated, unchanged)

    def upsert_counterparties(self, counterparties: Sequence[Counterparty]) -> UpsertSummary:
        ws = self._ctx.ws
        created = updated = unchanged = 0
        for c in counterparties:
            old = ws.counterparties.get(c.counterparty_id)
            if old is None:
                created += 1
            elif old == c:
                unchanged += 1
                continue
            else:
                updated += 1
            ws.counterparties[c.counterparty_id] = c
        return UpsertSummary(created, updated, unchanged)

    def add_aliases(self, aliases: Sequence[Alias]) -> int:
        ws = self._ctx.ws
        added = 0
        for a in aliases:
            if a.counterparty_id not in ws.counterparties:
                raise NotFound(f"counterparty {a.counterparty_id} not found")
            key = (a.counterparty_id, a.text, a.source)
            if any((x.counterparty_id, x.text, x.source) == key for x in ws.aliases):
                continue
            ws.aliases.append(a)
            added += 1
        if added:
            self._ctx.emit(
                EventType.ALIAS_ADDED, {"added": added}, [a.counterparty_id for a in aliases]
            )
        return added

    def get_transaction(self, txn_id: str) -> BankTransaction | None:
        return self._ctx.ws.txns.get(txn_id)

    def get_item(self, item_id: str) -> OpenItem | None:
        item = self._ctx.ws.items.get(item_id)
        return None if item is None else self._ctx.effective(item)

    def get_counterparty(self, counterparty_id: str) -> Counterparty | None:
        return self._ctx.ws.counterparties.get(counterparty_id)

    def close_items(self, item_ids: Sequence[str]) -> UpsertSummary:
        ws = self._ctx.ws
        closing = [
            replace(
                item,
                open_amount=Money(0, item.open_amount.currency),
                version=f"closed-{item.version}",
            )
            for item_id in sorted(set(item_ids))
            if (item := ws.items.get(item_id)) is not None and item.open_amount.minor > 0
        ]
        summary = self.upsert_items(closing)
        return replace(summary, unchanged=summary.unchanged + len(item_ids) - len(closing))

    def find_item_by_source(
        self,
        system: SourceSystem,
        scope: str,
        external_id: str,
        *,
        external_type: str | None = None,
    ) -> OpenItem | None:
        found = [
            i
            for i in self._ctx.ws.items.values()
            if i.source.system is system
            and i.source.scope == scope
            and i.source.external_id == external_id
            and (external_type is None or i.source.external_type == external_type)
        ]
        if len(found) > 1:
            raise ConflictError("ambiguous external id")
        return self._ctx.effective(found[0]) if found else None

    def list_transactions(
        self,
        *,
        account_id: str | None = None,
        booked_from: date | None = None,
        booked_to: date | None = None,
        unmatched_only: bool = False,
        limit: int = 500,
        offset: int = 0,
    ) -> Sequence[BankTransaction]:
        ws = self._ctx.ws
        out = [
            t
            for t in sorted(ws.txns.values(), key=lambda t: (t.booked_date, t.txn_id))
            if (account_id is None or t.account_id == account_id)
            and (booked_from is None or t.booked_date >= booked_from)
            and (booked_to is None or t.booked_date <= booked_to)
            and (not unmatched_only or t.txn_id not in ws.approved_txns)
        ]
        return out[offset : offset + limit]


class FakeDocumentRepository:
    def __init__(self, ctx: _Ctx) -> None:
        self._ctx = ctx

    def put(self, *, filename: str, media_type: str, content: bytes) -> DocumentRecord:
        ws = self._ctx.ws
        document_id = hashlib.sha256(content).hexdigest()
        if document_id in ws.documents:
            return ws.documents[document_id][0]
        record = DocumentRecord(
            document_id=document_id,
            workspace_id=ws.workspace.workspace_id,
            filename=filename,
            media_type=media_type,
            size_bytes=len(content),
            uploaded_by=self._ctx.actor.subject,
            uploaded_at=self._ctx.now(),
        )
        ws.documents[document_id] = (record, content)
        return record

    def get(self, document_id: str) -> DocumentRecord | None:
        entry = self._ctx.ws.documents.get(document_id)
        return None if entry is None else entry[0]

    def content(self, document_id: str) -> bytes:
        entry = self._ctx.ws.documents.get(document_id)
        if entry is None:
            raise NotFound(f"document {document_id} not found")
        return entry[1]

    def link_item(self, document_id: str, item_id: str) -> None:
        self._ctx.ws.links.add((document_id, "item", item_id))

    def link_transaction(self, document_id: str, txn_id: str) -> None:
        self._ctx.ws.links.add((document_id, "transaction", txn_id))

    def record_extraction(self, record: ExtractionRecord, *, txn_id: str | None = None) -> None:
        self._ctx.ws.extractions.append((record, txn_id))

    def cached_extraction(
        self, input_sha256: str, extractor: str, extractor_version: str
    ) -> ExtractionRecord | None:
        for record, _ in reversed(self._ctx.ws.extractions):
            if (record.input_sha256, record.extractor, record.extractor_version) == (
                input_sha256,
                extractor,
                extractor_version,
            ):
                return record
        return None


class FakeCredentialHandle:
    def __init__(self, ctx: _Ctx, connection_id: str, kind: CredentialKind) -> None:
        self._ctx = ctx
        self._key = (connection_id, kind)

    @property
    def current(self) -> CredentialValue | None:
        value = self._ctx.ws.credentials.get(self._key)
        return None if value is None or not value.value else value

    def replace(self, value: str, expires_at: datetime | None) -> CredentialValue:
        if not value:
            raise InputError("credential value is empty")
        old = self._ctx.ws.credentials.get(self._key)
        new = CredentialValue(self._key[1], value, expires_at, (old.version + 1) if old else 1)
        self._ctx.ws.credentials[self._key] = new
        return new

    def purge(self) -> bool:
        old = self._ctx.ws.credentials.get(self._key)
        if old is None or not old.value:
            return False
        # A purged row keeps its version history but no value, as in the PostgreSQL store.
        self._ctx.ws.credentials[self._key] = CredentialValue(
            self._key[1], "", None, old.version + 1
        )
        self._ctx.emit(
            EventType.CREDENTIAL_PURGED,
            {"connection_id": self._key[0], "kind": self._key[1].value},
            [self._key[0]],
        )
        return True


class FakeConnectionRepository:
    def __init__(self, ctx: _Ctx) -> None:
        self._ctx = ctx

    def create(
        self, provider: Provider, external_id: str, display_name: str | None
    ) -> ConnectionRecord:
        ws = self._ctx.ws
        for other in self._ctx.state.workspaces.values():
            for existing in other.connections.values():
                if (
                    existing.provider is provider
                    and existing.external_id == external_id
                    and existing.status is not ConnectionStatus.DISCONNECTED
                ):
                    if other is not ws:
                        raise ConflictError("already connected to another workspace")
                    return existing
        record = ConnectionRecord(
            connection_id=str(uuid.uuid4()),
            workspace_id=ws.workspace.workspace_id,
            provider=provider,
            external_id=external_id,
            status=ConnectionStatus.ACTIVE,
            status_reason=None,
            created_at=self._ctx.now(),
            display_name=display_name,
        )
        predecessors = sorted(
            (
                c
                for c in ws.connections.values()
                if c.provider is provider
                and c.external_id == external_id
                and c.status is ConnectionStatus.DISCONNECTED
            ),
            key=lambda c: (c.created_at, c.connection_id),
        )
        if predecessors:
            old_id = predecessors[-1].connection_id
            for account_id, mapping in list(ws.mappings.items()):
                if mapping.connection_id == old_id:
                    ws.mappings[account_id] = replace(mapping, connection_id=record.connection_id)
        ws.connections[record.connection_id] = record
        return record

    def _with_count(self, record: ConnectionRecord) -> ConnectionRecord:
        count = sum(1 for (conn, _) in self._ctx.ws.rejections if conn == record.connection_id)
        return replace(record, rejected_records=count)

    def get(self, connection_id: str) -> ConnectionRecord | None:
        record = self._ctx.ws.connections.get(connection_id)
        return None if record is None else self._with_count(record)

    def find_by_external(self, provider: Provider, external_id: str) -> ConnectionRecord | None:
        found = [
            c
            for ws in self._ctx.state.workspaces.values()
            for c in ws.connections.values()
            if c.provider is provider and c.external_id == external_id
        ]
        found.sort(
            key=lambda c: (c.status is not ConnectionStatus.DISCONNECTED, c.created_at),
            reverse=True,
        )
        return found[0] if found else None

    def list(self) -> Sequence[ConnectionRecord]:
        return [
            self._with_count(c)
            for c in sorted(self._ctx.ws.connections.values(), key=lambda c: c.connection_id)
        ]

    def set_status(
        self, connection_id: str, status: ConnectionStatus, reason: str | None
    ) -> ConnectionRecord:
        ws = self._ctx.ws
        record = ws.connections.get(connection_id)
        if record is None:
            raise NotFound(f"connection {connection_id} not found")
        if (
            record.status is ConnectionStatus.DISCONNECTED
            and status is not ConnectionStatus.DISCONNECTED
        ):
            raise ConflictError("a disconnected connection cannot be reactivated; connect again")
        updated = replace(record, status=status, status_reason=reason)
        ws.connections[connection_id] = updated
        self._ctx.emit(
            EventType.CONNECTION_STATUS_CHANGED, {"status": status.value}, [connection_id]
        )
        return updated

    def lock_credential(self, connection_id: str, kind: CredentialKind) -> FakeCredentialHandle:
        if connection_id not in self._ctx.ws.connections:
            raise NotFound(f"connection {connection_id} not found")
        return FakeCredentialHandle(self._ctx, connection_id, kind)

    def get_cursor(self, connection_id: str, stream: str) -> str | None:
        return self._ctx.ws.cursors.get((connection_id, stream))

    def set_cursor(self, connection_id: str, stream: str, cursor: str) -> None:
        self._ctx.ws.cursors[(connection_id, stream)] = cursor

    def create_oauth_state(self, state: OAuthState) -> None:
        self._ctx.state.oauth_states[state.state] = state

    def consume_oauth_state(self, state: str, now: datetime) -> OAuthState:
        record = self._ctx.state.oauth_states.pop(state, None)
        if record is None or record.expires_at <= now:
            raise NotFound("OAuth state not found or expired")
        return record

    def map_account(self, mapping: AccountMapping) -> None:
        self._ctx.ws.mappings[mapping.account_id] = mapping

    def account_mapping(self, account_id: str) -> AccountMapping | None:
        return self._ctx.ws.mappings.get(account_id)

    def record_rejections(self, connection_id: str, rejections: Sequence[SourceRejection]) -> int:
        ws = self._ctx.ws
        record = ws.connections.get(connection_id)
        if record is None:
            raise NotFound(f"connection {connection_id} not found")
        now = self._ctx.now()
        created: list[str] = []
        for r in rejections:
            key = (connection_id, r.external_id)
            previous = ws.rejections.get(key)
            if previous is None:
                created.append(r.external_id)
            ws.rejections[key] = SourceRejectionRecord(
                connection_id=connection_id,
                provider=record.provider,
                external_id=r.external_id,
                reason=r.reason,
                details=dict(r.details),
                first_seen_at=previous.first_seen_at if previous else now,
                last_seen_at=now,
            )
        if created:
            self._ctx.emit(
                EventType.SOURCE_RECORD_REJECTED, {"rejected": sorted(created)}, [connection_id]
            )
        return len(created)

    def list_rejections(
        self, connection_id: str, *, limit: int = 200
    ) -> Sequence[SourceRejectionRecord]:
        if connection_id not in self._ctx.ws.connections:
            raise NotFound(f"connection {connection_id} not found")
        rows = [r for (conn, _), r in self._ctx.ws.rejections.items() if conn == connection_id]
        rows.sort(key=lambda r: (r.last_seen_at, r.external_id), reverse=True)
        return rows[:limit]


class FakeRulesetRepository:
    def __init__(self, ctx: _Ctx) -> None:
        self._ctx = ctx

    def register(self, source_text: str) -> RulesetRecord:
        parsed = parse_ruleset(source_text)
        ws = self._ctx.ws
        if parsed.ruleset_id in ws.rulesets:
            return ws.rulesets[parsed.ruleset_id]
        record = RulesetRecord(
            ruleset_id=parsed.ruleset_id,
            name=parsed.meta.name,
            version=parsed.meta.version,
            content_hash=parsed.content_hash,
            source_text=source_text,
            registered_by=self._ctx.actor.subject,
            registered_at=self._ctx.now(),
        )
        ws.rulesets[record.ruleset_id] = record
        self._ctx.emit(EventType.RULESET_REGISTERED, {"ruleset_id": record.ruleset_id}, [])
        return record

    def get(self, ruleset_id: str) -> RulesetRecord | None:
        return self._ctx.ws.rulesets.get(ruleset_id)

    def activate(self, ruleset_id: str) -> None:
        if ruleset_id not in self._ctx.ws.rulesets:
            raise NotFound(f"rule set {ruleset_id} not found")
        self._ctx.ws.active_ruleset = ruleset_id

    def active(self) -> RulesetRecord | None:
        active = self._ctx.ws.active_ruleset
        return None if active is None else self._ctx.ws.rulesets[active]


class FakeRunRepository:
    def __init__(self, ctx: _Ctx) -> None:
        self._ctx = ctx

    def create(self, ruleset_id: str, scope: RunScope, mode: str) -> RunRecord:
        ws = self._ctx.ws
        if ruleset_id not in ws.rulesets:
            raise NotFound(f"rule set {ruleset_id} not found")
        missing = sorted(set(scope.account_ids) - set(ws.accounts))
        if missing:
            raise NotFound(f"bank accounts not found: {missing}")
        record = RunRecord(
            run_id=str(uuid.uuid4()),
            workspace_id=ws.workspace.workspace_id,
            status=RunStatus.QUEUED,
            ruleset_id=ruleset_id,
            scope=scope,
            mode=mode,
            requested_by=self._ctx.actor.subject,
            created_at=self._ctx.now(),
        )
        ws.runs[record.run_id] = record
        self._ctx.emit(EventType.RUN_REQUESTED, {"run_id": record.run_id}, [record.run_id])
        return record

    def get(self, run_id: str) -> RunRecord | None:
        return self._ctx.ws.runs.get(run_id)

    def list(self, *, limit: int = 50, offset: int = 0) -> Sequence[RunRecord]:
        runs = sorted(self._ctx.ws.runs.values(), key=lambda r: r.created_at, reverse=True)
        return runs[offset : offset + limit]

    def _fence(self, run_id: str, fence: int) -> None:
        for job in self._ctx.state.jobs.values():
            if job.kind is JobKind.RUN_RECONCILIATION and job.payload.get("run_id") == run_id:
                if job.status is not JobStatus.LEASED or job.fence != fence:
                    raise FencingError(f"run {run_id}: fence {fence} is stale")
                return
        raise FencingError(f"run {run_id} has no job")

    def mark_running(self, run_id: str, fence: int) -> RunRecord:
        self._fence(run_id, fence)
        run = self._ctx.ws.runs[run_id]
        if run.status not in (RunStatus.QUEUED, RunStatus.RUNNING):
            raise ConflictError(f"run {run_id} is already {run.status.value}")
        updated = replace(run, status=RunStatus.RUNNING, started_at=self._ctx.now())
        self._ctx.ws.runs[run_id] = updated
        return updated

    def load_engine_input(self, scope: RunScope) -> EngineInput:
        ws = self._ctx.ws
        txns = tuple(
            t
            for t in sorted(ws.txns.values(), key=lambda t: t.txn_id)
            if t.status in (TxnStatus.POSTED, TxnStatus.PENDING)
            and (not scope.account_ids or t.account_id in scope.account_ids)
            and t.booked_date <= scope.as_of
            and (scope.booked_from is None or t.booked_date >= scope.booked_from)
            and (scope.booked_to is None or t.booked_date <= scope.booked_to)
            and t.txn_id not in ws.approved_txns
        )
        items = tuple(
            e
            for e in (
                self._ctx.effective(i) for i in sorted(ws.items.values(), key=lambda i: i.item_id)
            )
            if e.open_amount.minor > 0 and e.issue_date <= scope.as_of
        )
        party_ids = {i.counterparty_id for i in items}
        return EngineInput(
            as_of=scope.as_of,
            transactions=txns,
            items=items,
            counterparties=tuple(
                ws.counterparties[p] for p in sorted(party_ids) if p in ws.counterparties
            ),
            aliases=tuple(a for a in ws.aliases if a.counterparty_id in party_ids),
            remittances=(),
            documents=(),
            period_locks=tuple(ws.period_locks),
        )

    def store_input_snapshot(self, run_id: str, engine_input: EngineInput) -> str:
        digest = input_digest(engine_input)
        existing = self._ctx.ws.snapshots.get(run_id)
        if existing is not None:
            if input_digest(existing) != digest:
                raise ConflictError(f"run {run_id} already has a different input snapshot")
            return digest
        self._ctx.ws.snapshots[run_id] = engine_input
        return digest

    def input_snapshot(self, run_id: str) -> EngineInput:
        if run_id not in self._ctx.ws.snapshots:
            raise NotFound(f"run {run_id} has no snapshot")
        return self._ctx.ws.snapshots[run_id]

    def persist_result(self, run_id: str, result: RunResult, fence: int) -> RunRecord:
        self._fence(run_id, fence)
        ws = self._ctx.ws
        run = ws.runs[run_id]
        approval = parse_ruleset(ws.rulesets[run.ruleset_id].source_text).approval
        now = self._ctx.now()
        for proposal in result.proposals:
            proposal_uuid = str(uuid.uuid5(uuid.UUID(run_id), proposal.proposal_id))
            ws.proposals[proposal_uuid] = ProposalRecord(
                proposal_uuid=proposal_uuid,
                run_id=run_id,
                proposal=proposal,
                state=ProposalState.OPEN,
                requires_two_approvals=requires_two_approvals(proposal, approval),
                created_at=now,
            )
        for case in result.exceptions:
            exception_uuid = str(uuid.uuid5(uuid.UUID(run_id), case.exception_id))
            ws.exceptions[exception_uuid] = ExceptionRecord(
                exception_uuid=exception_uuid,
                run_id=run_id,
                case=case,
                state=ExceptionState.OPEN,
                created_at=now,
            )
        updated = replace(
            run,
            status=RunStatus.SUCCEEDED,
            finished_at=now,
            engine_version=result.engine_version,
            algorithm_version=result.algorithm_version,
            input_digest=result.input_digest,
            output_digest=result.output_digest,
            stats=to_canonical(result.stats),
        )
        ws.runs[run_id] = updated
        self._ctx.emit(EventType.RUN_SUCCEEDED, {"run_id": run_id}, [run_id])
        return updated

    def mark_failed(self, run_id: str, error: str, fence: int) -> RunRecord:
        self._fence(run_id, fence)
        run = self._ctx.ws.runs[run_id]
        updated = replace(run, status=RunStatus.FAILED, error=error, finished_at=self._ctx.now())
        self._ctx.ws.runs[run_id] = updated
        self._ctx.emit(EventType.RUN_FAILED, {"run_id": run_id}, [run_id])
        return updated


class FakeReviewRepository:
    def __init__(self, ctx: _Ctx) -> None:
        self._ctx = ctx

    def list_proposals(self, flt: ProposalFilter) -> Sequence[ProposalRecord]:
        ws = self._ctx.ws
        out = [
            p
            for p in sorted(ws.proposals.values(), key=lambda p: (p.created_at, p.proposal_uuid))
            if (flt.run_id is None or p.run_id == flt.run_id)
            and p.state in flt.states
            and (
                flt.account_id is None
                or (
                    ws.txns.get(p.proposal.txn_id, None) is not None
                    and ws.txns[p.proposal.txn_id].account_id == flt.account_id
                )
            )
            and (
                flt.min_score_millibits is None
                or p.proposal.score_millibits >= flt.min_score_millibits
            )
        ]
        return out[flt.offset : flt.offset + flt.limit]

    def get_proposal(self, proposal_uuid: str) -> ProposalRecord | None:
        return self._ctx.ws.proposals.get(proposal_uuid)

    def _require(self, proposal_uuid: str) -> ProposalRecord:
        record = self._ctx.ws.proposals.get(proposal_uuid)
        if record is None:
            raise NotFound(f"proposal {proposal_uuid} not found")
        return record

    def lock_for_decision(self, proposal_uuid: str) -> LockedProposal:
        ws = self._ctx.ws
        record = self._require(proposal_uuid)
        proposal = record.proposal
        txn = ws.txns.get(proposal.txn_id)
        current_txn = None if txn is None or txn.status is TxnStatus.REMOVED else txn
        items = {
            a.item_id: self._ctx.effective(ws.items[a.item_id])
            for a in proposal.allocations
            if a.item_id in ws.items
        }
        account = txn.account_id if txn is not None else None
        locks = tuple(
            lock
            for lock in ws.period_locks
            if lock.account_id is None or lock.account_id == account
        )
        return LockedProposal(
            record=record,
            current_txn=current_txn,
            current_items=items,
            txn_already_allocated=proposal.txn_id in ws.approved_txns,
            period_locks=locks,
        )

    def record_decision(
        self,
        proposal_uuid: str,
        kind: DecisionKind,
        stage: int,
        reason: str | None,
        new_state: ProposalState,
    ) -> ProposalRecord:
        record = self._require(proposal_uuid)
        check_transition(record.state, new_state)
        subject = self._ctx.actor.subject
        if any(d.stage == stage for d in record.decisions) or any(
            d.actor_subject == subject and d.kind is DecisionKind.APPROVE for d in record.decisions
        ):
            raise ConflictError("decision already recorded")
        decision = DecisionRecord(
            decision_id=str(uuid.uuid4()),
            proposal_uuid=proposal_uuid,
            kind=kind,
            stage=stage,
            actor_subject=subject,
            reason=reason,
            decided_at=self._ctx.now(),
        )
        updated = replace(record, state=new_state, decisions=(*record.decisions, decision))
        self._ctx.ws.proposals[proposal_uuid] = updated
        self._ctx.emit(
            EventType.PROPOSAL_DECIDED,
            {"kind": kind.value, "stage": stage, "state": new_state.value},
            [proposal_uuid],
        )
        return updated

    def apply_allocations(self, proposal_uuid: str) -> None:
        ws = self._ctx.ws
        record = self._require(proposal_uuid)
        if record.state is not ProposalState.APPROVED:
            raise ConflictError("only approved proposals allocate")
        if record.proposal.txn_id in ws.approved_txns:
            raise ConflictError("transaction already allocated")
        ws.approved_txns.add(record.proposal.txn_id)
        for a in record.proposal.allocations:
            ws.allocated[a.item_id] = ws.allocated.get(a.item_id, 0) + a.amount.minor

    def mark_stale(self, proposal_uuid: str, reason: str) -> None:
        record = self._require(proposal_uuid)
        check_transition(record.state, ProposalState.STALE)
        self._ctx.ws.proposals[proposal_uuid] = replace(record, state=ProposalState.STALE)
        self._ctx.emit(EventType.PROPOSAL_STALE, {"reason": reason}, [proposal_uuid])

    def create_manual_proposal(
        self, proposal: Proposal, requires_two_approvals: bool
    ) -> ProposalRecord:
        record = ProposalRecord(
            proposal_uuid=str(uuid.uuid4()),
            run_id="",
            proposal=proposal,
            state=ProposalState.OPEN,
            requires_two_approvals=requires_two_approvals,
            created_at=self._ctx.now(),
            manual=True,
        )
        self._ctx.ws.proposals[record.proposal_uuid] = record
        self._ctx.emit(EventType.MANUAL_MATCH_CREATED, {}, [record.proposal_uuid])
        return record

    def list_exceptions(
        self,
        *,
        run_id: str | None = None,
        state: ExceptionState | None = ExceptionState.OPEN,
        limit: int = 100,
        offset: int = 0,
    ) -> Sequence[ExceptionRecord]:
        out = [
            e
            for e in sorted(self._ctx.ws.exceptions.values(), key=lambda e: e.exception_uuid)
            if (run_id is None or e.run_id == run_id) and (state is None or e.state is state)
        ]
        return out[offset : offset + limit]

    def get_exception(self, exception_uuid: str) -> ExceptionRecord | None:
        return self._ctx.ws.exceptions.get(exception_uuid)

    def resolve_exception(
        self, exception_uuid: str, resolution: ExceptionResolution, note: str | None
    ) -> ExceptionRecord:
        record = self._ctx.ws.exceptions.get(exception_uuid)
        if record is None:
            raise NotFound(f"exception {exception_uuid} not found")
        if record.state is not ExceptionState.OPEN:
            raise ConflictError("exception is not open")
        updated = replace(
            record,
            state=ExceptionState.RESOLVED,
            resolution=resolution,
            resolved_by=self._ctx.actor.subject,
            resolution_note=note,
        )
        self._ctx.ws.exceptions[exception_uuid] = updated
        return updated

    def lock_period(self, lock: PeriodLock) -> None:
        self._ctx.ws.period_locks.append(lock)
        self._ctx.emit(
            EventType.PERIOD_LOCKED, {"locked_through": lock.locked_through.isoformat()}, []
        )

    def period_locks(self) -> Sequence[PeriodLock]:
        return list(self._ctx.ws.period_locks)


class FakeExportRepository:
    def __init__(self, ctx: _Ctx) -> None:
        self._ctx = ctx

    def create(self, kind: ExportKind, proposal_uuids: Sequence[str]) -> ExportRecord:
        ws = self._ctx.ws
        export_id = str(uuid.uuid4())
        items = []
        for pid in proposal_uuids:
            record = ws.proposals[pid]
            check_transition(record.state, ProposalState.EXPORTED)
            ws.proposals[pid] = replace(record, state=ProposalState.EXPORTED)
            attempt = sum(
                1
                for e in ws.exports.values()
                if e.kind is kind
                for i in e.items
                if i.proposal_uuid == pid
                and i.status in (ExportItemStatus.FAILED, ExportItemStatus.STALE)
            )
            items.append(
                ExportItemRecord(
                    export_id=export_id,
                    proposal_uuid=pid,
                    idempotency_key=export_idempotency_key(pid, kind, attempt),
                    status=ExportItemStatus.PENDING,
                )
            )
        export = ExportRecord(
            export_id=export_id,
            workspace_id=ws.workspace.workspace_id,
            kind=kind,
            created_by=self._ctx.actor.subject,
            created_at=self._ctx.now(),
            items=tuple(items),
        )
        ws.exports[export_id] = export
        self._ctx.emit(
            EventType.EXPORT_CREATED,
            {
                "export_id": export_id,
                "kind": kind.value,
                "proposal_uuids": sorted(proposal_uuids),
            },
            [export_id, *sorted(proposal_uuids)],
        )
        return export

    def get(self, export_id: str) -> ExportRecord | None:
        return self._ctx.ws.exports.get(export_id)

    def list(self, *, limit: int = 50, offset: int = 0) -> Sequence[ExportRecord]:
        ordered = sorted(
            self._ctx.ws.exports.values(),
            key=lambda e: (e.created_at, e.export_id),
            reverse=True,
        )
        return ordered[offset : offset + limit]

    def lock_item(self, export_id: str, proposal_uuid: str) -> ExportItemRecord:
        export = self._ctx.ws.exports.get(export_id)
        if export is None:
            raise NotFound(f"export {export_id} not found")
        for entry in export.items:
            if entry.proposal_uuid == proposal_uuid:
                return entry
        raise NotFound("export item not found")

    def mark_item(
        self,
        export_id: str,
        proposal_uuid: str,
        status: ExportItemStatus,
        *,
        external_ref: str | None = None,
        error: str | None = None,
    ) -> ExportItemRecord:
        ws = self._ctx.ws
        export = ws.exports[export_id]
        items = []
        marked = None
        for entry in export.items:
            updated = entry
            if entry.proposal_uuid == proposal_uuid:
                updated = replace(
                    entry,
                    status=status,
                    external_ref=external_ref,
                    error=error,
                    attempts=entry.attempts + 1,
                )
                marked = updated
            items.append(updated)
        if marked is None:
            raise NotFound("export item not found")
        ws.exports[export_id] = replace(export, items=tuple(items))
        record = ws.proposals[proposal_uuid]
        target = (
            ProposalState.POSTED if status is ExportItemStatus.POSTED else ProposalState.APPROVED
        )
        if record.state is not target:
            check_transition(record.state, target)
            ws.proposals[proposal_uuid] = replace(record, state=target)
        return marked

    def mark_posted_manually(self, proposal_uuid: str, note: str | None) -> None:
        ws = self._ctx.ws
        record = ws.proposals[proposal_uuid]
        check_transition(record.state, ProposalState.POSTED)
        ws.proposals[proposal_uuid] = replace(record, state=ProposalState.POSTED)
        self._ctx.emit(EventType.POSTING_MARKED, {"note": note}, [proposal_uuid])


class FakeJobRepository:
    def __init__(self, ctx: _Ctx) -> None:
        self._ctx = ctx

    def enqueue(
        self,
        kind: JobKind,
        payload: Mapping[str, Any],
        *,
        dedupe_key: str | None = None,
        max_attempts: int = 5,
        run_after: datetime | None = None,
    ) -> JobRecord:
        state = self._ctx.state
        ws_id = self._ctx.ws.workspace.workspace_id
        if dedupe_key is not None:
            for job in state.jobs.values():
                if (job.workspace_id, job.kind, job.dedupe_key) == (
                    ws_id,
                    kind,
                    dedupe_key,
                ) and job.status in (JobStatus.QUEUED, JobStatus.LEASED):
                    return job
        job = JobRecord(
            job_id=str(uuid.uuid4()),
            workspace_id=ws_id,
            kind=kind,
            payload=dict(payload),
            status=JobStatus.QUEUED,
            attempts=0,
            max_attempts=max_attempts,
            run_after=run_after or self._ctx.now(),
            dedupe_key=dedupe_key,
        )
        state.jobs[job.job_id] = job
        state.job_order.append(job.job_id)
        return job

    def lease(self, owner: str, kinds: Sequence[JobKind], lease_seconds: int) -> Lease | None:
        state = self._ctx.state
        now = self._ctx.now()
        for job_id in state.job_order:
            job = state.jobs[job_id]
            expired = (
                job.status is JobStatus.LEASED
                and job.lease_expires_at is not None
                and job.lease_expires_at < now
            )
            if expired and job.kind in kinds and job.attempts >= job.max_attempts:
                # As in the PostgreSQL store: a crash on the final attempt fails the job rather
                # than granting an attempt beyond max_attempts.
                state.jobs[job_id] = replace(
                    job,
                    status=JobStatus.FAILED,
                    lease_owner=None,
                    lease_expires_at=None,
                    last_error="lease expired on the final attempt",
                )
        for job_id in state.job_order:
            job = state.jobs[job_id]
            runnable = (job.status is JobStatus.QUEUED and job.run_after <= now) or (
                job.status is JobStatus.LEASED
                and job.lease_expires_at is not None
                and job.lease_expires_at < now
                and job.attempts < job.max_attempts
            )
            if runnable and job.kind in kinds:
                expires = now + timedelta(seconds=lease_seconds)
                leased = replace(
                    job,
                    status=JobStatus.LEASED,
                    attempts=job.attempts + 1,
                    fence=job.fence + 1,
                    lease_owner=owner,
                    lease_expires_at=expires,
                )
                state.jobs[job_id] = leased
                return Lease(leased, leased.fence, expires)
        return None

    def assert_fence(self, job_id: str, fence: int) -> None:
        job = self._ctx.state.jobs.get(job_id)
        if job is None or job.status is not JobStatus.LEASED or job.fence != fence:
            raise FencingError(f"job {job_id}: fence {fence} is stale")

    def heartbeat(self, job_id: str, fence: int, lease_seconds: int) -> datetime:
        self.assert_fence(job_id, fence)
        expires = self._ctx.now() + timedelta(seconds=lease_seconds)
        self._ctx.state.jobs[job_id] = replace(
            self._ctx.state.jobs[job_id], lease_expires_at=expires
        )
        return expires

    def complete(self, job_id: str, fence: int) -> None:
        self.assert_fence(job_id, fence)
        job = self._ctx.state.jobs[job_id]
        self._ctx.state.jobs[job_id] = replace(job, status=JobStatus.SUCCEEDED, lease_owner=None)

    def fail(self, job_id: str, fence: int, error: str, *, retryable: bool) -> JobRecord:
        self.assert_fence(job_id, fence)
        job = self._ctx.state.jobs[job_id]
        if retryable and job.attempts < job.max_attempts:
            updated = replace(
                job,
                status=JobStatus.QUEUED,
                last_error=error,
                lease_owner=None,
                lease_expires_at=None,
                run_after=self._ctx.now() + timedelta(seconds=2**job.attempts),
            )
        else:
            updated = replace(job, status=JobStatus.FAILED, last_error=error, lease_owner=None)
        self._ctx.state.jobs[job_id] = updated
        return updated


class FakeUnitOfWork:
    def __init__(self, store: FakeStore, ws: FakeWorkspaceState | None, actor: Actor) -> None:
        ctx = _Ctx(store, ws, actor)
        self.workspace_id = ws.workspace.workspace_id if ws else ""
        self.actor = actor
        self.events = FakeEventRepository(ctx)
        self.sources = FakeSourceRepository(ctx)
        self.documents = FakeDocumentRepository(ctx)
        self.connections = FakeConnectionRepository(ctx)
        self.rulesets = FakeRulesetRepository(ctx)
        self.runs = FakeRunRepository(ctx)
        self.reviews = FakeReviewRepository(ctx)
        self.exports = FakeExportRepository(ctx)
        self.jobs = FakeJobRepository(ctx)


class FakeStore:
    def __init__(self, clock: Any) -> None:
        self.clock = clock
        self.state = FakeState()
        self.subjects: dict[tuple[str, int], tuple[str, ...]] = {}
        self.lock = threading.RLock()
        self.commits = 0
        self.rollbacks = 0
        self.ping_error: Exception | None = None
        # Units of work currently open; provider calls must happen while this is 0.
        self.open_transactions = 0

    @contextmanager
    def _transaction(self, ws_id: str | None, actor: Actor) -> Iterator[FakeUnitOfWork]:
        with self.lock:
            snapshot = copy.deepcopy(self.state)
            ws = None
            if ws_id is not None:
                ws = self.state.workspaces.get(ws_id)
                if ws is None:
                    raise NotFound(f"workspace {ws_id} not found")
            self.open_transactions += 1
            try:
                yield FakeUnitOfWork(self, ws, actor)
            except BaseException:
                self.state = snapshot
                self.rollbacks += 1
                raise
            finally:
                self.open_transactions -= 1
            self.commits += 1

    def unit_of_work(self, workspace_id: str, actor: Actor) -> Any:
        return self._transaction(workspace_id, actor)

    def system_unit_of_work(self) -> Any:
        return self._transaction(None, Actor.system("fake"))

    def create_workspace(self, name: str, actor: Actor) -> WorkspaceRecord:
        with self.lock:
            record = WorkspaceRecord(str(uuid.uuid4()), name, self.clock.now())
            self.state.workspaces[record.workspace_id] = FakeWorkspaceState(record)
            return record

    def list_workspaces(self) -> Sequence[WorkspaceRecord]:
        return [w.workspace for w in self.state.workspaces.values()]

    def migrate(self) -> Sequence[str]:
        return ()

    def ping(self) -> bool:
        if self.ping_error is not None:
            raise self.ping_error
        return True

    # -- test helpers ------------------------------------------------------------------------

    def ws(self, workspace_id: str) -> FakeWorkspaceState:
        return self.state.workspaces[workspace_id]

    def jobs(self, kind: JobKind | None = None) -> list[JobRecord]:
        return [
            self.state.jobs[j]
            for j in self.state.job_order
            if kind is None or self.state.jobs[j].kind is kind
        ]


# ============================================================================================
# Provider fakes
# ============================================================================================


class FakePlaidGateway:
    """Accepts a webhook only when the header equals ``valid_header``."""

    def __init__(self, *, valid_header: str = "valid-plaid-signature") -> None:
        self.valid_header = valid_header
        self.removed: list[str] = []
        # A test sets ``feed``: called with (ledger_account_ids, cursor) for every sync pass.
        self.feed: Callable[[Mapping[str, str], str | None], BankFeedSync] | None = None
        self.sync_calls: list[tuple[str, str | None, str | None]] = []  # (token, cursor, item)
        self.remove_error: Exception | None = None
        self.link_tokens: list[tuple[str, str | None]] = []  # (client_user_id, access_token)
        # What /item/get reports: an error code (None = healthy) or an exception to raise.
        self.item_error: str | None = None
        self.item_get_error: Exception | None = None
        self.sync_error: Exception | None = None

    def create_link_token(
        self, *, client_user_id: str, access_token: str | None = None
    ) -> PlaidLinkToken:
        self.link_tokens.append((client_user_id, access_token))
        return PlaidLinkToken("link-sandbox-test", datetime(2030, 1, 1, tzinfo=UTC), "req-1")

    def item_status(self, *, access_token: str) -> PlaidItemStatus:
        if self.item_get_error is not None:
            raise self.item_get_error
        return PlaidItemStatus("plaid-item-1", self.item_error, None)

    def exchange_public_token(self, public_token: str) -> PlaidItemCredentials:
        return PlaidItemCredentials("plaid-item-1", f"access-for-{public_token}", "req-x")

    def sync_transactions(
        self,
        *,
        access_token: str,
        cursor: str | None,
        ledger_account_ids: Mapping[str, str],
        item_id: str | None = None,
    ) -> BankFeedSync:
        self.sync_calls.append((access_token, cursor, item_id))
        if self.sync_error is not None:
            raise self.sync_error
        assert self.feed is not None, "the test did not set a feed"
        return self.feed(dict(ledger_account_ids), cursor)

    def verify_webhook(self, *, body: bytes, verification_header: str | None) -> PlaidWebhook:
        if verification_header != self.valid_header:
            raise WebhookVerificationError("signature invalid")
        data = json.loads(body)
        return PlaidWebhook(
            webhook_type=data["webhook_type"],
            webhook_code=data["webhook_code"],
            item_id=data["item_id"],
            environment=data.get("environment"),
            payload=data,
        )

    def remove_item(self, *, access_token: str) -> None:
        if self.remove_error is not None:
            raise self.remove_error
        self.removed.append(access_token)


class FakeQboGateway:
    def __init__(self, *, valid_header: str = "valid-qbo-signature") -> None:
        self.valid_header = valid_header
        self.exchanged: list[tuple[str, str]] = []
        self.refreshed: list[str] = []
        self.refresh_error: Exception | None = None
        # Snapshots handed out by fetch_full / fetch_changes, in order; a test queues them.
        self.snapshots: list[QboSnapshot] = []
        self.fetched: list[tuple[str, str]] = []  # (mode, realm_id)
        self.fetch_tokens: list[str] = []
        # Access tokens QuickBooks answers 401 for (as ``integrations.qbo.client`` maps it).
        self.rejected_tokens: set[str] = set()
        # Called after a fetch, before it returns: lets a test run another sync in between.
        self.after_fetch: Callable[[], None] | None = None
        self.revoked: list[str] = []
        self.revoke_error: Exception | None = None
        self.posted: list[tuple[str, str]] = []  # (access token, request id)
        self.post_result = PostingResult("posted", "qbo-payment-1", "created")

    def _authorise(self, access_token: str) -> None:
        if access_token in self.rejected_tokens:
            raise ProviderError(
                "qbo",
                "access token rejected (HTTP 401); refresh and retry once",
                status=401,
                provider_code="unauthorized",
            )

    def _fetch(self, mode: str, realm_id: str, access_token: str) -> QboSnapshot:
        self._authorise(access_token)
        self.fetched.append((mode, realm_id))
        self.fetch_tokens.append(access_token)
        snapshot = self.snapshots.pop(0)
        hook, self.after_fetch = self.after_fetch, None
        if hook is not None:
            hook()
        return snapshot

    def fetch_full(self, *, realm_id: str, access_token: str) -> QboSnapshot:
        return self._fetch("full", realm_id, access_token)

    def fetch_changes(
        self, *, realm_id: str, access_token: str, changed_since: datetime
    ) -> QboSnapshot:
        return self._fetch("changes", realm_id, access_token)

    def post(self, *, realm_id: str, access_token: str, request: PostingRequest) -> PostingResult:
        self._authorise(access_token)
        self.posted.append((access_token, request.request_id))
        return self.post_result

    def revoke(self, *, token: str) -> None:
        if self.revoke_error is not None:
            raise self.revoke_error
        self.revoked.append(token)

    def exchange_code(self, *, code: str, realm_id: str) -> QboTokens:
        self.exchanged.append((code, realm_id))
        now = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
        return QboTokens("access-1", now + timedelta(hours=1), "refresh-1", None, realm_id)

    def refresh(self, *, refresh_token: str) -> QboTokens:
        if self.refresh_error is not None:
            raise self.refresh_error
        self.refreshed.append(refresh_token)
        now = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
        n = len(self.refreshed) + 1
        return QboTokens(f"access-{n}", now + timedelta(hours=1), f"refresh-{n}", None)

    def authorization_url(self, *, state: str) -> str:
        return f"https://appcenter.intuit.com/connect/oauth2?state={state}"

    def verify_webhook(
        self, *, body: bytes, signature_header: str | None
    ) -> Sequence[QboWebhookEvent]:
        if signature_header != self.valid_header:
            raise WebhookVerificationError("signature invalid")
        data = json.loads(body)
        return [
            QboWebhookEvent(e["realm_id"], e["entity"], e["id"], e["operation"], None)
            for e in data["events"]
        ]
