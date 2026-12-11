"""Mapping of Plaid transaction and account objects to ledger domain records.

Sign convention: Plaid reports money leaving the account as a positive ``amount``; ledger records
inflows as positive. The amount is negated exactly (``Decimal``), never through a float.

Identity: ``txn_id = content_id("txn", "plaid", ledger_account_id, transaction_id)``. A posted
transaction that replaces a pending one carries ``pending_link`` = the ledger id of the pending
transaction, derived the same way, so the store can retire the pending record.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any, Final

from ledger.canonical import content_id, digest
from ledger.contracts.providers import PlaidAccount
from ledger.domain import BankTransaction, SourceRef, SourceSystem, TxnStatus
from ledger.errors import MoneyPrecisionError, UnknownCurrencyError
from ledger.money import DEFAULT_REGISTRY, CurrencyRegistry, Money

# Counterparty types that name an intermediary rather than the business on the other side.
_INTERMEDIARY_TYPES: Final = frozenset({"financial_institution", "payment_app", "payment_terminal"})


class UnmappableTransaction(Exception):
    """A Plaid transaction that cannot become a ``BankTransaction``; ``reason`` is reported in
    ``BankFeedSync.skipped`` so nothing disappears silently."""

    def __init__(self, transaction_id: str, reason: str) -> None:
        super().__init__(f"{transaction_id}: {reason}")
        self.transaction_id = transaction_id
        self.reason = reason


def ledger_txn_id(ledger_account_id: str, plaid_transaction_id: str) -> str:
    return content_id("txn", "plaid", ledger_account_id, plaid_transaction_id)


def _text(raw: Mapping[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return None


def _date(raw: Mapping[str, Any], key: str, txn: str, *, required: bool) -> date | None:
    value = raw.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise UnmappableTransaction(txn, f"malformed:{key}")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise UnmappableTransaction(txn, f"malformed:{key}") from None


def _amount(raw: Mapping[str, Any], txn: str, registry: CurrencyRegistry) -> Money:
    iso = raw.get("iso_currency_code")
    if not isinstance(iso, str) or not iso:
        unofficial = raw.get("unofficial_currency_code")
        if isinstance(unofficial, str) and unofficial:
            raise UnmappableTransaction(txn, f"unofficial_currency:{unofficial}")
        raise UnmappableTransaction(txn, "missing_currency")
    value = raw.get("amount")
    if isinstance(value, bool) or not isinstance(value, Decimal | int):
        raise UnmappableTransaction(txn, "malformed:amount")
    try:
        return Money.from_decimal(-Decimal(value), iso, registry=registry)
    except UnknownCurrencyError:
        raise UnmappableTransaction(txn, f"unsupported_currency:{iso}") from None
    except MoneyPrecisionError:
        raise UnmappableTransaction(txn, f"amount_precision:{iso}") from None


def _counterparty_name(raw: Mapping[str, Any], *, inflow: bool) -> str | None:
    """Most specific name for the other party.

    ``payment_meta`` fields are direction-specific: for money in, the payer (or the wire's
    by-order-of party) is the counterparty and the payee is the account holder; for money out it
    is the reverse. Taking ``payer`` on an outflow would name the business itself and poison
    entity resolution. Then the first non-intermediary ``counterparties`` entry, then
    ``merchant_name``.
    """
    meta = raw.get("payment_meta")
    if isinstance(meta, Mapping):
        keys = ("payer", "by_order_of") if inflow else ("payee",)
        for key in keys:
            name = _text(meta, key)
            if name:
                return name
    parties = raw.get("counterparties")
    if isinstance(parties, list):
        for party in parties:
            if isinstance(party, Mapping) and party.get("type") not in _INTERMEDIARY_TYPES:
                name = _text(party, "name")
                if name:
                    return name
    return _text(raw, "merchant_name")


def map_transaction(
    raw: Mapping[str, Any],
    *,
    item_id: str,
    ledger_account_id: str,
    registry: CurrencyRegistry = DEFAULT_REGISTRY,
) -> BankTransaction:
    """Map one Plaid transaction object. Raises ``UnmappableTransaction``."""
    txn = raw.get("transaction_id")
    if not isinstance(txn, str) or not txn:
        raise UnmappableTransaction("<missing transaction_id>", "malformed:transaction_id")
    amount = _amount(raw, txn, registry)
    booked = _date(raw, "date", txn, required=True)
    assert booked is not None
    pending = raw.get("pending") is True
    pending_id = _text(raw, "pending_transaction_id")
    meta = raw.get("payment_meta")
    reference = _text(meta, "reference_number") if isinstance(meta, Mapping) else None
    description = _text(raw, "original_description") or _text(raw, "name") or ""
    mapped = BankTransaction(
        txn_id=ledger_txn_id(ledger_account_id, txn),
        account_id=ledger_account_id,
        source=SourceRef(SourceSystem.PLAID, item_id, "transaction", txn),
        status=TxnStatus.PENDING if pending else TxnStatus.POSTED,
        booked_date=booked,
        amount=amount,
        description=description,
        version="",
        value_date=_date(raw, "authorized_date", txn, required=False),
        counterparty_name=_counterparty_name(raw, inflow=amount.minor > 0),
        reference=reference,
        check_number=_text(raw, "check_number"),
        pending_link=ledger_txn_id(ledger_account_id, pending_id) if pending_id else None,
    )
    # Version = digest of exactly the fields ledger uses. Cosmetic Plaid changes (logos,
    # categories) therefore do not stale proposals; any change to a used field does.
    return dataclasses.replace(mapped, version=digest(mapped))


def map_account(raw: Mapping[str, Any]) -> PlaidAccount | None:
    account_id = raw.get("account_id")
    if not isinstance(account_id, str) or not account_id:
        return None
    balances = raw.get("balances")
    currency = _text(balances, "iso_currency_code") if isinstance(balances, Mapping) else None
    return PlaidAccount(
        account_id=account_id,
        name=_text(raw, "name") or _text(raw, "official_name") or account_id,
        mask=_text(raw, "mask"),
        currency=currency,
        type=_text(raw, "type") or "unknown",
        subtype=_text(raw, "subtype"),
    )
