"""Builders for domain records in tests.

Every builder takes only what a test cares about and fills the rest with valid, deterministic
defaults. Ids and versions are derived from content so identical builds produce identical
records. These are test fixtures, never used by shipped code.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from ledger.canonical import content_id, digest
from ledger.config.ruleset import Ruleset, load_ruleset
from ledger.domain import (
    Alias,
    AliasSource,
    BankTransaction,
    Counterparty,
    CounterpartyRole,
    Direction,
    EngineInput,
    ItemKind,
    OpenItem,
    PaymentTerms,
    PeriodLock,
    RemittanceEvidence,
    SourceRef,
    SourceSystem,
    TxnStatus,
)
from ledger.money import Money

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_RULESET = REPO_ROOT / "examples" / "rulesets" / "default.toml"
BASE_DATE = date(2026, 3, 2)


def example_ruleset() -> Ruleset:
    return load_ruleset(EXAMPLE_RULESET)


def money(amount: str | int | Decimal, currency: str = "USD") -> Money:
    return Money.from_decimal(Decimal(str(amount)), currency)


def counterparty(
    name: str,
    *,
    role: CounterpartyRole = CounterpartyRole.CUSTOMER,
    counterparty_id: str | None = None,
    tax_id_digest: str | None = None,
) -> Counterparty:
    return Counterparty(
        counterparty_id=counterparty_id or content_id("cp", name, role.value),
        display_name=name,
        role=role,
        source=None,
        tax_id_digest=tax_id_digest,
    )


def txn(
    amount: str | int | Decimal,
    description: str,
    *,
    booked: date | int = 0,
    currency: str = "USD",
    account_id: str = "acct_test",
    external_id: str | None = None,
    status: TxnStatus = TxnStatus.POSTED,
    counterparty_name: str | None = None,
    reference: str | None = None,
    check_number: str | None = None,
) -> BankTransaction:
    """``amount`` is signed (inflow positive). ``booked`` is a date or a day offset."""
    booked_date = BASE_DATE + timedelta(days=booked) if isinstance(booked, int) else booked
    value = money(amount, currency)
    ext = external_id or digest([account_id, booked_date, value, description])[:16]
    record = BankTransaction(
        txn_id=content_id("txn", account_id, ext),
        account_id=account_id,
        source=SourceRef(SourceSystem.FILE, account_id, "statement_line", ext),
        status=status,
        booked_date=booked_date,
        amount=value,
        description=description,
        version="pending",
        counterparty_name=counterparty_name,
        reference=reference,
        check_number=check_number,
    )
    return _with_version(record)


def item(
    party: Counterparty,
    total: str | int | Decimal,
    *,
    doc_number: str | None = None,
    open_amount: str | int | Decimal | None = None,
    issued: date | int = -30,
    due_days: int | None = 30,
    currency: str = "USD",
    direction: Direction | None = None,
    kind: ItemKind | None = None,
    terms: PaymentTerms | None = None,
    memo: str | None = None,
    references: tuple[str, ...] = (),
    external_id: str | None = None,
) -> OpenItem:
    """An open item for ``party``. Direction defaults from the counterparty role."""
    issue_date = BASE_DATE + timedelta(days=issued) if isinstance(issued, int) else issued
    if direction is None:
        direction = (
            Direction.PAYABLE if party.role is CounterpartyRole.VENDOR else Direction.RECEIVABLE
        )
    if kind is None:
        kind = ItemKind.BILL if direction is Direction.PAYABLE else ItemKind.INVOICE
    total_money = money(total, currency)
    open_money = total_money if open_amount is None else money(open_amount, currency)
    ext = external_id or doc_number or digest([party.counterparty_id, total_money, issue_date])[:16]
    record = OpenItem(
        item_id=content_id("item", party.counterparty_id, kind.value, ext),
        source=SourceRef(SourceSystem.FILE, "items", kind.value, ext),
        kind=kind,
        direction=direction,
        counterparty_id=party.counterparty_id,
        issue_date=issue_date,
        total=total_money,
        open_amount=open_money,
        version="pending",
        doc_number=doc_number,
        due_date=issue_date + timedelta(days=due_days) if due_days is not None else None,
        terms=terms,
        memo=memo,
        references=references,
    )
    return _with_version(record)


def alias(party: Counterparty, text: str, source: AliasSource = AliasSource.MANUAL) -> Alias:
    return Alias(counterparty_id=party.counterparty_id, text=text, source=source)


def engine_input(
    transactions: list[BankTransaction] | tuple[BankTransaction, ...],
    items: list[OpenItem] | tuple[OpenItem, ...],
    counterparties: list[Counterparty] | tuple[Counterparty, ...],
    *,
    as_of: date | None = None,
    aliases: tuple[Alias, ...] = (),
    remittances: tuple[RemittanceEvidence, ...] = (),
    period_locks: tuple[PeriodLock, ...] = (),
) -> EngineInput:
    return EngineInput(
        as_of=as_of or BASE_DATE + timedelta(days=30),
        transactions=tuple(transactions),
        items=tuple(items),
        counterparties=tuple(counterparties),
        aliases=aliases,
        remittances=remittances,
        period_locks=period_locks,
    )


def _with_version[R: (BankTransaction, OpenItem)](record: R) -> R:
    """Version = content hash of the record without its version field."""
    from dataclasses import replace

    return replace(record, version=digest(replace(record, version=""))[:16])
