"""Exact, currency-aware money.

Amounts are integers in the currency's minor unit (cents for USD, yen for JPY, fils for KWD).
``Decimal`` is accepted only at the boundary and must be exactly representable in minor units:
nothing in this module rounds implicitly. Binary floats are rejected everywhere.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal
from types import MappingProxyType
from typing import Final, Literal

from ledger.errors import CurrencyMismatchError, MoneyPrecisionError, UnknownCurrencyError

RoundingMode = Literal["floor", "ceiling", "half_up", "half_even"]

_ROUNDING: Final[Mapping[RoundingMode, str]] = MappingProxyType(
    {
        "floor": ROUND_FLOOR,
        "ceiling": ROUND_CEILING,
        "half_up": ROUND_HALF_UP,
        "half_even": ROUND_HALF_EVEN,
    }
)

_CODE_RE: Final = re.compile(r"^[A-Z]{3}$")

# ISO 4217 minor-unit exponents. Codes not listed are rejected unless a rule set registers them
# explicitly (see ``CurrencyRegistry.extended``); guessing an exponent would corrupt amounts.
_EXPONENT_0: Final = frozenset(
    "BIF CLP DJF GNF ISK JPY KMF KRW PYG RWF UGX UYI VND VUV XAF XOF XPF".split()
)
_EXPONENT_3: Final = frozenset("BHD IQD JOD KWD LYD OMR TND".split())
_EXPONENT_4: Final = frozenset("CLF UYW".split())
_EXPONENT_2: Final = frozenset(
    """
    AED AFN ALL AMD AOA ARS AUD AWG AZN BAM BBD BDT BGN BMD BND BOB BRL BSD BTN BWP BYN BZD
    CAD CDF CHF CNY COP CRC CUP CVE CZK DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP
    GMD GTQ GYD HKD HNL HTG HUF IDR ILS INR IRR JMD KES KGS KHR KPW KYD KZT LAK LBP LKR LRD
    LSL MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN NAD NGN NIO NOK NPR NZD PAB
    PEN PGK PHP PKR PLN QAR RON RSD RUB SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC
    SYP SZL THB TJS TMT TOP TRY TTD TWD TZS UAH USD UYU UZS VES WST XCD XCG YER ZAR ZMW ZWG
    """.split()
)


def _builtin_exponents() -> dict[str, int]:
    table: dict[str, int] = {}
    for codes, exponent in ((_EXPONENT_0, 0), (_EXPONENT_2, 2), (_EXPONENT_3, 3), (_EXPONENT_4, 4)):
        for code in codes:
            table[code] = exponent
    return table


@dataclass(frozen=True, slots=True)
class Currency:
    code: str
    exponent: int

    @property
    def quantum(self) -> Decimal:
        """Smallest representable amount, e.g. Decimal('0.01') for exponent 2."""
        return Decimal(1).scaleb(-self.exponent)


class CurrencyRegistry:
    """Immutable mapping of currency code to minor-unit exponent."""

    __slots__ = ("_table",)

    def __init__(self, table: Mapping[str, int]) -> None:
        for code, exponent in table.items():
            if not _CODE_RE.match(code):
                raise UnknownCurrencyError(code, "currency codes are three upper-case letters")
            if not 0 <= exponent <= 4:
                raise UnknownCurrencyError(code, f"unsupported minor-unit exponent {exponent}")
        self._table: Mapping[str, int] = MappingProxyType(dict(table))

    def get(self, code: str) -> Currency:
        exponent = self._table.get(code)
        if exponent is None:
            raise UnknownCurrencyError(code, "not an ISO 4217 code known to this registry")
        return Currency(code, exponent)

    def __contains__(self, code: object) -> bool:
        return code in self._table

    def extended(self, extra: Mapping[str, int]) -> CurrencyRegistry:
        """A registry with additional codes. Redefining a built-in exponent is refused."""
        merged = dict(self._table)
        for code, exponent in extra.items():
            if code in merged and merged[code] != exponent:
                raise UnknownCurrencyError(
                    code, f"exponent {exponent} conflicts with registered exponent {merged[code]}"
                )
            merged[code] = exponent
        return CurrencyRegistry(merged)


DEFAULT_REGISTRY: Final = CurrencyRegistry(_builtin_exponents())


def _check_code(currency: str) -> None:
    if not isinstance(currency, str) or not _CODE_RE.match(currency):
        raise UnknownCurrencyError(str(currency), "currency codes are three upper-case letters")


@dataclass(frozen=True, slots=True)
class Money:
    """An exact amount: an integer count of minor units in one currency.

    Ordering and arithmetic are defined only between amounts of the same currency; mixing
    currencies raises ``CurrencyMismatchError`` rather than returning a meaningless result.
    """

    minor: int
    currency: str

    def __post_init__(self) -> None:
        if type(self.minor) is not int:
            raise TypeError(f"Money.minor must be int, got {type(self.minor).__name__}")
        _check_code(self.currency)

    # -- construction -----------------------------------------------------------------------

    @classmethod
    def zero(cls, currency: str) -> Money:
        return cls(0, currency)

    @classmethod
    def from_decimal(
        cls,
        value: Decimal | str | int,
        currency: str,
        *,
        registry: CurrencyRegistry = DEFAULT_REGISTRY,
    ) -> Money:
        """Convert a major-unit decimal amount. Refuses values finer than the minor unit."""
        if isinstance(value, (float, bool)):
            raise TypeError("binary floats and booleans are not accepted as money")
        if isinstance(value, str):
            try:
                value = Decimal(value.strip())
            except ArithmeticError as exc:
                raise MoneyPrecisionError(f"not a decimal amount: {value!r}") from exc
        dec = Decimal(value)
        if not dec.is_finite():
            raise MoneyPrecisionError(f"amount is not finite: {value!r}")
        cur = registry.get(currency)
        scaled = dec.scaleb(cur.exponent)
        if scaled != scaled.to_integral_value():
            raise MoneyPrecisionError(
                f"{value} has more precision than {currency} allows ({cur.exponent} decimals)"
            )
        return cls(int(scaled), currency)

    # -- conversion -------------------------------------------------------------------------

    def to_decimal(self, *, registry: CurrencyRegistry = DEFAULT_REGISTRY) -> Decimal:
        cur = registry.get(self.currency)
        return Decimal(self.minor).scaleb(-cur.exponent)

    def format(self, *, registry: CurrencyRegistry = DEFAULT_REGISTRY) -> str:
        cur = registry.get(self.currency)
        return f"{self.to_decimal(registry=registry):.{cur.exponent}f} {self.currency}"

    def scale(
        self,
        rate: Decimal,
        *,
        rounding: RoundingMode,
    ) -> Money:
        """``self * rate`` rounded to the minor unit with an explicit rounding mode.

        Used for percentage rules (early-payment discounts, percentage caps). The caller names
        the rounding mode so every rounding decision is visible at the call site.
        """
        if not isinstance(rate, Decimal):  # runtime guard for untyped callers
            raise TypeError("rate must be Decimal")
        product = Decimal(self.minor) * rate
        return Money(int(product.to_integral_value(rounding=_ROUNDING[rounding])), self.currency)

    # -- arithmetic -------------------------------------------------------------------------

    def _same(self, other: Money) -> None:
        if not isinstance(other, Money):
            raise TypeError(f"cannot combine Money with {type(other).__name__}")
        if other.currency != self.currency:
            raise CurrencyMismatchError(self.currency, other.currency)

    def __add__(self, other: Money) -> Money:
        self._same(other)
        return Money(self.minor + other.minor, self.currency)

    def __sub__(self, other: Money) -> Money:
        self._same(other)
        return Money(self.minor - other.minor, self.currency)

    def __neg__(self) -> Money:
        return Money(-self.minor, self.currency)

    def __abs__(self) -> Money:
        return Money(abs(self.minor), self.currency)

    def __lt__(self, other: Money) -> bool:
        self._same(other)
        return self.minor < other.minor

    def __le__(self, other: Money) -> bool:
        self._same(other)
        return self.minor <= other.minor

    def __gt__(self, other: Money) -> bool:
        self._same(other)
        return self.minor > other.minor

    def __ge__(self, other: Money) -> bool:
        self._same(other)
        return self.minor >= other.minor

    @property
    def is_zero(self) -> bool:
        return self.minor == 0

    @property
    def sign(self) -> int:
        return (self.minor > 0) - (self.minor < 0)

    def __str__(self) -> str:
        try:
            return self.format()
        except UnknownCurrencyError:
            return f"{self.minor} minor units {self.currency}"


def money_sum(values: Iterable[Money], currency: str) -> Money:
    """Sum amounts that must all be in ``currency``. An empty iterable sums to zero."""
    total = 0
    for value in values:
        if value.currency != currency:
            raise CurrencyMismatchError(currency, value.currency)
        total += value.minor
    return Money(total, currency)


_AMOUNT_BODY_RE: Final = re.compile(r"^\d+(?:\.\d+)?$")


def parse_amount_text(
    text: str,
    *,
    decimal_separator: str = ".",
    group_separator: str | None = ",",
) -> Decimal:
    """Parse a human-formatted amount into an exact ``Decimal``.

    Accepts a leading sign, a trailing minus (``123.45-``) and accounting parentheses
    (``(123.45)``). Group separators are removed only when configured. Anything else -- currency
    symbols, letters, multiple decimal separators -- is rejected rather than guessed at.
    """
    if decimal_separator == group_separator:
        raise ValueError("decimal and group separators must differ")
    raw = text.strip()
    if not raw:
        raise MoneyPrecisionError("empty amount")
    negative = False
    if raw.startswith("(") and raw.endswith(")"):
        negative, raw = True, raw[1:-1].strip()
    if raw.endswith("-"):
        negative, raw = (not negative), raw[:-1].strip()
    if raw[:1] in "+-":
        negative, raw = (raw[0] == "-") != negative, raw[1:].strip()
    if group_separator:
        raw = raw.replace(group_separator, "")
    if decimal_separator != ".":
        if "." in raw:
            raise MoneyPrecisionError(f"unexpected '.' in amount {text!r}")
        raw = raw.replace(decimal_separator, ".")
    if not _AMOUNT_BODY_RE.match(raw):
        raise MoneyPrecisionError(f"not an amount: {text!r}")
    value = Decimal(raw)
    return -value if negative else value
