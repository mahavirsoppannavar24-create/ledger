"""Statement format detection by content sniffing.

File names and extensions are not trusted: banks serve OFX as ``.qfx``, ``.ofx``, ``.txt``, and
CAMT as ``.xml`` or ``.camt``. Detection reads only the first few kilobytes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

from ledger.contracts.ingest import StatementFormat
from ledger.errors import ParseError

SNIFF_BYTES: Final = 8192
SUPPORTED_CAMT_VERSIONS: Final = tuple(f"{n:02d}" for n in range(2, 9))

_OFX_SGML_RE: Final = re.compile(rb"OFXHEADER\s*:\s*100\b")
_OFX_BARE_RE: Final = re.compile(rb"<OFX\s*>", re.IGNORECASE)
_CAMT_NS_RE: Final = re.compile(rb"urn:iso:std:iso:20022:tech:xsd:camt\.(\d{3})\.001\.(\d{2})")


@dataclass(frozen=True, slots=True)
class DetectedFormat:
    format: StatementFormat
    # "ofx-sgml", "ofx-xml", "ofx-sgml-headerless" or "camt.053.001.NN"
    variant: str

    @property
    def camt_version(self) -> str | None:
        return self.variant.rsplit(".", 1)[-1] if self.format is StatementFormat.CAMT053 else None


def _strip_bom(data: bytes) -> bytes:
    for bom in (b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff"):
        if data.startswith(bom):
            return data[len(bom) :]
    return data


def detect_statement_format(content: bytes, *, filename: str) -> DetectedFormat:
    """Identify OFX/QFX or CAMT.053 from content; raises ``ParseError`` for anything else.

    CSV cannot be sniffed (any text is "CSV"); callers must pass a profile for it.
    """
    head = _strip_bom(content[:SNIFF_BYTES]).lstrip()
    if _OFX_SGML_RE.match(head):
        return DetectedFormat(StatementFormat.OFX, "ofx-sgml")
    if head.startswith(b"<?OFX") or (head.startswith(b"<?xml") and b"<?OFX" in head):
        return DetectedFormat(StatementFormat.OFX, "ofx-xml")
    camt = _CAMT_NS_RE.search(head)
    if camt is not None:
        message_type, version = camt.group(1).decode(), camt.group(2).decode()
        if message_type != "053":
            raise ParseError(
                f"ISO 20022 message camt.{message_type} is not a statement; "
                "import a camt.053 bank-to-customer statement",
                source=filename,
            )
        if version not in SUPPORTED_CAMT_VERSIONS:
            raise ParseError(
                f"camt.053.001.{version} is not supported "
                f"(supported: camt.053.001.{SUPPORTED_CAMT_VERSIONS[0]} to "
                f"camt.053.001.{SUPPORTED_CAMT_VERSIONS[-1]})",
                source=filename,
            )
        return DetectedFormat(StatementFormat.CAMT053, f"camt.053.001.{version}")
    if _OFX_BARE_RE.match(head):
        return DetectedFormat(StatementFormat.OFX, "ofx-sgml-headerless")
    raise ParseError(
        "unrecognised statement format: expected OFX/QFX (OFXHEADER:100 or <?OFX) or camt.053; "
        "pass a CSV mapping profile for delimited files",
        source=filename,
    )
