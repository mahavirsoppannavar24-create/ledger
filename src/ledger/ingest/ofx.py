"""OFX 1.x (SGML), OFX 2.x (XML) and QFX bank and credit-card statements.

QFX is OFX with Intuit extension elements (``INTU.BID`` and friends); unknown elements are
ignored by construction, so the same parser reads both.

Sign convention: ``TRNAMT`` is signed from the account holder's point of view in OFX (credits
positive, debits negative; for credit cards charges are negative), which already matches
``BankTransaction.amount``. It is taken as given. ``TRNTYPE`` disagreeing with the sign is
reported as a warning because it is the usual symptom of a bank that exports unsigned amounts.

Dates keep the calendar date as written. OFX timestamps carry a GMT offset, but banks put the
posting day in the date part (often with a 12:00:00 time to survive conversions), so applying
the offset would move transactions to the wrong day.
"""

from __future__ import annotations

import codecs
import re
from datetime import date
from decimal import Decimal
from typing import Final

from ledger.contracts.ingest import ParsedStatement, StatementAccount, StatementFormat
from ledger.domain import BankTransaction, TxnStatus
from ledger.errors import ParseError
from ledger.ingest._common import (
    account_external_id,
    check_balance_integrity,
    checked_currency,
    join_text,
    make_transaction,
    money_from_decimal,
    parse_amount,
)
from ledger.ingest._tree import Node, parse_sgml, parse_xml
from ledger.money import Money

_DATE_RE: Final = re.compile(
    r"^(\d{4})(\d{2})(\d{2})(?:(\d{2})(\d{2})(\d{2})(?:\.(\d{1,3}))?)?"
    r"(?:\[([+-]?\d{1,2}(?:\.\d+)?)(?::([A-Za-z0-9]{1,8}))?\])?$"
)
_HEADER_LINE_RE: Final = re.compile(r"^\s*([A-Z0-9_.]+)\s*:\s*(.*?)\s*$")
_OFX_OPEN_RE: Final = re.compile(rb"<OFX\s*>", re.IGNORECASE)

_CREDIT_TYPES: Final = frozenset({"CREDIT", "DEP", "DIRECTDEP", "INT", "DIV"})
_DEBIT_TYPES: Final = frozenset(
    {"DEBIT", "CHECK", "PAYMENT", "ATM", "POS", "CASH", "FEE", "SRVCHG", "DIRECTDEBIT", "REPEATPMT"}
)
_NEUTRAL_TYPES: Final = frozenset({"XFER", "HOLD", "OTHER"})
KNOWN_TRNTYPES: Final = _CREDIT_TYPES | _DEBIT_TYPES | _NEUTRAL_TYPES


def parse_ofx_date(text: str) -> date:
    """``YYYYMMDD[HHMMSS[.XXX]][[+-]tz[:TZNAME]]`` to the calendar date as written."""
    match = _DATE_RE.match(text.strip())
    if match is None:
        raise ValueError(f"{text.strip()!r} is not an OFX date (YYYYMMDD[HHMMSS[.XXX]][[+-]tz:TZ])")
    year, month, day = (int(match.group(i)) for i in (1, 2, 3))
    if match.group(4) is not None:
        hour, minute, second = (int(match.group(i)) for i in (4, 5, 6))
        if hour > 23 or minute > 59 or second > 60:
            raise ValueError(f"{text.strip()!r} has an invalid time of day")
    try:
        return date(year, month, day)
    except ValueError:
        raise ValueError(f"{text.strip()!r} is not a valid calendar date") from None


def _date_field(node: Node, name: str, *, source: str) -> date | None:
    child = node.child(name)
    if child is None or not child.text:
        return None
    try:
        return parse_ofx_date(child.text)
    except ValueError as exc:
        raise ParseError(str(exc), source=source, line=child.line, field=name) from None


