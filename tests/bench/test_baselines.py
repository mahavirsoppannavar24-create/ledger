"""Method (a), the greedy rules baseline, on tiny hand-checkable cases."""

from __future__ import annotations

from ledger.bench.baselines import GreedyConfig, greedy_match, name_similarity_permille
from ledger.domain import CounterpartyRole, PeriodLock
from testkit.builders import BASE_DATE, counterparty, engine_input, item, txn

CEDAR = counterparty("Cedar Ridge Builders LLC")
MAPLE = counterparty("Maple Brook Supply Inc")


def matches(data, config=None):  # type: ignore[no-untyped-def]
    return {m.txn_id: (m.rule, m.allocations) for m in greedy_match(data, config)}


def test_reference_match_settles_the_cited_invoice() -> None:
    inv = item(CEDAR, "500.00", doc_number="INV-0042")
    pay = txn("500.00", "ACH CREDIT SOMEONE ELSE INV 42")  # leading zeros, separator differ
    assert matches(engine_input([pay], [inv], [CEDAR])) == {
        pay.txn_id: ("reference", ((inv.item_id, 50_000),))
    }


def test_reference_match_over_several_invoices_when_they_sum_exactly() -> None:
    a = item(CEDAR, "300.00", doc_number="INV-100")
    b = item(CEDAR, "200.00", doc_number="INV-101")
    pay = txn("500.00", "CEDAR RIDGE INV-100 INV-101")
    got = matches(engine_input([pay], [a, b], [CEDAR]))
    assert got[pay.txn_id] == (
        "reference",
        tuple(sorted([(a.item_id, 30_000), (b.item_id, 20_000)])),
    )


def test_single_cited_invoice_takes_the_payment_up_to_its_balance() -> None:
    inv = item(CEDAR, "1000.00", doc_number="INV-7")
    part = txn("400.00", "CEDAR INV-7", booked=0)
    rest = txn("700.00", "CEDAR INV-7", booked=5)
    got = matches(engine_input([part, rest], [inv], [CEDAR]))
    assert got[part.txn_id] == ("reference", ((inv.item_id, 40_000),))
    assert got[rest.txn_id] == ("reference", ((inv.item_id, 60_000),))  # capped at remaining


def test_amount_and_name_rule_first_come_first_served() -> None:
    inv = item(CEDAR, "250.00", doc_number="INV-9")
    early = txn("250.00", "ACH CREDIT CEDAR RIDGE BUILDERS", booked=1)
    late = txn("250.00", "ACH CREDIT CEDAR RIDGE BUILDERS", booked=3, external_id="late")
    got = matches(engine_input([late, early], [inv], [CEDAR]))
    assert got == {early.txn_id: ("amount_and_name", ((inv.item_id, 25_000),))}


def test_amount_rule_takes_earliest_due_item() -> None:
    older = item(CEDAR, "250.00", doc_number="INV-1", issued=-60)
    newer = item(CEDAR, "250.00", doc_number="INV-2", issued=-10)
    pay = txn("250.00", "CEDAR RIDGE BUILDERS")
    assert matches(engine_input([pay], [newer, older], [CEDAR]))[pay.txn_id][1] == (
        (older.item_id, 25_000),
    )


def test_amount_rule_needs_a_similar_name() -> None:
    inv = item(CEDAR, "250.00", doc_number="INV-9")
    pay = txn("250.00", "ACH CREDIT MAPLE BROOK SUPPLY")
    assert matches(engine_input([pay], [inv], [CEDAR, MAPLE])) == {}


def test_truncated_names_match_by_prefix() -> None:
    inv = item(MAPLE, "80.00", doc_number="INV-3")
    pay = txn("80.00", "ACH CREDIT MAPLE BROOK SUP")  # 16-character ACH truncation
    assert name_similarity_permille("MAPLE BROOK SUP", "Maple Brook Supply Inc", 3) == 1000
    assert matches(engine_input([pay], [inv], [MAPLE]))[pay.txn_id][0] == "amount_and_name"


def test_threshold_is_configurable() -> None:
    inv = item(CEDAR, "90.00", doc_number="INV-5")
    pay = txn("90.00", "CEDAR PAYMENT")  # one of three name tokens
    data = engine_input([pay], [inv], [CEDAR])
    assert matches(data) == {}
    assert pay.txn_id in matches(data, GreedyConfig(name_similarity_min_permille=300))


def test_direction_currency_and_locks_are_respected() -> None:
    vendor = counterparty("Slate Hill Paving", role=CounterpartyRole.VENDOR)
    bill = item(vendor, "120.00", doc_number="SHP-1")
    inflow = txn("120.00", "SHP-1 SLATE HILL PAVING")  # receipt cannot pay a bill
    cad = txn("-120.00", "SHP-1", currency="CAD")
    locked = txn("-120.00", "SHP-1 SLATE HILL PAVING", booked=-5)
    data = engine_input(
        [inflow, cad, locked], [bill], [vendor], period_locks=(PeriodLock(BASE_DATE),)
    )
    assert matches(data) == {}
