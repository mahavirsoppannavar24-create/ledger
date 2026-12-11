"""AR/AP open-item CSV import driven by an ``ItemsCsvProfile``."""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Final

from ledger.canonical import content_id, digest
from ledger.contracts.ingest import ItemsCsvProfile, ParsedItems
from ledger.domain import (
    Counterparty,
    CounterpartyRole,
    Direction,
    ItemKind,
    OpenItem,
    PaymentTerms,
    SourceRef,
    SourceSystem,
)
from ledger.errors import ParseError
from ledger.ingest._common import checked_currency, collapse, money_from_decimal
from ledger.ingest._csv import CsvRow, CsvTable, parse_date_cell, parse_number, read_table
from ledger.money import Money

_ALLOWED_KINDS: Final[dict[Direction, frozenset[ItemKind]]] = {
    Direction.RECEIVABLE: frozenset(
        {ItemKind.INVOICE, ItemKind.RENT_CHARGE, ItemKind.CREDIT_MEMO, ItemKind.OTHER}
    ),
    Direction.PAYABLE: frozenset({ItemKind.BILL, ItemKind.VENDOR_CREDIT, ItemKind.OTHER}),
}


@dataclass(frozen=True, slots=True)
class _Columns:
    item_id: int
    kind: int | None
    doc_number: int | None
    counterparty_id: int
    counterparty_name: int
    issue_date: int
    due_date: int | None
    total: int
    open_amount: int | None
    currency: int | None
    memo: tuple[int, ...]
    references: tuple[int, ...]
    net_days: int | None

    @classmethod
    def resolve(cls, table: CsvTable, profile: ItemsCsvProfile) -> _Columns:
        def at(ref: str | None, key: str) -> int | None:
            return None if ref is None else table.index(ref, key=key)

        def need(ref: str, key: str) -> int:
            return table.index(ref, key=key)

        return cls(
            item_id=need(profile.id_column, "id_column"),
            kind=at(profile.kind_column, "kind_column"),
            doc_number=at(profile.doc_number_column, "doc_number_column"),
            counterparty_id=need(profile.counterparty_id_column, "counterparty_id_column"),
            counterparty_name=need(profile.counterparty_name_column, "counterparty_name_column"),
            issue_date=need(profile.issue_date_column, "issue_date_column"),
            due_date=at(profile.due_date_column, "due_date_column"),
            total=need(profile.total_column, "total_column"),
            open_amount=at(profile.open_amount_column, "open_amount_column"),
            currency=at(profile.currency_column, "currency_column"),
            memo=tuple(
                table.index(ref, key=f"memo_columns[{i}]")
                for i, ref in enumerate(profile.memo_columns)
            ),
            references=tuple(
                table.index(ref, key=f"reference_columns[{i}]")
                for i, ref in enumerate(profile.reference_columns)
            ),
            net_days=at(profile.terms_net_days_column, "terms_net_days_column"),
        )


def _kind(row: CsvRow, cols: _Columns, profile: ItemsCsvProfile, source: str) -> ItemKind:
    if cols.kind is None:
        kind = ItemKind(profile.kind)
    else:
        raw = row.get(cols.kind)
        normalised = raw.lower().replace(" ", "_").replace("-", "_")
        try:
            kind = ItemKind(normalised)
        except ValueError:
            raise ParseError(
                f"unknown item kind {raw!r}; expected one of "
                f"{', '.join(k.value for k in ItemKind)}",
                source=source,
                line=row.line,
                field=profile.kind_column,
            ) from None
    direction = Direction(profile.direction)
    if kind not in _ALLOWED_KINDS[direction]:
        raise ParseError(
            f"item kind {kind.value!r} cannot be {direction.value}",
            source=source,
            line=row.line,
            field=profile.kind_column or "kind",
        )
    return kind


