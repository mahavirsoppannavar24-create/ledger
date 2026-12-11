"""Results by case type, and the recall ceiling of a method that does not guess.

Recall alone mixes two kinds of miss: matches the data identifies that a method failed to find,
and matches the data cannot identify at all, where any proposal would be a guess between
readings the records do not distinguish. A method that never guesses must abstain on the second
kind, so its recall is bounded by the share of true matches that are *knowable*. The benchmark
reports that ceiling next to each method's recall, and splits every method's results by the
generator's case type (behaviour and how the reference was shown) so that the remaining gap can
be located.

Unknowable cases (model-free criteria on the records the engine sees; the ground truth is used
only to name the true reading, never by the engine):

* **U1** a true item has a *same-day identical copy*: another open item of the same counterparty
  and direction with the same document number, total, open amount, issue date, due date, terms,
  memo and references. Nothing in the records says which of the two the payment settles.
* **U2** a partial payment (installment) whose reference is missing or mistyped, where the payer
  has another open item issued no later than the payment with an open amount above the payment,
  and the true item is not singled out by equal-installment divisibility (its open amount is a
  whole multiple, at most ``installments_max`` times, of the payment while the other's is not).
  Any of those items could be the part-paid one.
* **U3** a one-to-one full settlement without a reference where the payer has another open item,
  issued no later than the payment, with the same open amount.
* **U4** a consolidated (lumped) payment without a reference where another subset of the payer's
  open items issued no later than the payment has the same total.

A transaction counts once, under the first criterion it meets. The criteria are deliberately
narrow (a reading the date or memo evidence could still separate is counted as knowable), so
the ceiling is an upper bound on what a non-guessing method can reach, not a target the engine
is expected to meet.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from ledger.bench.generator import Behaviour, SyntheticDataset, TruthEntry
from ledger.bench.metrics import AllocationSet, ratio
from ledger.domain import OpenItem
from ledger.engine.subset_sum import find_subsets

__all__ = [
    "CaseCounts",
    "CaseRow",
    "RecallCeiling",
    "case_rows",
    "recall_ceiling",
    "unknowable",
]

# Bounds of the U4 subset search. A search that does not finish counts the payment as
# knowable, which can only raise the ceiling.
_U4_MAX_SIZE = 8
_U4_MAX_NODES = 200_000


@dataclass(frozen=True, slots=True)
class RecallCeiling:
    with_truth: int  # transactions with a true reading
    unknowable: Mapping[str, int]  # criterion (U1..U4) -> transactions
    knowable: int
    ceiling: Decimal | None  # knowable / with_truth


@dataclass(frozen=True, slots=True)
class CaseCounts:
    proposed: int
    correct: int
    wrong: int
    recall: Decimal | None  # correct / transactions with a true reading in the case


@dataclass(frozen=True, slots=True)
class CaseRow:
    dimension: str  # "behaviour" or "reference"
    case: str
    transactions: int
    with_truth: int
    unknowable: int
    by_method: Mapping[str, CaseCounts]  # method -> counts


def _profile(item: OpenItem) -> tuple[object, ...]:
    return (
        item.counterparty_id,
        item.direction,
        item.kind,
        item.doc_number,
        item.total,
        item.open_amount,
        item.issue_date,
        item.due_date,
        item.terms,
        item.memo,
        tuple(sorted(item.references)),
    )


class _Book:
    """The records the criteria look at, indexed once per dataset."""

    def __init__(self, dataset: SyntheticDataset) -> None:
        items = dataset.engine_input.items
        self.items = {i.item_id: i for i in items}
        self.booked: dict[str, date] = {
            t.txn_id: t.booked_date for t in dataset.engine_input.transactions
        }
        self.amount: dict[str, int] = {
            t.txn_id: abs(t.amount.minor) for t in dataset.engine_input.transactions
        }
        self.profiles = Counter(_profile(i) for i in items)
        self.by_party: dict[tuple[str, object], list[OpenItem]] = {}
        for i in items:
            self.by_party.setdefault((i.counterparty_id, i.direction), []).append(i)
        self.max_installments = int(dataset.config.get("installments_max", 4))

    def others(self, entry: TruthEntry, true_ids: frozenset[str]) -> list[OpenItem]:
        """Open items of the payer, issued no later than the payment, not in the truth."""
        first = self.items[entry.allocations[0].item_id]
        booked = self.booked[entry.txn_id]
        return [
            i
            for i in self.by_party.get((first.counterparty_id, first.direction), ())
            if i.item_id not in true_ids and i.issue_date <= booked
        ]


def _divisible(open_minor: int, paid_minor: int, max_installments: int) -> bool:
    return (
        paid_minor > 0
        and open_minor % paid_minor == 0
        and 2 <= open_minor // paid_minor <= max_installments
    )


def _criterion(entry: TruthEntry, book: _Book) -> str | None:
    if not entry.allocations:
        return None
    true_ids = frozenset(a.item_id for a in entry.allocations)
    true_items = [book.items[i] for i in sorted(true_ids)]
    if any(book.profiles[_profile(i)] > 1 for i in true_items):
        return "U1"
    reference_usable = entry.reference_shown == "exact"
    partial = any(
        a.amount_minor < book.items[a.item_id].open_amount.minor for a in entry.allocations
    )
    if partial and not reference_usable and len(true_items) == 1:
        paid = entry.allocations[0].amount_minor
        own = _divisible(true_items[0].open_amount.minor, paid, book.max_installments)
        for other in book.others(entry, true_ids):
            if other.open_amount.minor <= paid:
                continue
            if not own or _divisible(other.open_amount.minor, paid, book.max_installments):
                return "U2"
        return None
    if entry.reference_shown != "missing" or partial:
        return None
    if len(true_items) == 1:
        target = true_items[0].open_amount.minor
        if any(o.open_amount.minor == target for o in book.others(entry, true_ids)):
            return "U3"
        return None
    total = sum(i.open_amount.minor for i in true_items)
    pool = [*true_items, *book.others(entry, true_ids)]
    found = find_subsets(
        [(i.item_id, i.open_amount.minor) for i in pool],
        total,
        total,
        min_size=2,
        max_size=min(_U4_MAX_SIZE, len(pool)),
        max_nodes=_U4_MAX_NODES,
        max_results=2,
    )
    if found.overflow_reason == "nodes":
        return None
    return "U4" if any(frozenset(s) != true_ids for s in found.subsets) else None


def unknowable(dataset: SyntheticDataset) -> dict[str, str]:
    """Transaction id -> the criterion (U1..U4) that makes its true reading unknowable."""
    book = _Book(dataset)
    out: dict[str, str] = {}
    for entry in dataset.truth:
        criterion = _criterion(entry, book)
        if criterion is not None:
            out[entry.txn_id] = criterion
    return out


def recall_ceiling(dataset: SyntheticDataset, unknown: Mapping[str, str]) -> RecallCeiling:
    with_truth = sum(1 for t in dataset.truth if not t.is_noise)
    counts = Counter(unknown.values())
    knowable = with_truth - len(unknown)
    return RecallCeiling(
        with_truth=with_truth,
        unknowable={c: counts.get(c, 0) for c in ("U1", "U2", "U3", "U4")},
        knowable=knowable,
        ceiling=ratio(knowable, with_truth),
    )


def _key(entry: TruthEntry, dimension: str) -> str:
    if dimension == "behaviour":
        return entry.behaviour.value
    return "noise" if entry.behaviour is Behaviour.NOISE else entry.reference_shown


def case_rows(
    dataset: SyntheticDataset,
    predictions: Mapping[str, Mapping[str, AllocationSet]],
    unknown: Mapping[str, str],
    *,
    dimensions: Sequence[str] = ("behaviour", "reference"),
) -> tuple[CaseRow, ...]:
    """Per case type: transactions, how many are unknowable, and each method's proposals,
    correct and wrong proposals and recall. ``predictions`` maps method -> txn -> allocations."""
    rows: list[CaseRow] = []
    for dimension in dimensions:
        groups: dict[str, list[TruthEntry]] = {}
        for entry in dataset.truth:
            groups.setdefault(_key(entry, dimension), []).append(entry)
        for case in sorted(groups):
            entries = groups[case]
            with_truth = sum(1 for e in entries if not e.is_noise)
            rows.append(
                CaseRow(
                    dimension=dimension,
                    case=case,
                    transactions=len(entries),
                    with_truth=with_truth,
                    unknowable=sum(1 for e in entries if e.txn_id in unknown),
                    by_method={
                        method: _counts(entries, predicted, with_truth)
                        for method, predicted in sorted(predictions.items())
                    },
                )
            )
    return tuple(rows)


def _counts(
    entries: Iterable[TruthEntry], predicted: Mapping[str, AllocationSet], with_truth: int
) -> CaseCounts:
    proposed = correct = 0
    for entry in entries:
        guess = predicted.get(entry.txn_id)
        if guess is None:
            continue
        proposed += 1
        if guess == entry.allocation_set():
            correct += 1
    return CaseCounts(
        proposed=proposed,
        correct=correct,
        wrong=proposed - correct,
        recall=ratio(correct, with_truth),
    )
