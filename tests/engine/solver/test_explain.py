"""Explainer: proposal and exception mapping, stable content ids, deterministic text."""

from __future__ import annotations

from dataclasses import replace

import pytest

from engine.solver.solver_kit import make_ctx, make_pattern, normalized_item, normalized_txn
from ledger.canonical import canonical_json, content_id
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    DuplicateFinding,
    ExcludedTxn,
    ExclusionReason,
    MatchContext,
    MatchDecision,
    Outcome,
    Pattern,
    PipelineOptions,
    RefKind,
    RefToken,
    StrippedSpan,
)
from ledger.domain import (
    BankTransaction,
    CounterpartyRole,
    EvidenceSource,
    ExceptionKind,
    OpenItem,
    Provenance,
    ScoreTerm,
)
from ledger.engine.explain import (
    FLAG_LLM_EVIDENCE,
    FLAG_MARGIN_LOWER_BOUND,
    build_explainer,
    format_amount,
)
from ledger.engine.margins import MARGIN_LOWER_BOUND_REASON
from ledger.engine.pipeline import ALGORITHM_VERSION
from ledger.errors import DefectError
from ledger.money import DEFAULT_REGISTRY, Money
from testkit.builders import counterparty, item, txn

DIGEST = "0" * 64
TERMS = (
    ScoreTerm("reference", "doc_number_exact", 5000, "INV-1001 in description"),
    ScoreTerm("amount", "exact", 4200, "1 of 3 open amounts in window"),
)


class Scenario:
    """Receivables from ACME CORP, a payable to PAPER SUPPLY, and their normalised views."""

    def __init__(self, ruleset: Ruleset) -> None:
        self.ruleset = ruleset
        self.acme = counterparty("Acme Corp")
        self.paper = counterparty("Paper Supply", role=CounterpartyRole.VENDOR)
        self.inv = item(self.acme, "1250.00", doc_number="INV-1001")
        self.inv2 = item(self.acme, "1250.00", doc_number="INV-1002")
        self.inv3 = item(self.acme, "900.00", doc_number="INV-1003")
        self.bill = item(self.paper, "310.20", doc_number="B-77")
        self.t_in = txn("1250.00", "SQ *ACME CORP INV-1001", booked=2)
        self.t_out = txn("-310.45", "WIRE PAPER SUPPLY", booked=3)
        self.t_part = txn("300.00", "ACME CORP INSTALMENT", booked=4)
        self.t_none = txn("99.99", "UNKNOWN DEPOSIT", booked=5)
        doc_prov = Provenance(
            EvidenceSource.DOCUMENT_EXTRACTED,
            "azure-di:prebuilt-invoice",
            "2024-11-30",
            "d" * 64,
            1,
        )
        self.ref = RefToken("INV1001", "INV-1001", RefKind.INVOICE, EvidenceSource.BANK_TEXT)
        norm_txns = [
            normalized_txn(
                self.t_in,
                "ACME CORP",
                refs=(self.ref,),
                stripped=(StrippedSpan("processor_prefix", "SQ *"),),
            ),
            normalized_txn(self.t_out, "PAPER SUPPLY"),
            normalized_txn(self.t_part, None),
            normalized_txn(self.t_none, None),
        ]
        norm_items = [
            normalized_item(
                self.inv,
                "ACME CORP",
                refs=(
                    RefToken(
                        "INV1001",
                        "INV 1001",
                        RefKind.DOC_NUMBER,
                        EvidenceSource.DOCUMENT_EXTRACTED,
                        doc_prov,
                    ),
                ),
            ),
            normalized_item(self.inv2, "ACME CORP"),
            normalized_item(self.inv3, "ACME CORP"),
            normalized_item(self.bill, "PAPER SUPPLY"),
        ]
        self.ctx: MatchContext = make_ctx(
            ruleset,
            [self.t_in, self.t_out, self.t_part, self.t_none],
            [self.inv, self.inv2, self.inv3, self.bill],
            [self.acme, self.paper],
            norm_txns=norm_txns,
            norm_items=norm_items,
        )

    def pattern(
        self,
        t: BankTransaction,
        allocations: list[tuple[OpenItem, int]],
        terms: tuple[ScoreTerm, ...] = TERMS,
        fee: int = 0,
    ) -> Pattern:
        score = sum(term.weight_millibits for term in terms)
        return make_pattern(t, allocations, score, terms=terms, adjustment_minor=fee)


