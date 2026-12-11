"""File ingest: OFX/QFX, CAMT.053 and CSV statements; CSV open-item exports.

``build_statement_parser()`` returns the ``StatementParser`` the application wires in. Parsers
are pure functions of the bytes they are given (and the profile, for CSV).
"""

from __future__ import annotations

from ledger.contracts.ingest import (
    BankCsvProfile,
    ItemsCsvProfile,
    ParsedItems,
    ParsedStatement,
    StatementFormat,
    StatementParser,
)
from ledger.errors import ParseError
from ledger.ingest import camt053, csv_bank, csv_items, ofx
from ledger.ingest.detect import DetectedFormat, detect_statement_format
from ledger.ingest.profiles import check_bank_profile, check_items_profile

__all__ = ["FileStatementParser", "build_statement_parser"]


class FileStatementParser:
    """Implements ``StatementParser`` for files (OFX/QFX, CAMT.053, CSV with a profile)."""

    def parse_statements(
        self,
        content: bytes,
        *,
        filename: str,
        profile: BankCsvProfile | None = None,
        account_reference: str | None = None,
    ) -> tuple[ParsedStatement, ...]:
        if profile is not None:
            check_bank_profile(profile, source=filename)
            return (
                csv_bank.parse_bank_csv(
                    content,
                    filename=filename,
                    profile=profile,
                    account_reference=account_reference,
                ),
            )
        detected = self._detect(content, filename)
        if detected.format is StatementFormat.CAMT053:
            return camt053.parse_camt053(content, filename=filename, variant=detected.variant)
        return ofx.parse_ofx(content, filename=filename, variant=detected.variant)

    def parse_statement(
        self,
        content: bytes,
        *,
        filename: str,
        profile: BankCsvProfile | None = None,
        account_reference: str | None = None,
    ) -> ParsedStatement:
        """Detects OFX/QFX/CAMT.053 from content; CSV requires ``profile``.

        A profile always selects CSV. Raises ``ParseError`` when the file holds more than one
        statement; use ``parse_statements`` for those.
        """
        statements = self.parse_statements(
            content, filename=filename, profile=profile, account_reference=account_reference
        )
        if len(statements) != 1:
            raise ParseError(
                f"file contains {len(statements)} statements; parse them with parse_statements",
                source=filename,
            )
        return statements[0]

    def parse_items(
        self, content: bytes, *, filename: str, profile: ItemsCsvProfile
    ) -> ParsedItems:
        check_items_profile(profile, source=filename)
        return csv_items.parse_items_csv(content, filename=filename, profile=profile)

    @staticmethod
    def _detect(content: bytes, filename: str) -> DetectedFormat:
        return detect_statement_format(content, filename=filename)


def build_statement_parser() -> StatementParser:
    return FileStatementParser()