def _decode_sgml(content: bytes, *, source: str, warnings: list[str]) -> tuple[str, int]:
    """Decode an OFX 1.x file using the ENCODING/CHARSET header; returns (body, first line)."""
    opening = _OFX_OPEN_RE.search(content)
    if opening is None:
        raise ParseError("no <OFX> element found", source=source)
    header_bytes = content[: opening.start()]
    first_line = content.count(b"\n", 0, opening.start()) + 1
    headers: dict[str, str] = {}
    for raw in header_bytes.decode("ascii", errors="replace").splitlines():
        match = _HEADER_LINE_RE.match(raw)
        if match is not None:
            headers[match.group(1).upper()] = match.group(2)
    encoding = headers.get("ENCODING", "").upper()
    charset = headers.get("CHARSET", "").upper()
    candidates: list[str]
    if encoding == "UTF-8":
        candidates = ["utf-8"]
    elif charset.isdigit():
        candidates = [f"cp{charset}"]
    elif charset.startswith("8859"):
        candidates = [f"iso{charset}" if "-" in charset else f"iso8859-{charset[4:]}"]
    elif charset in ("", "NONE"):
        candidates = ["utf-8", "cp1252"]
        warnings.append("no CHARSET header: decoded as UTF-8 with Windows-1252 as fallback")
    else:
        raise ParseError(
            f"unsupported CHARSET {headers.get('CHARSET')!r}", source=source, field="CHARSET"
        )
    body = content[opening.start() :]
    last_error: UnicodeDecodeError | None = None
    for name in candidates:
        try:
            codecs.lookup(name)
        except LookupError:
            raise ParseError(
                f"unsupported character set {name!r} declared in the OFX header",
                source=source,
                field="CHARSET",
            ) from None
        try:
            return body.decode(name), first_line
        except UnicodeDecodeError as exc:
            last_error = exc
    assert last_error is not None
    line = first_line + body.count(b"\n", 0, last_error.start)
    raise ParseError(
        f"text is not valid {candidates[-1]}: byte {last_error.start}", source=source, line=line
    ) from None


def parse_ofx(content: bytes, *, filename: str, variant: str) -> tuple[ParsedStatement, ...]:
    """Parse every statement in an OFX/QFX file.

    ``variant`` comes from ``detect_statement_format``. Warnings are attached to each statement.
    """
    warnings: list[str] = []
    if variant == "ofx-xml":
        root, _ = parse_xml(content, source=filename)
    else:
        if variant == "ofx-sgml-headerless":
            warnings.append("no OFX header block: character set assumed")
        text, first_line = _decode_sgml(content, source=filename, warnings=warnings)
        root = parse_sgml(text, source=filename, first_line=first_line)
    if root.tag != "OFX":
        raise ParseError(
            f"root element is <{root.tag}>, expected <OFX>", source=filename, line=root.line
        )
    _check_status(root.path("SIGNONMSGSRSV1", "SONRS"), filename)

    institution = root.value("SIGNONMSGSRSV1", "SONRS", "FI", "ORG") or "OFX"
    statements: list[ParsedStatement] = []
    for container, wrapper, body, card in (
        ("BANKMSGSRSV1", "STMTTRNRS", "STMTRS", False),
        ("CREDITCARDMSGSRSV1", "CCSTMTTRNRS", "CCSTMTRS", True),
    ):
        for response in root.paths(container, wrapper):
            _check_status(response, filename)
            stmt = response.child(body)
            if stmt is None:
                raise ParseError(
                    f"<{wrapper}> carries no <{body}>",
                    source=filename,
                    line=response.line,
                    field=f"{wrapper}/{body}",
                )
            statements.append(_statement(stmt, card, institution, filename, list(warnings)))
    if root.child("INVSTMTMSGSRSV1") is not None and not statements:
        raise ParseError(
            "investment statements (INVSTMTMSGSRSV1) are not supported",
            source=filename,
            field="INVSTMTMSGSRSV1",
        )
    if not statements:
        raise ParseError(
            "no bank or credit-card statement found (expected BANKMSGSRSV1 or CREDITCARDMSGSRSV1)",
            source=filename,
            line=root.line,
        )
    return tuple(statements)