def _explain(
    ruleset: Ruleset,
    s: Scenario,
    decisions: list[MatchDecision],
    duplicates: tuple[DuplicateFinding, ...] = (),
    excluded: tuple[ExcludedTxn, ...] = (),
):  # type: ignore[no-untyped-def]
    return build_explainer(ruleset, PipelineOptions()).build(
        decisions, duplicates, excluded, s.ctx, DIGEST
    )


def _propose(
    p: Pattern,
    margin: int,
    *alternatives: Pattern | None,
    reasons: tuple[str, ...] = (),
    margin_exact: bool = True,
) -> MatchDecision:
    return MatchDecision(
        p.txn_id,
        Outcome.PROPOSE,
        "comp_x",
        pattern=p,
        margin_millibits=margin,
        alternatives=alternatives,
        reasons=reasons,
        margin_exact=margin_exact,
    )


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        (Money(125000, "USD"), "1,250.00 USD"),
        (Money(-5, "USD"), "-0.05 USD"),
        (Money(0, "EUR"), "0.00 EUR"),
        (Money(1234567, "JPY"), "1,234,567 JPY"),
        (Money(1234, "KWD"), "1.234 KWD"),
        (Money(-123456789012, "USD"), "-1,234,567,890.12 USD"),
    ],
)
def test_format_amount(amount: Money, expected: str) -> None:
    assert format_amount(amount, DEFAULT_REGISTRY) == expected


def test_proposal_headline_id_terms_citations_and_notes(ruleset: Ruleset) -> None:
    s = Scenario(ruleset)
    p = s.pattern(s.t_in, [(s.inv, 125000)])
    alt = s.pattern(s.t_in, [(s.inv2, 125000)], terms=(ScoreTerm("amount", "exact", 4200, "x"),))
    (proposal,), exceptions = _explain(ruleset, s, [_propose(p, 5000, alt, None)])
    assert exceptions == ()
    assert proposal.proposal_id == content_id(
        "prop", DIGEST, ruleset.ruleset_id, ALGORITHM_VERSION, p.pattern_id
    )
    ex = proposal.explanation
    assert ex.headline == "Receipt of 1,250.00 USD from ACME CORP settles INV-1001"
    assert ex.terms == TERMS and ex.score_millibits == 9200 and ex.margin_millibits == 5000
    assert [a.label for a in ex.alternatives] == ["Settles INV-1002", "leave unmatched"]
    assert ex.alternatives[0].score_millibits == 4200 and ex.alternatives[1].allocations == ()
    assert "ignored 'SQ *' in the bank description (rule processor_prefix)" in ex.notes
    descriptions = [c.description for c in ex.citations]
    assert "bank description reference 'INV-1001' (invoice) matches INV-1001" in descriptions
    doc = next(c for c in ex.citations if c.provenance is not None)
    assert doc.provenance.source is EvidenceSource.DOCUMENT_EXTRACTED  # type: ignore[union-attr]
    assert proposal.flags == ()
    assert (proposal.txn_version, proposal.txn_amount) == (s.t_in.version, s.t_in.amount)
    assert proposal.allocations == p.allocations and proposal.kind is p.kind


def test_payable_partial_and_adjustment_headlines(ruleset: Ruleset) -> None:
    s = Scenario(ruleset)
    fee = s.pattern(s.t_out, [(s.bill, 31020)], fee=25)
    part = s.pattern(s.t_part, [(s.inv3, 30000)])
    proposals, _ = _explain(ruleset, s, [_propose(fee, 9200), _propose(part, 9200)])
    headlines = sorted(p.explanation.headline for p in proposals)
    assert headlines == [
        "Payment of 310.45 USD to PAPER SUPPLY settles B-77 with bank fee 0.25 USD",
        "Receipt of 300.00 USD from ACME CORP part-pays INV-1003 (300.00 USD of 900.00 USD open)",
    ]


def test_lower_bound_and_llm_flags(ruleset: Ruleset) -> None:
    s = Scenario(ruleset)
    llm_terms = (
        ScoreTerm("reference", "remittance_llm", 3000, "grounded remittance line"),
        ScoreTerm("llm_cap", "clipped", -500, "cap"),
        ScoreTerm("amount", "exact", 6000, "x"),
    )
    p = s.pattern(s.t_in, [(s.inv, 125000)], terms=llm_terms)
    (proposal,), _ = _explain(
        ruleset,
        s,
        [
            _propose(
                p,
                4000,
                None,
                reasons=("score ok", MARGIN_LOWER_BOUND_REASON),
                margin_exact=False,
            )
        ],
    )
    assert proposal.flags == (FLAG_LLM_EVIDENCE, FLAG_MARGIN_LOWER_BOUND)
    notes = proposal.explanation.notes
    assert notes[-1] == MARGIN_LOWER_BOUND_REASON
    assert any("language-model reading" in n for n in notes)
    assert any("clipped by 500 mb" in n for n in notes)


