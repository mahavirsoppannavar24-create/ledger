"""Engine stage contracts.

The engine is a pipeline of pure stages (no I/O, no clocks, no randomness outside seeded
solver parameters). ``ledger.engine.pipeline`` calls them in this order:

    normalize -> resolve entities -> detect duplicates -> generate candidates (components)
      -> per component: score edges -> enumerate patterns -> solve -> classify
      -> explain (build proposals / exceptions) -> validate independently

Every stage is constructed by a factory ``build_<stage>(ruleset, options)`` registered in
``ledger.engine.registry``. Stages must be deterministic: identical inputs (in any order) give
identical outputs, so every collection a stage returns is sorted by a documented key.

Scores are integers in millibits (``1000 * log2`` of a likelihood ratio); money is ``Money``.
"""

from __future__ import annotations

import bisect
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from types import MappingProxyType
from typing import Final, Literal, Protocol

from ledger.config.ruleset import Ruleset
from ledger.domain import (
    Adjustment,
    Alias,
    AliasSource,
    Allocation,
    BankTransaction,
    Counterparty,
    Direction,
    EngineInput,
    EvidenceSource,
    ExceptionCase,
    ItemDocumentEvidence,
    OpenItem,
    PatternKind,
    Proposal,
    Provenance,
    RemittanceEvidence,
    ScoreTerm,
)

# ============================================================================================
# Options
# ============================================================================================


class MatchMode(StrEnum):
    FULL = "full"  # 1:1, 1:N, partial and N:1 (installments) patterns
    ONE_TO_ONE = "one_to_one"  # size-1 full-settlement patterns only (benchmark method b)


@dataclass(frozen=True, slots=True)
class PipelineOptions:
    mode: MatchMode = MatchMode.FULL
    # False: every chosen pattern with a positive score is proposed, with no margin or
    # threshold test (benchmark method b). Validation still runs.
    abstention: bool = True


# ============================================================================================
# Normalisation
# ============================================================================================


class RefKind(StrEnum):
    INVOICE = "invoice"
    CHECK = "check"
    PO = "po"
    UNIT = "unit"
    GENERIC = "generic"
    DOC_NUMBER = "doc_number"  # an item's own document number


@dataclass(frozen=True, slots=True)
class RefToken:
    """A reference-like token. ``canonical`` is the comparison key (upper-case alphanumerics,
    separators removed, leading zeros stripped from digit runs when the rule set says so)."""

    canonical: str
    raw: str
    kind: RefKind
    source: EvidenceSource
    provenance: Provenance | None = None


@dataclass(frozen=True, slots=True)
class StrippedSpan:
    """Text removed from a bank description during normalisation, and the rule that removed it.
    Reported in explanations so reviewers can see what the engine ignored."""

    rule: str
    text: str


@dataclass(frozen=True, slots=True)
class NormalizedTxn:
    txn: BankTransaction
    cleaned_text: str  # upper-case, noise-stripped description
    payer_name: str | None  # best normalised counterparty string, None if none extractable
    payer_tokens: tuple[str, ...]
    refs: tuple[RefToken, ...]  # sorted by (canonical, kind, source)
    memo_tokens: frozenset[str]  # residual non-name, non-reference tokens
    stripped: tuple[StrippedSpan, ...] = ()

    @property
    def txn_id(self) -> str:
        return self.txn.txn_id


@dataclass(frozen=True, slots=True)
class NormalizedItem:
    item: OpenItem
    name: str  # normalised counterparty display name
    name_tokens: tuple[str, ...]
    doc_ref: str | None  # canonical document number
    refs: tuple[RefToken, ...]  # doc number, PO / unit references, document-extracted refs
    memo_tokens: frozenset[str]
    extra_names: tuple[str, ...] = ()  # normalised names from validated documents

    @property
    def item_id(self) -> str:
        return self.item.item_id


class Normalizer(Protocol):
    def normalize_transactions(
        self, txns: Sequence[BankTransaction], remittances: Sequence[RemittanceEvidence]
    ) -> tuple[NormalizedTxn, ...]: ...

    def normalize_items(
        self,
        items: Sequence[OpenItem],
        counterparties: Mapping[str, Counterparty],
        documents: Sequence[ItemDocumentEvidence],
    ) -> tuple[NormalizedItem, ...]: ...

    def normalize_name(self, text: str) -> str:
        """Normalise a party name (aliases, document names) exactly as payer names are."""
        ...


