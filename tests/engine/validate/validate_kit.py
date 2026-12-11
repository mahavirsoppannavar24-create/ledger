"""Hand-built valid proposals for validator tests.

The scenario is small enough to check by hand. Proposals are assembled term by term with the
rule set's public weight functions; the amount evidence is counted here directly from the item
list (not through any engine code), so the tests exercise the validator against an independent
computation.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal

from ledger.canonical import content_id
from ledger.config.ruleset import Ruleset
from ledger.domain import (
    Adjustment,
    Allocation,
    BankTransaction,
    CounterpartyRole,
    Direction,
    EngineInput,
    Explanation,
    OpenItem,
    PatternKind,
    PaymentTerms,
    Proposal,
    ScoreTerm,
)
from ledger.money import Money
from testkit.builders import counterparty, engine_input, item, money, txn

LARGE_MARGIN = 50_000


@dataclass(frozen=True)
class Scenario:
    ruleset: Ruleset
    engine_input: EngineInput
    proposals: tuple[Proposal, ...]
    txns: dict[str, BankTransaction]
    items: dict[str, OpenItem]

    def proposal(self, txn_key: str) -> Proposal:
        txn_id = self.txns[txn_key].txn_id
        return next(p for p in self.proposals if p.txn_id == txn_id)


def date_level(booked: date, it: OpenItem, ruleset: Ruleset) -> str:
    rules = ruleset.candidates
    due = it.due_date or it.issue_date + timedelta(days=rules.default_net_days)
    if booked < it.issue_date:
        return "before_issue"
    late = (booked - due).days
    if late <= 0:
        return "within_terms"
    if late <= rules.late_short_days:
        return "late_short"
    if late <= rules.late_long_days:
        return "late_long"
    return "late_beyond"


def amount_term(
    ruleset: Ruleset,
    data: EngineInput,
    bank: BankTransaction,
    allocations: tuple[Allocation, ...],
    *,
    adjustments: tuple[Adjustment, ...],
    window: int,
) -> ScoreTerm:
    direction = Direction.of_amount(bank.amount)
    partial = [a for a in allocations if not a.settles_item]
    if partial:
        it = next(i for i in data.items if i.item_id == partial[0].item_id)
        ratio, rest = divmod(it.open_amount.minor, partial[0].amount.minor)
        level = (
            "partial_equal_installment"
            if rest == 0 and 2 <= ratio <= ruleset.patterns.max_installments
            else "partial_other"
        )
        return ScoreTerm("amount", level, ruleset.weight("amount", level), "test")
    level = "within_rule" if adjustments else "exact"
    if len(allocations) > 1:
        cap = ruleset.level("amount", level)
        return ScoreTerm(
            "amount", level, ruleset.weight_with_u("amount", level, cap.u), "test: u at cap"
        )
    population = [
        i.open_amount.minor
        for i in data.items
        if i.direction is direction
        and i.open_amount.currency == bank.amount.currency
        and i.open_amount.minor > 0
    ]
    magnitude = abs(bank.amount.minor)
    count = sum(1 for a in population if magnitude - window <= a <= magnitude + window)
    u = Decimal(count + 1) / Decimal(len(population) + 1)
    return ScoreTerm("amount", level, ruleset.weight_with_u("amount", level, u), "test")


def build_proposal(
    ruleset: Ruleset,
    data: EngineInput,
    bank: BankTransaction,
    kind: PatternKind,
    allocations: tuple[Allocation, ...],
    *,
    adjustments: tuple[Adjustment, ...] = (),
    window: int = 0,
    reference_level: str = "doc_number_exact",
    entity_level: str = "alias_exact",
    margin: int = LARGE_MARGIN,
) -> Proposal:
    items = {i.item_id: i for i in data.items}
    terms: list[ScoreTerm] = [
        ScoreTerm("prior", "prior", ruleset.prior_millibits, "test"),
        amount_term(ruleset, data, bank, allocations, adjustments=adjustments, window=window),
    ]
    for allocation in allocations:
        it = items[allocation.item_id]
        terms.append(
            ScoreTerm(
                "reference",
                reference_level,
                ruleset.weight("reference", reference_level),
                "test",
                it.item_id,
            )
        )
        level = date_level(bank.booked_date, it, ruleset)
        terms.append(ScoreTerm("date", level, ruleset.weight("date", level), "test", it.item_id))
        terms.append(ScoreTerm("memo", "none", ruleset.weight("memo", "none"), "test", it.item_id))
    terms.append(
        ScoreTerm(
            "entity",
            entity_level,
            ruleset.weight("entity", entity_level),
            "test",
            allocations[0].item_id,
        )
    )
    k = len(allocations)
    terms.append(ScoreTerm("group_size", f"size_{k}", ruleset.group_size_penalty_millibits(k), "t"))
    for adj in adjustments:
        rule = ruleset.adjustment_rule(adj.rule_id.rsplit("/", 1)[1])
        terms.append(
            ScoreTerm("adjustment", adj.kind.value, -rule.penalty_millibits, "test", adj.item_id)
        )
    score = sum(t.weight_millibits for t in terms)
    return Proposal(
        proposal_id=content_id("prop", bank.txn_id, allocations, adjustments),
        txn_id=bank.txn_id,
        txn_version=bank.version,
        txn_amount=bank.amount,
        kind=kind,
        allocations=allocations,
        adjustments=adjustments,
        score_millibits=score,
        margin_millibits=margin,
        explanation=Explanation(
            headline="test", terms=tuple(terms), score_millibits=score, margin_millibits=margin
        ),
    )


def full(it: OpenItem) -> Allocation:
    return Allocation(it.item_id, it.version, it.open_amount, settles_item=True)


def adjustment(ruleset: Ruleset, rule: str, amount: str, item_id: str | None = None) -> Adjustment:
    r = ruleset.adjustment_rule(rule)
    return Adjustment(r.kind, ruleset.qualified_rule_id(rule), money(amount), r.label, item_id)


def scenario(ruleset: Ruleset) -> Scenario:
    """Six transactions, each with a valid hand-built proposal except ``spare`` (unproposed)."""
    customer = counterparty("Cedar Ridge Builders LLC")
    vendor = counterparty("Granite Paving Co", role=CounterpartyRole.VENDOR)
    items = {
        "inv1": item(customer, "1200.00", doc_number="INV-1001", issued=-30),
        "inv2": item(customer, "800.00", doc_number="INV-2002", issued=-20),
        "inv3": item(customer, "450.00", doc_number="INV-3003", issued=-20),
        "disc": item(
            customer,
            "1000.00",
            doc_number="INV-4004",
            issued=-5,
            terms=PaymentTerms(Decimal("0.02"), 10, 30),
        ),
        "fee": item(customer, "2000.00", doc_number="INV-5005", issued=-15),
        "inst": item(customer, "1500.00", doc_number="INV-6006", issued=-40),
        "bill": item(vendor, "300.00", doc_number="GP-77", issued=-10),
    }
    txns = {
        "exact": txn("1200.00", "ACH CREDIT CEDAR RIDGE BUILDERS INV-1001"),
        "lumped": txn("1250.00", "ACH CREDIT CEDAR RIDGE BUILDERS INV-2002 INV-3003"),
        "disc": txn("980.00", "ACH CREDIT CEDAR RIDGE BUILDERS INV-4004"),
        "fee": txn("1940.00", "STRIPE TRANSFER CEDAR RIDGE BUILDERS INV-5005"),
        "inst": txn("750.00", "ACH CREDIT CEDAR RIDGE BUILDERS INV-6006"),
        "bill": txn("-300.00", "BILL PAY GRANITE PAVING GP-77"),
        "spare": txn("300.00", "ACH CREDIT CEDAR RIDGE BUILDERS", booked=2),
    }
    data = engine_input(list(txns.values()), list(items.values()), [customer, vendor])
    proposals = (
        build_proposal(
            ruleset, data, txns["exact"], PatternKind.ONE_TO_ONE, (full(items["inv1"]),)
        ),
        build_proposal(
            ruleset,
            data,
            txns["lumped"],
            PatternKind.ONE_TO_MANY,
            tuple(sorted((full(items["inv2"]), full(items["inv3"])), key=lambda a: a.item_id)),
        ),
        build_proposal(
            ruleset,
            data,
            txns["disc"],
            PatternKind.ONE_TO_ONE,
            (full(items["disc"]),),
            adjustments=(
                adjustment(ruleset, "early-payment-discount", "20.00", items["disc"].item_id),
            ),
            window=4900,  # min(5000.00 USD, floor(5% of 980.00)) in minor units
        ),
        build_proposal(
            ruleset,
            data,
            txns["fee"],
            PatternKind.ONE_TO_ONE,
            (full(items["fee"]),),
            adjustments=(adjustment(ruleset, "card-processor-fee", "60.00"),),
            window=7760,  # min(250.00 USD, floor(4% of 1940.00))
        ),
        build_proposal(
            ruleset,
            data,
            txns["inst"],
            PatternKind.PARTIAL,
            (
                Allocation(
                    items["inst"].item_id,
                    items["inst"].version,
                    money("750.00"),
                    settles_item=False,
                ),
            ),
        ),
        build_proposal(ruleset, data, txns["bill"], PatternKind.ONE_TO_ONE, (full(items["bill"]),)),
    )
    return Scenario(ruleset, data, proposals, txns, items)


def replace_proposal(proposals: tuple[Proposal, ...], new: Proposal) -> tuple[Proposal, ...]:
    return tuple(new if p.txn_id == new.txn_id else p for p in proposals)


def rescored(p: Proposal, terms: tuple[ScoreTerm, ...]) -> Proposal:
    """Proposal with new terms and a score kept equal to their sum."""
    score = sum(t.weight_millibits for t in terms)
    return replace(
        p,
        score_millibits=score,
        explanation=replace(p.explanation, terms=terms, score_millibits=score),
    )


def in_currency(amount: Money, currency: str) -> Money:
    return Money(amount.minor, currency)
