"""Helpers for the normalisation / entity / duplicate stage tests (test-only code).

The stages are always the real implementations built through their registry factories; these
helpers only assemble inputs and run the three stages in pipeline order.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import (
    DuplicateFinding,
    EntityResolution,
    NormalizedItem,
    NormalizedTxn,
    PipelineOptions,
)
from ledger.domain import (
    Alias,
    BankTransaction,
    Counterparty,
    EvidenceSource,
    ExtractedValue,
    ItemDocumentEvidence,
    OpenItem,
    Provenance,
    RemittanceEvidence,
    RemittanceLine,
)
from ledger.engine.duplicates import RuleDuplicateDetector, build_duplicate_detector
from ledger.engine.entities import ClusteringEntityResolver, build_entity_resolver
from ledger.engine.normalize import RuleNormalizer, build_normalizer

OPTIONS = PipelineOptions()


def normalizer(ruleset: Ruleset) -> RuleNormalizer:
    built = build_normalizer(ruleset, OPTIONS)
    assert isinstance(built, RuleNormalizer)
    return built


def resolver(ruleset: Ruleset) -> ClusteringEntityResolver:
    built = build_entity_resolver(ruleset, OPTIONS)
    assert isinstance(built, ClusteringEntityResolver)
    return built


def detector(ruleset: Ruleset) -> RuleDuplicateDetector:
    built = build_duplicate_detector(ruleset, OPTIONS)
    assert isinstance(built, RuleDuplicateDetector)
    return built


def provenance(source: EvidenceSource, extractor: str = "test-extractor") -> Provenance:
    return Provenance(
        source=source,
        extractor=extractor,
        extractor_version="fixture-1",
        document_id="d" * 64 if source is EvidenceSource.DOCUMENT_EXTRACTED else None,
        page=1 if source is EvidenceSource.DOCUMENT_EXTRACTED else None,
        confidence=Decimal("0.9"),
    )


def remittance(
    txn: BankTransaction,
    references: Sequence[str],
    source: EvidenceSource,
    payer: str | None = None,
) -> RemittanceEvidence:
    prov = provenance(source)
    return RemittanceEvidence(
        txn_id=txn.txn_id,
        lines=tuple(RemittanceLine(reference=r, provenance=prov) for r in references),
        payer_name=ExtractedValue("payer_name", payer, prov) if payer is not None else None,
    )


def document(item: OpenItem, **fields: str) -> ItemDocumentEvidence:
    prov = provenance(EvidenceSource.DOCUMENT_EXTRACTED, "azure-di:prebuilt-invoice")
    return ItemDocumentEvidence(
        item_id=item.item_id,
        document_id="d" * 64,
        values=tuple(ExtractedValue(name, value, prov) for name, value in sorted(fields.items())),
    )


@dataclass(frozen=True)
class StageRun:
    txns: tuple[NormalizedTxn, ...]
    items: tuple[NormalizedItem, ...]
    resolution: EntityResolution
    findings: tuple[DuplicateFinding, ...]

    def txn(self, txn_id: str) -> NormalizedTxn:
        return next(t for t in self.txns if t.txn_id == txn_id)


def run_stages(
    ruleset: Ruleset,
    *,
    txns: Sequence[BankTransaction] = (),
    items: Sequence[OpenItem] = (),
    counterparties: Sequence[Counterparty] = (),
    aliases: Sequence[Alias] = (),
    remittances: Sequence[RemittanceEvidence] = (),
    documents: Sequence[ItemDocumentEvidence] = (),
) -> StageRun:
    norm = normalizer(ruleset)
    by_id = {c.counterparty_id: c for c in counterparties}
    n_txns = norm.normalize_transactions(txns, remittances)
    n_items = norm.normalize_items(items, by_id, documents)
    resolution = resolver(ruleset).resolve(n_txns, n_items, counterparties, aliases)
    findings = detector(ruleset).detect(n_txns, n_items, resolution)
    return StageRun(n_txns, n_items, resolution, findings)
