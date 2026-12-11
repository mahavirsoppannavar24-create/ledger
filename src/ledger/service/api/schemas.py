"""Request and response models of the JSON API.

Money is always ``{currency, minor, display}`` in responses: ``minor`` is the exact integer
amount in minor units (the value to compute with), ``display`` a formatted rendering for people.
Requests carry money as ``{currency, minor}``. Engine records (proposal bodies, explanations,
exception cases) are returned as JSON objects produced by ``plain`` from the domain records, with
the same money rendering; their shape is the domain record's.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ledger.app.documents import DocumentUpload
from ledger.app.imports import ItemsImportResult, StatementImportResult
from ledger.app.review import ApprovalOutcome
from ledger.app.runs import RederiveOutcome, RunResultView
from ledger.app.webhooks import WebhookOutcome
from ledger.config.settings import Capability
from ledger.contracts.engine import MatchMode
from ledger.contracts.store import (
    AccountMapping,
    BankAccountRecord,
    ChainVerification,
    ConnectionRecord,
    DecisionRecord,
    DocumentRecord,
    EventRecord,
    ExceptionRecord,
    ExceptionResolution,
    ExportKind,
    ExportRecord,
    JobRecord,
    ProposalRecord,
    RulesetRecord,
    RunRecord,
    SourceRejectionRecord,
    UpsertSummary,
    WorkspaceRecord,
)
from ledger.domain import BankTransaction, PeriodLock
from ledger.errors import MoneyError
from ledger.money import Money

# ============================================================================================
# Conversion
# ============================================================================================


class MoneyOut(BaseModel):
    currency: str = Field(description="ISO 4217 code.")
    minor: int = Field(description="Exact amount in minor units (signed where meaningful).")
    display: str = Field(description="Formatted amount, for display only.")


def money_out(value: Money) -> MoneyOut:
    try:
        display = value.format()
    except MoneyError:
        display = f"{value.minor} {value.currency} (minor units)"
    return MoneyOut(currency=value.currency, minor=value.minor, display=display)


def plain(value: Any) -> Any:
    """JSON-compatible rendering of domain and store records."""
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, Money):
        return money_out(value).model_dump()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, frozenset | set):
        return sorted(plain(v) for v in value)
    if isinstance(value, list | tuple):
        return [plain(v) for v in value]
    return str(value)


class MoneyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    currency: str = Field(min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")
    minor: int

    def to_money(self) -> Money:
        return Money(self.minor, self.currency)


# ============================================================================================
# Service
# ============================================================================================


class HealthOut(BaseModel):
    status: str
    version: str


class ReadyOut(BaseModel):
    status: str
    database: str
    reason: str | None = None


class CapabilityOut(BaseModel):
    name: str
    available: bool
    reason: str | None = None

    @classmethod
    def of(cls, c: Capability) -> CapabilityOut:
        return cls(name=c.name, available=c.available, reason=c.reason)


class CapabilitiesOut(BaseModel):
    capabilities: list[CapabilityOut]


class WhoAmIOut(BaseModel):
    subject: str
    roles: list[str]
    display_name: str | None = None


# ============================================================================================
# Workspaces and rule sets
# ============================================================================================


class WorkspaceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)


class WorkspaceOut(BaseModel):
    workspace_id: str
    name: str
    created_at: datetime

    @classmethod
    def of(cls, r: WorkspaceRecord) -> WorkspaceOut:
        return cls(workspace_id=r.workspace_id, name=r.name, created_at=r.created_at)


class RulesetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_text: str = Field(min_length=1, description="The rule set TOML.")
    activate: bool = False


class RulesetOut(BaseModel):
    ruleset_id: str
    name: str
    version: str
    content_hash: str
    registered_by: str
    registered_at: datetime
    source_text: str | None = None

    @classmethod
    def of(cls, r: RulesetRecord, *, with_source: bool = False) -> RulesetOut:
        return cls(
            ruleset_id=r.ruleset_id,
            name=r.name,
            version=r.version,
            content_hash=r.content_hash,
            registered_by=r.registered_by,
            registered_at=r.registered_at,
            source_text=r.source_text if with_source else None,
        )


class ActivateRulesetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ruleset_id: str = Field(min_length=1)


# ============================================================================================
# Sources
# ============================================================================================


class UpsertSummaryOut(BaseModel):
    created: int
    updated: int
    unchanged: int
    removed: int

    @classmethod
    def of(cls, s: UpsertSummary) -> UpsertSummaryOut:
        return cls(created=s.created, updated=s.updated, unchanged=s.unchanged, removed=s.removed)


class BankAccountOut(BaseModel):
    account_id: str
    display_name: str
    currency: str
    source_system: str
    external_id: str | None
    connection_id: str | None

    @classmethod
    def of(cls, r: BankAccountRecord) -> BankAccountOut:
        return cls(
            account_id=r.account_id,
            display_name=r.display_name,
            currency=r.currency,
            source_system=r.source_system.value,
            external_id=r.external_id,
            connection_id=r.connection_id,
        )


class StatementImportOut(BaseModel):
    account: BankAccountOut
    format: str
    summary: UpsertSummaryOut
    transactions: int
    period_start: date | None
    period_end: date | None
    content_sha256: str
    warnings: list[str]

    @classmethod
    def of(cls, r: StatementImportResult) -> StatementImportOut:
        return cls(
            account=BankAccountOut.of(r.account),
            format=r.format.value,
            summary=UpsertSummaryOut.of(r.summary),
            transactions=r.transactions,
            period_start=r.period_start,
            period_end=r.period_end,
            content_sha256=r.content_sha256,
            warnings=list(r.warnings),
        )


class ItemsImportOut(BaseModel):
    profile: str
    items: UpsertSummaryOut
    counterparties: UpsertSummaryOut
    content_sha256: str
    warnings: list[str]

    @classmethod
    def of(cls, r: ItemsImportResult) -> ItemsImportOut:
        return cls(
            profile=r.profile,
            items=UpsertSummaryOut.of(r.items),
            counterparties=UpsertSummaryOut.of(r.counterparties),
            content_sha256=r.content_sha256,
            warnings=list(r.warnings),
        )


class TransactionOut(BaseModel):
    txn_id: str
    account_id: str
    status: str
    booked_date: date
    value_date: date | None
    amount: MoneyOut
    description: str
    counterparty_name: str | None
    reference: str | None
    version: str
    source: dict[str, Any]

    @classmethod
    def of(cls, t: BankTransaction) -> TransactionOut:
        return cls(
            txn_id=t.txn_id,
            account_id=t.account_id,
            status=t.status.value,
            booked_date=t.booked_date,
            value_date=t.value_date,
            amount=money_out(t.amount),
            description=t.description,
            counterparty_name=t.counterparty_name,
            reference=t.reference,
            version=t.version,
            source=plain(t.source),
        )


# ============================================================================================
# Runs
# ============================================================================================


class RunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_ids: list[str] = Field(default_factory=list, max_length=500)
    as_of: date | None = None
    booked_from: date | None = None
    booked_to: date | None = None
    mode: MatchMode = MatchMode.FULL


class JobOut(BaseModel):
    job_id: str
    kind: str
    status: str
    attempts: int
    max_attempts: int
    run_after: datetime
    last_error: str | None

    @classmethod
    def of(cls, j: JobRecord) -> JobOut:
        return cls(
            job_id=j.job_id,
            kind=j.kind.value,
            status=j.status.value,
            attempts=j.attempts,
            max_attempts=j.max_attempts,
            run_after=j.run_after,
            last_error=j.last_error,
        )


class RunOut(BaseModel):
    run_id: str
    status: str
    ruleset_id: str
    scope: dict[str, Any]
    mode: str
    requested_by: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    engine_version: str | None
    algorithm_version: str | None
    input_digest: str | None
    output_digest: str | None
    stats: dict[str, Any] | None
    error: str | None

    @classmethod
    def of(cls, r: RunRecord) -> RunOut:
        return cls(
            run_id=r.run_id,
            status=r.status.value,
            ruleset_id=r.ruleset_id,
            scope=plain(r.scope),
            mode=r.mode,
            requested_by=r.requested_by,
            created_at=r.created_at,
            started_at=r.started_at,
            finished_at=r.finished_at,
            engine_version=r.engine_version,
            algorithm_version=r.algorithm_version,
            input_digest=r.input_digest,
            output_digest=r.output_digest,
            stats=plain(r.stats) if r.stats is not None else None,
            error=r.error,
        )


class DecisionOut(BaseModel):
    decision_id: str
    kind: str
    stage: int
    actor_subject: str
    reason: str | None
    decided_at: datetime

    @classmethod
    def of(cls, d: DecisionRecord) -> DecisionOut:
        return cls(
            decision_id=d.decision_id,
            kind=d.kind.value,
            stage=d.stage,
            actor_subject=d.actor_subject,
            reason=d.reason,
            decided_at=d.decided_at,
        )


class ProposalOut(BaseModel):
    proposal_uuid: str
    run_id: str | None
    state: str
    manual: bool
    requires_two_approvals: bool
    created_at: datetime
    decisions: list[DecisionOut]
    proposal: dict[str, Any] = Field(description="The engine proposal (immutable).")

    @classmethod
    def of(cls, r: ProposalRecord) -> ProposalOut:
        return cls(
            proposal_uuid=r.proposal_uuid,
            run_id=r.run_id or None,
            state=r.state.value,
            manual=r.manual,
            requires_two_approvals=r.requires_two_approvals,
            created_at=r.created_at,
            decisions=[DecisionOut.of(d) for d in r.decisions],
            proposal=plain(r.proposal),
        )


class ExceptionOut(BaseModel):
    exception_uuid: str
    run_id: str
    state: str
    created_at: datetime
    resolution: str | None
    resolved_by: str | None
    resolution_note: str | None
    case: dict[str, Any] = Field(description="The engine exception case.")

    @classmethod
    def of(cls, r: ExceptionRecord) -> ExceptionOut:
        return cls(
            exception_uuid=r.exception_uuid,
            run_id=r.run_id,
            state=r.state.value,
            created_at=r.created_at,
            resolution=r.resolution.value if r.resolution is not None else None,
            resolved_by=r.resolved_by,
            resolution_note=r.resolution_note,
            case=plain(r.case),
        )


class RunResultOut(BaseModel):
    run: RunOut
    proposals: list[ProposalOut]
    exceptions: list[ExceptionOut]

    @classmethod
    def of(cls, v: RunResultView) -> RunResultOut:
        return cls(
            run=RunOut.of(v.run),
            proposals=[ProposalOut.of(p) for p in v.proposals],
            exceptions=[ExceptionOut.of(e) for e in v.exceptions],
        )


class RederiveOut(BaseModel):
    run_id: str
    mode: str
    reproduced: bool
    input_matches: bool
    input_digest_expected: str
    input_digest_actual: str
    ruleset_id_expected: str
    ruleset_id_actual: str
    engine_version_expected: str
    engine_version_actual: str
    algorithm_version_expected: str
    algorithm_version_actual: str
    output_digest_expected: str
    output_digest_actual: str
    notes: list[str]
    diff: dict[str, Any]

    @classmethod
    def of(cls, o: RederiveOutcome) -> RederiveOut:
        r = o.report
        return cls(
            run_id=o.run_id,
            mode=o.mode,
            reproduced=r.reproduced,
            input_matches=r.input_matches,
            input_digest_expected=r.input_digest_expected,
            input_digest_actual=r.input_digest_actual,
            ruleset_id_expected=r.ruleset_id_expected,
            ruleset_id_actual=r.ruleset_id_actual,
            engine_version_expected=r.engine_version_expected,
            engine_version_actual=r.engine_version_actual,
            algorithm_version_expected=r.algorithm_version_expected,
            algorithm_version_actual=r.algorithm_version_actual,
            output_digest_expected=r.output_digest_expected,
            output_digest_actual=r.output_digest_actual,
            notes=list(r.notes),
            diff=plain(r.diff),
        )


# ============================================================================================
# Review
# ============================================================================================


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = Field(default=None, max_length=2000)


class RejectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=2000)


class ApprovalOut(BaseModel):
    proposal: ProposalOut
    stage: int
    final: bool
    learned_alias: dict[str, Any] | None

    @classmethod
    def of(cls, o: ApprovalOutcome) -> ApprovalOut:
        return cls(
            proposal=ProposalOut.of(o.record),
            stage=o.stage,
            final=o.final,
            learned_alias=plain(o.learned_alias) if o.learned_alias is not None else None,
        )


class ManualAllocationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: str = Field(min_length=1)
    amount: MoneyIn


class ManualAdjustmentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rule_id: str = Field(min_length=1)
    amount: MoneyIn
    item_id: str | None = None


class ManualMatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    txn_id: str = Field(min_length=1)
    allocations: list[ManualAllocationIn] = Field(min_length=1, max_length=100)
    adjustments: list[ManualAdjustmentIn] = Field(default_factory=list, max_length=10)
    note: str | None = Field(default=None, max_length=2000)
    exception_uuid: str | None = None


class ResolveExceptionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    resolution: ExceptionResolution
    note: str | None = Field(default=None, max_length=2000)


class PeriodLockIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    locked_through: date
    account_id: str | None = None


class PeriodLockOut(BaseModel):
    locked_through: date
    account_id: str | None

    @classmethod
    def of(cls, p: PeriodLock) -> PeriodLockOut:
        return cls(locked_through=p.locked_through, account_id=p.account_id)


# ============================================================================================
# Exports
# ============================================================================================


class ExportIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: ExportKind
    proposal_uuids: list[str] = Field(min_length=1, max_length=1000)


class MarkPostedIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str | None = Field(default=None, max_length=2000)


class ExportItemOut(BaseModel):
    proposal_uuid: str
    idempotency_key: str
    status: str
    external_ref: str | None
    error: str | None
    attempts: int


class ExportOut(BaseModel):
    export_id: str
    kind: str
    created_by: str
    created_at: datetime
    items: list[ExportItemOut]

    @classmethod
    def of(cls, r: ExportRecord) -> ExportOut:
        return cls(
            export_id=r.export_id,
            kind=r.kind.value,
            created_by=r.created_by,
            created_at=r.created_at,
            items=[
                ExportItemOut(
                    proposal_uuid=i.proposal_uuid,
                    idempotency_key=i.idempotency_key,
                    status=i.status.value,
                    external_ref=i.external_ref,
                    error=i.error,
                    attempts=i.attempts,
                )
                for i in r.items
            ],
        )


# ============================================================================================
# Documents
# ============================================================================================


class DocumentOut(BaseModel):
    document_id: str
    filename: str
    media_type: str
    size_bytes: int
    uploaded_by: str
    uploaded_at: datetime

    @classmethod
    def of(cls, d: DocumentRecord) -> DocumentOut:
        return cls(
            document_id=d.document_id,
            filename=d.filename,
            media_type=d.media_type,
            size_bytes=d.size_bytes,
            uploaded_by=d.uploaded_by,
            uploaded_at=d.uploaded_at,
        )


class ExtractionPlanOut(BaseModel):
    status: str = Field(description="queued | unavailable | not_applicable")
    reason: str | None
    job_id: str | None


class DocumentUploadOut(BaseModel):
    document: DocumentOut
    extraction: ExtractionPlanOut

    @classmethod
    def of(cls, u: DocumentUpload) -> DocumentUploadOut:
        return cls(
            document=DocumentOut.of(u.document),
            extraction=ExtractionPlanOut(
                status=u.extraction.status,
                reason=u.extraction.reason,
                job_id=u.extraction.job_id,
            ),
        )


class DocumentLinkIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: str | None = None
    txn_id: str | None = None


class RemittanceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    txn_id: str = Field(min_length=1)
    text: str = Field(min_length=1, max_length=20_000)


# ============================================================================================
# Connections
# ============================================================================================


class ConnectionOut(BaseModel):
    connection_id: str
    provider: str
    external_id: str
    status: str
    status_reason: str | None
    display_name: str | None
    created_at: datetime
    rejected_records: int = Field(
        description="Provider records this connection's syncs could not import; listed at "
        "GET .../connections/{connection_id}/rejections."
    )

    @classmethod
    def of(cls, r: ConnectionRecord) -> ConnectionOut:
        return cls(
            connection_id=r.connection_id,
            provider=r.provider.value,
            external_id=r.external_id,
            status=r.status.value,
            status_reason=r.status_reason,
            display_name=r.display_name,
            created_at=r.created_at,
            rejected_records=r.rejected_records,
        )


class SourceRejectionOut(BaseModel):
    external_id: str
    reason: str
    details: dict[str, str | int | None]
    first_seen_at: datetime
    last_seen_at: datetime

    @classmethod
    def of(cls, r: SourceRejectionRecord) -> SourceRejectionOut:
        return cls(
            external_id=r.external_id,
            reason=r.reason,
            details={k: v for k, v in r.details.items() if isinstance(v, str | int) or v is None},
            first_seen_at=r.first_seen_at,
            last_seen_at=r.last_seen_at,
        )


class ConnectionSetupOut(BaseModel):
    connection: ConnectionOut
    sync_job: JobOut


class LinkTokenOut(BaseModel):
    link_token: str
    expiration: datetime


class PlaidExchangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_token: str = Field(min_length=1, max_length=500)
    display_name: str | None = Field(default=None, max_length=200)


class QboStartIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    return_to: str | None = Field(default=None, max_length=500)


class QboStartOut(BaseModel):
    authorization_url: str
    expires_at: datetime


class QboCallbackOut(BaseModel):
    connection: ConnectionOut
    sync_job: JobOut
    return_to: str | None


class AccountMappingIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1)
    external_account_id: str = Field(min_length=1, max_length=64)
    external_account_name: str = Field(min_length=1, max_length=200)


class AccountMappingOut(BaseModel):
    account_id: str
    connection_id: str
    external_account_id: str
    external_account_name: str

    @classmethod
    def of(cls, m: AccountMapping) -> AccountMappingOut:
        return cls(
            account_id=m.account_id,
            connection_id=m.connection_id,
            external_account_id=m.external_account_id,
            external_account_name=m.external_account_name,
        )


class QboAccountsOut(BaseModel):
    accounts: list[dict[str, Any]]


class WebhookOut(BaseModel):
    provider: str
    routed_connections: list[str]
    jobs: list[str]
    ignored: list[str]

    @classmethod
    def of(cls, o: WebhookOutcome) -> WebhookOut:
        return cls(
            provider=o.provider,
            routed_connections=list(o.routed_connections),
            jobs=list(o.jobs),
            ignored=list(o.ignored),
        )


# ============================================================================================
# Audit
# ============================================================================================


class EventOut(BaseModel):
    seq: int
    event_id: str
    event_type: str
    actor_subject: str
    actor_roles: list[str]
    occurred_at: datetime
    body: str = Field(description="The canonical event body the hash chain covers.")
    prev_hash: str
    hash: str

    @classmethod
    def of(cls, e: EventRecord) -> EventOut:
        return cls(
            seq=e.seq,
            event_id=e.event_id,
            event_type=e.event_type,
            actor_subject=e.actor_subject,
            actor_roles=list(e.actor_roles),
            occurred_at=e.occurred_at,
            body=e.body,
            prev_hash=e.prev_hash,
            hash=e.hash,
        )


class ChainVerificationOut(BaseModel):
    ok: bool
    events_checked: int
    head_seq: int
    head_hash: str
    first_bad_seq: int | None
    problem: str | None

    @classmethod
    def of(cls, v: ChainVerification) -> ChainVerificationOut:
        return cls(
            ok=v.ok,
            events_checked=v.events_checked,
            head_seq=v.head_seq,
            head_hash=v.head_hash,
            first_bad_seq=v.first_bad_seq,
            problem=v.problem,
        )
