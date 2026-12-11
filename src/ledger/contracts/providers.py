"""External provider contracts.

Implementations: ``ledger.integrations.plaid`` (PlaidGateway), ``ledger.integrations.qbo``
(QboGateway), ``ledger.documents.azure`` (InvoiceExtractor), ``ledger.documents.remittance``
(RemittanceInterpreter). Each is constructed from its settings; when the settings are
``Unavailable`` the application exposes the capability as unavailable instead of constructing a
gateway. There is no fallback implementation.

Gateways are stateless with respect to credentials: callers pass access tokens in and receive
rotated tokens back, so the store's locked credential rows stay the single source of truth.
All amounts cross this boundary as ``Money`` decoded from provider JSON with
``parse_float=Decimal`` (see ``ledger.integrations.http``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Literal, Protocol

from ledger.domain import (
    BankTransaction,
    Counterparty,
    ExtractedValue,
    OpenItem,
    RemittanceLine,
)
from ledger.money import Money

# ============================================================================================
# Plaid
# ============================================================================================


@dataclass(frozen=True, slots=True)
class PlaidLinkToken:
    link_token: str = field(repr=False)
    expiration: datetime
    request_id: str


@dataclass(frozen=True, slots=True)
class PlaidItemCredentials:
    item_id: str
    access_token: str = field(repr=False)
    request_id: str


@dataclass(frozen=True, slots=True)
class PlaidAccount:
    account_id: str
    name: str
    mask: str | None
    currency: str | None  # iso_currency_code; None if Plaid reports only an unofficial code
    type: str
    subtype: str | None


@dataclass(frozen=True, slots=True)
class SkippedTransaction:
    """A Plaid transaction the gateway could not map, with what a reviewer needs to act on it
    without the raw payload. Text fields are as Plaid reported them (``amount_text`` is the
    JSON number's text, Plaid's sign convention: positive = money out); any may be missing
    when Plaid omitted it or the record was a removal."""

    plaid_transaction_id: str
    plaid_account_id: str | None
    date: str | None
    amount_text: str | None
    currency_code: str | None  # iso_currency_code, else unofficial_currency_code
    description: str | None
    reason: str


@dataclass(frozen=True, slots=True)
class PlaidItemStatus:
    """``/item/get``: the Item's current error (``None`` when healthy) and consent expiry."""

    item_id: str
    error_code: str | None
    consent_expiration_time: datetime | None


@dataclass(frozen=True, slots=True)
class BankFeedSync:
    """Result of draining ``/transactions/sync`` from a cursor until ``has_more`` is false.

    ``added`` and ``modified`` are mapped to ``BankTransaction`` with ledger sign convention
    (inflow positive; Plaid reports outflows as positive amounts). ``removed`` lists ledger
    transaction ids (``content_id('txn', 'plaid', ledger account id, plaid transaction_id)``) of
    transactions Plaid removed; removals for unmapped accounts appear in ``skipped``.
    ``next_cursor`` is persisted only after the whole batch is stored.
    """

    added: tuple[BankTransaction, ...]
    modified: tuple[BankTransaction, ...]
    removed: tuple[str, ...]
    accounts: tuple[PlaidAccount, ...]
    next_cursor: str
    update_status: str  # transactions_update_status as reported
    pages: int
    restarts: int  # times pagination restarted after TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION
    # Records not mapped (unofficial currency codes, accounts ledger does not map, ...).
    skipped: tuple[SkippedTransaction, ...] = ()


@dataclass(frozen=True, slots=True)
class PlaidWebhook:
    webhook_type: str
    webhook_code: str
    item_id: str
    environment: str | None
    payload: Mapping[str, object]


