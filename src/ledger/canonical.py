"""Canonical serialization and content digests.

One byte representation per value, so that hashes are stable across processes, machines and
Python versions. Used for the audit hash chain, run input/output digests, rule-set identities and
deterministic proposal identifiers.

Encoding rules (a strict subset of RFC 8785 JSON canonicalization, plus typed conversions):

* objects: keys must be ``str``; emitted sorted by code point; no insignificant whitespace;
* ``int`` -> JSON integer; ``bool`` -> ``true``/``false``; ``None`` -> ``null``;
* ``float`` -> **rejected** (binary floats never enter a digest);
* ``Decimal`` -> JSON string in fixed-point notation with trailing zeros removed (``"1.5"``,
  ``"100"``, ``"-0.25"``); ``Decimal('1.50')`` and ``Decimal('1.5')`` encode identically;
* ``date`` -> ``"YYYY-MM-DD"``; ``datetime`` -> must be timezone-aware, encoded in UTC as
  ``"YYYY-MM-DDTHH:MM:SS.ffffffZ"``;
* ``Enum`` -> its value; ``UUID`` -> lower-case hyphenated string;
* ``Money`` -> ``{"currency": ..., "minor": ...}``;
* dataclass instances -> object of their fields (fields named with a leading underscore and
  fields whose metadata sets ``canonical=False`` are omitted);
* ``tuple``/``list`` -> array in order; ``set``/``frozenset`` -> array sorted by the canonical
  encoding of the elements;
* ``Mapping`` -> object (keys must be ``str`` or ``StrEnum``).

Strings are emitted with ``ensure_ascii=False`` and encoded as UTF-8.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Final
from uuid import UUID

from ledger.money import Money

DIGEST_ALGORITHM: Final = "sha256"


def _decimal_text(value: Decimal) -> str:
    if not value.is_finite():
        raise TypeError(f"non-finite Decimal cannot be canonicalized: {value!r}")
    if value.is_zero():
        return "0"
    return format(value.normalize(), "f")


def to_canonical(value: Any) -> Any:
    """Convert ``value`` to plain JSON-compatible structures following the module rules."""
    if value is None or isinstance(value, bool | str):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        raise TypeError("binary floats are not allowed in canonical data")
    if isinstance(value, Decimal):
        return _decimal_text(value)
    if isinstance(value, Enum):
        return to_canonical(value.value)
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise TypeError("naive datetimes are not allowed in canonical data")
        return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Money):
        return {"currency": value.currency, "minor": value.minor}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        out: dict[str, Any] = {}
        for f in dataclasses.fields(value):
            if f.name.startswith("_") or f.metadata.get("canonical", True) is False:
                continue
            out[f.name] = to_canonical(getattr(value, f.name))
        return out
    if isinstance(value, Mapping):
        mapped: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = raw_key.value if isinstance(raw_key, Enum) else raw_key
            if not isinstance(key, str):
                raise TypeError(f"canonical object keys must be str, got {type(key).__name__}")
            if key in mapped:
                raise TypeError(f"canonical object key {key!r} occurs twice")
            mapped[key] = to_canonical(item)
        return mapped
    if isinstance(value, tuple | list):
        return [to_canonical(v) for v in value]
    if isinstance(value, set | frozenset):
        encoded = [to_canonical(v) for v in value]
        return sorted(encoded, key=canonical_json)
    raise TypeError(f"type {type(value).__name__} is not canonicalizable")


def canonical_json(value: Any) -> bytes:
    """Canonical UTF-8 JSON bytes for ``value``."""
    plain = to_canonical(value)
    return json.dumps(
        plain, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest(value: Any) -> str:
    """Hex SHA-256 of the canonical encoding of ``value``."""
    return sha256_hex(canonical_json(value))


def content_id(prefix: str, *parts: Any, length: int = 24) -> str:
    """Deterministic identifier ``<prefix>_<hex>`` derived from canonical ``parts``.

    Used for engine-produced identities (proposals, exceptions, components, patterns) so that
    re-running the same input yields the same identifiers.
    """
    if not prefix.isidentifier():
        raise ValueError(f"invalid id prefix {prefix!r}")
    return f"{prefix}_{digest(list(parts))[:length]}"


def chain_hash(prev_hash: bytes, body: bytes) -> bytes:
    """Audit hash-chain link: ``sha256(prev_hash || body)``.

    The database trigger in migration 0001 computes the same function with the built-in
    ``sha256(bytea)``; both sides must agree byte for byte.
    """
    return hashlib.sha256(prev_hash + body).digest()


def genesis_hash(workspace_id: UUID) -> bytes:
    """First ``prev_hash`` of a workspace chain. Mirrors ``ledger.genesis_hash(uuid)`` in SQL."""
    return hashlib.sha256(f"ledger-genesis:{workspace_id}".encode()).digest()
