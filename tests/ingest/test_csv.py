"""Bank statement and open-item CSV import through the example profiles and in-code profiles."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any

import pytest

from ledger.contracts.ingest import BankCsvProfile, ItemsCsvProfile, StatementFormat
from ledger.domain import CounterpartyRole, Direction, ItemKind, SourceSystem
from ledger.errors import ParseError, StatementIntegrityError
from ledger.ingest import FileStatementParser
from testkit.builders import money


def bank(**overrides: Any) -> BankCsvProfile:
    base: dict[str, Any] = {
        "name": "unit",
        "date_column": "Date",
        "date_format": "%Y-%m-%d",
        "description_columns": ["Text"],
        "currency": "USD",
        "amounts": {"convention": "signed", "amount": "Amt"},
        "numbers": {"decimal_separator": ".", "group_separator": ","},
    }
    base.update(overrides)
    return BankCsvProfile.model_validate(base)


def parse_bank(text: str, profile: BankCsvProfile, parser: FileStatementParser) -> Any:
    return parser.parse_statement(
        text.encode("utf-8"), filename="in.csv", profile=profile, account_reference="acct-1"
    )


def test_signed_us_format(
    parser: FileStatementParser,
    read: Callable[[str], bytes],
    bank_profile: Callable[[str], BankCsvProfile],
) -> None:
    statement = parser.parse_statement(
        read("bank_signed_us.csv"),
        filename="bank_signed_us.csv",
        profile=bank_profile("bank-signed-us"),
    )
    assert statement.format is StatementFormat.CSV
    assert statement.account.currency == "USD"
    assert [t.amount for t in statement.transactions] == [
        money("1250.00"),
        money("-300.50"),
        money("-4.25"),
        money("-4.25"),
    ]
    first = statement.transactions[0]
    assert first.booked_date == date(2026, 3, 2)
    assert first.description == "ACME SUPPLY CO, INV-1001 payment"
    assert first.reference == "R1"
    assert first.source.system is SourceSystem.FILE
    # Running balance: opening is derived from the first balance and amount.
    assert statement.opening_balance == money("5000.00")
    assert statement.closing_balance == money("5941.00")
    assert any("no account reference" in w for w in statement.warnings)


def test_identical_lines_get_distinct_stable_ids(
    parser: FileStatementParser,
    read: Callable[[str], bytes],
    bank_profile: Callable[[str], BankCsvProfile],
) -> None:
    profile = bank_profile("bank-signed-us")
    a = parser.parse_statement(read("bank_signed_us.csv"), filename="a.csv", profile=profile)
    b = parser.parse_statement(read("bank_signed_us.csv"), filename="b.csv", profile=profile)
    ids = [t.txn_id for t in a.transactions]
    assert len(set(ids)) == 4
    assert ids == [t.txn_id for t in b.transactions]
    assert a == b


def test_account_reference_separates_identities(
    parser: FileStatementParser,
    read: Callable[[str], bytes],
    bank_profile: Callable[[str], BankCsvProfile],
) -> None:
    profile = bank_profile("bank-signed-us")
    one = parser.parse_statement(
        read("bank_signed_us.csv"), filename="x.csv", profile=profile, account_reference="A"
    )
    two = parser.parse_statement(
        read("bank_signed_us.csv"), filename="x.csv", profile=profile, account_reference="B"
    )
    assert one.account.external_id != two.account.external_id
    assert {t.txn_id for t in one.transactions}.isdisjoint(t.txn_id for t in two.transactions)
    assert not any("no account reference" in w for w in one.warnings)


def test_debit_credit_columns(
    parser: FileStatementParser,
    read: Callable[[str], bytes],
    bank_profile: Callable[[str], BankCsvProfile],
) -> None:
    statement = parser.parse_statement(
        read("bank_debit_credit.csv"),
        filename="bank_debit_credit.csv",
        profile=bank_profile("bank-debit-credit"),
    )
    assert [t.amount for t in statement.transactions] == [
        money("1800.00"),
        money("-64.20"),
        money("0.00"),
    ]
    assert [t.source.external_id for t in statement.transactions] == ["T-100", "T-101", "T-102"]
    assert statement.opening_balance is None
    assert any("balance integrity was not checked" in w for w in statement.warnings)


def test_european_decimal_comma_and_cp1252(
    parser: FileStatementParser,
    read: Callable[[str], bytes],
    bank_profile: Callable[[str], BankCsvProfile],
) -> None:
    statement = parser.parse_statement(
        read("bank_eu.csv"),
        filename="bank_eu.csv",
        profile=bank_profile("bank-european-decimal-comma"),
    )
    assert statement.account.currency == "EUR"
    first, second = statement.transactions
    assert first.amount == money("1234.50", "EUR")
    assert first.description == "Miete März"
    assert first.booked_date == date(2026, 3, 2)
    assert second.amount == money("-89.90", "EUR")
    assert statement.opening_balance == money("4000.00", "EUR")
    assert statement.closing_balance == money("5144.60", "EUR")


def test_descending_running_balance_is_recognised(parser: FileStatementParser) -> None:
    text = "Date,Text,Amt,Bal\n2026-03-03,b,-10.00,90.00\n2026-03-02,a,100.00,100.00\n"
    profile = bank(balance_column="Bal")
    statement = parse_bank(text, profile, parser)
    assert statement.opening_balance == money("0.00")
    assert statement.closing_balance == money("90.00")


def test_broken_running_balance_is_an_integrity_error(parser: FileStatementParser) -> None:
    text = "Date,Text,Amt,Bal\n2026-03-02,a,100.00,100.00\n2026-03-03,b,-10.00,95.00\n"
    with pytest.raises(StatementIntegrityError):
        parse_bank(text, bank(balance_column="Bal"), parser)


def test_outflow_positive_flips_sign(parser: FileStatementParser) -> None:
    text = "Date,Text,Amt\n2026-03-02,card,25.00\n2026-03-03,refund,-5.00\n"
    profile = bank(amounts={"convention": "signed", "amount": "Amt", "outflow_positive": True})
    statement = parse_bank(text, profile, parser)
    assert [t.amount for t in statement.transactions] == [money("-25.00"), money("5.00")]


def test_currency_column_and_mixed_currencies(parser: FileStatementParser) -> None:
    profile = bank(currency=None, currency_column="Cur")
    ok = parse_bank("Date,Text,Amt,Cur\n2026-03-02,a,1.00,eur\n", profile, parser)
    assert ok.account.currency == "EUR"
    with pytest.raises(ParseError, match="statement mixes currencies") as raised:
        parse_bank(
            "Date,Text,Amt,Cur\n2026-03-02,a,1.00,EUR\n2026-03-03,b,1.00,USD\n", profile, parser
        )
    assert raised.value.line == 3
    assert raised.value.field == "Cur"


@pytest.mark.parametrize(
    ("text", "line", "field", "message"),
    [
        ("Date,Text,Amt\n2026-13-01,a,1.00\n", 2, "Date", "date"),
        ("Date,Text,Amt\n2026-03-02,a,1.00\n03/02/2026,b,2.00\n", 3, "Date", "date"),
        ("Date,Text,Amt\n2026-03-02,a,1.0x\n", 2, "Amt", "amount"),
        ("Date,Text,Amt\n2026-03-02,a,1.005\n", 2, "Amt", "decimal"),
        ("Date,Text,Amt\n2026-03-02,a\n", 2, None, "fields"),
        ("Date,Text,Amt,Amt\n2026-03-02,a,1,2\n", 1, "Amt", "duplicate column"),
        ("Date,Text\n2026-03-02,a\n", 1, "amounts.amount", "not found in the header"),
    ],
)
def test_csv_errors_carry_line_and_field(
    text: str, line: int | None, field: str | None, message: str, parser: FileStatementParser
) -> None:
    with pytest.raises(ParseError) as raised:
        parse_bank(text, bank(), parser)
    assert raised.value.line == line
    assert raised.value.field == field
    assert message in str(raised.value)


def test_unknown_currency_in_column(parser: FileStatementParser) -> None:
    profile = bank(currency=None, currency_column="Cur")
    with pytest.raises(ParseError, match="unknown currency code 'QQQ'") as raised:
        parse_bank("Date,Text,Amt,Cur\n2026-03-02,a,1.00,QQQ\n", profile, parser)
    assert raised.value.line == 2
    assert raised.value.field == "Cur"


def test_duplicate_id_column_value(parser: FileStatementParser) -> None:
    profile = bank(id_column="Id")
    text = "Date,Text,Amt,Id\n2026-03-02,a,1.00,X\n2026-03-03,b,2.00,X\n"
    with pytest.raises(ParseError, match="duplicate") as raised:
        parse_bank(text, profile, parser)
    assert raised.value.line == 3
    assert raised.value.field == "Id"


def test_debit_credit_sign_rules(parser: FileStatementParser) -> None:
    profile = bank(amounts={"convention": "debit_credit", "debit": "Out", "credit": "In"})
    both = "Date,Text,Out,In\n2026-03-02,a,1.00,2.00\n"
    with pytest.raises(ParseError, match="both the debit and the credit") as raised:
        parse_bank(both, profile, parser)
    assert raised.value.line == 2
    negative = "Date,Text,Out,In\n2026-03-02,a,-1.00,\n"
    with pytest.raises(ParseError, match="unsigned"):
        parse_bank(negative, profile, parser)
    neither = "Date,Text,Out,In\n2026-03-02,a,,\n"
    with pytest.raises(ParseError, match="neither"):
        parse_bank(neither, profile, parser)


def test_header_less_file_uses_positions(parser: FileStatementParser) -> None:
    profile = bank(
        dialect={"header": False},
        date_column="1",
        description_columns=["2"],
        amounts={"convention": "signed", "amount": "3"},
    )
    statement = parse_bank("2026-03-02,coffee,-3.50\n", profile, parser)
    assert statement.transactions[0].amount == money("-3.50")


# ---------------------------------------------------------------------------------------------
# Open items
# ---------------------------------------------------------------------------------------------


def test_ar_invoices(
    parser: FileStatementParser,
    read: Callable[[str], bytes],
    items_profile: Callable[[str], ItemsCsvProfile],
) -> None:
    result = parser.parse_items(
        read("invoices.csv"), filename="invoices.csv", profile=items_profile("items-ar-invoices")
    )
    first, second = result.items
    assert first.kind is ItemKind.INVOICE
    assert first.direction is Direction.RECEIVABLE
    assert first.doc_number == "INV-1001"
    assert first.total == money("1250.00")
    assert first.open_amount == money("1250.00")
    assert first.issue_date == date(2026, 2, 1)
    assert first.due_date == date(2026, 3, 3)
    assert first.terms is not None and first.terms.net_days == 30
    assert first.references == ("PO-77",)
    assert first.memo == "March order"
    assert second.total == money("400.00")
    assert second.open_amount == money("150.00")
    # Customer C-9 appears twice with two spellings: one counterparty, first name kept.
    assert len(result.counterparties) == 1
    assert result.counterparties[0].display_name == "Acme Supply Co"
    assert result.counterparties[0].role is CounterpartyRole.CUSTOMER
    assert first.counterparty_id == result.counterparties[0].counterparty_id
    joined = " | ".join(result.warnings)
    assert "is named 'Acme Supply Company'" in joined
    assert "zero open amount" in joined


def test_ap_bills_and_vendor_credits(
    parser: FileStatementParser,
    read: Callable[[str], bytes],
    items_profile: Callable[[str], ItemsCsvProfile],
) -> None:
    result = parser.parse_items(
        read("bills.csv"), filename="bills.csv", profile=items_profile("items-ap-bills")
    )
    bill, credit = result.items
    assert bill.kind is ItemKind.BILL and bill.direction is Direction.PAYABLE
    assert bill.total == money("1200.00", "EUR")
    assert bill.issue_date == date(2026, 3, 1)
    assert credit.kind is ItemKind.VENDOR_CREDIT
    # Credit rows are exported negative and held as positive magnitudes.
    assert credit.total == money("50.00", "EUR")
    assert result.counterparties[0].role is CounterpartyRole.VENDOR


def test_items_ids_are_stable_and_versioned(
    parser: FileStatementParser,
    read: Callable[[str], bytes],
    items_profile: Callable[[str], ItemsCsvProfile],
) -> None:
    profile = items_profile("items-ar-invoices")
    a = parser.parse_items(read("invoices.csv"), filename="a.csv", profile=profile)
    b = parser.parse_items(read("invoices.csv"), filename="b.csv", profile=profile)
    assert a == b
    edited = read("invoices.csv").replace(b"1250.00,1250.00", b"1250.00,1000.00")
    c = parser.parse_items(edited, filename="a.csv", profile=profile)
    assert c.items[0].item_id == a.items[0].item_id
    assert c.items[0].version != a.items[0].version


def items(**overrides: Any) -> ItemsCsvProfile:
    base: dict[str, Any] = {
        "name": "unit-items",
        "direction": "receivable",
        "id_column": "Id",
        "counterparty_id_column": "CId",
        "counterparty_name_column": "CName",
        "issue_date_column": "Issued",
        "date_format": "%Y-%m-%d",
        "total_column": "Total",
        "currency": "USD",
    }
    base.update(overrides)
    return ItemsCsvProfile.model_validate(base)


HEADER = "Id,CId,CName,Issued,Total,Open\n"


@pytest.mark.parametrize(
    ("row", "field", "message"),
    [
        ("1,C,Name,2026-03-01,0.00,0.00", "Total", "zero"),
        ("1,C,Name,2026-03-01,10.00,11.00", "Open", "exceeds"),
        ("1,C,Name,2026-03-01,-10.00,-10.00", "Total", "negative"),
        ("1,C,Name,2026-02-30,10.00,10.00", "Issued", "date"),
        ("1,C,Name,2026-03-01,ten,10.00", "Total", "amount"),
        (",C,Name,2026-03-01,10.00,10.00", "Id", "empty"),
    ],
)
def test_items_errors(row: str, field: str, message: str, parser: FileStatementParser) -> None:
    profile = items(open_amount_column="Open")
    with pytest.raises(ParseError) as raised:
        parser.parse_items((HEADER + row + "\n").encode(), filename="i.csv", profile=profile)
    assert raised.value.line == 2
    assert raised.value.field == field
    assert message in str(raised.value)


def test_items_duplicate_id(parser: FileStatementParser) -> None:
    text = HEADER + "1,C,N,2026-03-01,10.00,10.00\n1,C,N,2026-03-02,11.00,11.00\n"
    with pytest.raises(ParseError, match="duplicate") as raised:
        parser.parse_items(
            text.encode(), filename="i.csv", profile=items(open_amount_column="Open")
        )
    assert raised.value.line == 3
    assert raised.value.field == "Id"


def test_items_kind_must_match_direction(parser: FileStatementParser) -> None:
    profile = items(kind="bill")
    with pytest.raises(ParseError, match="receivable"):
        parser.parse_items(
            (HEADER + "1,C,N,2026-03-01,10.00,10.00\n").encode(), filename="i.csv", profile=profile
        )


def test_preamble_rows_and_bom_are_skipped(parser: FileStatementParser) -> None:
    text = "﻿Account export\nGenerated for testing\nDate,Text,Amt\n2026-03-02,a,1.00\n"
    profile = bank(dialect={"skip_rows": 2})
    statement = parser.parse_statement(
        text.encode("utf-8"), filename="x.csv", profile=profile, account_reference="a"
    )
    assert len(statement.transactions) == 1
    # Line numbers in errors count physical lines of the file, preamble included.
    broken = text.replace("1.00", "x")
    with pytest.raises(ParseError) as raised:
        parser.parse_statement(
            broken.encode("utf-8"), filename="x.csv", profile=profile, account_reference="a"
        )
    assert raised.value.line == 4


def test_blank_lines_are_ignored_and_quotes_may_hold_delimiters(
    parser: FileStatementParser,
) -> None:
    text = 'Date,Text,Amt\n\n2026-03-02,"a, b ""quoted""",1.00\n\n'
    statement = parse_bank(text, bank(), parser)
    assert statement.transactions[0].description == 'a, b "quoted"'
