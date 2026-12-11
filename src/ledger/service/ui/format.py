"""Template filters: money, bits, timestamps, identifiers. Pure functions, no locale."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from ledger.errors import MoneyError
from ledger.money import Money

# U+2212: a true minus sign, as wide as a plus sign in tabular figures.
MINUS = chr(0x2212)


def money(value: Money | None) -> str:
    if value is None:
        return "-"
    try:
        return value.format()
    except MoneyError:
        return f"{value.minor} minor units {value.currency}"


def signed_money(value: Money | None) -> str:
    if value is None:
        return "-"
    text = money(abs(value))
    return f"{MINUS}{text}" if value.minor < 0 else f"+{text}"


def bits(millibits: int | None) -> str:
    """Integer millibits as signed bits with three decimals (no float arithmetic)."""
    if millibits is None:
        return "-"
    sign = MINUS if millibits < 0 else "+"
    magnitude = abs(millibits)
    return f"{sign}{magnitude // 1000}.{magnitude % 1000:03d}"


def decimal(value: Decimal | None) -> str:
    if value is None:
        return "-"
    return format(value.normalize(), "f") if value != 0 else "0"


def timestamp(value: datetime | None) -> str:
    if value is None:
        return "-"
    return value.strftime("%Y-%m-%d %H:%M UTC") if value.utcoffset() is not None else str(value)


def short(identifier: str | None, width: int = 14) -> str:
    """``item_0123456789abcdef`` -> ``item_01234567``; uuids keep their first block."""
    if not identifier:
        return "-"
    prefix, sep, rest = identifier.partition("_")
    if sep and prefix.isalpha():
        return f"{prefix}_{rest[: max(width - len(prefix) - 1, 6)]}"
    return identifier[:8] if len(identifier) == 36 and identifier[8] == "-" else identifier


def label(value: str) -> str:
    """``partially_approved`` -> ``Partially approved``."""
    text = value.replace("_", " ").replace(".", " ")
    return text[:1].upper() + text[1:]


FILTERS = {
    "money": money,
    "signed_money": signed_money,
    "bits": bits,
    "decimal": decimal,
    "timestamp": timestamp,
    "short": short,
    "label": label,
}
