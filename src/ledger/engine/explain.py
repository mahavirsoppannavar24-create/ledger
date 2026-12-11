"""Proposals and exceptions with structured, deterministic explanations.

Every PROPOSE decision becomes a ``Proposal``; everything a human must look at becomes an
``ExceptionCase``:

    AMBIGUOUS        -> ambiguous_match            (one per transaction)
    LOW_CONFIDENCE   -> low_confidence_match       (one per transaction)
    UNMATCHED        -> unmatched_transaction      (one per transaction)
    COMBINATORIAL    -> combinatorial_ambiguity    (one per transaction)
    CONTESTED        -> contested_match            (one per transaction)
    PRUNED           -> candidates_pruned          (one per transaction)
    BUDGET_EXHAUSTED -> solver_budget_exhausted    (one per component, all its transactions)
    duplicate item / transaction findings -> duplicate_item_suspected / _transaction_suspected
    exclusions: period_locked, unsupported_currency (pending, removed and zero-amount
    transactions are not reviewable and produce none)

Identifiers are content ids, so a re-run of the same input under the same rule set and
algorithm reproduces them:

    proposal_id  = content_id("prop", input_digest, ruleset_id, ALGORITHM_VERSION, pattern_id)
    exception_id = content_id("exc", input_digest, kind, sorted txn ids, sorted item ids)

Text is built from fixed templates with exact money formatting (``Money.format`` plus ASCII
digit grouping); nothing depends on locale, clocks or iteration order.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Final

from ledger.canonical import canonical_json, content_id
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    FEATURE_LLM_CAP,
    DuplicateFinding,
    ExcludedTxn,
    ExclusionReason,
    Explainer,
    MatchContext,
    MatchDecision,
    NormalizedItem,
    NormalizedTxn,
    Outcome,
    Pattern,
    PipelineOptions,
    RefToken,
)
from ledger.domain import (
    AdjustmentKind,
    Alternative,
    Direction,
    EvidenceCitation,
    EvidenceSource,
    ExceptionCase,
    ExceptionKind,
    Explanation,
    Proposal,
    ScoreTerm,
)
from ledger.engine.margins import MARGIN_LOWER_BOUND_REASON, TWIN_REASON_MARKER
from ledger.engine.pipeline import ALGORITHM_VERSION
from ledger.errors import DefectError
from ledger.money import CurrencyRegistry, Money

_OUTCOME_KIND: Final = {
    Outcome.AMBIGUOUS: ExceptionKind.AMBIGUOUS_MATCH,
    Outcome.LOW_CONFIDENCE: ExceptionKind.LOW_CONFIDENCE_MATCH,
    Outcome.UNMATCHED: ExceptionKind.UNMATCHED_TRANSACTION,
    Outcome.COMBINATORIAL: ExceptionKind.COMBINATORIAL_AMBIGUITY,
    Outcome.CONTESTED: ExceptionKind.CONTESTED_MATCH,
    Outcome.PRUNED: ExceptionKind.CANDIDATES_PRUNED,
}
_EXCLUSION_KIND: Final = {
    ExclusionReason.PERIOD_LOCKED: ExceptionKind.PERIOD_LOCKED,
    ExclusionReason.UNSUPPORTED_CURRENCY: ExceptionKind.UNSUPPORTED_CURRENCY,
}
_ADJUSTMENT_WORDS: Final = {
    AdjustmentKind.BANK_FEE: "bank fee",
    AdjustmentKind.EARLY_PAYMENT_DISCOUNT: "early-payment discount",
    AdjustmentKind.SHORT_PAY_WRITEOFF: "short-pay write-off",
    AdjustmentKind.OVERPAYMENT: "overpayment",
}
_SOURCE_WORDS: Final = {
    EvidenceSource.BANK_STRUCTURED: "structured bank",
    EvidenceSource.BANK_TEXT: "bank description",
    EvidenceSource.FILE_IMPORT: "imported",
    EvidenceSource.ACCOUNTING_RECORD: "accounting record",
    EvidenceSource.DOCUMENT_EXTRACTED: "document",
    EvidenceSource.LLM_INTERPRETED: "language-model remittance",
    EvidenceSource.HUMAN: "reviewer",
}
FLAG_MARGIN_LOWER_BOUND: Final = "margin_lower_bound"
FLAG_LLM_EVIDENCE: Final = "llm_evidence"
_LLM_LEVEL: Final = "remittance_llm"


# ============================================================================================
# Text helpers
# ============================================================================================


def format_amount(amount: Money, registry: CurrencyRegistry) -> str:
    """``Money.format`` with ASCII thousands grouping: ``1,250.00 USD``. Locale-independent."""
    number, code = amount.format(registry=registry).rsplit(" ", 1)
    sign = "-" if number.startswith("-") else ""
    whole, dot, fraction = number.lstrip("-").partition(".")
    return f"{sign}{int(whole):,}{dot}{fraction} {code}"


class _Writer:
    """Template text for one run (bound to the run's context and currency registry)."""

    def __init__(self, ctx: MatchContext) -> None:
        self.ctx = ctx
        self.registry = ctx.ruleset.currency_registry

    def amount(self, value: Money) -> str:
        return format_amount(value, self.registry)

    def item(self, item_id: str) -> NormalizedItem | None:
        return self.ctx.items.get(item_id)

    def doc(self, item_id: str) -> str:
        normalized = self.item(item_id)
        if normalized is not None and normalized.item.doc_number:
            return normalized.item.doc_number
        return item_id

    def party(self, norm: NormalizedTxn, pattern: Pattern | None) -> str:
        if norm.payer_name:
            return norm.payer_name
        if pattern is not None:
            first = self.item(pattern.allocations[0].item_id)
            if first is not None and first.name:
                return first.name
        return "an unidentified counterparty"

    def lead(self, norm: NormalizedTxn, pattern: Pattern | None) -> str:
        amount = self.amount(abs(norm.txn.amount))
        party = self.party(norm, pattern)
        if Direction.of_amount(norm.txn.amount) is Direction.RECEIVABLE:
            return f"Receipt of {amount} from {party}"
        return f"Payment of {amount} to {party}"

    def action(self, pattern: Pattern) -> str:
        """What a pattern does, e.g. ``settles INV-1, INV-2 with bank fee 2.50 USD``."""
        full = [a for a in pattern.allocations if a.settles_item]
        partial = [a for a in pattern.allocations if not a.settles_item]
        parts: list[str] = []
        if full:
            parts.append("settles " + ", ".join(self.doc(a.item_id) for a in full))
        for allocation in partial:
            normalized = self.item(allocation.item_id)
            open_text = (
                f" of {self.amount(normalized.item.open_amount)} open"
                if normalized is not None
                else ""
            )
            parts.append(
                f"part-pays {self.doc(allocation.item_id)} "
                f"({self.amount(allocation.amount)}{open_text})"
            )
        text = " and ".join(parts)
        if pattern.adjustments:
            text += " with " + ", ".join(
                f"{_ADJUSTMENT_WORDS[adj.kind]} {self.amount(adj.amount)}"
                for adj in pattern.adjustments
            )
        return text

    def alternative(self, pattern: Pattern | None) -> Alternative:
        if pattern is None:
            return Alternative(
                label="leave unmatched", allocations=(), adjustments=(), score_millibits=0
            )
        label = self.action(pattern)
        return Alternative(
            label=label[:1].upper() + label[1:],
            allocations=pattern.allocations,
            adjustments=pattern.adjustments,
            score_millibits=pattern.score_millibits,
        )


def _llm_notes(terms: Sequence[ScoreTerm], cap: int) -> tuple[list[str], bool]:
    notes: list[str] = []
    llm_weight = sum(t.weight_millibits for t in terms if t.level == _LLM_LEVEL)
    clipped = [t for t in terms if t.feature == FEATURE_LLM_CAP and t.weight_millibits]
    if llm_weight:
        notes.append(
            f"{llm_weight} mb of evidence rests on a language-model reading of remittance text "
            f"(capped at {cap} mb per pattern; it never sets allocation amounts)"
        )
    notes.extend(
        f"language-model evidence clipped by {abs(term.weight_millibits)} mb to the cap of {cap} mb"
        for term in clipped
    )
    return notes, bool(llm_weight or clipped)


def _stripped_notes(norm: NormalizedTxn) -> list[str]:
    return [
        f"ignored {span.text!r} in the bank description (rule {span.rule})"
        for span in norm.stripped
    ]


def _item_keys(normalized: NormalizedItem) -> frozenset[str]:
    keys = {ref.canonical for ref in normalized.refs}
    if normalized.doc_ref:
        keys.add(normalized.doc_ref)
    return frozenset(keys)


def _citations(
    writer: _Writer, norm: NormalizedTxn, pattern: Pattern
) -> tuple[EvidenceCitation, ...]:
    """Reference tokens the pattern's evidence rests on, with their provenance."""
    found: dict[bytes, EvidenceCitation] = {}

    def add(citation: EvidenceCitation) -> None:
        found.setdefault(canonical_json(citation), citation)

    for allocation in pattern.allocations:
        normalized = writer.item(allocation.item_id)
        if normalized is None:
            continue
        keys = _item_keys(normalized)
        doc = writer.doc(allocation.item_id)
        matched: set[str] = set()
        for ref in norm.refs:
            if ref.canonical in keys:
                matched.add(ref.canonical)
                add(_ref_citation(ref, f"matches {doc}"))
        for ref in normalized.refs:
            if ref.canonical in matched and ref.provenance is not None:
                add(_ref_citation(ref, f"on {doc}"))
    return tuple(found[key] for key in sorted(found))


def _ref_citation(ref: RefToken, relation: str) -> EvidenceCitation:
    source = _SOURCE_WORDS.get(ref.source, ref.source.value)
    return EvidenceCitation(
        description=f"{source} reference {ref.raw!r} ({ref.kind.value}) {relation}",
        provenance=ref.provenance,
    )


def _pattern_items(patterns: Iterable[Pattern | None]) -> set[str]:
    return {a.item_id for p in patterns if p is not None for a in p.allocations}


# ============================================================================================
# Stage
# ============================================================================================


class EvidenceExplainer:
    def __init__(self, ruleset: Ruleset, options: PipelineOptions) -> None:
        self._ruleset_id = ruleset.ruleset_id
        self._llm_cap = ruleset.scoring.max_llm_evidence_millibits

    def build(
        self,
        decisions: Sequence[MatchDecision],
        duplicates: Sequence[DuplicateFinding],
        excluded: Sequence[ExcludedTxn],
        ctx: MatchContext,
        input_digest: str,
    ) -> tuple[tuple[Proposal, ...], tuple[ExceptionCase, ...]]:
        writer = _Writer(ctx)
        proposals: list[Proposal] = []
        exceptions: list[ExceptionCase] = []
        budget: dict[str, list[MatchDecision]] = {}

        for decision in sorted(decisions, key=lambda d: d.txn_id):
            norm = ctx.txns.get(decision.txn_id)
            if norm is None:
                raise DefectError(f"decision for unknown transaction {decision.txn_id}")
            if decision.outcome is Outcome.PROPOSE:
                proposals.append(self._proposal(writer, norm, decision, input_digest))
            elif decision.outcome is Outcome.BUDGET_EXHAUSTED:
                if decision.component_id is None:
                    raise DefectError(f"budget exhaustion outside a component: {decision.txn_id}")
                budget.setdefault(decision.component_id, []).append(decision)
            else:
                exceptions.append(self._decision_exception(writer, norm, decision, input_digest))

        exceptions.extend(
            self._budget_exception(writer, component_id, budget[component_id], input_digest)
            for component_id in sorted(budget)
        )
        exceptions.extend(self._duplicate_exception(writer, f, input_digest) for f in duplicates)
        exceptions.extend(
            self._exclusion_exception(x, input_digest)
            for x in excluded
            if x.reason in _EXCLUSION_KIND
        )

        for what, ids in (
            ("proposal", [p.proposal_id for p in proposals]),
            ("exception", [e.exception_id for e in exceptions]),
        ):
            if len(set(ids)) != len(ids):
                raise DefectError(f"explainer produced colliding {what} ids")
        return (
            tuple(sorted(proposals, key=lambda p: p.proposal_id)),
            tuple(sorted(exceptions, key=lambda e: e.exception_id)),
        )

    # -- proposals ------------------------------------------------------------------------

    def _proposal(
        self, writer: _Writer, norm: NormalizedTxn, decision: MatchDecision, input_digest: str
    ) -> Proposal:
        pattern, margin = decision.pattern, decision.margin_millibits
        if pattern is None or margin is None:
            raise DefectError(f"PROPOSE decision for {decision.txn_id} lacks a pattern or margin")
        if pattern.txn_id != norm.txn_id:
            raise DefectError(f"pattern {pattern.pattern_id} proposed for {norm.txn_id}")
        llm_notes, uses_llm = _llm_notes(pattern.terms, self._llm_cap)
        lower_bound = not decision.margin_exact
        notes = (
            *_stripped_notes(norm),
            *llm_notes,
            *(r for r in decision.reasons if r != MARGIN_LOWER_BOUND_REASON),
            *((MARGIN_LOWER_BOUND_REASON,) if lower_bound else ()),
        )
        flags = sorted(
            flag
            for flag, present in (
                (FLAG_MARGIN_LOWER_BOUND, lower_bound),
                (FLAG_LLM_EVIDENCE, uses_llm),
            )
            if present
        )
        explanation = Explanation(
            headline=f"{writer.lead(norm, pattern)} {writer.action(pattern)}",
            terms=pattern.terms,
            score_millibits=pattern.score_millibits,
            margin_millibits=margin,
            alternatives=tuple(writer.alternative(a) for a in decision.alternatives),
            notes=tuple(notes),
            citations=_citations(writer, norm, pattern),
        )
        return Proposal(
            proposal_id=content_id(
                "prop", input_digest, self._ruleset_id, ALGORITHM_VERSION, pattern.pattern_id
            ),
            txn_id=norm.txn_id,
            txn_version=norm.txn.version,
            txn_amount=norm.txn.amount,
            kind=pattern.kind,
            allocations=pattern.allocations,
            adjustments=pattern.adjustments,
            score_millibits=pattern.score_millibits,
            margin_millibits=margin,
            explanation=explanation,
            flags=tuple(flags),
        )

    # -- exceptions -----------------------------------------------------------------------

    @staticmethod
    def _exception_id(
        input_digest: str, kind: ExceptionKind, txn_ids: Iterable[str], item_ids: Iterable[str]
    ) -> str:
        return content_id(
            "exc", input_digest, kind.value, sorted(set(txn_ids)), sorted(set(item_ids))
        )

    def _decision_exception(
        self, writer: _Writer, norm: NormalizedTxn, decision: MatchDecision, input_digest: str
    ) -> ExceptionCase:
        kind = _OUTCOME_KIND[decision.outcome]
        pattern = decision.pattern
        options: tuple[Pattern | None, ...]
        if pattern is not None and decision.outcome is not Outcome.UNMATCHED:
            # The chosen explanation first, then the competing ones (alternatives from margin
            # re-solves, or the best other patterns when no margin could be computed).
            rest = decision.alternatives or tuple(decision.suggestions)
            options = (pattern, *(p for p in rest if p is None or p != pattern))
        elif decision.outcome is Outcome.AMBIGUOUS:
            # No reading outscores leaving the payment unmatched, and the best two are too close
            # to call: the competing readings are the alternatives.
            options = tuple(p for p in decision.alternatives if p is not None)
        else:
            # Unmatched is the current state, so only the suggestions are listed.
            options = tuple(decision.suggestions)
        shown = pattern if pattern is not None else next((o for o in options if o), None)
        lead = writer.lead(norm, shown)
        headline = self._decision_headline(writer, decision, lead)
        llm_notes, _ = _llm_notes(pattern.terms if pattern else (), self._llm_cap)
        alternatives = tuple(writer.alternative(o) for o in options)
        item_ids = _pattern_items(options)
        explanation = Explanation(
            headline=headline,
            terms=pattern.terms if pattern is not None else (),
            score_millibits=pattern.score_millibits if pattern is not None else None,
            margin_millibits=decision.margin_millibits,
            alternatives=alternatives,
            notes=(*_stripped_notes(norm), *llm_notes, *decision.reasons),
            citations=_citations(writer, norm, pattern) if pattern is not None else (),
        )
        return ExceptionCase(
            exception_id=self._exception_id(input_digest, kind, (norm.txn_id,), item_ids),
            kind=kind,
            txn_ids=(norm.txn_id,),
            item_ids=tuple(sorted(item_ids)),
            explanation=explanation,
            alternatives=alternatives,
        )

    @staticmethod
    def _decision_headline(writer: _Writer, decision: MatchDecision, lead: str) -> str:
        pattern = decision.pattern
        if (
            decision.outcome is Outcome.AMBIGUOUS
            and pattern is not None
            and any(r.endswith(TWIN_REASON_MARKER) for r in decision.reasons)
        ):
            return (
                f"{lead}: not proposed; the best explanation ({writer.action(pattern)}) uses an "
                "item with a quarantined suspected duplicate that no record field distinguishes "
                "from it"
            )
        if decision.outcome is Outcome.AMBIGUOUS and pattern is not None:
            competing = sum(1 for a in decision.alternatives if a is not None)
            return (
                f"{lead}: not proposed; the best explanation ({writer.action(pattern)}) is not "
                f"clearly better than {competing or 'the'} alternative"
                f"{'s' if competing != 1 else ''} (margin {decision.margin_millibits} mb)"
            )
        if decision.outcome is Outcome.LOW_CONFIDENCE and pattern is not None:
            return (
                f"{lead}: not proposed; weak evidence for the best explanation "
                f"({writer.action(pattern)}, score {pattern.score_millibits} mb)"
            )
        if decision.outcome is Outcome.CONTESTED and pattern is not None:
            return (
                f"{lead}: not proposed; the best explanation ({writer.action(pattern)}) uses "
                "items that a transaction with incomplete enumeration could still claim"
            )
        if decision.outcome is Outcome.AMBIGUOUS:
            readings = [a for a in decision.alternatives if a is not None]
            listed = "; ".join(
                f"{writer.action(a)}, score {a.score_millibits} mb" for a in readings
            )
            return (
                f"{lead}: not proposed; no reading outscores leaving it unmatched and the best "
                f"{len(readings)} are within {decision.margin_millibits} mb of each other "
                f"({listed})"
            )
        if decision.outcome is Outcome.COMBINATORIAL:
            return f"{lead}: too many possible groupings of open items to decide"
        if decision.outcome is Outcome.PRUNED:
            return (
                f"{lead}: not decided; its candidate items were pruned to keep a large group of "
                "related transactions tractable"
            )
        if decision.suggestions:
            count = len(decision.suggestions)
            best = decision.suggestions[0]
            if best.score_millibits <= 0:
                # Every listed reading scored below leaving the payment unmatched; the items were
                # considered, so "no open item explains it" would misstate what happened.
                return (
                    f"{lead}: {count} candidate reading{'s' if count > 1 else ''} listed, none "
                    f"outscores leaving it unmatched (best: {writer.action(best)}, score "
                    f"{best.score_millibits} mb)"
                )
            return f"{lead}: no explanation selected; {count} suggestion{'s' if count > 1 else ''}"
        return f"{lead}: no open item explains it"

    def _budget_exception(
        self,
        writer: _Writer,
        component_id: str,
        decisions: Sequence[MatchDecision],
        input_digest: str,
    ) -> ExceptionCase:
        kind = ExceptionKind.SOLVER_BUDGET_EXHAUSTED
        txn_ids = sorted(d.txn_id for d in decisions)
        options: list[Pattern | None] = []
        for d in sorted(decisions, key=lambda d: d.txn_id):
            options.extend(p for p in (d.pattern, *d.suggestions) if p is not None)
        unique = {p.pattern_id: p for p in options if p is not None}
        ranked = [unique[k] for k in sorted(unique)]
        item_ids = _pattern_items(ranked)
        alternatives = tuple(writer.alternative(p) for p in ranked)
        notes = sorted({reason for d in decisions for reason in d.reasons})
        explanation = Explanation(
            headline=(
                f"Solver budget exhausted for {len(txn_ids)} transaction"
                f"{'s' if len(txn_ids) != 1 else ''} competing for {len(item_ids)} open item"
                f"{'s' if len(item_ids) != 1 else ''}; none proposed"
            ),
            terms=(),
            alternatives=alternatives,
            notes=(f"component {component_id}", *notes),
        )
        return ExceptionCase(
            exception_id=self._exception_id(input_digest, kind, txn_ids, item_ids),
            kind=kind,
            txn_ids=tuple(txn_ids),
            item_ids=tuple(sorted(item_ids)),
            explanation=explanation,
            alternatives=alternatives,
        )

    def _duplicate_exception(
        self, writer: _Writer, finding: DuplicateFinding, input_digest: str
    ) -> ExceptionCase:
        members = sorted({finding.keep_id, *finding.duplicate_ids})
        dupes = ", ".join(sorted(finding.duplicate_ids))
        if finding.kind == "item":
            kind = ExceptionKind.DUPLICATE_ITEM_SUSPECTED
            txn_ids: list[str] = []
            item_ids = members
            action = "quarantined from matching" if finding.quarantine else "still matchable"
            headline = (
                f"Suspected duplicate of item {writer.doc(finding.keep_id)}: {dupes} "
                f"({action} until reviewed)"
            )
        else:
            kind = ExceptionKind.DUPLICATE_TRANSACTION_SUSPECTED
            txn_ids, item_ids = members, []
            kept = writer.ctx.txns.get(finding.keep_id)
            amount = f" of {writer.amount(abs(kept.txn.amount))}" if kept is not None else ""
            headline = (
                f"Suspected duplicate bank transaction{amount}: {dupes} repeats "
                f"{finding.keep_id} (all remain matchable)"
            )
        return ExceptionCase(
            exception_id=self._exception_id(input_digest, kind, txn_ids, item_ids),
            kind=kind,
            txn_ids=tuple(txn_ids),
            item_ids=tuple(item_ids),
            explanation=Explanation(headline=headline, terms=(), notes=finding.reasons),
        )

    def _exclusion_exception(self, excluded: ExcludedTxn, input_digest: str) -> ExceptionCase:
        kind = _EXCLUSION_KIND[excluded.reason]
        what = (
            "is in a locked period"
            if excluded.reason is ExclusionReason.PERIOD_LOCKED
            else "is in a currency the rule set does not support"
        )
        return ExceptionCase(
            exception_id=self._exception_id(input_digest, kind, (excluded.txn_id,), ()),
            kind=kind,
            txn_ids=(excluded.txn_id,),
            item_ids=(),
            explanation=Explanation(
                headline=f"Transaction {excluded.txn_id} {what}: {excluded.detail}",
                terms=(),
                notes=("excluded before matching; no proposal can be made",),
            ),
        )


def build_explainer(ruleset: Ruleset, options: PipelineOptions) -> Explainer:
    return EvidenceExplainer(ruleset, options)


__all__ = ["FLAG_LLM_EVIDENCE", "FLAG_MARGIN_LOWER_BOUND", "build_explainer", "format_amount"]
