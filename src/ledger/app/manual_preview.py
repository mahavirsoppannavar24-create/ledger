"""Read-only preview of a manual match: the balance check shown before submission.

The preview reads the transaction, the items' effective open balances and the active rule set's
adjustment rules, and evaluates the balance identity

    sum(allocations) = |transaction amount| + sum(sign(kind, direction) * adjustment)

for the rows the reviewer entered. It changes nothing. ``ledger.app.review.create_manual_match``
remains the authority: it repeats every check under the engine's validator when the match is
submitted, so a preview that balanced can still be refused if the data changed in between.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from ledger.app.authz import Permission, require
from ledger.app.common import active_ruleset
from ledger.app.container import AppContainer
from ledger.domain import Actor, AdjustmentKind, BankTransaction, Direction, adjustment_sign
from ledger.errors import InputError, MoneyError, NotFound
from ledger.money import Money


@dataclass(frozen=True, slots=True)
class AllocationRow:
    item_id: str
    amount_text: str


@dataclass(frozen=True, slots=True)
class AdjustmentRow:
    rule_id: str
    amount_text: str
    item_id: str


@dataclass(frozen=True, slots=True)
class RuleOption:
    rule_id: str
    label: str
    kind: AdjustmentKind
    applies: bool  # the rule is defined for the transaction's direction


@dataclass(frozen=True, slots=True)
class CheckedAllocation:
    item_id: str
    amount: Money | None
    doc_number: str | None
    open_amount: Money | None
    problem: str | None


@dataclass(frozen=True, slots=True)
class CheckedAdjustment:
    rule_id: str
    label: str
    amount: Money | None
    sign: int
    item_id: str | None
    problem: str | None


@dataclass(frozen=True, slots=True)
class ManualPreview:
    txn: BankTransaction
    direction: Direction
    ruleset_id: str
    rules: tuple[RuleOption, ...]
    allocations: tuple[CheckedAllocation, ...]
    adjustments: tuple[CheckedAdjustment, ...]
    allocated: Money
    required: Money
    adjusted: Money
    problems: tuple[str, ...] = field(default=())

    @property
    def balanced(self) -> bool:
        return (
            not self.problems
            and bool(self.allocations)
            and self.allocated.minor == self.required.minor
        )

    @property
    def magnitude(self) -> Money:
        return abs(self.txn.amount)

    @property
    def difference(self) -> Money:
        return Money(self.allocated.minor - self.required.minor, self.allocated.currency)


def _amount(text: str, currency: str) -> tuple[Money | None, str | None]:
    raw = text.strip().replace(",", "")
    if not raw:
        return None, "amount is missing"
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None, f"{text!r} is not an amount"
    if not value.is_finite() or value <= 0:
        return None, "amounts must be positive"
    try:
        return Money.from_decimal(value, currency), None
    except MoneyError as exc:
        return None, exc.message


def preview_manual_match(
    c: AppContainer,
    actor: Actor,
    workspace_id: str,
    *,
    txn_id: str,
    allocations: Sequence[AllocationRow],
    adjustments: Sequence[AdjustmentRow],
) -> ManualPreview:
    require(actor, Permission.MANUAL_MATCH)
    problems: list[str] = []
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        ruleset = active_ruleset(uow)
        txn = uow.sources.get_transaction(txn_id)
        if txn is None:
            raise NotFound(f"transaction {txn_id} not found")
        if txn.amount.is_zero:
            raise InputError("a zero-amount transaction cannot be matched")
        direction = Direction.of_amount(txn.amount)
        currency = txn.amount.currency
        rules = tuple(
            RuleOption(r.id, r.label, r.kind, direction in r.directions)
            for r in ruleset.adjustments
        )
        by_id = {r.rule_id: r for r in rules}

        seen: set[str] = set()
        checked: list[CheckedAllocation] = []
        for row in allocations:
            amount, problem = _amount(row.amount_text, currency)
            item = uow.sources.get_item(row.item_id)
            if row.item_id in seen:
                problem = "this item is already allocated above"
            seen.add(row.item_id)
            if item is None:
                checked.append(CheckedAllocation(row.item_id, amount, None, None, "item not found"))
                continue
            if problem is None and item.direction is not direction:
                problem = (
                    f"item is {item.direction.value}; the transaction settles "
                    f"{direction.value} items"
                )
            if problem is None and item.open_amount.currency != currency:
                problem = f"item is in {item.open_amount.currency}, the transaction in {currency}"
            checked.append(
                CheckedAllocation(row.item_id, amount, item.doc_number, item.open_amount, problem)
            )

        adjusted_minor = 0
        checked_adj: list[CheckedAdjustment] = []
        for adj in adjustments:
            amount, problem = _amount(adj.amount_text, currency)
            option = by_id.get(adj.rule_id)
            item_ref = adj.item_id.strip() or None
            sign = 0
            if option is None:
                problem = f"no adjustment rule {adj.rule_id!r} in {ruleset.ruleset_id}"
            elif not option.applies:
                problem = f"rule {adj.rule_id} does not apply to {direction.value} items"
            else:
                sign = adjustment_sign(option.kind, direction)
            if problem is None and item_ref is not None and item_ref not in seen:
                problem = "the adjustment's item is not among the allocations"
            if problem is None and amount is not None:
                adjusted_minor += sign * amount.minor
            checked_adj.append(
                CheckedAdjustment(
                    adj.rule_id,
                    option.label if option else adj.rule_id,
                    amount,
                    sign,
                    item_ref,
                    problem,
                )
            )

    # Same semantics as the engine and ``create_manual_match``: an allocation includes any
    # adjustment taken on its item, so it never exceeds the open balance, and an item named by
    # an adjustment must be allocated its whole open balance.
    adjusted_items = {a.item_id for a in checked_adj if a.item_id is not None and a.problem is None}
    final: list[CheckedAllocation] = []
    for checked_line in checked:
        line = checked_line
        if line.problem is None and line.amount is not None and line.open_amount is not None:
            issue: str | None = None
            if line.amount.minor > line.open_amount.minor:
                issue = "exceeds the item's effective open balance"
            elif line.item_id in adjusted_items and line.amount.minor != line.open_amount.minor:
                issue = (
                    "an adjustment on this item settles it: allocate its whole open balance "
                    "(the allocation includes the adjustment)"
                )
            if issue is not None:
                line = CheckedAllocation(
                    line.item_id, line.amount, line.doc_number, line.open_amount, issue
                )
        final.append(line)
    problems.extend(f"allocation to {a.item_id}: {a.problem}" for a in final if a.problem)
    problems.extend(f"adjustment {a.rule_id}: {a.problem}" for a in checked_adj if a.problem)
    if not final:
        problems.append("add at least one allocation")
    allocated = sum(a.amount.minor for a in final if a.amount is not None)
    return ManualPreview(
        txn=txn,
        direction=direction,
        ruleset_id=ruleset.ruleset_id,
        rules=rules,
        allocations=tuple(final),
        adjustments=tuple(checked_adj),
        allocated=Money(allocated, currency),
        required=Money(abs(txn.amount.minor) + adjusted_minor, currency),
        adjusted=Money(adjusted_minor, currency),
        problems=tuple(problems),
    )
