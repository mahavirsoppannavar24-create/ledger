"""Hand-built components, pattern sets and match contexts for the solver/explainer tests, plus
an exhaustive reference solver (brute force) used as the oracle in property tests.

Test-only code. Instances are described abstractly (item open amounts; per transaction a list
of (allocations, score, adjustment tag)) and turned into real domain records, so the stages
under test see exactly the types the pipeline gives them.
"""

from __future__ import annotations

import itertools
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from hypothesis import strategies as st

from ledger.canonical import content_id
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    BlockingKey,
    CandidateEdge,
    Component,
    EntityCluster,
    EntityResolution,
    MatchContext,
    NormalizedItem,
    NormalizedTxn,
    Pattern,
    PatternSet,
    PipelineOptions,
    TxnPatterns,
)
from ledger.domain import (
    Adjustment,
    AdjustmentKind,
    Allocation,
    BankTransaction,
    Counterparty,
    Direction,
    OpenItem,
    PatternKind,
    ScoreTerm,
)
from ledger.money import Money
from testkit.builders import BASE_DATE, counterparty, item, txn

# (item index, allocated minor units) per allocation; score; adjustment tag (0 = none)
PatternSpec = tuple[tuple[tuple[int, int], ...], int, int]


@dataclass(frozen=True)
class InstanceSpec:
    item_open: tuple[int, ...]  # open amounts in minor units
    txn_patterns: tuple[tuple[PatternSpec, ...], ...]
    overflow: frozenset[int] = frozenset()  # transaction indices whose enumeration overflowed


@dataclass
class Instance:
    spec: InstanceSpec
    txns: list[BankTransaction]
    items: list[OpenItem]
    party: Counterparty
    component: Component
    patterns: PatternSet
    pattern_lists: dict[str, list[Pattern]] = field(default_factory=dict)

    def ctx(self, ruleset: Ruleset, options: PipelineOptions | None = None) -> MatchContext:
        return make_ctx(ruleset, self.txns, self.items, [self.party], options)


def ruleset_with(ruleset: Ruleset, **sections: Mapping[str, Any]) -> Ruleset:
    """A copy of ``ruleset`` with some fields of some sections replaced (re-validated)."""
    data = ruleset.model_dump(mode="python")
    for section, updates in sections.items():
        data[section] = {**data[section], **updates}
    return Ruleset.model_validate(data)


def normalized_txn(t: BankTransaction, payer: str | None = None, **extra: Any) -> NormalizedTxn:
    return NormalizedTxn(
        txn=t,
        cleaned_text=t.description.upper(),
        payer_name=payer,
        payer_tokens=tuple(payer.split()) if payer else (),
        refs=extra.pop("refs", ()),
        memo_tokens=frozenset(),
        stripped=extra.pop("stripped", ()),
    )


def normalized_item(i: OpenItem, name: str, **extra: Any) -> NormalizedItem:
    return NormalizedItem(
        item=i,
        name=name,
        name_tokens=tuple(name.split()),
        doc_ref=(i.doc_number or "").replace("-", "") or None,
        refs=extra.pop("refs", ()),
        memo_tokens=frozenset(),
    )


def make_ctx(
    ruleset: Ruleset,
    txns: Sequence[BankTransaction],
    items: Sequence[OpenItem],
    parties: Sequence[Counterparty],
    options: PipelineOptions | None = None,
    *,
    norm_txns: Sequence[NormalizedTxn] | None = None,
    norm_items: Sequence[NormalizedItem] | None = None,
) -> MatchContext:
    names = {p.counterparty_id: p.display_name.upper() for p in parties}
    ntxns = list(norm_txns) if norm_txns is not None else [normalized_txn(t) for t in txns]
    nitems = (
        list(norm_items)
        if norm_items is not None
        else [normalized_item(i, names[i.counterparty_id]) for i in items]
    )
    clusters = {
        f"cl_{p.counterparty_id}": EntityCluster(
            cluster_id=f"cl_{p.counterparty_id}",
            counterparty_ids=(p.counterparty_id,),
            canonical_name=names[p.counterparty_id],
            names=(names[p.counterparty_id],),
        )
        for p in parties
    }
    population: dict[tuple[str, Direction], list[int]] = {}
    for n in nitems:
        key = (n.item.open_amount.currency, n.item.direction)
        population.setdefault(key, []).append(n.item.open_amount.minor)
    return MatchContext(
        ruleset=ruleset,
        options=options or PipelineOptions(),
        as_of=BASE_DATE + timedelta(days=30),
        txns={n.txn_id: n for n in ntxns},
        items={n.item_id: n for n in nitems},
        resolution=EntityResolution(
            clusters=clusters,
            cluster_of={p.counterparty_id: f"cl_{p.counterparty_id}" for p in parties},
            txn_matches={},
        ),
        population={k: tuple(sorted(v)) for k, v in sorted(population.items())},
    )


