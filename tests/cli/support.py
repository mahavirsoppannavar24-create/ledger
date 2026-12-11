"""Running ``ledger`` in-process with a clean environment."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from ledger.cli import cli
from testkit.builders import REPO_ROOT

DATA = REPO_ROOT / "examples" / "data"
PROFILES = REPO_ROOT / "examples" / "profiles"
RULESET = REPO_ROOT / "examples" / "rulesets" / "default.toml"

EXAMPLE_FILES: tuple[str, ...] = (
    "--statement",
    str(DATA / "statement-operating.ofx"),
    "--statement",
    str(DATA / "statement-deposits.csv"),
    "--bank-profile",
    str(PROFILES / "bank-signed-us.toml"),
    "--items",
    str(DATA / "ar-invoices.csv"),
    "--items-profile",
    str(PROFILES / "items-ar-invoices.toml"),
    "--items",
    str(DATA / "ap-bills.csv"),
    "--items-profile",
    str(PROFILES / "items-ap-bills.toml"),
    "--ruleset",
    str(RULESET),
)


def clear_ledger_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("LEDGER_"):
            monkeypatch.delenv(name)


def run(
    args: Sequence[str | Path], *, env: Mapping[str, str] | None = None, cwd: Path | None = None
) -> Result:
    runner = CliRunner()
    argv = [str(a) for a in args]
    if cwd is None:
        return runner.invoke(cli, argv, env=dict(env or {}), catch_exceptions=False)
    previous = Path.cwd()
    os.chdir(cwd)
    try:
        return runner.invoke(cli, argv, env=dict(env or {}), catch_exceptions=False)
    finally:
        os.chdir(previous)
