"""Method (a): a conventional greedy rules matcher.

This is the kind of cascade most accounting tools ship, implemented here independently of the
engine (it imports no engine stage) so the comparison measures the engine, not shared code:

1. **Reference rule.** Transactions in booking-date order (ties by id). Tokens of the bank
   description, structured reference and check number (single tokens and adjacent pairs) are
   compared with item document numbers and item references after upper-casing, removing
   separators and stripping leading zeros from digit runs. If the referenced open items' remaining
   balances add up to the bank amount exactly, the payment is applied to all of them; if exactly
   one item is referenced, the payment is applied to it up to its remaining balance ("apply cash
   to the cited invoice"); otherwise the rule does not fire.
2. **Amount-and-name rule.** For transactions still unmatched, again in date order: items whose
   remaining (untouched) balance equals the bank amount and whose counterparty name is similar
   enough to the description (share of the name's tokens found in the description, exact token
   or a prefix of at least three characters for truncated names) are candidates; the item with the
   earliest due date (then issue date, then id) is taken -- first come, first served.

Items are consumed as they are applied, so earlier transactions win contested items. The method
never abstains, never creates adjustments, and has no notion of evidence strength.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Final

from ledger.domain import BankTransaction, Direction, EngineInput, OpenItem, TxnStatus

_SEPARATORS: Final = re.compile(r"[^0-9A-Z]")
_DIGITS: Final = re.compile(r"\d+")
_TOKEN: Final = re.compile(r"[0-9A-Z][0-9A-Z#./-]*")
_NAME_TOKEN: Final = re.compile(r"[0-9A-Z]+")
_LEGAL: Final = frozenset({"LLC", "INC", "CO", "LTD", "GROUP", "CORP", "COMPANY", "LIMITED"})


@dataclass(frozen=True, slots=True)
class GreedyConfig:
    name_similarity_min_permille: int = 600
    prefix_min_chars: int = 3


@dataclass(frozen=True, slots=True)
class GreedyMatch:
    txn_id: str
    rule: str  # "reference" or "amount_and_name"
    allocations: tuple[tuple[str, int], ...]  # (item_id, amount minor), sorted by item id

    def allocation_set(self) -> frozenset[tuple[str, int]]:
        return frozenset(self.allocations)


def _ref_key(text: str) -> str:
    compact = _SEPARATORS.sub("", text.upper())
    return _DIGITS.sub(lambda m: m.group(0).lstrip("0") or "0", compact)


def _txn_ref_keys(txn: BankTransaction) -> set[str]:
    texts = [txn.description, txn.reference or "", txn.check_number or ""]
    keys: set[str] = set()
    for text in texts:
        tokens = _TOKEN.findall(text.upper())
        for i, token in enumerate(tokens):
            keys.add(_ref_key(token))
            if i + 1 < len(tokens):
                keys.add(_ref_key(token + tokens[i + 1]))
    keys.discard("")
    return keys


def _name_tokens(name: str) -> list[str]:
    return [t for t in _NAME_TOKEN.findall(name.upper()) if t not in _LEGAL]


def name_similarity_permille(description: str, counterparty_name: str, prefix_min: int) -> int:
    """Share (permille) of the counterparty name's tokens present in the description."""
    wanted = _name_tokens(counterparty_name)
    if not wanted:
        return 0
    have = set(_NAME_TOKEN.findall(description.upper()))
    found = 0
    for token in wanted:
        if token in have or any(
            len(h) >= prefix_min and token.startswith(h) and h not in _LEGAL for h in have
        ):
            found += 1
    return 1000 * found // len(wanted)


def _locked(txn: BankTransaction, engine_input: EngineInput) -> bool:
    return any(
        (lock.account_id is None or lock.account_id == txn.account_id)
        and txn.booked_date <= lock.locked_through
        for lock in engine_input.period_locks
    )


def _due(item: OpenItem) -> date:
    return item.due_date or item.issue_date


def greedy_match(
    engine_input: EngineInput, config: GreedyConfig | None = None
) -> tuple[GreedyMatch, ...]:
    """Run the two-rule cascade. Returns matches sorted by transaction id."""
    cfg = config or GreedyConfig()
    names = {c.counterparty_id: c.display_name for c in engine_input.counterparties}
    items = {i.item_id: i for i in engine_input.items if i.open_amount.minor > 0}
    remaining = {item_id: item.open_amount.minor for item_id, item in items.items()}
    by_key: dict[str, set[str]] = defaultdict(set)
    by_amount: dict[tuple[str, Direction, int], list[str]] = defaultdict(list)
    for item in items.values():
        key3 = (item.open_amount.currency, item.direction, item.open_amount.minor)
        by_amount[key3].append(item.item_id)
        for text in (item.doc_number or "", *item.references):
            key = _ref_key(text)
            if key:
                by_key[key].add(item.item_id)

    txns = sorted(
        (
            t
            for t in engine_input.transactions
            if t.status is TxnStatus.POSTED and t.amount.minor != 0 and not _locked(t, engine_input)
        ),
        key=lambda t: (t.booked_date, t.txn_id),
    )
    matches: dict[str, GreedyMatch] = {}

    def eligible(item_id: str, txn: BankTransaction) -> bool:
        item = items[item_id]
        return (
            remaining[item_id] > 0
            and item.open_amount.currency == txn.amount.currency
            and item.direction is Direction.of_amount(txn.amount)
        )

    def apply(txn: BankTransaction, rule: str, allocations: Iterable[tuple[str, int]]) -> None:
        ordered = tuple(sorted(allocations))
        for item_id, amount in ordered:
            remaining[item_id] -= amount
        matches[txn.txn_id] = GreedyMatch(txn.txn_id, rule, ordered)

    for txn in txns:
        abs_amount = abs(txn.amount.minor)
        cited = sorted(
            {i for key in _txn_ref_keys(txn) for i in by_key.get(key, ()) if eligible(i, txn)}
        )
        if not cited:
            continue
        if sum(remaining[i] for i in cited) == abs_amount:
            apply(txn, "reference", [(i, remaining[i]) for i in cited])
        elif len(cited) == 1:
            apply(txn, "reference", [(cited[0], min(abs_amount, remaining[cited[0]]))])

    for txn in txns:
        if txn.txn_id in matches:
            continue
        abs_amount = abs(txn.amount.minor)
        bucket = by_amount.get(
            (txn.amount.currency, Direction.of_amount(txn.amount), abs_amount), []
        )
        candidates: list[OpenItem] = [
            items[i]
            for i in bucket
            if eligible(i, txn)
            and remaining[i] == abs_amount
            and remaining[i] == items[i].open_amount.minor
            and name_similarity_permille(
                txn.description + " " + (txn.counterparty_name or ""),
                names.get(items[i].counterparty_id, ""),
                cfg.prefix_min_chars,
            )
            >= cfg.name_similarity_min_permille
        ]
        if candidates:
            best = min(candidates, key=lambda i: (_due(i), i.issue_date, i.item_id))
            apply(txn, "amount_and_name", [(best.item_id, abs_amount)])

    return tuple(matches[t] for t in sorted(matches))


def predictions(matches: Sequence[GreedyMatch]) -> dict[str, frozenset[tuple[str, int]]]:
    return {m.txn_id: m.allocation_set() for m in matches}


__all__ = [
    "GreedyConfig",
    "GreedyMatch",
    "greedy_match",
    "name_similarity_permille",
    "predictions",
]