class PlaidGateway(Protocol):
    def create_link_token(
        self, *, client_user_id: str, access_token: str | None = None
    ) -> PlaidLinkToken:
        """A Link token for a new Item, or, with ``access_token``, for Link in update mode on
        that existing Item (re-authentication after ITEM_LOGIN_REQUIRED, renewing consent
        before PENDING_EXPIRATION / PENDING_DISCONNECT). Update mode sends no ``products``;
        the Item keeps its item_id, account_ids, transaction_ids and access token, and there
        is no public token to exchange afterwards."""
        ...

    def exchange_public_token(self, public_token: str) -> PlaidItemCredentials: ...

    def item_status(self, *, access_token: str) -> PlaidItemStatus:
        """``/item/get``. Raises ProviderError (ITEM_NOT_FOUND, INVALID_ACCESS_TOKEN, ...) when
        the Item cannot be read at all."""
        ...

    def sync_transactions(
        self,
        *,
        access_token: str,
        cursor: str | None,
        ledger_account_ids: Mapping[str, str],
        item_id: str | None = None,
    ) -> BankFeedSync:
        """``ledger_account_ids`` maps Plaid account_id -> ledger bank account id; transactions
        for unmapped accounts are returned in ``accounts`` only so the caller can map them.
        ``item_id`` (the Plaid item the access token belongs to, known from the token exchange)
        scopes the returned ``SourceRef``s; when omitted the gateway asks ``/item/get``."""
        ...

    def verify_webhook(self, *, body: bytes, verification_header: str | None) -> PlaidWebhook:
        """Verify the ``Plaid-Verification`` JWT (ES256, key fetched by kid and cached, iat at
        most 5 minutes old, sha256 of the raw body compared in constant time). Raises
        WebhookVerificationError when the delivery is not authentic, and a retryable
        ProviderError when the verification key cannot be fetched because Plaid is unreachable:
        an outage is no verdict on the delivery, so the endpoint answers 5xx and Plaid
        redelivers."""
        ...

    def remove_item(self, *, access_token: str) -> None: ...


# ============================================================================================
# QuickBooks Online
# ============================================================================================


@dataclass(frozen=True, slots=True)
class QboTokens:
    access_token: str = field(repr=False)
    access_expires_at: datetime
    refresh_token: str = field(repr=False)
    refresh_expires_at: datetime | None
    realm_id: str | None = None  # present on the authorization-code exchange


class QboEntity(StrEnum):
    INVOICE = "Invoice"
    BILL = "Bill"
    CUSTOMER = "Customer"
    VENDOR = "Vendor"
    PAYMENT = "Payment"
    BILL_PAYMENT = "BillPayment"
    CREDIT_MEMO = "CreditMemo"
    VENDOR_CREDIT = "VendorCredit"
    ACCOUNT = "Account"


@dataclass(frozen=True, slots=True)
class QboAccount:
    account_id: str
    name: str
    account_type: str
    currency: str | None
    active: bool


@dataclass(frozen=True, slots=True)
class QboSnapshot:
    """Open AR/AP and parties as mapped domain records.

    ``items`` carry the QBO open ``Balance`` as ``open_amount`` and ``SyncToken`` in
    ``version``. ``deleted`` lists (entity, id) pairs reported deleted by CDC. ``skipped`` lists
    (entity, id, reason) for records that cannot be represented (currency outside the ISO
    table, more decimals than the currency allows, Balance above TotalAmt); the caller raises
    them for a reviewer instead of dropping them silently.
    """

    items: tuple[OpenItem, ...]
    counterparties: tuple[Counterparty, ...]
    accounts: tuple[QboAccount, ...]
    deleted: tuple[tuple[QboEntity, str], ...]
    closed_item_ids: tuple[str, ...]  # items whose balance reached zero (no longer open)
    as_of: datetime  # server time used as the next changedSince
    skipped: tuple[tuple[QboEntity, str, str], ...] = ()


class PostingKind(StrEnum):
    RECEIVE_PAYMENT = "receive_payment"  # QBO Payment linked to Invoices
    BILL_PAYMENT = "bill_payment"  # QBO BillPayment (Check) linked to Bills


@dataclass(frozen=True, slots=True)
class PostingLine:
    item_external_id: str  # Invoice.Id / Bill.Id
    expected_sync_token: str  # from the item version the proposal was approved against
    expected_open_balance: Money  # re-checked before posting
    amount: Money


@dataclass(frozen=True, slots=True)
class PostingRequest:
    """One approved, zero-adjustment proposal to post. Proposals with adjustments are exported
    as files for an accountant; the API path never invents journal entries."""

    kind: PostingKind
    request_id: str  # idempotency key sent as QBO ``requestid`` (<= 50 chars)
    party_external_id: str  # Customer.Id / Vendor.Id
    bank_account_external_id: str  # DepositToAccountRef / CheckPayment.BankAccountRef
    txn_date: date
    total: Money
    lines: tuple[PostingLine, ...]
    private_note: str  # includes the ledger proposal id for traceability


