"""Fellegi-Sunter evidence for candidate edges.

For an edge (transaction t, item i) this stage computes the *item-specific* agreement levels
(reference, date, memo) and the *entity* level of (t, cluster of i), each as a ``ScoreTerm``
whose weight is the rule set's ``log2(m/u)`` in integer millibits. Amount agreement is not an
edge property (it depends on which items are settled together) and is scored per pattern in
``ledger.engine.patterns``.

Level definitions (``FEATURE_LEVELS``):

* reference -- the strongest of ``doc_number_exact`` (a bank-carried reference equals one of
  the item's references: doc number, PO / unit / lease identifiers, document references),
  ``remittance_exact`` (same, from validated document extraction or a human),
  ``remittance_llm`` (same, only from grounded language-model reading of remittance text),
  ``partial_suffix`` (only trailing digit runs of >= 4 digits agree); otherwise ``conflict``
  when the payment cites a reference that identifies a *different* open item of the same
  entity cluster (and nothing of this one), else ``absent``.
* date -- booked date against issue date and due date (``due_date``, else issue +
  ``default_net_days``): ``before_issue``, ``within_terms``, ``late_short``, ``late_long``,
  ``late_beyond``.
* memo -- residual memo tokens of the transaction shared with the item's memo tokens and
  canonical references: ``two_or_more``, ``one``, ``none``.
* entity -- ``EntityResolution.level_for``.

``llm_millibits`` is the positive weight of a reference term that rests only on
language-model evidence; patterns clip the sum of these at ``max_llm_evidence_millibits``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from types import MappingProxyType
from typing import Final

from ledger.config.ruleset import COMPUTED_U_LEVELS, FEATURE_LEVELS, Ruleset
from ledger.contracts.engine import (
    Component,
    EdgeEvidence,
    EdgeScorer,
    MatchContext,
    NormalizedItem,
    NormalizedTxn,
    PipelineOptions,
    RefToken,
)
from ledger.domain import EvidenceSource, OpenItem, ScoreTerm
from ledger.errors import DefectError

SUFFIX_MIN_DIGITS: Final = 4

# Reference level for an exact match, by where the transaction's reference came from.
REFERENCE_LEVEL_BY_SOURCE: Final[Mapping[EvidenceSource, str]] = MappingProxyType(
    {
        EvidenceSource.BANK_STRUCTURED: "doc_number_exact",
        EvidenceSource.BANK_TEXT: "doc_number_exact",
        EvidenceSource.FILE_IMPORT: "doc_number_exact",
        EvidenceSource.ACCOUNTING_RECORD: "doc_number_exact",
        EvidenceSource.DOCUMENT_EXTRACTED: "remittance_exact",
        EvidenceSource.HUMAN: "remittance_exact",
        EvidenceSource.LLM_INTERPRETED: "remittance_llm",
    }
)

# Strength order among positive reference levels (strongest first).
REFERENCE_STRENGTH: Final[tuple[str, ...]] = (
    "doc_number_exact",
    "remittance_exact",
    "remittance_llm",
    "partial_suffix",
)

# Rank of entity levels for ordering candidates (lower is stronger).
ENTITY_RANK: Final[Mapping[str, int]] = MappingProxyType(
    {"alias_exact": 0, "strong": 1, "good": 2, "weak": 3}
)
ENTITY_RANK_NONE: Final = 4


# ============================================================================================
# Rule-set tables
# ============================================================================================


@dataclass(frozen=True, slots=True)
class LevelWeight:
    weight_millibits: int
    m: Decimal
    u: Decimal


@dataclass(frozen=True, slots=True)
class EvidenceTables:
    """Fixed-u weights precomputed once per stage (each is a Decimal logarithm)."""

    levels: Mapping[tuple[str, str], LevelWeight]
    prior_millibits: int

    @classmethod
    def build(cls, ruleset: Ruleset) -> EvidenceTables:
        levels: dict[tuple[str, str], LevelWeight] = {}
        for feature, names in FEATURE_LEVELS.items():
            for name in names:
                if (feature, name) in COMPUTED_U_LEVELS:
                    continue
                lvl = ruleset.level(feature, name)
                levels[(feature, name)] = LevelWeight(ruleset.weight(feature, name), lvl.m, lvl.u)
        return cls(MappingProxyType(levels), ruleset.prior_millibits)

    def term(self, feature: str, level: str, detail: str, item_id: str | None = None) -> ScoreTerm:
        lw = self.levels[(feature, level)]
        return ScoreTerm(
            feature=feature,
            level=level,
            weight_millibits=lw.weight_millibits,
            detail=detail,
            item_id=item_id,
            m=lw.m,
            u=lw.u,
        )

    def best(self, feature: str, levels: Iterable[str]) -> int:
        return max(self.levels[(feature, name)].weight_millibits for name in levels)


# ============================================================================================
# References
# ============================================================================================


def trailing_digits(text: str) -> str:
    end = len(text)
    start = end
    # ASCII digits only: str.isdigit() also accepts superscripts and other scripts' digits.
    while start > 0 and "0" <= text[start - 1] <= "9":
        start -= 1
    return text[start:end]


def suffix_agrees(a: str, b: str) -> bool:
    """Trailing digit runs agree: the shorter (>= 4 digits) ends the longer."""
    da, db = trailing_digits(a), trailing_digits(b)
    short, long = (da, db) if len(da) <= len(db) else (db, da)
    return len(short) >= SUFFIX_MIN_DIGITS and long.endswith(short)


def item_reference_keys(item: NormalizedItem) -> frozenset[str]:
    keys = {r.canonical for r in item.refs if r.canonical}
    if item.doc_ref:
        keys.add(item.doc_ref)
    return frozenset(keys)


@dataclass(frozen=True, slots=True)
class ReferenceIndex:
    """Canonical item references -> item ids, for exact and digit-suffix lookups.

    ``by_digits`` maps an item reference's full trailing digit run to items; ``by_suffix`` maps
    every suffix (>= 4 digits) of such a run to items. A transaction digit run ``d`` agrees with
    item run ``e`` iff ``e`` ends with ``d`` (``by_suffix[d]``) or ``d`` ends with ``e``
    (``by_digits`` at each suffix of ``d``).
    """

    exact: Mapping[str, tuple[str, ...]]
    by_digits: Mapping[str, tuple[str, ...]]
    by_suffix: Mapping[str, tuple[str, ...]]

    @classmethod
    def build(cls, items: Iterable[NormalizedItem]) -> ReferenceIndex:
        exact: dict[str, set[str]] = {}
        by_digits: dict[str, set[str]] = {}
        by_suffix: dict[str, set[str]] = {}
        for item in items:
            for key in item_reference_keys(item):
                exact.setdefault(key, set()).add(item.item_id)
                digits = trailing_digits(key)
                if len(digits) < SUFFIX_MIN_DIGITS:
                    continue
                by_digits.setdefault(digits, set()).add(item.item_id)
                for cut in range(len(digits) - SUFFIX_MIN_DIGITS + 1):
                    by_suffix.setdefault(digits[cut:], set()).add(item.item_id)

        def freeze(table: dict[str, set[str]]) -> Mapping[str, tuple[str, ...]]:
            return MappingProxyType({k: tuple(sorted(v)) for k, v in sorted(table.items())})

        return cls(freeze(exact), freeze(by_digits), freeze(by_suffix))

    def exact_items(self, canonical: str) -> tuple[str, ...]:
        return self.exact.get(canonical, ())

    def suffix_items(self, canonical: str) -> set[str]:
        digits = trailing_digits(canonical)
        if len(digits) < SUFFIX_MIN_DIGITS:
            return set()
        found = set(self.by_suffix.get(digits, ()))
        for cut in range(len(digits) - SUFFIX_MIN_DIGITS + 1):
            found.update(self.by_digits.get(digits[cut:], ()))
        return found


@dataclass(frozen=True, slots=True)
class ReferenceFinding:
    level: str
    detail: str
    llm_only: bool


def _token_text(token: RefToken) -> str:
    return f"{token.canonical} ({token.kind.value}, {token.source.value})"


def reference_finding(
    txn: NormalizedTxn,
    item: NormalizedItem,
    cluster_id: str,
    index: ReferenceIndex,
    cluster_of_item: Mapping[str, str],
) -> ReferenceFinding:
    keys = item_reference_keys(item)
    exact: dict[str, list[RefToken]] = {}
    for token in txn.refs:
        if token.canonical in keys:
            exact.setdefault(REFERENCE_LEVEL_BY_SOURCE[token.source], []).append(token)
    for level in REFERENCE_STRENGTH[:3]:
        tokens = exact.get(level)
        if tokens:
            cited = ", ".join(_token_text(t) for t in tokens)
            return ReferenceFinding(
                level,
                f"payment reference {cited} equals an item reference",
                llm_only=level == "remittance_llm",
            )
    suffix = [t for t in txn.refs if any(suffix_agrees(t.canonical, key) for key in keys)]
    if suffix:
        cited = ", ".join(_token_text(t) for t in suffix)
        return ReferenceFinding(
            "partial_suffix",
            f"trailing digits of payment reference {cited} agree with an item reference",
            llm_only=all(t.source is EvidenceSource.LLM_INTERPRETED for t in suffix),
        )
    for token in txn.refs:
        others = [
            other
            for other in index.exact_items(token.canonical)
            if other != item.item_id and cluster_of_item.get(other) == cluster_id
        ]
        if others:
            return ReferenceFinding(
                "conflict",
                f"payment reference {_token_text(token)} identifies another open item of the "
                f"same entity ({', '.join(others[:3])})",
                llm_only=False,
            )
    if txn.refs:
        return ReferenceFinding(
            "absent", "payment references match no reference of this entity", False
        )
    return ReferenceFinding("absent", "payment carries no reference", False)


# ============================================================================================
# Dates and memo
# ============================================================================================


def due_date(item: OpenItem, default_net_days: int) -> date:
    return item.due_date or item.issue_date + timedelta(days=default_net_days)


def date_level(
    booked: date, item: OpenItem, default_net_days: int, late_short: int, late_long: int
) -> tuple[str, str]:
    due = due_date(item, default_net_days)
    if booked < item.issue_date:
        return "before_issue", f"booked {booked} before issue date {item.issue_date}"
    if booked <= due:
        return "within_terms", f"booked {booked} on or before due date {due}"
    late = (booked - due).days
    if late <= late_short:
        return "late_short", f"booked {late} days after due date {due}"
    if late <= late_long:
        return "late_long", f"booked {late} days after due date {due}"
    return "late_beyond", f"booked {late} days after due date {due}"


def memo_level(txn: NormalizedTxn, item: NormalizedItem) -> tuple[str, str]:
    shared = sorted(txn.memo_tokens & (item.memo_tokens | item_reference_keys(item)))
    if len(shared) >= 2:
        return "two_or_more", f"shared memo tokens {', '.join(shared)}"
    if shared:
        return "one", f"shared memo token {shared[0]}"
    return "none", "no shared memo tokens"


# ============================================================================================
# Edge evidence
# ============================================================================================


def entity_term(
    txn: NormalizedTxn, cluster_id: str, ctx: MatchContext, tables: EvidenceTables
) -> ScoreTerm:
    level, match = ctx.resolution.level_for(txn, cluster_id)
    if match is not None:
        detail = (
            f"payer {txn.payer_name!r} matched {match.matched_name!r} by {match.method.value} "
            f"at {match.similarity_permille} permille (alias source {match.alias_source.value})"
        )
    elif level == "unknown":
        detail = "no payer name could be extracted from the payment"
    else:
        detail = f"payer {txn.payer_name!r} does not match this entity"
    return tables.term("entity", level, detail)


def edge_evidence(
    txn: NormalizedTxn,
    item: NormalizedItem,
    ctx: MatchContext,
    *,
    tables: EvidenceTables,
    index: ReferenceIndex,
    cluster_of_item: Mapping[str, str],
) -> EdgeEvidence:
    cluster_id = cluster_of_item.get(item.item_id)
    if cluster_id is None:
        raise DefectError(f"entity resolution assigned no cluster to item {item.item_id}")
    rules = ctx.ruleset.candidates
    ref = reference_finding(txn, item, cluster_id, index, cluster_of_item)
    ref_term = tables.term("reference", ref.level, ref.detail, item.item_id)
    d_level, d_detail = date_level(
        txn.txn.booked_date,
        item.item,
        rules.default_net_days,
        rules.late_short_days,
        rules.late_long_days,
    )
    m_level, m_detail = memo_level(txn, item)
    return EdgeEvidence(
        txn_id=txn.txn_id,
        item_id=item.item_id,
        cluster_id=cluster_id,
        item_terms=(
            ref_term,
            tables.term("date", d_level, d_detail, item.item_id),
            tables.term("memo", m_level, m_detail, item.item_id),
        ),
        entity_term=entity_term(txn, cluster_id, ctx, tables),
        llm_millibits=max(0, ref_term.weight_millibits) if ref.llm_only else 0,
    )


def cluster_map(ctx: MatchContext) -> dict[str, str]:
    """item id -> cluster id for every matchable item that resolution clustered."""
    out: dict[str, str] = {}
    for item_id, item in ctx.items.items():
        cluster = ctx.resolution.cluster_of.get(item.item.counterparty_id)
        if cluster is not None:
            out[item_id] = cluster
    return out


class FellegiSunterEdgeScorer:
    """``EdgeScorer``: evidence for every edge of a component, keyed ``(txn_id, item_id)``."""

    def __init__(self, ruleset: Ruleset, options: PipelineOptions) -> None:
        self._tables = EvidenceTables.build(ruleset)
        # One run builds one MatchContext; the indexes over its items are reused across
        # components. Keyed by object identity of the items mapping, replaced atomically.
        self._cached: tuple[object, ReferenceIndex, dict[str, str]] | None = None

    def _indexes(self, ctx: MatchContext) -> tuple[ReferenceIndex, dict[str, str]]:
        cached = self._cached
        if cached is not None and cached[0] is ctx.items:
            return cached[1], cached[2]
        index = ReferenceIndex.build(ctx.items[k] for k in sorted(ctx.items))
        clusters = cluster_map(ctx)
        self._cached = (ctx.items, index, clusters)
        return index, clusters

    def score(
        self, component: Component, ctx: MatchContext
    ) -> Mapping[tuple[str, str], EdgeEvidence]:
        index, clusters = self._indexes(ctx)
        out: dict[tuple[str, str], EdgeEvidence] = {}
        for edge in sorted(component.edges, key=lambda e: (e.txn_id, e.item_id)):
            txn = ctx.txns.get(edge.txn_id)
            item = ctx.items.get(edge.item_id)
            if txn is None or item is None:
                raise DefectError(
                    f"component {component.component_id} has an edge to an unknown record "
                    f"({edge.txn_id}, {edge.item_id})"
                )
            out[(edge.txn_id, edge.item_id)] = edge_evidence(
                txn, item, ctx, tables=self._tables, index=index, cluster_of_item=clusters
            )
        return MappingProxyType(out)


def build_edge_scorer(ruleset: Ruleset, options: PipelineOptions) -> EdgeScorer:
    return FellegiSunterEdgeScorer(ruleset, options)


__all__ = [
    "ENTITY_RANK",
    "ENTITY_RANK_NONE",
    "REFERENCE_LEVEL_BY_SOURCE",
    "REFERENCE_STRENGTH",
    "SUFFIX_MIN_DIGITS",
    "EvidenceTables",
    "FellegiSunterEdgeScorer",
    "LevelWeight",
    "ReferenceFinding",
    "ReferenceIndex",
    "build_edge_scorer",
    "cluster_map",
    "date_level",
    "due_date",
    "edge_evidence",
    "entity_term",
    "item_reference_keys",
    "memo_level",
    "reference_finding",
    "suffix_agrees",
    "trailing_digits",
]
