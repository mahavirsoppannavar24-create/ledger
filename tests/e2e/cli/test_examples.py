"""The command line on ``examples/data`` (SYNTHETIC files), without a database: import checks,
reconciliation, explanation, re-derivation and diff, as an operator would run them."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cli.support import DATA, EXAMPLE_FILES, PROFILES, RULESET, clear_ledger_env, run
from ledger.codec import decode
from ledger.domain import (
    AdjustmentKind,
    Direction,
    ExceptionKind,
    PatternKind,
    RunResult,
    adjustment_sign,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_ledger_env(monkeypatch)


@pytest.fixture(scope="module")
def reconciled(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, str]:
    out = tmp_path_factory.mktemp("examples")
    result = run(
        [
            "reconcile",
            *EXAMPLE_FILES,
            "--out",
            out / "result.json",
            "--save-input",
            out / "input.json",
        ]
    )
    assert result.exit_code == 0, result.output
    return out / "input.json", out / "result.json", result.stdout


def _result(path: Path) -> RunResult:
    return decode(RunResult, json.loads(path.read_text(encoding="utf-8")))


def test_every_example_file_passes_the_import_check() -> None:
    checks = [
        ["import-check", DATA / "statement-operating.ofx"],
        [
            "import-check",
            DATA / "statement-deposits.csv",
            "--profile",
            PROFILES / "bank-signed-us.toml",
        ],
        [
            "import-check",
            DATA / "ar-invoices.csv",
            "--profile",
            PROFILES / "items-ar-invoices.toml",
        ],
        ["import-check", DATA / "ap-bills.csv", "--profile", PROFILES / "items-ap-bills.toml"],
    ]
    for args in checks:
        result = run(args)
        assert result.exit_code == 0, (args, result.output)
    readme = (DATA / "README.md").read_text(encoding="utf-8")
    assert "SYNTHETIC" in readme


def test_example_reconciliation_outcomes(reconciled: tuple[Path, Path, str]) -> None:
    _, result_path, text = reconciled
    result = _result(result_path)
    headlines = sorted(p.explanation.headline for p in result.proposals)
    expected_fragments = [
        "settles INV-1001, INV-1002, INV-1003",  # lumped payment; the memo cites INV-1030 (typo)
        "settles INV-1004",
        "part-pays INV-1005",  # first of three installments
        "settles INV-1007 with overpayment 50.00 USD",
        "settles INV-1008",
        "settles INV-1010",
        "settles RENT-0302",
        "settles B-7781 with bank fee 25.00 USD",  # outgoing wire plus the bank's wire fee
        "settles B-5520",
        "settles INV-1006 with bank fee 29.30 USD",  # card-processor deposit, fee netted
    ]
    for fragment in expected_fragments:
        assert sum(fragment in h for h in headlines) == 1, (fragment, headlines)
    assert len(result.proposals) == len(expected_fragments)

    by_kind: dict[ExceptionKind, int] = {}
    for e in result.exceptions:
        by_kind[e.kind] = by_kind.get(e.kind, 0) + 1
    assert by_kind == {
        ExceptionKind.AMBIGUOUS_MATCH: 1,  # two open rent charges for unit 4B
        ExceptionKind.DUPLICATE_ITEM_SUSPECTED: 1,  # INV-1008 entered twice
        ExceptionKind.UNMATCHED_TRANSACTION: 3,  # savings transfer and two bank charges
    }

    kinds = {p.kind for p in result.proposals}
    assert {PatternKind.ONE_TO_ONE, PatternKind.ONE_TO_MANY, PatternKind.PARTIAL} <= kinds
    for p in result.proposals:
        direction = Direction.of_amount(p.txn_amount)
        allocated = sum(a.amount.minor for a in p.allocations)
        adjusted = sum(adjustment_sign(a.kind, direction) * a.amount.minor for a in p.adjustments)
        assert allocated == abs(p.txn_amount.minor) + adjusted
    fee = next(p for p in result.proposals if "B-7781" in p.explanation.headline)
    assert [a.kind for a in fee.adjustments] == [AdjustmentKind.BANK_FEE]
    netted = next(p for p in result.proposals if "INV-1006" in p.explanation.headline)
    assert [a.kind for a in netted.adjustments] == [AdjustmentKind.BANK_FEE]
    assert netted.kind is PatternKind.ONE_TO_ONE  # not read as a partial payment

    assert "proposals       10" in text and "exceptions      5" in text


def test_explain_rederive_and_diff_on_the_example_result(
    reconciled: tuple[Path, Path, str], tmp_path: Path
) -> None:
    input_path, result_path, _ = reconciled
    result = _result(result_path)
    rent = next(e for e in result.exceptions if "BIRCH HOLLOW" in e.explanation.headline)
    explained = run(["explain", result_path, "--txn", rent.txn_ids[0]])
    assert explained.exit_code == 0
    assert "ambiguous_match" in explained.stdout and "Alternatives (best first)" in explained.stdout

    reproduced = run(
        ["rederive", "--input", input_path, "--result", result_path, "--ruleset", RULESET]
    )
    assert reproduced.exit_code == 0, reproduced.output

    one_to_one = tmp_path / "one.json"
    run(["reconcile", "--input", input_path, "--mode", "one_to_one", "--out", one_to_one])
    diff = run(["diff", result_path, one_to_one])
    assert diff.exit_code == 0 and "Runs are different" in diff.stdout
    assert "- " in diff.stdout  # the lumped proposal is absent in one-to-one mode
