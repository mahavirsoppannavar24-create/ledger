"""Adjustment envelope and canonical decomposition (``ledger.engine.adjustments``)."""

from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from engine.evidence.evidence_kit import with_adjustments
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import PipelineOptions
from ledger.domain import (
    AdjustmentKind,
    CounterpartyRole,
    Direction,
    OpenItem,
    PaymentTerms,
    adjustment_sign,
)
from ledger.engine.adjustments import (
    check_adjustment_caps,
    decompose,
    envelope,
    rule_cap_minor,
    signed_adjustment_total,
)
from ledger.engine.patterns import build_pattern_enumerator
from ledger.errors import RulesetError
from ledger.money import Money
from testkit.builders import counterparty, item, txn

ACME = counterparty("Acme Corp")
PAPER = counterparty("Paper Supply", role=CounterpartyRole.VENDOR)
TWO_TEN = PaymentTerms(discount_rate=Decimal("0.02"), discount_days=10, net_days=30)


def full(*items: OpenItem) -> list[tuple[OpenItem, Money]]:
    return [(i, i.open_amount) for i in items]


def assert_identity(items: list[tuple[OpenItem, Money]], t, adjustments) -> None:  # type: ignore[no-untyped-def]
    direction = Direction.of_amount(t.amount)
    allocated = sum(m.minor for _, m in items)
    assert allocated == abs(t.amount.minor) + signed_adjustment_total(adjustments, direction)


# --------------------------------------------------------------------------------------------
# Envelope
# --------------------------------------------------------------------------------------------


def test_envelope_receivable_processor_deposit(ruleset: Ruleset) -> None:
    env = envelope(txn("1000.00", "STRIPE TRANSFER ACME"), ruleset)
    assert [(r.rule.id, r.sign, r.cap_minor) for r in env.rules] == [
        ("card-processor-fee", 1, 4000),  # min(250.00, 4% of 1000.00)
        ("early-payment-discount", 1, 5000),  # min(5000.00, 5%)
        ("short-pay-writeoff", 1, 500),  # min(5.00, 1%)
        ("overpayment-credit", -1, 10000),  # min(500.00, 10%)
    ]
    assert (env.plus_minor, env.minus_minor) == (5000, 10000)


def test_envelope_respects_description_regex_and_direction(ruleset: Ruleset) -> None:
    plain = envelope(txn("1000.00", "ACH CREDIT ACME"), ruleset)
    assert "card-processor-fee" not in {r.rule.id for r in plain.rules}
    wire_out = envelope(txn("-1000.00", "WIRE OUT PAPER SUPPLY"), ruleset)
    assert [(r.rule.id, r.sign) for r in wire_out.rules] == [
        ("wire-fee-out", -1),
        ("early-payment-discount", 1),
        ("overpayment-credit", -1),
    ]
    assert (wire_out.plus_minor, wire_out.minus_minor) == (5000, 10000)


def test_rules_without_a_cap_for_the_currency_do_not_apply(ruleset: Ruleset) -> None:
    env = envelope(txn("10000", "STRIPE TRANSFER", currency="JPY"), ruleset)
    assert env == (0, 0, ())


def test_caps_in_exponent_zero_and_three_currencies(ruleset: Ruleset) -> None:
    rs = with_adjustments(
        ruleset,
        [
            {
                "id": "over",
                "kind": "overpayment",
                "label": "Overpayment",
                "directions": ["receivable", "payable"],
                "max_abs": {"JPY": Decimal("500"), "KWD": Decimal("1.250")},
                "penalty_millibits": 1000,
            }
        ],
    )
    jpy = envelope(txn("10000", "DEPOSIT", currency="JPY"), rs)
    kwd = envelope(txn("12.000", "DEPOSIT", currency="KWD"), rs)
    assert (jpy.minus_minor, kwd.minus_minor) == (500, 1250)
    t = txn("10400", "DEPOSIT", currency="JPY")
    inv = item(ACME, "10000", currency="JPY")
    adjustments = decompose(full(inv), t, rs)
    assert adjustments is not None
    assert adjustments[0].amount == Money(400, "JPY")
    assert decompose(full(inv), txn("10501", "DEPOSIT", currency="JPY"), rs) is None


def test_cap_finer_than_currency_is_a_ruleset_error(ruleset: Ruleset) -> None:
    rs = with_adjustments(
        ruleset,
        [
            {
                "id": "bad-yen",
                "kind": "overpayment",
                "label": "x",
                "directions": ["receivable"],
                "max_abs": {"JPY": Decimal("0.5")},
                "penalty_millibits": 1,
            }
        ],
    )
    with pytest.raises(RulesetError, match=r"adjustments\.bad-yen\.max_abs\.JPY"):
        check_adjustment_caps(rs)
    with pytest.raises(RulesetError):
        build_pattern_enumerator(rs, PipelineOptions())