# ============================================================================================
# Entity resolution
# ============================================================================================


class MatchMethod(StrEnum):
    ALIAS_EXACT = "alias_exact"
    TOKEN_SET = "token_set"  # noqa: S105 - enum value, not a credential
    TRUNCATED_PREFIX = "truncated_prefix"
    CHARACTER = "character"


@dataclass(frozen=True, slots=True)
class EntityCluster:
    cluster_id: str  # content id of the sorted member counterparty ids
    counterparty_ids: tuple[str, ...]  # sorted
    canonical_name: str
    names: tuple[str, ...]  # all normalised names/aliases, sorted


@dataclass(frozen=True, slots=True)
class EntityMatch:
    cluster_id: str
    similarity_permille: int  # integer similarity 0..1000 (integer edit-distance arithmetic)
    level: Literal["alias_exact", "strong", "good", "weak"]
    method: MatchMethod
    matched_name: str
    alias_source: AliasSource


@dataclass(frozen=True, slots=True)
class EntityResolution:
    clusters: Mapping[str, EntityCluster]
    cluster_of: Mapping[str, str]  # counterparty_id -> cluster_id
    txn_matches: Mapping[str, tuple[EntityMatch, ...]]  # txn_id -> ranked best-first
    stats: Mapping[str, int] = field(default_factory=dict)

    def level_for(self, txn: NormalizedTxn, cluster_id: str) -> tuple[str, EntityMatch | None]:
        """Entity evidence level for (transaction, cluster); see FEATURE_LEVELS['entity']."""
        if not txn.payer_tokens:
            return "unknown", None
        for match in self.txn_matches.get(txn.txn_id, ()):
            if match.cluster_id == cluster_id:
                return match.level, match
        return "mismatch", None


class EntityResolver(Protocol):
    def resolve(
        self,
        txns: Sequence[NormalizedTxn],
        items: Sequence[NormalizedItem],
        counterparties: Sequence[Counterparty],
        aliases: Sequence[Alias],
    ) -> EntityResolution: ...


# ============================================================================================
# Duplicates
# ============================================================================================


@dataclass(frozen=True, slots=True)
class DuplicateFinding:
    kind: Literal["item", "transaction"]
    keep_id: str  # the record that stays matchable (earliest; ties by id)
    duplicate_ids: tuple[str, ...]  # sorted
    reasons: tuple[str, ...]  # human-readable, deterministic order
    quarantine: bool  # items: excluded from matching until a human resolves the finding


class DuplicateDetector(Protocol):
    def detect(
        self,
        txns: Sequence[NormalizedTxn],
        items: Sequence[NormalizedItem],
        resolution: EntityResolution,
    ) -> tuple[DuplicateFinding, ...]: ...


# ============================================================================================
# Shared matching context
# ============================================================================================


@dataclass(frozen=True, slots=True)
class MatchContext:
    """Read-only view shared by the per-component stages. Built by the pipeline."""

    ruleset: Ruleset
    options: PipelineOptions
    as_of: date
    txns: Mapping[str, NormalizedTxn]  # matchable transactions only
    items: Mapping[str, NormalizedItem]  # matchable items only (quarantined excluded)
    resolution: EntityResolution
    # Sorted open amounts (minor units) of matchable items per (currency, direction): the
    # population used for amount term-frequency estimates.
    population: Mapping[tuple[str, Direction], tuple[int, ...]]
    # Kept item id -> quarantined suspected duplicates of it that the data cannot tell apart
    # from it (same issue date, open amount, document number, due date, terms and references).
    # Which of the two a payment settles is then not knowable from the records; the classifier
    # abstains instead of proposing the kept one (ledger.engine.duplicates, "Indistinguishable
    # twins"; the pairs are computed by ledger.engine.pipeline).
    twins: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: MappingProxyType({}))

    def cluster_of_item(self, item_id: str) -> str:
        return self.resolution.cluster_of[self.items[item_id].item.counterparty_id]

    def population_size(self, currency: str, direction: Direction) -> int:
        return len(self.population.get((currency, direction), ()))

    def population_count(self, currency: str, direction: Direction, lo: int, hi: int) -> int:
        """Number of matchable items whose open amount (minor units) lies in ``[lo, hi]``."""
        amounts = self.population.get((currency, direction), ())
        return bisect.bisect_right(amounts, hi) - bisect.bisect_left(amounts, lo)


