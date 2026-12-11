"""Deterministic rules that decide which extracted fields become evidence."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date

import pytest

from ledger.contracts.providers import ExtractionNote, InvoiceExtraction
from ledger.documents.validation import (
    DEFAULT_NAME_THRESHOLD_PERMILLE,
    canonical_reference,
    name_similarity_permille,
    validate_invoice_extraction,
)
from ledger.domain import (
    CounterpartyRole,
    EvidenceSource,
    ExtractedValue,
    ItemKind,
    OpenItem,
    Provenance,
)
from ledger.money import Money
from testkit.builders import counterparty, item, money

PROVENANCE = Provenance(
    source=EvidenceSource.DOCUMENT_EXTRACTED,
    extractor="azure-di:prebuilt-invoice",
    extractor_version="2024-11-30/unreported",
    document_id="doc-1",
    page=1,
)


def normalize(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", text.lower()).split())


def text_value(field: str, text: str) -> ExtractedValue:
    return ExtractedValue(field=field, text=text, provenance=PROVENANCE)


def amount_value(field: str, amount: Money | None, text: str = "") -> ExtractedValue:
    return ExtractedValue(field=field, text=text or "x", provenance=PROVENANCE, amount=amount)


def date_value(field: str, value: date) -> ExtractedValue:
    return ExtractedValue(
        field=field, text=value.isoformat(), provenance=PROVENANCE, date_value=value
    )


def extraction(*values: ExtractedValue) -> InvoiceExtraction:
    return InvoiceExtraction(
        document_id="doc-1",
        values=values,
        raw_model_version=None,
        api_version="2024-11-30",
        page_count=1,
    )


CUSTOMER = counterparty("Acme Supply Co")
VENDOR = counterparty("Gamma Utilities", role=CounterpartyRole.VENDOR)
INVOICE = item(CUSTOMER, "1250.00", doc_number="INV-1001")
BILL = item(VENDOR, "1200.00", doc_number="UT-77")


def good(*extra: ExtractedValue) -> InvoiceExtraction:
    return extraction(
        text_value("InvoiceId", "INV-1001"),
        amount_value("InvoiceTotal", money("1250.00")),
        text_value("CustomerName", "ACME Supply Co."),
        *extra,
    )


def fields(evidence: object) -> list[str]:
    return [v.field for v in evidence.values]  # type: ignore[attr-defined]


def test_full_match_yields_evidence() -> None:
    evidence, notes = validate_invoice_extraction(good(), INVOICE, CUSTOMER, normalize)
    assert evidence is not None
    assert evidence.item_id == INVOICE.item_id
    assert evidence.document_id == "doc-1"
    assert fields(evidence) == ["InvoiceId", "InvoiceTotal", "CustomerName"]
    assert notes == ()


def test_payable_uses_vendor_name() -> None:
    result = extraction(
        text_value("InvoiceId", "UT-77"),
        amount_value("InvoiceTotal", money("1200.00")),
        text_value("VendorName", "Gamma Utilities"),
        text_value("CustomerName", "Someone Else"),
    )
    evidence, notes = validate_invoice_extraction(result, BILL, VENDOR, normalize)
    assert evidence is not None
    assert fields(evidence) == ["InvoiceId", "InvoiceTotal", "VendorName"]
    assert notes == ()


@dataclass(frozen=True)
class GateCase:
    id_text: str | None
    total: Money | None
    gate_open: bool
    note: str


GATE = [
    GateCase("INV-1001", money("1250.00"), True, ""),
    GateCase("inv 1001", money("1250.00"), True, ""),
    GateCase("INV-001001", money("1250.00"), True, ""),
    GateCase("INV1001", money("1250.00"), True, ""),
    GateCase("INV-1002", money("1250.00"), False, "does not match item document number"),
    GateCase("INV-101", money("1250.00"), False, "does not match item document number"),
    GateCase("INV-1001", money("1250.01"), False, "does not equal item total"),
    GateCase("INV-1001", money("1250.00", "EUR"), False, "does not equal item total"),
    GateCase("INV-1001", None, False, "no usable InvoiceTotal"),
    GateCase(None, money("1250.00"), False, "no usable InvoiceId"),
    GateCase(None, None, False, "no usable InvoiceId"),
]


@pytest.mark.parametrize("case", GATE, ids=lambda c: f"{c.id_text}|{c.total}")
def test_gate_requires_id_and_exact_total(case: GateCase) -> None:
    values = []
    if case.id_text is not None:
        values.append(text_value("InvoiceId", case.id_text))
    if case.total is not None:
        values.append(amount_value("InvoiceTotal", case.total))
    values.append(text_value("CustomerName", "Acme Supply Co"))
    evidence, notes = validate_invoice_extraction(extraction(*values), INVOICE, CUSTOMER, normalize)
    assert (evidence is not None) is case.gate_open
    if case.gate_open:
        assert notes == ()
    else:
        assert any(case.note in n for n in notes)
        assert any("both InvoiceId and InvoiceTotal" in n for n in notes)


def test_name_below_threshold_is_dropped_with_a_note() -> None:
    result = extraction(
        text_value("InvoiceId", "INV-1001"),
        amount_value("InvoiceTotal", money("1250.00")),
        text_value("CustomerName", "Completely Different Ltd"),
    )
    evidence, notes = validate_invoice_extraction(result, INVOICE, CUSTOMER, normalize)
    assert evidence is not None
    assert fields(evidence) == ["InvoiceId", "InvoiceTotal"]
    assert any("not similar enough" in n for n in notes)


def test_name_threshold_is_a_parameter() -> None:
    result = extraction(
        text_value("InvoiceId", "INV-1001"),
        amount_value("InvoiceTotal", money("1250.00")),
        text_value("CustomerName", "Acme Supply Company"),
    )
    strict, _ = validate_invoice_extraction(
        result, INVOICE, CUSTOMER, normalize, name_threshold_permille=950
    )
    lenient, _ = validate_invoice_extraction(
        result, INVOICE, CUSTOMER, normalize, name_threshold_permille=700
    )
    assert strict is not None and "CustomerName" not in fields(strict)
    assert lenient is not None and "CustomerName" in fields(lenient)


def test_missing_name_is_noted_not_fatal() -> None:
    result = extraction(
        text_value("InvoiceId", "INV-1001"), amount_value("InvoiceTotal", money("1250.00"))
    )
    evidence, notes = validate_invoice_extraction(result, INVOICE, CUSTOMER, normalize)
    assert evidence is not None
    assert notes == ("document has no usable CustomerName",)


def test_extractor_flagged_amount_never_validates() -> None:
    result = replace(
        extraction(
            text_value("InvoiceId", "INV-1001"),
            amount_value("InvoiceTotal", money("1250.00")),
            text_value("CustomerName", "Acme Supply Co"),
        ),
        notes=(ExtractionNote("InvoiceTotal", "structured amount disagrees with printed text"),),
    )
    evidence, notes = validate_invoice_extraction(result, INVOICE, CUSTOMER, normalize)
    assert evidence is None
    assert any("extractor note on InvoiceTotal" in n for n in notes)
    assert any("no usable InvoiceTotal" in n for n in notes)


def test_notes_are_never_evidence() -> None:
    result = replace(good(), notes=(ExtractionNote("InvoiceDate", "no valueDate"),))
    evidence, notes = validate_invoice_extraction(result, INVOICE, CUSTOMER, normalize)
    assert evidence is not None
    assert "InvoiceDate" not in fields(evidence)
    assert any("extractor note on InvoiceDate" in n for n in notes)


def test_dates_are_evidence_only_when_equal() -> None:
    result = good(
        date_value("InvoiceDate", INVOICE.issue_date),
        date_value("DueDate", date(2030, 1, 1)),
    )
    evidence, notes = validate_invoice_extraction(result, INVOICE, CUSTOMER, normalize)
    assert evidence is not None
    assert "InvoiceDate" in fields(evidence)
    assert "DueDate" not in fields(evidence)
    assert any("DueDate 2030-01-01 differs" in n for n in notes)


def test_item_without_document_number_cannot_be_validated() -> None:
    nameless = item(CUSTOMER, "1250.00")
    assert nameless.doc_number is None
    evidence, notes = validate_invoice_extraction(good(), nameless, CUSTOMER, normalize)
    assert evidence is None
    assert any("no document number" in n for n in notes)


def test_credit_documents_compare_magnitudes() -> None:
    credit: OpenItem = item(VENDOR, "50.00", doc_number="CR-5", kind=ItemKind.VENDOR_CREDIT)
    printed_negative = extraction(
        text_value("InvoiceId", "CR-5"),
        amount_value("InvoiceTotal", money("-50.00")),
        text_value("VendorName", "Gamma Utilities"),
    )
    evidence, _ = validate_invoice_extraction(printed_negative, credit, VENDOR, normalize)
    assert evidence is not None
    # A negative printed total is not accepted for a non-credit item.
    wrong_kind, _ = validate_invoice_extraction(
        extraction(
            text_value("InvoiceId", "UT-77"),
            amount_value("InvoiceTotal", money("-1200.00")),
        ),
        BILL,
        VENDOR,
        normalize,
    )
    assert wrong_kind is None


def test_validation_is_deterministic() -> None:
    first = validate_invoice_extraction(good(), INVOICE, CUSTOMER, normalize)
    second = validate_invoice_extraction(good(), INVOICE, CUSTOMER, normalize)
    assert first == second


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("INV-0042", "INV42"),
        ("inv 42", "INV42"),
        ("INV42", "INV42"),
        ("0042", "42"),
        ("0", "0"),
        ("00", "0"),
        ("A-0100-B-007", "A100B7"),
        ("\uff29\uff2e\uff36-12", "INV12"),
        ("", ""),
    ],
)
def test_canonical_reference(raw: str, expected: str) -> None:
    assert canonical_reference(raw) == expected


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("acme", "acme", 1000),
        ("", "", 0),
        ("acme", "", 0),
        ("abcd", "abce", 750),
        ("supply acme", "acme supply", 1000),
        ("acme supply co", "acme supply company", 1000 - (1000 * 5) // 19),
    ],
)
def test_name_similarity_is_integer_arithmetic(a: str, b: str, expected: int) -> None:
    score = name_similarity_permille(a, b)
    assert isinstance(score, int)
    assert score == expected


def test_default_threshold_accepts_punctuation_only_difference() -> None:
    assert (
        name_similarity_permille(normalize("ACME Supply Co."), normalize("Acme Supply Co"))
        >= DEFAULT_NAME_THRESHOLD_PERMILLE
    )
