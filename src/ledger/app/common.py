"""Helpers shared by the use-case modules."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from functools import lru_cache
from typing import Final

from ledger.config.ruleset import Ruleset, parse_ruleset
from ledger.contracts.engine import Normalizer, PipelineOptions
from ledger.contracts.store import RulesetRecord, UnitOfWork
from ledger.domain import Actor, Counterparty
from ledger.engine.registry import DEFAULT_FACTORIES, StageFactory, resolve_factory
from ledger.errors import ConflictError, DefectError, NotFound

WORKER_ACTOR: Final = Actor.system("worker")
WEBHOOK_ACTOR: Final = Actor.system("webhook")


def new_incident_id() -> str:
    """Identifier quoted in logs and error responses so an operator can correlate a defect
    report with the log line that carries the traceback."""
    return uuid.uuid4().hex


@lru_cache(maxsize=32)
def _parse(source_text: str) -> Ruleset:
    return parse_ruleset(source_text, source="stored rule set")


def ruleset_from_record(record: RulesetRecord) -> Ruleset:
    """Parse a stored rule set and prove it is the one its id names.

    Rule sets are immutable and identified by a content hash; if the stored text no longer
    hashes to the recorded id the stored data or the hashing changed, and continuing would make
    runs irreproducible.
    """
    ruleset = _parse(record.source_text)
    if ruleset.ruleset_id != record.ruleset_id:
        raise DefectError(
            f"stored rule set {record.ruleset_id} re-parses as {ruleset.ruleset_id}",
            details={"stored": record.ruleset_id, "parsed": ruleset.ruleset_id},
        )
    return ruleset


def load_ruleset(uow: UnitOfWork, ruleset_id: str) -> Ruleset:
    record = uow.rulesets.get(ruleset_id)
    if record is None:
        raise NotFound(f"rule set {ruleset_id} is not registered in this workspace")
    return ruleset_from_record(record)


def engine_normalizer(
    ruleset: Ruleset, overrides: Mapping[str, StageFactory] | None = None
) -> Normalizer:
    """The engine's own normalizer, so names compared or learned here are spelled exactly as
    the engine will see them in the next run."""
    factory = (overrides or {}).get("normalizer") or resolve_factory(
        "normalizer", DEFAULT_FACTORIES["normalizer"]
    )
    normalizer: Normalizer = factory(ruleset, PipelineOptions())
    return normalizer


def find_counterparty(uow: UnitOfWork, counterparty_id: str) -> Counterparty | None:
    """A counterparty record by id, whether or not it still has open items."""
    return uow.sources.get_counterparty(counterparty_id)


def active_ruleset(uow: UnitOfWork) -> Ruleset:
    record = uow.rulesets.active()
    if record is None:
        raise ConflictError(
            "this workspace has no active rule set; register and activate one first",
            details={"reason": "no_active_ruleset"},
        )
    return ruleset_from_record(record)
