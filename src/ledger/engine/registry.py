"""Stage factory registry.

Each engine stage is built by a factory ``build_<stage>(ruleset, options) -> stage`` living in the
package that implements it. The mapping below is the contract between the pipeline and the
stage packages; it is resolved lazily so alternative implementations (benchmark baselines,
test doubles) can be injected with ``overrides`` without importing the defaults.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any, Final

from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import STAGE_NAMES, PipelineOptions, Stages
from ledger.errors import ConfigurationError

StageFactory = Callable[[Ruleset, PipelineOptions], Any]

DEFAULT_FACTORIES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "normalizer": "ledger.engine.normalize:build_normalizer",
        "entity_resolver": "ledger.engine.entities:build_entity_resolver",
        "duplicate_detector": "ledger.engine.duplicates:build_duplicate_detector",
        "candidate_generator": "ledger.engine.candidates:build_candidate_generator",
        "edge_scorer": "ledger.engine.scoring:build_edge_scorer",
        "pattern_enumerator": "ledger.engine.patterns:build_pattern_enumerator",
        "solver": "ledger.engine.solver:build_solver",
        "classifier": "ledger.engine.solver:build_classifier",
        "explainer": "ledger.engine.explain:build_explainer",
        "validator": "ledger.engine.validate:build_validator",
    }
)


def resolve_factory(stage: str, spec: str) -> StageFactory:
    module_name, _, attribute = spec.partition(":")
    if not module_name or not attribute:
        raise ConfigurationError(f"engine stage {stage}", f"malformed factory spec {spec!r}")
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise ConfigurationError(
            f"engine stage {stage}", f"factory module {module_name!r} is not importable: {exc}"
        ) from exc
    factory = getattr(module, attribute, None)
    if not callable(factory):
        raise ConfigurationError(f"engine stage {stage}", f"{spec!r} is not a callable factory")
    return factory  # type: ignore[no-any-return]


def build_stages(
    ruleset: Ruleset,
    options: PipelineOptions,
    overrides: Mapping[str, StageFactory] | None = None,
) -> Stages:
    overrides = overrides or {}
    unknown = set(overrides) - set(STAGE_NAMES)
    if unknown:
        raise ConfigurationError("engine stages", f"unknown stage override(s) {sorted(unknown)}")
    built: dict[str, Any] = {}
    for stage in STAGE_NAMES:
        factory = overrides.get(stage) or resolve_factory(stage, DEFAULT_FACTORIES[stage])
        built[stage] = factory(ruleset, options)
    return Stages(**built)
