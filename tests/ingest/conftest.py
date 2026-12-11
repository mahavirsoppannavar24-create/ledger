from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from ledger.contracts.ingest import BankCsvProfile, ItemsCsvProfile
from ledger.ingest import FileStatementParser
from ledger.ingest.profiles import load_bank_profile, load_items_profile
from testkit.builders import REPO_ROOT

TESTDATA = Path(__file__).parent / "testdata"
PROFILES = REPO_ROOT / "examples" / "profiles"


@pytest.fixture(scope="session")
def parser() -> FileStatementParser:
    return FileStatementParser()


@pytest.fixture(scope="session")
def read() -> Callable[[str], bytes]:
    """Bytes of a sample file under ``testdata``."""
    return lambda name: (TESTDATA / name).read_bytes()


@pytest.fixture(scope="session")
def bank_profile() -> Callable[[str], BankCsvProfile]:
    """An example bank profile by file stem."""
    return lambda name: load_bank_profile(PROFILES / f"{name}.toml")


@pytest.fixture(scope="session")
def items_profile() -> Callable[[str], ItemsCsvProfile]:
    return lambda name: load_items_profile(PROFILES / f"{name}.toml")


@pytest.fixture(scope="session")
def profiles_dir() -> Path:
    return PROFILES
