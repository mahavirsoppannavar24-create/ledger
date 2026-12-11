"""Bank statement CSV import driven by a ``BankCsvProfile``."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from ledger.canonical import digest
from ledger.contracts.ingest import (
    BankCsvProfile,
    ParsedStatement,
    StatementAccount,
    StatementFormat,
)
from ledger.domain import BankTransaction, TxnStatus
from ledger.errors import ParseError, StatementIntegrityError
from ledger.ingest._common import (
    account_external_id,
    checked_currency,
    collapse,
    make_transaction,
    money_from_decimal,
)
from ledger.ingest._csv import CsvRow, CsvTable, parse_date_cell, parse_number, read_table
from ledger.money import Money


def parse_bank_csv(
    content: bytes,
    *,
    filename: str,
    profile: BankCsvProfile,
    account_reference: str | None = None,
) -> ParsedStatement:
    warnings: list[str] = []
    table = read_table(content, profile.dialect, source=filename)
    cols = _Columns.resolve(table, profile)

    if account_reference:
        account_key = account_reference
    else:
        account_key = f"csv-profile:{profile.name}"
        warnings.append(
            "no account reference supplied: the account identity is derived from the profile "
            f"name {profile.name!r}, so exports of different accounts through this profile "
            "would share one identity"
        )
    account_id = account_external_id(account_key)

    currency: str | None = (
        checked_currency(profile.currency, source=filename, line=None, field="currency")
        if profile.currency
        else None
    )
    parsed: list[tuple[CsvRow, Money, date, str]] = []  # row, amount, booked, description
    transactions: list[BankTransaction] = []
    seen_ids: dict[str, int] = {}
    occurrences: dict[str, int] = {}

    for row in table.rows:
        if cols.currency is not None:
            row_currency = checked_currency(
                row.get(cols.currency),
                source=filename,
                line=row.line,
                field=profile.currency_column or "currency_column",
            )
            if currency is None:
                currency = row_currency
            elif row_currency != currency:
                raise ParseError(
                    f"statement mixes currencies ({currency} and {row_currency}); "
                    "export one currency per file",
                    source=filename,
                    line=row.line,
                    field=profile.currency_column,
                )
        assert currency is not None
        booked = parse_date_cell(
            row, cols.date, profile.date_format, source=filename, field=profile.date_column
        )
        assert booked is not None
        value_date = (
            parse_date_cell(
                row,
                cols.value_date,
                profile.date_format,
                source=filename,
                field=profile.value_date_column or "value_date_column",
                required=False,
            )
            if cols.value_date is not None
            else None
        )
        amount = money_from_decimal(
            _row_amount(row, cols, profile, filename),
            currency,
            source=filename,
            line=row.line,
            field=cols.amount_field,
        )
        description = collapse(" ".join(p for i in cols.description if (p := row.get(i))))

        if cols.id is not None:
            external_id = row.get(cols.id)
            if not external_id:
                raise ParseError(
                    "transaction id is empty",
                    source=filename,
                    line=row.line,
                    field=profile.id_column,
                )
            if external_id in seen_ids:
                raise ParseError(
                    f"duplicate transaction id {external_id!r} (first on line "
                    f"{seen_ids[external_id]})",
                    source=filename,
                    line=row.line,
                    field=profile.id_column,
                )
            seen_ids[external_id] = row.line
        else:
            # Identical rows (two coffees, same day, same amount) get distinct ids by file
            # order. Stable as long as re-exports contain the same rows in the same order.
            fingerprint = digest([account_id, booked, amount, description])[:16]
            index = occurrences.get(fingerprint, 0)
            occurrences[fingerprint] = index + 1
            external_id = f"fp_{fingerprint}_{index}"

        transactions.append(
            make_transaction(
                account_external_id=account_id,
                source_external_id=external_id,
                status=TxnStatus.POSTED,
                booked_date=booked,
                amount=amount,
                description=description,
                value_date=value_date,
                counterparty_name=_optional(row, cols.counterparty),
                reference=_optional(row, cols.reference),
                check_number=_optional(row, cols.check_number),
            )
        )
        parsed.append((row, amount, booked, description))

    if currency is None:
        raise ParseError(
            "cannot determine the statement currency of a file without transactions",
            source=filename,
            field=profile.currency_column,
        )
    if not transactions:
        warnings.append("file contains no transactions")

    opening = closing = None
    if cols.balance is not None and parsed:
        opening, closing = _check_running_balance(parsed, cols.balance, profile, currency, filename)
    elif cols.balance is None:
        warnings.append("no balance column in the profile: balance integrity was not checked")

    dates = [t.booked_date for t in transactions]
    return ParsedStatement(
        format=StatementFormat.CSV,
        account=StatementAccount(
            external_id=account_id,
            display_name=f"{profile.name} {account_id[5:11]}",
            currency=currency,
        ),
        transactions=tuple(transactions),
        period_start=min(dates) if dates else None,
        period_end=max(dates) if dates else None,
        opening_balance=opening,
        closing_balance=closing,
        warnings=tuple(warnings),
    )


def _optional(row: CsvRow, index: int | None) -> str | None:
    if index is None:
        return None
    return row.get(index) or None


@dataclass(frozen=True, slots=True)
class _Columns:
    """Column indices resolved once against the file's header."""

    date: int
    value_date: int | None
    description: tuple[int, ...]
    amount: int | None
    debit: int | None
    credit: int | None
    amount_field: str
    currency: int | None
    reference: int | None
    counterparty: int | None
    check_number: int | None
    id: int | None
    balance: int | None

    @classmethod
    def resolve(cls, table: CsvTable, profile: BankCsvProfile) -> _Columns:
        def at(ref: str | None, key: str) -> int | None:
            return None if ref is None else table.index(ref, key=key)

        amounts = profile.amounts
        return cls(
            date=table.index(profile.date_column, key="date_column"),
            value_date=at(profile.value_date_column, "value_date_column"),
            description=tuple(
                table.index(ref, key=f"description_columns[{i}]")
                for i, ref in enumerate(profile.description_columns)
            ),
            amount=at(amounts.amount, "amounts.amount"),
            debit=at(amounts.debit, "amounts.debit"),
            credit=at(amounts.credit, "amounts.credit"),
            amount_field=amounts.amount or amounts.debit or "amounts",
            currency=at(profile.currency_column, "currency_column"),
            reference=at(profile.reference_column, "reference_column"),
            counterparty=at(profile.counterparty_column, "counterparty_column"),
            check_number=at(profile.check_number_column, "check_number_column"),
            id=at(profile.id_column, "id_column"),
            balance=at(profile.balance_column, "balance_column"),
        )


