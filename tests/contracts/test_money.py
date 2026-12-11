from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ledger.errors import CurrencyMismatchError, MoneyPrecisionError, UnknownCurrencyError
from ledger.money import DEFAULT_REGISTRY, Money, money_sum, parse_amount_text


def test_from_decimal_uses_currency_exponent() -> None:
    assert Money.from_decimal(Decimal("12.34"), "USD").minor == 1234
    assert Money.from_decimal(Decimal("1234"), "JPY").minor == 1234
    assert Money.from_decimal(Decimal("1.234"), "KWD").minor == 1234


def test_excess_precision_is_refused_not_rounded() -> None:
    with pytest.raises(MoneyPrecisionError):
        Money.from_decimal(Decimal("0.001"), "USD")
    with pytest.raises(MoneyPrecisionError):
        Money.from_decimal(Decimal("1.5"), "JPY")


def test_floats_are_refused() -> None:
    with pytest.raises(TypeError):
        Money.from_decimal(0.1, "USD")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        Money(1.0, "USD")  # type: ignore[arg-type]


def test_unknown_currency_is_refused() -> None:
    with pytest.raises(UnknownCurrencyError):
        Money.from_decimal(Decimal(1), "ZZZ")


def test_arithmetic_requires_same_currency() -> None:
    a = Money(100, "USD")
    assert (a + Money(5, "USD")).minor == 105
    assert (-a).minor == -100
    assert abs(Money(-7, "USD")).minor == 7
    with pytest.raises(CurrencyMismatchError):
        _ = a + Money(5, "EUR")
    with pytest.raises(CurrencyMismatchError):
        _ = a < Money(5, "EUR")


def test_scale_names_its_rounding() -> None:
    invoice = Money(10_005, "USD")  # 100.05
    assert invoice.scale(Decimal("0.02"), rounding="half_up").minor == 200  # 2.001 -> 2.00
    assert invoice.scale(Decimal("0.025"), rounding="half_even").minor == 250  # 250.125 -> 250
    assert invoice.scale(Decimal("0.025"), rounding="ceiling").minor == 251


def test_money_sum_of_nothing_is_zero_in_that_currency() -> None:
    assert money_sum([], "EUR") == Money.zero("EUR")
    assert money_sum([Money(1, "EUR"), Money(2, "EUR")], "EUR").minor == 3


@pytest.mark.parametrize(
    ("text", "kwargs", "expected"),
    [
        ("1,234.56", {}, Decimal("1234.56")),
        ("(1,234.56)", {}, Decimal("-1234.56")),
        ("1234.56-", {}, Decimal("-1234.56")),
        ("-0.01", {}, Decimal("-0.01")),
        ("1.234,56", {"decimal_separator": ",", "group_separator": "."}, Decimal("1234.56")),
        ("1 234,56", {"decimal_separator": ",", "group_separator": " "}, Decimal("1234.56")),
    ],
)
def test_parse_amount_text(text: str, kwargs: dict[str, str], expected: Decimal) -> None:
    assert parse_amount_text(text, **kwargs) == expected


@pytest.mark.parametrize("text", ["", "$12.00", "12.00.1", "1e5", "abc", "12,34.5,6x"])
def test_parse_amount_text_rejects_ambiguous_input(text: str) -> None:
    with pytest.raises(MoneyPrecisionError):
        parse_amount_text(text)


@given(
    minor=st.integers(min_value=-(10**15), max_value=10**15),
    currency=st.sampled_from(["USD", "JPY", "KWD", "EUR", "CLF"]),
)
def test_decimal_round_trip_is_exact(minor: int, currency: str) -> None:
    m = Money(minor, currency)
    assert Money.from_decimal(m.to_decimal(), currency) == m
    assert m.to_decimal().as_tuple().exponent == -DEFAULT_REGISTRY.get(currency).exponent
