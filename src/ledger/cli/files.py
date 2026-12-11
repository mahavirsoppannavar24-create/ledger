"""Engine input from local files: bank statements and open-item exports.

Parsers and profile loaders are resolved through the application's factory registry
(``ledger.app.wiring.resolve``), the same implementations the service uses for uploads, so a
file that reconciles on the command line imports identically into the service.

Account identity: a statement names its account by an external id (a digest of the account
number for OFX and CAMT.053, a profile-derived key for CSV). The command line has no database
to allocate account ids, so the engine account id is derived from that external id:
``content_id("acct", "file", external_id)``. Period locks and duplicate detection work per
account, so two statements of one account agree on the id and two accounts never share one.
"""

from __future__ import annotations

import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any

from ledger.app.wiring import resolve
from ledger.canonical import content_id
from ledger.contracts.ingest import (
    BankCsvProfile,
    ItemsCsvProfile,
    ParsedItems,
    ParsedStatement,
    StatementParser,
)
from ledger.domain import BankTransaction, Counterparty, EngineInput, OpenItem
from ledger.errors import ConfigurationError, EngineInputError, InputError, ParseError


@dataclass(frozen=True, slots=True)
class StatementFile:
    path: Path
    parsed: ParsedStatement
    account_id: str


@dataclass(frozen=True, slots=True)
class ItemsFile:
    path: Path
    profile: ItemsCsvProfile
    parsed: ParsedItems


def statement_parser() -> StatementParser:
    parser: StatementParser = resolve("statement_parser")()
    return parser


def load_bank_profile(path: Path) -> BankCsvProfile:
    """A malformed profile is configuration, not input: exit code 3."""
    try:
        profile: BankCsvProfile = resolve("bank_profile")(path)
    except ParseError as exc:
        raise ConfigurationError(f"bank profile {path}", exc.message) from exc
    return profile


def load_items_profile(path: Path) -> ItemsCsvProfile:
    try:
        profile: ItemsCsvProfile = resolve("items_profile")(path)
    except ParseError as exc:
        raise ConfigurationError(f"items profile {path}", exc.message) from exc
    return profile


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise InputError(f"{path}: cannot read: {exc.strerror or exc}") from exc


def account_id_for(external_id: str) -> str:
    return content_id("acct", "file", external_id)


def read_statement(
    path: Path, parser: StatementParser, bank_profile: BankCsvProfile | None
) -> tuple[StatementFile, ...]:
    """Every statement in the file (CAMT.053 and OFX may hold several accounts or days).
    OFX/QFX and CAMT.053 are detected from content; CSV needs ``bank_profile``. A profile is
    applied only to ``.csv`` files, so one command can mix formats."""
    profile = bank_profile if path.suffix.lower() == ".csv" else None
    if path.suffix.lower() == ".csv" and profile is None:
        raise InputError(f"{path}: CSV statements need --bank-profile")
    out: list[StatementFile] = []
    for parsed in parser.parse_statements(_read(path), filename=path.name, profile=profile):
        account_id = account_id_for(parsed.account.external_id)
        txns = tuple(replace(t, account_id=account_id) for t in parsed.transactions)
        out.append(StatementFile(path, replace(parsed, transactions=txns), account_id))
    return tuple(out)


def read_items(path: Path, parser: StatementParser, profile: ItemsCsvProfile) -> ItemsFile:
    return ItemsFile(
        path, profile, parser.parse_items(_read(path), filename=path.name, profile=profile)
    )


def merge_counterparties(
    files: Sequence[ItemsFile],
) -> tuple[tuple[Counterparty, ...], tuple[str, ...]]:
    """Union of the files' counterparties. The same id with a different display name keeps
    the first one seen (file order) and records a warning, as a single file does."""
    merged: dict[str, Counterparty] = {}
    warnings: list[str] = []
    for f in files:
        for party in f.parsed.counterparties:
            existing = merged.get(party.counterparty_id)
            if existing is None:
                merged[party.counterparty_id] = party
            elif existing.display_name != party.display_name:
                warnings.append(
                    f"{f.path.name}: counterparty {party.counterparty_id} is named "
                    f"{party.display_name!r} here and {existing.display_name!r} earlier; "
                    "keeping the earlier name"
                )
    return tuple(merged[k] for k in sorted(merged)), tuple(warnings)


def default_as_of(txns: Sequence[BankTransaction], items: Sequence[OpenItem]) -> date:
    """Latest date in the data, so the same files always reconcile the same way (the wall
    clock never enters an offline run)."""
    dates = [t.booked_date for t in txns] + [i.issue_date for i in items]
    if not dates:
        raise InputError("the files contain no transactions and no items; nothing to reconcile")
    return max(dates)


@dataclass(frozen=True, slots=True)
class LoadedInput:
    engine_input: EngineInput
    statements: tuple[StatementFile, ...]
    items: tuple[ItemsFile, ...]
    warnings: tuple[str, ...]


def engine_input_from_files(
    statements: Sequence[Path],
    bank_profile: Path | None,
    items: Sequence[tuple[Path, Path]],
    *,
    as_of: date | None,
) -> LoadedInput:
    parser = statement_parser()
    profile = load_bank_profile(bank_profile) if bank_profile is not None else None
    statement_files = tuple(sf for p in statements for sf in read_statement(p, parser, profile))
    items_files = tuple(read_items(p, parser, load_items_profile(prof)) for p, prof in items)

    txns: list[BankTransaction] = [t for s in statement_files for t in s.parsed.transactions]
    open_items: list[OpenItem] = [i for f in items_files for i in f.parsed.items]
    seen: dict[str, Path] = {}
    for f in items_files:
        for item in f.parsed.items:
            if item.item_id in seen:
                raise EngineInputError(
                    f"item {item.source.external_id} appears in {seen[item.item_id].name} and "
                    f"{f.path.name}"
                )
            seen[item.item_id] = f.path
    parties, merge_warnings = merge_counterparties(items_files)
    warnings: list[str] = []
    for s in statement_files:
        warnings.extend(f"{s.path.name}: {w}" for w in s.parsed.warnings)
    for f in items_files:
        warnings.extend(f"{f.path.name}: {w}" for w in f.parsed.warnings)
    warnings.extend(merge_warnings)
    engine_input = EngineInput(
        as_of=as_of or default_as_of(txns, open_items),
        transactions=tuple(txns),
        items=tuple(open_items),
        counterparties=parties,
    )
    return LoadedInput(engine_input, statement_files, items_files, tuple(warnings))


def profile_kind(path: Path) -> str:
    """``"items"`` for an items profile (it declares ``direction``), else ``"bank"``."""
    try:
        data: dict[str, Any] = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigurationError(f"profile {path}", f"cannot read TOML: {exc}") from exc
    return "items" if "direction" in data else "bank"
