"""Supporting documents and remittance text.

Documents are content-addressed (id = sha256 of the bytes). Uploading works without any
provider; extraction is an optional capability:

* An invoice/bill document linked to an open item is analysed by Azure Document Intelligence
  (EXTRACT_DOCUMENT job) when configured. The extracted fields are then gated by
  ``ledger.documents.validation``: InvoiceId must equal the item's document number and
  InvoiceTotal its total exactly, or nothing from the document is kept; the party name is
  kept only when similar enough. A document that fails the gate is stored with no values and
  the reasons in ``validation_notes``: it never contributes evidence.
* Free-form remittance text for a bank transaction is stored as a text document linked to the
  transaction and interpreted by the Anthropic interpreter (INTERPRET_REMITTANCE job) when
  enabled. The interpreter grounds every line in the text; ledger stores the grounded lines,
  the rejected ones as notes, and treats a refusal as a recorded non-result.

Both are cached by (input digest, extractor, extractor version): re-running returns the stored
result, which is what keeps runs reproducible over a non-deterministic extractor.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Final

from ledger.app.authz import Permission, require
from ledger.app.common import WORKER_ACTOR, active_ruleset, engine_normalizer, find_counterparty
from ledger.app.container import AppContainer
from ledger.config.settings import (
    AzureDocumentIntelligenceSettings,
    Unavailable,
)
from ledger.contracts.providers import InvoiceExtraction
from ledger.contracts.store import (
    DocumentRecord,
    ExtractionRecord,
    ExtractionStatus,
    JobKind,
    Lease,
    UnitOfWork,
    item_document_extraction_key,
    remittance_extraction_key,
)
from ledger.documents.validation import validate_invoice_extraction
from ledger.domain import Actor, ExtractedValue, OpenItem
from ledger.errors import ExtractionRefused, InputError, IntegrationUnavailable, NotFound

# Formats the prebuilt invoice model accepts.
EXTRACTABLE_MEDIA: Final = frozenset(
    {
        "application/pdf",
        "image/jpeg",
        "image/png",
        "image/tiff",
        "image/bmp",
        "image/heif",
        "image/heic",
    }
)
MEDIA_TYPE_RE: Final = re.compile(r"^[a-z0-9.+-]+/[a-z0-9.+-]+$")
MAX_REMITTANCE_CHARS: Final = 20_000
REMITTANCE_MEDIA_TYPE: Final = "text/plain"
REMITTANCE_EXTRACTOR: Final = "anthropic:remittance"


@dataclass(frozen=True, slots=True)
class ExtractionPlan:
    status: str  # "queued" | "unavailable" | "not_applicable"
    reason: str | None = None
    job_id: str | None = None


@dataclass(frozen=True, slots=True)
class DocumentUpload:
    document: DocumentRecord
    extraction: ExtractionPlan


def _media_type(value: str) -> str:
    media = value.split(";", 1)[0].strip().lower()
    if not MEDIA_TYPE_RE.fullmatch(media):
        raise InputError(f"invalid media type {value!r}")
    return media


def _plan_extraction(
    c: AppContainer, uow: UnitOfWork, document: DocumentRecord, item_id: str | None
) -> ExtractionPlan:
    if item_id is None or document.media_type not in EXTRACTABLE_MEDIA:
        return ExtractionPlan("not_applicable")
    if isinstance(c.invoice_extractor, Unavailable):
        # The upload stands; extraction is reported as unavailable, never simulated.
        return ExtractionPlan("unavailable", c.invoice_extractor.reason)
    job = uow.jobs.enqueue(
        JobKind.EXTRACT_DOCUMENT,
        {"document_id": document.document_id, "item_id": item_id},
        dedupe_key=f"extract:{document.document_id}:{item_id}",
    )
    return ExtractionPlan("queued", job_id=job.job_id)


def upload_document(
    c: AppContainer,
    actor: Actor,
    workspace_id: str,
    *,
    filename: str,
    media_type: str,
    content: bytes,
    item_id: str | None = None,
    txn_id: str | None = None,
) -> DocumentUpload:
    require(actor, Permission.UPLOAD_DOCUMENT)
    name = filename.strip()
    if not name or len(name) > 255 or any(ch in name for ch in "\x00\r\n"):
        raise InputError("a file name of 1..255 printable characters is required")
    if not content:
        raise InputError("the document is empty")
    media = _media_type(media_type)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        if item_id is not None and uow.sources.get_item(item_id) is None:
            raise NotFound(f"item {item_id} not found")
        if txn_id is not None and uow.sources.get_transaction(txn_id) is None:
            raise NotFound(f"transaction {txn_id} not found")
        document = uow.documents.put(filename=name, media_type=media, content=content)
        if item_id is not None:
            uow.documents.link_item(document.document_id, item_id)
        if txn_id is not None:
            uow.documents.link_transaction(document.document_id, txn_id)
        plan = _plan_extraction(c, uow, document, item_id)
    return DocumentUpload(document, plan)


def link_document(
    c: AppContainer,
    actor: Actor,
    workspace_id: str,
    document_id: str,
    *,
    item_id: str | None = None,
    txn_id: str | None = None,
) -> DocumentUpload:
    require(actor, Permission.UPLOAD_DOCUMENT)
    if (item_id is None) == (txn_id is None):
        raise InputError("link exactly one of item_id or txn_id")
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        document = uow.documents.get(document_id)
        if document is None:
            raise NotFound(f"document {document_id} not found")
        if item_id is not None:
            if uow.sources.get_item(item_id) is None:
                raise NotFound(f"item {item_id} not found")
            uow.documents.link_item(document_id, item_id)
        if txn_id is not None:
            if uow.sources.get_transaction(txn_id) is None:
                raise NotFound(f"transaction {txn_id} not found")
            uow.documents.link_transaction(document_id, txn_id)
        plan = _plan_extraction(c, uow, document, item_id)
    return DocumentUpload(document, plan)


def get_document(
    c: AppContainer, actor: Actor, workspace_id: str, document_id: str
) -> tuple[DocumentRecord, bytes]:
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        document = uow.documents.get(document_id)
        if document is None:
            raise NotFound(f"document {document_id} not found")
        return document, uow.documents.content(document_id)


def interpret_remittance(
    c: AppContainer, actor: Actor, workspace_id: str, *, txn_id: str, text: str
) -> DocumentUpload:
    require(actor, Permission.UPLOAD_DOCUMENT)
    c.require_remittance_interpreter()
    clean = text.strip()
    if not clean or len(clean) > MAX_REMITTANCE_CHARS:
        raise InputError(f"remittance text must be 1..{MAX_REMITTANCE_CHARS} characters")
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        txn = uow.sources.get_transaction(txn_id)
        if txn is None:
            raise NotFound(f"transaction {txn_id} not found")
        document = uow.documents.put(
            filename=f"remittance-{txn_id}.txt",
            media_type=REMITTANCE_MEDIA_TYPE,
            content=clean.encode("utf-8"),
        )
        uow.documents.link_transaction(document.document_id, txn_id)
        job = uow.jobs.enqueue(
            JobKind.INTERPRET_REMITTANCE,
            {
                "document_id": document.document_id,
                "txn_id": txn_id,
                "currency": txn.amount.currency,
            },
            dedupe_key=f"remit:{document.document_id}:{txn_id}",
        )
    return DocumentUpload(document, ExtractionPlan("queued", job_id=job.job_id))


# ============================================================================================
# Worker handlers
# ============================================================================================


def _validated_values(
    c: AppContainer,
    uow: UnitOfWork,
    extraction: InvoiceExtraction,
    item: OpenItem,
) -> tuple[tuple[ExtractedValue, ...], tuple[str, ...]]:
    """Gate the extracted fields with the documents package's deterministic validator."""
    counterparty = find_counterparty(uow, item.counterparty_id)
    if counterparty is None:
        return (), (f"counterparty {item.counterparty_id} not found: evidence withheld",)
    ruleset = active_ruleset(uow)
    normalizer = engine_normalizer(ruleset, c.engine_overrides)
    evidence, notes = validate_invoice_extraction(
        extraction, item, counterparty, normalizer.normalize_name
    )
    return (evidence.values if evidence is not None else ()), notes


