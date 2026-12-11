"""File ingest contract (implemented by ``ledger.ingest``).

Bank statements: OFX 1.x (SGML) and 2.x (XML), QFX, ISO 20022 CAMT.053, and CSV through a
mapping profile. Open items (AR/AP) and counterparties: CSV through an items profile.

Parsers are pure: bytes in, records out, with a ``ParseError`` naming the file, line and field
for anything malformed. A statement that carries opening and closing balances must satisfy
``opening + sum(transactions) == closing`` exactly or the import fails with
``StatementIntegrityError``; a silently truncated file is worse than a rejected one.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ledger.domain import BankTransaction, Counterparty, OpenItem
from ledger.money import Money


class StatementFormat(StrEnum):
    OFX = "ofx"  # includes QFX
    CAMT053 = "camt053"
    CSV = "csv"


@dataclass(frozen=True, slots=True)
class StatementAccount:
    external_id: str  # account number digest / IBAN digest; never the raw number in logs
    display_name: str
    currency: str


@dataclass(frozen=True, slots=True)
class ParsedStatement:
    format: StatementFormat
    account: StatementAccount
    transactions: tuple[BankTransaction, ...]  # account_id is "" until the caller assigns it
    period_start: date | None
    period_end: date | None
    opening_balance: Money | None
    closing_balance: Money | None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ParsedItems:
    items: tuple[OpenItem, ...]
    counterparties: tuple[Counterparty, ...]
    warnings: tuple[str, ...] = ()


# ============================================================================================
# Mapping profiles (TOML files, validated by these models)
# ============================================================================================


class _Profile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class CsvDialect(_Profile):
    delimiter: str = Field(default=",", min_length=1, max_length=1)
    quotechar: str = Field(default='"', min_length=1, max_length=1)
    encoding: str = "utf-8-sig"
    skip_rows: int = Field(default=0, ge=0)  # rows before the header
    header: bool = True


class NumberFormat(_Profile):
    decimal_separator: Literal[".", ","] = "."
    group_separator: Literal[",", ".", " ", "'", ""] = ","

    @model_validator(mode="after")
    def _distinct(self) -> NumberFormat:
        if self.decimal_separator == self.group_separator:
            raise ValueError("decimal and group separators must differ")
        return self


class AmountColumns(_Profile):
    """Either one signed ``amount`` column or separate ``debit`` / ``credit`` columns."""

    convention: Literal["signed", "debit_credit"]
    amount: str | None = None
    # For "signed": True when the file reports outflows as positive numbers.
    outflow_positive: bool = False
    debit: str | None = None  # money out
    credit: str | None = None  # money in

    @model_validator(mode="after")
    def _columns(self) -> AmountColumns:
        if self.convention == "signed" and not self.amount:
            raise ValueError("signed convention requires 'amount'")
        if self.convention == "debit_credit" and not (self.debit and self.credit):
            raise ValueError("debit_credit convention requires 'debit' and 'credit'")
        return self


class BankCsvProfile(_Profile):
    """How to read one bank's CSV export."""

    name: str
    dialect: CsvDialect = CsvDialect()
    numbers: NumberFormat = NumberFormat()
    date_column: str
    date_format: str  # strptime format, e.g. "%m/%d/%Y"
    value_date_column: str | None = None
    description_columns: tuple[str, ...] = Field(min_length=1)  # joined with a single space
    amounts: AmountColumns
    currency: str | None = None  # fixed currency for the file
    currency_column: str | None = None
    reference_column: str | None = None
    counterparty_column: str | None = None
    check_number_column: str | None = None
    # Stable id column if the bank provides one; otherwise ids are fingerprints of
    # (account, date, amount, description) plus an occurrence index for identical rows.
    id_column: str | None = None
    balance_column: str | None = None  # running balance, used for integrity checks if present

    @model_validator(mode="after")
    def _currency(self) -> BankCsvProfile:
        if (self.currency is None) == (self.currency_column is None):
            raise ValueError("set exactly one of 'currency' or 'currency_column'")
        return self


class ItemsCsvProfile(_Profile):
    """How to read an AR/AP open-items export (invoices, bills, rent charges)."""

    name: str
    dialect: CsvDialect = CsvDialect()
    numbers: NumberFormat = NumberFormat()
    direction: Literal["receivable", "payable"]
    kind_column: str | None = None
    kind: Literal["invoice", "bill", "rent_charge", "credit_memo", "vendor_credit", "other"] = (
        "invoice"
    )
    id_column: str
    doc_number_column: str | None = None
    counterparty_id_column: str
    counterparty_name_column: str
    issue_date_column: str
    due_date_column: str | None = None
    date_format: str
    total_column: str
    open_amount_column: str | None = None  # defaults to total when absent
    currency: str | None = None
    currency_column: str | None = None
    memo_columns: tuple[str, ...] = ()
    reference_columns: tuple[str, ...] = ()  # PO number, unit, lease, job columns
    terms_net_days_column: str | None = None

    @model_validator(mode="after")
    def _currency(self) -> ItemsCsvProfile:
        if (self.currency is None) == (self.currency_column is None):
            raise ValueError("set exactly one of 'currency' or 'currency_column'")
        return self


# ============================================================================================
# Parser protocol
# ============================================================================================


class StatementParser(Protocol):
    """Bank statement and open-item file parsers.

    CSV files carry no account identity; callers pass ``account_reference`` (a label such as
    the account's last digits) so two accounts exported through one profile stay distinct.
    Without it the identity is derived from the profile name and a warning is returned.
    """

    def parse_statements(
        self,
        content: bytes,
        *,
        filename: str,
        profile: BankCsvProfile | None = None,
        account_reference: str | None = None,
    ) -> tuple[ParsedStatement, ...]:
        """Every statement of the file, in file order. CAMT.053 files routinely carry one
        ``Stmt`` per account and day, and OFX files may carry several statement responses.
        A profile selects CSV (always exactly one statement)."""
        ...

    def parse_statement(
        self,
        content: bytes,
        *,
        filename: str,
        profile: BankCsvProfile | None = None,
        account_reference: str | None = None,
    ) -> ParsedStatement:
        """Detects OFX/QFX/CAMT.053 from content; CSV requires ``profile``. Raises
        ``ParseError`` when the file holds more than one statement."""
        ...

    def parse_items(
        self, content: bytes, *, filename: str, profile: ItemsCsvProfile
    ) -> ParsedItems: ...
