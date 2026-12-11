"""The reconciliation engine: a pure library (no database, no network).

    result = reconcile(engine_input, ruleset)

``engine_input`` is a ``ledger.domain.EngineInput``; ``ruleset`` a ``ledger.config.Ruleset``.
The result lists proposals (each with allocations, labelled adjustments, score, margin and a
structured explanation) and exceptions for human review, plus statistics and digests that make
the run reproducible and diffable.
"""

from __future__ import annotations

from collections.abc import Mapping

from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import MatchMode, PipelineOptions
from ledger.domain import EngineInput, RunResult
from ledger.engine.pipeline import ALGORITHM_VERSION, canonicalize_input, input_digest, run_pipeline
from ledger.engine.registry import StageFactory, build_stages

__all__ = [
    "ALGORITHM_VERSION",
    "MatchMode",
    "PipelineOptions",
    "canonicalize_input",
    "input_digest",
    "reconcile",
]


def reconcile(
    engine_input: EngineInput,
    ruleset: Ruleset,
    *,
    options: PipelineOptions | None = None,
    overrides: Mapping[str, StageFactory] | None = None,
) -> RunResult:
    opts = options or PipelineOptions()
    return run_pipeline(engine_input, ruleset, build_stages(ruleset, opts, overrides), opts)