# ============================================================================================
# Candidate graph
# ============================================================================================


class BlockingKey(StrEnum):
    REFERENCE = "reference"
    ENTITY = "entity"
    AMOUNT = "amount"


@dataclass(frozen=True, slots=True)
class CandidateEdge:
    txn_id: str
    item_id: str
    keys: frozenset[BlockingKey]
    # Partial allocation allowed on this edge (reference key, or entity at a level the rule set
    # accepts for partials). Amount-only edges are never strong.
    strong: bool


@dataclass(frozen=True, slots=True)
class Component:
    component_id: str  # content id of sorted txn ids and item ids
    txn_ids: tuple[str, ...]  # sorted
    item_ids: tuple[str, ...]  # sorted
    edges: tuple[CandidateEdge, ...]  # sorted by (txn_id, item_id)
    oversized: bool = False  # still above the size caps after sparsification


@dataclass(frozen=True, slots=True)
class CandidateStats:
    pairs_possible: int
    edges_kept: int
    edges_dropped_window: int
    edges_dropped_topk: int
    edges_dropped_sparsify: int
    sparsify_rounds: int
    # Of edges_dropped_topk, those whose item could have settled the payment alone (open amount
    # inside the transaction's adjustment envelope): the top-k cut that can cost recall.
    edges_dropped_topk_in_envelope: int = 0


@dataclass(frozen=True, slots=True)
class CandidateGraph:
    components: tuple[Component, ...]  # sorted by component_id
    # Matchable transactions with no candidate edge, sorted. Includes pruned_txn_ids.
    isolated_txn_ids: tuple[str, ...]
    stats: CandidateStats
    # Subset of isolated_txn_ids that had candidate edges and lost all of them to the
    # sparsification of an oversized component: not "nothing matched", but "not considered".
    pruned_txn_ids: tuple[str, ...] = ()


class CandidateGenerator(Protocol):
    def generate(self, ctx: MatchContext) -> CandidateGraph: ...


# ============================================================================================
# Evidence scoring
# ============================================================================================


@dataclass(frozen=True, slots=True)
class EdgeEvidence:
    """Fellegi-Sunter evidence for one candidate edge.

    ``item_terms`` are item-specific (reference, date, memo) and add per item in a pattern.
    ``entity_term`` describes (transaction, entity cluster) and is counted once per distinct
    cluster in a pattern, never once per item: a payer name is one piece of evidence.
    """

    txn_id: str
    item_id: str
    cluster_id: str
    item_terms: tuple[ScoreTerm, ...]
    entity_term: ScoreTerm
    llm_millibits: int  # portion of item_terms resting on language-model evidence

    @property
    def item_millibits(self) -> int:
        return sum(term.weight_millibits for term in self.item_terms)


class EdgeScorer(Protocol):
    def score(
        self, component: Component, ctx: MatchContext
    ) -> Mapping[tuple[str, str], EdgeEvidence]: ...


# ============================================================================================
# Patterns
# ============================================================================================

# Structural score-term vocabulary. Pattern scoring emits these terms and the independent
# validator re-derives them; both import the names from here so that neither can rename a
# feature without the other following (the validator must not import the scoring stage).
FEATURE_PRIOR: Final = "prior"  # level LEVEL_PRIOR; weight = rule-set prior
FEATURE_AMOUNT: Final = "amount"  # levels per FEATURE_LEVELS['amount']
FEATURE_GROUP_SIZE: Final = "group_size"  # level group_size_level(k); present for every size
FEATURE_ADJUSTMENT: Final = "adjustment"  # level = AdjustmentKind value; one per adjustment
FEATURE_LLM_CAP: Final = "llm_cap"  # level LEVEL_CLIPPED; negative weight clipping LLM evidence
LEVEL_PRIOR: Final = "prior"
LEVEL_CLIPPED: Final = "clipped"
STRUCTURAL_FEATURES: Final = frozenset(
    {FEATURE_PRIOR, FEATURE_GROUP_SIZE, FEATURE_ADJUSTMENT, FEATURE_LLM_CAP}
)


