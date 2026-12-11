"""Typed decoding of canonical JSON back into domain dataclasses.

``ledger.canonical`` encodes; this module decodes, driven by dataclass type hints. Together they
round-trip every domain and contract record (``decode(T, to_canonical(x)) == x``), which is what
makes stored run inputs re-derivable and result files re-readable.

Supported annotations: dataclasses, ``Money``, ``Decimal``, ``date``, ``datetime``, ``UUID``,
``Enum`` subclasses, ``str``/``int``/``bool``, ``X | None``, ``tuple[X, ...]``, ``tuple[X, Y]``,
``frozenset[X]``, ``Mapping[str, X]`` / ``dict[str, X]``, ``Literal[...]`` and ``Any``.
"""

from __future__ import annotations

import dataclasses
import json
import types
import typing
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from functools import cache
from typing import Any, get_args, get_origin
from uuid import UUID

from ledger.canonical import canonical_json, to_canonical
from ledger.money import Money


class DecodeError(ValueError):
    def __init__(self, path: str, problem: str) -> None:
        super().__init__(f"{path or '<root>'}: {problem}")
        self.path = path


@cache
def _hints(cls: type) -> dict[str, Any]:
    return typing.get_type_hints(cls)


def _decode(tp: Any, value: Any, path: str) -> Any:
    if tp is Any:
        return value
    origin = get_origin(tp)
    if origin is typing.Union or origin is types.UnionType:
        args = get_args(tp)
        if value is None and type(None) in args:
            return None
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            return _decode(non_none[0], value, path)
        errors = []
        for candidate in non_none:
            try:
                return _decode(candidate, value, path)
            except (DecodeError, TypeError, ValueError) as exc:
                errors.append(str(exc))
        raise DecodeError(path, f"no union member matched: {errors}")
    if origin is typing.Literal:
        if value not in get_args(tp):
            raise DecodeError(path, f"{value!r} not in {get_args(tp)}")
        return value
    if origin is tuple:
        args = get_args(tp)
        if not isinstance(value, list):
            raise DecodeError(path, "expected array")
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(_decode(args[0], v, f"{path}[{i}]") for i, v in enumerate(value))
        if len(args) != len(value):
            raise DecodeError(path, f"expected {len(args)} elements")
        pairs = enumerate(zip(args, value, strict=True))
        return tuple(_decode(a, v, f"{path}[{i}]") for i, (a, v) in pairs)
    if origin in (frozenset, set):
        (arg,) = get_args(tp)
        if not isinstance(value, list):
            raise DecodeError(path, "expected array")
        return frozenset(_decode(arg, v, f"{path}[{i}]") for i, v in enumerate(value))
    if origin in (Mapping, dict, typing.Mapping) or tp in (Mapping, dict):
        key_tp, val_tp = get_args(tp) or (str, Any)
        if not isinstance(value, dict):
            raise DecodeError(path, "expected object")
        return {
            _decode(key_tp, k, f"{path}.<key>"): _decode(val_tp, v, f"{path}.{k}")
            for k, v in value.items()
        }
    if not isinstance(tp, type):
        raise DecodeError(path, f"unsupported annotation {tp!r}")
    if tp is Money:
        if not isinstance(value, dict) or set(value) != {"currency", "minor"}:
            raise DecodeError(path, "expected {currency, minor}")
        return Money(_decode(int, value["minor"], path + ".minor"), value["currency"])
    if issubclass(tp, Enum):
        try:
            return tp(value)
        except ValueError as exc:
            raise DecodeError(path, str(exc)) from None
    if tp is bool:
        if not isinstance(value, bool):
            raise DecodeError(path, "expected boolean")
        return value
    if tp is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise DecodeError(path, "expected integer")
        return value
    if tp is str:
        if not isinstance(value, str):
            raise DecodeError(path, "expected string")
        return value
    if tp is Decimal:
        if not isinstance(value, str):
            raise DecodeError(path, "expected decimal string")
        return Decimal(value)
    if tp is datetime:
        if not isinstance(value, str) or not value.endswith("Z"):
            raise DecodeError(path, "expected UTC timestamp ending in Z")
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    if tp is date:
        if not isinstance(value, str):
            raise DecodeError(path, "expected ISO date")
        return date.fromisoformat(value)
    if tp is UUID:
        return UUID(value)
    if dataclasses.is_dataclass(tp):
        if not isinstance(value, dict):
            raise DecodeError(path, f"expected object for {tp.__name__}")
        hints = _hints(tp)
        kwargs: dict[str, Any] = {}
        known = set()
        for f in dataclasses.fields(tp):
            if f.name.startswith("_") or f.metadata.get("canonical", True) is False:
                continue
            known.add(f.name)
            if f.name in value:
                kwargs[f.name] = _decode(hints[f.name], value[f.name], f"{path}.{f.name}")
            elif f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
                raise DecodeError(path, f"missing field {f.name!r}")
        unknown = set(value) - known
        if unknown:
            raise DecodeError(path, f"unknown fields {sorted(unknown)} for {tp.__name__}")
        return tp(**kwargs)
    raise DecodeError(path, f"unsupported type {tp.__name__}")


def decode[T](tp: type[T], value: Any) -> T:
    """Decode plain JSON structures (as produced by ``to_canonical``) into ``tp``."""
    result: T = _decode(tp, value, "")
    return result


def decode_json[T](tp: type[T], data: bytes | str) -> T:
    """Decode canonical JSON text. Numbers with a fraction are rejected (money is never float)."""

    def no_float(text: str) -> Any:
        raise DecodeError("", f"binary float literal {text!r} is not allowed")

    return decode(tp, json.loads(data, parse_float=no_float))


def encode(value: Any) -> bytes:
    """Canonical JSON bytes (alias of ``ledger.canonical.canonical_json``)."""
    return canonical_json(value)


def to_plain(value: Any) -> Any:
    """Plain JSON-compatible structure (alias of ``ledger.canonical.to_canonical``)."""
    return to_canonical(value)
