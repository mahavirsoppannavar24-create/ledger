from __future__ import annotations

import pytest

from ledger.contracts.ingest import StatementFormat
from ledger.errors import ParseError
from ledger.ingest.detect import detect_statement_format


@pytest.mark.parametrize(
    ("content", "fmt", "variant"),
    [
        (b"OFXHEADER:100\nDATA:OFXSGML\n\n<OFX>", StatementFormat.OFX, "ofx-sgml"),
        (b"\xef\xbb\xbfOFXHEADER:100\r\nDATA:OFXSGML\r\n", StatementFormat.OFX, "ofx-sgml"),
        (b'<?xml version="1.0"?>\n<?OFX OFXHEADER="200"?>\n<OFX>', StatementFormat.OFX, "ofx-xml"),
        (b"<OFX>\n<SIGNONMSGSRSV1>", StatementFormat.OFX, "ofx-sgml-headerless"),
        (
            b'<?xml version="1.0"?><Document xmlns="'
            b'urn:iso:std:iso:20022:tech:xsd:camt.053.001.04">',
            StatementFormat.CAMT053,
            "camt.053.001.04",
        ),
    ],
)
def test_detects(content: bytes, fmt: StatementFormat, variant: str) -> None:
    detected = detect_statement_format(content, filename="f")
    assert (detected.format, detected.variant) == (fmt, variant)


def test_qfx_extension_does_not_matter() -> None:
    a = detect_statement_format(b"OFXHEADER:100\n", filename="a.qfx")
    b = detect_statement_format(b"OFXHEADER:100\n", filename="a.txt")
    assert a == b


@pytest.mark.parametrize("content", [b"", b"a,b\n1,2\n", b"<html></html>", b"%PDF-1.7"])
def test_rejects_unknown(content: bytes) -> None:
    with pytest.raises(ParseError):
        detect_statement_format(content, filename="f")


@pytest.mark.parametrize("version", ["02", "03", "04", "05", "06", "07", "08"])
def test_all_supported_camt_versions(version: str) -> None:
    ns = f"urn:iso:std:iso:20022:tech:xsd:camt.053.001.{version}"
    detected = detect_statement_format(f'<Document xmlns="{ns}">'.encode(), filename="f")
    assert detected.variant == f"camt.053.001.{version}"
