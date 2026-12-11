"""``ledger`` commands: exit codes 0-4, deterministic text, JSON round trips."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from cli.support import DATA, EXAMPLE_FILES, PROFILES, RULESET, clear_ledger_env, run
from ledger import __version__
from ledger.cli import engine_commands
from ledger.cli._core import json_text
from ledger.codec import decode
from ledger.domain import EngineInput, RunResult
from ledger.errors import ValidationDefect


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_ledger_env(monkeypatch)


@pytest.fixture
def stored(tmp_path: Path) -> tuple[Path, Path]:
    """An engine input and its result, written by ``reconcile``."""
    result = run(
        [
            "reconcile",
            *EXAMPLE_FILES,
            "--out",
            tmp_path / "result.json",
            "--save-input",
            tmp_path / "input.json",
        ]
    )
    assert result.exit_code == 0, result.output
    return tmp_path / "input.json", tmp_path / "result.json"


def test_version_and_help() -> None:
    assert run(["--version"]).stdout.strip() == f"ledger, version {__version__}"
    help_text = run(["--help"]).stdout
    for command in ("reconcile", "explain", "diff", "rederive", "bench", "serve", "worker"):
        assert command in help_text
    assert "3 configuration error" in " ".join(help_text.split())


# -- reconcile --------------------------------------------------------------------------------


def test_reconcile_text_is_deterministic_and_has_no_timestamps(tmp_path: Path) -> None:
    first = run(["reconcile", *EXAMPLE_FILES])
    second = run(["reconcile", *EXAMPLE_FILES])
    assert first.exit_code == 0, first.output
    assert first.stdout == second.stdout
    assert "timings" not in first.stdout
    assert "as of           2026-03-31" in first.stdout
    with_timings = run(["reconcile", *EXAMPLE_FILES, "--timings"])
    assert "timings ms" in with_timings.stdout


def test_reconcile_json_output_decodes_and_matches_out_file(stored: tuple[Path, Path]) -> None:
    input_path, result_path = stored
    printed = run(["reconcile", "--input", input_path, "--ruleset", RULESET, "--format", "json"])
    assert printed.exit_code == 0
    decoded = decode(RunResult, json.loads(printed.stdout))
    assert decoded == decode(RunResult, json.loads(result_path.read_text(encoding="utf-8")))
    assert decoded.ruleset_id.startswith("default@")


def test_reconcile_modes_and_abstention(stored: tuple[Path, Path]) -> None:
    input_path, _ = stored
    full = decode(
        RunResult,
        json.loads(run(["reconcile", "--input", input_path, "--format", "json"]).stdout),
    )
    one = decode(
        RunResult,
        json.loads(
            run(
                ["reconcile", "--input", input_path, "--format", "json", "--mode", "one_to_one"]
            ).stdout
        ),
    )
    eager = decode(
        RunResult,
        json.loads(
            run(["reconcile", "--input", input_path, "--format", "json", "--no-abstention"]).stdout
        ),
    )
    assert {p.kind.value for p in one.proposals} <= {"one_to_one"}
    assert any(p.kind.value == "one_to_many" for p in full.proposals)
    assert len(eager.proposals) > len(full.proposals)


def test_reconcile_as_of_overrides_the_input(stored: tuple[Path, Path]) -> None:
    input_path, _ = stored
    out = run(["reconcile", "--input", input_path, "--as-of", "2026-04-15"])
    assert "as of           2026-04-15" in out.stdout


@pytest.mark.parametrize(
    "args",
    [
        ["reconcile"],
        ["reconcile", "--input", str(DATA / "ap-bills.csv"), *EXAMPLE_FILES[:2]],
        ["reconcile", "--statement", str(DATA / "statement-operating.ofx"), "--items", "x"],
        [
            "reconcile",
            "--statement",
            str(DATA / "statement-operating.ofx"),
            "--items",
            str(DATA / "ar-invoices.csv"),
        ],
        ["reconcile", "--mode", "fuzzy"],
        ["explain"],
        ["bench", "run", "--dataset", "missing.json"],
    ],
)
def test_usage_errors_exit_2(args: list[str]) -> None:
    assert run(args).exit_code == 2


def test_malformed_ruleset_and_profile_exit_3(tmp_path: Path) -> None:
    bad_rules = tmp_path / "rules.toml"
    bad_rules.write_text("[classification]\npropose_min_millibits = 'many'\n", encoding="utf-8")
    result = run(["reconcile", *EXAMPLE_FILES, "--ruleset", bad_rules])
    assert result.exit_code == 3
    assert result.stderr.startswith("error [")

    bad_profile = tmp_path / "bank.toml"
    bad_profile.write_text("name = 'broken'\n", encoding="utf-8")
    args = list(EXAMPLE_FILES)
    args[args.index("--bank-profile") + 1] = str(bad_profile)
    result = run(["reconcile", *args])
    assert result.exit_code == 3
    assert "bank profile" in result.stderr


def test_unreadable_input_exits_1(tmp_path: Path) -> None:
    floats = tmp_path / "input.json"
    floats.write_text('{"as_of": "2026-03-02", "amount": 1.5}', encoding="utf-8")
    result = run(["reconcile", "--input", floats])
    assert result.exit_code == 1
    assert "binary float literal" in result.stderr
    csv_without_profile = run(
        [
            "reconcile",
            "--statement",
            DATA / "statement-deposits.csv",
            "--items",
            DATA / "ar-invoices.csv",
            "--items-profile",
            PROFILES / "items-ar-invoices.toml",
        ]
    )
    assert csv_without_profile.exit_code == 1
    assert "--bank-profile" in csv_without_profile.stderr


def test_defects_exit_4(stored: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    input_path, _ = stored

    def broken(*args: object, **kwargs: object) -> RunResult:
        failure = {"check": "balance_identity", "detail": "allocations do not balance"}
        raise ValidationDefect([failure])

    monkeypatch.setattr(engine_commands, "run_engine", broken)
    result = run(["reconcile", "--input", input_path])
    assert result.exit_code == 4
    assert "failed independent validation" in result.stderr
    assert "balance_identity" in result.stderr


# -- explain, diff, rederive ------------------------------------------------------------------


def test_explain_shows_terms_margin_and_alternatives(stored: tuple[Path, Path]) -> None:
    _, result_path = stored
    result = decode(RunResult, json.loads(result_path.read_text(encoding="utf-8")))
    lumped = next(p for p in result.proposals if p.kind.value == "one_to_many")
    out = run(["explain", result_path, "--txn", lumped.txn_id])
    assert out.exit_code == 0
    assert "Evidence terms (weights add up to the score)" in out.stdout
    assert "FEATURE" in out.stdout and "doc_number_exact" in out.stdout
    assert "margin +" in out.stdout and "Alternatives (best first)" in out.stdout
    total = sum(t.weight_millibits for t in lumped.explanation.terms)
    assert total == lumped.score_millibits
    everything = run(["explain", result_path])
    assert everything.stdout.count("Proposal prop_") == len(result.proposals)
    assert run(["explain", result_path, "--txn", "txn_unknown"]).exit_code == 1


def test_diff_reports_identical_and_changed_runs(stored: tuple[Path, Path], tmp_path: Path) -> None:
    input_path, result_path = stored
    same = run(["diff", result_path, result_path])
    assert same.exit_code == 0 and same.stdout.startswith("Runs are identical")
    other = tmp_path / "one.json"
    run(["reconcile", "--input", input_path, "--mode", "one_to_one", "--out", other])
    changed = run(["diff", result_path, other])
    assert changed.exit_code == 0
    assert changed.stdout.startswith("Runs are different")
    as_json = json.loads(run(["diff", result_path, other, "--format", "json"]).stdout)
    assert as_json["equal"] is False


def test_rederive_exit_codes(stored: tuple[Path, Path], tmp_path: Path) -> None:
    input_path, result_path = stored
    ok = run(["rederive", "--input", input_path, "--result", result_path, "--ruleset", RULESET])
    assert ok.exit_code == 0 and ok.stdout.startswith("Stored run reproduced")

    # Different input: the files are not that run's input (runtime error, not a defect).
    engine_input = decode(EngineInput, json.loads(input_path.read_text(encoding="utf-8")))
    other_input = tmp_path / "other-input.json"
    other_input.write_text(
        json_text(replace(engine_input, transactions=engine_input.transactions[1:])),
        encoding="utf-8",
    )
    mismatch = run(
        ["rederive", "--input", other_input, "--result", result_path, "--ruleset", RULESET]
    )
    assert mismatch.exit_code == 1
    assert "NOT reproduced" in mismatch.stdout

    # Same input and rule set but a different stored output: a determinism defect.
    tampered = tmp_path / "tampered.json"
    data = json.loads(result_path.read_text(encoding="utf-8"))
    data["output_digest"] = "0" * 64
    tampered.write_text(json.dumps(data), encoding="utf-8")
    defect = run(["rederive", "--input", input_path, "--result", tampered, "--ruleset", RULESET])
    assert defect.exit_code == 4


# -- import-check -----------------------------------------------------------------------------


def test_import_check_reports_each_example_file() -> None:
    ofx = run(["import-check", DATA / "statement-operating.ofx"])
    assert ofx.exit_code == 0 and "format         ofx" in ofx.stdout
    assert "transactions   9" in ofx.stdout
    csv = run(
        [
            "import-check",
            DATA / "statement-deposits.csv",
            "--profile",
            PROFILES / "bank-signed-us.toml",
        ]
    )
    assert "balance check  opening + transactions = closing" in csv.stdout
    items = run(
        ["import-check", DATA / "ap-bills.csv", "--profile", PROFILES / "items-ap-bills.toml"]
    )
    assert "items          3 (bill 3)" in items.stdout
    assert run(["import-check", DATA / "statement-deposits.csv"]).exit_code == 2


def test_import_check_rejects_a_statement_that_does_not_balance(tmp_path: Path) -> None:
    lines = (DATA / "statement-deposits.csv").read_text(encoding="utf-8").splitlines()
    lines[2] = lines[2].replace('"1,450.00","4,900.00"', '"1,450.00","4,950.00"')
    broken = tmp_path / "broken.csv"
    broken.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = run(["import-check", broken, "--profile", PROFILES / "bank-signed-us.toml"])
    assert result.exit_code == 1
    assert result.stderr.startswith("error [")


# -- service commands without a database ------------------------------------------------------


def test_check_config_lists_capabilities_and_enforces_required_ones() -> None:
    result = run(["check-config"])
    assert result.exit_code == 0, result.output
    assert "CAPABILITY" in result.stdout and "database" in result.stdout
    assert "unavailable" in result.stdout
    assert run(["check-config", "--require", "database"]).exit_code == 3
    assert run(["check-config", "--require", "no-such-capability"]).exit_code == 2


def test_malformed_settings_exit_3() -> None:
    result = run(["check-config"], env={"LEDGER_HTTP_PORT": "eighty"})
    assert result.exit_code == 3
    assert "LEDGER_HTTP_PORT" in result.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["migrate"],
        ["verify-chain", "--workspace", "00000000-0000-4000-8000-000000000000"],
        ["worker"],
    ],
)
def test_database_commands_need_a_database_url(args: list[str]) -> None:
    result = run(args)
    assert result.exit_code == 3
    assert "LEDGER_DATABASE_URL" in result.stderr
