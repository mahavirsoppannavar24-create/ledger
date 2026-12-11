"""The committed benchmark (``bench/results``, ``bench/REPORT.md``) against the code that ships.

Benchmark figures may only come from executed runs of the shipped engine and rule set. These
tests fail when an engine, rule-set or generator change alters what the committed results say,
so the results cannot silently drift from the code:

- every results file names the shipped rule set id, algorithm, engine and generator versions;
- ``bench/REPORT.md`` is exactly what ``ledger bench report`` renders from the results files;
- the 1k scenario is regenerated and re-run end to end through the CLI, and everything but
  wall-clock timings and the command's paths must equal the committed results file. The 5k and
  20k runs take minutes and are covered by the version checks above, not re-run here.

When one of these fails after an intended engine or rule-set change, regenerate the benchmark
(the commands are listed in ``bench/REPORT.md``; the scenarios are ``bench/scenarios/*.toml``,
seed 20261), then re-render the report:

    ledger bench report --results bench/results/scale-1k-seed-20261.json \\
      --results bench/results/scale-5k-seed-20261.json \\
      --results bench/results/scale-20k-seed-20261.json --out bench/REPORT.md
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from cli.support import RULESET, clear_ledger_env, run
from ledger import __version__
from ledger.bench.generator import GENERATOR_VERSION
from ledger.bench.report import load_results
from ledger.cli.bench_commands import combined_report
from ledger.config.ruleset import load_ruleset
from ledger.engine.pipeline import ALGORITHM_VERSION
from testkit.builders import REPO_ROOT

BENCH = REPO_ROOT / "bench"
# Order of the sections in bench/REPORT.md.
RESULTS = (
    Path("bench/results/scale-1k-seed-20261.json"),
    Path("bench/results/scale-5k-seed-20261.json"),
    Path("bench/results/scale-20k-seed-20261.json"),
)
REPRODUCED = RESULTS[0]
SCENARIO = BENCH / "scenarios" / "scale-1k.toml"

# Fields that measure the machine, not the engine. The recorded command is excluded too: it
# holds the paths the run was given.
_TIMING_FIELDS = ("runtime_ms", "stage_timings_ms")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_ledger_env(monkeypatch)


def _raw(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _without_timings(results: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in results.items() if k != "command"}
    for key in ("methods", "scaling"):
        out[key] = [{k: v for k, v in row.items() if k not in _TIMING_FIELDS} for row in out[key]]
    return out


def _option(command: list[str], name: str) -> str:
    assert name in command, (name, command)
    return command[command.index(name) + 1]


@pytest.mark.parametrize("relative", RESULTS, ids=lambda p: p.stem)
def test_results_name_the_shipped_engine_and_rule_set(relative: Path) -> None:
    results = load_results(REPO_ROOT / relative)
    assert results.label == "SYNTHETIC"
    assert results.stage_overrides == ()
    assert results.ruleset_id == load_ruleset(RULESET).ruleset_id
    assert results.algorithm_version == ALGORITHM_VERSION
    assert results.engine_version == __version__
    assert results.generator_version == GENERATOR_VERSION
    assert _option(list(results.command), "--ruleset") == "examples/rulesets/default.toml"


def test_report_is_rendered_from_the_committed_results() -> None:
    entries = [(relative, load_results(REPO_ROOT / relative)) for relative in RESULTS]
    rendered = combined_report(entries)
    assert (BENCH / "REPORT.md").read_text(encoding="utf-8") == rendered, (
        "bench/REPORT.md differs from the report rendered from bench/results; re-render it"
    )


def test_1k_results_reproduce_with_the_shipped_engine(tmp_path: Path) -> None:
    committed = _raw(REPO_ROOT / REPRODUCED)
    command: list[str] = committed["command"]
    dataset = tmp_path / "dataset.json"
    generated = run(
        [
            "bench",
            "generate",
            "--seed",
            str(committed["dataset"]["seed"]),
            "--scenario",
            SCENARIO,
            "--out",
            dataset,
        ]
    )
    assert generated.exit_code == 0, generated.output
    assert committed["dataset"]["digest"] in generated.stdout, (
        "the regenerated 1k dataset differs from the one the committed results were run on"
    )

    out = tmp_path / "results.json"
    ran = run(
        [
            "bench",
            "run",
            "--dataset",
            dataset,
            "--ruleset",
            RULESET,
            "--out",
            out,
            "--methods",
            _option(command, "--methods"),
            "--sweep",
            _option(command, "--sweep"),
        ]
    )
    assert ran.exit_code == 0, ran.output
    fresh = _raw(out)

    # Name the first differences precisely before comparing everything.
    assert fresh["ruleset_id"] == committed["ruleset_id"]
    for fresh_method, committed_method in zip(fresh["methods"], committed["methods"], strict=True):
        assert fresh_method["method"] == committed_method["method"]
        assert fresh_method["output_digest"] == committed_method["output_digest"], (
            f"method ({fresh_method['method']}) no longer produces the committed proposals"
        )
        assert fresh_method["metrics"] == committed_method["metrics"]
    assert _without_timings(fresh) == _without_timings(committed)
