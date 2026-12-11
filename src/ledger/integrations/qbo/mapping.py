"""Mapping of QuickBooks Online entities to ledger domain records.

* Invoice -> receivable ``OpenItem`` (kind invoice); Bill -> payable ``OpenItem`` (kind bill).
* ``item_id = content_id("item", "qbo", realm, entity, Id)``; ``version = "st" + SyncToken``
  (the SyncToken is QuickBooks' optimistic-lock version, so a version change is exactly an edit).
* ``total`` = ``TotalAmt``, ``open_amount`` = ``Balance``, in ``CurrencyRef.value`` or, when the
  company does not use multiple currencies, the home currency from Preferences.
* Terms come from the referenced Term entity (standard terms only: ``DiscountPercent`` / 100,
  ``DiscountDays``, ``DueDays``).
* Counterparty ids: ``content_id("cp", "qbo", realm, "Customer" | "Vendor", Id)``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Final

from ledger.canonical import content_id
from ledger.contracts.providers import QboAccount, QboEntity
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
from ledger.errors import MoneyPrecisionError, ProviderError, UnknownCurrencyError
from ledger.money import Money

PROVIDER: Final = "qbo"

ITEM_ENTITIES: Final[Mapping[QboEntity, tuple[ItemKind, Direction, str, QboEntity]]] = {
    QboEntity.INVOICE: (ItemKind.INVOICE, Direction.RECEIVABLE, "CustomerRef", QboEntity.CUSTOMER),
    QboEntity.BILL: (ItemKind.BILL, Direction.PAYABLE, "VendorRef", QboEntity.VENDOR),
}


class UnmappableEntity(Exception):
    def __init__(self, entity: str, entity_id: str, reason: str) -> None:
        super().__init__(f"{entity} {entity_id}: {reason}")
        self.entity = entity
        self.entity_id = entity_id
        self.reason = reason


@dataclass(frozen=True, slots=True)
class CompanyContext:
    realm_id: str
    home_currency: str
    multi_currency: bool
    terms: Mapping[str, PaymentTerms | None] = field(default_factory=dict)


def item_id(realm_id: str, entity: QboEntity, entity_id: str) -> str:
    return content_id("item", "qbo", realm_id, entity.value, entity_id)


def counterparty_id(realm_id: str, entity: QboEntity, entity_id: str) -> str:
    return content_id("cp", "qbo", realm_id, entity.value, entity_id)


def ref_value(raw: Mapping[str, Any], key: str) -> str | None:
    ref = raw.get(key)
    if isinstance(ref, Mapping) and isinstance(ref.get("value"), str) and ref["value"]:
        return str(ref["value"])
    return None


def text(raw: Mapping[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def parse_server_time(value: object) -> datetime | None:
    """QuickBooks timestamps (``2015-12-23T10:00:01-07:00``) as aware UTC datetimes."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def company_context(
    realm_id: str, preferences: Mapping[str, Any], terms: Mapping[str, PaymentTerms | None]
) -> CompanyContext:
    prefs = preferences.get("CurrencyPrefs")
    home = ref_value(prefs, "HomeCurrency") if isinstance(prefs, Mapping) else None
    if home is None:
        raise ProviderError(PROVIDER, "Preferences.CurrencyPrefs.HomeCurrency is missing")
    multi = isinstance(prefs, Mapping) and prefs.get("MultiCurrencyEnabled") is True
    return CompanyContext(realm_id=realm_id, home_currency=home, multi_currency=multi, terms=terms)


def map_term(raw: Mapping[str, Any]) -> PaymentTerms | None:
    """Standard terms only. Date-driven terms (due on a day of month) have no fixed net days;
    the item's own ``DueDate`` already reflects them."""
    if raw.get("Type") not in (None, "STANDARD"):
        return None
    due_days = raw.get("DueDays")
    percent = raw.get("DiscountPercent")
    discount_days = raw.get("DiscountDays")
    rate: Decimal | None = None
    if isinstance(percent, Decimal | int) and not isinstance(percent, bool) and percent > 0:
        rate = Decimal(percent) / Decimal(100)
    days = (
        discount_days
        if isinstance(discount_days, int) and not isinstance(discount_days, bool)
        else None
    )
    net = due_days if isinstance(due_days, int) and not isinstance(due_days, bool) else None
    if rate is None:
        days = None
    if rate is None and net is None:
        return None
    return PaymentTerms(discount_rate=rate, discount_days=days, net_days=net)