def execute_extract_document(c: AppContainer, lease: Lease) -> None:
    job = lease.job
    document_id = str(job.payload["document_id"])
    item_id = str(job.payload["item_id"])
    extractor = c.require_invoice_extractor()
    settings = c.settings.azure_di
    if not isinstance(settings, AzureDocumentIntelligenceSettings):
        raise IntegrationUnavailable("azure_document_intelligence", "settings are unavailable")
    name, version = f"azure-di:{settings.model_id}", settings.api_version
    # Validation is item-specific, so the item is part of the cache key: the same document
    # linked to another item is validated again rather than inheriting a verdict.
    key = item_document_extraction_key(document_id, item_id)
    store = c.require_store()
    with store.unit_of_work(job.workspace_id, WORKER_ACTOR) as uow:
        document = uow.documents.get(document_id)
        if document is None or uow.sources.get_item(item_id) is None:
            raise NotFound("document or item no longer exists")
        if uow.documents.cached_extraction(key, name, version) is not None:
            uow.jobs.complete(job.job_id, lease.fence)
            return
        content = uow.documents.content(document_id)
    # The provider call holds no database transaction.
    try:
        extraction: InvoiceExtraction | None = extractor.analyze(
            document_id=document_id, content=content, media_type=document.media_type
        )
        refusal = None
    except ExtractionRefused as exc:
        extraction, refusal = None, str(exc)
    with store.unit_of_work(job.workspace_id, WORKER_ACTOR) as uow:
        item = uow.sources.get_item(item_id)
        if item is None:
            raise NotFound(f"item {item_id} no longer exists")
        if extraction is not None:
            values, notes = _validated_values(c, uow, extraction, item)
            notes += (
                f"model version {extraction.raw_model_version or 'not reported'}, "
                f"api {extraction.api_version}, "
                f"{extraction.page_count} page(s)",
            )
            status = ExtractionStatus.SUCCEEDED
        else:
            values, notes, status = (), (refusal or "refused",), ExtractionStatus.REFUSED
        uow.documents.record_extraction(
            ExtractionRecord(
                extraction_id=str(uuid.uuid4()),
                document_id=document_id,
                input_sha256=key,
                extractor=name,
                extractor_version=version,
                status=status,
                values=values,
                remittance_lines=(),
                validation_notes=notes,
                created_at=c.clock.now(),
            )
        )
        uow.jobs.complete(job.job_id, lease.fence)


