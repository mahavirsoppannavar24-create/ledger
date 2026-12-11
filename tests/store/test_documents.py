"""Documents, links and extractions, including how they reach the engine input."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from ledger.canonical import digest, sha256_hex
from ledger.contracts.store import (
    EventType,
    ExtractionRecord,
    ExtractionStatus,
    item_document_extraction_key,
    remittance_extraction_key,
)
from ledger.domain import EvidenceSource, ExtractedValue, Provenance, RemittanceLine
from ledger.errors import NotFound
from ledger.store import PostgresStore
from store.kit import ADMIN, Seed, World, money

pytestmark = pytest.mark.postgres

PDF = b"%PDF-1.7 invoice INV-2002 total 300.00"
REMITTANCE = "Paying INV-2002 less 5.00 card fee"


def _azure(
    document_id: str,
    when: datetime,
    invoice_id: str = "INV-2002",
    *,
    item_id: str | None = None,
    validated: bool = True,
) -> ExtractionRecord:
    """An invoice extraction; with ``item_id`` it is keyed to that item, as the extraction job
    records it. ``validated=False`` is the stored outcome of a failed validation gate."""
    prov = Provenance(
        source=EvidenceSource.DOCUMENT_EXTRACTED,
        extractor="azure-di:prebuilt-invoice",
        extractor_version="2024-11-30",
        document_id=document_id,
        page=1,
        region=(Decimal("1.25"), Decimal("2.5"), Decimal("3.75"), Decimal("2.5")),
        confidence=Decimal("0.981"),
    )
    return ExtractionRecord(
        extraction_id=str(uuid.uuid4()),
        document_id=document_id,
        input_sha256=(
            document_id if item_id is None else item_document_extraction_key(document_id, item_id)
        ),
        extractor="azure-di:prebuilt-invoice",
        extractor_version="2024-11-30",
        status=ExtractionStatus.SUCCEEDED,
        values=(
            (
                ExtractedValue("InvoiceId", invoice_id, prov),
                ExtractedValue("InvoiceTotal", "300.00", prov, amount=money("300.00")),
            )
            if validated
            else ()
        ),
        remittance_lines=(),
        validation_notes=(
            ("InvoiceId matches doc number",) if validated else ("InvoiceId does not match",)
        ),
        created_at=when,
    )


def _remittance(when: datetime, status: ExtractionStatus) -> ExtractionRecord:
    prov = Provenance(
        source=EvidenceSource.LLM_INTERPRETED,
        extractor="anthropic:claude-opus-5-5",
        extractor_version="prompt-v3",
        span_offset=7,
        span_length=8,
    )
    return ExtractionRecord(
        extraction_id=str(uuid.uuid4()),
        document_id=None,
        input_sha256=sha256_hex(REMITTANCE.encode()),
        extractor="anthropic:claude-opus-5-5",
        extractor_version="prompt-v3",
        status=status,
        values=(ExtractedValue("payer_name", "Globex", prov),),
        remittance_lines=(RemittanceLine("INV-2002", prov),),
        validation_notes=(),
        created_at=when,
    )


def test_put_is_content_addressed(store: PostgresStore, workspace: str) -> None:
    with store.unit_of_work(workspace, ADMIN) as uow:
        a = uow.documents.put(filename="bill.pdf", media_type="application/pdf", content=PDF)
        b = uow.documents.put(filename="copy.pdf", media_type="application/pdf", content=PDF)
        assert a == b and a.document_id == sha256_hex(PDF) and a.size_bytes == len(PDF)
        assert uow.documents.content(a.document_id) == PDF
        with pytest.raises(NotFound):
            uow.documents.content("0" * 64)
        assert len(uow.events.list(event_type=EventType.DOCUMENT_UPLOADED.value)) == 1


def test_links_and_cached_extraction(store: PostgresStore, world: World) -> None:
    t0 = datetime(2026, 3, 2, tzinfo=UTC)
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        doc = uow.documents.put(filename="b.pdf", media_type="application/pdf", content=PDF)
        uow.documents.link_item(doc.document_id, world.items["inv4"].item_id)
        uow.documents.link_item(doc.document_id, world.items["inv4"].item_id)  # idempotent
        with pytest.raises(NotFound):
            uow.documents.link_transaction(doc.document_id, "txn_missing")
        old = _azure(doc.document_id, t0, invoice_id="INV-2O02")
        new = _azure(doc.document_id, t0.replace(hour=5))
        uow.documents.record_extraction(old)
        uow.documents.record_extraction(new)
        cached = uow.documents.cached_extraction(
            doc.document_id, "azure-di:prebuilt-invoice", "2024-11-30"
        )
        assert cached == new
        assert uow.documents.cached_extraction(doc.document_id, "azure-di:other", "1") is None
        assert len(uow.events.list(event_type=EventType.DOCUMENT_LINKED.value)) == 1


def test_evidence_reaches_engine_input(seed: Seed, store: PostgresStore, world: World) -> None:
    t0 = datetime(2026, 3, 3, tzinfo=UTC)
    t4 = world.txns["t4"]
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        doc = uow.documents.put(filename="b.pdf", media_type="application/pdf", content=PDF)
        uow.documents.link_item(doc.document_id, world.items["inv4"].item_id)
        uow.documents.record_extraction(
            _azure(doc.document_id, t0, item_id=world.items["inv4"].item_id)
        )
        uow.documents.record_extraction(
            _remittance(t0, ExtractionStatus.SUCCEEDED), txn_id=t4.txn_id
        )
        # A refused interpretation is recorded but never becomes evidence.
        refused = _remittance(t0.replace(hour=9), ExtractionStatus.REFUSED)
        uow.documents.record_extraction(refused, txn_id=world.txns["t3"].txn_id)
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        engine_input = uow.runs.load_engine_input(seed.scope(world))
    (evidence,) = engine_input.remittances
    assert evidence.txn_id == t4.txn_id
    assert [line.reference for line in evidence.lines] == ["INV-2002"]
    assert evidence.payer_name is not None and evidence.payer_name.text == "Globex"
    (document,) = engine_input.documents
    assert document.item_id == world.items["inv4"].item_id
    assert document.document_id == doc.document_id
    assert [v.field for v in document.values] == ["InvoiceId", "InvoiceTotal"]
    assert document.values[0].provenance.confidence == Decimal("0.981")


def _item_evidence(seed: Seed, store: PostgresStore, world: World) -> dict[str, list[str]]:
    """item id -> InvoiceId values the engine would receive for it."""
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        engine_input = uow.runs.load_engine_input(seed.scope(world))
    out: dict[str, list[str]] = {}
    for evidence in engine_input.documents:
        out.setdefault(evidence.item_id, []).extend(
            v.text for v in evidence.values if v.field == "InvoiceId"
        )
    return out


@pytest.mark.parametrize("other_first", [False, True], ids=["own-first", "other-first"])
def test_item_evidence_comes_only_from_its_own_validation(
    seed: Seed, store: PostgresStore, world: World, other_first: bool
) -> None:
    """One invoice PDF linked to two items. The PDF passed validation against inv4 only; inv3
    must never receive that verdict (before or after its own extraction), and inv3's failed
    validation, whichever is newer, must not displace inv4's."""
    inv3, inv4 = world.items["inv3"].item_id, world.items["inv4"].item_id
    t0 = datetime(2026, 3, 4, tzinfo=UTC)
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        doc = uow.documents.put(filename="b.pdf", media_type="application/pdf", content=PDF)
        uow.documents.link_item(doc.document_id, inv4)
        uow.documents.link_item(doc.document_id, inv3)
    own = _azure(doc.document_id, t0, item_id=inv4)
    other = _azure(doc.document_id, t0, item_id=inv3, validated=False)
    first, second = (other, own) if other_first else (own, other)
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        uow.documents.record_extraction(first)
    # inv3's extraction has not run yet (or could not: provider unavailable) in one ordering.
    expected_after_first = {} if other_first else {inv4: ["INV-2002"]}
    assert _item_evidence(seed, store, world) == expected_after_first
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        uow.documents.record_extraction(replace(second, created_at=t0 + timedelta(hours=1)))
    assert _item_evidence(seed, store, world) == {inv4: ["INV-2002"]}


