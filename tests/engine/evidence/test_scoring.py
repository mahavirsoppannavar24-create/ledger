"""Fellegi-Sunter edge evidence: levels, weights, LLM accounting."""

from __future__ import annotations

from datetime import timedelta

import pytest

from engine.evidence.evidence_kit import context, nitem, ntxn, ref, resolution
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    BlockingKey,
    CandidateEdge,
    EdgeEvidence,
    MatchContext,
    PipelineOptions,
)
from ledger.domain import EvidenceSource
from ledger.engine.candidates import make_component
from ledger.engine.scoring import (
    REFERENCE_LEVEL_BY_SOURCE,
    build_edge_scorer,
    date_level,
    suffix_agrees,
    trailing_digits,
)
from testkit.builders import BASE_DATE, counterparty, item, txn

ACME = counterparty("Acme Corp")
GLOBEX = counterparty("Globex")


def score_one(ruleset: Ruleset, ctx: MatchContext, txn_id: str, item_id: str) -> EdgeEvidence:
    edge = CandidateEdge(txn_id, item_id, frozenset({BlockingKey.REFERENCE}), True)
    scorer = build_edge_scorer(ruleset, PipelineOptions())
    return scorer.score(make_component([edge]), ctx)[(txn_id, item_id)]


def terms(ev: EdgeEvidence) -> dict[str, str]:
    return {t.feature: t.level for t in ev.item_terms}


def scenario(ruleset: Ruleset, *refs, payer=None, memo=(), matches=None):  # type: ignore[no-untyped-def]
    inv = item(ACME, "1000.00", doc_number="INV-10045", issued=-20, due_days=30)
    sibling = item(ACME, "800.00", doc_number="INV-20077", issued=-20)
    other = item(GLOBEX, "700.00", doc_number="INV-30099", issued=-20)
    t = ntxn(txn("1000.00", "ACH CREDIT"), refs=refs, payer=payer, memo=memo)
    items = [nitem(inv, memo=("UNIT", "4B")), nitem(sibling), nitem(other)]
    res = resolution([ACME, GLOBEX], {t.txn_id: matches or []})
    return context(ruleset, [t], items, res), t, inv


@pytest.mark.parametrize(
    ("source", "level"),
    [
        (EvidenceSource.BANK_TEXT, "doc_number_exact"),
        (EvidenceSource.BANK_STRUCTURED, "doc_number_exact"),
        (EvidenceSource.DOCUMENT_EXTRACTED, "remittance_exact"),
        (EvidenceSource.LLM_INTERPRETED, "remittance_llm"),
    ],
)
def test_reference_level_by_source(ruleset: Ruleset, source: EvidenceSource, level: str) -> None:
    ctx, t, inv = scenario(ruleset, ref("INV-10045", source))
    ev = score_one(ruleset, ctx, t.txn_id, inv.item_id)
    term = ev.item_terms[0]
    assert (term.feature, term.level) == ("reference", level)
    assert term.weight_millibits == ruleset.weight("reference", level)
    assert term.item_id == inv.item_id
    lvl = ruleset.level("reference", level)
    assert (term.m, term.u) == (lvl.m, lvl.u)
    expected_llm = term.weight_millibits if source is EvidenceSource.LLM_INTERPRETED else 0
    assert ev.llm_millibits == expected_llm


def test_strongest_reference_wins_and_is_not_llm(ruleset: Ruleset) -> None:
    ctx, t, inv = scenario(
        ruleset,
        ref("INV-10045", EvidenceSource.LLM_INTERPRETED),
        ref("INV-10045", EvidenceSource.DOCUMENT_EXTRACTED),
    )
    ev = score_one(ruleset, ctx, t.txn_id, inv.item_id)
    assert terms(ev)["reference"] == "remittance_exact"
    assert ev.llm_millibits == 0


def test_digit_suffix_match(ruleset: Ruleset) -> None:
    ctx, t, inv = scenario(ruleset, ref("10045"))
    assert terms(score_one(ruleset, ctx, t.txn_id, inv.item_id))["reference"] == "partial_suffix"
    ctx, t, inv = scenario(ruleset, ref("0045", EvidenceSource.LLM_INTERPRETED))
    ev = score_one(ruleset, ctx, t.txn_id, inv.item_id)
    assert terms(ev)["reference"] == "partial_suffix"
    assert ev.llm_millibits == max(0, ruleset.weight("reference", "partial_suffix"))
    ctx, t, inv = scenario(ruleset, ref("045"))  # fewer than 4 digits never agree
    assert terms(score_one(ruleset, ctx, t.txn_id, inv.item_id))["reference"] == "absent"


