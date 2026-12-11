"""Tolerance rules as labelled adjustments.

A bank amount rarely equals the open balances it settles: processors net their fees, customers
take early-payment discounts, small short-pays are written off, payers overpay. The rule set
lists which of these differences are acceptable (``[[adjustments]]``); this module answers two
questions about them, both in exact integer minor units:

* ``envelope(txn)``: how far the sum of settled open balances may lie above (``plus_minor``)
  or below (``minus_minor``) the bank magnitude ``|A|`` for *some* applicable rule to explain
  the difference. Candidate generation and pattern enumeration search inside
  ``[|A| - minus_minor, |A| + plus_minor]``.
* ``decompose(items, txn)``: the canonical single adjustment explaining one concrete
  difference ``D = sum(allocations) - |A|``, or ``None`` when no rule allows it.

The reconciliation identity (``ledger.domain``) is
``sum(allocations) = |A| + sum(adjustment_sign(kind, direction) * adjustment.amount)``, so a
positive ``D`` needs a positive-sign adjustment and a negative ``D`` a negative-sign one. The
adjustment amount is always exactly ``|D|``; rules decide *whether* a difference is acceptable,
never what it is, so the identity holds by construction and nothing is rounded silently.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import localcontext
from functools import lru_cache
from typing import Final, NamedTuple

from ledger.config.ruleset import AdjustmentRule, Ruleset
from ledger.domain import (
    Adjustment,
    AdjustmentKind,
    BankTransaction,
    Direction,
    OpenItem,
    adjustment_sign,
)
from ledger.errors import CurrencyMismatchError, MoneyPrecisionError, RulesetError
from ledger.money import Money

# Decimal precision for every rate multiplication in this module. Amounts up to 2**63 minor
# units times a rate with up to 30 significant digits stay exact before the explicit rounding.
DECIMAL_PRECISION: Final = 50

# Which kind explains a difference when several could. Filtering this
# order by the sign the difference needs gives exactly the documented preference lists:
#   receivable, D > 0: discount, bank fee, short-pay write-off
#   payable,    D > 0: discount
#   receivable, D < 0: overpayment
#   payable,    D < 0: bank fee (charged on top), overpayment
KIND_PREFERENCE: Final[tuple[AdjustmentKind, ...]] = (
    AdjustmentKind.EARLY_PAYMENT_DISCOUNT,
    AdjustmentKind.BANK_FEE,
    AdjustmentKind.SHORT_PAY_WRITEOFF,
    AdjustmentKind.OVERPAYMENT,
)


@dataclass(frozen=True, slots=True)
class ApplicableRule:
    """A rule that applies to one transaction, with its sign and its cap for that amount."""

    rule: AdjustmentRule
    sign: int  # adjustment_sign(rule.kind, transaction direction)
    cap_minor: int  # min(max_abs in minor units, floor(max_rate * |A|))


class Envelope(NamedTuple):
    """``(plus_minor, minus_minor, rules)``: the amount window adjustments can bridge."""

    plus_minor: int  # largest cap among positive-sign rules (sum of items above |A|)
    minus_minor: int  # largest cap among negative-sign rules (sum of items below |A|)
    rules: tuple[ApplicableRule, ...]  # in rule-set order


@lru_cache(maxsize=512)
def _regex(pattern: str) -> re.Pattern[str]:
    # Same flags as rule-set validation (ledger.config.ruleset._compile).
    return re.compile(pattern, re.IGNORECASE)


def absolute_cap_minor(rule: AdjustmentRule, currency: str, ruleset: Ruleset) -> int | None:
    """``max_abs[currency]`` in minor units; ``None`` when the rule names no cap for it.

    A currency missing from ``max_abs`` means the rule does not apply to that currency: there
    is no implicit conversion between currencies.
    """
    amount = rule.max_abs.get(currency)
    if amount is None:
        return None
    try:
        return Money.from_decimal(amount, currency, registry=ruleset.currency_registry).minor
    except MoneyPrecisionError as exc:
        raise RulesetError(f"adjustments.{rule.id}.max_abs.{currency}", str(exc)) from exc


def check_adjustment_caps(ruleset: Ruleset) -> None:
    """Fail at stage construction, not mid-run, when a cap is finer than its currency allows
    (e.g. ``JPY = 0.5``). Codes unknown to the registry are skipped: transactions in them are
    excluded by the pipeline before any stage runs."""
    for rule in ruleset.adjustments:
        for code in sorted(rule.max_abs):
            if code in ruleset.currency_registry:
                absolute_cap_minor(rule, code, ruleset)


def rule_cap_minor(rule: AdjustmentRule, txn: BankTransaction, ruleset: Ruleset) -> int | None:
    """Cap of ``rule`` for this transaction, or ``None`` if the currency is not covered."""
    cap = absolute_cap_minor(rule, txn.amount.currency, ruleset)
    if cap is None or rule.max_rate is None:
        return cap
    with localcontext() as ctx:
        ctx.prec = DECIMAL_PRECISION
        rate_cap = abs(txn.amount).scale(rule.max_rate, rounding="floor").minor
    return min(cap, rate_cap)


def applicable_rules(txn: BankTransaction, ruleset: Ruleset) -> tuple[ApplicableRule, ...]:
    """Rules whose direction, currency and (if set) description pattern admit ``txn``."""
    direction = Direction.of_amount(txn.amount)
    out: list[ApplicableRule] = []
    for rule in ruleset.adjustments:
        if direction not in rule.directions:
            continue
        if (
            rule.description_regex is not None
            and _regex(rule.description_regex).search(txn.description) is None
        ):
            continue
        cap = rule_cap_minor(rule, txn, ruleset)
        if cap is None:
            continue
        out.append(ApplicableRule(rule, adjustment_sign(rule.kind, direction), cap))
    return tuple(out)


def envelope(txn: BankTransaction, ruleset: Ruleset) -> Envelope:
    rules = applicable_rules(txn, ruleset)
    plus = max((r.cap_minor for r in rules if r.sign > 0), default=0)
    minus = max((r.cap_minor for r in rules if r.sign < 0), default=0)
    return Envelope(plus, minus, rules)


def expected_discount_minor(
    items: Sequence[tuple[OpenItem, Money]], rule: AdjustmentRule
) -> int | None:
    """Sum of per-item discounts ``scale(open, terms.discount_rate, rule.rounding)``.

    ``None`` when any item lacks discount terms: a discount is only explained by terms every
    settled item actually carries.
    """
    total = 0
    for item, _ in items:
        terms = item.terms
        if (
            terms is None
            or terms.discount_rate is None
            or terms.discount_days is None
            or terms.discount_rate <= 0
        ):
            return None
        with localcontext() as ctx:
            ctx.prec = DECIMAL_PRECISION
            total += item.open_amount.scale(terms.discount_rate, rounding=rule.rounding).minor
    return total


def _discount_allows(
    items: Sequence[tuple[OpenItem, Money]],
    txn: BankTransaction,
    rule: AdjustmentRule,
    difference: int,
) -> bool:
    for item, allocation in items:
        # A discount is taken on a settled balance; it never explains a part-payment.
        if allocation.minor != item.open_amount.minor:
            return False
        terms = item.terms
        if terms is None or terms.discount_days is None:
            return False
        deadline = item.issue_date + timedelta(days=terms.discount_days + rule.grace_days)
        if txn.booked_date > deadline:
            return False
    expected = expected_discount_minor(items, rule)
    return expected is not None and abs(difference - expected) <= rule.tolerance_minor


def decompose_with_rule(
    items: Sequence[tuple[OpenItem, Money]],
    txn: BankTransaction,
    ruleset: Ruleset,
    *,
    rules: Sequence[ApplicableRule] | None = None,
) -> tuple[tuple[Adjustment, ...], ApplicableRule | None] | None:
    """``decompose`` that also returns the rule used (its cap is the amount term's band)."""
    if not items:
        raise ValueError("decompose needs at least one allocation")
    currency = txn.amount.currency
    allocated = 0
    for item, allocation in items:
        if allocation.currency != currency:
            raise CurrencyMismatchError(currency, allocation.currency)
        if item.open_amount.currency != currency:
            raise CurrencyMismatchError(currency, item.open_amount.currency)
        allocated += allocation.minor
    difference = allocated - abs(txn.amount.minor)
    if difference == 0:
        return (), None
    wanted = 1 if difference > 0 else -1
    candidates = applicable_rules(txn, ruleset) if rules is None else rules
    for kind in KIND_PREFERENCE:
        for applicable in candidates:
            rule = applicable.rule
            if rule.kind is not kind or applicable.sign != wanted:
                continue
            if abs(difference) > applicable.cap_minor:
                continue
            if kind is AdjustmentKind.EARLY_PAYMENT_DISCOUNT and not _discount_allows(
                items, txn, rule, difference
            ):
                continue
            item_id = (
                items[0][0].item_id
                if kind is AdjustmentKind.EARLY_PAYMENT_DISCOUNT and len(items) == 1
                else None
            )
            adjustment = Adjustment(
                kind=kind,
                rule_id=ruleset.qualified_rule_id(rule.id),
                amount=Money(abs(difference), currency),
                label=rule.label,
                item_id=item_id,
            )
            return (adjustment,), applicable
    return None


def decompose(
    items: Sequence[tuple[OpenItem, Money]],
    txn: BankTransaction,
    ruleset: Ruleset,
    *,
    rules: Sequence[ApplicableRule] | None = None,
) -> tuple[Adjustment, ...] | None:
    """Canonical single adjustment for ``D = sum(allocations) - |A|``.

    ``items`` pairs each open item with the amount allocated to it. Returns ``()`` when
    ``D == 0``, a one-element tuple when the first rule (kinds in ``KIND_PREFERENCE`` order,
    rules in rule-set order) whose sign matches, whose cap covers ``|D|`` and whose kind-specific
    conditions hold, and ``None`` when no rule permits the difference. ``rules`` lets callers
    reuse the transaction's ``envelope(...).rules``.
    """
    found = decompose_with_rule(items, txn, ruleset, rules=rules)
    return None if found is None else found[0]


def signed_adjustment_total(adjustments: Sequence[Adjustment], direction: Direction) -> int:
    """``sum(sign * amount)`` in minor units: the adjustment side of the balance identity."""
    return sum(adjustment_sign(a.kind, direction) * a.amount.minor for a in adjustments)


__all__ = [
    "DECIMAL_PRECISION",
    "KIND_PREFERENCE",
    "ApplicableRule",
    "Envelope",
    "absolute_cap_minor",
    "applicable_rules",
    "check_adjustment_caps",
    "decompose",
    "decompose_with_rule",
    "envelope",
    "expected_discount_minor",
    "rule_cap_minor",
    "signed_adjustment_total",
]