def execute_interpret_remittance(c: AppContainer, lease: Lease) -> None:
    job = lease.job
    document_id = str(job.payload["document_id"])
    currency = str(job.payload["currency"])
    interpreter = c.require_remittance_interpreter()
    version = interpreter.version
    key = remittance_extraction_key(document_id, currency)
    store = c.require_store()
    with store.unit_of_work(job.workspace_id, WORKER_ACTOR) as uow:
        if uow.documents.get(document_id) is None:
            raise NotFound(f"document {document_id} no longer exists")
        if uow.documents.cached_extraction(key, REMITTANCE_EXTRACTOR, version) is not None:
            uow.jobs.complete(job.job_id, lease.fence)
            return
        text = uow.documents.content(document_id).decode("utf-8")
    try:
        result = interpreter.interpret(text=text, currency=currency)
        status = ExtractionStatus.SUCCEEDED
        values: tuple[ExtractedValue, ...] = (
            (result.payer_name,) if result.payer_name is not None else ()
        )
        lines = result.lines
        notes: tuple[str, ...] = (
            f"model {result.model}, prompt {result.prompt_version}",
            *(f"rejected (not grounded in the text): {r}" for r in result.rejected),
        )
    except ExtractionRefused as exc:
        status, values, lines, notes = ExtractionStatus.REFUSED, (), (), (str(exc),)
    with store.unit_of_work(job.workspace_id, WORKER_ACTOR) as uow:
        uow.documents.record_extraction(
            ExtractionRecord(
                extraction_id=str(uuid.uuid4()),
                document_id=document_id,
                input_sha256=key,
                extractor=REMITTANCE_EXTRACTOR,
                extractor_version=version,
                status=status,
                values=values,
                remittance_lines=lines,
                validation_notes=notes,
                created_at=c.clock.now(),
            )
        )
        uow.jobs.complete(job.job_id, lease.fence)
