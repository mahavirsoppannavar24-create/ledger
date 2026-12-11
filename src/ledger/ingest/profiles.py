"""Loading and validating CSV mapping profiles (TOML).

Validation has two layers. Pydantic checks types, required keys and unknown keys against the
profile models of ``ledger.contracts.ingest``. This module adds the checks a model cannot make
without the outside world: the date format must round-trip, the encoding and the currency must
exist, and a file without a header can only be addressed by column position.

Every failure is a ``ParseError`` that names the offending key paths, so a profile author sees
``amounts.debit`` rather than a stack trace.
"""

from __future__ import annotations

import codecs
import re
import tomllib
from collections.abc import Callable, Iterable
from datetime import date, datetime
from pathlib import Path

from pydantic import BaseModel, ValidationError

from ledger.contracts.ingest import BankCsvProfile, CsvDialect, ItemsCsvProfile
from ledger.errors import MoneyError, ParseError
from ledger.money import Money

_TOML_LINE_RE = re.compile(r"\(at (?:line (\d+)|end of document)")
_SAMPLE_DATE = date(2031, 12, 29)  # day > 12 and month != day: catches swapped %d/%m formats


def load_bank_profile(path: str | Path) -> BankCsvProfile:
    return _load(Path(path), BankCsvProfile, _bank_checks)


def load_items_profile(path: str | Path) -> ItemsCsvProfile:
    return _load(Path(path), ItemsCsvProfile, _items_checks)


def check_bank_profile(profile: BankCsvProfile, *, source: str) -> None:
    """Semantic checks for a profile built in code rather than loaded from a file."""
    _raise_if(_bank_checks(profile), source)


def check_items_profile(profile: ItemsCsvProfile, *, source: str) -> None:
    _raise_if(_items_checks(profile), source)


def _load[P: BaseModel](
    path: Path, model: type[P], checks: Callable[[P], list[tuple[str, str]]]
) -> P:
    source = path.name
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ParseError(f"cannot read profile: {exc.strerror}", source=str(path)) from None
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise ParseError("profile is not valid UTF-8", source=source) from None
    except tomllib.TOMLDecodeError as exc:
        match = _TOML_LINE_RE.search(str(exc))
        raise ParseError(
            f"invalid TOML: {exc}",
            source=source,
            line=int(match.group(1)) if match and match.group(1) else None,
        ) from None
    try:
        profile = model.model_validate(data)
    except ValidationError as exc:
        problems = [
            (".".join(str(part) for part in e["loc"]) or "(profile)", e["msg"])
            for e in exc.errors()
        ]
        raise _error(problems, source) from None
    _raise_if(checks(profile), source)
    return profile


def _error(problems: Iterable[tuple[str, str]], source: str) -> ParseError:
    listed = list(problems)
    return ParseError(
        "; ".join(f"{key}: {message}" for key, message in listed),
        source=source,
        field=", ".join(key for key, _ in listed),
    )


def _raise_if(problems: list[tuple[str, str]], source: str) -> None:
    if problems:
        raise _error(problems, source)


# --------------------------------------------------------------------------------------------
# Semantic checks
# --------------------------------------------------------------------------------------------


def _dialect_problems(dialect: CsvDialect) -> list[tuple[str, str]]:
    problems: list[tuple[str, str]] = []
    if dialect.delimiter in "\r\n":
        problems.append(("dialect.delimiter", "must not be a line break"))
    if dialect.delimiter == dialect.quotechar:
        problems.append(("dialect.quotechar", "must differ from the delimiter"))
    try:
        codecs.lookup(dialect.encoding)
    except LookupError:
        problems.append(("dialect.encoding", f"unknown encoding {dialect.encoding!r}"))
    return problems


def _date_format_problem(key: str, fmt: str) -> list[tuple[str, str]]:
    try:
        rendered = _SAMPLE_DATE.strftime(fmt)
        parsed = datetime.strptime(rendered, fmt).date()  # noqa: DTZ007
    except ValueError:
        return [(key, f"{fmt!r} is not a usable strptime format")]
    if parsed != _SAMPLE_DATE:
        return [(key, f"{fmt!r} does not identify a full calendar date (year, month and day)")]
    return []


def _currency_problem(key: str, code: str | None) -> list[tuple[str, str]]:
    if code is None:
        return []
    try:
        Money.zero(code).to_decimal()
    except MoneyError as exc:
        return [(key, exc.message)]
    return []


def _positional_problems(refs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [
        (key, f"{ref!r} must be a 1-based column number because the file has no header row")
        for key, ref in refs
        if not ref.isdigit() or int(ref) < 1
    ]


def _bank_checks(profile: BankCsvProfile) -> list[tuple[str, str]]:
    problems = _dialect_problems(profile.dialect)
    problems += _date_format_problem("date_format", profile.date_format)
    problems += _currency_problem("currency", profile.currency)
    if not profile.name.strip():
        problems.append(("name", "must not be blank"))
    if not profile.dialect.header:
        refs = [("date_column", profile.date_column)]
        refs += [(f"description_columns.{i}", c) for i, c in enumerate(profile.description_columns)]
        for key, ref in (
            ("value_date_column", profile.value_date_column),
            ("currency_column", profile.currency_column),
            ("reference_column", profile.reference_column),
            ("counterparty_column", profile.counterparty_column),
            ("check_number_column", profile.check_number_column),
            ("id_column", profile.id_column),
            ("balance_column", profile.balance_column),
            ("amounts.amount", profile.amounts.amount),
            ("amounts.debit", profile.amounts.debit),
            ("amounts.credit", profile.amounts.credit),
        ):
            if ref is not None:
                refs.append((key, ref))
        problems += _positional_problems(refs)
    return problems


def _items_checks(profile: ItemsCsvProfile) -> list[tuple[str, str]]:
    problems = _dialect_problems(profile.dialect)
    problems += _date_format_problem("date_format", profile.date_format)
    problems += _currency_problem("currency", profile.currency)
    if not profile.name.strip():
        problems.append(("name", "must not be blank"))
    if not profile.dialect.header:
        refs = [
            ("id_column", profile.id_column),
            ("counterparty_id_column", profile.counterparty_id_column),
            ("counterparty_name_column", profile.counterparty_name_column),
            ("issue_date_column", profile.issue_date_column),
            ("total_column", profile.total_column),
        ]
        refs += [(f"memo_columns.{i}", c) for i, c in enumerate(profile.memo_columns)]
        refs += [(f"reference_columns.{i}", c) for i, c in enumerate(profile.reference_columns)]
        for key, ref in (
            ("kind_column", profile.kind_column),
            ("doc_number_column", profile.doc_number_column),
            ("due_date_column", profile.due_date_column),
            ("open_amount_column", profile.open_amount_column),
            ("currency_column", profile.currency_column),
            ("terms_net_days_column", profile.terms_net_days_column),
        ):
            if ref is not None:
                refs.append((key, ref))
        problems += _positional_problems(refs)
    return problems
