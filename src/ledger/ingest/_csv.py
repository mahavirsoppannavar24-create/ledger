"""Delimited-file reading shared by the bank and open-item importers."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from ledger.contracts.ingest import CsvDialect, NumberFormat
from ledger.errors import ParseError
from ledger.ingest._common import parse_amount

# Non-breaking and narrow no-break spaces are what spreadsheets emit as a space group separator.
_SPACE_VARIANTS = str.maketrans({"\u00a0": " ", "\u202f": " ", "\u2009": " "})


@dataclass(frozen=True, slots=True)
class CsvRow:
    line: int  # physical line the record starts on (1-based, counting skipped lines)
    cells: tuple[str, ...]

    def get(self, index: int) -> str:
        return self.cells[index].strip()


@dataclass(frozen=True, slots=True)
class CsvTable:
    source: str
    header: tuple[str, ...] | None
    header_line: int
    rows: tuple[CsvRow, ...]

    def index(self, reference: str, *, key: str) -> int:
        """Zero-based column index of ``reference``: a header name, or a 1-based position when
        the profile says the file has no header row."""
        if self.header is None:
            position = int(reference) - 1  # profile validation guarantees digits
            width = max((len(r.cells) for r in self.rows), default=position + 1)
            if position < 0 or position >= width:
                raise ParseError(
                    f"column {reference} ({key}) is beyond the {width} columns in the file",
                    source=self.source,
                    field=key,
                )
            return position
        try:
            return self.header.index(reference)
        except ValueError:
            raise ParseError(
                f"column {reference!r} ({key}) not found in the header; "
                f"columns are: {', '.join(repr(h) for h in self.header)}",
                source=self.source,
                line=self.header_line,
                field=key,
            ) from None


def read_table(content: bytes, dialect: CsvDialect, *, source: str) -> CsvTable:
    try:
        text = content.decode(dialect.encoding)
    except UnicodeDecodeError as exc:
        raise ParseError(
            f"file is not valid {dialect.encoding}: byte {exc.start} ({exc.reason})",
            source=source,
            line=content.count(b"\n", 0, exc.start) + 1,
        ) from None
    except LookupError:
        raise ParseError(
            f"unknown encoding {dialect.encoding!r}", source=source, field="dialect.encoding"
        ) from None
    text = text.removeprefix("﻿")
    stream = io.StringIO(text, newline="")
    for _ in range(dialect.skip_rows):
        if not stream.readline():
            raise ParseError(
                f"file ends inside the {dialect.skip_rows} rows to skip before the header",
                source=source,
                field="dialect.skip_rows",
            )
    reader = csv.reader(
        stream, delimiter=dialect.delimiter, quotechar=dialect.quotechar, strict=True
    )
    records: list[CsvRow] = []
    previous = 0
    try:
        for cells in reader:
            start = dialect.skip_rows + previous + 1
            previous = reader.line_num
            if not any(c.strip() for c in cells):
                continue
            records.append(CsvRow(line=start, cells=tuple(cells)))
    except csv.Error as exc:
        raise ParseError(
            f"malformed delimited text: {exc}",
            source=source,
            line=dialect.skip_rows + reader.line_num,
        ) from None

    if not dialect.header:
        return CsvTable(source=source, header=None, header_line=0, rows=tuple(records))
    if not records:
        raise ParseError("file has no header row", source=source, line=dialect.skip_rows + 1)
    head = records[0]
    names = tuple(c.strip() for c in head.cells)
    seen: set[str] = set()
    for name in names:
        if name and name in seen:
            raise ParseError(
                f"duplicate column name {name!r} in the header",
                source=source,
                line=head.line,
                field=name,
            )
        seen.add(name)
    body: list[CsvRow] = []
    for row in records[1:]:
        cells = list(row.cells)
        if len(cells) > len(names):
            if any(c.strip() for c in cells[len(names) :]):
                raise ParseError(
                    f"row has {len(cells)} fields but the header has {len(names)}",
                    source=source,
                    line=row.line,
                )
            cells = cells[: len(names)]
        elif len(cells) < len(names):
            raise ParseError(
                f"row has {len(cells)} fields but the header has {len(names)}",
                source=source,
                line=row.line,
            )
        body.append(CsvRow(line=row.line, cells=tuple(cells)))
    return CsvTable(source=source, header=names, header_line=head.line, rows=tuple(body))


def parse_number(
    row: CsvRow, index: int, numbers: NumberFormat, *, source: str, field: str
) -> Decimal:
    raw = row.get(index)
    if not raw:
        raise ParseError("amount is empty", source=source, line=row.line, field=field)
    group: str | None = numbers.group_separator or None
    if group == " ":
        raw = raw.translate(_SPACE_VARIANTS)
    return parse_amount(
        raw,
        decimal_separator=numbers.decimal_separator,
        group_separator=group,
        source=source,
        line=row.line,
        field=field,
    )


def parse_date_cell(
    row: CsvRow, index: int, fmt: str, *, source: str, field: str, required: bool = True
) -> date | None:
    raw = row.get(index)
    if not raw:
        if required:
            raise ParseError("date is empty", source=source, line=row.line, field=field)
        return None
    try:
        return datetime.strptime(raw, fmt).date()  # noqa: DTZ007 - a calendar date, no zone
    except ValueError:
        raise ParseError(
            f"{raw!r} does not match the date format {fmt!r}",
            source=source,
            line=row.line,
            field=field,
        ) from None
