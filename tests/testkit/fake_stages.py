"""Deliberately simple fake engine stages, for testing the pipeline orchestration only.

They match a transaction to an item when the absolute amount equals the item's open amount and
the directions agree, choosing greedily. They are test doubles: the real stages live in
``ledger.engine.*`` and are tested against the contracts on their own.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from ledger.canonical import content_id
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    BlockingKey,
    CandidateEdge,
    CandidateGraph,
    CandidateStats,
    ChosenPattern,
    Component,
    ComponentSolution,
    DuplicateFinding,
    EdgeEvidence,
    EntityCluster,
    EntityResolution,
    ExcludedTxn,
    MatchContext,
    MatchDecision,
    NormalizedItem,
    NormalizedTxn,
    Outcome,
    Pattern,
    PatternSet,
    PipelineOptions,
    SolveStatus,
    Stages,
    TxnPatterns,
    ValidationFailure,
    ValidationReport,
)
from ledger.domain import (
    Alias,
    Allocation,
    BankTransaction,
    Counterparty,
    Direction,
    EngineInput,
    ExceptionCase,
    ExceptionKind,
    Explanation,
    ItemDocumentEvidence,
    OpenItem,
    PatternKind,
    Proposal,
    RemittanceEvidence,
    ScoreTerm,
)


class FakeNormalizer:
    def normalize_transactions(
        self, txns: Sequence[BankTransaction], remittances: Sequence[RemittanceEvidence]
    ) -> tuple[NormalizedTxn, ...]:
        return tuple(
            NormalizedTxn(
                txn=t,
                cleaned_text=t.description.upper(),
                payer_name=None,
                payer_tokens=(),
                refs=(),
                memo_tokens=frozenset(),
            )
            for t in txns
        )

    def normalize_items(
        self,
        items: Sequence[OpenItem],
        counterparties: Mapping[str, Counterparty],
        documents: Sequence[ItemDocumentEvidence],
    ) -> tuple[NormalizedItem, ...]:
        return tuple(
            NormalizedItem(
                item=i,
                name=counterparties[i.counterparty_id].display_name.upper(),
                name_tokens=(),
                doc_ref=i.doc_number,
                refs=(),
                memo_tokens=frozenset(),
            )
            for i in items
        )

    def normalize_name(self, text: str) -> str:
        return text.upper()


class FakeEntityResolver:
    def resolve(
        self,
        txns: Sequence[NormalizedTxn],
        items: Sequence[NormalizedItem],
        counterparties: Sequence[Counterparty],
        aliases: Sequence[Alias],
    ) -> EntityResolution:
        clusters = {
            f"cl_{c.counterparty_id}": EntityCluster(
                cluster_id=f"cl_{c.counterparty_id}",
                counterparty_ids=(c.counterparty_id,),
                canonical_name=c.display_name.upper(),
                names=(c.display_name.upper(),),
            )
            for c in counterparties
        }
        return EntityResolution(
            clusters=clusters,
            cluster_of={c.counterparty_id: f"cl_{c.counterparty_id}" for c in counterparties},
            txn_matches={},
        )


class FakeDuplicateDetector:
    def __init__(self, findings: tuple[DuplicateFinding, ...] = ()) -> None:
        self.findings = findings

    def detect(
        self,
        txns: Sequence[NormalizedTxn],
        items: Sequence[NormalizedItem],
        resolution: EntityResolution,
    ) -> tuple[DuplicateFinding, ...]:
        return self.findings


class FakeCandidateGenerator:
    def generate(self, ctx: MatchContext) -> CandidateGraph:
        edges = [
            CandidateEdge(t.txn_id, i.item_id, frozenset({BlockingKey.AMOUNT}), False)
            for t in ctx.txns.values()
            for i in ctx.items.values()
            if i.item.open_amount.currency == t.txn.amount.currency
            and i.item.direction is Direction.of_amount(t.txn.amount)
            and i.item.open_amount.minor == abs(t.txn.amount.minor)
        ]
        # Connected components via union-find over txn and item ids.
        parent: dict[str, str] = {}

        def find(x: str) -> str:
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for e in edges:
            parent[find("t:" + e.txn_id)] = find("i:" + e.item_id)
        groups: dict[str, list[CandidateEdge]] = {}
        for e in edges:
            groups.setdefault(find("t:" + e.txn_id), []).append(e)
        components = []
        for group in groups.values():
            txn_ids = tuple(sorted({e.txn_id for e in group}))
            item_ids = tuple(sorted({e.item_id for e in group}))
            components.append(
                Component(
                    component_id=content_id("comp", txn_ids, item_ids),
                    txn_ids=txn_ids,
                    item_ids=item_ids,
                    edges=tuple(sorted(group, key=lambda e: (e.txn_id, e.item_id))),
                )
            )
        connected = {e.txn_id for e in edges}
        return CandidateGraph(
            components=tuple(sorted(components, key=lambda c: c.component_id)),
            isolated_txn_ids=tuple(sorted(set(ctx.txns) - connected)),
            stats=CandidateStats(
                pairs_possible=len(ctx.txns) * len(ctx.items),
                edges_kept=len(edges),
                edges_dropped_window=0,
                edges_dropped_topk=0,
                edges_dropped_sparsify=0,
                sparsify_rounds=0,
            ),
        )


_AMOUNT_TERM_MB = 4000
_ENTITY_UNKNOWN = ScoreTerm(feature="entity", level="unknown", weight_millibits=0, detail="fake")


class FakeEdgeScorer:
    def score(
        self, component: Component, ctx: MatchContext
    ) -> Mapping[tuple[str, str], EdgeEvidence]:
        return {
            (e.txn_id, e.item_id): EdgeEvidence(
                txn_id=e.txn_id,
                item_id=e.item_id,
                cluster_id=ctx.cluster_of_item(e.item_id),
                item_terms=(
                    ScoreTerm("amount", "exact", _AMOUNT_TERM_MB, "fake exact", e.item_id),
                ),
                entity_term=_ENTITY_UNKNOWN,
                llm_millibits=0,
            )
            for e in component.edges
        }


class FakePatternEnumerator:
    def enumerate(
        self,
        component: Component,
        evidence: Mapping[tuple[str, str], EdgeEvidence],
        ctx: MatchContext,
    ) -> PatternSet:
        by_txn: dict[str, list[Pattern]] = {t: [] for t in component.txn_ids}
        for (txn_id, item_id), ev in sorted(evidence.items()):
            item = ctx.items[item_id].item
            allocation = Allocation(item_id, item.version, item.open_amount, settles_item=True)
            terms = (*ev.item_terms, ev.entity_term)
            by_txn[txn_id].append(
                Pattern(
                    pattern_id=content_id("pat", txn_id, allocation),
                    txn_id=txn_id,
                    kind=PatternKind.ONE_TO_ONE,
                    allocations=(allocation,),
                    adjustments=(),
                    terms=terms,
                    score_millibits=sum(t.weight_millibits for t in terms),
                )
            )
        return PatternSet(
            component_id=component.component_id,
            by_txn={
                t: TxnPatterns(
                    txn_id=t,
                    patterns=tuple(sorted(ps, key=lambda p: (-p.score_millibits, p.pattern_id))),
                    overflow=False,
                    feasible_counts={1: len(ps)},
                    nodes_explored=len(ps),
                )
                for t, ps in by_txn.items()
            },
        )


class FakeSolver:
    """Greedy in txn-id order; margin reported as the pattern score (not a real margin)."""

    def solve(
        self, component: Component, patterns: PatternSet, ctx: MatchContext
    ) -> ComponentSolution:
        used: set[str] = set()
        chosen: list[ChosenPattern] = []
        for txn_id in component.txn_ids:
            for p in patterns.by_txn[txn_id].patterns:
                if not (p.item_ids & used):
                    used |= p.item_ids
                    chosen.append(ChosenPattern(txn_id, p, p.score_millibits, (None,)))
                    break
        return ComponentSolution(
            component_id=component.component_id,
            status=SolveStatus.OPTIMAL,
            objective_millibits=sum(c.pattern.score_millibits for c in chosen),
            chosen=tuple(chosen),
        )


class FakeClassifier:
    def classify(
        self,
        component: Component,
        patterns: PatternSet,
        solution: ComponentSolution,
        ctx: MatchContext,
    ) -> tuple[MatchDecision, ...]:
        chosen = {c.txn_id: c for c in solution.chosen}
        decisions = []
        for txn_id in component.txn_ids:
            c = chosen.get(txn_id)
            if c is None:
                decisions.append(MatchDecision(txn_id, Outcome.UNMATCHED, component.component_id))
            else:
                decisions.append(
                    MatchDecision(
                        txn_id,
                        Outcome.PROPOSE,
                        component.component_id,
                        pattern=c.pattern,
                        margin_millibits=c.margin_millibits,
                    )
                )
        return tuple(decisions)


_EXCLUSION_KIND = {
    "period_locked": ExceptionKind.PERIOD_LOCKED,
    "unsupported_currency": ExceptionKind.UNSUPPORTED_CURRENCY,
}


class FakeExplainer:
    def build(
        self,
        decisions: Sequence[MatchDecision],
        duplicates: Sequence[DuplicateFinding],
        excluded: Sequence[ExcludedTxn],
        ctx: MatchContext,
        input_digest: str,
    ) -> tuple[tuple[Proposal, ...], tuple[ExceptionCase, ...]]:
        proposals: list[Proposal] = []
        exceptions: list[ExceptionCase] = []
        for d in decisions:
            t = ctx.txns[d.txn_id].txn
            if d.outcome is Outcome.PROPOSE and d.pattern is not None:
                proposals.append(
                    Proposal(
                        proposal_id=content_id("prop", input_digest, d.pattern.pattern_id),
                        txn_id=t.txn_id,
                        txn_version=t.version,
                        txn_amount=t.amount,
                        kind=d.pattern.kind,
                        allocations=d.pattern.allocations,
                        adjustments=d.pattern.adjustments,
                        score_millibits=d.pattern.score_millibits,
                        margin_millibits=d.margin_millibits or 0,
                        explanation=Explanation(headline="fake match", terms=d.pattern.terms),
                    )
                )
            else:
                exceptions.append(
                    ExceptionCase(
                        exception_id=content_id("exc", input_digest, d.txn_id),
                        kind=ExceptionKind.UNMATCHED_TRANSACTION,
                        txn_ids=(d.txn_id,),
                        item_ids=(),
                        explanation=Explanation(headline="no match", terms=()),
                    )
                )
        for x in excluded:
            kind = _EXCLUSION_KIND.get(x.reason.value)
            if kind is not None:
                exceptions.append(
                    ExceptionCase(
                        exception_id=content_id("exc", input_digest, x.txn_id),
                        kind=kind,
                        txn_ids=(x.txn_id,),
                        item_ids=(),
                        explanation=Explanation(headline=x.detail, terms=()),
                    )
                )
        return tuple(proposals), tuple(exceptions)


@dataclass
class FakeValidator:
    """Checks only the allocation total. ``fail_all`` simulates a defect."""

    fail_all: bool = False

    def validate(
        self,
        proposals: Sequence[Proposal],
        engine_input: EngineInput,
        ruleset: Ruleset,
        *,
        quarantined_item_ids: Collection[str] | None = None,
    ) -> ValidationReport:
        failures = []
        for p in proposals:
            total = sum(a.amount.minor for a in p.allocations)
            if self.fail_all or total != abs(p.txn_amount.minor):
                failures.append(ValidationFailure(p.proposal_id, "balance", "fake check failed"))
        return ValidationReport(checked=len(proposals), failures=tuple(failures))


def fake_stages(**overrides: object) -> Stages:
    stages: dict[str, object] = {
        "normalizer": FakeNormalizer(),
        "entity_resolver": FakeEntityResolver(),
        "duplicate_detector": FakeDuplicateDetector(),
        "candidate_generator": FakeCandidateGenerator(),
        "edge_scorer": FakeEdgeScorer(),
        "pattern_enumerator": FakePatternEnumerator(),
        "solver": FakeSolver(),
        "classifier": FakeClassifier(),
        "explainer": FakeExplainer(),
        "validator": FakeValidator(),
    }
    stages.update(overrides)
    return Stages(**stages)  # type: ignore[arg-type]


def fake_factories(**overrides: object) -> dict[str, object]:
    """Factory overrides for ``ledger.engine.reconcile`` built from the fake stages."""
    built = fake_stages(**overrides)

    def factory(stage: object):  # type: ignore[no-untyped-def]
        return lambda ruleset, options: stage

    return {
        name: factory(getattr(built, name))
        for name in (
            "normalizer",
            "entity_resolver",
            "duplicate_detector",
            "candidate_generator",
            "edge_scorer",
            "pattern_enumerator",
            "solver",
            "classifier",
            "explainer",
            "validator",
        )
    }


__all__ = ["PipelineOptions", "fake_factories", "fake_stages"]
