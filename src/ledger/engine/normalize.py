"""Normalisation stage: cleaned bank text, reference tokens, payer names, item names.

Order of operations for a bank description (all on ``prepare_text`` form, punctuation intact,
because rule-set patterns use it):

1. ``noise_patterns`` in rule-set order, every match removed and recorded as a
   ``StrippedSpan(<pattern name>, <text>)``. Noise runs first so that a leading date stamp or
   trace number cannot hide a processor prefix from the start-anchored prefix rule.
2. ``processor_prefixes``, longest first, only at the start of the text, repeatedly
   (``ACH CREDIT ZELLE FROM ...``), each recorded as ``StrippedSpan("processor_prefix", ...)``.
   A prefix matches whole words only (``ACH`` never eats the start of ``ACHESON``).
3. ``reference_patterns`` (each with one capture group) over the remaining text. A capture
   that starts or ends *inside* a word is accepted only if it contains a digit: keyword-glued
   references (``INV000123``, ``PO12345``) carry digits, whereas letter-only captures glued to a
   keyword are the tail of an ordinary word (``PORTLAND`` read as ``PO`` + ``RTLAND``).
4. ``cleaned_text`` = ``normalize_text`` of what remains (references included).
5. Payer name, by precedence: the structured counterparty name; else the payer name of the
   remittance evidence (deterministic sources before language-model readings); else the
   residual text after removing reference matches, stopwords, legal suffixes, tokens shorter
   than ``min_name_token_length`` and purely numeric tokens (store numbers, dates, amounts are
   never part of a name read from free text). ``None`` when nothing remains.
6. ``memo_tokens`` = residual tokens that are neither payer-name tokens, stopwords, legal
   suffixes nor shorter than ``min_name_token_length``.

Structured single-value references (the feed's ``reference``, ``check_number``, remittance
lines, an item's ``doc_number`` / ``references``, document ``InvoiceId`` / ``PurchaseOrder``)
yield the whole value as one token (kind from the field, or from the first reference pattern
that matches the entire value, else ``generic``) plus any pattern matches inside it, so
``INV-000123`` is available both as ``INV123`` and as the invoice number ``123``.

Every ``RefToken`` keeps its evidence source and, for remittance and document values, the
provenance of the line it came from. Tokens are de-duplicated by ``(canonical, kind, source)``
and sorted by that key.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from ledger.canonical import digest
from ledger.config.ruleset import NormalizationRules, Ruleset
from ledger.contracts.engine import (
    NormalizedItem,
    NormalizedTxn,
    Normalizer,
    PipelineOptions,
    RefKind,
    RefToken,
    StrippedSpan,
)
from ledger.domain import (
    BankTransaction,
    Counterparty,
    EvidenceSource,
    ItemDocumentEvidence,
    OpenItem,
    Provenance,
    RemittanceEvidence,
    RemittanceLine,
    SourceSystem,
)
from ledger.engine.text import canonical_reference, normalize_text, prepare_text

__all__ = ["RuleNormalizer", "build_normalizer"]

PROCESSOR_PREFIX_RULE: Final = "processor_prefix"

# Azure Document Intelligence prebuilt-invoice field names carried by ItemDocumentEvidence.
NAME_FIELDS: Final = frozenset({"VendorName", "CustomerName"})
REFERENCE_FIELDS: Final[Mapping[str, RefKind]] = {
    "InvoiceId": RefKind.INVOICE,
    "PurchaseOrder": RefKind.PO,
}

# Evidence source of an item's own structured fields (document number, references). Items come
# from accounting-system records (QuickBooks) or mapped exports: deterministic structured data.
_ITEM_FIELD_SOURCE: Final[Mapping[SourceSystem, EvidenceSource]] = {
    SourceSystem.FILE: EvidenceSource.FILE_IMPORT,
    SourceSystem.QBO: EvidenceSource.ACCOUNTING_RECORD,
    SourceSystem.PLAID: EvidenceSource.BANK_STRUCTURED,
    SourceSystem.MANUAL: EvidenceSource.HUMAN,
}

_CONNECTOR_RE: Final = re.compile(r"[-/._]")
_WS_RE: Final = re.compile(r"\s+")
# Separators left behind at the start of the text when a processor prefix is cut off
# ("ORIG CO NAME:ACME", "ACH CREDIT - ACME"). Other symbols are kept: they may belong to a
# reference ("#1234").
_LEADING_SEPARATORS_RE: Final = re.compile(r"^[\s:;,\-]+")


@dataclass(frozen=True, slots=True)
class _ReferenceRule:
    kind: RefKind
    regex: re.Pattern[str]
    min_length: int


@dataclass(frozen=True, slots=True)
class _RefMatch:
    canonical: str
    raw: str
    kind: RefKind
    start: int  # span of the whole pattern match (keyword included)
    end: int


def _compile(regex: str) -> re.Pattern[str]:
    # Rule-set patterns are validated case-insensitively (config.ruleset._compile); compiling
    # them the same way keeps lower-case literals written by a rule author effective on the
    # upper-cased text.
    return re.compile(regex, re.IGNORECASE)


def _prefix_regex(prefix: str) -> re.Pattern[str]:
    words = [re.escape(word) for word in prefix.split()]
    tail = r"(?![^\W_])" if prefix[-1].isalnum() else ""
    return re.compile("^" + r"\s+".join(words) + tail)


def _name_tokens(text: str) -> list[str]:
    """Tokens of ``normalize_text(text)`` with connectors split: names hold no references."""
    return _CONNECTOR_RE.sub(" ", normalize_text(text)).split()


def _sequence_table(phrases: Iterable[str]) -> dict[str, tuple[tuple[str, ...], ...]]:
    """First token -> token sequences starting with it, longest first."""
    table: dict[str, set[tuple[str, ...]]] = {}
    for phrase in phrases:
        seq = tuple(_name_tokens(phrase))
        if seq:
            table.setdefault(seq[0], set()).add(seq)
    return {first: tuple(sorted(seqs, key=lambda s: (-len(s), s))) for first, seqs in table.items()}


def _remove_sequences(
    tokens: Sequence[str], table: Mapping[str, tuple[tuple[str, ...], ...]]
) -> list[str]:
    """Remove every occurrence of the table's sequences, repeated to a fixpoint.

    Removing one sequence can make another adjacent (``L THE L C`` -> ``L L C`` once the
    stopword goes), so a single pass would not be idempotent.
    """
    current = list(tokens)
    while True:
        out: list[str] = []
        changed = False
        i = 0
        while i < len(current):
            for seq in table.get(current[i], ()):
                if tuple(current[i : i + len(seq)]) == seq:
                    i += len(seq)
                    changed = True
                    break
            else:
                out.append(current[i])
                i += 1
        if not changed:
            return out
        current = out


def _provenance_key(provenance: Provenance | None) -> str:
    return "" if provenance is None else digest(provenance)


class RuleNormalizer:
    """``Normalizer`` driven by a rule set's ``normalization`` section. Stateless after build."""

    def __init__(self, rules: NormalizationRules) -> None:
        self._strip_zeros = rules.strip_reference_leading_zeros
        self._min_token = rules.min_name_token_length
        prefixes = {prepare_text(p) for p in rules.processor_prefixes}
        self._prefixes = tuple(
            _prefix_regex(p) for p in sorted((p for p in prefixes if p), key=lambda p: (-len(p), p))
        )
        self._noise = tuple((n.name, _compile(n.regex)) for n in rules.noise_patterns)
        self._references = tuple(
            _ReferenceRule(RefKind(r.kind), _compile(r.regex), r.min_length)
            for r in rules.reference_patterns
        )
        self._stop_table = _sequence_table((*rules.stopwords, *rules.legal_suffixes))
        self._excluded_tokens = frozenset(
            tok
            for phrase in (*rules.stopwords, *rules.legal_suffixes)
            for tok in _name_tokens(phrase)
        )
        overall_min = min((r.min_length for r in self._references), default=1)
        per_kind: dict[RefKind, int] = {}
        for rule in self._references:
            per_kind[rule.kind] = min(per_kind.get(rule.kind, rule.min_length), rule.min_length)
        # A structured value of a kind no pattern describes falls back to the most permissive
        # configured minimum: the rule set has expressed no stricter policy for it.
        self._min_length = {kind: per_kind.get(kind, overall_min) for kind in RefKind}

    # -- names ---------------------------------------------------------------------------------

    def normalize_name(self, text: str) -> str:
        tokens = _name_tokens(text)
        kept = _remove_sequences(tokens, self._stop_table)
        # A name made only of stopwords / legal suffixes ("The Company", "LLC") keeps its
        # unstripped form: dropping it would leave a counterparty with no name at all.
        return " ".join(kept if kept else tokens)

    def unstripped_name(self, text: str) -> str:
        """``normalize_name`` without stopword / legal-suffix removal.

        Entity resolution uses it for truncated-prefix matching: a bank field cut inside a
        legal suffix ("ACME PLUMBING IN" from "ACME PLUMBING INC") is a prefix of the
        unstripped form only.
        """
        return " ".join(_name_tokens(text))

    def is_stop_prefix(self, token: str) -> bool:
        """Whether ``token`` is a strict prefix of a stopword or legal-suffix token."""
        return any(
            len(token) < len(stop) and stop.startswith(token) for stop in self._excluded_tokens
        )

    def _memo_tokens(self, tokens: Iterable[str], exclude: frozenset[str]) -> frozenset[str]:
        return frozenset(
            tok
            for tok in tokens
            if len(tok) >= self._min_token
            and tok not in exclude
            and tok not in self._excluded_tokens
        )

    # -- references ----------------------------------------------------------------------------

    def _pattern_matches(self, text: str) -> list[_RefMatch]:
        found: list[_RefMatch] = []
        for rule in self._references:
            for match in rule.regex.finditer(text):
                raw = match.group(1)
                if raw is None:
                    continue
                start, end = match.span(1)
                inside_word = (start > 0 and text[start - 1].isalnum()) or (
                    end < len(text) and text[end].isalnum()
                )
                if inside_word and not any(ch.isdigit() for ch in raw):
                    continue
                canonical = canonical_reference(raw, self._strip_zeros)
                if len(canonical) < rule.min_length:
                    continue
                found.append(_RefMatch(canonical, raw, rule.kind, match.start(), match.end()))
        return found

    def _classify(self, prepared: str) -> RefKind:
        for rule in self._references:
            if rule.regex.fullmatch(prepared):
                return rule.kind
        return RefKind.GENERIC

    def _value_refs(
        self,
        raw: str,
        kind: RefKind | None,
        source: EvidenceSource,
        provenance: Provenance | None,
        *,
        enforce_min_length: bool = True,
    ) -> list[RefToken]:
        prepared = prepare_text(raw)
        whole_kind = kind if kind is not None else self._classify(prepared)
        canonical = canonical_reference(raw, self._strip_zeros)
        out: list[RefToken] = []
        if canonical and (not enforce_min_length or len(canonical) >= self._min_length[whole_kind]):
            out.append(RefToken(canonical, prepared, whole_kind, source, provenance))
        out.extend(
            RefToken(m.canonical, m.raw, m.kind, source, provenance)
            for m in self._pattern_matches(prepared)
        )
        return out

    def _line_refs(self, line: RemittanceLine) -> list[RefToken]:
        return self._value_refs(line.reference, None, line.provenance.source, line.provenance)

    # -- transactions --------------------------------------------------------------------------

    def _clean(self, description: str) -> tuple[str, list[StrippedSpan]]:
        text = prepare_text(description)
        stripped: list[StrippedSpan] = []
        for name, regex in self._noise:
            removed = [m.group(0) for m in regex.finditer(text) if m.group(0).strip()]
            if removed:
                stripped.extend(StrippedSpan(name, r.strip()) for r in removed)
                text = _WS_RE.sub(" ", regex.sub(" ", text)).strip()
        changed = True
        while changed and text:
            changed = False
            for regex in self._prefixes:
                match = regex.match(text)
                if match is not None:
                    stripped.append(StrippedSpan(PROCESSOR_PREFIX_RULE, match.group(0)))
                    text = _LEADING_SEPARATORS_RE.sub("", text[match.end() :])
                    changed = True
                    break
        return text, stripped

    def _residual_name(self, residual_tokens: Sequence[str]) -> str | None:
        """Payer name read from free text, or ``None``.

        Stop sequences are removed again after the length / digit filter, because dropping a
        token can make a stop sequence adjacent; the result is then a fixed point of
        ``normalize_name``, so payer names and counterparty names live in the same space.
        """
        tokens = _remove_sequences(
            _CONNECTOR_RE.sub(" ", " ".join(residual_tokens)).split(), self._stop_table
        )
        kept = [tok for tok in tokens if len(tok) >= self._min_token and not tok.isdigit()]
        return " ".join(_remove_sequences(kept, self._stop_table)) or None

    def _payer_from_remittance(self, evidence: Sequence[RemittanceEvidence]) -> str | None:
        candidates = sorted(
            (
                ev.payer_name.provenance.source is EvidenceSource.LLM_INTERPRETED,
                self.normalize_name(ev.payer_name.text),
            )
            for ev in evidence
            if ev.payer_name is not None
        )
        for _, name in candidates:
            if name:
                return name
        return None

    def _normalize_txn(
        self, txn: BankTransaction, evidence: Sequence[RemittanceEvidence]
    ) -> NormalizedTxn:
        text, stripped = self._clean(txn.description)
        matches = self._pattern_matches(text)
        refs: list[RefToken] = [
            RefToken(m.canonical, m.raw, m.kind, EvidenceSource.BANK_TEXT) for m in matches
        ]
        if txn.reference:
            refs.extend(self._value_refs(txn.reference, None, EvidenceSource.BANK_STRUCTURED, None))
        if txn.check_number:
            refs.extend(
                self._value_refs(
                    txn.check_number, RefKind.CHECK, EvidenceSource.BANK_STRUCTURED, None
                )
            )
        for line in txn.remittance:
            refs.extend(self._line_refs(line))
        for ev in evidence:
            for line in ev.lines:
                refs.extend(self._line_refs(line))

        mask = [False] * len(text)
        for m in matches:
            mask[m.start : m.end] = [True] * (m.end - m.start)
        residual = "".join(" " if masked else ch for ch, masked in zip(text, mask, strict=True))
        residual_tokens = normalize_text(residual).split()

        payer: str | None = None
        if txn.counterparty_name:
            payer = self.normalize_name(txn.counterparty_name) or None
        if payer is None:
            payer = self._payer_from_remittance(evidence)
        if payer is None:
            payer = self._residual_name(residual_tokens)
        payer_tokens = tuple(payer.split()) if payer else ()

        return NormalizedTxn(
            txn=txn,
            cleaned_text=normalize_text(text),
            payer_name=payer,
            payer_tokens=payer_tokens,
            refs=_dedupe(refs),
            memo_tokens=self._memo_tokens(residual_tokens, frozenset(payer_tokens)),
            stripped=tuple(stripped),
        )

    def normalize_transactions(
        self, txns: Sequence[BankTransaction], remittances: Sequence[RemittanceEvidence]
    ) -> tuple[NormalizedTxn, ...]:
        by_txn: dict[str, list[RemittanceEvidence]] = {}
        for ev in remittances:
            by_txn.setdefault(ev.txn_id, []).append(ev)
        # Evidence order must not influence the result: sort each transaction's evidence by
        # its canonical digest (the order the pipeline also uses).
        ordered = {k: sorted(v, key=digest) for k, v in by_txn.items()}
        return tuple(self._normalize_txn(t, ordered.get(t.txn_id, ())) for t in txns)

    # -- items ---------------------------------------------------------------------------------

    def _normalize_item(
        self,
        item: OpenItem,
        counterparty: Counterparty,
        documents: Sequence[ItemDocumentEvidence],
    ) -> NormalizedItem:
        name = self.normalize_name(counterparty.display_name)
        field_source = _ITEM_FIELD_SOURCE[item.source.system]
        refs: list[RefToken] = []
        doc_ref: str | None = None
        if item.doc_number:
            doc_ref = canonical_reference(item.doc_number, self._strip_zeros) or None
            # The item's own number is its identity, not an extracted guess: no minimum length.
            refs.extend(
                self._value_refs(
                    item.doc_number,
                    RefKind.DOC_NUMBER,
                    field_source,
                    None,
                    enforce_min_length=False,
                )
            )
        for reference in item.references:
            refs.extend(self._value_refs(reference, None, field_source, None))
        extra: set[str] = set()
        for document in documents:
            for value in document.values:
                if value.field in NAME_FIELDS:
                    extra.add(self.normalize_name(value.text))
                elif value.field in REFERENCE_FIELDS:
                    refs.extend(
                        self._value_refs(
                            value.text,
                            REFERENCE_FIELDS[value.field],
                            value.provenance.source,
                            value.provenance,
                        )
                    )
        extra.discard(name)
        extra.discard("")
        return NormalizedItem(
            item=item,
            name=name,
            name_tokens=tuple(name.split()),
            doc_ref=doc_ref,
            refs=_dedupe(refs),
            memo_tokens=self._memo_tokens(normalize_text(item.memo or "").split(), frozenset()),
            extra_names=tuple(sorted(extra)),
        )

    def normalize_items(
        self,
        items: Sequence[OpenItem],
        counterparties: Mapping[str, Counterparty],
        documents: Sequence[ItemDocumentEvidence],
    ) -> tuple[NormalizedItem, ...]:
        by_item: dict[str, list[ItemDocumentEvidence]] = {}
        for document in documents:
            by_item.setdefault(document.item_id, []).append(document)
        return tuple(
            self._normalize_item(i, counterparties[i.counterparty_id], by_item.get(i.item_id, ()))
            for i in items
        )


def _dedupe(refs: Iterable[RefToken]) -> tuple[RefToken, ...]:
    """One token per ``(canonical, kind, source)``; the representative is the smallest
    ``(raw, provenance digest)`` so the choice does not depend on discovery order."""
    best: dict[tuple[str, RefKind, EvidenceSource], tuple[tuple[str, str], RefToken]] = {}
    for ref in refs:
        key = (ref.canonical, ref.kind, ref.source)
        rank = (ref.raw, _provenance_key(ref.provenance))
        current = best.get(key)
        if current is None or rank < current[0]:
            best[key] = (rank, ref)
    return tuple(best[key][1] for key in sorted(best))


def build_normalizer(ruleset: Ruleset, options: PipelineOptions) -> Normalizer:
    """Registry factory (``ledger.engine.registry``). Options do not affect normalisation."""
    return RuleNormalizer(ruleset.normalization)
