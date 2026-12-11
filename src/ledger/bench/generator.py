"""Seeded synthetic reconciliation scenarios with ground truth.

``generate(config, seed)`` builds an ``EngineInput`` (bank transactions, open receivables and
payables, counterparties) and, for every transaction, the true explanation: the items it pays,
the amount allocated to each, and the adjustment that closes the balance identity

    sum(allocations) = |bank amount| + sign(kind, direction) * adjustment

(``ledger.domain.adjustment_sign``), or "noise" for transactions unrelated to any item.

Determinism: all randomness comes from ``numpy.random.Generator(numpy.random.PCG64(seed))`` and
only integer draws are used (``integers``, ``permutation``), so amounts never pass through a binary
float and no draw depends on floating-point behaviour of the CPU. NumPy guarantees ``Generator``
streams only for the same NumPy build (its random compatibility policy), so a dataset records the
NumPy version next to the generator version and seed; with the project's pinned NumPy the same
seed and configuration produce the same dataset.

Difficulty knobs follow what makes real reconciliation hard: name variants and ACH truncation,
missing and mistyped references, consolidated (lumped) payments, installments, processor fees
netted from deposits, early-payment discounts, small short payments, overpayments, rent rolls
where many charges have the same amount, duplicate items, unrelated bank activity and payment
lags. Party names are composed from neutral word lists; they do not refer to real businesses.

Adjustment sizes are bounded by the limits in the configuration, whose defaults equal the caps
of the example rule set, so ground truth is always explainable under that policy; a behaviour
whose adjustment would exceed a limit falls back to an exact payment (counted in
``SyntheticDataset.fallbacks``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Final

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ledger.canonical import content_id, digest
from ledger.domain import (
    AdjustmentKind,
    BankTransaction,
    Counterparty,
    CounterpartyRole,
    Direction,
    EngineInput,
    ItemKind,
    OpenItem,
    PaymentTerms,
    SourceRef,
    SourceSystem,
    TxnStatus,
    adjustment_sign,
)
from ledger.money import DEFAULT_REGISTRY, Money

DATASET_LABEL: Final = "SYNTHETIC"
# Bump when the same (config, seed) would produce a different dataset.
GENERATOR_VERSION: Final = "1"

_ACCOUNT: Final = "acct_synthetic_operating"
_SCOPE: Final = "synthetic"

# ============================================================================================
# Configuration
# ============================================================================================

NonNeg = Annotated[int, Field(ge=0)]
Permille = Annotated[int, Field(ge=0, le=1000)]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class LagBucket(_Frozen):
    """Payment lag after the due date basis, uniform in ``[min_days, max_days]``."""

    min_days: NonNeg
    max_days: NonNeg
    weight: NonNeg

    @model_validator(mode="after")
    def _ordered(self) -> LagBucket:
        if self.min_days > self.max_days:
            raise ValueError("lag bucket min_days exceeds max_days")
        return self


class BehaviourMix(_Frozen):
    """Relative integer weights of how a paid item is settled."""

    exact: NonNeg = 520
    lumped: NonNeg = 120  # one payment settles several items of one party
    installments: NonNeg = 70  # one item settled by several payments
    processor_fee: NonNeg = 70  # receivable: card processor fee netted; payable: wire fee on top
    early_discount: NonNeg = 70
    short_pay: NonNeg = 50  # receivable only
    overpayment: NonNeg = 40  # receivable only

    @model_validator(mode="after")
    def _some(self) -> BehaviourMix:
        if sum(self.weights().values()) == 0:
            raise ValueError("behaviour weights must not all be zero")
        return self

    def weights(self) -> dict[str, int]:
        return {
            "exact": self.exact,
            "lumped": self.lumped,
            "installments": self.installments,
            "processor_fee": self.processor_fee,
            "early_discount": self.early_discount,
            "short_pay": self.short_pay,
            "overpayment": self.overpayment,
        }


class AdjustmentLimits(_Frozen):
    """Upper bounds for generated adjustments (defaults equal the example rule set's caps).

    Each bound is ``min(cap_minor, cap_permille / 1000 * |bank amount|)``.
    """

    processor_fee_cap_minor: NonNeg = 25_000
    processor_fee_cap_permille: Permille = 40
    wire_fee_cap_minor: NonNeg = 5_000
    short_pay_cap_minor: NonNeg = 500
    short_pay_cap_permille: Permille = 10
    overpayment_cap_minor: NonNeg = 50_000
    overpayment_cap_permille: Permille = 100
    discount_cap_minor: NonNeg = 500_000
    discount_cap_permille: Permille = 50


class ScenarioConfig(_Frozen):
    currency: str = "USD"
    start_date: date = date(2026, 1, 5)
    period_days: Annotated[int, Field(ge=1)] = 90  # items are issued across this many days
    customers: NonNeg = 40
    vendors: NonNeg = 12
    invoices_per_customer: NonNeg = 6
    bills_per_vendor: NonNeg = 6
    rent_roll_tenants: NonNeg = 0  # tenants charged the same rent every period
    rent_periods: Annotated[int, Field(ge=1)] = 2
    rent_amount_minor: Annotated[int, Field(gt=0)] = 145_000
    amount_min_minor: Annotated[int, Field(gt=0)] = 5_000
    amount_max_minor: Annotated[int, Field(gt=0)] = 2_000_000
    round_amount_permille: Permille = 350  # amounts rounded to whole major units
    unpaid_permille: Permille = 150  # items left open and unpaid (distractors)
    behaviours: BehaviourMix = BehaviourMix()
    lump_size_min: Annotated[int, Field(ge=2, le=16)] = 2
    lump_size_max: Annotated[int, Field(ge=2, le=16)] = 6
    installments_max: Annotated[int, Field(ge=2, le=12)] = 4
    installment_spacing_days: Annotated[int, Field(ge=1)] = 30
    processor_fee_bps: NonNeg = 290  # basis points of the gross amount
    processor_fee_fixed_minor: NonNeg = 30
    wire_fee_minor: NonNeg = 2_500
    discount_rate_bps: Annotated[int, Field(gt=0, lt=10_000)] = 200
    discount_days: Annotated[int, Field(ge=0)] = 10
    net_days: Annotated[int, Field(ge=0)] = 30
    short_pay_max_minor: Annotated[int, Field(gt=0)] = 500
    overpayment_max_permille: Annotated[int, Field(gt=0, le=1000)] = 50
    missing_reference_permille: Permille = 300
    typo_reference_permille: Permille = 60
    name_variant_permille: Permille = 300
    truncated_name_permille: Permille = 150
    structured_payer_permille: Permille = 0  # share of txns that carry a structured payer name
    duplicate_item_permille: Permille = 20
    noise_transactions: NonNeg = 20
    lag_buckets: tuple[LagBucket, ...] = (
        LagBucket(min_days=0, max_days=10, weight=600),
        LagBucket(min_days=11, max_days=40, weight=300),
        LagBucket(min_days=41, max_days=120, weight=100),
    )
    limits: AdjustmentLimits = AdjustmentLimits()

    @model_validator(mode="after")
    def _consistent(self) -> ScenarioConfig:
        if self.currency not in DEFAULT_REGISTRY:
            raise ValueError(f"currency {self.currency!r} is not an ISO 4217 code known to ledger")
        if self.amount_min_minor > self.amount_max_minor:
            raise ValueError("amount_min_minor exceeds amount_max_minor")
        if self.lump_size_min > self.lump_size_max:
            raise ValueError("lump_size_min exceeds lump_size_max")
        if not self.lag_buckets or sum(b.weight for b in self.lag_buckets) == 0:
            raise ValueError("lag_buckets needs at least one bucket with positive weight")
        parties = self.customers + self.vendors + self.rent_roll_tenants
        if parties > NAME_CAPACITY:
            raise ValueError(f"at most {NAME_CAPACITY} parties have distinct generated names")
        return self


# ============================================================================================
# Output records
# ============================================================================================


class Behaviour(StrEnum):
    EXACT = "exact"
    LUMPED = "lumped"
    INSTALLMENT = "installment"
    PROCESSOR_FEE = "processor_fee"
    WIRE_FEE = "wire_fee"
    EARLY_DISCOUNT = "early_discount"
    SHORT_PAY = "short_pay"
    OVERPAYMENT = "overpayment"
    RENT = "rent"
    NOISE = "noise"


@dataclass(frozen=True, slots=True)
class TruthAllocation:
    item_id: str
    amount_minor: int


@dataclass(frozen=True, slots=True)
class TruthAdjustment:
    kind: AdjustmentKind
    amount_minor: int


@dataclass(frozen=True, slots=True)
class TruthEntry:
    """Ground truth for one bank transaction. Noise has no allocations."""

    txn_id: str
    behaviour: Behaviour
    allocations: tuple[TruthAllocation, ...]  # sorted by item_id
    adjustment: TruthAdjustment | None
    reference_shown: str  # "exact", "typo", "missing" or "none" (noise)
    name_shown: str  # "canonical", "variant", "truncated" or "none"

    @property
    def is_noise(self) -> bool:
        return not self.allocations

    def allocation_set(self) -> frozenset[tuple[str, int]] | None:
        if not self.allocations:
            return None
        return frozenset((a.item_id, a.amount_minor) for a in self.allocations)


@dataclass(frozen=True, slots=True)
class SyntheticDataset:
    label: str  # always DATASET_LABEL
    generator_version: str
    numpy_version: str  # Generator streams are only guaranteed within one NumPy version
    seed: int
    config: Mapping[str, Any]  # ScenarioConfig.model_dump(mode="json")
    engine_input: EngineInput
    truth: tuple[TruthEntry, ...]  # sorted by txn_id, one per transaction
    duplicate_item_ids: tuple[str, ...]  # generated duplicates (never paid), sorted
    unpaid_item_ids: tuple[str, ...]  # items deliberately left unpaid, sorted
    fallbacks: Mapping[str, int] = field(default_factory=dict)  # behaviour -> fell back to exact

    @property
    def digest(self) -> str:
        return digest(self)

    def truth_by_txn(self) -> dict[str, TruthEntry]:
        return {t.txn_id: t for t in self.truth}

    def truth_sets(self) -> dict[str, frozenset[tuple[str, int]] | None]:
        return {t.txn_id: t.allocation_set() for t in self.truth}


# ============================================================================================
# Neutral names
# ============================================================================================

_FIRST: Final = (
    "Amber Arbor Aspen Birch Bluewater Cedar Cobalt Copper Crescent Elm Fern Granite Harbor "
    "Hollow Ironwood Juniper Lantern Maple Meadow Northgate Oak Orchard Pine Quarry River Sable "
    "Silver Slate Summit Timber Valley Willow"
).split()
_SECOND: Final = (
    "Bay Bridge Brook Crest Field Gate Grove Hill Lake Point Ridge Rock Stone View Wood Yard"
).split()
_CUSTOMER_TRADES: Final = (
    "Builders Supply Properties Services Logistics Studio Foods Partners Works Freight "
    "Interiors Analytics Outfitters Landscaping Plumbing Management"
).split()
_VENDOR_TRADES: Final = (
    "Electric Paving Lumber Concrete Roofing Hardware Printing Staffing Courier Fuel "
    "Equipment Glass Masonry Drywall Signage Rentals"
).split()
_SUFFIXES: Final = ("LLC", "Inc", "Co", "Ltd", "Group", "")
NAME_CAPACITY: Final = len(_FIRST) * len(_SECOND) * len(_CUSTOMER_TRADES)

_ABBREVIATIONS: Final[Mapping[str, str]] = {
    "BUILDERS": "BLDRS",
    "SUPPLY": "SUPPL",
    "PROPERTIES": "PROPS",
    "SERVICES": "SVCS",
    "LOGISTICS": "LOGIST",
    "PARTNERS": "PTNRS",
    "INTERIORS": "INTRS",
    "LANDSCAPING": "LNDSCP",
    "PLUMBING": "PLMBG",
    "MANAGEMENT": "MGMT",
    "EQUIPMENT": "EQUIP",
    "ELECTRIC": "ELEC",
    "HARDWARE": "HDWR",
    "CONCRETE": "CONCR",
    "ROOFING": "RFG",
    "STAFFING": "STAFF",
    "PRINTING": "PRTG",
    "MASONRY": "MSNRY",
    "RENTALS": "RNTLS",
}

_NOISE_DESCRIPTIONS_IN: Final = (
    "INTEREST PAYMENT",
    "TRANSFER FROM SAVINGS",
    "MERCHANT REFUND {word} MARKET",
    "DEPOSIT CORRECTION",
)
_NOISE_DESCRIPTIONS_OUT: Final = (
    "SERVICE CHARGE",
    "TRANSFER TO SAVINGS",
    "DEBIT CARD PURCHASE {word} MARKET",
    "PAYROLL BATCH {word}",
    "TAX PAYMENT EFTPS",
    "LOAN PAYMENT {word} LENDING",
)

# ============================================================================================
# Random source
# ============================================================================================


class _Rand:
    """Integer-only draws from a PCG64 stream."""

    def __init__(self, seed: int) -> None:
        self._g = np.random.Generator(np.random.PCG64(seed))

    def between(self, lo: int, hi: int) -> int:
        """Uniform integer in ``[lo, hi]`` (inclusive)."""
        if hi < lo:
            raise ValueError("empty range")
        return int(self._g.integers(lo, hi + 1))

    def chance(self, permille: int) -> bool:
        return int(self._g.integers(0, 1000)) < permille

    def pick[T](self, options: Sequence[T]) -> T:
        return options[int(self._g.integers(0, len(options)))]

    def weighted(self, weights: Sequence[int]) -> int:
        total = sum(weights)
        draw = int(self._g.integers(0, total))
        for index, weight in enumerate(weights):
            if draw < weight:
                return index
            draw -= weight
        raise AssertionError("unreachable: draw below total weight")

    def permutation(self, n: int) -> list[int]:
        return [int(x) for x in self._g.permutation(n)]


# ============================================================================================
# Generation
# ============================================================================================


@dataclass
class _Party:
    counterparty: Counterparty
    canonical_upper: str
    variant: str
    truncated: str
    code: str  # short letter code for document numbers
    direction: Direction


@dataclass
class _Builder:
    config: ScenarioConfig
    rand: _Rand
    exponent: int
    txns: list[BankTransaction] = field(default_factory=list)
    truth: list[TruthEntry] = field(default_factory=list)
    items: list[OpenItem] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    unpaid: list[str] = field(default_factory=list)
    fallbacks: dict[str, int] = field(default_factory=dict)
    item_seq: int = 0
    txn_seq: int = 0

    # -- records ----------------------------------------------------------------------------

    def money(self, minor: int) -> Money:
        return Money(minor, self.config.currency)

    def new_item(
        self,
        party: _Party,
        *,
        kind: ItemKind,
        amount: int,
        issue: date,
        doc_number: str,
        terms: PaymentTerms | None = None,
        references: tuple[str, ...] = (),
        due_days: int | None = None,
    ) -> OpenItem:
        self.item_seq += 1
        ext = f"{self.item_seq:07d}"
        record = OpenItem(
            item_id=content_id("item", _SCOPE, ext),
            source=SourceRef(SourceSystem.FILE, _SCOPE, kind.value, ext),
            kind=kind,
            direction=party.direction,
            counterparty_id=party.counterparty.counterparty_id,
            issue_date=issue,
            total=self.money(amount),
            open_amount=self.money(amount),
            version="",
            doc_number=doc_number,
            due_date=issue + timedelta(days=self.config.net_days if due_days is None else due_days),
            terms=terms,
            references=references,
        )
        record = replace(record, version=digest(record)[:16])
        self.items.append(record)
        return record

    def new_txn(
        self,
        *,
        signed_minor: int,
        booked: date,
        description: str,
        counterparty_name: str | None,
        truth: tuple[TruthAllocation, ...],
        behaviour: Behaviour,
        adjustment: TruthAdjustment | None,
        reference_shown: str,
        name_shown: str,
    ) -> None:
        self.txn_seq += 1
        ext = f"{self.txn_seq:07d}"
        record = BankTransaction(
            txn_id=content_id("txn", _ACCOUNT, ext),
            account_id=_ACCOUNT,
            source=SourceRef(SourceSystem.FILE, _ACCOUNT, "statement_line", ext),
            status=TxnStatus.POSTED,
            booked_date=booked,
            amount=self.money(signed_minor),
            description=description,
            version="",
            counterparty_name=counterparty_name,
        )
        record = replace(record, version=digest(record)[:16])
        self.txns.append(record)
        self.truth.append(
            TruthEntry(
                txn_id=record.txn_id,
                behaviour=behaviour,
                allocations=tuple(sorted(truth, key=lambda a: a.item_id)),
                adjustment=adjustment,
                reference_shown=reference_shown,
                name_shown=name_shown,
            )
        )

    # -- draws ------------------------------------------------------------------------------

    def amount(self) -> int:
        """Integer amount: a doubling bucket between min and max, then uniform within it."""
        lo, hi = self.config.amount_min_minor, self.config.amount_max_minor
        bounds = [lo]
        while bounds[-1] * 2 < hi:
            bounds.append(bounds[-1] * 2)
        bounds.append(hi)
        index = self.rand.between(0, len(bounds) - 2)
        value = self.rand.between(bounds[index], bounds[index + 1])
        unit = 10**self.exponent
        if self.rand.chance(self.config.round_amount_permille) and value >= unit:
            value = max(unit, (value // unit) * unit)
        return value

    def lag(self) -> int:
        buckets = self.config.lag_buckets
        bucket = buckets[self.rand.weighted([b.weight for b in buckets])]
        return self.rand.between(bucket.min_days, bucket.max_days)

    def payer_text(self, party: _Party) -> tuple[str, str]:
        if self.rand.chance(self.config.truncated_name_permille):
            return party.truncated, "truncated"
        if self.rand.chance(self.config.name_variant_permille):
            return party.variant, "variant"
        return party.canonical_upper, "canonical"

    def reference_text(self, doc_numbers: Sequence[str]) -> tuple[str, str]:
        if not doc_numbers or self.rand.chance(self.config.missing_reference_permille):
            return "", "missing"
        shown = list(doc_numbers)
        status = "exact"
        if self.rand.chance(self.config.typo_reference_permille):
            target = self.rand.between(0, len(shown) - 1)
            shown[target] = _typo(shown[target], self.rand)
            status = "typo"
        return " ".join(shown), status

    def fallback(self, behaviour: str) -> None:
        self.fallbacks[behaviour] = self.fallbacks.get(behaviour, 0) + 1


def _typo(doc_number: str, rand: _Rand) -> str:
    """Replace one digit with a different digit, or swap two adjacent distinct digits."""
    digits = [i for i, ch in enumerate(doc_number) if ch.isdigit()]
    if not digits:
        return doc_number + "X"
    chars = list(doc_number)
    swappable = [i for i in digits if i + 1 in digits and chars[i] != chars[i + 1]]
    if swappable and rand.chance(500):
        i = rand.pick(swappable)
        chars[i], chars[i + 1] = chars[i + 1], chars[i]
    else:
        i = rand.pick(digits)
        replacement = rand.pick([d for d in "0123456789" if d != chars[i]])
        chars[i] = replacement
    return "".join(chars)


def _cap(cap_minor: int, cap_permille: int | None, abs_amount: int) -> int:
    if cap_permille is None:
        return cap_minor
    return min(cap_minor, abs_amount * cap_permille // 1000)


def _parties(
    config: ScenarioConfig, rand: _Rand
) -> tuple[list[_Party], list[_Party], list[_Party]]:
    combos = rand.permutation(NAME_CAPACITY)
    out: list[list[_Party]] = [[], [], []]
    roles = (
        [(0, CounterpartyRole.CUSTOMER, Direction.RECEIVABLE)] * config.customers
        + [(1, CounterpartyRole.VENDOR, Direction.PAYABLE)] * config.vendors
        + [(2, CounterpartyRole.CUSTOMER, Direction.RECEIVABLE)] * config.rent_roll_tenants
    )
    for position, (bucket, role, direction) in enumerate(roles):
        combo = combos[position]
        first = _FIRST[combo // (len(_SECOND) * len(_CUSTOMER_TRADES))]
        second = _SECOND[(combo // len(_CUSTOMER_TRADES)) % len(_SECOND)]
        trades = _VENDOR_TRADES if role is CounterpartyRole.VENDOR else _CUSTOMER_TRADES
        trade = trades[combo % len(trades)]
        suffix = rand.pick(_SUFFIXES)
        # (first, second, trade index) is unique per position, so names are distinct.
        name = " ".join(part for part in (first, second, trade, suffix) if part)
        upper = name.upper()
        words = upper.split()
        core = [w for w in words if w.upper() not in {"LLC", "INC", "CO", "LTD", "GROUP"}]
        abbreviated = [_ABBREVIATIONS.get(w, w) for w in core]
        variant = " ".join(abbreviated) if abbreviated != core else " ".join(core[:1] + core[2:])
        if not variant or variant == upper:
            variant = " ".join(core)
        party = _Party(
            counterparty=Counterparty(
                counterparty_id=content_id("cp", _SCOPE, f"{position:06d}"),
                display_name=name,
                role=role,
                source=SourceRef(SourceSystem.FILE, _SCOPE, "party", f"{position:06d}"),
            ),
            canonical_upper=upper,
            variant=variant,
            truncated=upper[:16].rstrip(),
            code="".join(w[0] for w in core)[:3] or "PTY",
            direction=direction,
        )
        out[bucket].append(party)
    return out[0], out[1], out[2]


def generate(config: ScenarioConfig, seed: int) -> SyntheticDataset:
    """Generate a labelled synthetic dataset. Same (config, seed) -> identical dataset."""
    if seed < 0:
        raise ValueError("seed must be non-negative")
    rand = _Rand(seed)
    exponent = DEFAULT_REGISTRY.get(config.currency).exponent
    b = _Builder(config=config, rand=rand, exponent=exponent)
    customers, vendors, tenants = _parties(config, rand)

    doc_counter = 100_000
    for party in customers + vendors:
        drafts: list[OpenItem] = []
        per_party = (
            config.invoices_per_customer
            if party.direction is Direction.RECEIVABLE
            else config.bills_per_vendor
        )
        for _ in range(per_party):
            doc_counter += rand.between(1, 3)
            issue = config.start_date + timedelta(days=rand.between(0, config.period_days - 1))
            if party.direction is Direction.RECEIVABLE:
                doc = f"INV-{doc_counter}"
                kind = ItemKind.INVOICE
            else:
                doc = f"{party.code}-{rand.between(1000, 99999)}"
                kind = ItemKind.BILL
            drafts.append(
                b.new_item(party, kind=kind, amount=b.amount(), issue=issue, doc_number=doc)
            )
        drafts.sort(key=lambda i: (i.issue_date, i.item_id))
        _settle_party(b, party, drafts)

    _rent_roll(b, tenants)
    _noise(b)

    as_of = max(
        [t.booked_date for t in b.txns] + [i.issue_date for i in b.items] + [config.start_date]
    ) + timedelta(days=1)
    counterparties = tuple(p.counterparty for p in customers + vendors + tenants)
    engine_input = EngineInput(
        as_of=as_of,
        transactions=tuple(sorted(b.txns, key=lambda t: t.txn_id)),
        items=tuple(sorted(b.items, key=lambda i: i.item_id)),
        counterparties=tuple(sorted(counterparties, key=lambda c: c.counterparty_id)),
    )
    return SyntheticDataset(
        label=DATASET_LABEL,
        generator_version=GENERATOR_VERSION,
        numpy_version=np.__version__,
        seed=seed,
        config=config.model_dump(mode="json"),
        engine_input=engine_input,
        truth=tuple(sorted(b.truth, key=lambda t: t.txn_id)),
        duplicate_item_ids=tuple(sorted(b.duplicates)),
        unpaid_item_ids=tuple(sorted(b.unpaid)),
        fallbacks=dict(sorted(b.fallbacks.items())),
    )


# --------------------------------------------------------------------------------------------
# Behaviours
# --------------------------------------------------------------------------------------------

_RECEIVABLE_ONLY: Final = frozenset({"short_pay", "overpayment"})


def _settle_party(b: _Builder, party: _Party, drafts: list[OpenItem]) -> None:
    config, rand = b.config, b.rand
    mix = config.behaviours.weights()
    names = list(mix)
    pool = list(drafts)
    while pool:
        if rand.chance(config.unpaid_permille):
            item = pool.pop(0)
            b.unpaid.append(item.item_id)
            _maybe_duplicate(b, party, item)
            continue
        behaviour = names[rand.weighted([mix[n] for n in names])]
        if party.direction is Direction.PAYABLE and behaviour in _RECEIVABLE_ONLY:
            behaviour = "exact"
        if behaviour == "lumped" and len(pool) >= config.lump_size_min:
            size = rand.between(config.lump_size_min, min(config.lump_size_max, len(pool)))
            group, pool = pool[:size], pool[size:]
            _pay_lumped(b, party, group)
            for item in group:
                _maybe_duplicate(b, party, item)
            continue
        if behaviour == "lumped":
            b.fallback("lumped")
            behaviour = "exact"
        item = pool.pop(0)
        if behaviour == "early_discount":
            item = _with_discount_terms(b, item)
        _maybe_duplicate(b, party, item)
        _pay_single(b, party, item, behaviour)


def _with_discount_terms(b: _Builder, item: OpenItem) -> OpenItem:
    terms = PaymentTerms(
        discount_rate=Decimal(b.config.discount_rate_bps).scaleb(-4),
        discount_days=b.config.discount_days,
        net_days=b.config.net_days,
    )
    updated = replace(item, terms=terms, version="")
    updated = replace(updated, version=digest(updated)[:16])
    b.items[b.items.index(item)] = updated
    return updated


def _maybe_duplicate(b: _Builder, party: _Party, item: OpenItem) -> None:
    """A second copy of an item (same document number and amount, issued a few days later),
    as produced by double entry or re-imported bills. Duplicates are never paid."""
    if not b.rand.chance(b.config.duplicate_item_permille):
        return
    copy = b.new_item(
        party,
        kind=item.kind,
        amount=item.open_amount.minor,
        issue=item.issue_date + timedelta(days=b.rand.between(0, 3)),
        doc_number=item.doc_number or "",
        terms=item.terms,
        references=item.references,
    )
    b.duplicates.append(copy.item_id)


def _sign(direction: Direction) -> int:
    return 1 if direction is Direction.RECEIVABLE else -1


def _description(prefix: str, payer: str, ref_text: str) -> str:
    return " ".join(part for part in (prefix, payer, ref_text) if part)


def _default_prefix(b: _Builder, party: _Party) -> str:
    if party.direction is Direction.RECEIVABLE:
        return b.rand.pick(("ACH CREDIT", "ACH DEPOSIT", "ZELLE FROM", "REMOTE DEPOSIT"))
    return b.rand.pick(("ACH DEBIT", "BILL PAY", "ACH PMT"))


def _emit(
    b: _Builder,
    party: _Party,
    items: Sequence[OpenItem],
    *,
    abs_amount: int,
    booked: date,
    allocations: tuple[TruthAllocation, ...],
    behaviour: Behaviour,
    adjustment: TruthAdjustment | None,
    prefix: str | None = None,
) -> None:
    if adjustment is not None:
        # Ground truth must satisfy the balance identity exactly; this guards the generator.
        signed = adjustment_sign(adjustment.kind, party.direction) * adjustment.amount_minor
        if sum(a.amount_minor for a in allocations) != abs_amount + signed:
            raise AssertionError("generated truth violates the balance identity")
    elif sum(a.amount_minor for a in allocations) != abs_amount:
        raise AssertionError("generated truth violates the balance identity")
    payer, name_shown = b.payer_text(party)
    ref_text, ref_shown = b.reference_text([i.doc_number or "" for i in items])
    description = _description(prefix or _default_prefix(b, party), payer, ref_text)
    structured = payer if b.rand.chance(b.config.structured_payer_permille) else None
    b.new_txn(
        signed_minor=_sign(party.direction) * abs_amount,
        booked=booked,
        description=description,
        counterparty_name=structured,
        truth=allocations,
        behaviour=behaviour,
        adjustment=adjustment,
        reference_shown=ref_shown,
        name_shown=name_shown,
    )


def _pay_lumped(b: _Builder, party: _Party, group: Sequence[OpenItem]) -> None:
    total = sum(i.open_amount.minor for i in group)
    booked = max(i.issue_date for i in group) + timedelta(days=b.lag())
    _emit(
        b,
        party,
        group,
        abs_amount=total,
        booked=booked,
        allocations=tuple(TruthAllocation(i.item_id, i.open_amount.minor) for i in group),
        behaviour=Behaviour.LUMPED,
        adjustment=None,
    )


def _pay_single(b: _Builder, party: _Party, item: OpenItem, behaviour: str) -> None:
    config, limits = b.config, b.config.limits
    open_minor = item.open_amount.minor
    booked = item.issue_date + timedelta(days=b.lag())
    full = (TruthAllocation(item.item_id, open_minor),)
    receivable = party.direction is Direction.RECEIVABLE

    if behaviour == "installments":
        _pay_installments(b, party, item)
        return
    if behaviour == "processor_fee" and receivable:
        fee = (open_minor * config.processor_fee_bps + 5_000) // 10_000
        fee += config.processor_fee_fixed_minor
        net = open_minor - fee
        cap = _cap(limits.processor_fee_cap_minor, limits.processor_fee_cap_permille, net)
        if 0 < fee <= cap and net > 0:
            _emit(
                b,
                party,
                [item],
                abs_amount=net,
                booked=booked,
                allocations=full,
                behaviour=Behaviour.PROCESSOR_FEE,
                adjustment=TruthAdjustment(AdjustmentKind.BANK_FEE, fee),
                prefix=b.rand.pick(("STRIPE TRANSFER", "SQUARE INC", "PAYPAL TRANSFER")),
            )
            return
        b.fallback("processor_fee")
    elif behaviour == "processor_fee":
        fee = config.wire_fee_minor
        if 0 < fee <= limits.wire_fee_cap_minor:
            _emit(
                b,
                party,
                [item],
                abs_amount=open_minor + fee,
                booked=booked,
                allocations=full,
                behaviour=Behaviour.WIRE_FEE,
                adjustment=TruthAdjustment(AdjustmentKind.BANK_FEE, fee),
                prefix="WIRE OUT",
            )
            return
        b.fallback("processor_fee")
    elif behaviour == "early_discount":
        terms = item.terms
        if terms is not None and terms.discount_rate is not None:
            discount = item.open_amount.scale(terms.discount_rate, rounding="half_up").minor
            paid = open_minor - discount
            cap = _cap(limits.discount_cap_minor, limits.discount_cap_permille, paid)
            if 0 < discount <= cap:
                _emit(
                    b,
                    party,
                    [item],
                    abs_amount=paid,
                    booked=item.issue_date
                    + timedelta(days=b.rand.between(0, config.discount_days)),
                    allocations=full,
                    behaviour=Behaviour.EARLY_DISCOUNT,
                    adjustment=TruthAdjustment(AdjustmentKind.EARLY_PAYMENT_DISCOUNT, discount),
                )
                return
        b.fallback("early_discount")
    elif behaviour == "short_pay":
        short = b.rand.between(1, config.short_pay_max_minor)
        paid = open_minor - short
        cap = _cap(limits.short_pay_cap_minor, limits.short_pay_cap_permille, paid)
        if paid > 0 and short <= cap:
            _emit(
                b,
                party,
                [item],
                abs_amount=paid,
                booked=booked,
                allocations=full,
                behaviour=Behaviour.SHORT_PAY,
                adjustment=TruthAdjustment(AdjustmentKind.SHORT_PAY_WRITEOFF, short),
            )
            return
        b.fallback("short_pay")
    elif behaviour == "overpayment":
        over = max(1, open_minor * b.rand.between(1, config.overpayment_max_permille) // 1000)
        paid = open_minor + over
        cap = _cap(limits.overpayment_cap_minor, limits.overpayment_cap_permille, paid)
        if over <= cap:
            _emit(
                b,
                party,
                [item],
                abs_amount=paid,
                booked=booked,
                allocations=full,
                behaviour=Behaviour.OVERPAYMENT,
                adjustment=TruthAdjustment(AdjustmentKind.OVERPAYMENT, over),
            )
            return
        b.fallback("overpayment")
    _emit(
        b,
        party,
        [item],
        abs_amount=open_minor,
        booked=booked,
        allocations=full,
        behaviour=Behaviour.EXACT,
        adjustment=None,
    )


def _pay_installments(b: _Builder, party: _Party, item: OpenItem) -> None:
    open_minor = item.open_amount.minor
    count = b.rand.between(2, b.config.installments_max)
    if open_minor < count:
        b.fallback("installments")
        count = 1
    base = open_minor // count
    amounts = [base] * (count - 1) + [open_minor - base * (count - 1)]
    booked = item.issue_date + timedelta(days=b.lag())
    for amount in amounts:
        _emit(
            b,
            party,
            [item],
            abs_amount=amount,
            booked=booked,
            allocations=(TruthAllocation(item.item_id, amount),),
            behaviour=Behaviour.INSTALLMENT if count > 1 else Behaviour.EXACT,
            adjustment=None,
        )
        booked += timedelta(days=b.config.installment_spacing_days)


def _rent_roll(b: _Builder, tenants: Sequence[_Party]) -> None:
    """Every tenant is charged the same rent each period and pays it exactly: amounts carry no
    information, only names and unit references do."""
    config = b.config
    for index, tenant in enumerate(tenants):
        unit = f"{100 + index // 4}{'ABCD'[index % 4]}"
        for period in range(config.rent_periods):
            issue = config.start_date + timedelta(days=30 * period)
            charge = b.new_item(
                tenant,
                kind=ItemKind.RENT_CHARGE,
                amount=config.rent_amount_minor,
                issue=issue,
                doc_number=f"RENT-{period + 1:02d}-{unit}",
                references=(f"UNIT {unit}",),
                due_days=5,
            )
            if b.rand.chance(config.unpaid_permille):
                b.unpaid.append(charge.item_id)
                continue
            payer, name_shown = b.payer_text(tenant)
            missing = b.rand.chance(config.missing_reference_permille)
            ref_text = "" if missing else f"UNIT {unit}"
            prefix = b.rand.pick(("ZELLE FROM", "ACH CREDIT", "MOBILE DEPOSIT"))
            b.new_txn(
                signed_minor=config.rent_amount_minor,
                booked=issue + timedelta(days=b.rand.between(0, 8)),
                description=_description(prefix, payer, ref_text),
                counterparty_name=None,
                truth=(TruthAllocation(charge.item_id, config.rent_amount_minor),),
                behaviour=Behaviour.RENT,
                adjustment=None,
                reference_shown="missing" if missing else "exact",
                name_shown=name_shown,
            )


def _noise(b: _Builder) -> None:
    config = b.config
    words = [w.upper() for w in _FIRST]
    for _ in range(config.noise_transactions):
        inflow = b.rand.chance(400)
        template = b.rand.pick(_NOISE_DESCRIPTIONS_IN if inflow else _NOISE_DESCRIPTIONS_OUT)
        amount = b.amount()
        b.new_txn(
            signed_minor=amount if inflow else -amount,
            booked=config.start_date + timedelta(days=b.rand.between(0, config.period_days + 30)),
            description=template.format(word=b.rand.pick(words)),
            counterparty_name=None,
            truth=(),
            behaviour=Behaviour.NOISE,
            adjustment=None,
            reference_shown="none",
            name_shown="none",
        )


__all__ = [
    "DATASET_LABEL",
    "GENERATOR_VERSION",
    "NAME_CAPACITY",
    "AdjustmentLimits",
    "Behaviour",
    "BehaviourMix",
    "LagBucket",
    "ScenarioConfig",
    "SyntheticDataset",
    "TruthAdjustment",
    "TruthAllocation",
    "TruthEntry",
    "generate",
]
