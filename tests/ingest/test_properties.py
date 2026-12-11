"""Property tests: amounts survive formatting in every number format; ids are stable."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from hypothesis import given
from hypothesis import strategies as st

from ledger.contracts.ingest import BankCsvProfile
from ledger.ingest import FileStatementParser
from testkit.builders import money

FORMATS = [(".", ","), (".", ""), (".", " "), (".", "'"), (",", "."), (",", ""), (",", " ")]

amounts = st.decimals(
    min_value=Decimal("-999999999.99"),
    max_value=Decimal("999999999.99"),
    places=2,
    allow_nan=False,
    allow_infinity=False,
)


def render(value: Decimal, decimal_separator: str, group_separator: str) -> str:
    sign = "-" if value < 0 else ""
    whole, _, fraction = f"{abs(value):.2f}".partition(".")
    if group_separator:
        groups: list[str] = []
        while len(whole) > 3:
            groups.insert(0, whole[-3:])
            whole = whole[:-3]
        groups.insert(0, whole)
        whole = group_separator.join(groups)
    return f"{sign}{whole}{decimal_separator}{fraction}"


def profile(decimal_separator: str, group_separator: str) -> BankCsvProfile:
    return BankCsvProfile.model_validate(
        {
            "name": "prop",
            "date_column": "Date",
            "date_format": "%Y-%m-%d",
            "description_columns": ["Text"],
            "currency": "USD",
            "amounts": {"convention": "signed", "amount": "Amt"},
            "numbers": {
                "decimal_separator": decimal_separator,
                "group_separator": group_separator,
            },
            "dialect": {"delimiter": ";"},
        }
    )


@given(
    value=amounts,
    number_format=st.sampled_from(FORMATS),
    quoted=st.booleans(),
)
def test_amount_round_trip(value: Decimal, number_format: tuple[str, str], quoted: bool) -> None:
    decimal_separator, group_separator = number_format
    cell = render(value, decimal_separator, group_separator)
    cell = f'"{cell}"' if quoted else cell
    text = f"Date;Text;Amt\n2026-03-02;line;{cell}\n"
    statement = FileStatementParser().parse_statement(
        text.encode(),
        filename="p.csv",
        profile=profile(decimal_separator, group_separator),
        account_reference="acct",
    )
    assert statement.transactions[0].amount == money(value)


@given(
    rows=st.lists(
        st.tuples(
            st.integers(min_value=0, max_value=400),
            st.sampled_from(["COFFEE", "RENT", "FEE", "Café, bar"]),
            st.integers(min_value=-5000, max_value=5000),
        ),
        min_size=1,
        max_size=25,
    )
)
def test_ids_stable_across_reparse_and_unique_within_file(
    rows: list[tuple[int, str, int]],
) -> None:
    base = date(2026, 1, 1)
    lines = ["Date,Text,Amt"]
    for offset, text, cents in rows:
        cell = render(Decimal(cents) / 100, ".", "")
        lines.append(f'{base + timedelta(days=offset)},"{text}",{cell}')
    data = ("\n".join(lines) + "\n").encode()
    parser = FileStatementParser()
    csv_profile = profile(".", "").model_copy(
        update={"dialect": profile(".", "").dialect.model_copy(update={"delimiter": ","})}
    )
    first = parser.parse_statement(
        data, filename="a.csv", profile=csv_profile, account_reference="x"
    )
    again = parser.parse_statement(
        data, filename="b.csv", profile=csv_profile, account_reference="x"
    )
    ids = [t.txn_id for t in first.transactions]
    assert ids == [t.txn_id for t in again.transactions]
    assert len(set(ids)) == len(ids)
    assert [t.version for t in first.transactions] == [t.version for t in again.transactions]


@given(
    rows=st.lists(
        st.tuples(
            st.integers(min_value=0, max_value=400),
            st.integers(min_value=1, max_value=5000),
        ),
        min_size=2,
        max_size=15,
        unique=True,
    ),
    seed=st.randoms(use_true_random=False),
)
def test_distinct_lines_keep_their_ids_when_order_changes(
    rows: list[tuple[int, int]], seed: object
) -> None:
    base = date(2026, 1, 1)

    def build(order: list[tuple[int, int]]) -> dict[str, str]:
        lines = ["Date,Text,Amt"] + [
            f"{base + timedelta(days=o)},line,{render(Decimal(c) / 100, '.', '')}" for o, c in order
        ]
        csv_profile = BankCsvProfile.model_validate(
            {
                "name": "prop",
                "date_column": "Date",
                "date_format": "%Y-%m-%d",
                "description_columns": ["Text"],
                "currency": "USD",
                "amounts": {"convention": "signed", "amount": "Amt"},
            }
        )
        statement = FileStatementParser().parse_statement(
            ("\n".join(lines) + "\n").encode(),
            filename="o.csv",
            profile=csv_profile,
            account_reference="x",
        )
        return {f"{t.booked_date}|{t.amount}": t.txn_id for t in statement.transactions}

    shuffled = rows[:]
    seed.shuffle(shuffled)
    assert build(rows) == build(shuffled)
