"""Malformed statements fail with the exact line and field, and nothing is partially imported."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import pytest

from ledger.errors import ParseError, StatementIntegrityError
from ledger.ingest import FileStatementParser


@dataclass(frozen=True)
class Case:
    sample: str
    old: str
    new: str
    line: int | None
    field: str | None
    message: str


CASES = {
    "ofx-sgml-bad-date": Case(
        "sgml_basic.ofx",
        "<DTPOSTED>20260305120000",
        "<DTPOSTED>20261305120000",
        53,
        "STMTTRN/DTPOSTED",
        "not a valid calendar date",
    ),
    "ofx-xml-bad-date-form": Case(
        "xml_basic.ofx",
        "<DTPOSTED>20260315</DTPOSTED>",
        "<DTPOSTED>2026-03-15</DTPOSTED>",
        35,
        "STMTTRN/DTPOSTED",
        "is not an OFX date",
    ),
    "ofx-sgml-duplicate-fitid": Case(
        "sgml_basic.ofx",
        "<FITID>2026030502",
        "<FITID>2026030301",
        55,
        "STMTTRN/FITID",
        "first used on line 47",
    ),
    "ofx-xml-duplicate-fitid": Case(
        "xml_basic.ofx", "<FITID>X-2", "<FITID>X-1", 37, "STMTTRN/FITID", "first used on line 29"
    ),
    "ofx-sgml-missing-currency": Case(
        "sgml_basic.ofx", "<CURDEF>USD\n", "", 33, "STMTRS/CURDEF", "no currency"
    ),
    "ofx-xml-missing-currency": Case(
        "xml_basic.ofx", "<CURDEF>EUR</CURDEF>", "", 15, "STMTRS/CURDEF", "no currency"
    ),
    "ofx-sgml-unknown-currency": Case(
        "sgml_basic.ofx", "<CURDEF>USD", "<CURDEF>XXQ", 34, "CURDEF", "unknown currency code 'XXQ'"
    ),
    "ofx-xml-malformed-currency": Case(
        "xml_basic.ofx", "<CURDEF>EUR", "<CURDEF>EU1", 16, "CURDEF", "unknown currency code 'EU1'"
    ),
    "ofx-sgml-missing-amount": Case(
        "sgml_basic.ofx", "<TRNAMT>-300.50\n", "", 51, "STMTTRN/TRNAMT", "missing TRNAMT"
    ),
    "ofx-sgml-bad-amount": Case(
        "sgml_basic.ofx",
        "<TRNAMT>-300.50",
        "<TRNAMT>12x",
        54,
        "STMTTRN/TRNAMT",
        "cannot read amount",
    ),
    "ofx-xml-not-well-formed": Case("xml_basic.ofx", "</STMTRS>", "", 44, None, "malformed XML"),
    "camt-bad-date": Case(
        "camt053_v08.xml",
        "<Dt>2026-03-05</Dt></BookgDt>",
        "<Dt>2026-03-5x</Dt></BookgDt>",
        34,
        "Ntry/BookgDt/Dt",
        "not an ISO 8601 date",
    ),
    "camt-missing-currency": Case(
        "camt053_v08.xml",
        '<Amt Ccy="USD">99.99',
        "<Amt>99.99",
        72,
        "Ntry/Amt/@Ccy",
        "no currency",
    ),
    "camt-unknown-currency": Case(
        "camt053_v08.xml",
        '<Amt Ccy="USD">99.99',
        '<Amt Ccy="ZZZ">99.99',
        72,
        "Ntry/Amt/@Ccy",
        "unknown currency code 'ZZZ'",
    ),
    "camt-duplicate-reference": Case(
        "camt053_v02.xml",
        "<AcctSvcrRef>S2",
        "<AcctSvcrRef>S1",
        54,
        "Ntry/AcctSvcrRef",
        "first used on line 39",
    ),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_parse_error_location(
    name: str, parser: FileStatementParser, read: Callable[[str], bytes]
) -> None:
    case = CASES[name]
    original = read(case.sample).decode("latin-1")
    assert case.old in original, "the sample no longer contains the text this case edits"
    broken = original.replace(case.old, case.new, 1).encode("latin-1")
    with pytest.raises(ParseError) as raised:
        parser.parse_statement(broken, filename="broken")
    error = raised.value
    assert error.source == "broken"
    assert error.line == case.line
    assert error.field == case.field
    assert case.message in str(error)


def test_unbalanced_camt_statement(
    parser: FileStatementParser, read: Callable[[str], bytes]
) -> None:
    broken = read("camt053_v08.xml").replace(b"14900.01", b"14900.02")
    with pytest.raises(StatementIntegrityError) as raised:
        parser.parse_statement(broken, filename="broken.xml")
    message = str(raised.value)
    assert "opening 10000.00 USD" in message
    assert "= 14900.01 USD" in message
    assert "closing 14900.02 USD" in message
    assert "difference" in message


def test_truncated_ofx_is_refused(
    parser: FileStatementParser, read: Callable[[str], bytes]
) -> None:
    text = read("sgml_basic.ofx").decode("latin-1")
    cut = text[: text.index("</BANKTRANLIST>")].encode("latin-1")
    with pytest.raises(ParseError, match="unexpected end of file") as raised:
        parser.parse_statement(cut, filename="cut.ofx")
    assert raised.value.field == "BANKTRANLIST"
    assert raised.value.line == 40


def test_doctype_is_refused(parser: FileStatementParser, read: Callable[[str], bytes]) -> None:
    text = read("camt053_v02.xml").decode()
    hostile = text.replace("<Document", '<!DOCTYPE d [<!ENTITY x "boom">]><Document', 1).encode()
    with pytest.raises(ParseError, match="refused for safety"):
        parser.parse_statement(hostile, filename="hostile.xml")


def test_unrecognised_content_names_the_alternative(parser: FileStatementParser) -> None:
    with pytest.raises(ParseError, match="CSV mapping profile"):
        parser.parse_statement(b"hello,world\n1,2\n", filename="plain.csv")


@pytest.mark.parametrize(
    "document",
    [
        b'<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.01"/>',
        b'<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.09"/>',
        b'<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.052.001.08"/>',
    ],
)
def test_unsupported_camt_messages_are_refused(
    document: bytes, parser: FileStatementParser
) -> None:
    with pytest.raises(ParseError, match=r"camt\.05"):
        parser.parse_statement(document, filename="x.xml")


def test_ofx_error_status_is_reported(
    parser: FileStatementParser, read: Callable[[str], bytes]
) -> None:
    text = read("xml_basic.ofx").decode()
    failing = text.replace(
        "<STATUS><CODE>0</CODE><SEVERITY>INFO</SEVERITY></STATUS>\n      <STMTRS>",
        "<STATUS><CODE>2000</CODE><SEVERITY>ERROR</SEVERITY></STATUS>\n      <STMTRS>",
    )
    assert failing != text
    with pytest.raises(ParseError, match="2000"):
        parser.parse_statement(failing.encode(), filename="status.ofx")


def test_multiple_statements_need_parse_statements(
    parser: FileStatementParser, read: Callable[[str], bytes]
) -> None:
    text = read("camt053_v02.xml").decode()
    start = text.index("    <Stmt>")
    end = text.index("</BkToCstmrStmt>")
    block = text[start:end]
    second = block.replace("STMT-0001", "STMT-0002").replace(
        "DE89 3704 0044 0532 0130 00", "FR14 2004 1010 0505 0001 3M02 606"
    )
    doubled = (text[:end] + second + text[end:]).encode()
    statements = parser.parse_statements(doubled, filename="two.xml")
    assert len(statements) == 2
    assert statements[0].account.external_id != statements[1].account.external_id
    with pytest.raises(ParseError, match="2 statements"):
        parser.parse_statement(doubled, filename="two.xml")


def test_content_after_the_closing_tag_is_refused(
    parser: FileStatementParser, read: Callable[[str], bytes]
) -> None:
    padded = read("sgml_basic.ofx") + b"\n<STMTTRN>\n"
    with pytest.raises(ParseError):
        parser.parse_statement(padded, filename="padded.ofx")


def test_entity_expansion_is_refused(
    parser: FileStatementParser, read: Callable[[str], bytes]
) -> None:
    text = read("xml_basic.ofx").decode()
    bomb = text.replace(
        "<OFX>",
        '<!DOCTYPE OFX [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]><OFX>',
        1,
    )
    with pytest.raises(ParseError, match="refused for safety"):
        parser.parse_statement(bomb.encode(), filename="bomb.ofx")


def test_bom_and_crlf_line_endings_are_accepted(
    parser: FileStatementParser, read: Callable[[str], bytes]
) -> None:
    original = read("xml_basic.ofx")
    converted = b"\xef\xbb\xbf" + original.replace(b"\n", b"\r\n")
    assert parser.parse_statement(converted, filename="c.ofx") == parser.parse_statement(
        original, filename="c.ofx"
    )
