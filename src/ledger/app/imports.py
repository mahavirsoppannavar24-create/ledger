"""File imports: bank statements (OFX/QFX, CAMT.053, CSV with a profile) and open items (CSV).

Parsing happens before any transaction is opened; a file that fails to parse or whose balances
do not reconcile stores nothing. A successful import is one transaction: bank account,
transactions (versioned by content) and the import event commit together.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Final

from ledger.app.authz import Permission, require
from ledger.app.container import AppContainer
from ledger.canonical import sha256_hex
from ledger.contracts.ingest import BankCsvProfile, ItemsCsvProfile, StatementFormat
from ledger.contracts.store import (
    BankAccountRecord,
    EventType,
    NewEvent,
    UpsertSummary,
)
from ledger.domain import Actor, BankTransaction, OpenItem, SourceSystem
from ledger.errors import InputError, NotFound

PROFILE_NAME_RE: Final = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
MAX_FILENAME_LENGTH: Final = 255


@dataclass(frozen=True, slots=True)
class StatementImportResult:
    account: BankAccountRecord
    format: StatementFormat
    summary: UpsertSummary
    transactions: int
    period_start: date | None
    period_end: date | None
    content_sha256: str
    warnings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ItemsImportResult:
    profile: str
    items: UpsertSummary
    counterparties: UpsertSummary
    content_sha256: str
    warnings: tuple[str, ...]


def _profile_path(directory: Path, name: str) -> Path:
    """Resolve a profile by name inside the configured directory. Names are restricted so a
    request can never address a file outside it."""
    if not PROFILE_NAME_RE.fullmatch(name):
        raise InputError(f"invalid profile name {name!r}", details={"profile": name})
    base = directory.resolve()
    path = (base / f"{name}.toml").resolve()
    if not path.is_relative_to(base) or not path.is_file():
        raise NotFound(f"no mapping profile named {name!r}", details={"profile": name})
    return path


def _check_filename(filename: str) -> str:
    clean = filename.strip()
    if not clean or len(clean) > MAX_FILENAME_LENGTH or any(ch in clean for ch in "\x00\r\n"):
        raise InputError("a file name of 1..255 printable characters is required")
    return clean


def load_bank_profile(c: AppContainer, name: str) -> BankCsvProfile:
    loaders, directory = c.require_profiles()
    return loaders.load_bank_profile(_profile_path(directory, name))


def load_items_profile(c: AppContainer, name: str) -> ItemsCsvProfile:
    loaders, directory = c.require_profiles()
    return loaders.load_items_profile(_profile_path(directory, name))


def import_statement(
    c: AppContainer,
    actor: Actor,
    workspace_id: str,
    *,
    filename: str,
    content: bytes,
    profile_name: str | None = None,
    account_reference: str | None = None,
) -> tuple[StatementImportResult, ...]:
    """Import every statement of a file (one per account and period for CAMT.053 and
    multi-account OFX) in a single transaction: either all statements are stored or none."""
    require(actor, Permission.IMPORT)
    filename = _check_filename(filename)
    if account_reference is not None:
        account_reference = account_reference.strip() or None
        if account_reference is not None and (
            len(account_reference) > 64 or any(ord(ch) < 32 for ch in account_reference)
        ):
            raise InputError("an account reference of 1..64 printable characters is required")
    parser = c.require_statement_parser()
    profile = load_bank_profile(c, profile_name) if profile_name else None
    statements = parser.parse_statements(
        content, filename=filename, profile=profile, account_reference=account_reference
    )
    if not statements:
        raise InputError(f"{filename} contains no statement")
    for parsed in statements:
        for txn in parsed.transactions:
            if txn.amount.currency != parsed.account.currency:
                raise InputError(
                    f"transaction {txn.txn_id} is in {txn.amount.currency}, statement account in "
                    f"{parsed.account.currency}"
                )
    content_sha = sha256_hex(content)
    store = c.require_store()
    results: list[StatementImportResult] = []
    with store.unit_of_work(workspace_id, actor) as uow:
        for index, parsed in enumerate(statements):
            account = uow.sources.ensure_bank_account(
                display_name=parsed.account.display_name,
                currency=parsed.account.currency,
                source_system=SourceSystem.FILE,
                external_id=parsed.account.external_id,
            )
            if account.currency != parsed.account.currency:
                raise InputError(
                    f"bank account {account.account_id} is held in {account.currency}; the "
                    f"statement is in {parsed.account.currency}"
                )
            txns: Sequence[BankTransaction] = [
                replace(t, account_id=account.account_id) for t in parsed.transactions
            ]
            summary = uow.sources.upsert_transactions(txns)
            uow.events.append(
                NewEvent(
                    EventType.STATEMENT_IMPORTED,
                    {
                        "filename": filename,
                        "format": parsed.format.value,
                        "profile": profile_name,
                        "account_reference": account_reference,
                        "statement_index": index,
                        "statements_in_file": len(statements),
                        "account_id": account.account_id,
                        "content_sha256": content_sha,
                        "period_start": parsed.period_start,
                        "period_end": parsed.period_end,
                        "opening_balance": parsed.opening_balance,
                        "closing_balance": parsed.closing_balance,
                        "transactions": len(txns),
                        "created": summary.created,
                        "updated": summary.updated,
                        "unchanged": summary.unchanged,
                        "warnings": list(parsed.warnings),
                    },
                    subject_ids=(account.account_id,),
                )
            )
            results.append(
                StatementImportResult(
                    account=account,
                    format=parsed.format,
                    summary=summary,
                    transactions=len(txns),
                    period_start=parsed.period_start,
                    period_end=parsed.period_end,
                    content_sha256=content_sha,
                    warnings=parsed.warnings,
                )
            )
    return tuple(results)


def import_items(
    c: AppContainer,
    actor: Actor,
    workspace_id: str,
    *,
    filename: str,
    content: bytes,
    profile_name: str,
) -> ItemsImportResult:
    require(actor, Permission.IMPORT)
    filename = _check_filename(filename)
    parser = c.require_statement_parser()
    profile = load_items_profile(c, profile_name)
    parsed = parser.parse_items(content, filename=filename, profile=profile)
    content_sha = sha256_hex(content)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        # Counterparties first: items reference them.
        parties = uow.sources.upsert_counterparties(parsed.counterparties)
        items = uow.sources.upsert_items(parsed.items)
        uow.events.append(
            NewEvent(
                EventType.ITEMS_IMPORTED,
                {
                    "filename": filename,
                    "profile": profile_name,
                    "content_sha256": content_sha,
                    "items": len(parsed.items),
                    "items_created": items.created,
                    "items_updated": items.updated,
                    "items_unchanged": items.unchanged,
                    "counterparties": len(parsed.counterparties),
                    "counterparties_created": parties.created,
                    "counterparties_updated": parties.updated,
                    "warnings": list(parsed.warnings),
                },
            )
        )
    return ItemsImportResult(
        profile=profile_name,
        items=items,
        counterparties=parties,
        content_sha256=content_sha,
        warnings=parsed.warnings,
    )


def list_bank_accounts(
    c: AppContainer, actor: Actor, workspace_id: str
) -> Sequence[BankAccountRecord]:
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        return list(uow.sources.list_bank_accounts())


def get_transaction(
    c: AppContainer, actor: Actor, workspace_id: str, txn_id: str
) -> BankTransaction:
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        txn = uow.sources.get_transaction(txn_id)
    if txn is None:
        raise NotFound(f"transaction {txn_id} not found")
    return txn


def get_item(c: AppContainer, actor: Actor, workspace_id: str, item_id: str) -> OpenItem:
    """The item with its effective open balance (source balance less approved, not yet
    reflected allocations)."""
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        item = uow.sources.get_item(item_id)
    if item is None:
        raise NotFound(f"item {item_id} not found")
    return item


def list_transactions(
    c: AppContainer,
    actor: Actor,
    workspace_id: str,
    *,
    account_id: str | None = None,
    booked_from: date | None = None,
    booked_to: date | None = None,
    unmatched_only: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> Sequence[BankTransaction]:
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        return list(
            uow.sources.list_transactions(
                account_id=account_id,
                booked_from=booked_from,
                booked_to=booked_to,
                unmatched_only=unmatched_only,
                limit=limit,
                offset=offset,
            )
        )
