"""Persistence contract (implemented by ``ledger.store`` on PostgreSQL).

All access goes through a ``UnitOfWork``: one database transaction, scoped to one workspace and
one actor. Every state change a repository makes appends an audit event in the same transaction,
so the hash-chained event log and the state tables can never disagree. Repositories never commit;
leaving the ``with`` block commits, an exception rolls back.

The protocols are synchronous: the service runs them in FastAPI's worker threads and the job
worker runs them directly. Times are timezone-aware UTC ``datetime`` values supplied by a
``Clock`` so tests are deterministic.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any, Final, Literal, Protocol

from ledger.canonical import canonical_json, sha256_hex
from ledger.config.ruleset import ApprovalRules
from ledger.domain import (
    Actor,
    AdjustmentKind,
    Alias,
    BankTransaction,
    Counterparty,
    EngineInput,
    ExceptionCase,
    ExtractedValue,
    OpenItem,
    PeriodLock,
    Proposal,
    RemittanceLine,
    RunResult,
    SourceSystem,
)
from ledger.errors import ConflictError
from ledger.money import Money

# ============================================================================================
# Clock
# ============================================================================================


class Clock(Protocol):
    def now(self) -> datetime:
        """Current time, timezone-aware UTC."""
        ...


# ============================================================================================
# Audit events
# ============================================================================================


class EventType(StrEnum):
    """Audit event types.

    Ownership: repositories emit one event per state change they perform (record-level counts
    and ids, e.g. ``source.statement_imported`` per transaction upsert). Use cases in
    ``ledger.app`` append one summary event per user-visible operation with the same type
    where it fits (a file import: filename, content digest, format, period, balances; a sync:
    mode and counts) and add ``integration.webhook_received``. Summary payloads carry
    ``filename`` or ``mode``; record-level payloads never do, so consumers counting records read
    only the latter.
    """

    WORKSPACE_CREATED = "workspace.created"
    STATEMENT_IMPORTED = "source.statement_imported"
    ITEMS_IMPORTED = "source.items_imported"
    SOURCE_SYNCED = "source.synced"
    BANK_ACCOUNT_REGISTERED = "source.bank_account_registered"
    BANK_ACCOUNT_CONNECTED = "source.bank_account_connected"
    SOURCE_CURSOR_ADVANCED = "source.cursor_advanced"
    COUNTERPARTY_UPSERTED = "source.counterparty_upserted"
    ALIAS_ADDED = "entity.alias_added"
    DOCUMENT_UPLOADED = "document.uploaded"
    DOCUMENT_LINKED = "document.linked"
    EXTRACTION_RECORDED = "document.extraction_recorded"
    CONNECTION_CREATED = "connection.created"
    CONNECTION_STATUS_CHANGED = "connection.status_changed"
    CREDENTIAL_ROTATED = "connection.credential_rotated"  # payload never contains secrets
    CREDENTIAL_PURGED = "connection.credential_purged"  # secret removed; payload has no value
    SOURCE_RECORD_REJECTED = "source.record_rejected"  # provider records a sync could not map
    ACCOUNT_MAPPED = "connection.account_mapped"
    RULESET_REGISTERED = "ruleset.registered"
    RULESET_ACTIVATED = "ruleset.activated"
    RUN_REQUESTED = "run.requested"
    RUN_STARTED = "run.started"
    RUN_SUCCEEDED = "run.succeeded"
    RUN_FAILED = "run.failed"
    PROPOSAL_DECIDED = "review.proposal_decided"
    PROPOSAL_STALE = "review.proposal_stale"
    MANUAL_MATCH_CREATED = "review.manual_match_created"
    EXCEPTION_RESOLVED = "review.exception_resolved"
    PERIOD_LOCKED = "review.period_locked"
    EXPORT_CREATED = "export.created"
    EXPORT_ITEM_POSTED = "export.item_posted"
    EXPORT_ITEM_FAILED = "export.item_failed"
    POSTING_MARKED = "export.posting_marked"
    WEBHOOK_RECEIVED = "integration.webhook_received"


@dataclass(frozen=True, slots=True)
class NewEvent:
    event_type: EventType
    payload: Mapping[str, Any]  # canonicalisable (see ledger.canonical); no secrets
    subject_ids: tuple[str, ...] = ()  # ids the event concerns, for filtering


@dataclass(frozen=True, slots=True)
class EventRecord:
    workspace_id: str
    seq: int  # 1-based, gap-free per workspace
    event_id: str
    event_type: str
    actor_subject: str
    actor_roles: tuple[str, ...]
    occurred_at: datetime
    body: str  # event_body(...) decoded as UTF-8; what the hash covers
    prev_hash: str  # hex
    hash: str  # hex


def event_body(
    *,
    workspace_id: str,
    seq: int,
    event_id: str,
    event: NewEvent,
    actor: Actor,
    occurred_at: datetime,
) -> bytes:
    """The exact bytes an event hash covers (canonical JSON). The database trigger checks that
    the row's columns agree with this body; ``hash = sha256(prev_hash || body)``."""
    return canonical_json(
        {
            "event_id": event_id,
            "event_type": event.event_type.value,
            "workspace_id": workspace_id,
            "seq": seq,
            "actor": {
                "subject": actor.subject,
                "roles": sorted(role.value for role in actor.roles),
            },
            "occurred_at": occurred_at,
            "subject_ids": list(event.subject_ids),
            "payload": event.payload,
        }
    )