def make_pattern(
    t: BankTransaction,
    allocations: Sequence[tuple[OpenItem, int]],
    score: int,
    *,
    adjustment_minor: int = 0,
    terms: tuple[ScoreTerm, ...] | None = None,
) -> Pattern:
    allocs = tuple(
        sorted(
            (
                Allocation(
                    item_id=i.item_id,
                    item_version=i.version,
                    amount=Money(minor, i.open_amount.currency),
                    settles_item=minor == i.open_amount.minor,
                )
                for i, minor in allocations
            ),
            key=lambda a: a.item_id,
        )
    )
    adjustments = (
        (
            Adjustment(
                kind=AdjustmentKind.BANK_FEE,
                rule_id="test@1#000000000000/card-processor-fee",
                amount=Money(adjustment_minor, t.amount.currency),
                label="Payment processor fee netted from deposit",
            ),
        )
        if adjustment_minor
        else ()
    )
    settled = [a.settles_item for a in allocs]
    if len(allocs) == 1:
        kind = PatternKind.ONE_TO_ONE if settled[0] else PatternKind.PARTIAL
    else:
        kind = PatternKind.ONE_TO_MANY if all(settled) else PatternKind.ONE_TO_MANY_WITH_PARTIAL
    terms = terms or (ScoreTerm("amount", "exact", score, "test evidence"),)
    assert sum(term.weight_millibits for term in terms) == score
    return Pattern(
        pattern_id=content_id("pat", t.txn_id, allocs, adjustments),
        txn_id=t.txn_id,
        kind=kind,
        allocations=allocs,
        adjustments=adjustments,
        terms=terms,
        score_millibits=score,
    )


def make_component(
    txns: Sequence[BankTransaction],
    items: Sequence[OpenItem],
    pattern_lists: Mapping[str, Sequence[Pattern]],
    overflow: frozenset[str] = frozenset(),
) -> tuple[Component, PatternSet]:
    txn_ids = tuple(sorted(t.txn_id for t in txns))
    item_ids = tuple(sorted(i.item_id for i in items))
    edges: set[tuple[str, str]] = set()
    for txn_id in txn_ids:
        used = {a.item_id for p in pattern_lists.get(txn_id, ()) for a in p.allocations}
        edges.update((txn_id, i) for i in used or {item_ids[0]})
    component = Component(
        component_id=content_id("comp", txn_ids, item_ids),
        txn_ids=txn_ids,
        item_ids=item_ids,
        edges=tuple(
            CandidateEdge(t, i, frozenset({BlockingKey.REFERENCE}), True) for t, i in sorted(edges)
        ),
    )
    by_txn = {
        txn_id: TxnPatterns(
            txn_id=txn_id,
            patterns=tuple(
                sorted(
                    pattern_lists.get(txn_id, ()), key=lambda p: (-p.score_millibits, p.pattern_id)
                )
            ),
            overflow=txn_id in overflow,
            feasible_counts={},
            nodes_explored=len(pattern_lists.get(txn_id, ())),
        )
        for txn_id in txn_ids
    }
    return component, PatternSet(component.component_id, by_txn)


def build_instance(spec: InstanceSpec) -> Instance:
    party = counterparty("Acme Corp")
    items = [
        item(party, f"{minor // 100}.{minor % 100:02d}", doc_number=f"INV-{n + 1:03d}")
        for n, minor in enumerate(spec.item_open)
    ]
    txns = [
        txn("100.00", f"DEPOSIT {n + 1:03d}", booked=n % 7) for n in range(len(spec.txn_patterns))
    ]
    lists: dict[str, list[Pattern]] = {}
    for t, specs in zip(txns, spec.txn_patterns, strict=True):
        seen: set[str] = set()
        out: list[Pattern] = []
        for allocations, score, tag in specs:
            p = make_pattern(
                t, [(items[i], m) for i, m in allocations], score, adjustment_minor=tag
            )
            if p.pattern_id not in seen:
                seen.add(p.pattern_id)
                out.append(p)
        lists[t.txn_id] = out
    overflow = frozenset(txns[n].txn_id for n in spec.overflow)
    component, patterns = make_component(txns, items, lists, overflow)
    return Instance(spec, txns, items, party, component, patterns, lists)


# --------------------------------------------------------------------------------------------
# Strategies
# --------------------------------------------------------------------------------------------

# Few distinct scores make exact ties (and near ties) frequent.
SCORES = st.sampled_from([1000, 2000, 3000, 4000, 6000, 8000, 9000])


