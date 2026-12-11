"""A match that uses an item with an indistinguishable quarantined duplicate is not proposed.

Regression for algorithm 4: the duplicate detector keeps the earlier record of a group by
convention (issue date, then id). When the quarantined copy agrees with it on every field a
payment can be matched against, the kept one is not evidence-backed, and proposing it would be
a guess between two records the data cannot tell apart.
"""

from __future__ import annotations

from ledger.config.ruleset import Ruleset
from ledger.domain import ExceptionKind
from ledger.engine import reconcile
from testkit.builders import counterparty, engine_input, item, txn


def _run(
    ruleset: Ruleset, *, copy_issued: int, copy_doc: str = "INV-1001"
) -> tuple[int, set[ExceptionKind]]:
    acme = counterparty("Acme Corp")
    original = item(acme, "1250.00", doc_number="INV-1001", issued=-30, external_id="orig")
    copy = item(acme, "1250.00", doc_number=copy_doc, issued=copy_issued, external_id="copy")
    payment = txn("1250.00", "ACH CREDIT ACME CORP INV-1001", booked=2)
    result = reconcile(engine_input([payment], [original, copy], [acme]), ruleset)
    kinds = {e.kind for e in result.exceptions}
    return len(result.proposals), kinds


def test_same_day_identical_copy_makes_the_match_ambiguous(ruleset: Ruleset) -> None:
    proposed, kinds = _run(ruleset, copy_issued=-30)
    assert proposed == 0
    assert ExceptionKind.AMBIGUOUS_MATCH in kinds
    assert ExceptionKind.DUPLICATE_ITEM_SUSPECTED in kinds


def test_later_copy_is_distinguishable_and_the_original_is_proposed(ruleset: Ruleset) -> None:
    # Issued two days later: the kept item is the earlier record, which is what quarantine is
    # for, and the payment is matched to it.
    proposed, kinds = _run(ruleset, copy_issued=-28)
    assert proposed == 1
    assert ExceptionKind.AMBIGUOUS_MATCH not in kinds


def test_twin_reason_and_headline_are_explained(ruleset: Ruleset) -> None:
    acme = counterparty("Acme Corp")
    original = item(acme, "1250.00", doc_number="INV-1001", issued=-30, external_id="orig")
    copy = item(acme, "1250.00", doc_number="INV-1001", issued=-30, external_id="copy")
    payment = txn("1250.00", "ACH CREDIT ACME CORP INV-1001", booked=2)
    result = reconcile(engine_input([payment], [original, copy], [acme]), ruleset)
    (case,) = [e for e in result.exceptions if e.kind is ExceptionKind.AMBIGUOUS_MATCH]
    assert "no record field distinguishes" in case.explanation.headline
    assert any("cannot tell which one" in note for note in case.explanation.notes)