@dataclass(frozen=True, slots=True)
class ChainVerification:
    workspace_id: str
    events_checked: int
    head_seq: int
    head_hash: str
    ok: bool
    first_bad_seq: int | None = None
    problem: str | None = None


class EventRepository(Protocol):
    def append(self, event: NewEvent) -> EventRecord:
        """Append one event for the unit of work's workspace and actor.

        Serialised per workspace by a row lock on the chain head; the database re-verifies the
        hash linkage on insert, so a writer that computes a wrong hash fails rather than forks.
        """
        ...

    def list(
        self,
        *,
        after_seq: int = 0,
        limit: int = 100,
        event_type: str | None = None,
        subject_id: str | None = None,
    ) -> Sequence[EventRecord]: ...

    def verify(self) -> ChainVerification:
        """Recompute every hash from the stored bodies, independently of the database trigger."""
        ...


# ============================================================================================
# Workspaces and source data
# ============================================================================================


@dataclass(frozen=True, slots=True)
class WorkspaceRecord:
    workspace_id: str
    name: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class BankAccountRecord:
    account_id: str
    workspace_id: str
    display_name: str
    currency: str
    source_system: SourceSystem
    external_id: str | None  # Plaid account_id, IBAN / account number digest for files
    connection_id: str | None = None


@dataclass(frozen=True, slots=True)
class UpsertSummary:
    created: int = 0
    updated: int = 0  # new version stored (content changed)
    unchanged: int = 0
    removed: int = 0


class SourceRepository(Protocol):
    def ensure_bank_account(
        self,
        *,
        display_name: str,
        currency: str,
        source_system: SourceSystem,
        external_id: str | None,
        connection_id: str | None = None,
    ) -> BankAccountRecord:
        """Find by (source_system, external_id) or create. Idempotent."""
        ...

    def list_bank_accounts(self) -> Sequence[BankAccountRecord]: ...

    def upsert_transactions(self, txns: Sequence[BankTransaction]) -> UpsertSummary:
        """Insert or version transactions. ``version`` is the content hash: an identical version
        is a no-op; a different one appends a version row and updates the current row."""
        ...

    def mark_transactions_removed(self, txn_ids: Sequence[str]) -> UpsertSummary: ...

    def upsert_items(self, items: Sequence[OpenItem]) -> UpsertSummary:
        """``open_amount`` here is the source system's open balance (before approvals)."""
        ...

    def upsert_counterparties(self, counterparties: Sequence[Counterparty]) -> UpsertSummary: ...

    def add_aliases(self, aliases: Sequence[Alias]) -> int:
        """Insert-only; duplicates (same counterparty, text, source) are ignored."""
        ...

    def get_transaction(self, txn_id: str) -> BankTransaction | None: ...

    def get_item(self, item_id: str) -> OpenItem | None:
        """Item with its effective open balance: the source's open balance less approved
        allocations the source does not yet show (``ledger.item_effective_open``)."""
        ...

    def get_counterparty(self, counterparty_id: str) -> Counterparty | None: ...

    def find_item_by_source(
        self,
        system: SourceSystem,
        scope: str,
        external_id: str,
        *,
        external_type: str | None = None,
    ) -> OpenItem | None:
        """Without ``external_type`` the lookup must be unambiguous (``ConflictError``
        otherwise): QuickBooks numbers each entity type separately, so Invoice 12 and Bill 12
        can coexist in one realm."""
        ...

    def close_items(self, item_ids: Sequence[str]) -> UpsertSummary:
        """Record that the source settled or deleted these items without reporting a new
        version: each open item gets a new version with source open balance zero (open
        proposals against it go stale); items already at zero, or unknown, are unchanged."""
        ...

    def list_transactions(
        self,
        *,
        account_id: str | None = None,
        booked_from: date | None = None,
        booked_to: date | None = None,
        unmatched_only: bool = False,
        limit: int = 500,
        offset: int = 0,
    ) -> Sequence[BankTransaction]: ...