def _money(raw: Mapping[str, Any], key: str, currency: str, entity: str, eid: str) -> Money:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, Decimal | int):
        raise UnmappableEntity(entity, eid, f"malformed {key}")
    try:
        return Money.from_decimal(Decimal(value), currency)
    except UnknownCurrencyError:
        raise UnmappableEntity(entity, eid, f"unsupported currency {currency}") from None
    except MoneyPrecisionError:
        raise UnmappableEntity(entity, eid, f"{key} has excess precision for {currency}") from None


def _date(raw: Mapping[str, Any], key: str, entity: str, eid: str) -> date | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise UnmappableEntity(entity, eid, f"malformed {key}")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise UnmappableEntity(entity, eid, f"malformed {key}") from None


def entity_currency(raw: Mapping[str, Any], ctx: CompanyContext) -> str:
    return ref_value(raw, "CurrencyRef") or ctx.home_currency


def map_item(raw: Mapping[str, Any], entity: QboEntity, ctx: CompanyContext) -> OpenItem | str:
    """An open item, or its ledger item id when ``Balance`` is zero (closed)."""
    kind, direction, party_key, party_entity = ITEM_ENTITIES[entity]
    eid = raw.get("Id")
    if not isinstance(eid, str) or not eid:
        raise UnmappableEntity(entity.value, "?", "missing Id")
    ledger_id = item_id(ctx.realm_id, entity, eid)
    sync_token = raw.get("SyncToken")
    if not isinstance(sync_token, str):
        raise UnmappableEntity(entity.value, eid, "missing SyncToken")
    currency = entity_currency(raw, ctx)
    total = _money(raw, "TotalAmt", currency, entity.value, eid)
    balance = _money(raw, "Balance", currency, entity.value, eid)
    if balance.is_zero:
        return ledger_id
    if balance.minor < 0 or total.minor <= 0 or balance > total:
        raise UnmappableEntity(
            entity.value, eid, f"balance {balance} is not within (0, total {total}]"
        )
    party = ref_value(raw, party_key)
    if party is None:
        raise UnmappableEntity(entity.value, eid, f"missing {party_key}")
    issue = _date(raw, "TxnDate", entity.value, eid)
    if issue is None:
        raise UnmappableEntity(entity.value, eid, "missing TxnDate")
    term_ref = ref_value(raw, "SalesTermRef")
    memo_ref = raw.get("CustomerMemo")
    memo = text(raw, "PrivateNote") or (
        text(memo_ref, "value") if isinstance(memo_ref, Mapping) else None
    )
    return OpenItem(
        item_id=ledger_id,
        source=SourceRef(SourceSystem.QBO, ctx.realm_id, entity.value, eid),
        kind=kind,
        direction=direction,
        counterparty_id=counterparty_id(ctx.realm_id, party_entity, party),
        issue_date=issue,
        total=total,
        open_amount=balance,
        version="st" + sync_token,
        doc_number=text(raw, "DocNumber"),
        due_date=_date(raw, "DueDate", entity.value, eid),
        terms=ctx.terms.get(term_ref) if term_ref is not None else None,
        memo=memo,
    )


def map_counterparty(raw: Mapping[str, Any], entity: QboEntity, realm_id: str) -> Counterparty:
    eid = raw.get("Id")
    if not isinstance(eid, str) or not eid:
        raise UnmappableEntity(entity.value, "?", "missing Id")
    name = (
        text(raw, "DisplayName")
        or text(raw, "CompanyName")
        or text(raw, "FullyQualifiedName")
        or f"{entity.value} {eid}"
    )
    role = CounterpartyRole.CUSTOMER if entity is QboEntity.CUSTOMER else CounterpartyRole.VENDOR
    return Counterparty(
        counterparty_id=counterparty_id(realm_id, entity, eid),
        display_name=name,
        role=role,
        source=SourceRef(SourceSystem.QBO, realm_id, entity.value, eid),
    )


def map_account(raw: Mapping[str, Any]) -> QboAccount:
    eid = raw.get("Id")
    if not isinstance(eid, str) or not eid:
        raise UnmappableEntity("Account", "?", "missing Id")
    return QboAccount(
        account_id=eid,
        name=text(raw, "Name") or text(raw, "FullyQualifiedName") or f"Account {eid}",
        account_type=text(raw, "AccountType") or "",
        currency=ref_value(raw, "CurrencyRef"),
        active=raw.get("Active") is not False,
    )