def test_conflicting_reference_of_same_entity(ruleset: Ruleset) -> None:
    ctx, t, inv = scenario(ruleset, ref("INV-20077"))
    ev = score_one(ruleset, ctx, t.txn_id, inv.item_id)
    assert terms(ev)["reference"] == "conflict"
    assert ev.item_terms[0].weight_millibits < 0
    # A reference identifying another entity's item is not a conflict for this one.
    ctx, t, inv = scenario(ruleset, ref("INV-30099"))
    assert terms(score_one(ruleset, ctx, t.txn_id, inv.item_id))["reference"] == "absent"


def test_suffix_helpers() -> None:
    assert trailing_digits("INV10045") == "10045"
    assert trailing_digits("ABC") == ""
    assert trailing_digits("X¹²³⁴") == ""  # superscripts are not digits
    assert suffix_agrees("INV10045", "10045")
    assert suffix_agrees("99810045", "INV0045")
    assert not suffix_agrees("INV10045", "045")
    assert not suffix_agrees("INV10045", "INV20045X")


def test_date_levels_at_boundaries(ruleset: Ruleset) -> None:
    rules = ruleset.candidates
    inv = item(ACME, "10.00", issued=0, due_days=30)
    due = inv.issue_date + timedelta(days=30)
    cases = [
        (inv.issue_date - timedelta(days=1), "before_issue"),
        (inv.issue_date, "within_terms"),
        (due, "within_terms"),
        (due + timedelta(days=rules.late_short_days), "late_short"),
        (due + timedelta(days=rules.late_short_days + 1), "late_long"),
        (due + timedelta(days=rules.late_long_days), "late_long"),
        (due + timedelta(days=rules.late_long_days + 1), "late_beyond"),
    ]
    for booked, level in cases:
        got, _ = date_level(
            booked, inv, rules.default_net_days, rules.late_short_days, rules.late_long_days
        )
        assert got == level, booked
    no_due = item(ACME, "10.00", issued=0, due_days=None)
    got, _ = date_level(
        BASE_DATE + timedelta(days=rules.default_net_days + 1),
        no_due,
        rules.default_net_days,
        rules.late_short_days,
        rules.late_long_days,
    )
    assert got == "late_short"


def test_memo_levels(ruleset: Ruleset) -> None:
    for memo, level in [((), "none"), (("UNIT",), "one"), (("UNIT", "4B", "X"), "two_or_more")]:
        ctx, t, inv = scenario(ruleset, memo=memo)
        assert terms(score_one(ruleset, ctx, t.txn_id, inv.item_id))["memo"] == level


def test_entity_levels(ruleset: Ruleset) -> None:
    ctx, t, inv = scenario(ruleset)
    ev = score_one(ruleset, ctx, t.txn_id, inv.item_id)
    assert ev.entity_term.level == "unknown"  # no payer tokens
    assert ev.entity_term.item_id is None
    ctx, t, inv = scenario(ruleset, payer="GLOBEX", matches=[(GLOBEX, "strong")])
    assert score_one(ruleset, ctx, t.txn_id, inv.item_id).entity_term.level == "mismatch"
    ctx, t, inv = scenario(ruleset, payer="ACME", matches=[(ACME, "alias_exact")])
    ev = score_one(ruleset, ctx, t.txn_id, inv.item_id)
    assert ev.entity_term.level == "alias_exact"
    assert ev.entity_term.weight_millibits == ruleset.weight("entity", "alias_exact")
    assert ev.cluster_id == ctx.cluster_of_item(inv.item_id)


def test_scorer_covers_every_edge_deterministically(ruleset: Ruleset) -> None:
    ctx, t, _ = scenario(ruleset, ref("INV-10045"))
    edges = [
        CandidateEdge(t.txn_id, item_id, frozenset({BlockingKey.ENTITY}), False)
        for item_id in sorted(ctx.items)
    ]
    scorer = build_edge_scorer(ruleset, PipelineOptions())
    first = scorer.score(make_component(edges), ctx)
    second = scorer.score(make_component(list(reversed(edges))), ctx)
    assert set(first) == {(e.txn_id, e.item_id) for e in edges}
    assert dict(first) == dict(second)
    assert list(first) == sorted(first)


def test_every_evidence_source_has_a_reference_level() -> None:
    # A new EvidenceSource member must be classified explicitly, not fall through.
    assert set(REFERENCE_LEVEL_BY_SOURCE) == set(EvidenceSource)