# ============================================================================================
# Documents and extraction
# ============================================================================================


@dataclass(frozen=True, slots=True)
class DocumentRecord:
    document_id: str  # sha256 hex of the bytes
    workspace_id: str
    filename: str
    media_type: str
    size_bytes: int
    uploaded_by: str
    uploaded_at: datetime


class ExtractionStatus(StrEnum):
    SUCCEEDED = "succeeded"
    REFUSED = "refused"  # provider declined (e.g. model refusal); never treated as evidence
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class ExtractionRecord:
    extraction_id: str
    document_id: str | None  # None for remittance text that is not a stored document
    # The extraction's input key: what it was computed from and for. Document extractions use
    # ``item_document_extraction_key`` / ``remittance_extraction_key``; remittance text that
    # is not a stored document uses the sha256 of the text itself.
    input_sha256: str
    extractor: str
    extractor_version: str  # model / api version / prompt version
    status: ExtractionStatus
    values: tuple[ExtractedValue, ...]
    remittance_lines: tuple[RemittanceLine, ...]
    validation_notes: tuple[str, ...]  # deterministic validation findings
    created_at: datetime


def item_document_extraction_key(document_id: str, item_id: str) -> str:
    """Input key of an invoice extraction validated against ``item_id``: the SHA-256 of the
    canonical JSON ``{"document_id": ..., "item_id": ...}``. Validation compares the document
    with that one item, so the verdict belongs to the (document, item) pair; the engine input
    accepts item evidence only from extractions carrying the key of that very pair."""
    return sha256_hex(canonical_json({"document_id": document_id, "item_id": item_id}))


def remittance_extraction_key(document_id: str, currency: str) -> str:
    """Input key of a remittance interpretation of a stored document: the SHA-256 of the
    canonical JSON ``{"currency": ..., "document_id": ...}``. Amounts in remittance text are
    read in the currency of the payment it explains, so one document linked to payments in two
    currencies yields two interpretations, and each payment receives only its own."""
    return sha256_hex(canonical_json({"currency": currency, "document_id": document_id}))


class DocumentRepository(Protocol):
    def put(self, *, filename: str, media_type: str, content: bytes) -> DocumentRecord:
        """Content-addressed: storing the same bytes twice returns the existing record."""
        ...

    def get(self, document_id: str) -> DocumentRecord | None: ...

    def content(self, document_id: str) -> bytes: ...

    def link_item(self, document_id: str, item_id: str) -> None: ...

    def link_transaction(self, document_id: str, txn_id: str) -> None: ...

    def record_extraction(self, record: ExtractionRecord, *, txn_id: str | None = None) -> None:
        """``txn_id`` ties a document-less interpretation (remittance text from a bank memo) to
        the transaction it belongs to, so it becomes ``RemittanceEvidence`` for that txn."""
        ...

    def cached_extraction(
        self, input_sha256: str, extractor: str, extractor_version: str
    ) -> ExtractionRecord | None:
        """Re-running an extraction with identical input and extractor returns the stored result;
        this makes runs reproducible even though the extractor itself may not be."""
        ...


# ============================================================================================
# Connections and credentials
# ============================================================================================


class Provider(StrEnum):
    PLAID = "plaid"
    QBO = "qbo"


class ConnectionStatus(StrEnum):
    ACTIVE = "active"
    REAUTHORIZATION_REQUIRED = "reauthorization_required"
    DISCONNECTED = "disconnected"


@dataclass(frozen=True, slots=True)
class ConnectionRecord:
    connection_id: str
    workspace_id: str
    provider: Provider
    external_id: str  # Plaid item_id or QBO realmId
    status: ConnectionStatus
    status_reason: str | None
    created_at: datetime
    display_name: str | None = None
    # Provider records this connection's syncs could not map (``source_rejections``): a
    # warning on the connection, listed by ``ConnectionRepository.list_rejections``.
    rejected_records: int = 0