@st.composite
def general_instances(draw: st.DrawFn, max_txns: int = 6) -> InstanceSpec:
    """Tiny components with shared items, groups, partials and installments."""
    n_items = draw(st.integers(1, 5))
    item_open = tuple(draw(st.sampled_from([300, 600, 900, 1200])) for _ in range(n_items))
    n_txns = draw(st.integers(1, max_txns))
    txn_patterns = []
    for _ in range(n_txns):
        specs: list[PatternSpec] = []
        for _ in range(draw(st.integers(0, 4))):
            size = draw(st.integers(1, min(2, n_items)))
            chosen = draw(
                st.lists(st.integers(0, n_items - 1), min_size=size, max_size=size, unique=True)
            )
            allocations = []
            for idx in sorted(chosen):
                full = item_open[idx]
                # full settlement, or an installment of a third / half of the open amount
                allocations.append((idx, draw(st.sampled_from([full, full // 2, full // 3]))))
            specs.append((tuple(allocations), draw(SCORES), 0))
        txn_patterns.append(tuple(specs))
    return InstanceSpec(item_open, tuple(txn_patterns))


@st.composite
def one_to_one_instances(draw: st.DrawFn, max_txns: int = 6) -> InstanceSpec:
    """Pure 1:1 full settlements; sometimes two patterns of one txn on the same item."""
    n_items = draw(st.integers(1, 6))
    item_open = tuple(draw(st.sampled_from([500, 700])) for _ in range(n_items))
    txn_patterns = []
    for _ in range(draw(st.integers(1, max_txns))):
        specs: list[PatternSpec] = []
        for _ in range(draw(st.integers(0, 4))):
            idx = draw(st.integers(0, n_items - 1))
            tag = draw(st.sampled_from([0, 0, 0, 25]))  # 25 = same item, with a fee
            specs.append((((idx, item_open[idx]),), draw(SCORES), tag))
        txn_patterns.append(tuple(specs))
    return InstanceSpec(item_open, tuple(txn_patterns))


# --------------------------------------------------------------------------------------------
# Brute-force oracle
# --------------------------------------------------------------------------------------------

Assignment = tuple[Pattern | None, ...]  # one entry per txn (sorted txn ids)


@dataclass(frozen=True)
class Oracle:
    txn_ids: tuple[str, ...]
    options: tuple[tuple[Pattern | None, ...], ...]
    capacity: Mapping[str, int]
    feasible: tuple[tuple[Assignment, int], ...]

    @property
    def optimum(self) -> int:
        return max(v for _, v in self.feasible)

    def optimal(self) -> list[Assignment]:
        best = self.optimum
        return [a for a, v in self.feasible if v == best]

    def restricted_optimum(self, txn_id: str, forbidden: set[str]) -> int:
        t = self.txn_ids.index(txn_id)
        return max(
            v
            for a, v in self.feasible
            if a[t] is None or a[t].pattern_id not in forbidden  # type: ignore[union-attr]
        )

    def canonical_alternatives(self, txn_id: str, chosen: Pattern, limit: int) -> list[str | None]:
        """Restricted-optimum choice sequence with canonical tie-breaking (best rank first)."""
        t = self.txn_ids.index(txn_id)
        ranked = [p for p in self.options[t] if p is not None]
        forbidden = {chosen.pattern_id}
        out: list[str | None] = []
        while len(out) < limit:
            best = self.restricted_optimum(txn_id, forbidden)
            achievers = {
                None if a[t] is None else a[t].pattern_id  # type: ignore[union-attr]
                for a, v in self.feasible
                if v == best and (a[t] is None or a[t].pattern_id not in forbidden)  # type: ignore[union-attr]
            }
            pick = next((p.pattern_id for p in ranked if p.pattern_id in achievers), None)
            out.append(pick)
            if pick is None:
                break
            forbidden.add(pick)
        return out


def oracle(instance: Instance) -> Oracle:
    txn_ids = instance.component.txn_ids
    options = tuple((*instance.patterns.by_txn[t].patterns, None) for t in txn_ids)
    capacity = {i.item_id: i.open_amount.minor for i in instance.items}
    feasible: list[tuple[Assignment, int]] = []
    for combo in itertools.product(*options):
        load: dict[str, int] = {}
        for p in combo:
            if p is not None:
                for a in p.allocations:
                    load[a.item_id] = load.get(a.item_id, 0) + a.amount.minor
        if all(load[i] <= capacity[i] for i in load):
            feasible.append((combo, sum(p.score_millibits for p in combo if p is not None)))
    return Oracle(txn_ids, options, capacity, tuple(feasible))
