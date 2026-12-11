"""Profile loading: examples are valid; mistakes name the key path that is wrong."""

from __future__ import annotations

from pathlib import Path

import pytest

from ledger.errors import ParseError
from ledger.ingest.profiles import load_bank_profile, load_items_profile

BANK_OK = """
name = "t"
date_column = "Date"
date_format = "%Y-%m-%d"
description_columns = ["Text"]
currency = "USD"

[amounts]
convention = "signed"
amount = "Amt"
"""

ITEMS_OK = """
name = "t"
direction = "receivable"
id_column = "Id"
counterparty_id_column = "CId"
counterparty_name_column = "CName"
issue_date_column = "Issued"
date_format = "%Y-%m-%d"
total_column = "Total"
currency = "USD"
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "profile.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_every_example_profile_loads(profiles_dir: Path) -> None:
    bank = sorted(profiles_dir.glob("bank-*.toml"))
    items = sorted(profiles_dir.glob("items-*.toml"))
    assert len(bank) == 3
    assert len(items) == 2
    for path in bank:
        assert load_bank_profile(path).name
    for path in items:
        assert load_items_profile(path).name


def test_examples_name_no_institution(profiles_dir: Path) -> None:
    for path in profiles_dir.glob("*.toml"):
        assert path.read_text(encoding="utf-8").lower().count("bank of") == 0


def test_minimal_profiles_load(tmp_path: Path) -> None:
    assert load_bank_profile(write(tmp_path, BANK_OK)).currency == "USD"
    assert load_items_profile(write(tmp_path, ITEMS_OK)).direction == "receivable"


@pytest.mark.parametrize(
    ("text", "keys"),
    [
        (BANK_OK.replace('date_column = "Date"\n', ""), ["date_column"]),
        (BANK_OK.replace('name = "t"\n', 'name = "t"\nunexpected = 1\n'), ["unexpected"]),
        (BANK_OK.replace('convention = "signed"', 'convention = "mixed"'), ["amounts.convention"]),
        (
            BANK_OK.replace('description_columns = ["Text"]', "description_columns = []"),
            ["description_columns"],
        ),
        (BANK_OK.replace('"%Y-%m-%d"', '"%Y"'), ["date_format"]),
        (BANK_OK.replace('"%Y-%m-%d"', '"not a format"'), ["date_format"]),
        (BANK_OK.replace('currency = "USD"', 'currency = "ZZZ"'), ["currency"]),
        (BANK_OK.replace('currency = "USD"', 'currency = "usd"'), ["currency"]),
        (BANK_OK + '[dialect]\nencoding = "no-such-codec"\n', ["dialect.encoding"]),
        (BANK_OK + '[dialect]\ndelimiter = "\\""\n', ["dialect.quotechar"]),
        (BANK_OK + "[dialect]\nheader = false\n", ["date_column", "amounts.amount"]),
        (
            BANK_OK.replace(
                'convention = "signed"\namount = "Amt"', 'convention = "debit_credit"\ndebit = "D"'
            ),
            ["amounts"],
        ),
        (
            BANK_OK + '[numbers]\ndecimal_separator = ","\ngroup_separator = ","\n',
            ["numbers"],
        ),
    ],
)
def test_bank_profile_errors_name_keys(tmp_path: Path, text: str, keys: list[str]) -> None:
    with pytest.raises(ParseError) as raised:
        load_bank_profile(write(tmp_path, text))
    assert raised.value.source == "profile.toml"
    assert raised.value.field is not None
    reported = raised.value.field.split(", ")
    for key in keys:
        assert any(r == key or r.startswith(key + ".") for r in reported), (key, reported)


@pytest.mark.parametrize(
    ("text", "keys"),
    [
        (ITEMS_OK.replace('id_column = "Id"\n', ""), ["id_column"]),
        (ITEMS_OK.replace('"receivable"', '"sideways"'), ["direction"]),
        (ITEMS_OK + 'kind = "gift"\n', ["kind"]),
        (ITEMS_OK.replace('currency = "USD"', 'currency = "ZZZ"'), ["currency"]),
        (ITEMS_OK.replace('"%Y-%m-%d"', '"%d/%m"'), ["date_format"]),
    ],
)
def test_items_profile_errors_name_keys(tmp_path: Path, text: str, keys: list[str]) -> None:
    with pytest.raises(ParseError) as raised:
        load_items_profile(write(tmp_path, text))
    assert raised.value.field is not None
    reported = raised.value.field.split(", ")
    for key in keys:
        assert any(r == key or r.startswith(key + ".") for r in reported), (key, reported)


def test_toml_syntax_error_reports_line(tmp_path: Path) -> None:
    with pytest.raises(ParseError, match="invalid TOML") as raised:
        load_bank_profile(write(tmp_path, 'name = "t"\ndate_column = \n'))
    assert raised.value.line == 2


def test_missing_and_non_utf8_files(tmp_path: Path) -> None:
    with pytest.raises(ParseError, match="cannot read profile"):
        load_bank_profile(tmp_path / "absent.toml")
    path = tmp_path / "bad.toml"
    path.write_bytes(b'name = "\xff"\n')
    with pytest.raises(ParseError, match="not valid UTF-8"):
        load_bank_profile(path)


def test_messages_do_not_leak_directories(tmp_path: Path) -> None:
    with pytest.raises(ParseError) as raised:
        load_bank_profile(write(tmp_path, BANK_OK.replace('"%Y-%m-%d"', '"%Y"')))
    assert str(tmp_path) not in str(raised.value)