def _check_status(node: Node | None, source: str) -> None:
    if node is None:
        return
    status = node.child("STATUS")
    if status is None:
        return
    code = status.value("CODE")
    severity = (status.value("SEVERITY") or "").upper()
    if (code is not None and code != "0") or severity == "ERROR":
        raise ParseError(
            f"server reported failure: STATUS CODE {code} SEVERITY {severity or 'unspecified'}"
            + (f" ({status.value('MESSAGE')})" if status.value("MESSAGE") else ""),
            source=source,
            line=status.line,
            field=f"{node.tag}/STATUS",
        )


def _statement(
    stmt: Node, card: bool, institution: str, source: str, warnings: list[str]
) -> ParsedStatement:
    account_tag = "CCACCTFROM" if card else "BANKACCTFROM"
    account_node = stmt.child(account_tag)
    if account_node is None:
        raise ParseError(
            f"<{stmt.tag}> has no <{account_tag}>",
            source=source,
            line=stmt.line,
            field=f"{stmt.tag}/{account_tag}",
        )
    account_number = account_node.value("ACCTID")
    if account_number is None:
        raise ParseError(
            "missing account identifier",
            source=source,
            line=account_node.line,
            field=f"{account_tag}/ACCTID",
        )
    external_id = account_external_id(account_number)

    currency_node = stmt.child("CURDEF")
    if currency_node is None or not currency_node.text:
        raise ParseError(
            "statement has no currency (CURDEF)",
            source=source,
            line=stmt.line,
            field=f"{stmt.tag}/CURDEF",
        )
    currency = checked_currency(
        currency_node.text, source=source, line=currency_node.line, field="CURDEF"
    )

    tran_list = stmt.child("BANKTRANLIST")
    period_start = period_end = None
    transactions: list[BankTransaction] = []
    if tran_list is not None:
        period_start = _date_field(tran_list, "DTSTART", source=source)
        period_end = _date_field(tran_list, "DTEND", source=source)
        seen: dict[str, int] = {}
        for trn in tran_list.all("STMTTRN"):
            transaction = _transaction(trn, external_id, currency, source, warnings)
            fitid = transaction.source.external_id
            fitid_line = (trn.child("FITID") or trn).line
            if fitid in seen:
                raise ParseError(
                    f"duplicate FITID {fitid!r} (first used on line {seen[fitid]}); "
                    "an account's FITIDs must be unique",
                    source=source,
                    line=fitid_line,
                    field="STMTTRN/FITID",
                )
            seen[fitid] = fitid_line
            if (period_start and transaction.booked_date < period_start) or (
                period_end and transaction.booked_date > period_end
            ):
                warnings.append(
                    f"line {trn.line}: transaction {fitid!r} is dated {transaction.booked_date} "
                    "outside the statement period"
                )
            transactions.append(transaction)
    else:
        warnings.append("statement has no transaction list")

    closing: Money | None = None
    ledger_balance = stmt.child("LEDGERBAL")
    if ledger_balance is not None:
        amount_node = ledger_balance.child("BALAMT")
        if amount_node is None or not amount_node.text:
            raise ParseError(
                "ledger balance without amount",
                source=source,
                line=ledger_balance.line,
                field="LEDGERBAL/BALAMT",
            )
        closing = money_from_decimal(
            _ofx_decimal(amount_node, source, "LEDGERBAL/BALAMT", warnings),
            currency,
            source=source,
            line=amount_node.line,
            field="LEDGERBAL/BALAMT",
        )
        warnings.append(
            "OFX statements carry no opening balance: only the closing balance is reported and "
            "balance integrity cannot be checked"
        )
    else:
        warnings.append("statement carries no ledger balance: balance integrity cannot be checked")

    check_balance_integrity(
        source=source, opening=None, closing=closing, transactions=transactions, currency=currency
    )
    return ParsedStatement(
        format=StatementFormat.OFX,
        account=StatementAccount(
            external_id=external_id,
            display_name=f"{institution} account {external_id[5:11]}",
            currency=currency,
        ),
        transactions=tuple(transactions),
        period_start=period_start,
        period_end=period_end,
        opening_balance=None,
        closing_balance=closing,
        warnings=tuple(warnings),
    )