def test_extraction_not_keyed_to_the_item_is_not_item_evidence(
    seed: Seed, store: PostgresStore, world: World
) -> None:
    """An extraction of the same document under any other input key (another extractor, the
    document alone) carries no verdict about the item."""
    t0 = datetime(2026, 3, 5, tzinfo=UTC)
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        doc = uow.documents.put(filename="b.pdf", media_type="application/pdf", content=PDF)
        uow.documents.link_item(doc.document_id, world.items["inv4"].item_id)
        uow.documents.record_extraction(_azure(doc.document_id, t0))
    assert _item_evidence(seed, store, world) == {}


def test_extraction_keys_are_canonical_digests_of_what_they_were_computed_for() -> None:
    """Pinned: stored extractions are found again by these keys, so changing their definition
    would orphan every extraction already recorded."""
    document_id, item_id = "ab" * 32, 'item_\u00e9"quoted"'
    assert item_document_extraction_key(document_id, item_id) == digest(
        {"document_id": document_id, "item_id": item_id}
    )
    assert remittance_extraction_key(document_id, "USD") == digest(
        {"currency": "USD", "document_id": document_id}
    )
    assert remittance_extraction_key(document_id, "USD") != remittance_extraction_key(
        document_id, "EUR"
    )


def test_linked_remittance_counts_only_under_the_payment_currency(
    seed: Seed, store: PostgresStore, world: World
) -> None:
    t0 = datetime(2026, 3, 6, tzinfo=UTC)
    t4 = world.txns["t4"]
    assert t4.amount.currency == "USD"
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        doc = uow.documents.put(
            filename="remit.txt", media_type="text/plain", content=REMITTANCE.encode()
        )
        uow.documents.link_transaction(doc.document_id, t4.txn_id)
        # Interpreted for a EUR payment the same text was linked to: amounts read as EUR.
        uow.documents.record_extraction(
            replace(
                _remittance(t0, ExtractionStatus.SUCCEEDED),
                document_id=doc.document_id,
                input_sha256=remittance_extraction_key(doc.document_id, "EUR"),
            )
        )
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        assert uow.runs.load_engine_input(seed.scope(world)).remittances == ()
        uow.documents.record_extraction(
            replace(
                _remittance(t0 + timedelta(minutes=1), ExtractionStatus.SUCCEEDED),
                document_id=doc.document_id,
                input_sha256=remittance_extraction_key(doc.document_id, "USD"),
            )
        )
    with store.unit_of_work(world.workspace_id, ADMIN) as uow:
        (evidence,) = uow.runs.load_engine_input(seed.scope(world)).remittances
    assert evidence.txn_id == t4.txn_id
    assert [line.reference for line in evidence.lines] == ["INV-2002"]
