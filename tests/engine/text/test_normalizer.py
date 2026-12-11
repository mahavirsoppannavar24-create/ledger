"""Normalisation stage: one rule at a time, on hand-built records."""

from __future__ import annotations

from dataclasses import replace

from hypothesis import given
from hypothesis import strategies as st

from engine.text.text_kit import document, normalizer, remittance, run_stages
from ledger.config.ruleset import NormalizationRules, ReferencePattern, Ruleset
from ledger.contracts.engine import NormalizedTxn, RefKind, StrippedSpan
from ledger.domain import CounterpartyRole, EvidenceSource, Provenance, RemittanceLine
from ledger.engine.normalize import PROCESSOR_PREFIX_RULE, RuleNormalizer
from testkit.builders import counterparty, example_ruleset, item, txn


def _one(
    ruleset: Ruleset,
    description: str,
    *,
    reference: str | None = None,
    check_number: str | None = None,
) -> NormalizedTxn:
    t = txn("10.00", description, reference=reference, check_number=check_number)
    return normalizer(ruleset).normalize_transactions([t], [])[0]


def _refs(n: NormalizedTxn) -> set[tuple[str, str, str]]:
    return {(r.canonical, r.kind.value, r.source.value) for r in n.refs}


# -- cleaning ----------------------------------------------------------------------------------


def test_processor_prefixes_longest_first_repeated_at_start_only(ruleset: Ruleset) -> None:
    n = _one(ruleset, "ACH CREDIT ZELLE PAYMENT FROM Acme Plumbing")
    assert n.stripped == (
        StrippedSpan(PROCESSOR_PREFIX_RULE, "ACH CREDIT"),
        StrippedSpan(PROCESSOR_PREFIX_RULE, "ZELLE PAYMENT FROM"),
    )
    assert n.cleaned_text == "ACME PLUMBING"
    assert n.payer_name == "ACME PLUMBING"


def test_prefix_inside_text_or_word_is_not_removed(ruleset: Ruleset) -> None:
    assert _one(ruleset, "REFUND ACH CREDIT").stripped == ()
    acheson = _one(ruleset, "ACHESON SUPPLY")
    assert acheson.stripped == ()
    assert acheson.payer_name == "ACHESON SUPPLY"


def test_noise_runs_before_prefixes_and_is_recorded(ruleset: Ruleset) -> None:
    n = _one(ruleset, "12/01 ORIG CO NAME:Home Depot Inc CO ID:1234567890 TRACE #123456789")
    assert [s.rule for s in n.stripped] == [
        "ach_trace",
        "ach_company_id",
        "date_stamp",
        PROCESSOR_PREFIX_RULE,
    ]
    assert n.cleaned_text == "HOME DEPOT INC"
    assert n.payer_name == "HOME DEPOT"


def test_empty_and_all_noise_descriptions(ruleset: Ruleset) -> None:
    for description in ("", "   ", "ACH CREDIT", "12/01 TRACE 1234567", "PAYMENT INVOICE THE"):
        n = _one(ruleset, description)
        assert n.payer_name is None
        assert n.payer_tokens == ()
        assert n.refs == ()


def test_unicode_and_accents_fold_like_bank_feeds(ruleset: Ruleset) -> None:
    n = _one(ruleset, "Virement Société Générale Café")
    assert n.cleaned_text == "VIREMENT SOCIETE GENERALE CAFE"
    assert normalizer(ruleset).normalize_name("Société Générale") == "SOCIETE GENERALE"


# -- references --------------------------------------------------------------------------------


def test_text_references_with_leading_zeros(ruleset: Ruleset) -> None:
    n = _one(ruleset, "ACME CORP INV-000123")
    assert _refs(n) == {("123", "invoice", "bank_text"), ("INV123", "generic", "bank_text")}
    assert n.cleaned_text == "ACME CORP INV-000123"  # reference punctuation kept
    assert n.payer_name == "ACME"


def test_glued_keyword_references_need_digits(ruleset: Ruleset) -> None:
    # "PO" + "RTLAND" and "STE" + "VENS" are words, not references; "PO12345" is one.
    n = _one(ruleset, "PORTLAND GAS STEVENS PO12345")
    assert _refs(n) == {("12345", "po", "bank_text")}
    assert n.payer_name == "PORTLAND GAS STEVENS"