def group_size_level(size: int) -> str:
    """Level of the ``group_size`` term for a pattern allocating to ``size`` items."""
    return f"size_{size}"


@dataclass(frozen=True, slots=True)
class Pattern:
    """One way to explain a bank transaction: allocations, labelled adjustments and a score.

    Invariant: ``score_millibits == sum(t.weight_millibits for t in terms)``.
    """

    pattern_id: str  # content id of (txn_id, allocations, adjustments)
    txn_id: str
    kind: PatternKind
    allocations: tuple[Allocation, ...]  # sorted by item_id
    adjustments: tuple[Adjustment, ...]  # sorted by (kind, item_id, rule_id)
    terms: tuple[ScoreTerm, ...]
    score_millibits: int

    @property
    def item_ids(self) -> frozenset[str]:
        return frozenset(a.item_id for a in self.allocations)


@dataclass(frozen=True, slots=True)
class TxnPatterns:
    txn_id: str
    patterns: tuple[Pattern, ...]  # positive-score patterns, sorted by (-score, pattern_id)
    # A pattern that could score > 0 may be missing: a search for positive-capable patterns ran
    # out of max_search_nodes, or more than max_patterns positive patterns were found and cut.
    overflow: bool
    feasible_counts: Mapping[int, int]  # group size k -> feasible full-settlement subsets found
    nodes_explored: int
    # Best patterns with score <= 0, sorted (-score, pattern_id), at most
    # max(2, classification.max_alternatives); never offered to the solver. They let the
    # classifier show a reviewer which readings were scored, and judge whether the best two are
    # too close to call, when no reading beats leaving the payment unmatched.
    near_misses: tuple[Pattern, ...] = ()
    # When overflow: the items a missing pattern that could score > 0 might use, as determined
    # by the enumerator (which knows which search was cut and which items can belong to a
    # positive pattern). None: not determined; the classifier then falls back to the
    # score-blind superset of ``ledger.engine.margins.overflow_claims``.
    claimable_item_ids: frozenset[str] | None = None


@dataclass(frozen=True, slots=True)
class PatternSet:
    component_id: str
    by_txn: Mapping[str, TxnPatterns]


class PatternEnumerator(Protocol):
    def enumerate(
        self,
        component: Component,
        evidence: Mapping[tuple[str, str], EdgeEvidence],
        ctx: MatchContext,
    ) -> PatternSet: ...


# ============================================================================================
# Solving and classification
# ============================================================================================


class SolveStatus(StrEnum):
    OPTIMAL = "optimal"  # CP-SAT proved optimality
    OPTIMAL_FAST_PATH = "optimal_fast_path"  # pure 1:1 component solved by min-cost flow
    BUDGET_EXHAUSTED = "budget_exhausted"  # optimality not proven within deterministic budget
    EMPTY = "empty"  # no transaction in the component has a pattern


@dataclass(frozen=True, slots=True)
class ChosenPattern:
    txn_id: str
    pattern: Pattern
    # Lower bound on OPT - OPT(t may not use this pattern's item set). Positive margin means
    # every optimal solution makes this choice (``ledger.engine.margins``).
    margin_millibits: int
    # t's choice in the best solutions found with this choice forbidden (and then each previous
    # alternative forbidden too), best first. None = leave t unmatched.
    alternatives: tuple[Pattern | None, ...]
    # False when the restricted re-solve behind the margin was not proven optimal within its
    # deterministic budget: the margin is then a lower bound (never an overstatement).
    margin_exact: bool = True


@dataclass(frozen=True, slots=True)
class ComponentSolution:
    component_id: str
    status: SolveStatus
    objective_millibits: int
    chosen: tuple[ChosenPattern, ...]  # sorted by txn_id
    stats: Mapping[str, int] = field(default_factory=dict)


class ComponentSolver(Protocol):
    def solve(
        self, component: Component, patterns: PatternSet, ctx: MatchContext
    ) -> ComponentSolution: ...


