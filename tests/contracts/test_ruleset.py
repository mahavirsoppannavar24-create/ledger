from __future__ import annotations

from decimal import Decimal

import pytest

from ledger.config.ruleset import (
    COMPUTED_U_LEVELS,
    FEATURE_LEVELS,
    Ruleset,
    fs_weight_millibits,
    log2_millibits,
    parse_ruleset,
)
from ledger.domain import AdjustmentKind, Direction, adjustment_sign
from ledger.errors import RulesetError
from testkit.builders import EXAMPLE_RULESET


def test_example_ruleset_is_complete(ruleset: Ruleset) -> None:
    assert ruleset.ruleset_id.startswith("default@1.3.0#")
    for feature, levels in FEATURE_LEVELS.items():
        for level in levels:
            assert ruleset.level(feature, level).m > 0


def test_ruleset_id_changes_with_content() -> None:
    text = EXAMPLE_RULESET.read_text(encoding="utf-8")
    a = parse_ruleset(text)
    b = parse_ruleset(text.replace("margin_min_millibits = 3000", "margin_min_millibits = 3001"))
    assert a.ruleset_id != b.ruleset_id
    assert a.meta.version == b.meta.version


def test_log2_millibits_is_exact_integer_arithmetic() -> None:
    assert log2_millibits(Decimal(2)) == 1000
    assert log2_millibits(Decimal("0.5")) == -1000
    assert log2_millibits(Decimal(1024)) == 10_000
    assert fs_weight_millibits(Decimal("0.9"), Decimal("0.0009")) == log2_millibits(Decimal(1000))


def test_computed_u_levels_refuse_static_weight(ruleset: Ruleset) -> None:
    for feature, level in COMPUTED_U_LEVELS:
        with pytest.raises(ValueError, match="computed"):
            ruleset.weight(feature, level)
    capped = ruleset.weight_with_u("amount", "exact", Decimal("0.99"))
    assert capped == fs_weight_millibits(Decimal("0.80"), Decimal("0.50"))


def test_group_size_penalty_is_relative_to_singletons(ruleset: Ruleset) -> None:
    assert ruleset.group_size_penalty_millibits(1) == 0
    assert ruleset.group_size_penalty_millibits(2) < 0


def test_errors_name_the_key_path() -> None:
    text = EXAMPLE_RULESET.read_text(encoding="utf-8").replace(
        "strong_permille = 900", "strong_permille = 700"
    )
    with pytest.raises(RulesetError, match="entities"):
        parse_ruleset(text, source="bad.toml")


def test_adjustment_direction_must_be_defined() -> None:
    text = EXAMPLE_RULESET.read_text(encoding="utf-8").replace(
        'kind = "short_pay_writeoff"\nlabel = "Small short payment written off"\n'
        'directions = ["receivable"]',
        'kind = "short_pay_writeoff"\nlabel = "Small short payment written off"\n'
        'directions = ["payable"]',
    )
    with pytest.raises(RulesetError, match="adjustments"):
        parse_ruleset(text)


def test_adjustment_rules_are_qualified_by_ruleset(ruleset: Ruleset) -> None:
    assert ruleset.qualified_rule_id("wire-fee-in") == f"{ruleset.ruleset_id}/wire-fee-in"
    with pytest.raises(KeyError):
        ruleset.qualified_rule_id("nope")


@pytest.mark.parametrize(
    ("kind", "direction", "sign"),
    [
        (AdjustmentKind.BANK_FEE, Direction.RECEIVABLE, 1),
        (AdjustmentKind.BANK_FEE, Direction.PAYABLE, -1),
        (AdjustmentKind.EARLY_PAYMENT_DISCOUNT, Direction.RECEIVABLE, 1),
        (AdjustmentKind.EARLY_PAYMENT_DISCOUNT, Direction.PAYABLE, 1),
        (AdjustmentKind.SHORT_PAY_WRITEOFF, Direction.RECEIVABLE, 1),
        (AdjustmentKind.OVERPAYMENT, Direction.RECEIVABLE, -1),
        (AdjustmentKind.OVERPAYMENT, Direction.PAYABLE, -1),
    ],
)
def test_adjustment_sign_table(kind: AdjustmentKind, direction: Direction, sign: int) -> None:
    assert adjustment_sign(kind, direction) == sign