def parse_items_csv(content: bytes, *, filename: str, profile: ItemsCsvProfile) -> ParsedItems:
    warnings: list[str] = []
    table = read_table(content, profile.dialect, source=filename)
    cols = _Columns.resolve(table, profile)
    direction = Direction(profile.direction)
    role = (
        CounterpartyRole.CUSTOMER if direction is Direction.RECEIVABLE else CounterpartyRole.VENDOR
    )
    fixed_currency = (
        checked_currency(profile.currency, source=filename, line=None, field="currency")
        if profile.currency
        else None
    )

    items: list[OpenItem] = []
    counterparties: dict[str, Counterparty] = {}
    seen: dict[str, int] = {}
    settled = 0

    for row in table.rows:
        kind = _kind(row, cols, profile, filename)
        external_id = row.get(cols.item_id)
        if not external_id:
            raise ParseError(
                "item id is empty", source=filename, line=row.line, field=profile.id_column
            )
        dedupe_key = f"{kind.value}\x00{external_id}"
        if dedupe_key in seen:
            raise ParseError(
                f"duplicate item id {external_id!r} (first on line {seen[dedupe_key]})",
                source=filename,
                line=row.line,
                field=profile.id_column,
            )
        seen[dedupe_key] = row.line

        currency = (
            fixed_currency
            if fixed_currency is not None
            else checked_currency(
                row.get(cols.currency) if cols.currency is not None else "",
                source=filename,
                line=row.line,
                field=profile.currency_column or "currency_column",
            )
        )
        total = _magnitude(
            row,
            cols.total,
            profile,
            kind=kind,
            currency=currency,
            source=filename,
            field=profile.total_column,
        )
        if total.minor == 0:
            raise ParseError(
                "total is zero", source=filename, line=row.line, field=profile.total_column
            )
        if cols.open_amount is None:
            open_amount = total
        else:
            open_amount = _magnitude(
                row,
                cols.open_amount,
                profile,
                kind=kind,
                currency=currency,
                source=filename,
                field=profile.open_amount_column or "open_amount_column",
            )
            if open_amount > total:
                raise ParseError(
                    f"open amount {open_amount} exceeds total {total}",
                    source=filename,
                    line=row.line,
                    field=profile.open_amount_column,
                )
            if open_amount.minor == 0:
                settled += 1  # not an open item: reported once below, never silently dropped
                continue

        issue = parse_date_cell(
            row,
            cols.issue_date,
            profile.date_format,
            source=filename,
            field=profile.issue_date_column,
        )
        assert issue is not None
        due = (
            parse_date_cell(
                row,
                cols.due_date,
                profile.date_format,
                source=filename,
                field=profile.due_date_column or "due_date_column",
                required=False,
            )
            if cols.due_date is not None
            else None
        )
        if due is not None and due < issue:
            warnings.append(f"line {row.line}: due date {due} precedes issue date {issue}")

        terms = None
        if cols.net_days is not None and row.get(cols.net_days):
            raw_days = row.get(cols.net_days)
            if not raw_days.isdigit():
                raise ParseError(
                    f"net days {raw_days!r} is not a non-negative whole number",
                    source=filename,
                    line=row.line,
                    field=profile.terms_net_days_column,
                )
            terms = PaymentTerms(net_days=int(raw_days))

        counterparty_key = row.get(cols.counterparty_id)
        if not counterparty_key:
            raise ParseError(
                "counterparty id is empty",
                source=filename,
                line=row.line,
                field=profile.counterparty_id_column,
            )
        name = collapse(row.get(cols.counterparty_name))
        if not name:
            raise ParseError(
                "counterparty name is empty",
                source=filename,
                line=row.line,
                field=profile.counterparty_name_column,
            )
        counterparty_id = content_id("cp", "file", profile.name, counterparty_key)
        existing = counterparties.get(counterparty_id)
        if existing is None:
            counterparties[counterparty_id] = Counterparty(
                counterparty_id=counterparty_id,
                display_name=name,
                role=role,
                source=SourceRef(SourceSystem.FILE, profile.name, "counterparty", counterparty_key),
            )
        elif existing.display_name != name:
            warnings.append(
                f"line {row.line}: counterparty {counterparty_key!r} is named {name!r} here but "
                f"{existing.display_name!r} earlier; the first name is kept"
            )

        references: list[str] = []
        for index in cols.references:
            value = collapse(row.get(index))
            if value and value not in references:
                references.append(value)
        blank = OpenItem(
            item_id=content_id("item", "file", profile.name, kind.value, external_id),
            source=SourceRef(SourceSystem.FILE, profile.name, "open_item", external_id),
            kind=kind,
            direction=direction,
            counterparty_id=counterparty_id,
            issue_date=issue,
            total=total,
            open_amount=open_amount,
            version="",
            doc_number=(row.get(cols.doc_number) or None) if cols.doc_number is not None else None,
            due_date=due,
            terms=terms,
            memo=collapse(" ".join(p for i in cols.memo if (p := row.get(i)))) or None,
            references=tuple(references),
        )
        items.append(replace(blank, version=digest(blank)[:16]))

    if settled:
        warnings.append(
            f"{settled} row(s) with a zero open amount were left out: they are fully settled"
        )
    if not items:
        warnings.append("file contains no open items")
    return ParsedItems(
        items=tuple(items),
        counterparties=tuple(sorted(counterparties.values(), key=lambda c: c.counterparty_id)),
        warnings=tuple(warnings),
    )


def _magnitude(
    row: CsvRow,
    index: int,
    profile: ItemsCsvProfile,
    *,
    kind: ItemKind,
    currency: str,
    source: str,
    field: str,
) -> Money:
    value: Decimal = parse_number(row, index, profile.numbers, source=source, field=field)
    if value < 0:
        if not kind.is_credit:
            raise ParseError(
                f"negative amount on a {kind.value}; export credit documents with a credit kind "
                "(credit_memo / vendor_credit)",
                source=source,
                line=row.line,
                field=field,
            )
        value = -value
    return money_from_decimal(value, currency, source=source, line=row.line, field=field)
