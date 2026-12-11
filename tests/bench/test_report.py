"""Results files and the Markdown report: round trips, provenance, and no figure in the report
that is not in the results JSON. Also exercises the CLI-facing file functions end to end."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from ledger.bench.cli_api import (
    generate_to_file,
    load_dataset,
    load_scenario,
    report_from_file,
    run_to_file,
)
from ledger.bench.generator import ScenarioConfig
from ledger.bench.report import load_results, render_markdown
from ledger.errors import ConfigurationError, InputError
from testkit.builders import EXAMPLE_RULESET
from testkit.fake_stages import fake_factories

# A standalone number: not part of an identifier, hex digest or word such as "F1".
NUMBER = re.compile(r"(?<![A-Za-z0-9_.])\d+(?:\.\d+)*(?![A-Za-z0-9_])")

TINY = ScenarioConfig(
    customers=5, vendors=2, invoices_per_customer=3, bills_per_vendor=2, noise_transactions=2
)


@pytest.fixture
def results_path(tmp_path: Path) -> Path:
    dataset = tmp_path / "dataset.json"
    generate_to_file(dataset, seed=77, config=TINY)
    out = tmp_path / "results.json"
    run_to_file(
        dataset,
        EXAMPLE_RULESET,
        out,
        command=["ledger", "bench", "run", "--seed", "77", "--sweep", "0,4000"],
        sweep_thresholds=(0, 4000),
        scaling_sizes=(25,),
        overrides=fake_factories(),  # type: ignore[arg-type]
    )
    return out


def test_report_records_provenance(results_path: Path, tmp_path: Path) -> None:
    text = report_from_file(results_path, tmp_path / "report.md")
    assert (tmp_path / "report.md").read_text(encoding="utf-8") == text
    results = load_results(results_path)
    assert "`ledger bench run --seed 77 --sweep 0,4000`" in text
    assert "| Seed | 77 |" in text
    assert results.ruleset_id in text
    assert f"| Engine version | {results.engine_version} |" in text
    assert f"| Algorithm version | {results.algorithm_version} |" in text
    assert "**SYNTHETIC**" in text
    assert "do not measure the shipped engine" in text  # fakes were used


def test_report_contains_no_number_absent_from_results(results_path: Path) -> None:
    raw = results_path.read_text(encoding="utf-8")
    report = render_markdown(load_results(results_path))
    in_json = set(NUMBER.findall(raw))
    in_report = set(NUMBER.findall(report))
    assert in_report, "the report shows figures"
    assert in_report <= in_json, sorted(in_report - in_json)


def test_results_round_trip(results_path: Path, tmp_path: Path) -> None:
    results = load_results(results_path)
    from ledger.bench.report import write_results

    copy = tmp_path / "copy.json"
    write_results(results, copy)
    assert copy.read_text(encoding="utf-8") == results_path.read_text(encoding="utf-8")
    assert load_results(copy) == results


def test_report_is_a_pure_function_of_results(results_path: Path) -> None:
    results = load_results(results_path)
    assert render_markdown(results) == render_markdown(load_results(results_path))


def test_outputs_are_written_into_directories_that_do_not_exist_yet(
    results_path: Path, tmp_path: Path
) -> None:
    from ledger.bench.report import write_results

    copy = tmp_path / "new" / "dir" / "results.json"
    write_results(load_results(results_path), copy)
    assert load_results(copy) == load_results(results_path)
    dataset = tmp_path / "other" / "d.json"
    written = generate_to_file(dataset, seed=3, config=TINY)
    assert load_dataset(dataset) == written
    assert sorted(p.name for p in (tmp_path / "new" / "dir").iterdir()) == ["results.json"]


def test_dataset_file_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "d.json"
    written = generate_to_file(path, seed=3, config=TINY)
    assert load_dataset(path) == written


def test_unlabelled_files_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "d.json"
    generate_to_file(path, seed=3, config=TINY)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["label"] = "PRODUCTION"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(InputError, match="SYNTHETIC"):
        load_dataset(path)
    bad = tmp_path / "float.json"
    bad.write_text('{"label": "SYNTHETIC", "seed": 1.5}', encoding="utf-8")
    with pytest.raises(InputError):
        load_dataset(bad)


def test_scenario_toml(tmp_path: Path) -> None:
    good = tmp_path / "s.toml"
    good.write_text("customers = 3\nvendors = 1\n[behaviours]\nexact = 1\nlumped = 0\n")
    config = load_scenario(good)
    assert config.customers == 3 and config.behaviours.lumped == 0
    bad = tmp_path / "bad.toml"
    bad.write_text("customers = -1\n")
    with pytest.raises(ConfigurationError, match="customers"):
        load_scenario(bad)


def test_unknown_method_is_a_configuration_error(tmp_path: Path) -> None:
    dataset = tmp_path / "d.json"
    generate_to_file(dataset, seed=1, config=TINY)
    with pytest.raises(ConfigurationError, match="method"):
        run_to_file(dataset, EXAMPLE_RULESET, tmp_path / "r.json", command=["x"], methods=["z"])