class Outcome(StrEnum):
    PROPOSE = "propose"
    AMBIGUOUS = "ambiguous"
    LOW_CONFIDENCE = "low_confidence"
    UNMATCHED = "unmatched"
    COMBINATORIAL = "combinatorial"
    CONTESTED = "contested"
    BUDGET_EXHAUSTED = "budget_exhausted"
    PRUNED = "pruned"  # every candidate edge was removed by sparsification; not considered


@dataclass(frozen=True, slots=True)
class MatchDecision:
    txn_id: str
    outcome: Outcome
    component_id: str | None  # None for isolated transactions
    pattern: Pattern | None = None  # chosen pattern (PROPOSE, AMBIGUOUS, LOW_CONFIDENCE, ...)
    margin_millibits: int | None = None
    alternatives: tuple[Pattern | None, ...] = ()
    suggestions: tuple[Pattern, ...] = ()  # for UNMATCHED: best patterns not chosen
    reasons: tuple[str, ...] = ()
    margin_exact: bool = True  # see ChosenPattern.margin_exact


class Classifier(Protocol):
    def classify(
        self,
        component: Component,
        patterns: PatternSet,
        solution: ComponentSolution,
        ctx: MatchContext,
    ) -> tuple[MatchDecision, ...]:
        """Exactly one decision per transaction of the component, sorted by txn_id."""
        ...


# ============================================================================================
# Explanation and validation
# ============================================================================================


class ExclusionReason(StrEnum):
    PENDING = "pending"
    REMOVED = "removed"
    PERIOD_LOCKED = "period_locked"
    UNSUPPORTED_CURRENCY = "unsupported_currency"
    ZERO_AMOUNT = "zero_amount"


@dataclass(frozen=True, slots=True)
class ExcludedTxn:
    txn_id: str
    reason: ExclusionReason
    detail: str


class Explainer(Protocol):
    def build(
        self,
        decisions: Sequence[MatchDecision],
        duplicates: Sequence[DuplicateFinding],
        excluded: Sequence[ExcludedTxn],
        ctx: MatchContext,
        input_digest: str,
    ) -> tuple[tuple[Proposal, ...], tuple[ExceptionCase, ...]]:
        """Proposals (outcome PROPOSE) and exceptions (everything a human must look at).

        Identifiers are content ids derived from ``input_digest`` and the decision, so re-runs
        of the same input produce the same ids. Output sorted by id.
        """
        ...


@dataclass(frozen=True, slots=True)
class ValidationFailure:
    proposal_id: str
    check: str
    detail: str


@dataclass(frozen=True, slots=True)
class ValidationReport:
    checked: int
    failures: tuple[ValidationFailure, ...]

    @property
    def ok(self) -> bool:
        return not self.failures


class ProposalValidator(Protocol):
    """Independent re-check of proposals against the raw input. Shares no code with solving.

    ``quarantined_item_ids`` are the items the duplicate stage removed from matching. When given,
    the validator enforces that none is allocated and recomputes single-item amount evidence
    over exactly the population the engine used; when ``None`` it accepts any population between
    "all matchable items" and "all minus every possible duplicate".

    Proposals flagged ``manual`` (built by a person, see ``ledger.app.review``) carry no
    evidence score; callers validating them waive the score and threshold checks and keep every
    structural check (balance, currency, versions, allocation limits, rules and caps).
    """

    def validate(
        self,
        proposals: Sequence[Proposal],
        engine_input: EngineInput,
        ruleset: Ruleset,
        *,
        quarantined_item_ids: Collection[str] | None = None,
    ) -> ValidationReport: ...


# ============================================================================================
# Stage bundle
# ============================================================================================


@dataclass(frozen=True, slots=True)
class Stages:
    normalizer: Normalizer
    entity_resolver: EntityResolver
    duplicate_detector: DuplicateDetector
    candidate_generator: CandidateGenerator
    edge_scorer: EdgeScorer
    pattern_enumerator: PatternEnumerator
    solver: ComponentSolver
    classifier: Classifier
    explainer: Explainer
    validator: ProposalValidator


STAGE_NAMES: tuple[str, ...] = (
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