def _row_amount(row: CsvRow, cols: _Columns, profile: BankCsvProfile, source: str) -> Decimal:
    numbers = profile.numbers
    if profile.amounts.convention == "signed":
        assert cols.amount is not None
        value = parse_number(
            row, cols.amount, numbers, source=source, field=profile.amounts.amount or "amount"
        )
        return -value if profile.amounts.outflow_positive else value

    assert cols.debit is not None and cols.credit is not None
    debit_field, credit_field = profile.amounts.debit or "debit", profile.amounts.credit or "credit"
    debit = (
        parse_number(row, cols.debit, numbers, source=source, field=debit_field)
        if row.get(cols.debit)
        else None
    )
    credit = (
        parse_number(row, cols.credit, numbers, source=source, field=credit_field)
        if row.get(cols.credit)
        else None
    )
    if debit is None and credit is None:
        raise ParseError(
            "neither the debit nor the credit column has a value",
            source=source,
            line=row.line,
            field=debit_field,
        )
    for cell, name in ((debit, debit_field), (credit, credit_field)):
        if cell is not None and cell < 0:
            raise ParseError(
                f"negative value in {name!r}: debit and credit columns hold unsigned amounts",
                source=source,
                line=row.line,
                field=name,
            )
    if debit and credit:
        raise ParseError(
            "both the debit and the credit column are non-zero",
            source=source,
            line=row.line,
            field=debit_field,
        )
    return (credit or Decimal(0)) - (debit or Decimal(0))


def _check_running_balance(
    parsed: list[tuple[CsvRow, Money, date, str]],
    balance_index: int,
    profile: BankCsvProfile,
    currency: str,
    source: str,
) -> tuple[Money, Money]:
    """Verify the running balance column against the amounts.

    Files list rows oldest-first or newest-first; both chains are tried and the one with fewer
    breaks is reported on. A break means a missing, reordered or edited row.
    """
    field = profile.balance_column or "balance_column"
    balances: list[Money] = []
    for row, _, _, _ in parsed:
        balances.append(
            money_from_decimal(
                parse_number(row, balance_index, profile.numbers, source=source, field=field),
                currency,
                source=source,
                line=row.line,
                field=field,
            )
        )
    amounts = [amount for _, amount, _, _ in parsed]

    ascending_breaks = [
        i for i in range(1, len(parsed)) if balances[i] != balances[i - 1] + amounts[i]
    ]
    descending_breaks = [
        i for i in range(1, len(parsed)) if balances[i - 1] != balances[i] + amounts[i - 1]
    ]
    if len(ascending_breaks) <= len(descending_breaks):
        order, breaks = "oldest first", ascending_breaks
    else:
        order, breaks = "newest first", descending_breaks
    if breaks:
        i = breaks[0]
        row = parsed[i][0]
        previous = parsed[i - 1][0]
        raise StatementIntegrityError(
            f"{source}:{row.line} [{field}]: running balance breaks (rows read {order}): "
            f"balance {balances[i]} on line {row.line} does not follow balance "
            f"{balances[i - 1]} on line {previous.line} and the amounts between them; "
            f"{len(breaks)} break(s) in total. A row is missing, edited or out of order.",
            details={
                "source": source,
                "line": row.line,
                "field": field,
                "breaks": len(breaks),
                "order": order,
            },
        )
    if order == "oldest first":
        return balances[0] - amounts[0], balances[-1]
    return balances[-1] - amounts[-1], balances[0]