def test_structured_reference_and_check_number(ruleset: Ruleset) -> None:
    n = _one(ruleset, "CHECK DEPOSIT", reference="E2E-REF-0042", check_number="000457")
    assert ("457", "check", "bank_structured") in _refs(n)
    assert ("E2EREF42", "generic", "bank_structured") in _refs(n)


def test_refs_shorter_than_pattern_minimum_are_dropped() -> None:
    rules = NormalizationRules(
        processor_prefixes=(),
        noise_patterns=(),
        legal_suffixes=(),
        stopwords=(),
        reference_patterns=(
            ReferencePattern(kind="invoice", regex=r"\bINV\s*(\d+)\b", min_length=4),
        ),
    )
    norm = RuleNormalizer(rules)
    out = norm.normalize_transactions([txn("1", "INV 0012 INV 12345")], [])[0]
    assert {r.canonical for r in out.refs} == {"12345"}


def test_remittance_lines_keep_their_source_and_provenance(ruleset: Ruleset) -> None:
    t = txn("500.00", "WIRE IN ACME")
    llm = remittance(t, ["INV-0123"], EvidenceSource.LLM_INTERPRETED)
    doc = remittance(t, ["INV-0123"], EvidenceSource.DOCUMENT_EXTRACTED)
    structured_line = RemittanceLine(
        reference="INV-0456",
        provenance=Provenance(
            source=EvidenceSource.BANK_STRUCTURED, extractor="camt053", extractor_version="1"
        ),
    )
    t2 = replace(t, remittance=(structured_line,))
    n = normalizer(ruleset).normalize_transactions([t2], [llm, doc])[0]
    by_key = {(r.canonical, r.kind, r.source): r for r in n.refs}
    llm_ref = by_key[("123", RefKind.INVOICE, EvidenceSource.LLM_INTERPRETED)]
    assert llm_ref.provenance == llm.lines[0].provenance
    assert ("123", RefKind.INVOICE, EvidenceSource.DOCUMENT_EXTRACTED) in by_key
    # The whole line value is a token too, classified by the pattern that spans it.
    assert ("INV123", RefKind.INVOICE, EvidenceSource.LLM_INTERPRETED) in by_key
    assert ("456", RefKind.INVOICE, EvidenceSource.BANK_STRUCTURED) in by_key
    # Sorted by (canonical, kind, source) and de-duplicated on that key.
    keys = [(r.canonical, r.kind, r.source) for r in n.refs]
    assert keys == sorted(set(keys))


def test_min_length_applies_after_zero_stripping(ruleset: Ruleset) -> None:
    # "INV-0007" -> invoice number "7" is below the invoice pattern's minimum of 3; the whole
    # value "INV7" survives.
    n = _one(ruleset, "ACME INV-0007")
    assert ("7", "invoice", "bank_text") not in _refs(n)
    assert ("INV7", "generic", "bank_text") in _refs(n)


def test_refs_are_independent_of_remittance_order(ruleset: Ruleset) -> None:
    t = txn("500.00", "WIRE IN")
    a = remittance(t, ["INV-0007", "A-77"], EvidenceSource.LLM_INTERPRETED, payer="Acme")
    b = remittance(t, ["INV-0007"], EvidenceSource.DOCUMENT_EXTRACTED, payer="Acme Corp")
    norm = normalizer(ruleset)
    assert norm.normalize_transactions([t], [a, b]) == norm.normalize_transactions([t], [b, a])


# -- payer name and memo -----------------------------------------------------------------------


def test_payer_precedence(ruleset: Ruleset) -> None:
    norm = normalizer(ruleset)
    t = txn("50.00", "ACH CREDIT BIG BOX STORES RENT", counterparty_name="Big Box Stores, Inc.")
    structured = norm.normalize_transactions([t], [])[0]
    assert structured.payer_name == "BIG BOX STORES"
    assert structured.memo_tokens == frozenset({"RENT"})

    t2 = txn("50.00", "DEPOSIT 4471")
    deterministic = remittance(t2, [], EvidenceSource.DOCUMENT_EXTRACTED, payer="Corner Cafe LLC")
    llm = remittance(t2, [], EvidenceSource.LLM_INTERPRETED, payer="Another Name")
    from_remittance = norm.normalize_transactions([t2], [llm, deterministic])[0]
    assert from_remittance.payer_name == "CORNER CAFE"  # deterministic before LLM
    assert from_remittance.memo_tokens == frozenset({"4471"})

    residual = norm.normalize_transactions(
        [txn("50.00", "MOBILE DEPOSIT J SMITH UNIT 4B 2231")], []
    )[0]
    # Short tokens, numbers and the unit reference are not part of a name read from text.
    assert residual.payer_name == "SMITH"
    assert residual.payer_tokens == ("SMITH",)
    assert ("4B", "unit", "bank_text") in _refs(residual)
    assert residual.memo_tokens == frozenset({"2231"})


