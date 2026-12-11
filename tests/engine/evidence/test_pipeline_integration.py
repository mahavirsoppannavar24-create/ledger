"""The candidate, scoring and pattern stages inside the real pipeline.

The three stages under test are resolved through the default registry; normalisation, entity
resolution, solving, classification and explanation use the test kit's fakes (or the small
fakes below), so this exercises the stage contracts and the pipeline's defect checks end to end.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from decimal import Decimal

from engine.evidence.evidence_kit import canon
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    EntityCluster,
    EntityMatch,
    EntityResolution,
    MatchMethod,
    NormalizedItem,
    NormalizedTxn,
    RefKind,
    RefToken,
    ValidationFailure,
    ValidationReport,
)
from ledger.domain import (
    AdjustmentKind,
    Alias,
    AliasSource,
    BankTransaction,
    Counterparty,
    CounterpartyRole,
    Direction,
    EngineInput,
    EvidenceSource,
    ItemDocumentEvidence,
    OpenItem,
    PaymentTerms,
    Proposal,
    RemittanceEvidence,
    adjustment_sign,
)
from ledger.engine import reconcile
from testkit.builders import counterparty, engine_input, item, txn
from testkit.fake_stages import fake_factories

_REF = re.compile(r"\b([A-Z]{1,4}-\d{2,10})\b")


class FakeRefNormalizer:
    """References by one regular expression; payer = the structured counterparty name."""

    def normalize_transactions(
        self, txns: Sequence[BankTransaction], remittances: Sequence[RemittanceEvidence]
    ) -> tuple[NormalizedTxn, ...]:
        out = []
        for t in txns:
            text = t.description.upper()
            refs = tuple(
                sorted(
                    {
                        RefToken(canon(m), m, RefKind.INVOICE, EvidenceSource.BANK_TEXT)
                        for m in _REF.findall(text)
                    },
                    key=lambda r: (r.canonical, r.kind, r.source),
                )
            )
            payer = t.counterparty_name.upper() if t.counterparty_name else None
            out.append(
                NormalizedTxn(
                    txn=t,
                    cleaned_text=text,
                    payer_name=payer,
                    payer_tokens=tuple(payer.split()) if payer else (),
                    refs=refs,
                    memo_tokens=frozenset(),
                )
            )
        return tuple(out)

    def normalize_items(
        self,
        items: Sequence[OpenItem],
        counterparties: Mapping[str, Counterparty],
        documents: Sequence[ItemDocumentEvidence],
    ) -> tuple[NormalizedItem, ...]:
        out = []
        for i in items:
            name = counterparties[i.counterparty_id].display_name.upper()
            doc = canon(i.doc_number) if i.doc_number else None
            refs = (
                (
                    RefToken(
                        doc, i.doc_number or doc, RefKind.DOC_NUMBER, EvidenceSource.FILE_IMPORT
                    ),
                )
                if doc
                else ()
            )
            out.append(
                NormalizedItem(
                    item=i,
                    name=name,
                    name_tokens=tuple(name.split()),
                    doc_ref=doc,
                    refs=refs,
                    memo_tokens=frozenset(),
                )
            )
        return tuple(out)

    def normalize_name(self, text: str) -> str:
        return text.upper()


class FakeExactNameResolver:
    """One cluster per counterparty; a payer equal to a display name is an exact alias."""

    def resolve(
        self,
        txns: Sequence[NormalizedTxn],
        items: Sequence[NormalizedItem],
        counterparties: Sequence[Counterparty],
        aliases: Sequence[Alias],
    ) -> EntityResolution:
        clusters = {
            f"cl_{c.counterparty_id}": EntityCluster(
                f"cl_{c.counterparty_id}",
                (c.counterparty_id,),
                c.display_name.upper(),
                (c.display_name.upper(),),
            )
            for c in counterparties
        }
        by_name = {c.display_name.upper(): f"cl_{c.counterparty_id}" for c in counterparties}
        matches = {
            t.txn_id: (
                EntityMatch(
                    by_name[t.payer_name],
                    1000,
                    "alias_exact",
                    MatchMethod.ALIAS_EXACT,
                    t.payer_name,
                    AliasSource.MASTER,
                ),
            )
            for t in txns
            if t.payer_name in by_name
        }
        return EntityResolution(
            clusters=clusters,
            cluster_of={c.counterparty_id: f"cl_{c.counterparty_id}" for c in counterparties},
            txn_matches=matches,
        )


class FakeIdentityValidator:
    """Checks the balance identity, score integrity and open-balance bounds."""

    def validate(
        self,
        proposals: Sequence[Proposal],
        engine_input: EngineInput,
        ruleset: Ruleset,
        *,
        quarantined_item_ids: Collection[str] | None = None,
    ) -> ValidationReport:
        items = {i.item_id: i for i in engine_input.items}
        failures = []
        for p in proposals:
            direction = Direction.of_amount(p.txn_amount)
            allocated = sum(a.amount.minor for a in p.allocations)
            adjusted = sum(
                adjustment_sign(a.kind, direction) * a.amount.minor for a in p.adjustments
            )
            if allocated != abs(p.txn_amount.minor) + adjusted:
                failures.append(ValidationFailure(p.proposal_id, "balance", "identity"))
            if p.score_millibits != sum(t.weight_millibits for t in p.explanation.terms):
                failures.append(ValidationFailure(p.proposal_id, "score", "terms"))
            failures.extend(
                ValidationFailure(p.proposal_id, "open", a.item_id)
                for a in p.allocations
                if a.amount.minor > items[a.item_id].open_amount.minor
            )
        return ValidationReport(checked=len(proposals), failures=tuple(failures))


def _overrides() -> dict[str, object]:
    factories = fake_factories()
    for stage in ("candidate_generator", "edge_scorer", "pattern_enumerator"):
        del factories[stage]  # resolved from the default registry
    factories["normalizer"] = lambda r, o: FakeRefNormalizer()
    factories["entity_resolver"] = lambda r, o: FakeExactNameResolver()
    factories["validator"] = lambda r, o: FakeIdentityValidator()
    return factories


def _scenario() -> tuple[EngineInput, dict[str, BankTransaction], dict[str, OpenItem]]:
    acme = counterparty("Acme Corp")
    paper = counterparty("Paper Supply", role=CounterpartyRole.VENDOR)
    other = counterparty("Unrelated Holdings")
    items = {
        "inv1": item(acme, "1250.00", doc_number="INV-1001"),
        "inv2": item(acme, "450.00", doc_number="INV-1002"),
        "inv3": item(acme, "850.00", doc_number="INV-1003"),
        "inv4": item(
            acme,
            "1000.00",
            doc_number="INV-1004",
            issued=-5,
            terms=PaymentTerms(Decimal("0.02"), 10, 30),
        ),
        "bill": item(paper, "310.20", doc_number="B-77"),
    }
    noise = [item(other, f"{5000 + 13 * n}.00", external_id=f"noise{n}") for n in range(20)]
    txns = {
        "exact": txn("1250.00", "ACH CREDIT INV-1001", counterparty_name="Acme Corp", booked=1),
        "lumped": txn(
            "1300.00", "ACH CREDIT INV-1002 INV-1003", counterparty_name="Acme Corp", booked=2
        ),
        "discount": txn("980.00", "ACH CREDIT INV-1004", counterparty_name="Acme Corp", booked=3),
        "bill": txn("-310.20", "BILL PAY B-77", counterparty_name="Paper Supply", booked=4),
        "unknown": txn("99.99", "DEPOSIT", booked=5),
    }
    inp = engine_input(list(txns.values()), [*items.values(), *noise], [acme, paper, other])
    return inp, txns, items


def test_pipeline_with_real_evidence_stages(ruleset: Ruleset) -> None:
    inp, txns, items = _scenario()
    result = reconcile(inp, ruleset, overrides=_overrides())  # type: ignore[arg-type]
    by_txn = {p.txn_id: p for p in result.proposals}
    alloc = {
        name: {a.item_id: a.amount.minor for a in by_txn[t.txn_id].allocations}
        for name, t in txns.items()
        if t.txn_id in by_txn
    }
    assert alloc["exact"] == {items["inv1"].item_id: 125000}
    assert alloc["lumped"] == {items["inv2"].item_id: 45000, items["inv3"].item_id: 85000}
    assert alloc["discount"] == {items["inv4"].item_id: 100000}
    (adj,) = by_txn[txns["discount"].txn_id].adjustments
    assert adj.kind is AdjustmentKind.EARLY_PAYMENT_DISCOUNT and adj.amount.minor == 2000
    assert alloc["bill"] == {items["bill"].item_id: 31020}
    assert "unknown" not in alloc
    assert result.stats.pairs_possible == 4 * 24 + 1 * 1
    assert 0 < result.stats.edges < result.stats.pairs_possible
    assert result.stats.patterns >= 4


def test_pipeline_output_is_independent_of_input_order(ruleset: Ruleset) -> None:
    inp, _, _ = _scenario()
    shuffled = replace(
        inp,
        transactions=tuple(reversed(inp.transactions)),
        items=tuple(reversed(inp.items)),
        counterparties=tuple(reversed(inp.counterparties)),
    )
    a = reconcile(inp, ruleset, overrides=_overrides())  # type: ignore[arg-type]
    b = reconcile(shuffled, ruleset, overrides=_overrides())  # type: ignore[arg-type]
    assert a.output_digest == b.output_digest
    assert a.proposals == b.proposals
