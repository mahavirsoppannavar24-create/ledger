"""Builders for engine-stage inputs used by the evidence/pattern tests.

The normaliser and entity resolver are separate stages; these helpers construct their outputs
(``NormalizedTxn``, ``NormalizedItem``, ``EntityResolution``) directly so the candidate,
scoring and pattern stages can be tested in isolation. Test code only.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from hypothesis import strategies as st

from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    EntityCluster,
    EntityMatch,
    EntityResolution,
    MatchContext,
    MatchMethod,
    NormalizedItem,
    NormalizedTxn,
    PipelineOptions,
    RefKind,
    RefToken,
)
from ledger.domain import (
    AliasSource,
    BankTransaction,
    Counterparty,
    Direction,
    EvidenceSource,
    OpenItem,
    PaymentTerms,
)
from ledger.money import DEFAULT_REGISTRY
from testkit.builders import BASE_DATE, counterparty, item, txn


def canon(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", text.upper())


def ref(
    text: str,
    source: EvidenceSource = EvidenceSource.BANK_TEXT,
    kind: RefKind = RefKind.INVOICE,
) -> RefToken:
    return RefToken(canonical=canon(text), raw=text, kind=kind, source=source)


def ntxn(
    t: BankTransaction,
    *,
    refs: Sequence[RefToken] = (),
    payer: str | None = None,
    memo: Sequence[str] = (),
) -> NormalizedTxn:
    return NormalizedTxn(
        txn=t,
        cleaned_text=t.description.upper(),
        payer_name=payer,
        payer_tokens=tuple(payer.split()) if payer else (),
        refs=tuple(sorted(refs, key=lambda r: (r.canonical, r.kind, r.source))),
        memo_tokens=frozenset(memo),
    )


def nitem(
    i: OpenItem,
    *,
    name: str = "PARTY",
    refs: Sequence[str] = (),
    memo: Sequence[str] = (),
) -> NormalizedItem:
    doc = canon(i.doc_number) if i.doc_number else None
    tokens = [ref(r, EvidenceSource.FILE_IMPORT, RefKind.GENERIC) for r in refs]
    if doc:
        tokens.append(
            RefToken(doc, i.doc_number or doc, RefKind.DOC_NUMBER, EvidenceSource.FILE_IMPORT)
        )
    return NormalizedItem(
        item=i,
        name=name,
        name_tokens=tuple(name.split()),
        doc_ref=doc,
        refs=tuple(sorted(tokens, key=lambda r: (r.canonical, r.kind, r.source))),
        memo_tokens=frozenset(memo),
    )


def cluster_id(cp: Counterparty) -> str:
    return f"cl_{cp.counterparty_id}"


def resolution(
    counterparties: Sequence[Counterparty],
    matches: Mapping[str, Sequence[tuple[Counterparty, str]]] | None = None,
) -> EntityResolution:
    """One cluster per counterparty; ``matches`` maps txn id -> [(counterparty, level)]."""
    clusters = {
        cluster_id(c): EntityCluster(
            cluster_id=cluster_id(c),
            counterparty_ids=(c.counterparty_id,),
            canonical_name=c.display_name.upper(),
            names=(c.display_name.upper(),),
        )
        for c in counterparties
    }
    txn_matches: dict[str, tuple[EntityMatch, ...]] = {}
    for txn_id, entries in (matches or {}).items():
        txn_matches[txn_id] = tuple(
            EntityMatch(
                cluster_id=cluster_id(cp),
                similarity_permille={"alias_exact": 1000, "strong": 950, "good": 850}.get(
                    level, 700
                ),
                level=level,  # type: ignore[arg-type]
                method=MatchMethod.ALIAS_EXACT if level == "alias_exact" else MatchMethod.CHARACTER,
                matched_name=cp.display_name.upper(),
                alias_source=AliasSource.MASTER,
            )
            for cp, level in entries
        )
    return EntityResolution(
        clusters=clusters,
        cluster_of={c.counterparty_id: cluster_id(c) for c in counterparties},
        txn_matches=txn_matches,
    )


def population(items: Sequence[NormalizedItem]) -> dict[tuple[str, Direction], tuple[int, ...]]:
    buckets: dict[tuple[str, Direction], list[int]] = {}
    for n in items:
        buckets.setdefault((n.item.open_amount.currency, n.item.direction), []).append(
            n.item.open_amount.minor
        )
    return {key: tuple(sorted(values)) for key, values in buckets.items()}


def context(
    ruleset: Ruleset,
    txns: Sequence[NormalizedTxn],
    items: Sequence[NormalizedItem],
    res: EntityResolution,
    options: PipelineOptions | None = None,
) -> MatchContext:
    return MatchContext(
        ruleset=ruleset,
        options=options or PipelineOptions(),
        as_of=BASE_DATE,
        txns={n.txn_id: n for n in txns},
        items={n.item_id: n for n in items},
        resolution=res,
        population=population(items),
    )


def with_rules(ruleset: Ruleset, **sections: Mapping[str, Any]) -> Ruleset:
    """A validated copy of ``ruleset`` with keys of top-level sections replaced."""
    data = ruleset.model_dump(mode="python")
    for section, updates in sections.items():
        data[section] = {**data[section], **updates}
    return Ruleset.model_validate(data)


def with_adjustments(ruleset: Ruleset, adjustments: Sequence[Mapping[str, Any]]) -> Ruleset:
    data = ruleset.model_dump(mode="python")
    data["adjustments"] = list(adjustments)
    return Ruleset.model_validate(data)


# ============================================================================================
# Random scenarios for property tests
# ============================================================================================

CURRENCIES: tuple[str, ...] = ("USD", "JPY", "KWD")
DOC_POOL: tuple[str, ...] = (
    "INV-1001",
    "INV-1002",
    "INV-1003",
    "INV-21002",
    "INV-5001",
    "B-77",
    "PO-90210",
)
DESCRIPTIONS: tuple[str, ...] = ("ACH CREDIT", "STRIPE TRANSFER", "WIRE IN", "WIRE OUT", "DEPOSIT")
LEVELS: tuple[str, ...] = ("alias_exact", "strong", "good", "weak")


@dataclass(frozen=True)
class Scenario:
    txns: list[NormalizedTxn]
    items: list[NormalizedItem]
    res: EntityResolution
    parties: list[Counterparty]

    def ctx(self, ruleset: Ruleset, options: PipelineOptions | None = None) -> MatchContext:
        return context(ruleset, self.txns, self.items, self.res, options)

    def reversed_ctx(
        self, ruleset: Ruleset, options: PipelineOptions | None = None
    ) -> MatchContext:
        return context(
            ruleset, list(reversed(self.txns)), list(reversed(self.items)), self.res, options
        )


def _major(minor: int, currency: str) -> Decimal:
    return Decimal(minor).scaleb(-DEFAULT_REGISTRY.get(currency).exponent)


@st.composite
def scenarios(
    draw: st.DrawFn,
    max_items: int = 10,
    max_txns: int = 5,
    currencies: tuple[str, ...] = CURRENCIES,
) -> Scenario:
    parties = [counterparty(f"Party {n}") for n in range(3)]
    item_count = draw(st.integers(0, max_items))
    items: list[NormalizedItem] = []
    for n in range(item_count):
        currency = draw(st.sampled_from(currencies))
        direction = draw(st.sampled_from([Direction.RECEIVABLE, Direction.PAYABLE]))
        total = draw(st.integers(1, 6000))
        open_minor = draw(st.one_of(st.just(total), st.integers(1, total)))
        discount = draw(st.booleans())
        built = item(
            parties[draw(st.integers(0, 2))],
            _major(total, currency),
            open_amount=_major(open_minor, currency),
            doc_number=draw(st.one_of(st.none(), st.sampled_from(DOC_POOL))),
            issued=draw(st.integers(-120, 0)),
            due_days=draw(st.sampled_from([None, 0, 15, 30])),
            currency=currency,
            direction=direction,
            terms=PaymentTerms(Decimal("0.02"), 10, 30) if discount else None,
            external_id=f"x{n}",
        )
        items.append(nitem(built, memo=draw(st.sets(st.sampled_from(["UNIT", "4B", "LEASE"])))))
    txn_count = draw(st.integers(0, max_txns))
    txns: list[NormalizedTxn] = []
    matches: dict[str, list[tuple[Counterparty, str]]] = {}
    for n in range(txn_count):
        if items and draw(st.booleans()):
            # Anchor the amount on an item (or a pair of items) to exercise real matches.
            anchor = draw(st.sampled_from(items)).item
            currency = anchor.open_amount.currency
            magnitude = anchor.open_amount.minor + draw(st.sampled_from([0, 0, 0, 3, -2, 150]))
            outflow = anchor.direction is Direction.PAYABLE
        else:
            currency = draw(st.sampled_from(currencies))
            magnitude = draw(st.integers(1, 9000))
            outflow = draw(st.booleans())
        magnitude = max(1, magnitude)
        signed = -magnitude if outflow else magnitude
        t = txn(
            _major(signed, currency),
            draw(st.sampled_from(DESCRIPTIONS)),
            booked=draw(st.integers(-130, 200)),
            currency=currency,
            external_id=f"t{n}",
        )
        refs = [
            ref(text, draw(st.sampled_from(list(EvidenceSource))))
            for text in draw(st.sets(st.sampled_from([*DOC_POOL, "1002", "0090210", "77"])))
        ]
        chosen = draw(st.sets(st.integers(0, 2), max_size=2))
        entries = [(parties[k], draw(st.sampled_from(LEVELS))) for k in sorted(chosen)]
        payer = "PARTY" if entries or draw(st.booleans()) else None
        nt = ntxn(t, refs=refs, payer=payer, memo=draw(st.sets(st.sampled_from(["UNIT", "4B"]))))
        txns.append(nt)
        if entries:
            matches[nt.txn_id] = entries
    return Scenario(txns, items, resolution(parties, matches), parties)
