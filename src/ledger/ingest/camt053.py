"""ISO 20022 camt.053 bank-to-customer statements, versions 001.02 to 001.08.

The versions differ in element nesting, not in the information this parser reads, so lookups are
by element path with namespaces dropped and the few structural differences are handled where
they occur:

* entry status is a plain code in the early versions (``Sts``) and a choice in the later ones
  (``Sts/Cd``);
* the related party is ``RltdPties/Dbtr/Nm`` in the early versions and ``Dbtr/Pty/Nm`` in the
  later ones.

One ``BankTransaction`` is produced per ``Ntry``. A batch entry (several ``TxDtls``) stays one
transaction because the bank moved one amount; the remittance of every ``TxDtls`` is attached
to it as ``RemittanceLine`` records so the engine can allocate the single payment across the
documents they name. Free text (``Ustrd``, ``AddtlNtryInf``) is kept in the description.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Final

from ledger.canonical import digest
from ledger.contracts.ingest import ParsedStatement, StatementAccount, StatementFormat
from ledger.domain import BankTransaction, EvidenceSource, Provenance, RemittanceLine, TxnStatus
from ledger.errors import ParseError
from ledger.ingest._common import (
    account_external_id,
    check_balance_integrity,
    checked_currency,
    collapse,
    join_text,
    make_transaction,
    money_from_decimal,
    parse_amount,
)
from ledger.ingest._tree import Node, parse_xml
from ledger.money import Money

_NAMESPACE_RE: Final = re.compile(r"^urn:iso:std:iso:20022:tech:xsd:camt\.053\.001\.(\d{2})$")
_ISO_DATE_RE: Final = re.compile(
    r"^(\d{4}-\d{2}-\d{2})(?:T\d{2}:\d{2}:\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?$"
)
_NOT_PROVIDED: Final = "NOTPROVIDED"
_PENDING_CODES: Final = frozenset({"PDNG", "FUTR", "INFO"})


def _iso_date(node: Node, source: str, field: str) -> date:
    match = _ISO_DATE_RE.match(node.text.strip())
    if match is None:
        raise ParseError(
            f"{node.text.strip()!r} is not an ISO 8601 date or date-time",
            source=source,
            line=node.line,
            field=field,
        )
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        raise ParseError(
            f"{node.text.strip()!r} is not a valid calendar date",
            source=source,
            line=node.line,
            field=field,
        ) from None


def _date_choice(parent: Node | None, source: str, field: str) -> date | None:
    """``<Dt>`` or ``<DtTm>`` inside ``parent`` (the ISO 20022 DateAndDateTimeChoice)."""
    if parent is None:
        return None
    for tag in ("Dt", "DtTm"):
        node = parent.child(tag)
        if node is not None and node.text:
            return _iso_date(node, source, f"{field}/{tag}")
    return None


def _amount(node: Node, source: str, field: str) -> tuple[Decimal, str]:
    """An ISO 20022 ``ActiveOrHistoricCurrencyAndAmount``: decimal text plus ``Ccy`` attribute."""
    ccy = node.attrs.get("Ccy", "").strip()
    if not ccy:
        raise ParseError(
            "amount has no currency (Ccy attribute)",
            source=source,
            line=node.line,
            field=f"{field}/@Ccy",
        )
    code = checked_currency(ccy, source=source, line=node.line, field=f"{field}/@Ccy")
    value = parse_amount(
        node.text,
        decimal_separator=".",
        group_separator=None,
        source=source,
        line=node.line,
        field=field,
    )
    return value, code


def parse_camt053(content: bytes, *, filename: str, variant: str) -> tuple[ParsedStatement, ...]:
    root, namespace = parse_xml(content, source=filename)
    ns_match = _NAMESPACE_RE.match(namespace)
    if root.tag != "Document" or ns_match is None:
        raise ParseError(
            f"root element {{{namespace}}}{root.tag} is not a camt.053 Document",
            source=filename,
            line=root.line,
        )
    stmts = list(root.paths("BkToCstmrStmt", "Stmt"))
    if not stmts:
        raise ParseError(
            "no statement found (expected Document/BkToCstmrStmt/Stmt)",
            source=filename,
            line=root.line,
            field="BkToCstmrStmt/Stmt",
        )
    return tuple(_statement(stmt, variant, filename) for stmt in stmts)


# --------------------------------------------------------------------------------------------
# Statement
# --------------------------------------------------------------------------------------------


def _balance_kind(bal: Node) -> str | None:
    code = bal.path("Tp", "CdOrPrtry")
    if code is None:
        return None
    return code.value("Cd") or code.value("Prtry")


def _signed(value: Decimal, indicator: Node | None, source: str, field: str) -> Decimal:
    if indicator is None or indicator.text.strip() not in ("CRDT", "DBIT"):
        raise ParseError(
            "credit/debit indicator must be CRDT or DBIT",
            source=source,
            line=indicator.line if indicator else None,
            field=field,
        )
    if value < 0:
        raise ParseError(
            "ISO 20022 amounts are unsigned; direction comes from the credit/debit indicator",
            source=source,
            line=indicator.line,
            field=field,
        )
    return -value if indicator.text.strip() == "DBIT" else value


def _statement(stmt: Node, variant: str, source: str) -> ParsedStatement:
    warnings: list[str] = []
    account = stmt.path("Acct", "Id")
    raw_account = None
    if account is not None:
        iban = account.value("IBAN")
        raw_account = iban.replace(" ", "").upper() if iban else account.value("Othr", "Id")
    if raw_account is None:
        raise ParseError(
            "statement has no account identifier (Acct/Id/IBAN or Acct/Id/Othr/Id)",
            source=source,
            line=stmt.line,
            field="Stmt/Acct/Id",
        )
    external_id = account_external_id(raw_account)

    # Balances: (amount with sign, currency, date) keyed by balance type code.
    balances: dict[str, tuple[Decimal, str, date | None, int]] = {}
    for bal in stmt.all("Bal"):
        kind = _balance_kind(bal)
        amt_node = bal.child("Amt")
        if kind is None or amt_node is None:
            continue
        if kind not in ("OPBD", "PRCD", "CLBD"):
            continue
        value, ccy = _amount(amt_node, source, "Bal/Amt")
        signed = _signed(value, bal.child("CdtDbtInd"), source, "Bal/CdtDbtInd")
        if kind in balances:
            raise ParseError(
                f"more than one {kind} balance",
                source=source,
                line=bal.line,
                field="Bal/Tp/CdOrPrtry/Cd",
            )
        balances[kind] = (signed, ccy, _date_choice(bal.child("Dt"), source, "Bal/Dt"), bal.line)

    currency_text = stmt.value("Acct", "Ccy")
    if currency_text is not None:
        currency = checked_currency(
            currency_text,
            source=source,
            line=(stmt.path("Acct", "Ccy") or stmt).line,
            field="Acct/Ccy",
        )
    else:
        codes = {ccy for _, ccy, _, _ in balances.values()}
        if len(codes) != 1:
            raise ParseError(
                "statement currency is not stated (Acct/Ccy) and cannot be taken from the balances",
                source=source,
                line=stmt.line,
                field="Stmt/Acct/Ccy",
            )
        currency = next(iter(codes))
        warnings.append("Acct/Ccy absent: statement currency taken from the balances")

    def balance_money(kind: str) -> Money | None:
        if kind not in balances:
            return None
        value, ccy, _, line = balances[kind]
        if ccy != currency:
            raise ParseError(
                f"{kind} balance is in {ccy} but the statement currency is {currency}",
                source=source,
                line=line,
                field="Bal/Amt/@Ccy",
            )
        return money_from_decimal(value, currency, source=source, line=line, field="Bal/Amt")

    opening = balance_money("OPBD")
    previous_closing = balance_money("PRCD")
    if opening is None:
        opening = previous_closing
    elif previous_closing is not None and previous_closing != opening:
        warnings.append(
            f"opening balance {opening} differs from the previous closing balance "
            f"{previous_closing}; OPBD was used"
        )
    closing = balance_money("CLBD")

    transactions = _entries(
        stmt,
        variant,
        account_id=external_id,
        currency=currency,
        source=source,
        warnings=warnings,
    )

    period_start = _date_choice_pair(stmt, "FrDtTm", source)
    period_end = _date_choice_pair(stmt, "ToDtTm", source)
    explicit_period = period_start is not None or period_end is not None
    if period_start is None and "OPBD" in balances:
        period_start = balances["OPBD"][2]
    if period_end is None and "CLBD" in balances:
        period_end = balances["CLBD"][2]
    if explicit_period:
        for txn in transactions:
            outside = (period_start and txn.booked_date < period_start) or (
                period_end and txn.booked_date > period_end
            )
            if outside:
                warnings.append(
                    f"entry {txn.source.external_id!r} is dated {txn.booked_date} outside the "
                    "statement period"
                )

    if opening is None or closing is None:
        missing = "opening" if opening is None else "closing"
        warnings.append(f"statement has no {missing} balance: balance integrity was not checked")
    check_balance_integrity(
        source=source,
        opening=opening,
        closing=closing,
        transactions=transactions,
        currency=currency,
    )
    return ParsedStatement(
        format=StatementFormat.CAMT053,
        account=StatementAccount(
            external_id=external_id,
            display_name=stmt.value("Acct", "Nm") or f"camt.053 account {external_id[5:11]}",
            currency=currency,
        ),
        transactions=tuple(transactions),
        period_start=period_start,
        period_end=period_end,
        opening_balance=opening,
        closing_balance=closing,
        warnings=tuple(warnings),
    )


def _date_choice_pair(stmt: Node, tag: str, source: str) -> date | None:
    node = stmt.path("FrToDt", tag)
    if node is None or not node.text:
        return None
    return _iso_date(node, source, f"FrToDt/{tag}")


# --------------------------------------------------------------------------------------------
# Entries
# --------------------------------------------------------------------------------------------


def _entries(
    stmt: Node,
    variant: str,
    *,
    account_id: str,
    currency: str,
    source: str,
    warnings: list[str],
) -> list[BankTransaction]:
    transactions: list[BankTransaction] = []
    seen_refs: dict[str, int] = {}
    occurrences: dict[str, int] = {}
    for entry in stmt.all("Ntry"):
        amt_node = entry.child("Amt")
        if amt_node is None:
            raise ParseError(
                "entry has no amount", source=source, line=entry.line, field="Ntry/Amt"
            )
        value, ccy = _amount(amt_node, source, "Ntry/Amt")
        if ccy != currency:
            raise ParseError(
                f"entry is in {ccy} but the statement currency is {currency}",
                source=source,
                line=amt_node.line,
                field="Ntry/Amt/@Ccy",
            )
        indicator = entry.child("CdtDbtInd")
        if indicator is None:
            raise ParseError(
                "entry has no credit/debit indicator",
                source=source,
                line=entry.line,
                field="Ntry/CdtDbtInd",
            )
        amount = money_from_decimal(
            _signed(value, indicator, source, "Ntry/CdtDbtInd"),
            currency,
            source=source,
            line=amt_node.line,
            field="Ntry/Amt",
        )
        credit = indicator.text.strip() == "CRDT"

        status = _status(entry, source)
        if entry.value("RvslInd") == "true":
            warnings.append(
                f"line {entry.line}: entry is flagged as a reversal; amount and direction are "
                "taken from CdtDbtInd as stated"
            )
        booked = _date_choice(entry.child("BookgDt"), source, "Ntry/BookgDt")
        value_date = _date_choice(entry.child("ValDt"), source, "Ntry/ValDt")
        if booked is None:
            if value_date is None:
                raise ParseError(
                    "entry has neither booking date nor value date",
                    source=source,
                    line=entry.line,
                    field="Ntry/BookgDt",
                )
            booked = value_date
            warnings.append(f"line {entry.line}: no booking date, value date used")

        details = [tx for nd in entry.all("NtryDtls") for tx in nd.all("TxDtls")]
        description = join_text(
            [entry.value("AddtlNtryInf")]
            + [text for tx in details for text in _unstructured(tx)]
            + [tx.value("AddtlTxInf") for tx in details]
        )
        reference, check_number = None, None
        if len(details) == 1:
            reference = _real(details[0].value("Refs", "EndToEndId"))
            check_number = details[0].value("Refs", "ChqNb")
        remittance = _remittance(
            details, currency, variant, source, warnings, with_end_to_end=len(details) > 1
        )
        names = {
            n for tx in details if (n := _party_name(tx, "Dbtr" if credit else "Cdtr")) is not None
        }
        counterparty = next(iter(names)) if len(names) == 1 else None
        _check_detail_sum(entry, details, currency, source, warnings)

        ref_tag = "AcctSvcrRef" if _real(entry.value("AcctSvcrRef")) else "NtryRef"
        ext_id = _real(entry.value(ref_tag))
        if ext_id is not None:
            ref_line = (entry.child(ref_tag) or entry).line
            if ext_id in seen_refs:
                raise ParseError(
                    f"duplicate entry reference {ext_id!r} (first used on line "
                    f"{seen_refs[ext_id]})",
                    source=source,
                    line=ref_line,
                    field=f"Ntry/{ref_tag}",
                )
            seen_refs[ext_id] = ref_line
        else:
            fingerprint = digest([account_id, booked, amount, description])[:16]
            index = occurrences.get(fingerprint, 0)
            occurrences[fingerprint] = index + 1
            ext_id = f"fp_{fingerprint}_{index}"
        transactions.append(
            make_transaction(
                account_external_id=account_id,
                source_external_id=ext_id,
                status=status,
                booked_date=booked,
                amount=amount,
                description=description,
                value_date=value_date,
                counterparty_name=counterparty,
                reference=reference,
                check_number=check_number,
                remittance=remittance,
            )
        )
    return transactions


def _status(entry: Node, source: str) -> TxnStatus:
    node = entry.child("Sts")
    code = None
    if node is not None:
        code = node.text.strip() or node.value("Cd") or node.value("Prtry")
    if code is None:
        raise ParseError(
            "entry has no status (Sts)", source=source, line=entry.line, field="Ntry/Sts"
        )
    if code == "BOOK":
        return TxnStatus.POSTED
    if code in _PENDING_CODES:
        return TxnStatus.PENDING
    raise ParseError(
        f"unknown entry status {code!r} (expected BOOK, PDNG, FUTR or INFO)",
        source=source,
        line=node.line if node else entry.line,
        field="Ntry/Sts",
    )


def _real(value: str | None) -> str | None:
    """Identifiers that banks fill with the literal NOTPROVIDED carry no information."""
    if value is None or value.strip().upper() == _NOT_PROVIDED:
        return None
    return value.strip()


def _unstructured(tx: Node) -> list[str]:
    return [n.text for n in tx.paths("RmtInf", "Ustrd") if n.text]


def _party_name(tx: Node, role: str) -> str | None:
    party = tx.path("RltdPties", role)
    if party is None:
        return None
    return party.value("Nm") or party.value("Pty", "Nm")


def _remittance(
    details: list[Node],
    currency: str,
    variant: str,
    source: str,
    warnings: list[str],
    *,
    with_end_to_end: bool,
) -> tuple[RemittanceLine, ...]:
    provenance = Provenance(
        source=EvidenceSource.BANK_STRUCTURED, extractor="camt053", extractor_version=variant
    )
    lines: list[RemittanceLine] = []

    def add(reference: str, amount: Money | None) -> None:
        line = RemittanceLine(reference=collapse(reference), provenance=provenance, amount=amount)
        if line not in lines:
            lines.append(line)

    for tx in details:
        for strd in tx.paths("RmtInf", "Strd"):
            numbers = [n.text for n in strd.paths("RfrdDocInf", "Nb") if n.text]
            amount = None
            remitted = strd.path("RfrdDocAmt", "RmtdAmt")
            if remitted is not None and len(numbers) == 1:
                value, ccy = _amount(remitted, source, "RfrdDocAmt/RmtdAmt")
                if ccy == currency:
                    amount = money_from_decimal(
                        value, currency, source=source, line=remitted.line, field="RmtdAmt"
                    )
                else:
                    warnings.append(
                        f"line {remitted.line}: remitted amount is in {ccy}, statement is "
                        f"{currency}; amount ignored"
                    )
            for number in numbers:
                add(number, amount)
            creditor_reference = strd.value("CdtrRefInf", "Ref")
            if creditor_reference:
                add(creditor_reference, None)
        if with_end_to_end:
            end_to_end = _real(tx.value("Refs", "EndToEndId"))
            if end_to_end:
                add(end_to_end, None)
    return tuple(lines)


def _check_detail_sum(
    entry: Node,
    details: list[Node],
    currency: str,
    source: str,
    warnings: list[str],
) -> None:
    """A batch entry's TxDtls amounts should add up to the entry amount (when all are stated)."""
    if len(details) < 2:
        return
    total = Decimal(0)
    for tx in details:
        node = tx.child("Amt")
        if node is None:
            return
        value, ccy = _amount(node, source, "TxDtls/Amt")
        if ccy != currency:
            return
        total += value
    stated = entry.child("Amt")
    if stated is not None and total != Decimal(stated.text.strip()):
        warnings.append(
            f"line {entry.line}: batch entry amount {stated.text.strip()} differs from the sum "
            f"of its transaction details {total}"
        )
