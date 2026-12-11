"""Deterministic validation of extracted invoice fields against the ledger's own records.

An extraction is a claim by a model about a document. It becomes evidence only for the part a
rule can check against what the ledger already holds, with no tolerance and no judgement:

* ``InvoiceId`` must equal the item's document number after canonicalisation;
* ``InvoiceTotal`` must equal the item's total exactly (same currency, same minor units);
* the counterparty name must be close enough to the item's counterparty, measured with an
  integer edit distance.

``InvoiceId`` and ``InvoiceTotal`` together are the gate: a document that does not match the
item on both says nothing about it, so nothing from it is returned. The name is additional
evidence and is dropped, with a note, when it is not similar enough. A field the extractor
itself flagged (its structured amount disagreed with the printed text) is never validated.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Mapping
from typing import Final

from rapidfuzz.distance import Levenshtein

from ledger.contracts.providers import InvoiceExtraction
from ledger.domain import (
    Counterparty,
    Direction,
    ExtractedValue,
    ItemDocumentEvidence,
    OpenItem,
)

DEFAULT_NAME_THRESHOLD_PERMILLE: Final = 850
_NON_ALNUM: Final = re.compile(r"[^0-9A-Z]+")
_DIGITS: Final = re.compile(r"\d+")


def canonical_reference(text: str) -> str:
    """Upper-case alphanumerics only, with leading zeros removed from each digit run.

    ``INV-0042``, ``inv 42`` and ``INV42`` are the same reference; ``42`` and ``142`` are not.
    """
    folded = _NON_ALNUM.sub("", unicodedata.normalize("NFKC", text).upper())
    return _DIGITS.sub(lambda m: m.group().lstrip("0") or "0", folded)


def name_similarity_permille(left: str, right: str) -> int:
    """``1000 - 1000 * distance / longest`` on token-sorted text, in integers.

    ``rapidfuzz`` returns an integer edit distance; no floating-point score is used, so the
    outcome of a comparison is identical on every platform.
    """
    a = " ".join(sorted(left.split()))
    b = " ".join(sorted(right.split()))
    longest = max(len(a), len(b))
    if longest == 0:
        return 0
    return 1000 - (1000 * Levenshtein.distance(a, b)) // longest


def validate_invoice_extraction(
    extraction: InvoiceExtraction,
    item: OpenItem,
    counterparty: Counterparty,
    normalizer_name: Callable[[str], str],
    *,
    name_threshold_permille: int = DEFAULT_NAME_THRESHOLD_PERMILLE,
) -> tuple[ItemDocumentEvidence | None, tuple[str, ...]]:
    """Return the evidence an extraction supports for ``item`` and the reasons for the rest.

    ``None`` means the document does not match the item and contributes nothing. The notes are
    for the reviewer and the audit trail; they are stable text with no timestamps.
    """
    notes: list[str] = []
    fields: dict[str, ExtractedValue] = {}
    flagged: set[str] = set()
    for note in extraction.notes:
        flagged.add(note.field)
        notes.append(f"extractor note on {note.field}: {note.message}")
    for value in extraction.values:
        fields.setdefault(value.field, value)

    accepted: list[ExtractedValue] = []

    invoice_id = fields.get("InvoiceId")
    if item.doc_number is None:
        notes.append("item has no document number: InvoiceId cannot be validated")
        id_ok = False
    elif invoice_id is None or "InvoiceId" in flagged:
        notes.append("document has no usable InvoiceId")
        id_ok = False
    elif canonical_reference(invoice_id.text) == canonical_reference(item.doc_number):
        accepted.append(invoice_id)
        id_ok = True
    else:
        notes.append(
            f"InvoiceId {invoice_id.text!r} does not match item document number {item.doc_number!r}"
        )
        id_ok = False

    total = fields.get("InvoiceTotal")
    if total is None or total.amount is None or "InvoiceTotal" in flagged:
        notes.append("document has no usable InvoiceTotal")
        total_ok = False
    else:
        # Credit documents are printed with either sign; ledger items hold the magnitude.
        extracted = abs(total.amount) if item.kind.is_credit else total.amount
        if extracted == item.total:
            accepted.append(total)
            total_ok = True
        else:
            notes.append(
                f"InvoiceTotal {total.amount.format()} does not equal item total "
                f"{item.total.format()}"
            )
            total_ok = False

    if not (id_ok and total_ok):
        notes.append("document does not match the item on both InvoiceId and InvoiceTotal")
        return None, tuple(notes)

    name_field = "CustomerName" if item.direction is Direction.RECEIVABLE else "VendorName"
    party = fields.get(name_field)
    if party is None or name_field in flagged:
        notes.append(f"document has no usable {name_field}")
    else:
        similarity = name_similarity_permille(
            normalizer_name(party.text), normalizer_name(counterparty.display_name)
        )
        if similarity >= name_threshold_permille:
            accepted.append(party)
        else:
            notes.append(
                f"{name_field} {party.text!r} is not similar enough to "
                f"{counterparty.display_name!r} ({similarity} < {name_threshold_permille} permille)"
            )

    _optional_date(fields, flagged, "InvoiceDate", item.issue_date, accepted=accepted, notes=notes)
    if item.due_date is not None:
        _optional_date(fields, flagged, "DueDate", item.due_date, accepted=accepted, notes=notes)

    evidence = ItemDocumentEvidence(
        item_id=item.item_id, document_id=extraction.document_id, values=tuple(accepted)
    )
    return evidence, tuple(notes)


def _optional_date(
    fields: Mapping[str, ExtractedValue],
    flagged: set[str],
    name: str,
    expected: object,
    *,
    accepted: list[ExtractedValue],
    notes: list[str],
) -> None:
    value = fields.get(name)
    if value is None or value.date_value is None or name in flagged:
        return
    if value.date_value == expected:
        accepted.append(value)
    else:
        notes.append(f"{name} {value.date_value} differs from the item's {expected}")


__all__ = [
    "DEFAULT_NAME_THRESHOLD_PERMILLE",
    "canonical_reference",
    "name_similarity_permille",
    "validate_invoice_extraction",
]