@dataclass(frozen=True, slots=True)
class SourceRejection:
    """A provider record a sync could not represent. Kept per (connection, external id) so a
    reviewer can act on it; ``details`` carries what the provider sent that identifies the
    record (date, amount text, currency code, description), never credentials."""

    external_id: str
    reason: str
    details: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class SourceRejectionRecord:
    connection_id: str
    provider: Provider
    external_id: str
    reason: str
    details: Mapping[str, Any]
    first_seen_at: datetime
    last_seen_at: datetime


class CredentialKind(StrEnum):
    PLAID_ACCESS_TOKEN = "plaid_access_token"  # noqa: S105 - enum value, not a credential
    QBO_ACCESS_TOKEN = "qbo_access_token"  # noqa: S105
    QBO_REFRESH_TOKEN = "qbo_refresh_token"  # noqa: S105


@dataclass(frozen=True, slots=True)
class CredentialValue:
    """Decrypted credential. Never logged; ``__repr__`` hides the value."""

    kind: CredentialKind
    value: str = field(repr=False)
    expires_at: datetime | None
    version: int


class CredentialHandle(Protocol):
    """A credential row locked FOR UPDATE for the rest of the unit of work.

    Holding the lock serialises refresh-token rotation per connection: a second worker blocks
    until the first commits the rotated token, then reads the new one.
    """

    @property
    def current(self) -> CredentialValue | None: ...

    def replace(self, value: str, expires_at: datetime | None) -> CredentialValue:
        """Encrypt and store a new value (version + 1). Emits CREDENTIAL_ROTATED."""
        ...

    def purge(self) -> bool:
        """Remove the stored secret (ciphertext, nonce and key id; version + 1) and emit
        CREDENTIAL_PURGED, which names the credential but carries no value. ``current`` is
        ``None`` afterwards. Returns False, and does nothing, when no secret is stored."""
        ...


@dataclass(frozen=True, slots=True)
class OAuthState:
    state: str  # random, single use
    provider: Provider
    workspace_id: str
    created_by: str
    expires_at: datetime
    return_to: str | None = None


@dataclass(frozen=True, slots=True)
class AccountMapping:
    """Which accounting-system account a ledger bank account posts deposits/payments to."""

    account_id: str
    connection_id: str
    external_account_id: str  # QBO Account.Id (bank account)
    external_account_name: str


class ConnectionRepository(Protocol):
    def create(
        self, provider: Provider, external_id: str, display_name: str | None
    ) -> ConnectionRecord:
        """Idempotent on (provider, external_id) among connections that are not disconnected:
        returns the live connection of this workspace (ConflictError if another workspace has
        one). A disconnected connection is final; connecting the same provider account again
        creates a new connection, and account mappings of the newest disconnected predecessor
        in this workspace move to it."""
        ...

    def get(self, connection_id: str) -> ConnectionRecord | None: ...

    def find_by_external(self, provider: Provider, external_id: str) -> ConnectionRecord | None:
        """Webhook routing. Searches all workspaces; the caller switches workspace afterwards.
        The live connection when there is one, else the most recently created."""
        ...

    def list(self) -> Sequence[ConnectionRecord]: ...

    def set_status(
        self, connection_id: str, status: ConnectionStatus, reason: str | None
    ) -> ConnectionRecord: ...

    def lock_credential(self, connection_id: str, kind: CredentialKind) -> CredentialHandle: ...

    def get_cursor(self, connection_id: str, stream: str) -> str | None: ...

    def set_cursor(self, connection_id: str, stream: str, cursor: str) -> None: ...

    def create_oauth_state(self, state: OAuthState) -> None: ...

    def consume_oauth_state(self, state: str, now: datetime) -> OAuthState:
        """Single use: deletes the row. Raises NotFound if absent, used or expired."""
        ...

    def map_account(self, mapping: AccountMapping) -> None: ...

    def account_mapping(self, account_id: str) -> AccountMapping | None: ...

    def record_rejections(self, connection_id: str, rejections: Sequence[SourceRejection]) -> int:
        """Upsert by (connection, external id): new rows get ``first_seen_at``, repeats update
        reason, details and ``last_seen_at``. Emits one SOURCE_RECORD_REJECTED event listing
        the newly rejected ids. Returns the number of new rows."""
        ...

    def list_rejections(
        self, connection_id: str, *, limit: int = 200
    ) -> Sequence[SourceRejectionRecord]:
        """Most recently seen first."""
        ...


