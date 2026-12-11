"""Independent proposal validator.

Every proposal the engine emits is re-checked here against the raw ``EngineInput`` and the rule
set before it can leave the pipeline. A failure is a defect in the engine (the pipeline raises
``ValidationDefect``), never a business exception for a reviewer.

Independence is the point of this module. It must not import any matching stage
(``normalize``, ``entities``, ``duplicates``, ``candidates``, ``scoring``, ``patterns``,
``adjustments``, ``subset_sum``, ``solver``, ``margins``, ``explain``, ``text``); a test inspects
the import graph to enforce that. Everything it needs -- period locks, adjustment caps, discount
arithmetic, the look-elsewhere amount evidence -- is written again
here from the specification, so a bug in a stage cannot be mirrored by the code that checks it.

What is checked, per proposal (``check`` names are stable identifiers used in defect reports):

* transaction: exists, posted, non-zero, registered currency, not period-locked, version and
  signed amount equal the input, at most one proposal per transaction, unique proposal ids;
* currency: every allocation, adjustment and allocated item is in the transaction's currency;
* allocations: positive, item exists and is matchable, ``item_version`` equals the input, item
  direction matches the sign of the bank amount, no item twice within a proposal,
  ``settles_item`` agrees with the amounts, no item allocated beyond its open amount across the
  whole run, quarantined items never used (when the caller supplies the quarantine set);
* pattern shape: kind agrees with the allocations, group size within the rule set, mode;
* balance identity ``sum(allocations) = |A| + sum(sign(kind, direction) * adjustment)``;
* adjustments: at most one (section 5.7 step 3 defines a single canonical adjustment), rule id is
  ``<ruleset_id>/<rule>`` of this rule set, the rule's kind, direction, currency and description
  regex apply, amount positive and within ``min(max_abs, max_rate * |A|)``, discounts recomputed
  from item terms (rate, rounding, tolerance) and date eligibility (discount days + grace);
* score integrity: terms sum to the score; known features and levels only; fixed-u terms weigh
  exactly ``Ruleset.weight``; exactly one reference, date and memo term per allocated item and one
  entity term per cluster at most; date levels re-derived from the dates; the prior equals
  ``Ruleset.prior_millibits``; group-size (level ``size_<k>``) and adjustment penalties equal the
  rule set's; the language-model clip (``llm_cap``) keeps that evidence within its cap; amount
  evidence is recomputed from the input population (exactly for single items, as a sound bound
  for groups);
* thresholds (only with ``PipelineOptions.abstention``): score >= ``propose_min_millibits`` and
  margin >= ``margin_min_millibits``.

Two inputs the validator cannot re-derive without re-implementing whole stages are handled
explicitly rather than guessed:

* **Quarantined duplicate items.** The amount population excludes items quarantined by duplicate
  detection, which depends on entity clusters. Callers that know the quarantine set pass it as
  ``quarantined_item_ids``; the check is then exact. Without it the validator computes a superset
  of the items that *could* be quarantined (the duplicate criteria of section 5.4 minus the
  same-cluster requirement) and accepts exactly the weights reachable for some removal of those
  items. With no possible duplicates in the input the check is exact either way.
* **Candidate sets of group patterns.** For ``k >= 2`` the look-elsewhere estimate depends on the
  transaction's candidate items (an output of candidate generation). The validator proves the
  claimed amount weight does not exceed the most favourable value the formula allows for any
  candidate set drawn from the input population, and is no lower than the configured cap allows.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, localcontext
from math import comb
from typing import Final

from ledger.config.ruleset import (
    COMPUTED_U_LEVELS,
    FEATURE_LEVELS,
    AdjustmentRule,
    Ruleset,
    fs_weight_millibits,
)
from ledger.contracts.engine import (
    FEATURE_ADJUSTMENT,
    FEATURE_GROUP_SIZE,
    FEATURE_LLM_CAP,
    FEATURE_PRIOR,
    LEVEL_CLIPPED,
    LEVEL_PRIOR,
    STRUCTURAL_FEATURES,
    MatchMode,
    PipelineOptions,
    ProposalValidator,
    ValidationFailure,
    ValidationReport,
    group_size_level,
)
from ledger.domain import (
    AdjustmentKind,
    BankTransaction,
    Direction,
    EngineInput,
    OpenItem,
    PatternKind,
    Proposal,
    ScoreTerm,
    TxnStatus,
    adjustment_sign,
)
from ledger.money import CurrencyRegistry

# Score-term features that are not Fellegi-Sunter likelihood ratios. Their weights come straight
# from the rule set and are checked exactly. The names are the shared contract vocabulary
# (``ledger.contracts.engine``), so the validator never re-declares what scoring emits.
TERM_PRIOR: Final = FEATURE_PRIOR
TERM_GROUP_SIZE: Final = FEATURE_GROUP_SIZE
TERM_ADJUSTMENT: Final = FEATURE_ADJUSTMENT
TERM_LLM_CLIP: Final = FEATURE_LLM_CAP

# Reference levels whose weight always rests on language-model evidence, and levels that may
# (a digit-suffix agreement found only in language-model remittance lines). Terms do not record
# their evidence source, so the clip is checked against the range these two sets allow.
_LLM_LEVELS: Final = frozenset({("reference", "remittance_llm")})
_MAYBE_LLM_LEVELS: Final = frozenset({("reference", "partial_suffix")})
_ITEM_FEATURES: Final = ("reference", "date", "memo")

_DECIMAL_PRECISION: Final = 50


# ============================================================================================
# Arithmetic written independently from the matching stages
# ============================================================================================


def adjustment_cap_minor(
    rule: AdjustmentRule, currency: str, abs_amount_minor: int, registry: CurrencyRegistry
) -> int | None:
    """Largest adjustment a rule allows for a bank amount: ``min(max_abs, max_rate * |A|)``.

    ``max_abs`` is in major units and converted with the currency's exponent; both caps are
    floored to the minor unit, so a cap is never exceeded by rounding. ``None`` when the rule has
    no cap for the currency, i.e. the rule does not apply to it.
    """
    major = rule.max_abs.get(currency)
    if major is None:
        return None
    exponent = registry.get(currency).exponent
    cap = int(Decimal(major).scaleb(exponent).to_integral_value(rounding=ROUND_FLOOR))
    if rule.max_rate is not None:
        rate_cap = int(
            (Decimal(abs_amount_minor) * rule.max_rate).to_integral_value(rounding=ROUND_FLOOR)
        )
        cap = min(cap, rate_cap)
    return cap


def single_item_amount_u(population: Sequence[int], abs_amount: int, window: int) -> Decimal:
    """Term-frequency estimate for a size-1 amount agreement.

    ``u = (#population open amounts in [|A| - W, |A| + W] + 1) / (n + 1)`` where ``population``
    is the sorted open amounts of matchable items of the transaction's currency and direction.
    """
    lo, hi = abs_amount - window, abs_amount + window
    count = sum(1 for amount in population if lo <= amount <= hi)
    return _ratio(count + 1, len(population) + 1)


def group_amount_u(
    size: int, window: int, value_range: int, candidates: int, u_cap: Decimal
) -> Decimal:
    """Look-elsewhere estimate for a ``size``-item group (``size >= 2``).

    ``p_k = min(1, (W + 1) / R_k)`` is the chance that one random ``k``-subset lands in the
    window, where ``R_k = (sum of k largest - sum of k smallest candidate amounts) + 1`` is
    passed as ``value_range``; ``u_k = min(u_cap, 1 - (1 - p_k) ** C(n_t, k))`` is the chance
    that at least one of the ``C(n_t, k)`` subsets does. The power is evaluated as
    ``exp(C * ln(1 - p))`` in 50-digit Decimal arithmetic.
    """
    if size < 2:
        raise ValueError("group_amount_u is defined for groups of two or more items")
    if value_range < 1 or candidates < size:
        raise ValueError("value_range must be >= 1 and candidates >= size")
    p = min(Decimal(1), _ratio(window + 1, value_range))
    if p >= 1:
        return min(Decimal(1), u_cap)
    subsets = comb(candidates, size)
    with localcontext() as ctx:
        ctx.prec = _DECIMAL_PRECISION
        miss_all = (Decimal(subsets) * (Decimal(1) - p).ln()).exp()
        u = Decimal(1) - miss_all
    return min(u, u_cap)


def _ratio(numerator: int, denominator: int) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = _DECIMAL_PRECISION
        return Decimal(numerator) / Decimal(denominator)


def _edit_distance_at_most(a: str, b: str, limit: int) -> bool:
    """Levenshtein distance of ``a`` and ``b`` is ``<= limit`` (banded dynamic programme)."""
    if abs(len(a) - len(b)) > limit:
        return False
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        current = [i] + [0] * len(b)
        for j, cb in enumerate(b, start=1):
            current[j] = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb))
        if min(current) > limit:
            return False
        previous = current
    return previous[-1] <= limit


_ALNUM = re.compile(r"[^0-9A-Z]")
_DIGIT_RUN = re.compile(r"\d+")


def _loose_doc_key(doc_number: str) -> str:
    """Upper-case alphanumerics with leading zeros removed from digit runs."""
    compact = _ALNUM.sub("", doc_number.upper())
    return _DIGIT_RUN.sub(lambda m: m.group(0).lstrip("0") or "0", compact)


# ============================================================================================
# Validator
# ============================================================================================


@dataclass(frozen=True, slots=True)
class _Population:
    """Matchable open amounts of one (currency, direction) bucket."""

    amounts: tuple[int, ...]  # sorted, quarantine removed when known
    # Items that might have been quarantined (only when the quarantine set is unknown):
    # (item_id, open amount minor), sorted by amount.
    maybe_quarantined: tuple[tuple[str, int], ...]


class _Failures:
    def __init__(self) -> None:
        self.items: list[ValidationFailure] = []

    def add(self, proposal: Proposal, check: str, detail: str) -> None:
        self.items.append(ValidationFailure(proposal.proposal_id, check, detail))


class IndependentValidator:
    """``ProposalValidator`` implementation; see the module docstring for the checks."""

    def __init__(self, options: PipelineOptions) -> None:
        self._options = options

    def validate(
        self,
        proposals: Sequence[Proposal],
        engine_input: EngineInput,
        ruleset: Ruleset,
        *,
        quarantined_item_ids: Collection[str] | None = None,
    ) -> ValidationReport:
        failures = _Failures()
        txns = {t.txn_id: t for t in engine_input.transactions}
        items = {i.item_id: i for i in engine_input.items}
        quarantined = frozenset(quarantined_item_ids) if quarantined_item_ids is not None else None
        populations = _populations(engine_input.items, ruleset, quarantined)
        view = _RunView(
            txns, items, engine_input, ruleset, self._options, quarantined, populations, failures
        )

        for proposal in proposals:
            _ProposalCheck(proposal, view).run()
        _check_run_level(proposals, items, failures)

        ordered = tuple(sorted(failures.items, key=lambda f: (f.proposal_id, f.check, f.detail)))
        return ValidationReport(checked=len(proposals), failures=ordered)


def build_validator(ruleset: Ruleset, options: PipelineOptions) -> ProposalValidator:
    """Registry factory (``ledger.engine.registry.DEFAULT_FACTORIES['validator']``).

    The rule set is taken from each ``validate`` call (the pipeline passes the run's rule set);
    the options decide which shape and threshold checks apply.
    """
    del ruleset  # validation always uses the rule set passed with the proposals
    return IndependentValidator(options)


# --------------------------------------------------------------------------------------------
# Run-level checks: properties of the set of proposals, not of one proposal
# --------------------------------------------------------------------------------------------


def _check_run_level(
    proposals: Sequence[Proposal], items: Mapping[str, OpenItem], failures: _Failures
) -> None:
    id_counts = Counter(p.proposal_id for p in proposals)
    txn_counts = Counter(p.txn_id for p in proposals)
    allocated: dict[str, int] = defaultdict(int)
    users: dict[str, list[Proposal]] = defaultdict(list)
    for proposal in proposals:
        for allocation in proposal.allocations:
            item = items.get(allocation.item_id)
            if item is None or allocation.amount.currency != item.open_amount.currency:
                continue  # reported per proposal; cannot be summed meaningfully
            allocated[allocation.item_id] += allocation.amount.minor
            if proposal not in users[allocation.item_id]:
                users[allocation.item_id].append(proposal)

    for proposal in proposals:
        if id_counts[proposal.proposal_id] > 1:
            failures.add(proposal, "proposal_id_unique", "proposal id occurs more than once")
        if txn_counts[proposal.txn_id] > 1:
            failures.add(
                proposal,
                "txn_single_proposal",
                f"transaction {proposal.txn_id} has {txn_counts[proposal.txn_id]} proposals",
            )
    for item_id in sorted(allocated):
        open_minor = items[item_id].open_amount.minor
        if allocated[item_id] > open_minor:
            for proposal in users[item_id]:
                failures.add(
                    proposal,
                    "item_over_allocated",
                    f"item {item_id}: {allocated[item_id]} minor units allocated across the run, "
                    f"open amount {open_minor}",
                )


# --------------------------------------------------------------------------------------------
# Population for amount evidence
# --------------------------------------------------------------------------------------------


def _matchable(item: OpenItem, registry: CurrencyRegistry) -> bool:
    return item.open_amount.minor > 0 and item.open_amount.currency in registry


def _populations(
    all_items: Iterable[OpenItem], ruleset: Ruleset, quarantined: frozenset[str] | None
) -> dict[tuple[str, Direction], _Population]:
    registry = ruleset.currency_registry
    buckets: dict[tuple[str, Direction], list[OpenItem]] = defaultdict(list)
    for item in all_items:
        if _matchable(item, registry):
            buckets[(item.open_amount.currency, item.direction)].append(item)
    out: dict[tuple[str, Direction], _Population] = {}
    for key, members in buckets.items():
        if quarantined is not None:
            kept = [i for i in members if i.item_id not in quarantined]
            out[key] = _Population(tuple(sorted(i.open_amount.minor for i in kept)), ())
        else:
            maybe = _possible_duplicates(members, ruleset)
            out[key] = _Population(
                tuple(sorted(i.open_amount.minor for i in members)),
                tuple(sorted(((i.item_id, i.open_amount.minor) for i in maybe), key=_by_amount)),
            )
    return out


def _by_amount(entry: tuple[str, int]) -> tuple[int, str]:
    return entry[1], entry[0]


def _possible_duplicates(members: Sequence[OpenItem], ruleset: Ruleset) -> list[OpenItem]:
    """Superset of the items duplicate detection could quarantine within one bucket.

    Section 5.4 links two items of the same entity cluster whose amounts differ by at most
    ``max(tolerance_minor, rate * amount)``, issued within the date window, with doc numbers equal
    or within the edit distance (or both absent). Dropping the same-cluster condition, and
    comparing doc numbers both raw and with separators and leading zeros removed, can only add
    pairs, so every quarantined item is in the result.
    """
    rules = ruleset.duplicates
    ordered = sorted(members, key=lambda i: (i.open_amount.minor, i.item_id))
    flagged: set[str] = set()
    for index, a in enumerate(ordered):
        a_minor = a.open_amount.minor
        for b in ordered[index + 1 :]:
            b_minor = b.open_amount.minor
            tolerance = max(
                rules.item_amount_tolerance_minor,
                int(
                    (Decimal(b_minor) * rules.item_amount_tolerance_rate).to_integral_value(
                        rounding=ROUND_CEILING
                    )
                ),
            )
            if b_minor - a_minor > tolerance:
                # b - a - rate * b grows with b (rate < 1), so once the gap exceeds the
                # tolerance it does for every later, larger b.
                break
            if abs((a.issue_date - b.issue_date).days) > rules.item_date_window_days:
                continue
            if _doc_numbers_close(
                a.doc_number, b.doc_number, rules.item_doc_number_max_edit_distance
            ):
                flagged.update((a.item_id, b.item_id))
    return [i for i in ordered if i.item_id in flagged]


def _doc_numbers_close(a: str | None, b: str | None, limit: int) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return _edit_distance_at_most(a.upper(), b.upper(), limit) or _edit_distance_at_most(
        _loose_doc_key(a), _loose_doc_key(b), limit
    )


# --------------------------------------------------------------------------------------------
# Per-proposal checks
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _RunView:
    """Everything shared by the per-proposal checks of one ``validate`` call."""

    txns: Mapping[str, BankTransaction]
    items: Mapping[str, OpenItem]
    engine_input: EngineInput
    ruleset: Ruleset
    options: PipelineOptions
    quarantined: frozenset[str] | None
    populations: Mapping[tuple[str, Direction], _Population]
    failures: _Failures


class _ProposalCheck:
    def __init__(self, proposal: Proposal, view: _RunView) -> None:
        self.p = proposal
        self.txns = view.txns
        self.items = view.items
        self.input = view.engine_input
        self.rules = view.ruleset
        self.options = view.options
        self.quarantined = view.quarantined
        self.populations = view.populations
        self.failures = view.failures

    def fail(self, check: str, detail: str) -> None:
        self.failures.add(self.p, check, detail)

    # -- orchestration --------------------------------------------------------------------

    def run(self) -> None:
        txn = self._check_transaction()
        self._check_explanation_consistency()
        if txn is None:
            return  # nothing below is meaningful without the transaction
        direction = Direction.of_amount(txn.amount)
        currency = txn.amount.currency
        items_ok = self._check_allocations(txn, direction, currency)
        self._check_shape()
        rules = self._check_adjustments(txn, direction, currency)
        if items_ok and rules is not None:
            self._check_balance(txn, direction)
        self._check_score(txn, direction, currency, rules if items_ok else None)
        self._check_thresholds()

    # -- transaction ----------------------------------------------------------------------

    def _check_transaction(self) -> BankTransaction | None:
        p = self.p
        txn = self.txns.get(p.txn_id)
        if txn is None:
            self.fail("txn_exists", f"transaction {p.txn_id} is not in the input")
            return None
        if txn.status is not TxnStatus.POSTED:
            self.fail("txn_posted", f"transaction status is {txn.status.value}")
        if txn.amount.minor == 0:
            self.fail("txn_amount", "transaction amount is zero")
            return None
        if txn.amount.currency not in self.rules.currency_registry:
            self.fail("txn_currency", f"currency {txn.amount.currency} is not registered")
            return None
        if p.txn_version != txn.version:
            self.fail(
                "txn_version", f"proposal cites version {p.txn_version}, input has {txn.version}"
            )
        if p.txn_amount != txn.amount:
            self.fail("txn_amount", f"proposal amount {p.txn_amount} differs from {txn.amount}")
        for lock in self.input.period_locks:
            applies = lock.account_id is None or lock.account_id == txn.account_id
            if applies and txn.booked_date <= lock.locked_through:
                self.fail(
                    "txn_period_locked",
                    f"booked {txn.booked_date.isoformat()} is within the period locked through "
                    f"{lock.locked_through.isoformat()}"
                    + (f" (account {lock.account_id})" if lock.account_id else " (all accounts)"),
                )
                break
        return txn

    def _check_explanation_consistency(self) -> None:
        explanation = self.p.explanation
        if (
            explanation.score_millibits is not None
            and explanation.score_millibits != self.p.score_millibits
        ):
            self.fail(
                "score_explanation",
                f"explanation score {explanation.score_millibits} != proposal score "
                f"{self.p.score_millibits}",
            )
        if (
            explanation.margin_millibits is not None
            and explanation.margin_millibits != self.p.margin_millibits
        ):
            self.fail(
                "margin_explanation",
                f"explanation margin {explanation.margin_millibits} != proposal margin "
                f"{self.p.margin_millibits}",
            )

    # -- allocations ----------------------------------------------------------------------

    def _check_allocations(self, txn: BankTransaction, direction: Direction, currency: str) -> bool:
        """Returns True when every allocation refers to a known item in the right currency, so
        that sums over allocations are meaningful."""
        p = self.p
        usable = True
        if not p.allocations:
            self.fail("allocation_count", "proposal has no allocations")
            return False
        seen: set[str] = set()
        item_adjustments: dict[str, int] = defaultdict(int)
        for adj in p.adjustments:
            if adj.item_id is not None and adj.amount.currency == currency:
                item_adjustments[adj.item_id] += adj.amount.minor
        settles = {a.item_id for a in p.allocations if a.settles_item}
        for allocation in p.allocations:
            item_id = allocation.item_id
            if item_id in seen:
                self.fail("allocation_duplicate_item", f"item {item_id} allocated twice")
            seen.add(item_id)
            if allocation.amount.currency != currency:
                self.fail(
                    "currency",
                    f"allocation to {item_id} in {allocation.amount.currency}, "
                    f"transaction in {currency}",
                )
                usable = False
            if allocation.amount.minor <= 0:
                self.fail("allocation_positive", f"allocation to {item_id} is not positive")
            item = self.items.get(item_id)
            if item is None:
                self.fail("allocation_item_exists", f"item {item_id} is not in the input")
                usable = False
                continue
            if item.open_amount.currency != currency:
                self.fail(
                    "currency",
                    f"item {item_id} is in {item.open_amount.currency}, transaction in {currency}",
                )
                usable = False
                continue
            if item.open_amount.minor <= 0:
                self.fail("allocation_item_open", f"item {item_id} has no open balance")
            if allocation.item_version != item.version:
                self.fail(
                    "allocation_item_version",
                    f"item {item_id}: proposal cites version {allocation.item_version}, "
                    f"input has {item.version}",
                )
            if item.direction is not direction:
                self.fail(
                    "allocation_direction",
                    f"item {item_id} is {item.direction.value}; a "
                    f"{'n inflow' if txn.amount.minor > 0 else 'n outflow'} settles "
                    f"{direction.value} items",
                )
            if self.quarantined is not None and item_id in self.quarantined:
                self.fail("allocation_quarantined", f"item {item_id} is quarantined as a duplicate")
            open_minor = item.open_amount.minor
            amount = allocation.amount.minor
            if amount > open_minor:
                self.fail(
                    "allocation_exceeds_open",
                    f"item {item_id}: allocation {amount} exceeds open amount {open_minor}",
                )
            # Allocations always carry the item's full open amount when they settle it: the
            # adjustment lines bridge the bank amount, never the allocation. Accepting
            # "allocation + item-level adjustment == open" as well would admit two readings of
            # the same proposal with different effects on the item's effective open balance.
            settled = amount == open_minor
            if allocation.settles_item and not settled:
                self.fail(
                    "allocation_settles",
                    f"item {item_id}: marked as settled but allocation {amount} != open amount "
                    f"{open_minor} (a settling allocation carries the full open amount; "
                    "adjustments bridge the bank amount)",
                )
            if not allocation.settles_item and settled:
                self.fail(
                    "allocation_settles",
                    f"item {item_id}: allocation clears the open amount {open_minor} but is "
                    "marked as partial",
                )
        for item_id in sorted(item_adjustments):
            if item_id not in settles:
                self.fail(
                    "adjustment_item",
                    f"an adjustment names item {item_id}, which no settling allocation of "
                    "this proposal covers",
                )
        return usable

    # -- pattern shape --------------------------------------------------------------------

    def _check_shape(self) -> None:
        p = self.p
        k = len(p.allocations)
        partial = sum(1 for a in p.allocations if not a.settles_item)
        expected = {
            PatternKind.ONE_TO_ONE: k == 1 and partial == 0,
            PatternKind.ONE_TO_MANY: k >= 2 and partial == 0,
            PatternKind.PARTIAL: k == 1 and partial == 1,
            PatternKind.ONE_TO_MANY_WITH_PARTIAL: k >= 2 and partial == 1,
        }[p.kind]
        if not expected:
            self.fail(
                "pattern_kind",
                f"kind {p.kind.value} does not fit {k} allocation(s) with {partial} partial",
            )
        if k > self.rules.patterns.max_group_size:
            self.fail(
                "group_size",
                f"{k} allocations exceed max_group_size {self.rules.patterns.max_group_size}",
            )
        if self.options.mode is MatchMode.ONE_TO_ONE and p.kind is not PatternKind.ONE_TO_ONE:
            self.fail("mode", f"kind {p.kind.value} is not allowed in one-to-one mode")
        if partial and not self.rules.patterns.allow_partial:
            self.fail("mode", "partial allocation while the rule set disallows partials")
        if partial and p.adjustments:
            self.fail("pattern_kind", "a partial allocation carries an adjustment")

    # -- adjustments ----------------------------------------------------------------------

    def _check_adjustments(
        self, txn: BankTransaction, direction: Direction, currency: str
    ) -> list[AdjustmentRule] | None:
        """Validates each adjustment; returns the rules backing them, or None when any
        adjustment cannot be attributed to a rule of this rule set (or has no defined sign)."""
        p = self.p
        if len(p.adjustments) > 1:
            self.fail(
                "adjustment_count",
                f"{len(p.adjustments)} adjustments; a pattern carries at most one canonical "
                "adjustment",
            )
        rules: list[AdjustmentRule] = []
        complete = True
        prefix = f"{self.rules.ruleset_id}/"
        abs_amount = abs(txn.amount.minor)
        allocated = {a.item_id for a in p.allocations}
        for adj in p.adjustments:
            if adj.amount.currency != currency:
                self.fail(
                    "currency",
                    f"adjustment {adj.kind.value} in {adj.amount.currency}, transaction in "
                    f"{currency}",
                )
                complete = False
            if adj.amount.minor <= 0:
                self.fail("adjustment_positive", f"adjustment {adj.kind.value} is not positive")
            try:
                adjustment_sign(adj.kind, direction)
            except ValueError:
                self.fail(
                    "adjustment_direction",
                    f"{adj.kind.value} is not defined for {direction.value} items",
                )
                complete = False
            if adj.item_id is not None and adj.item_id not in allocated:
                self.fail("adjustment_item", f"adjustment cites unallocated item {adj.item_id}")
            rule_name = adj.rule_id[len(prefix) :] if adj.rule_id.startswith(prefix) else None
            rule = next((r for r in self.rules.adjustments if r.id == rule_name), None)
            if rule is None:
                self.fail(
                    "adjustment_rule_unknown",
                    f"rule id {adj.rule_id!r} is not a rule of {self.rules.ruleset_id}",
                )
                complete = False
                continue
            rules.append(rule)
            if rule.kind is not adj.kind:
                self.fail(
                    "adjustment_rule_kind",
                    f"rule {rule.id} is a {rule.kind.value} rule, adjustment is {adj.kind.value}",
                )
            if direction not in rule.directions:
                self.fail(
                    "adjustment_direction",
                    f"rule {rule.id} does not apply to {direction.value} items",
                )
            cap = adjustment_cap_minor(rule, currency, abs_amount, self.rules.currency_registry)
            if cap is None:
                self.fail("adjustment_currency", f"rule {rule.id} has no cap for {currency}")
            elif adj.amount.minor > cap:
                self.fail(
                    "adjustment_cap",
                    f"{adj.kind.value} {adj.amount.minor} exceeds the cap {cap} of rule {rule.id} "
                    f"for |A| = {abs_amount}",
                )
            if rule.description_regex is not None and not _description_matches(
                rule.description_regex, txn
            ):
                self.fail(
                    "adjustment_description",
                    f"rule {rule.id} requires the description to match {rule.description_regex!r}",
                )
            if adj.kind is AdjustmentKind.EARLY_PAYMENT_DISCOUNT:
                self._check_discount(txn, rule, adj.item_id, adj.amount.minor)
        return rules if complete else None

    def _check_discount(
        self, txn: BankTransaction, rule: AdjustmentRule, item_id: str | None, amount: int
    ) -> None:
        targets = [item_id] if item_id is not None else [a.item_id for a in self.p.allocations]
        expected = 0
        for target in targets:
            item = self.items.get(target)
            if item is None:
                return  # reported by the allocation checks
            terms = item.terms
            if terms is None or terms.discount_rate is None or terms.discount_days is None:
                self.fail("discount_terms", f"item {target} has no early-payment discount terms")
                return
            last_day = item.issue_date + timedelta(days=terms.discount_days + rule.grace_days)
            if txn.booked_date > last_day:
                self.fail(
                    "discount_date",
                    f"item {target}: booked {txn.booked_date.isoformat()} after the discount "
                    f"deadline {last_day.isoformat()} (incl. {rule.grace_days} grace days)",
                )
            expected += item.open_amount.scale(terms.discount_rate, rounding=rule.rounding).minor
        if abs(amount - expected) > rule.tolerance_minor:
            self.fail(
                "discount_amount",
                f"discount {amount} differs from terms ({expected}) by more than "
                f"{rule.tolerance_minor}",
            )

    # -- balance identity -----------------------------------------------------------------

    def _check_balance(self, txn: BankTransaction, direction: Direction) -> None:
        allocations = sum(a.amount.minor for a in self.p.allocations)
        adjustments = sum(
            adjustment_sign(adj.kind, direction) * adj.amount.minor for adj in self.p.adjustments
        )
        right = abs(txn.amount.minor) + adjustments
        if allocations != right:
            self.fail(
                "balance_identity",
                f"allocations {allocations} != |A| {abs(txn.amount.minor)} + signed adjustments "
                f"{adjustments}",
            )

    # -- score integrity ------------------------------------------------------------------

    def _check_score(
        self,
        txn: BankTransaction,
        direction: Direction,
        currency: str,
        adjustment_rules: list[AdjustmentRule] | None,
    ) -> None:
        p = self.p
        terms = p.explanation.terms
        total = sum(t.weight_millibits for t in terms)
        if total != p.score_millibits:
            self.fail("score_sum", f"terms sum to {total}, proposal score is {p.score_millibits}")
        if p.score_millibits <= 0:
            self.fail("score_positive", f"score {p.score_millibits} is not positive")

        allocated = {a.item_id for a in p.allocations}
        by_feature: dict[str, list[ScoreTerm]] = defaultdict(list)
        for term in terms:
            by_feature[term.feature].append(term)
            if term.item_id is not None and term.item_id not in allocated:
                self.fail(
                    "term_item",
                    f"{term.feature}/{term.level} term cites unallocated item {term.item_id}",
                )
            if term.feature in STRUCTURAL_FEATURES:
                continue
            levels = FEATURE_LEVELS.get(term.feature)
            if levels is None or term.level not in levels:
                self.fail("term_unknown", f"unknown evidence term {term.feature}/{term.level}")
                continue
            if (term.feature, term.level) in COMPUTED_U_LEVELS:
                continue
            expected = self.rules.weight(term.feature, term.level)
            if term.weight_millibits != expected:
                self.fail(
                    "term_weight",
                    f"{term.feature}/{term.level} weighs {term.weight_millibits}, rule set "
                    f"weight is {expected}",
                )
        for feature in _ITEM_FEATURES:
            per_item = Counter(t.item_id for t in by_feature.get(feature, []))
            for item_id in sorted(allocated):
                if per_item.get(item_id, 0) != 1:
                    self.fail(
                        "term_item",
                        f"{per_item.get(item_id, 0)} {feature} terms for item {item_id}; "
                        "exactly one per allocated item is required",
                    )
            if per_item.get(None):
                self.fail("term_item", f"{feature} term without an item id")
        entity_terms = len(by_feature.get("entity", []))
        if not 1 <= entity_terms <= len(allocated):
            self.fail(
                "term_item",
                f"{entity_terms} entity terms for {len(allocated)} item(s); one per distinct "
                "entity cluster is required",
            )
        self._check_date_levels(txn, by_feature.get("date", []))

        self._check_prior(by_feature.get(TERM_PRIOR, []))
        self._check_group_size(by_feature.get(TERM_GROUP_SIZE, []))
        self._check_adjustment_terms(by_feature.get(TERM_ADJUSTMENT, []), adjustment_rules)
        self._check_llm_clip(terms, by_feature.get(TERM_LLM_CLIP, []))
        self._check_amount(txn, direction, currency, by_feature.get("amount", []), adjustment_rules)

    def _check_prior(self, priors: list[ScoreTerm]) -> None:
        if len(priors) != 1:
            self.fail("prior", f"{len(priors)} prior terms; exactly one is required")
            return
        if priors[0].level != LEVEL_PRIOR:
            self.fail("prior", f"prior term has level {priors[0].level!r}, not {LEVEL_PRIOR!r}")
        if priors[0].weight_millibits != self.rules.prior_millibits:
            self.fail(
                "prior",
                f"prior weighs {priors[0].weight_millibits}, rule set prior is "
                f"{self.rules.prior_millibits}",
            )

    def _check_group_size(self, group_terms: list[ScoreTerm]) -> None:
        k = len(self.p.allocations)
        if not 1 <= k <= self.rules.patterns.max_group_size:
            return  # reported by the shape checks
        expected = self.rules.group_size_penalty_millibits(k)
        if len(group_terms) > 1:
            self.fail("group_size_term", f"{len(group_terms)} group-size terms")
            return
        if not group_terms:
            self.fail("group_size_term", f"missing group-size term ({expected}) for k = {k}")
            return
        term = group_terms[0]
        if term.weight_millibits != expected or term.level != group_size_level(k):
            self.fail(
                "group_size_term",
                f"group-size term {term.level}={term.weight_millibits}, expected "
                f"size_{k}={expected}",
            )

    def _check_adjustment_terms(
        self, adjustment_terms: list[ScoreTerm], rules: list[AdjustmentRule] | None
    ) -> None:
        adjustments = self.p.adjustments
        if len(adjustment_terms) != len(adjustments):
            self.fail(
                "adjustment_term",
                f"{len(adjustment_terms)} adjustment penalty terms for {len(adjustments)} "
                "adjustment(s)",
            )
            return
        if rules is None or len(rules) != len(adjustments):
            return  # unattributable adjustments are reported by the adjustment checks
        expected = sorted((r.kind.value, -r.penalty_millibits) for r in rules)
        actual = sorted((t.level, t.weight_millibits) for t in adjustment_terms)
        if expected != actual:
            self.fail(
                "adjustment_term",
                f"adjustment penalty terms {actual} differ from the rules' penalties {expected}",
            )

    def _check_date_levels(self, txn: BankTransaction, date_terms: list[ScoreTerm]) -> None:
        """Date evidence levels re-derived from the rule set: before_issue / within_terms
        (on or before the due date, or issue + default_net_days without one) / late_short /
        late_long / late_beyond by days after that date."""
        rules = self.rules.candidates
        for term in date_terms:
            item = self.items.get(term.item_id or "")
            if item is None:
                continue
            due = item.due_date or item.issue_date + timedelta(days=rules.default_net_days)
            booked = txn.booked_date
            late = (booked - due).days
            if booked < item.issue_date:
                level = "before_issue"
            elif late <= 0:
                level = "within_terms"
            elif late <= rules.late_short_days:
                level = "late_short"
            elif late <= rules.late_long_days:
                level = "late_long"
            else:
                level = "late_beyond"
            if term.level != level:
                self.fail(
                    "date_level",
                    f"item {item.item_id}: booked {booked.isoformat()} against due "
                    f"{due.isoformat()} is date/{level}, scored as date/{term.level}",
                )

    def _check_llm_clip(self, terms: Sequence[ScoreTerm], clips: list[ScoreTerm]) -> None:
        """The clip must equal ``min(0, cap - L)`` where ``L`` is the language-model evidence of
        the pattern; ``L`` lies between the positive weight of ``remittance_llm`` terms and that
        plus the positive weight of ``partial_suffix`` terms (which rest on language-model
        evidence only sometimes). The net language-model contribution never exceeds the cap."""
        surely = sum(
            max(0, t.weight_millibits) for t in terms if (t.feature, t.level) in _LLM_LEVELS
        )
        maybe = sum(
            max(0, t.weight_millibits) for t in terms if (t.feature, t.level) in _MAYBE_LLM_LEVELS
        )
        cap = self.rules.scoring.max_llm_evidence_millibits
        clip = sum(t.weight_millibits for t in clips)
        if len(clips) > 1 or clip > 0 or any(t.level != LEVEL_CLIPPED for t in clips):
            ok = False
        elif clip == 0:
            ok = surely <= cap
        else:
            ok = surely <= cap - clip <= surely + maybe
        if not ok:
            self.fail(
                "llm_clip",
                f"language-model evidence of {surely} (up to {surely + maybe}) millibits with "
                f"cap {cap} is inconsistent with a clip of {clip} in {len(clips)} term(s)",
            )

    def _check_amount(
        self,
        txn: BankTransaction,
        direction: Direction,
        currency: str,
        amount_terms: list[ScoreTerm],
        rules: list[AdjustmentRule] | None,
    ) -> None:
        p = self.p
        if len(amount_terms) != 1:
            self.fail("amount_term", f"{len(amount_terms)} amount terms; exactly one is required")
            return
        term = amount_terms[0]
        partial = [a for a in p.allocations if not a.settles_item]
        if partial:
            allowed = {"partial_equal_installment", "partial_other"}
            if term.level not in allowed:
                self.fail("amount_term", f"partial allocation scored as amount/{term.level}")
                return
            item = self.items.get(partial[0].item_id)
            if item is not None:
                installment = _is_equal_installment(
                    item.open_amount.minor,
                    partial[0].amount.minor,
                    self.rules.patterns.max_installments,
                )
                wanted = "partial_equal_installment" if installment else "partial_other"
                if term.level != wanted:
                    self.fail(
                        "amount_term",
                        f"partial of {partial[0].amount.minor} against open "
                        f"{item.open_amount.minor} is amount/{wanted}, scored as {term.level}",
                    )
            return  # fixed-u weight already checked
        wanted = "within_rule" if p.adjustments else "exact"
        if term.level != wanted:
            self.fail("amount_term", f"full settlement scored as amount/{term.level}, not {wanted}")
            return
        if rules is None:
            return  # window width unknown; adjustment failures already reported
        abs_amount = abs(txn.amount.minor)
        window = 0
        if rules:
            cap = adjustment_cap_minor(rules[0], currency, abs_amount, self.rules.currency_registry)
            if cap is None:
                return
            window = cap
        population = self.populations.get((currency, direction), _Population((), ()))
        if len(p.allocations) == 1:
            self._check_single_amount(term, population, abs_amount, window)
        else:
            self._check_group_amount(term, population, len(p.allocations), window)

    def _check_single_amount(
        self, term: ScoreTerm, population: _Population, abs_amount: int, window: int
    ) -> None:
        lo, hi = abs_amount - window, abs_amount + window
        allocated = self.p.allocations[0].item_id
        inside = sum(1 for _, amount in population.maybe_quarantined if lo <= amount <= hi)
        inside_removable = sum(
            1
            for item_id, amount in population.maybe_quarantined
            if lo <= amount <= hi and item_id != allocated
        )
        outside = len(population.maybe_quarantined) - inside
        count = sum(1 for amount in population.amounts if lo <= amount <= hi)
        n = len(population.amounts)
        # Removing an item inside the window lowers u, removing one outside raises it; the
        # extremes bound every possible quarantine (exact when nothing could be quarantined).
        u_low = _ratio(count - inside_removable + 1, n - inside_removable + 1)
        u_high = _ratio(count + 1, n - outside + 1)
        heaviest = self.rules.weight_with_u("amount", term.level, u_low)
        lightest = self.rules.weight_with_u("amount", term.level, u_high)
        if not lightest <= term.weight_millibits <= heaviest:
            expected = (
                str(heaviest) if heaviest == lightest else f"between {lightest} and {heaviest}"
            )
            self.fail(
                "amount_weight",
                f"amount/{term.level} weighs {term.weight_millibits}; recomputed from "
                f"{count} of {n} population amounts within +/-{window}: {expected}",
            )

    def _check_group_amount(
        self, term: ScoreTerm, population: _Population, size: int, window: int
    ) -> None:
        amounts = population.amounts
        if len(amounts) < size:
            self.fail(
                "amount_weight",
                f"group of {size} but only {len(amounts)} matchable items in the population",
            )
            return
        widest = sum(amounts[-size:]) - sum(amounts[:size]) + 1
        u_cap = self.rules.level("amount", term.level).u
        # Any candidate set lies inside the population, so its range is at most ``widest`` and
        # it has at least ``size`` members: u_k >= group_amount_u(size, W, widest, size).
        u_floor = group_amount_u(size, window, widest, size, u_cap)
        heaviest = self.rules.weight_with_u("amount", term.level, u_floor)
        lightest = fs_weight_millibits(self.rules.level("amount", term.level).m, u_cap)
        if not lightest <= term.weight_millibits <= heaviest:
            self.fail(
                "amount_weight",
                f"amount/{term.level} for a group of {size} weighs {term.weight_millibits}; "
                f"the look-elsewhere formula allows at most {heaviest} and at least {lightest}",
            )

    # -- thresholds -----------------------------------------------------------------------

    def _check_thresholds(self) -> None:
        if not self.options.abstention:
            return
        classification = self.rules.classification
        if self.p.score_millibits < classification.propose_min_millibits:
            self.fail(
                "score_threshold",
                f"score {self.p.score_millibits} below propose_min_millibits "
                f"{classification.propose_min_millibits}",
            )
        if self.p.margin_millibits < classification.margin_min_millibits:
            self.fail(
                "margin_threshold",
                f"margin {self.p.margin_millibits} below margin_min_millibits "
                f"{classification.margin_min_millibits}",
            )


def _description_matches(regex: str, txn: BankTransaction) -> bool:
    # The raw bank description, as recorded: normalisation strips processor prefixes, which
    # are exactly what fee rules key on.
    return re.compile(regex, re.IGNORECASE).search(txn.description) is not None


def _is_equal_installment(open_minor: int, paid_minor: int, max_installments: int) -> bool:
    if paid_minor <= 0 or open_minor % paid_minor:
        return False
    return 2 <= open_minor // paid_minor <= max_installments


__all__ = [
    "STRUCTURAL_FEATURES",
    "TERM_ADJUSTMENT",
    "TERM_GROUP_SIZE",
    "TERM_LLM_CLIP",
    "TERM_PRIOR",
    "IndependentValidator",
    "adjustment_cap_minor",
    "build_validator",
    "group_amount_u",
    "single_item_amount_u",
]
