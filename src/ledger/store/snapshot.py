"""Run input snapshots: the exact ``EngineInput`` a run was computed from.

The snapshot is the canonical JSON of the *canonicalised* input (every collection in the
engine's id order), so its SHA-256 is byte-for-byte the engine's ``RunResult.input_digest``.
That lets ``persist_result`` refuse a result computed from anything other than the stored
snapshot, and lets a stored run be re-derived later and diffed (``output_digest``).

The database re-checks ``sha256(body) = input_digest`` with a constraint; ``decode_snapshot``
checks it again on the way out, so a snapshot altered out of band is detected on read.
"""

from __future__ import annotations

from dataclasses import dataclass

from ledger.canonical import canonical_json, sha256_hex
from ledger.codec import DecodeError, decode_json
from ledger.domain import EngineInput
from ledger.engine.pipeline import canonicalize_input
from ledger.errors import DefectError


@dataclass(frozen=True, slots=True)
class Snapshot:
    body: str  # canonical JSON text (UTF-8 when encoded)
    digest: str  # hex sha256 of the UTF-8 body


def encode_snapshot(engine_input: EngineInput) -> Snapshot:
    data = canonical_json(canonicalize_input(engine_input))
    return Snapshot(body=data.decode("utf-8"), digest=sha256_hex(data))


def decode_snapshot(body: str, expected_digest: str) -> EngineInput:
    actual = sha256_hex(body.encode("utf-8"))
    if actual != expected_digest:
        raise DefectError(
            f"run input snapshot digest mismatch (stored {expected_digest[:12]}, "
            f"computed {actual[:12]}): the snapshot was altered"
        )
    try:
        return decode_json(EngineInput, body)
    except DecodeError as exc:
        raise DefectError(f"run input snapshot does not decode: {exc}") from exc
