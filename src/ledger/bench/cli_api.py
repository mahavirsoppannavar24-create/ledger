"""File-level benchmark entry points for the command-line interface.

The CLI package wraps these three functions; they own file formats and validation so the CLI
stays a thin argument parser:

* ``generate_to_file`` -- scenario (TOML file or defaults) + seed -> dataset JSON;
* ``run_to_file`` -- dataset JSON + rule set TOML -> results JSON (methods, sweep, scaling);
* ``report_from_file`` -- results JSON -> Markdown report.

Dataset and results files are canonical-structure JSON (sorted keys, decimals as strings, no
binary floats) decoded with ``ledger.codec``; both must carry the ``SYNTHETIC`` label.
"""

from __future__ import annotations

import json
import tomllib
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ledger.bench.generator import DATASET_LABEL, ScenarioConfig, SyntheticDataset, generate
from ledger.bench.report import load_results, write_report, write_results, write_text_atomic
from ledger.bench.runner import BenchmarkResults, Method, run_benchmark
from ledger.canonical import to_canonical
from ledger.codec import DecodeError, decode
from ledger.config.ruleset import load_ruleset
from ledger.engine.registry import StageFactory
from ledger.errors import ConfigurationError, InputError


def load_scenario(path: Path) -> ScenarioConfig:
    """Scenario configuration from TOML (keys of ``ScenarioConfig``; unknown keys are errors)."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigurationError(str(path), f"cannot read scenario: {exc}") from exc
    try:
        return ScenarioConfig.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
        raise ConfigurationError(str(path), problems) from exc


def dataset_json(dataset: SyntheticDataset) -> str:
    return json.dumps(to_canonical(dataset), sort_keys=True, ensure_ascii=False) + "\n"


def generate_to_file(
    out_path: Path, *, seed: int, config: ScenarioConfig | Path | None = None
) -> SyntheticDataset:
    scenario = load_scenario(config) if isinstance(config, Path) else (config or ScenarioConfig())
    dataset = generate(scenario, seed)
    write_text_atomic(out_path, dataset_json(dataset))
    return dataset


def load_dataset(path: Path) -> SyntheticDataset:
    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8"), parse_float=_reject_float)
        dataset = decode(SyntheticDataset, raw)
    except (OSError, ValueError, DecodeError) as exc:
        raise InputError(f"{path}: not a synthetic dataset file: {exc}") from exc
    if dataset.label != DATASET_LABEL:
        raise InputError(f"{path}: dataset is not labelled {DATASET_LABEL}")
    return dataset


def _reject_float(text: str) -> Decimal:
    raise ValueError(f"binary float literal {text!r}")


def run_to_file(
    dataset_path: Path,
    ruleset_path: Path,
    out_path: Path,
    *,
    command: Sequence[str],
    methods: Sequence[str] = ("a", "b", "c"),
    sweep_thresholds: Sequence[int] = (),
    scaling_sizes: Sequence[int] = (),
    scaling_seed: int | None = None,
    overrides: Mapping[str, StageFactory] | None = None,
) -> BenchmarkResults:
    """Run the benchmark and write the results JSON. ``command`` is recorded verbatim."""
    try:
        chosen = [Method(m) for m in methods]
    except ValueError as exc:
        raise ConfigurationError("methods", f"unknown method: {exc}; use a, b or c") from exc
    dataset = load_dataset(dataset_path)
    ruleset = load_ruleset(ruleset_path)
    results = run_benchmark(
        dataset,
        ruleset,
        command=command,
        methods=chosen,
        sweep_thresholds=sweep_thresholds,
        scaling_sizes=scaling_sizes,
        scaling_seed=scaling_seed,
        overrides=overrides,
    )
    write_results(results, out_path)
    return results


def report_from_file(results_path: Path, out_path: Path) -> str:
    """Render the Markdown report of a results file; returns the text written."""
    return write_report(load_results(results_path), out_path)


__all__ = [
    "dataset_json",
    "generate_to_file",
    "load_dataset",
    "load_scenario",
    "report_from_file",
    "run_to_file",
]