def test_rate_cap_rounds_down(ruleset: Ruleset) -> None:
    rule = ruleset.adjustment_rule("card-processor-fee")
    # 4% of 970.90 = 38.836 -> 38.83
    assert rule_cap_minor(rule, txn("970.90", "STRIPE"), ruleset) == 3883


# --------------------------------------------------------------------------------------------
# Decomposition, hand-computed
# --------------------------------------------------------------------------------------------


def test_exact_amount_needs_no_adjustment(ruleset: Ruleset) -> None:
    inv = item(ACME, "1000.00")
    assert decompose(full(inv), txn("1000.00", "ACH"), ruleset) == ()


def test_receivable_early_payment_discount_single_item(ruleset: Ruleset) -> None:
    inv = item(ACME, "1000.00", issued=-5, terms=TWO_TEN)
    t = txn("980.00", "ACH CREDIT ACME")
    (adj,) = decompose(full(inv), t, ruleset) or ()
    assert adj.kind is AdjustmentKind.EARLY_PAYMENT_DISCOUNT
    assert adj.amount == Money(2000, "USD")
    assert adj.item_id == inv.item_id
    assert adj.rule_id == f"{ruleset.ruleset_id}/early-payment-discount"
    assert adj.label == ruleset.adjustment_rule("early-payment-discount").label
    assert_identity(full(inv), t, (adj,))


def test_discount_after_discount_period_is_not_a_discount(ruleset: Ruleset) -> None:
    inv = item(ACME, "1000.00", issued=-5, terms=TWO_TEN)
    # issue -5 + 10 discount days + 3 grace = day 8; booked day 9 is too late, and the
    # 20.00 difference exceeds the write-off cap.
    assert decompose(full(inv), txn("980.00", "ACH", booked=9), ruleset) is None
    on_time = decompose(full(inv), txn("980.00", "ACH", booked=8), ruleset)
    assert on_time is not None and on_time[0].kind is AdjustmentKind.EARLY_PAYMENT_DISCOUNT


def test_discount_over_several_items_rounds_per_item(ruleset: Ruleset) -> None:
    a = item(ACME, "333.33", doc_number="A-1", issued=-2, terms=TWO_TEN)
    b = item(ACME, "333.33", doc_number="A-2", issued=-2, terms=TWO_TEN)
    # 2% of 333.33 = 6.6666 -> 6.67 (half_up) per item, 13.34 in total.
    exact = txn("653.32", "ACH")
    (adj,) = decompose(full(a, b), exact, ruleset) or ()
    assert adj.kind is AdjustmentKind.EARLY_PAYMENT_DISCOUNT
    assert adj.amount == Money(1334, "USD") and adj.item_id is None
    within_tolerance = decompose(full(a, b), txn("653.33", "ACH"), ruleset)
    assert within_tolerance is not None
    assert within_tolerance[0].amount == Money(1333, "USD")  # |D|, never the expected value
    assert decompose(full(a, b), txn("653.34", "ACH"), ruleset) is None  # 2 cents off


def test_discount_requires_terms_on_every_item(ruleset: Ruleset) -> None:
    a = item(ACME, "500.00", doc_number="A-1", terms=TWO_TEN)
    b = item(ACME, "500.00", doc_number="A-2")
    assert decompose(full(a, b), txn("980.00", "ACH", booked=-25), ruleset) is None


def test_discount_never_explains_a_part_payment(ruleset: Ruleset) -> None:
    inv = item(ACME, "1000.00", issued=-5, terms=TWO_TEN)
    pair = [(inv, Money(99000, "USD"))]
    # D = 990.00 - 980.00 = 10.00 ; the discount rule must refuse a non-settling allocation.
    result = decompose(pair, txn("980.00", "ACH"), ruleset)
    assert result is None or result[0].kind is not AdjustmentKind.EARLY_PAYMENT_DISCOUNT


def test_receivable_processor_fee(ruleset: Ruleset) -> None:
    inv = item(ACME, "1000.00")
    t = txn("970.90", "STRIPE TRANSFER")
    (adj,) = decompose(full(inv), t, ruleset) or ()
    assert (adj.kind, adj.rule_id.rsplit("/", 1)[1]) == (
        AdjustmentKind.BANK_FEE,
        "card-processor-fee",
    )
    assert adj.amount == Money(2910, "USD") and adj.item_id is None
    assert_identity(full(inv), t, (adj,))
    # Same difference without a processor in the description: no fee rule applies.
    assert decompose(full(inv), txn("970.90", "ACH CREDIT"), ruleset) is None


