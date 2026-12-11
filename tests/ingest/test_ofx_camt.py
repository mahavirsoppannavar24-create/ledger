"""Parsing of the handwritten OFX/QFX and CAMT.053 samples."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date

import pytest

from ledger.contracts.ingest import StatementFormat
from ledger.domain import EvidenceSource, SourceSystem, TxnStatus
from ledger.ingest import FileStatementParser
from ledger.ingest.ofx import parse_ofx_date
from testkit.builders import money


def test_ofx_sgml_statement(parser: FileStatementParser, read: Callable[[str], bytes]) -> None:
    statement = parser.parse_statement(read("sgml_basic.ofx"), filename="sgml_basic.ofx")
    assert statement.format is StatementFormat.OFX
    assert statement.account.currency == "USD"
    assert statement.account.external_id.startswith("acct_")
    assert "123456789012" not in statement.account.display_name
    assert statement.period_start == date(2026, 3, 1)
    assert statement.period_end == date(2026, 3, 31)
    assert statement.opening_balance is None
    assert statement.closing_balance == money("5937.50")
    assert any("no opening balance" in w for w in statement.warnings)

    first, second, third = statement.transactions
    assert first.amount == money("1250.00")
    assert first.booked_date == date(2026, 3, 3)
    assert first.description == "ACME SUPPLY CO INV-1001 PAYMENT"
    assert first.status is TxnStatus.POSTED
    assert first.source.system is SourceSystem.FILE
    assert first.source.external_id == "2026030301"
    assert first.account_id == ""
    assert second.amount == money("-300.50")
    assert second.check_number == "1042"
    assert second.reference == "R-77"
    # Entities are decoded and the CHARSET 1252 byte is read as e-acute.
    assert third.description == "AT&T WIRELESS R&D Café SERVICE FEE"


def test_ofx_xml_statement(parser: FileStatementParser, read: Callable[[str], bytes]) -> None:
    statement = parser.parse_statement(read("xml_basic.ofx"), filename="xml_basic.ofx")
    assert statement.account.currency == "EUR"
    assert statement.closing_balance == money("3000.10", "EUR")
    first, second = statement.transactions
    assert first.amount == money("2400.00", "EUR")
    # The calendar date as written is kept: no timezone shift from [+1:CET].
    assert first.booked_date == date(2026, 3, 2)
    assert first.counterparty_name == "Muster Mieter GmbH"
    assert first.description == "Muster Mieter GmbH Miete Maerz & Nebenkosten"
    assert second.description == "Stadtwerke"


def test_qfx_credit_card_statement(
    parser: FileStatementParser, read: Callable[[str], bytes]
) -> None:
    statement = parser.parse_statement(read("card.qfx"), filename="card.qfx")
    assert statement.format is StatementFormat.OFX
    assert statement.closing_balance == money("-1500.00")
    assert [t.amount for t in statement.transactions] == [money("-45.10"), money("200.00")]


def test_camt053_v02(parser: FileStatementParser, read: Callable[[str], bytes]) -> None:
    statement = parser.parse_statement(read("camt053_v02.xml"), filename="camt053_v02.xml")
    assert statement.format is StatementFormat.CAMT053
    assert statement.account.currency == "EUR"
    assert statement.opening_balance == money("1000.00", "EUR")
    assert statement.closing_balance == money("2099.75", "EUR")
    assert statement.period_start == date(2026, 3, 1)
    assert statement.period_end == date(2026, 3, 31)
    credit, debit, pending = statement.transactions
    assert credit.amount == money("1500.00", "EUR")
    assert credit.counterparty_name == "Beta Industries"
    assert credit.reference == "E2E-1"
    assert credit.booked_date == date(2026, 3, 2)
    assert debit.amount == money("-400.25", "EUR")
    assert debit.counterparty_name == "Gamma Utilities"
    assert debit.check_number == "0042"
    assert debit.reference is None  # NOTPROVIDED is not a reference
    assert [(r.reference, r.provenance.source) for r in debit.remittance] == [
        ("U-77", EvidenceSource.BANK_STRUCTURED)
    ]
    assert pending.status is TxnStatus.PENDING
    assert statement.warnings == ()


def test_camt053_v08_batch_entry(parser: FileStatementParser, read: Callable[[str], bytes]) -> None:
    statement = parser.parse_statement(read("camt053_v08.xml"), filename="camt053_v08.xml")
    assert statement.account.currency == "USD"
    assert statement.opening_balance == money("10000.00")
    assert statement.closing_balance == money("14900.01")
    batch, fee = statement.transactions
    assert batch.amount == money("5000.00")
    assert batch.counterparty_name == "Delta Holdings"
    references = [line.reference for line in batch.remittance]
    # Both structured document numbers, both end-to-end ids and the creditor reference.
    assert "INV-3001" in references
    assert "INV-3002" in references
    assert "RF18539007547034" in references
    assert {"E1", "E2"} <= set(references)
    structured = {line.reference: line for line in batch.remittance}
    assert structured["INV-3001"].amount == money("2000.00")
    assert structured["INV-3002"].amount == money("1500.00")
    assert all(r.provenance.source is EvidenceSource.BANK_STRUCTURED for r in batch.remittance)
    assert all(r.provenance.extractor_version == "camt.053.001.08" for r in batch.remittance)
    assert fee.amount == money("-99.99")
    assert fee.booked_date == date(2026, 3, 20)


def test_ids_are_stable_across_reparse(
    parser: FileStatementParser, read: Callable[[str], bytes]
) -> None:
    for name in (
        "sgml_basic.ofx",
        "xml_basic.ofx",
        "card.qfx",
        "camt053_v02.xml",
        "camt053_v08.xml",
    ):
        first = parser.parse_statement(read(name), filename=name)
        second = parser.parse_statement(read(name), filename="renamed-" + name)
        assert first == second


def test_version_changes_with_content_and_not_with_ids(read: Callable[[str], bytes]) -> None:
    parser = FileStatementParser()
    original = read("xml_basic.ofx")
    edited = original.replace(b"Stadtwerke", b"Stadtwerke AG")
    a = parser.parse_statement(original, filename="x.ofx").transactions[1]
    b = parser.parse_statement(edited, filename="x.ofx").transactions[1]
    assert a.txn_id == b.txn_id
    assert a.version != b.version


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("20260315", date(2026, 3, 15)),
        ("20260315120000", date(2026, 3, 15)),
        ("20260315120000.123", date(2026, 3, 15)),
        ("20260315235959[-5:EST]", date(2026, 3, 15)),
        ("20260315000000.000[+9:JST]", date(2026, 3, 15)),
    ],
)
def test_ofx_date_forms(text: str, expected: date) -> None:
    assert parse_ofx_date(text) == expected


@pytest.mark.parametrize("text", ["", "2026", "20261301", "20260230", "2026-03-15", "abcdefgh"])
def test_ofx_date_rejects(text: str) -> None:
    with pytest.raises(ValueError, match="date"):
        parse_ofx_date(text)