@dataclass(frozen=True, slots=True)
class PostingResult:
    outcome: Literal["posted", "stale"]
    external_id: str | None  # created Payment / BillPayment id
    detail: str


@dataclass(frozen=True, slots=True)
class QboWebhookEvent:
    realm_id: str
    entity: str
    entity_id: str
    operation: str
    occurred_at: datetime | None


class QboGateway(Protocol):
    def authorization_url(self, *, state: str) -> str: ...

    def exchange_code(self, *, code: str, realm_id: str) -> QboTokens: ...

    def refresh(self, *, refresh_token: str) -> QboTokens:
        """Always returns the refresh token to store next (Intuit may rotate it)."""
        ...

    def revoke(self, *, token: str) -> None: ...

    def fetch_full(self, *, realm_id: str, access_token: str) -> QboSnapshot:
        """Paged ``SELECT ... STARTPOSITION/MAXRESULTS`` over open invoices and bills, all
        customers, vendors and bank accounts."""
        ...

    def fetch_changes(
        self, *, realm_id: str, access_token: str, changed_since: datetime
    ) -> QboSnapshot:
        """CDC since ``changed_since`` (at most 30 days back; older cursors require a full
        fetch, which the caller performs when this raises ``ProviderError`` with
        provider_code ``cdc_window_exceeded``)."""
        ...

    def post(self, *, realm_id: str, access_token: str, request: PostingRequest) -> PostingResult:
        """Re-reads every linked item. If a SyncToken or open balance differs, searches the
        payments dated ``txn_date`` for the request marker written into PrivateNote: if an
        earlier attempt of this request created one, returns ``posted`` with its Id and writes
        nothing; otherwise ``stale``. A ``posted`` result's ``detail`` says when the payment
        was found from an earlier attempt, or was edited in QuickBooks since."""
        ...

    def verify_webhook(
        self, *, body: bytes, signature_header: str | None
    ) -> Sequence[QboWebhookEvent]:
        """HMAC-SHA256 of the raw body with the verifier token, base64, constant-time compare."""
        ...


# ============================================================================================
# Document extraction (Azure Document Intelligence) and remittance interpretation (Anthropic)
# ============================================================================================


@dataclass(frozen=True, slots=True)
class ExtractionNote:
    """An observation about one extracted field that the adapter did not resolve, e.g. a
    structured amount that disagrees with the printed text. A flagged field never validates."""

    field: str
    message: str


@dataclass(frozen=True, slots=True)
class InvoiceExtraction:
    """Fields from a prebuilt-invoice analysis, each with provenance (page, polygon, span,
    confidence). ``raw_model_version`` is the service-reported model version, ``None`` when the
    service does not report one. ``notes`` record disagreements the adapter observed but did not
    resolve (for example a structured amount that differs from the printed text); a value with
    a note is never silently preferred."""

    document_id: str
    values: tuple[ExtractedValue, ...]
    raw_model_version: str | None
    api_version: str
    page_count: int
    notes: tuple[ExtractionNote, ...] = ()


class InvoiceExtractor(Protocol):
    def analyze(self, *, document_id: str, content: bytes, media_type: str) -> InvoiceExtraction:
        """Submit, then poll the operation (honouring Retry-After, bounded by a total deadline).
        Raises ProviderError on failure; never returns partial results as success."""
        ...


@dataclass(frozen=True, slots=True)
class RemittanceInterpretation:
    """References (and optional amounts) a language model read from free-form remittance text.

    Every line has been grounded: its reference text occurs verbatim in the input (spans
    computed by ledger, not by the model) and amounts parse exactly. Lines that failed grounding
    are listed in ``rejected`` and never used as evidence.
    """

    input_sha256: str
    lines: tuple[RemittanceLine, ...]
    payer_name: ExtractedValue | None
    rejected: tuple[str, ...]
    model: str
    prompt_version: str


class RemittanceInterpreter(Protocol):
    @property
    def version(self) -> str:
        """Configured model and prompt version; cached interpretations are keyed by it."""
        ...

    def interpret(self, *, text: str, currency: str) -> RemittanceInterpretation:
        """Raises ExtractionRefused when the model declines (stop_reason ``refusal``)."""
        ...
