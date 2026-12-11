"""Helpers shared by every statement and item parser."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Final

from ledger.canonical import content_id, digest
from ledger.domain import (
    BankTransaction,
    RemittanceLine,
    SourceRef,
    SourceSystem,
    TxnStatus,
)
from ledger.errors import (
    MoneyError,
    ParseError,
    StatementIntegrityError,
    UnknownCurrencyError,
)
from ledger.money import Money, money_sum, parse_amount_text

STATEMENT_LINE: Final = "statement_line"
_WHITESPACE: Final = re.compile(r"\s+")


def collapse(text: str) -> str:
    """Trim and collapse every run of whitespace to one space."""
    return _WHITESPACE.sub(" ", text).strip()


def join_text(parts: Iterable[str | None]) -> str:
    """Join non-empty parts with one space, dropping exact repeats (NAME == MEMO is common)."""
    seen: list[str] = []
    for part in parts:
        cleaned = collapse(part or "")
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    return " ".join(seen)


def account_external_id(raw_identifier: str) -> str:
    """Stable account identity derived from the number the bank prints.

    The raw number is never stored. The digest is an identifier, not a secret: account numbers
    are low-entropy and could be recovered by enumeration, so this protects against accidental
    exposure in logs and exports, not against an attacker holding the database.
    """
    return "acct_" + hashlib.sha256(raw_identifier.encode("utf-8")).hexdigest()[:16]


def money_from_decimal(
    value: Decimal, currency: str, *, source: str, line: int | None, field: str
) -> Money:
    try:
        return Money.from_decimal(value, currency)
    except UnknownCurrencyError as exc:
        raise ParseError(str(exc), source=source, line=line, field=field) from None
    except MoneyError as exc:
        raise ParseError(str(exc), source=source, line=line, field=field) from None


def checked_currency(code: str, *, source: str, line: int | None, field: str) -> str:
    """Validate an ISO 4217 code against the registry; returns it upper-cased."""
    candidate = code.strip().upper()
    try:
        Money.zero(candidate).to_decimal()
    except MoneyError as exc:
        raise ParseError(
            f"unknown currency code {code.strip()!r}: {exc.message}",
            source=source,
            line=line,
            field=field,
        ) from None
    return candidate


def parse_amount(
    text: str,
    *,
    decimal_separator: str,
    group_separator: str | None,
    source: str,
    line: int | None,
    field: str,
) -> Decimal:
    try:
        return parse_amount_text(
            text, decimal_separator=decimal_separator, group_separator=group_separator
        )
    except (MoneyError, ValueError) as exc:
        raise ParseError(
            f"cannot read amount {text.strip()!r}: {exc}", source=source, line=line, field=field
        ) from None


def make_transaction(
    *,
    account_external_id: str,
    source_external_id: str,
    status: TxnStatus,
    booked_date: date,
    amount: Money,
    description: str,
    value_date: date | None = None,
    counterparty_name: str | None = None,
    reference: str | None = None,
    check_number: str | None = None,
    remittance: tuple[RemittanceLine, ...] = (),
) -> BankTransaction:
    """Build a transaction with its deterministic identifiers.

    ``txn_id`` depends on the statement account and the source's own id, never on the ledger
    bank account the caller later assigns, so re-importing a file (or an overlapping one) maps
    onto the same ids. ``version`` hashes the record with the caller-assigned fields blanked.
    """
    blank = BankTransaction(
        txn_id=content_id("txn", account_external_id, source_external_id),
        account_id="",
        source=SourceRef(
            system=SourceSystem.FILE,
            scope=account_external_id,
            external_type=STATEMENT_LINE,
            external_id=source_external_id,
        ),
        status=status,
        booked_date=booked_date,
        amount=amount,
        description=description,
        version="",
        value_date=value_date,
        counterparty_name=counterparty_name,
        reference=reference,
        check_number=check_number,
        remittance=remittance,
    )
    return replace(blank, version=digest(blank)[:16])


def check_balance_integrity(
    *,
    source: str,
    opening: Money | None,
    closing: Money | None,
    transactions: Sequence[BankTransaction],
    currency: str,
) -> None:
    """``opening + sum(posted) == closing`` exactly, when both balances are explicit.

    Deriving one balance from the other would make the check vacuous, so it is skipped (and the
    caller records a warning) unless the file states both.
    """
    if opening is None or closing is None:
        return
    posted = money_sum((t.amount for t in transactions if t.status is TxnStatus.POSTED), currency)
    expected = opening + posted
    if expected != closing:
        difference = closing - expected
        raise StatementIntegrityError(
            f"{source}: statement does not balance: opening {opening} + booked transactions "
            f"{posted} = {expected}, but the file states closing {closing} "
            f"(difference {difference}). The file may be truncated or edited; "
            "nothing was imported.",
            details={
                "source": source,
                "opening_minor": opening.minor,
                "transactions_minor": posted.minor,
                "closing_minor": closing.minor,
                "difference_minor": difference.minor,
                "currency": currency,
            },
        )
