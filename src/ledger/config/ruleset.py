"""Versioned matching rules.

A rule set is business policy expressed as data: normalisation vocabularies, windows, the
Fellegi-Sunter m/u parameters for every evidence level, tolerance (adjustment) rules,
classification thresholds and solver budgets. It is loaded from TOML, validated strictly
(unknown keys are errors), and identified by ``name@version#<content hash>`` so every run records
exactly which policy produced it.

Numeric policy values are ``Decimal`` (TOML floats are parsed as ``Decimal``). Score weights
are integers in *millibits*: ``round_half_even(1000 * log2(m / u))`` computed in ``Decimal``
arithmetic, so no binary float participates in any match decision.

The set of evidence levels per feature is fixed by the engine algorithm (``FEATURE_LEVELS``);
a rule set must give m/u for every level and may not invent levels.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from functools import cached_property
from pathlib import Path
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from ledger.canonical import digest
from ledger.domain import AdjustmentKind, Direction, adjustment_sign
from ledger.errors import RulesetError
from ledger.money import DEFAULT_REGISTRY, CurrencyRegistry, RoundingMode

# --------------------------------------------------------------------------------------------
# Score arithmetic
# --------------------------------------------------------------------------------------------

_LN2_PRECISION: Final = 50


def log2_millibits(ratio: Decimal) -> int:
    """``round_half_even(1000 * log2(ratio))`` computed exactly-rounded in ``Decimal``."""
    if ratio <= 0:
        raise ValueError(f"log of non-positive ratio {ratio}")
    with localcontext() as ctx:
        ctx.prec = _LN2_PRECISION
        value = Decimal(1000) * Decimal(ratio).ln() / Decimal(2).ln()
        return int(value.to_integral_value(rounding=ROUND_HALF_EVEN))


def fs_weight_millibits(m: Decimal, u: Decimal) -> int:
    """Fellegi-Sunter agreement weight ``log2(m/u)`` in millibits."""
    return log2_millibits(Decimal(m) / Decimal(u))


def prior_millibits(probability: Decimal) -> int:
    """Prior log-odds ``log2(p / (1 - p))`` in millibits."""
    p = Decimal(probability)
    return log2_millibits(p / (Decimal(1) - p))


# --------------------------------------------------------------------------------------------
# Feature vocabulary (fixed by the algorithm version)
# --------------------------------------------------------------------------------------------

FEATURE_LEVELS: Final[Mapping[str, tuple[str, ...]]] = {
    # Edge features: evidence that item i belongs to the payment t.
    "reference": (
        "doc_number_exact",  # item document number found in bank text / structured reference
        "remittance_exact",  # found in deterministic remittance (structured, document, file)
        "remittance_llm",  # found only in grounded language-model remittance reading
        "partial_suffix",  # only a trailing digit run (>= 4 digits) agrees
        "conflict",  # the payment cites another open item of the same entity, not this one
        "absent",  # no reference information either way
    ),
    "entity": ("alias_exact", "strong", "good", "weak", "mismatch", "unknown"),
    "date": ("before_issue", "within_terms", "late_short", "late_long", "late_beyond"),
    "memo": ("two_or_more", "one", "none"),
    # Pattern feature: agreement of the payment amount with the allocations.
    # For "exact" and "within_rule" the configured u is an upper bound; the effective u is the
    # look-elsewhere estimate computed per transaction (``ledger.engine.scoring``).
    "amount": ("exact", "within_rule", "partial_equal_installment", "partial_other"),
}

COMPUTED_U_LEVELS: Final = frozenset({("amount", "exact"), ("amount", "within_rule")})


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=False)


Permille = Annotated[int, Field(ge=0, le=1000)]
Probability = Annotated[Decimal, Field(gt=0, le=1)]
NonNegInt = Annotated[int, Field(ge=0)]
PosInt = Annotated[int, Field(gt=0)]


def _compile(regex: str, where: str) -> re.Pattern[str]:
    try:
        return re.compile(regex, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"{where}: invalid regular expression {regex!r}: {exc}") from exc


# --------------------------------------------------------------------------------------------
# Sections
# --------------------------------------------------------------------------------------------


class Meta(_Model):
    name: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$")]
    version: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.+-]{0,63}$")]
    description: str = ""


class NoisePattern(_Model):
    name: str
    regex: str

    @field_validator("regex")
    @classmethod
    def _valid(cls, v: str) -> str:
        _compile(v, "noise pattern")
        return v


class ReferencePattern(_Model):
    kind: Literal["invoice", "check", "po", "unit", "generic"]
    regex: str
    min_length: PosInt = 3

    @field_validator("regex")
    @classmethod
    def _one_group(cls, v: str) -> str:
        if _compile(v, "reference pattern").groups != 1:
            raise ValueError(f"reference pattern {v!r} must have exactly one capture group")
        return v


class NormalizationRules(_Model):
    processor_prefixes: tuple[str, ...]
    noise_patterns: tuple[NoisePattern, ...]
    legal_suffixes: tuple[str, ...]
    stopwords: tuple[str, ...]
    reference_patterns: tuple[ReferencePattern, ...]
    strip_reference_leading_zeros: bool = True
    min_name_token_length: PosInt = 2


class EntityRules(_Model):
    cluster_link_min_permille: Permille
    cluster_require_shared_rare_token: bool = True
    rare_token_max_frequency_permille: Permille = 50
    txn_top_k: PosInt
    truncation_min_chars: PosInt
    strong_permille: Permille
    good_permille: Permille
    weak_permille: Permille

    @model_validator(mode="after")
    def _ordered(self) -> EntityRules:
        if not (self.strong_permille > self.good_permille > self.weak_permille):
            raise ValueError("entity thresholds must satisfy strong > good > weak")
        return self


class DateWindow(_Model):
    days_before_issue: NonNegInt
    days_after_due: NonNegInt


class CandidateRules(_Model):
    receivable_window: DateWindow
    payable_window: DateWindow
    default_net_days: NonNegInt = 30
    late_short_days: PosInt = 30
    late_long_days: PosInt = 90
    max_candidates_per_transaction: PosInt
    max_component_transactions: PosInt
    max_component_edges: PosInt
    sparsify_step_millibits: PosInt

    @model_validator(mode="after")
    def _late_order(self) -> CandidateRules:
        if self.late_short_days >= self.late_long_days:
            raise ValueError("late_short_days must be less than late_long_days")
        return self


class FeatureLevel(_Model):
    level: str
    m: Probability
    u: Probability


class Feature(_Model):
    name: str
    levels: tuple[FeatureLevel, ...]


class ScoringRules(_Model):
    prior_match_probability: Annotated[Decimal, Field(gt=0, lt=1)]
    features: tuple[Feature, ...]
    max_llm_evidence_millibits: NonNegInt

    @model_validator(mode="after")
    def _complete(self) -> ScoringRules:
        seen: dict[str, set[str]] = {}
        for feature in self.features:
            if feature.name not in FEATURE_LEVELS:
                raise ValueError(f"unknown feature {feature.name!r}")
            if feature.name in seen:
                raise ValueError(f"feature {feature.name!r} defined twice")
            names = [lvl.level for lvl in feature.levels]
            if len(set(names)) != len(names):
                raise ValueError(f"feature {feature.name!r} repeats a level")
            seen[feature.name] = set(names)
        for name, required in FEATURE_LEVELS.items():
            have = seen.get(name)
            if have is None:
                raise ValueError(f"feature {name!r} is missing")
            missing, extra = set(required) - have, have - set(required)
            if missing or extra:
                raise ValueError(
                    f"feature {name!r} levels must be exactly {sorted(required)}; "
                    f"missing {sorted(missing)}, unknown {sorted(extra)}"
                )
        return self


class PatternRules(_Model):
    max_group_size: Annotated[int, Field(ge=1, le=16)]
    max_patterns_per_transaction: PosInt
    max_search_nodes_per_transaction: PosInt
    allow_partial: bool = True
    partial_requires: Literal["reference", "reference_or_entity"] = "reference_or_entity"
    max_installments: Annotated[int, Field(ge=2, le=60)] = 12
    # p_k for group sizes k = 1..max_group_size. Penalty for size k is log2(p_k / p_1).
    group_size_probabilities: tuple[Probability, ...]

    @model_validator(mode="after")
    def _sizes(self) -> PatternRules:
        if len(self.group_size_probabilities) != self.max_group_size:
            raise ValueError("group_size_probabilities needs one entry per size 1..max_group_size")
        if sum(self.group_size_probabilities, Decimal(0)) > 1:
            raise ValueError("group_size_probabilities must sum to at most 1")
        return self


class AdjustmentRule(_Model):
    id: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]
    kind: AdjustmentKind
    label: str
    directions: tuple[Direction, ...]
    # Absolute cap per currency in major units. A currency absent from the map means the rule
    # does not apply to amounts in that currency (no implicit conversion).
    max_abs: Mapping[str, Decimal]
    # Cap as a fraction of the bank amount; None means only the absolute cap applies.
    max_rate: Annotated[Decimal, Field(gt=0, lt=1)] | None = None
    # Only applies when the bank description matches (e.g. card processors that net fees).
    description_regex: str | None = None
    penalty_millibits: NonNegInt
    # Early-payment discount specifics.
    rounding: RoundingMode = "half_up"
    tolerance_minor: NonNegInt = 0
    grace_days: NonNegInt = 0

    @model_validator(mode="after")
    def _consistent(self) -> AdjustmentRule:
        if not self.directions:
            raise ValueError(f"adjustment rule {self.id!r} applies to no direction")
        for direction in self.directions:
            adjustment_sign(self.kind, direction)  # raises for undefined combinations
        if self.description_regex is not None:
            _compile(self.description_regex, f"adjustment rule {self.id!r}")
        for code, amount in self.max_abs.items():
            if code not in DEFAULT_REGISTRY and not re.fullmatch(r"[A-Z]{3}", code):
                raise ValueError(f"adjustment rule {self.id!r}: bad currency {code!r}")
            if amount < 0:
                raise ValueError(f"adjustment rule {self.id!r}: negative cap for {code}")
        return self


class ClassificationRules(_Model):
    propose_min_millibits: int
    margin_min_millibits: PosInt
    suggest_min_millibits: int
    max_alternatives: Annotated[int, Field(ge=1, le=10)] = 3

    @model_validator(mode="after")
    def _order(self) -> ClassificationRules:
        if self.suggest_min_millibits > self.propose_min_millibits:
            raise ValueError("suggest_min_millibits must not exceed propose_min_millibits")
        return self


class DuplicateRules(_Model):
    item_amount_tolerance_minor: NonNegInt = 0
    item_amount_tolerance_rate: Annotated[Decimal, Field(ge=0, lt=1)] = Decimal(0)
    item_date_window_days: NonNegInt = 7
    item_doc_number_max_edit_distance: Annotated[int, Field(ge=0, le=3)] = 1
    txn_date_window_days: NonNegInt = 3
    quarantine_items: bool = True


class SolverRules(_Model):
    random_seed: NonNegInt = 0
    # CP-SAT *deterministic* time units (not wall-clock), so budgets do not make results depend
    # on machine speed or load.
    max_deterministic_time_per_component: Annotated[Decimal, Field(gt=0)]
    max_deterministic_time_per_margin: Annotated[Decimal, Field(gt=0)]
    fast_path_one_to_one: bool = True


class ApprovalRules(_Model):
    # |bank amount| >= threshold (major units, per currency) requires two distinct approvers.
    four_eyes_threshold: Mapping[str, Decimal] = Field(default_factory=dict)
    four_eyes_for_writeoffs: bool = True
    separate_preparer_and_approver: bool = True


# --------------------------------------------------------------------------------------------
# Rule set
# --------------------------------------------------------------------------------------------


class Ruleset(_Model):
    meta: Meta
    extra_currencies: Mapping[str, Annotated[int, Field(ge=0, le=4)]] = Field(default_factory=dict)
    normalization: NormalizationRules
    entities: EntityRules
    candidates: CandidateRules
    scoring: ScoringRules
    patterns: PatternRules
    adjustments: tuple[AdjustmentRule, ...] = ()
    classification: ClassificationRules
    duplicates: DuplicateRules = DuplicateRules()
    solver: SolverRules
    approval: ApprovalRules = ApprovalRules()

    @model_validator(mode="after")
    def _unique_adjustments(self) -> Ruleset:
        ids = [rule.id for rule in self.adjustments]
        if len(set(ids)) != len(ids):
            raise ValueError("adjustment rule ids must be unique")
        return self

    # -- identity ---------------------------------------------------------------------------

    @cached_property
    def content_hash(self) -> str:
        return digest(self.model_dump(mode="python"))

    @cached_property
    def ruleset_id(self) -> str:
        return f"{self.meta.name}@{self.meta.version}#{self.content_hash[:12]}"

    # -- derived tables -----------------------------------------------------------------------

    @cached_property
    def currency_registry(self) -> CurrencyRegistry:
        return DEFAULT_REGISTRY.extended(self.extra_currencies)

    @cached_property
    def _levels(self) -> Mapping[tuple[str, str], FeatureLevel]:
        return {(f.name, lvl.level): lvl for f in self.scoring.features for lvl in f.levels}

    def level(self, feature: str, level: str) -> FeatureLevel:
        try:
            return self._levels[(feature, level)]
        except KeyError:
            raise KeyError(f"no level {feature}/{level} in rule set {self.ruleset_id}") from None

    def weight(self, feature: str, level: str) -> int:
        """Configured weight ``log2(m/u)`` in millibits for a fixed-u level."""
        if (feature, level) in COMPUTED_U_LEVELS:
            raise ValueError(f"{feature}/{level} has a computed u; use weight_with_u")
        lvl = self.level(feature, level)
        return fs_weight_millibits(lvl.m, lvl.u)

    def weight_with_u(self, feature: str, level: str, u: Decimal) -> int:
        """Weight for a computed-u level: ``log2(m / min(u, u_cap))`` in millibits."""
        lvl = self.level(feature, level)
        return fs_weight_millibits(lvl.m, min(Decimal(u), lvl.u))

    @cached_property
    def prior_millibits(self) -> int:
        return prior_millibits(self.scoring.prior_match_probability)

    def group_size_penalty_millibits(self, size: int) -> int:
        """``log2(p_size / p_1)`` in millibits (<= 0 when larger groups are rarer)."""
        probs = self.patterns.group_size_probabilities
        if not 1 <= size <= len(probs):
            raise ValueError(f"group size {size} outside 1..{len(probs)}")
        return log2_millibits(probs[size - 1] / probs[0])

    def adjustment_rule(self, rule_id: str) -> AdjustmentRule:
        for rule in self.adjustments:
            if rule.id == rule_id:
                return rule
        raise KeyError(f"no adjustment rule {rule_id!r} in rule set {self.ruleset_id}")

    def qualified_rule_id(self, rule_id: str) -> str:
        """Adjustment rule identity recorded on proposals: ``<ruleset_id>/<rule id>``."""
        self.adjustment_rule(rule_id)
        return f"{self.ruleset_id}/{rule_id}"


# --------------------------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------------------------


def parse_ruleset(text: str, *, source: str = "<string>") -> Ruleset:
    """Parse and validate TOML rule-set text. Errors name the offending key path."""
    try:
        data: dict[str, Any] = tomllib.loads(text, parse_float=Decimal)
    except tomllib.TOMLDecodeError as exc:
        raise RulesetError(source, f"invalid TOML: {exc}") from exc
    try:
        return Ruleset.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
        raise RulesetError(source, problems) from exc


def load_ruleset(path: Path) -> Ruleset:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RulesetError(str(path), f"cannot read rule set: {exc}") from exc
    return parse_ruleset(text, source=str(path))
