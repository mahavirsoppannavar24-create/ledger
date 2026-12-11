"""Duplicate detection: suspected duplicate open items and bank transactions.

Items
-----
Two items are linked as suspected duplicates when all of the following hold:

* same entity cluster (``EntityResolution.cluster_of``; a vendor entered twice under two names
  is one cluster), same direction and same currency;
* ``|open_a - open_b| <= max(item_amount_tolerance_minor, floor(rate * max(open_a, open_b)))``,
  computed in integers / ``Decimal`` (the larger amount makes the test symmetric);
* issue dates at most ``item_date_window_days`` apart;
* document numbers (canonical form) agree:

  1. both absent, or equal; otherwise
  2. if their digit runs, read as numbers, differ, they are *different* documents, whatever the
     edit distance. Sequential numbering makes consecutive invoices one edit apart
     (``INV1001`` / ``INV1002``) and a weekly customer billed the same amount would otherwise
     have every second invoice quarantined, which then lets its payment be matched to the
     wrong invoice. The cost: a numeric typo (``1001`` keyed as ``1011``) is not caught here;
     the two items then compete in matching, where equal amount and entity make the
     abstention logic route the payment to a human;
  3. one number is the other with a leading letter prefix removed (``INV1001`` / ``1001``:
     the same document keyed with and without its series prefix);
  4. edit distance at most ``item_doc_number_max_edit_distance`` (letter-level variants such as
     ``INV1001`` / ``IN1001``).

Links are closed transitively (union-find). In each group the earliest item by
``(issue_date, item_id)`` is kept; the others are listed as duplicates and quarantined when
``quarantine_items`` is set. Candidate pairs come from buckets keyed by (cluster, direction,
currency), scanned in issue-date order with the date window as a sliding bound.

Transactions
------------
Same account, same amount (currency and minor units), same cleaned description, booked at most
``txn_date_window_days`` apart, different ids. Reported, never quarantined: banks do repeat
identical payments. Buckets are keyed by (currency, amount, account, cleaned text); inside a
bucket, sorted by booking date, linking consecutive entries within the window yields exactly
the connected components of the all-pairs relation (any two entries within the window have
every entry between them within it too), so the work is O(n log n) overall.

Findings are sorted by (kind, keep_id); reasons are deterministic text.

Indistinguishable twins
-----------------------
The kept item of a group is a convention (earliest issue date, then id), not evidence. When a
quarantined duplicate agrees with the kept item on everything a payment could be matched
against (issue date, open amount, document number, due date, terms and references), nothing in
the records says which of the two a payment settles. Such pairs are listed in
``MatchContext.twins``; the classifier does not propose a match that uses such a kept item (the
choice between two records the data cannot tell apart is a guess), and routes it to review as
ambiguous. The pairs are computed by the pipeline from the findings (``ledger.engine.pipeline``)
so that the validator, which imports pipeline helpers, stays independent of this detector. A
duplicate issued on another day, or with any other difference, is not a twin: the kept item is
then the earlier record, which is what the quarantine rule is for.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date
from decimal import ROUND_FLOOR, Decimal
from typing import Final, Literal

from ledger.config.ruleset import DuplicateRules, Ruleset
from ledger.contracts.engine import (
    DuplicateDetector,
    DuplicateFinding,
    EntityResolution,
    NormalizedItem,
    NormalizedTxn,
    PipelineOptions,
)
from ledger.domain import Direction
from ledger.engine.text import edit_distance
from ledger.errors import DefectError
from ledger.money import CurrencyRegistry, Money

__all__ = [
    "RuleDuplicateDetector",
    "build_duplicate_detector",
    "doc_numbers_agree",
]

_DIGIT_RUN_RE: Final = re.compile(r"[0-9]+")
_LEADING_LETTERS_RE: Final = re.compile(r"^[^0-9]+")


def doc_numbers_agree(a: str | None, b: str | None, max_distance: int) -> str | None:
    """Why two canonical document numbers denote the same document, or ``None`` if they don't.

    See the module docstring for the rules and their order.
    """
    if a is None and b is None:
        return "neither has a document number"
    if a is None or b is None:
        return None
    if a == b:
        return f"document numbers are equal ({a})"
    digits_a = [int(run) for run in _DIGIT_RUN_RE.findall(a)]
    digits_b = [int(run) for run in _DIGIT_RUN_RE.findall(b)]
    if (digits_a or digits_b) and digits_a != digits_b:
        return None
    bare_a, bare_b = _LEADING_LETTERS_RE.sub("", a), _LEADING_LETTERS_RE.sub("", b)
    if bare_a and bare_a == bare_b and (bare_a in (a, b)):
        return f"document numbers {a} and {b} differ only by a letter prefix"
    distance = edit_distance(a, b)
    if distance <= max_distance:
        return f"document numbers {a} and {b} are {distance} edit(s) apart"
    return None


class _UnionFind:
    def __init__(self) -> None:
        self._parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        self._parent.setdefault(x, x)
        root = x
        while self._parent[root] != root:
            root = self._parent[root]
        while self._parent[x] != root:
            self._parent[x], x = root, self._parent[x]
        return root

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            keep, drop = (ra, rb) if ra < rb else (rb, ra)
            self._parent[drop] = keep

    def groups(self) -> list[list[str]]:
        out: dict[str, list[str]] = {}
        for x in sorted(self._parent):
            out.setdefault(self.find(x), []).append(x)
        return [g for g in out.values() if len(g) > 1]


def _days(n: int) -> str:
    return f"{n} day" if n == 1 else f"{n} days"


class RuleDuplicateDetector:
    """``DuplicateDetector`` implementing the module docstring."""

    def __init__(self, rules: DuplicateRules, registry: CurrencyRegistry) -> None:
        self._rules = rules
        self._registry = registry

    def _fmt(self, value: Money) -> str:
        return value.format(registry=self._registry)

    def _tolerance(self, larger_minor: int) -> int:
        by_rate = (
            Decimal(larger_minor) * self._rules.item_amount_tolerance_rate
        ).to_integral_value(rounding=ROUND_FLOOR)
        return max(self._rules.item_amount_tolerance_minor, int(by_rate))

    # -- items -------------------------------------------------------------------------------

    def _item_link(self, a: NormalizedItem, b: NormalizedItem) -> str | None:
        """Reason ``b`` duplicates ``a`` (``a`` issued no later than ``b``), or ``None``."""
        open_a, open_b = a.item.open_amount, b.item.open_amount
        difference = abs(open_a.minor - open_b.minor)
        tolerance = self._tolerance(max(open_a.minor, open_b.minor))
        if difference > tolerance:
            return None
        docs = doc_numbers_agree(
            a.doc_ref, b.doc_ref, self._rules.item_doc_number_max_edit_distance
        )
        if docs is None:
            return None
        gap = (b.item.issue_date - a.item.issue_date).days
        currency = open_a.currency
        return (
            f"item {b.item_id} may duplicate {a.item_id}: same entity and direction, open "
            f"{self._fmt(open_a)} vs {self._fmt(open_b)} (difference "
            f"{self._fmt(Money(difference, currency))}, tolerance "
            f"{self._fmt(Money(tolerance, currency))}), issued {_days(gap)} apart, {docs}"
        )

    def _item_findings(
        self, items: Sequence[NormalizedItem], cluster_of: Mapping[str, str]
    ) -> list[DuplicateFinding]:
        buckets: dict[tuple[str, Direction, str], list[NormalizedItem]] = {}
        for n in items:
            try:
                cluster = cluster_of[n.item.counterparty_id]
            except KeyError:
                raise DefectError(
                    f"entity resolution has no cluster for counterparty {n.item.counterparty_id}"
                ) from None
            key = (cluster, n.item.direction, n.item.open_amount.currency)
            buckets.setdefault(key, []).append(n)

        uf = _UnionFind()
        reasons: dict[tuple[str, str], str] = {}
        window = self._rules.item_date_window_days
        for key in sorted(buckets):
            bucket = sorted(buckets[key], key=lambda n: (n.item.issue_date, n.item_id))
            for i, a in enumerate(bucket):
                for b in bucket[i + 1 :]:
                    if (b.item.issue_date - a.item.issue_date).days > window:
                        break
                    reason = self._item_link(a, b)
                    if reason is not None:
                        uf.union(a.item_id, b.item_id)
                        reasons[(a.item_id, b.item_id)] = reason

        by_id = {n.item_id: n for n in items}
        return [
            self._finding(
                "item",
                group,
                key=lambda i: (by_id[i].item.issue_date, i),
                reasons=reasons,
                quarantine=self._rules.quarantine_items,
            )
            for group in uf.groups()
        ]

    # -- transactions ------------------------------------------------------------------------

    def _txn_findings(self, txns: Sequence[NormalizedTxn]) -> list[DuplicateFinding]:
        buckets: dict[tuple[str, int, str, str], list[NormalizedTxn]] = {}
        for n in txns:
            amount = n.txn.amount
            key = (amount.currency, amount.minor, n.txn.account_id, n.cleaned_text)
            buckets.setdefault(key, []).append(n)

        uf = _UnionFind()
        reasons: dict[tuple[str, str], str] = {}
        window = self._rules.txn_date_window_days
        for key in sorted(buckets):
            bucket = sorted(buckets[key], key=lambda n: (n.txn.booked_date, n.txn_id))
            for a, b in itertools.pairwise(bucket):
                gap = (b.txn.booked_date - a.txn.booked_date).days
                if gap > window:
                    continue
                uf.union(a.txn_id, b.txn_id)
                text = f"description {a.cleaned_text!r}" if a.cleaned_text else "no description"
                reasons[(a.txn_id, b.txn_id)] = (
                    f"transaction {b.txn_id} may duplicate {a.txn_id}: same account "
                    f"{a.txn.account_id}, amount {self._fmt(a.txn.amount)}, {text}, booked "
                    f"{_days(gap)} apart"
                )

        by_id = {n.txn_id: n for n in txns}
        return [
            self._finding(
                "transaction",
                group,
                key=lambda t: (by_id[t].txn.booked_date, t),
                reasons=reasons,
                quarantine=False,
            )
            for group in uf.groups()
        ]

    # -- common ------------------------------------------------------------------------------

    @staticmethod
    def _finding(
        kind: Literal["item", "transaction"],
        group: Iterable[str],
        *,
        key: Callable[[str], tuple[date, str]],
        reasons: Mapping[tuple[str, str], str],
        quarantine: bool,
    ) -> DuplicateFinding:
        members = sorted(group, key=key)
        keep, rest = members[0], tuple(sorted(members[1:]))
        member_set = set(members)
        text = tuple(reasons[pair] for pair in sorted(reasons) if pair[0] in member_set)
        return DuplicateFinding(
            kind=kind,
            keep_id=keep,
            duplicate_ids=rest,
            reasons=text,
            quarantine=quarantine,
        )

    def detect(
        self,
        txns: Sequence[NormalizedTxn],
        items: Sequence[NormalizedItem],
        resolution: EntityResolution,
    ) -> tuple[DuplicateFinding, ...]:
        findings = [
            *self._item_findings(items, resolution.cluster_of),
            *self._txn_findings(txns),
        ]
        return tuple(sorted(findings, key=lambda f: (f.kind, f.keep_id)))


def build_duplicate_detector(ruleset: Ruleset, options: PipelineOptions) -> DuplicateDetector:
    """Registry factory (``ledger.engine.registry``). Options do not affect detection."""
    return RuleDuplicateDetector(ruleset.duplicates, ruleset.currency_registry)