def test_every_outcome_duplicate_and_exclusion_maps_to_its_exception(ruleset: Ruleset) -> None:
    s = Scenario(ruleset)
    p_in = s.pattern(s.t_in, [(s.inv, 125000)])
    p_in2 = s.pattern(s.t_in, [(s.inv2, 125000)])
    p_part = s.pattern(s.t_part, [(s.inv3, 30000)])
    p_out = s.pattern(s.t_out, [(s.bill, 31020)], fee=25)
    decisions = [
        MatchDecision(s.t_in.txn_id, Outcome.AMBIGUOUS, "comp_a", p_in, 0, (p_in2, None)),
        MatchDecision(s.t_part.txn_id, Outcome.BUDGET_EXHAUSTED, "comp_b", p_part, 0, ()),
        MatchDecision(s.t_out.txn_id, Outcome.BUDGET_EXHAUSTED, "comp_b", None, None, (), (p_out,)),
        MatchDecision(s.t_none.txn_id, Outcome.UNMATCHED, None, reasons=("isolated",)),
    ]
    duplicates = (
        DuplicateFinding("item", s.inv.item_id, ("item_dupe",), ("same amount",), True),
        DuplicateFinding("transaction", s.t_in.txn_id, (s.t_none.txn_id,), ("same day",), False),
    )
    excluded = (
        ExcludedTxn(
            "txn_locked", ExclusionReason.PERIOD_LOCKED, "booked 2026-01-02 on or before lock"
        ),
        ExcludedTxn("txn_xts", ExclusionReason.UNSUPPORTED_CURRENCY, "currency XTS"),
        ExcludedTxn("txn_pending", ExclusionReason.PENDING, "pending"),
        ExcludedTxn("txn_removed", ExclusionReason.REMOVED, "removed"),
        ExcludedTxn("txn_zero", ExclusionReason.ZERO_AMOUNT, "zero"),
    )
    proposals, exceptions = _explain(ruleset, s, decisions, duplicates, excluded)
    assert proposals == ()
    kinds = sorted(e.kind.value for e in exceptions)
    assert kinds == sorted(
        k.value
        for k in (
            ExceptionKind.AMBIGUOUS_MATCH,
            ExceptionKind.SOLVER_BUDGET_EXHAUSTED,
            ExceptionKind.UNMATCHED_TRANSACTION,
            ExceptionKind.DUPLICATE_ITEM_SUSPECTED,
            ExceptionKind.DUPLICATE_TRANSACTION_SUSPECTED,
            ExceptionKind.PERIOD_LOCKED,
            ExceptionKind.UNSUPPORTED_CURRENCY,
        )
    )
    assert [e.exception_id for e in exceptions] == sorted(e.exception_id for e in exceptions)
    by_kind = {e.kind: e for e in exceptions}

    budget = by_kind[ExceptionKind.SOLVER_BUDGET_EXHAUSTED]
    assert budget.txn_ids == tuple(sorted([s.t_part.txn_id, s.t_out.txn_id]))
    assert budget.item_ids == tuple(sorted([s.inv3.item_id, s.bill.item_id]))
    assert budget.exception_id == content_id(
        "exc", DIGEST, "solver_budget_exhausted", list(budget.txn_ids), list(budget.item_ids)
    )

    ambiguous = by_kind[ExceptionKind.AMBIGUOUS_MATCH]
    assert ambiguous.item_ids == tuple(sorted([s.inv.item_id, s.inv2.item_id]))
    assert [a.label for a in ambiguous.alternatives] == [
        "Settles INV-1001",
        "Settles INV-1002",
        "leave unmatched",
    ]
    assert ambiguous.explanation.headline.startswith(
        "Receipt of 1,250.00 USD from ACME CORP: not proposed;"
    )
    assert "margin 0 mb" in ambiguous.explanation.headline

    unmatched = by_kind[ExceptionKind.UNMATCHED_TRANSACTION]
    assert unmatched.explanation.headline == (
        "Receipt of 99.99 USD from an unidentified counterparty: no open item explains it"
    )
    dup_item = by_kind[ExceptionKind.DUPLICATE_ITEM_SUSPECTED]
    assert dup_item.item_ids == tuple(sorted([s.inv.item_id, "item_dupe"]))
    assert dup_item.txn_ids == ()
    assert "INV-1001" in dup_item.explanation.headline
    dup_txn = by_kind[ExceptionKind.DUPLICATE_TRANSACTION_SUSPECTED]
    assert dup_txn.txn_ids == tuple(sorted([s.t_in.txn_id, s.t_none.txn_id]))
    assert by_kind[ExceptionKind.PERIOD_LOCKED].txn_ids == ("txn_locked",)