# ============================================================================================
# Rule sets
# ============================================================================================


@dataclass(frozen=True, slots=True)
class RulesetRecord:
    ruleset_id: str  # name@version#hash12
    name: str
    version: str
    content_hash: str
    source_text: str  # the TOML exactly as registered
    registered_by: str
    registered_at: datetime


class RulesetRepository(Protocol):
    def register(self, source_text: str) -> RulesetRecord:
        """Parse, validate and store. Idempotent on content hash. Rule sets are immutable."""
        ...

    def get(self, ruleset_id: str) -> RulesetRecord | None: ...

    def activate(self, ruleset_id: str) -> None: ...

    def active(self) -> RulesetRecord | None: ...


# ============================================================================================
# Runs
# ============================================================================================


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class RunScope:
    account_ids: tuple[str, ...]  # empty = every bank account in the workspace
    as_of: date
    booked_from: date | None = None
    booked_to: date | None = None


@dataclass(frozen=True, slots=True)
class RunRecord:
    run_id: str
    workspace_id: str
    status: RunStatus
    ruleset_id: str
    scope: RunScope
    mode: str  # PipelineOptions.mode value
    requested_by: str
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    engine_version: str | None = None
    algorithm_version: str | None = None
    input_digest: str | None = None
    output_digest: str | None = None
    stats: Mapping[str, Any] | None = None
    error: str | None = None


class RunRepository(Protocol):
    def create(self, ruleset_id: str, scope: RunScope, mode: str) -> RunRecord: ...

    def get(self, run_id: str) -> RunRecord | None: ...

    def list(self, *, limit: int = 50, offset: int = 0) -> Sequence[RunRecord]: ...

    def mark_running(self, run_id: str, fence: int) -> RunRecord: ...

    def load_engine_input(self, scope: RunScope) -> EngineInput:
        """Build the engine input from current source state: posted and pending transactions in
        scope that have no approved allocation, items with effective open balance > 0,
        counterparties, aliases, validated remittance/document evidence, period locks."""
        ...

    def store_input_snapshot(self, run_id: str, engine_input: EngineInput) -> str:
        """Store canonical JSON of the input; returns its digest."""
        ...

    def input_snapshot(self, run_id: str) -> EngineInput: ...

    def persist_result(self, run_id: str, result: RunResult, fence: int) -> RunRecord:
        """Store proposals and exceptions and mark the run succeeded.

        ``fence`` must equal the job's current fence (checked under the job row lock); a
        worker whose lease was taken over gets ``FencingError`` and writes nothing. Open
        proposals of earlier runs for the same transactions become SUPERSEDED.
        """
        ...

    def mark_failed(self, run_id: str, error: str, fence: int) -> RunRecord: ...


# ============================================================================================
# Review: proposals, decisions, exceptions
# ============================================================================================


class ProposalState(StrEnum):
    OPEN = "open"
    PARTIALLY_APPROVED = "partially_approved"  # first of two required approvals recorded
    APPROVED = "approved"  # allocations applied; effective open balances reduced
    REJECTED = "rejected"
    STALE = "stale"  # source data changed since the run; cannot be approved
    SUPERSEDED = "superseded"  # a later run produced a proposal for the same transaction
    EXPORTED = "exported"  # included in an export (file or API) awaiting posting
    POSTED = "posted"  # confirmed posted in the accounting system


# Allowed transitions. Enforced by ``check_transition`` in the store and by a database trigger.
PROPOSAL_TRANSITIONS: Final[Mapping[ProposalState, frozenset[ProposalState]]] = {
    ProposalState.OPEN: frozenset(
        {
            ProposalState.PARTIALLY_APPROVED,
            ProposalState.APPROVED,
            ProposalState.REJECTED,
            ProposalState.STALE,
            ProposalState.SUPERSEDED,
        }
    ),
    ProposalState.PARTIALLY_APPROVED: frozenset(
        {ProposalState.APPROVED, ProposalState.REJECTED, ProposalState.STALE}
    ),
    ProposalState.APPROVED: frozenset({ProposalState.EXPORTED, ProposalState.POSTED}),
    ProposalState.EXPORTED: frozenset({ProposalState.POSTED, ProposalState.APPROVED}),
    ProposalState.REJECTED: frozenset(),
    ProposalState.STALE: frozenset(),
    ProposalState.SUPERSEDED: frozenset(),
    ProposalState.POSTED: frozenset(),
}