def test_receivable_short_pay_writeoff(ruleset: Ruleset) -> None:
    inv = item(ACME, "1000.00")
    t = txn("996.00", "DEPOSIT")
    (adj,) = decompose(full(inv), t, ruleset) or ()
    assert adj.kind is AdjustmentKind.SHORT_PAY_WRITEOFF and adj.amount == Money(400, "USD")
    assert decompose(full(inv), txn("994.99", "DEPOSIT"), ruleset) is None  # above 5.00 cap


def test_receivable_overpayment(ruleset: Ruleset) -> None:
    inv = item(ACME, "1000.00")
    t = txn("1050.00", "DEPOSIT")
    (adj,) = decompose(full(inv), t, ruleset) or ()
    assert adj.kind is AdjustmentKind.OVERPAYMENT and adj.amount == Money(5000, "USD")
    assert_identity(full(inv), t, (adj,))
    assert decompose(full(inv), txn("1600.00", "DEPOSIT"), ruleset) is None  # cap 10% / 500


def test_payable_fee_on_top_preferred_over_overpayment(ruleset: Ruleset) -> None:
    bill = item(PAPER, "1000.00")
    t = txn("-1025.00", "WIRE OUT PAPER SUPPLY")
    (adj,) = decompose(full(bill), t, ruleset) or ()
    assert (adj.kind, adj.rule_id.rsplit("/", 1)[1]) == (AdjustmentKind.BANK_FEE, "wire-fee-out")
    assert adjustment_sign(adj.kind, Direction.PAYABLE) == -1
    assert_identity(full(bill), t, (adj,))
    plain = decompose(full(bill), txn("-1025.00", "BILL PAY PAPER"), ruleset)
    assert plain is not None and plain[0].kind is AdjustmentKind.OVERPAYMENT


def test_payable_short_payment_is_only_a_discount(ruleset: Ruleset) -> None:
    bill = item(PAPER, "1000.00")
    assert decompose(full(bill), txn("-999.00", "BILL PAY"), ruleset) is None  # no write-off
    discounted = item(PAPER, "1000.00", doc_number="B-9", issued=-3, terms=TWO_TEN)
    (adj,) = decompose(full(discounted), txn("-980.00", "BILL PAY"), ruleset) or ()
    assert adj.kind is AdjustmentKind.EARLY_PAYMENT_DISCOUNT
    assert_identity(full(discounted), txn("-980.00", "BILL PAY"), (adj,))


# --------------------------------------------------------------------------------------------
# Decomposition, property
# --------------------------------------------------------------------------------------------


@given(
    amounts=st.lists(st.integers(100, 200_000), min_size=1, max_size=4),
    delta=st.integers(-20_000, 20_000),
    outflow=st.booleans(),
    description=st.sampled_from(["ACH CREDIT", "STRIPE TRANSFER", "WIRE IN", "WIRE OUT"]),
    with_terms=st.booleans(),
    booked=st.integers(-40, 40),
)
def test_decomposition_always_balances_and_respects_rules(  # type: ignore[no-untyped-def]
    ruleset: Ruleset, *, amounts, delta, outflow, description, with_terms, booked
) -> None:
    party = PAPER if outflow else ACME
    items = [
        item(
            party,
            Decimal(a).scaleb(-2),
            doc_number=f"D-{n}",
            issued=-10,
            terms=TWO_TEN if with_terms else None,
        )
        for n, a in enumerate(amounts)
    ]
    magnitude = sum(amounts) - delta
    if magnitude <= 0:
        return
    signed = -magnitude if outflow else magnitude
    t = txn(Decimal(signed).scaleb(-2), description, booked=booked)
    pairs = full(*items)
    result = decompose(pairs, t, ruleset)
    if delta == 0:
        assert result == ()
        return
    if result is None:
        return
    (adj,) = result
    direction = Direction.of_amount(t.amount)
    assert_identity(pairs, t, result)
    rule = ruleset.adjustment_rule(adj.rule_id.rsplit("/", 1)[1])
    assert rule.kind is adj.kind and direction in rule.directions
    cap = rule_cap_minor(rule, t, ruleset)
    assert cap is not None and adj.amount.minor <= cap
    assert adj.amount.minor == abs(delta)