def test_low_confidence_contested_and_combinatorial(ruleset: Ruleset) -> None:
    s = Scenario(ruleset)
    p_in = s.pattern(s.t_in, [(s.inv, 125000)])
    p_out = s.pattern(s.t_out, [(s.bill, 31020)], fee=25)
    p_part = s.pattern(s.t_part, [(s.inv3, 30000)])
    decisions = [
        MatchDecision(s.t_in.txn_id, Outcome.LOW_CONFIDENCE, "c", p_in, 4000, (None,)),
        MatchDecision(s.t_out.txn_id, Outcome.CONTESTED, "c", p_out, 9200, (None,)),
        MatchDecision(s.t_part.txn_id, Outcome.COMBINATORIAL, "c", None, None, (), (p_part,)),
    ]
    _, exceptions = _explain(ruleset, s, decisions)
    by_kind = {e.kind: e for e in exceptions}
    assert set(by_kind) == {
        ExceptionKind.LOW_CONFIDENCE_MATCH,
        ExceptionKind.CONTESTED_MATCH,
        ExceptionKind.COMBINATORIAL_AMBIGUITY,
    }
    combinatorial = by_kind[ExceptionKind.COMBINATORIAL_AMBIGUITY]
    assert combinatorial.item_ids == (s.inv3.item_id,)
    assert combinatorial.explanation.headline == (
        "Receipt of 300.00 USD from ACME CORP: too many possible groupings of open items to decide"
    )
    assert by_kind[ExceptionKind.CONTESTED_MATCH].explanation.terms == p_out.terms


def test_explainer_is_deterministic_and_order_independent(ruleset: Ruleset) -> None:
    s = Scenario(ruleset)
    p_in = s.pattern(s.t_in, [(s.inv, 125000)])
    p_out = s.pattern(s.t_out, [(s.bill, 31020)], fee=25)
    decisions = [
        _propose(p_in, 5000, None),
        MatchDecision(s.t_out.txn_id, Outcome.AMBIGUOUS, "c", p_out, 10, (None,)),
        MatchDecision(s.t_none.txn_id, Outcome.UNMATCHED, None),
        MatchDecision(s.t_part.txn_id, Outcome.UNMATCHED, "c"),
    ]
    duplicates = (DuplicateFinding("item", s.inv2.item_id, ("item_z", "item_y"), ("r",), True),)
    excluded = (
        ExcludedTxn("txn_b", ExclusionReason.PERIOD_LOCKED, "locked"),
        ExcludedTxn("txn_a", ExclusionReason.PERIOD_LOCKED, "locked"),
    )
    first = _explain(ruleset, s, decisions, duplicates, excluded)
    second = _explain(ruleset, s, list(reversed(decisions)), duplicates, tuple(reversed(excluded)))
    assert canonical_json(first) == canonical_json(second)
    # A different input digest changes every id; nothing else about the content.
    other = build_explainer(ruleset, PipelineOptions()).build(
        decisions, duplicates, excluded, s.ctx, "1" * 64
    )
    assert {p.proposal_id for p in other[0]}.isdisjoint(p.proposal_id for p in first[0])

    def without_ids(exceptions: tuple[object, ...]) -> list[bytes]:
        return sorted(canonical_json(replace(e, exception_id="")) for e in exceptions)  # type: ignore[type-var]

    assert without_ids(other[1]) == without_ids(first[1])


def test_contract_violations_are_defects(ruleset: Ruleset) -> None:
    s = Scenario(ruleset)
    with pytest.raises(DefectError, match="lacks a pattern"):
        _explain(ruleset, s, [MatchDecision(s.t_in.txn_id, Outcome.PROPOSE, "c")])
    with pytest.raises(DefectError, match="unknown transaction"):
        _explain(ruleset, s, [MatchDecision("txn_missing", Outcome.UNMATCHED, None)])
