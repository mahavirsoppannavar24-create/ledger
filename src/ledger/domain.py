"""Domain model shared by the engine, ingest, integrations, store and service.

All types are immutable. Money is ``ledger.money.Money`` (integer minor units). Identifiers are
strings: source-derived ids are stable across imports; engine-produced ids are content-derived
(``ledger.canonical.content_id``) so identical inputs yield identical identifiers.

Sign conventions (the single most common source of reconciliation bugs, so fixed here):

* ``BankTransaction.amount`` is signed from the business's point of view: positive = money
  into the account (inflow), negative = money out (outflow). Adapters whose provider uses the
  opposite convention (Plaid: positive = outflow) negate at the boundary.
* ``OpenItem.total`` and ``OpenItem.open_amount`` are positive magnitudes. ``direction`` says
  whether the item expects an inflow (receivable) or an outflow (payable). Credit notes are
  items whose ``kind.is_credit`` is true; they reduce what a payment must cover.
* Allocation and adjustment amounts are positive magnitudes; ``adjustment_sign`` gives each
  adjustment's signed contribution to the reconciliation identity.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Final

from ledger.money import Money

# ============================================================================================
# Enumerations
# ============================================================================================


class SourceSystem(StrEnum):
    FILE = "file"
    PLAID = "plaid"
    QBO = "qbo"
    MANUAL = "manual"


class TxnStatus(StrEnum):
    PENDING = "pending"
    POSTED = "posted"
    REMOVED = "removed"


class Direction(StrEnum):
    """Which way money is expected to move to settle an item."""

    RECEIVABLE = "receivable"  # settled by an inflow
    PAYABLE = "payable"  # settled by an outflow

    @staticmethod
    def of_amount(amount: Money) -> Direction:
        """Direction an item must have to be settled by a bank amount of this sign."""
        if amount.minor == 0:
            raise ValueError("zero amounts have no direction")
        return Direction.RECEIVABLE if amount.minor > 0 else Direction.PAYABLE


class ItemKind(StrEnum):
    INVOICE = "invoice"
    BILL = "bill"
    RENT_CHARGE = "rent_charge"
    CREDIT_MEMO = "credit_memo"  # receivable-side credit
    VENDOR_CREDIT = "vendor_credit"  # payable-side credit
    OTHER = "other"

    @property
    def is_credit(self) -> bool:
        return self in (ItemKind.CREDIT_MEMO, ItemKind.VENDOR_CREDIT)


class CounterpartyRole(StrEnum):
    CUSTOMER = "customer"
    VENDOR = "vendor"
    BOTH = "both"


class AliasSource(StrEnum):
    MASTER = "master"  # name as held by the accounting system / import
    LEARNED = "learned"  # derived from an approved human decision (provenance = event)
    DOCUMENT = "document"  # extracted from a validated document
    MANUAL = "manual"  # entered by an administrator


class EvidenceSource(StrEnum):
    BANK_STRUCTURED = "bank_structured"  # structured fields of a bank format (CAMT RmtInf/Strd)
    BANK_TEXT = "bank_text"  # free-text bank description
    FILE_IMPORT = "file_import"  # columns of a mapped CSV import
    ACCOUNTING_RECORD = "accounting_record"  # structured fields held by the accounting system
    DOCUMENT_EXTRACTED = "document_extracted"  # Azure DI field, deterministically validated
    LLM_INTERPRETED = "llm_interpreted"  # language-model reading of free text, grounded
    HUMAN = "human"  # entered by a reviewer

    @property
    def prescribes_allocations(self) -> bool:
        """Whether amounts from this source may set allocation amounts.

        Language-model output may point at references (which items) but never decides how much
        is allocated: allocation amounts always come from ledger balances or deterministic
        sources.
        """
        return self is not EvidenceSource.LLM_INTERPRETED


class AdjustmentKind(StrEnum):
    BANK_FEE = "bank_fee"
    EARLY_PAYMENT_DISCOUNT = "early_payment_discount"
    SHORT_PAY_WRITEOFF = "short_pay_writeoff"
    OVERPAYMENT = "overpayment"


# Signed contribution of each adjustment to the reconciliation identity
#     sum(allocations) == |bank amount| + sum(sign(kind, direction) * adjustment.amount)
# Receivable (inflow): a processor fee or a discount means the customer cleared more invoice
# value than arrived; an overpayment means more arrived than was cleared.
# Payable (outflow): a wire fee charged on top means more left than the bill; a discount taken
# means less left than the bill.
_ADJUSTMENT_SIGN: Final[Mapping[tuple[AdjustmentKind, Direction], int]] = {
    (AdjustmentKind.BANK_FEE, Direction.RECEIVABLE): +1,
    (AdjustmentKind.BANK_FEE, Direction.PAYABLE): -1,
    (AdjustmentKind.EARLY_PAYMENT_DISCOUNT, Direction.RECEIVABLE): +1,
    (AdjustmentKind.EARLY_PAYMENT_DISCOUNT, Direction.PAYABLE): +1,
    (AdjustmentKind.SHORT_PAY_WRITEOFF, Direction.RECEIVABLE): +1,
    (AdjustmentKind.OVERPAYMENT, Direction.RECEIVABLE): -1,
    (AdjustmentKind.OVERPAYMENT, Direction.PAYABLE): -1,
}


def adjustment_sign(kind: AdjustmentKind, direction: Direction) -> int:
    """+1 or -1; raises ``ValueError`` for combinations that are not allowed.

    Mirrored by the SQL function ``ledger.adjustment_sign`` in migration 0001.
    """
    try:
        return _ADJUSTMENT_SIGN[(kind, direction)]
    except KeyError:
        raise ValueError(f"adjustment {kind} is not defined for {direction} items") from None


class PatternKind(StrEnum):
    ONE_TO_ONE = "one_to_one"  # one payment fully settles one item
    ONE_TO_MANY = "one_to_many"  # one payment fully settles several items (consolidated)
    PARTIAL = "partial"  # one payment partially settles one item (installment / part-pay)
    ONE_TO_MANY_WITH_PARTIAL = "one_to_many_with_partial"  # several settled + one part-paid


class ExceptionKind(StrEnum):
    AMBIGUOUS_MATCH = "ambiguous_match"
    LOW_CONFIDENCE_MATCH = "low_confidence_match"
    UNMATCHED_TRANSACTION = "unmatched_transaction"
    DUPLICATE_ITEM_SUSPECTED = "duplicate_item_suspected"
    DUPLICATE_TRANSACTION_SUSPECTED = "duplicate_transaction_suspected"
    COMBINATORIAL_AMBIGUITY = "combinatorial_ambiguity"
    CONTESTED_MATCH = "contested_match"
    SOLVER_BUDGET_EXHAUSTED = "solver_budget_exhausted"
    CANDIDATES_PRUNED = "candidates_pruned"
    UNSUPPORTED_CURRENCY = "unsupported_currency"
    PERIOD_LOCKED = "period_locked"


class Role(StrEnum):
    VIEWER = "viewer"
    PREPARER = "preparer"
    APPROVER = "approver"
    POSTER = "poster"
    ADMIN = "admin"


# ============================================================================================
# Identity and provenance
# ============================================================================================


@dataclass(frozen=True, slots=True)
class SourceRef:
    """Where a record came from. ``scope`` disambiguates ids (Plaid item, QBO realm, file)."""

    system: SourceSystem
    scope: str
    external_type: str
    external_id: str


@dataclass(frozen=True, slots=True)
class Provenance:
    """Where an extracted value came from, precisely enough for a reviewer to find it."""

    source: EvidenceSource
    extractor: str  # e.g. "azure-di:prebuilt-invoice", "anthropic:claude-opus-5-5", "camt053"
    extractor_version: str  # model id + api version, prompt digest, or parser version
    document_id: str | None = None  # sha256 of the document bytes
    page: int | None = None  # 1-based
    region: tuple[Decimal, ...] = ()  # polygon coordinates as reported by the extractor
    span_offset: int | None = None  # character offset into the extracted/source text
    span_length: int | None = None
    confidence: Decimal | None = None  # extractor-reported, 0..1; None if not reported


@dataclass(frozen=True, slots=True)
class ExtractedValue:
    """A value that passed deterministic validation. Unvalidated values never reach the engine."""

    field: str  # e.g. "InvoiceId", "VendorName", "InvoiceTotal", "reference"
    text: str
    provenance: Provenance
    amount: Money | None = None
    date_value: date | None = None


@dataclass(frozen=True, slots=True)
class Actor:
    """Who performed an action: an OIDC subject or a named system component."""

    subject: str
    roles: frozenset[Role] = frozenset()
    display_name: str | None = None

    @staticmethod
    def system(component: str) -> Actor:
        return Actor(subject=f"system:{component}", roles=frozenset())

    @property
    def is_system(self) -> bool:
        return self.subject.startswith("system:")


# ============================================================================================
# Inputs
# ============================================================================================


@dataclass(frozen=True, slots=True)
class RemittanceLine:
    """One reference (and optionally an amount) that a payer says a payment covers."""

    reference: str
    provenance: Provenance
    amount: Money | None = None


@dataclass(frozen=True, slots=True)
class BankTransaction:
    txn_id: str
    account_id: str
    source: SourceRef
    status: TxnStatus
    booked_date: date
    amount: Money  # signed: + inflow, - outflow
    description: str
    version: str  # content hash or provider version; proposals record it for staleness checks
    value_date: date | None = None
    counterparty_name: str | None = None  # structured payer/payee when the source provides it
    reference: str | None = None  # structured reference (EndToEndId, REFNUM, ...)
    check_number: str | None = None
    remittance: tuple[RemittanceLine, ...] = ()  # structured remittance carried by the feed
    pending_link: str | None = None  # posted txn -> id of the pending txn it replaced


@dataclass(frozen=True, slots=True)
class PaymentTerms:
    """Early-payment discount terms, e.g. 2/10 net 30 -> rate 0.02, discount_days 10."""

    discount_rate: Decimal | None = None
    discount_days: int | None = None
    net_days: int | None = None


@dataclass(frozen=True, slots=True)
class OpenItem:
    item_id: str
    source: SourceRef
    kind: ItemKind
    direction: Direction
    counterparty_id: str
    issue_date: date
    total: Money  # positive magnitude
    open_amount: Money  # effective open balance, positive magnitude, <= total
    version: str
    doc_number: str | None = None
    due_date: date | None = None
    terms: PaymentTerms | None = None
    memo: str | None = None
    references: tuple[str, ...] = ()  # PO numbers, unit / lease / job identifiers


@dataclass(frozen=True, slots=True)
class Counterparty:
    counterparty_id: str
    display_name: str
    role: CounterpartyRole
    source: SourceRef | None = None
    # Digest of a normalised tax identifier. Two counterparties with different digests are
    # never merged by entity resolution (cannot-link constraint).
    tax_id_digest: str | None = None


@dataclass(frozen=True, slots=True)
class Alias:
    counterparty_id: str
    text: str
    source: AliasSource
    provenance: str | None = None  # e.g. "event:<workspace>/<seq>" for learned aliases


@dataclass(frozen=True, slots=True)
class RemittanceEvidence:
    """Remittance information attached to a bank transaction from outside the bank feed."""

    txn_id: str
    lines: tuple[RemittanceLine, ...]
    payer_name: ExtractedValue | None = None


@dataclass(frozen=True, slots=True)
class ItemDocumentEvidence:
    """Validated values extracted from a document linked to an open item (e.g. a bill PDF)."""

    item_id: str
    document_id: str
    values: tuple[ExtractedValue, ...]


@dataclass(frozen=True, slots=True)
class PeriodLock:
    """Everything dated on or before ``locked_through`` is closed. ``None`` = all accounts."""

    locked_through: date
    account_id: str | None = None


@dataclass(frozen=True, slots=True)
class EngineInput:
    """Everything the engine needs. The engine performs no I/O beyond this value."""

    as_of: date
    transactions: tuple[BankTransaction, ...]
    items: tuple[OpenItem, ...]
    counterparties: tuple[Counterparty, ...]
    aliases: tuple[Alias, ...] = ()
    remittances: tuple[RemittanceEvidence, ...] = ()
    documents: tuple[ItemDocumentEvidence, ...] = ()
    period_locks: tuple[PeriodLock, ...] = ()


# ============================================================================================
# Outputs
# ============================================================================================


@dataclass(frozen=True, slots=True)
class ScoreTerm:
    """One additive term of a score, in millibits (1000 x log2 likelihood ratio).

    ``m`` and ``u`` are the Fellegi-Sunter probabilities the weight was derived from, when the
    term is a likelihood ratio; penalties and priors carry the rule-set values they came from in
    ``detail``.
    """

    feature: str
    level: str
    weight_millibits: int
    detail: str
    item_id: str | None = None
    m: Decimal | None = None
    u: Decimal | None = None


@dataclass(frozen=True, slots=True)
class EvidenceCitation:
    description: str
    provenance: Provenance | None = None


@dataclass(frozen=True, slots=True)
class Allocation:
    item_id: str
    item_version: str
    amount: Money  # positive magnitude
    settles_item: bool  # allocation (+ item-level adjustments) equals the open balance


@dataclass(frozen=True, slots=True)
class Adjustment:
    kind: AdjustmentKind
    rule_id: str  # "<rule set id>/<adjustment rule id>"
    amount: Money  # positive magnitude
    label: str
    item_id: str | None = None  # set for item-level adjustments (discounts)


@dataclass(frozen=True, slots=True)
class Alternative:
    """A competing explanation shown to a reviewer. Empty allocations = leave unmatched."""

    label: str
    allocations: tuple[Allocation, ...]
    adjustments: tuple[Adjustment, ...]
    score_millibits: int | None


@dataclass(frozen=True, slots=True)
class Explanation:
    headline: str
    terms: tuple[ScoreTerm, ...]
    score_millibits: int | None = None
    margin_millibits: int | None = None
    alternatives: tuple[Alternative, ...] = ()
    notes: tuple[str, ...] = ()
    citations: tuple[EvidenceCitation, ...] = ()


@dataclass(frozen=True, slots=True)
class Proposal:
    proposal_id: str
    txn_id: str
    txn_version: str
    txn_amount: Money  # signed, as on the bank transaction
    kind: PatternKind
    allocations: tuple[Allocation, ...]
    adjustments: tuple[Adjustment, ...]
    score_millibits: int
    margin_millibits: int
    explanation: Explanation
    flags: tuple[str, ...] = ()

    @property
    def direction(self) -> Direction:
        return Direction.of_amount(self.txn_amount)


@dataclass(frozen=True, slots=True)
class ExceptionCase:
    exception_id: str
    kind: ExceptionKind
    txn_ids: tuple[str, ...]
    item_ids: tuple[str, ...]
    explanation: Explanation
    alternatives: tuple[Alternative, ...] = ()


@dataclass(frozen=True, slots=True)
class RunStats:
    """Deterministic run statistics. ``timings_ms`` is excluded from digests."""

    transactions_in: int
    items_in: int
    transactions_excluded: Mapping[str, int]  # reason -> count
    pairs_possible: int  # same-currency, compatible-direction pairs before pruning
    edges: int  # candidate edges after pruning
    components: int
    largest_component_transactions: int
    largest_component_items: int
    patterns: int
    solver_status: Mapping[str, int]  # status -> component count
    proposals: int
    exceptions: Mapping[str, int]  # exception kind -> count
    # Pruning and degradation, so that recall lost to tractability limits is visible.
    # edges_dropped: rule -> edges removed ("window": outside the date window; "top_k": over
    # the per-transaction cap; "top_k_in_envelope": of those, items that could have settled the
    # payment alone; "sparsify": removed from oversized components).
    edges_dropped: Mapping[str, int] = field(default_factory=dict)
    sparsify_rounds: int = 0
    oversized_components: int = 0  # still above the size caps after sparsification
    pruned_transactions: int = 0  # lost every candidate edge to sparsification
    overflowed_transactions: int = 0  # pattern enumeration hit a search limit
    restricted_solves: int = 0  # margin re-solves
    margin_lower_bounds: int = 0  # margins reported as lower bounds (re-solve not proven)
    timings_ms: Mapping[str, int] = field(default_factory=dict, metadata={"canonical": False})

    @property
    def pruning_ratio(self) -> Decimal:
        """Fraction of possible pairs kept as candidate edges (smaller = more pruning)."""
        if self.pairs_possible == 0:
            return Decimal(0)
        return Decimal(self.edges) / Decimal(self.pairs_possible)


@dataclass(frozen=True, slots=True)
class RunResult:
    engine_version: str
    algorithm_version: str
    ruleset_id: str
    input_digest: str
    output_digest: str  # digest of proposals, exceptions and stats (timings excluded)
    proposals: tuple[Proposal, ...]
    exceptions: tuple[ExceptionCase, ...]
    stats: RunStats