def test_numeric_and_suffix_only_names(ruleset: Ruleset) -> None:
    norm = normalizer(ruleset)
    assert norm.normalize_name("THE HOME DEPOT") == norm.normalize_name("Home Depot, Inc.")
    assert norm.normalize_name("Acme L.L.C.") == "ACME"
    assert norm.normalize_name("LLC") == "LLC"  # nothing but a suffix: kept, not erased
    assert norm.normalize_name("The Company") == "THE COMPANY"
    assert norm.normalize_name("1234") == "1234"
    assert norm.normalize_name("7-Eleven") == "7 ELEVEN"
    assert norm.normalize_name("AT&T") == norm.normalize_name("AT and T")
    # Free text consisting only of a legal suffix yields no payer at all.
    assert _one(ruleset, "LLC").payer_name is None


names = st.lists(
    st.sampled_from([*"ACEILMNOT &.-'4", "L L C", " INC", "THE ", "CO", " AND "]), max_size=20
).map("".join)


_NORM = normalizer(example_ruleset())


@given(names)
def test_normalize_name_is_idempotent(raw: str) -> None:
    once = _NORM.normalize_name(raw)
    assert _NORM.normalize_name(once) == once


@given(st.text(max_size=30))
def test_residual_payer_names_are_fixed_points_of_normalize_name(raw: str) -> None:
    payer = _NORM.normalize_transactions([txn("1", raw)], [])[0].payer_name
    if payer is not None:
        assert _NORM.normalize_name(payer) == payer


# -- items -------------------------------------------------------------------------------------


def test_items_name_refs_documents_and_memo(ruleset: Ruleset) -> None:
    vendor = counterparty("Northwind Traders, Ltd.", role=CounterpartyRole.VENDOR)
    bill = item(
        vendor,
        "812.40",
        doc_number="B-000771",
        references=("PO 4410", "JOB-17"),
        memo="March rent for unit 4B",
    )
    doc = document(bill, VendorName="Northwind Trading", InvoiceId="B-771", PurchaseOrder="4410")
    run = run_stages(ruleset, items=[bill], counterparties=[vendor], documents=[doc])
    n = run.items[0]
    assert n.name == "NORTHWIND TRADERS"
    assert n.name_tokens == ("NORTHWIND", "TRADERS")
    assert n.extra_names == ("NORTHWIND TRADING",)
    assert n.doc_ref == "B771"
    keys = {(r.canonical, r.kind.value, r.source.value) for r in n.refs}
    assert ("B771", "doc_number", "file_import") in keys
    assert ("4410", "po", "file_import") in keys
    assert ("JOB17", "generic", "file_import") in keys
    assert ("B771", "invoice", "document_extracted") in keys
    assert ("4410", "po", "document_extracted") in keys
    doc_ref = next(r for r in n.refs if r.source is EvidenceSource.DOCUMENT_EXTRACTED)
    assert doc_ref.provenance is not None and doc_ref.provenance.document_id == "d" * 64
    assert n.memo_tokens == frozenset({"MARCH", "RENT", "FOR", "UNIT", "4B"})


def test_short_doc_numbers_are_still_the_items_identity(ruleset: Ruleset) -> None:
    cp = counterparty("Acme")
    n = run_stages(ruleset, items=[item(cp, "5", doc_number="07")], counterparties=[cp]).items[0]
    assert n.doc_ref == "7"
    assert [(r.canonical, r.kind) for r in n.refs] == [("7", RefKind.DOC_NUMBER)]


def test_one_result_per_input_in_input_order(ruleset: Ruleset) -> None:
    cps = [counterparty(f"Party {i}") for i in range(3)]
    items = [item(cps[i % 3], str(10 + i), doc_number=f"N{i}") for i in range(7)][::-1]
    txns = [txn(str(i + 1), f"PAYMENT {i}") for i in range(9)][::-1]
    run = run_stages(ruleset, txns=txns, items=items, counterparties=cps)
    assert [n.txn_id for n in run.txns] == [t.txn_id for t in txns]
    assert [n.item_id for n in run.items] == [i.item_id for i in items]