def _ofx_decimal(node: Node, source: str, field: str, warnings: list[str]) -> Decimal:
    text = node.text.strip()
    decimal_separator = "."
    if "," in text and "." not in text:
        # Some institutions localise the decimal mark although the specification says '.'.
        decimal_separator = ","
        warnings.append(f"line {node.line}: {field} uses a decimal comma ({text!r})")
    return parse_amount(
        text,
        decimal_separator=decimal_separator,
        group_separator=None,
        source=source,
        line=node.line,
        field=field,
    )


def _required(trn: Node, name: str, source: str) -> Node:
    node = trn.child(name)
    if node is None or not node.text:
        raise ParseError(f"missing {name}", source=source, line=trn.line, field=f"STMTTRN/{name}")
    return node


def _transaction(
    trn: Node, account_id: str, currency: str, source: str, warnings: list[str]
) -> BankTransaction:
    if trn.child("CORRECTFITID") is not None or trn.child("CORRECTACTION") is not None:
        raise ParseError(
            "correction transactions (CORRECTFITID/CORRECTACTION) are not supported",
            source=source,
            line=trn.line,
            field="STMTTRN/CORRECTACTION",
        )
    trntype_node = _required(trn, "TRNTYPE", source)
    fitid_node = _required(trn, "FITID", source)
    posted_node = _required(trn, "DTPOSTED", source)
    amount_node = _required(trn, "TRNAMT", source)

    try:
        booked = parse_ofx_date(posted_node.text)
    except ValueError as exc:
        raise ParseError(
            str(exc), source=source, line=posted_node.line, field="STMTTRN/DTPOSTED"
        ) from None

    foreign_node = trn.child("CURRENCY")
    foreign = trn.value("CURRENCY", "CURSYM")
    if foreign is not None and foreign.upper() != currency:
        raise ParseError(
            f"transaction currency {foreign} differs from statement currency {currency}; "
            "multi-currency statement lines are not supported",
            source=source,
            line=(foreign_node or trn).line,
            field="STMTTRN/CURRENCY/CURSYM",
        )

    amount = money_from_decimal(
        _ofx_decimal(amount_node, source, "STMTTRN/TRNAMT", warnings),
        currency,
        source=source,
        line=amount_node.line,
        field="STMTTRN/TRNAMT",
    )
    trntype = trntype_node.text.upper()
    if trntype not in KNOWN_TRNTYPES:
        warnings.append(f"line {trntype_node.line}: unknown TRNTYPE {trntype_node.text!r}")
    elif (trntype in _CREDIT_TYPES and amount.minor < 0) or (
        trntype in _DEBIT_TYPES and amount.minor > 0
    ):
        warnings.append(
            f"line {amount_node.line}: TRNAMT {amount_node.text} contradicts TRNTYPE {trntype}; "
            "the sign was taken as given"
        )

    name = trn.value("NAME") or trn.value("PAYEE", "NAME")
    description = join_text((name, trn.value("MEMO")))
    return make_transaction(
        account_external_id=account_id,
        source_external_id=fitid_node.text,
        status=TxnStatus.PENDING if trntype == "HOLD" else TxnStatus.POSTED,
        booked_date=booked,
        amount=amount,
        description=description,
        counterparty_name=trn.value("PAYEE", "NAME"),
        reference=trn.value("REFNUM"),
        check_number=trn.value("CHECKNUM"),
    )