def check_transition(current: ProposalState, target: ProposalState) -> None:
    if target not in PROPOSAL_TRANSITIONS[current]:
        raise ConflictError(f"proposal cannot move from {current.value} to {target.value}")


def requires_two_approvals(proposal: Proposal, rules: ApprovalRules) -> bool:
    """Four-eyes rule, decided when a proposal is stored. A currency without a configured
    threshold always needs two approvals (fail safe)."""
    threshold = rules.four_eyes_threshold.get(proposal.txn_amount.currency)
    if threshold is None:
        return True
    if abs(proposal.txn_amount) >= Money.from_decimal(threshold, proposal.txn_amount.currency):
        return True
    return rules.four_eyes_for_writeoffs and any(
        a.kind is AdjustmentKind.SHORT_PAY_WRITEOFF for a in proposal.adjustments
    )


class DecisionKind(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


@dataclass(frozen=True, slots=True)
class DecisionRecord:
    decision_id: str
    proposal_uuid: str
    kind: DecisionKind
    stage: int  # 1 or 2 (second approver under four-eyes)
    actor_subject: str
    reason: str | None
    decided_at: datetime


@dataclass(frozen=True, slots=True)
class ProposalRecord:
    proposal_uuid: str  # storage identity
    run_id: str
    proposal: Proposal  # engine output, immutable
    state: ProposalState
    requires_two_approvals: bool
    created_at: datetime
    decisions: tuple[DecisionRecord, ...] = ()
    manual: bool = False  # created by a human via manual match, not by the engine


class ExceptionState(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"
    SUPERSEDED = "superseded"


class ExceptionResolution(StrEnum):
    MATCHED_MANUALLY = "matched_manually"
    NOT_A_MATCH = "not_a_match"  # e.g. owner transfer, payroll: no open item expected
    DUPLICATE_CONFIRMED = "duplicate_confirmed"
    DUPLICATE_DISMISSED = "duplicate_dismissed"
    DEFERRED = "deferred"


@dataclass(frozen=True, slots=True)
class ExceptionRecord:
    exception_uuid: str
    run_id: str
    case: ExceptionCase
    state: ExceptionState
    created_at: datetime
    resolution: ExceptionResolution | None = None
    resolved_by: str | None = None
    resolution_note: str | None = None


@dataclass(frozen=True, slots=True)
class LockedProposal:
    """A proposal locked FOR UPDATE together with the rows its approval depends on."""

    record: ProposalRecord
    current_txn: BankTransaction | None  # current version; None if removed at source
    current_items: Mapping[str, OpenItem]  # item_id -> current version, effective open balance
    txn_already_allocated: bool  # an approved allocation exists for this transaction
    period_locks: tuple[PeriodLock, ...]


@dataclass(frozen=True, slots=True)
class ProposalFilter:
    run_id: str | None = None
    states: tuple[ProposalState, ...] = (ProposalState.OPEN, ProposalState.PARTIALLY_APPROVED)
    account_id: str | None = None
    min_score_millibits: int | None = None
    limit: int = 100
    offset: int = 0


class ReviewRepository(Protocol):
    def list_proposals(self, flt: ProposalFilter) -> Sequence[ProposalRecord]: ...

    def get_proposal(self, proposal_uuid: str) -> ProposalRecord | None: ...

    def lock_for_decision(self, proposal_uuid: str) -> LockedProposal:
        """Locks the proposal row, the transaction row and the item rows (in id order, to avoid
        deadlocks) so concurrent approvals of overlapping proposals serialise."""
        ...

    def record_decision(
        self,
        proposal_uuid: str,
        kind: DecisionKind,
        stage: int,
        reason: str | None,
        new_state: ProposalState,
    ) -> ProposalRecord:
        """Insert-only decision row; the database rejects a second approval by the same actor."""
        ...

    def apply_allocations(self, proposal_uuid: str) -> None:
        """Write applied allocations for an APPROVED proposal. Database constraints reject a
        second allocation of the same transaction and allocations beyond an item's open
        balance."""
        ...

    def mark_stale(self, proposal_uuid: str, reason: str) -> None: ...

    def create_manual_proposal(
        self, proposal: Proposal, requires_two_approvals: bool
    ) -> ProposalRecord:
        """A human-built match; enters review as OPEN like any engine proposal."""
        ...

    def list_exceptions(
        self,
        *,
        run_id: str | None = None,
        state: ExceptionState | None = ExceptionState.OPEN,
        limit: int = 100,
        offset: int = 0,
    ) -> Sequence[ExceptionRecord]: ...

    def get_exception(self, exception_uuid: str) -> ExceptionRecord | None: ...

    def resolve_exception(
        self, exception_uuid: str, resolution: ExceptionResolution, note: str | None
    ) -> ExceptionRecord: ...

    def lock_period(self, lock: PeriodLock) -> None: ...

    def period_locks(self) -> Sequence[PeriodLock]: ...


# ============================================================================================
# Exports and posting
# ============================================================================================


class ExportKind(StrEnum):
    FILE = "file"  # CSV/JSON package for import into the accounting system by a human
    QBO_API = "qbo_api"  # posted through the QuickBooks API (write-back enabled only)


class ExportItemStatus(StrEnum):
    PENDING = "pending"
    POSTED = "posted"
    FAILED = "failed"
    STALE = "stale"  # target changed (SyncToken / balance) since approval; needs review


@dataclass(frozen=True, slots=True)
class ExportItemRecord:
    export_id: str
    proposal_uuid: str
    idempotency_key: str  # QBO requestid; unique, stable across retries
    status: ExportItemStatus
    external_ref: str | None = None  # created QBO Payment/BillPayment id
    error: str | None = None
    attempts: int = 0


@dataclass(frozen=True, slots=True)
class ExportRecord:
    export_id: str
    workspace_id: str
    kind: ExportKind
    created_by: str
    created_at: datetime
    items: tuple[ExportItemRecord, ...]


def export_idempotency_key(proposal_uuid: str, kind: ExportKind, attempt: int = 0) -> str:
    """Stable per (proposal, export kind, attempt); sent to QuickBooks as ``requestid``
    (<= 50 chars). ``attempt`` counts earlier export items of the same proposal and kind that
    ended FAILED or STALE: retries of one item reuse its key (QuickBooks dedupes them), while a
    fresh export after a failed or stale one is a new request. Attempt 0 keeps the original
    derivation."""
    if attempt < 0:
        raise ValueError("attempt must be >= 0")
    basis = f"{proposal_uuid}|{kind.value}" + (f"|{attempt}" if attempt else "")
    return "ldg-" + sha256_hex(basis.encode())[:40]


class ExportRepository(Protocol):
    def create(self, kind: ExportKind, proposal_uuids: Sequence[str]) -> ExportRecord:
        """Moves each proposal APPROVED -> EXPORTED; idempotency keys derive from
        (proposal_uuid, kind, attempt) (``export_idempotency_key``) so an export of the same
        proposal never posts twice, and a re-export after a FAILED or STALE item gets a new key."""
        ...

    def get(self, export_id: str) -> ExportRecord | None: ...

    def list(self, *, limit: int = 50, offset: int = 0) -> Sequence[ExportRecord]:
        """Exports of the workspace, newest first."""
        ...

    def lock_item(self, export_id: str, proposal_uuid: str) -> ExportItemRecord: ...

    def mark_item(
        self,
        export_id: str,
        proposal_uuid: str,
        status: ExportItemStatus,
        *,
        external_ref: str | None = None,
        error: str | None = None,
    ) -> ExportItemRecord:
        """POSTED moves the proposal to POSTED and records a posting mark."""
        ...

    def mark_posted_manually(self, proposal_uuid: str, note: str | None) -> None:
        """Human confirmation that an exported file was imported into the accounting system."""
        ...


# ============================================================================================
# Jobs
# ============================================================================================


class JobKind(StrEnum):
    # Payload ``{"run_id": ...}``; the fence passed to RunRepository.mark_running /
    # persist_result / mark_failed is this job's lease fence (the store locates the run's job
    # through ``payload->>'run_id'``).
    RUN_RECONCILIATION = "run_reconciliation"
    # Payload ``{"connection_id": ...}``. One drain of the bank feed, or one snapshot of the
    # company, per job.
    SYNC_PLAID = "sync_plaid"
    SYNC_QBO = "sync_qbo"
    # Payload ``{"document_id": ..., "item_id": ...}``; the result is recorded under
    # ``item_document_extraction_key(document_id, item_id)``.
    EXTRACT_DOCUMENT = "extract_document"
    # Payload ``{"document_id": ..., "txn_id": ..., "currency": ...}``; the result is recorded
    # under ``remittance_extraction_key(document_id, currency)``.
    INTERPRET_REMITTANCE = "interpret_remittance"
    # Payload ``{"export_id": ..., "proposal_uuid": ...}``: one export item, written back by
    # its idempotency key. The handler records the item's outcome and completes (or fails) the
    # job under its lease fence in one unit of work, so a worker that lost its lease has its
    # outcome rolled back. If the final attempt is lost, leasing marks the still-pending item
    # failed (``ledger.store.repositories.job_expiry``).
    POST_EXPORT = "post_export"


class JobStatus(StrEnum):
    QUEUED = "queued"
    LEASED = "leased"
    SUCCEEDED = "succeeded"
    FAILED = "failed"  # attempts exhausted or non-retryable


@dataclass(frozen=True, slots=True)
class JobRecord:
    job_id: str
    workspace_id: str
    kind: JobKind
    payload: Mapping[str, Any]
    status: JobStatus
    attempts: int
    max_attempts: int
    run_after: datetime
    dedupe_key: str | None = None
    lease_owner: str | None = None
    lease_expires_at: datetime | None = None
    fence: int = 0
    last_error: str | None = None


@dataclass(frozen=True, slots=True)
class Lease:
    job: JobRecord
    fence: int  # incremented on every lease; required for result writes
    expires_at: datetime


class JobRepository(Protocol):
    """Jobs are workspace-scoped; ``lease`` is the one cross-workspace call (on a system UoW)."""

    def enqueue(
        self,
        kind: JobKind,
        payload: Mapping[str, Any],
        *,
        dedupe_key: str | None = None,
        max_attempts: int = 5,
        run_after: datetime | None = None,
    ) -> JobRecord:
        """With ``dedupe_key``, returns the existing QUEUED/LEASED job instead of adding one."""
        ...

    def lease(self, owner: str, kinds: Sequence[JobKind], lease_seconds: int) -> Lease | None:
        """``FOR UPDATE SKIP LOCKED`` on the oldest runnable job of ``kinds``: queued and due,
        or leased with an expired lease and attempts left. Increments attempts and fence, so a
        worker whose lease expired is fenced out of every later write.

        Before picking, jobs whose final attempt's lease expired (no attempts left) are failed,
        together with the domain object that attempt left in an intermediate state: a running
        run becomes failed, a pending export item failed. A worker that died on its last try
        thus leaves nothing stuck; see ``ledger.store.repositories.job_expiry``."""
        ...

    def heartbeat(self, job_id: str, fence: int, lease_seconds: int) -> datetime:
        """Extend the lease; raises FencingError if the lease was lost."""
        ...

    def assert_fence(self, job_id: str, fence: int) -> None:
        """Lock the job row and raise FencingError unless ``fence`` is current."""
        ...

    def complete(self, job_id: str, fence: int) -> None: ...

    def fail(self, job_id: str, fence: int, error: str, *, retryable: bool) -> JobRecord:
        """Retryable failures re-queue with exponential backoff until max_attempts."""
        ...


# ============================================================================================
# Unit of work and store
# ============================================================================================


class UnitOfWork(Protocol):
    workspace_id: str
    actor: Actor
    events: EventRepository
    sources: SourceRepository
    documents: DocumentRepository
    connections: ConnectionRepository
    rulesets: RulesetRepository
    runs: RunRepository
    reviews: ReviewRepository
    exports: ExportRepository
    jobs: JobRepository


class Store(Protocol):
    def unit_of_work(self, workspace_id: str, actor: Actor) -> AbstractContextManager[UnitOfWork]:
        """Open a transaction scoped to ``workspace_id``. Raises NotFound for unknown workspaces."""
        ...

    def system_unit_of_work(self) -> AbstractContextManager[UnitOfWork]:
        """Workspace-less transaction for job leasing and webhook routing only."""
        ...

    def create_workspace(self, name: str, actor: Actor) -> WorkspaceRecord: ...

    def list_workspaces(self) -> Sequence[WorkspaceRecord]: ...

    def migrate(self) -> Sequence[str]:
        """Apply pending migrations (advisory-locked); returns the names applied."""
        ...

    def ping(self) -> Literal[True]: ...
