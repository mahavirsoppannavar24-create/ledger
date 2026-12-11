"""Entity resolution: counterparty clusters and payer-to-cluster matches.

Clusters
--------
Every counterparty contributes its normalised display name (source ``master``) and all its
aliases (any source). Two counterparties are *compared* only if they share a blocking token:
a token whose document frequency (number of counterparties using it) is at most
``max(MIN_RARE_LIMIT, N * rare_token_max_frequency_permille // 1000)``. The floor matters for
small books: at 50 permille a proportional limit is below 2 for fewer than 40 counterparties,
and a pair always has document frequency >= 2, so linking would be disabled outright; and in a
book of 30, three variants of "GRANITE PEAK ..." must still meet. A token shared by at most
``MIN_RARE_LIMIT`` counterparties costs at most ``C(8, 2) = 28`` comparisons. With
``cluster_require_shared_rare_token = false`` any shared token blocks. In both modes a token
used by more than ``MAX_BLOCK_POSTING`` counterparties is never a blocking key: such tokens
(``PROPERTIES``, ``SERVICES``) carry no identity, and comparing all their pairs is exactly the
quadratic step blocking exists to avoid. The number of compared pairs is therefore at most
``sum over blocking tokens of C(min(df, cap), 2)``; ``stats`` reports it.

Counterparties whose normalised names are identical are always compared (the commonest
master-data duplicate), through a whole-name blocking key with the same posting cap.

A compared pair is linked when the best similarity of any of their names is at least
``cluster_link_min_permille``. Similarity is the larger of the character similarity of the
token-sorted names and the token-set similarity, except that the token-set "subset" shortcut
(one name's tokens contained in the other's scores 1000) does not count when the names share a
single token: one shared word ("ACME" vs "ACME PLUMBING") is not identity, and single-link
clustering would otherwise chain every "SMITH ..." into one entity.

Counterparties with the same ``tax_id_digest`` are linked unconditionally (same legal entity);
counterparties with different digests are never in one cluster (cannot-link). Links are applied
strongest first, ties by ids, in a union-find whose roots carry the cluster's digest; a union
that would join two different digests is refused and counted. Applying links in a fixed order
makes the result independent of input order even when the cannot-link constraint forces a
choice (A-B and B-C linked, A and C with different digests: the stronger link wins).

Payer matching
--------------
For each transaction with a payer name, per cluster the best of:

* ``alias_exact``: the payer equals a name of the cluster (``alias_source`` = that name's
  source; ``master`` for display names). Identical alias text on two clusters matches both.
* ``truncated_prefix``: the payer has at least ``truncation_min_chars`` characters and is a
  strict prefix of a cluster name (stripped or unstripped of legal suffixes), or ends in a
  fragment of a stopword / legal suffix and equals a name without it. ACH company-name fields
  are cut at 16 characters, so a prefix of 16 or more characters is ``strong`` and a shorter
  one ``good``; the reported similarity is the threshold of that level.
* ``token_set`` / ``character``: similarity against names reached through the inverted index
  (payer tokens and 4-character token prefixes, rarest keys first, bounded by
  ``MAX_TXN_CANDIDATE_NAMES``). Level from the strong / good / weak thresholds. Free-text
  payers carry memo words, so a cluster name wholly contained in the payer still counts; but
  when that containment rests on one shared word the similarity is capped at the ``good``
  threshold (a single-word name inside a longer payer), or at ``weak`` (a single-word payer
  that is one word of a longer name), so a generic one-word name never outranks a cluster
  that explains the whole payer.

Matches are ranked by (level, -similarity, cluster id) and the first ``txn_top_k`` kept.
"""

from __future__ import annotations

import bisect
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from ledger.canonical import content_id
from ledger.config.ruleset import EntityRules, Ruleset
from ledger.contracts.engine import (
    EntityCluster,
    EntityMatch,
    EntityResolution,
    EntityResolver,
    MatchMethod,
    NormalizedItem,
    NormalizedTxn,
    PipelineOptions,
)
from ledger.domain import Alias, AliasSource, Counterparty
from ledger.engine.normalize import RuleNormalizer
from ledger.engine.text import char_similarity_permille, token_set_permille
from ledger.errors import EngineInputError

__all__ = [
    "ACH_COMPANY_NAME_CHARS",
    "MAX_BLOCK_POSTING",
    "MAX_TXN_CANDIDATE_NAMES",
    "MIN_RARE_LIMIT",
    "STAT_KEYS",
    "ClusteringEntityResolver",
    "build_entity_resolver",
    "cluster_similarity_permille",
    "payer_similarity_permille",
]

# NACHA company-name fields hold 16 characters; longer names arrive cut at that length.
ACH_COMPANY_NAME_CHARS: Final = 16
# Blocking keys used by more counterparties than this are skipped (see module docstring).
MAX_BLOCK_POSTING: Final = 256
# A token shared by at most this many counterparties is always a blocking key.
MIN_RARE_LIMIT: Final = 8
# Upper bound on fuzzy name comparisons per distinct payer name.
MAX_TXN_CANDIDATE_NAMES: Final = 128
_PREFIX_KEY_CHARS: Final = 4

# Keys always present in ``EntityResolution.stats`` (zero when nothing was counted).
STAT_KEYS: Final = (
    "counterparties",
    "names",
    "rare_token_limit",
    "block_posting_limit",
    "blocking_keys",
    "blocking_tokens_skipped",
    "cluster_candidate_pairs",
    "cluster_comparisons",
    "linked_pairs",
    "tax_id_links",
    "unions",
    "cannot_link_refusals",
    "clusters",
    "multi_member_clusters",
    "txns",
    "txns_with_payer",
    "distinct_payers",
    "txn_comparisons",
    "truncation_scans",
    "txns_matched",
)

Level = Literal["alias_exact", "strong", "good", "weak"]
_LEVEL_RANK: Final[Mapping[str, int]] = {"alias_exact": 0, "strong": 1, "good": 2, "weak": 3}
_SOURCE_RANK: Final[Mapping[AliasSource, int]] = {
    AliasSource.MASTER: 0,
    AliasSource.MANUAL: 1,
    AliasSource.LEARNED: 2,
    AliasSource.DOCUMENT: 3,
}
_METHOD_RANK: Final[Mapping[MatchMethod, int]] = {
    MatchMethod.ALIAS_EXACT: 0,
    MatchMethod.TRUNCATED_PREFIX: 1,
    MatchMethod.TOKEN_SET: 2,
    MatchMethod.CHARACTER: 3,
}


# --------------------------------------------------------------------------------------------
# Similarities with subset guards
# --------------------------------------------------------------------------------------------


def _single_word_subset(a: set[str], b: set[str]) -> bool:
    """One token set strictly inside the other, with exactly one token in common."""
    return a != b and (a < b or b < a) and len(a & b) == 1


def cluster_similarity_permille(a: str, b: str) -> int:
    """Similarity of two counterparty names for cluster linking (symmetric)."""
    if a == b:
        return 1000 if a else 0
    best = char_similarity_permille(a, b)
    if not _single_word_subset(set(a.split()), set(b.split())):
        best = max(best, token_set_permille(a, b))
    return best


def payer_similarity_permille(
    payer: str, name: str, *, contained_cap: int, fragment_cap: int
) -> tuple[int, MatchMethod]:
    """Similarity of a payer string to a cluster name, and the method that produced it.

    When the only shared token is a whole single-word name inside a longer payer string
    ("ACME" in "ACME RENT"), the token-set value is capped at ``contained_cap``; when the payer
    is a single word of a longer name ("ACME" against "ACME PLUMBING"), at ``fragment_cap``.
    Uncapped, both would score 1000 and outrank the cluster that explains the whole payer.
    """
    char = char_similarity_permille(payer, name)
    token_set = token_set_permille(payer, name)
    payer_set, name_set = set(payer.split()), set(name.split())
    if _single_word_subset(payer_set, name_set):
        token_set = min(token_set, contained_cap if name_set < payer_set else fragment_cap)
    if token_set >= char:
        return token_set, MatchMethod.TOKEN_SET
    return char, MatchMethod.CHARACTER


# --------------------------------------------------------------------------------------------
# Union-find with cannot-link
# --------------------------------------------------------------------------------------------


class _UnionFind:
    def __init__(self, members: Iterable[str], digest_of: Mapping[str, str | None]) -> None:
        self._parent = {m: m for m in members}
        self._digest = {m: digest_of[m] for m in self._parent}
        self.refusals = 0
        self.unions = 0

    def find(self, x: str) -> str:
        root = x
        while self._parent[root] != root:
            root = self._parent[root]
        while self._parent[x] != root:  # path compression
            self._parent[x], x = root, self._parent[x]
        return root

    def union(self, a: str, b: str) -> bool:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        da, db = self._digest[ra], self._digest[rb]
        if da is not None and db is not None and da != db:
            self.refusals += 1
            return False
        keep, drop = (ra, rb) if ra < rb else (rb, ra)
        self._parent[drop] = keep
        self._digest[keep] = da if da is not None else db
        self.unions += 1
        return True


# --------------------------------------------------------------------------------------------
# Resolver
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Candidate:
    """A possible match of one payer to one cluster; ``key`` orders best first."""

    cluster_id: str
    level: Level
    similarity: int
    method: MatchMethod
    name: str
    source: AliasSource

    @property
    def key(self) -> tuple[int, int, int, int, str]:
        return (
            _LEVEL_RANK[self.level],
            -self.similarity,
            _METHOD_RANK[self.method],
            _SOURCE_RANK[self.source],
            self.name,
        )

    def to_match(self) -> EntityMatch:
        return EntityMatch(
            cluster_id=self.cluster_id,
            similarity_permille=self.similarity,
            level=self.level,
            method=self.method,
            matched_name=self.name,
            alias_source=self.source,
        )


def _add_name(table: dict[str, AliasSource], name: str, source: AliasSource) -> None:
    if not name:
        return
    current = table.get(name)
    if current is None or _SOURCE_RANK[source] < _SOURCE_RANK[current]:
        table[name] = source


class _MatchIndex:
    """Read-only lookup structures over cluster names for payer matching."""

    def __init__(
        self,
        cluster_names: Mapping[str, Mapping[str, AliasSource]],
        unstripped: Mapping[str, set[str]],
    ) -> None:
        entries: dict[str, list[tuple[str, AliasSource]]] = {}
        for cluster_id in sorted(cluster_names):
            for name, source in sorted(cluster_names[cluster_id].items()):
                entries.setdefault(name, []).append((cluster_id, source))
        self.entries = entries
        keys: dict[str, set[str]] = {}
        for name in entries:
            for key in _index_keys(name):
                keys.setdefault(key, set()).add(name)
        self.postings = {key: tuple(sorted(names)) for key, names in keys.items()}
        variants = {(name, name) for name in entries}
        for name, forms in unstripped.items():
            variants.update((form, name) for form in forms if form)
        self.variants = sorted(variants)


def _index_keys(name: str) -> set[str]:
    keys: set[str] = set()
    for token in name.split():
        keys.add("t:" + token)
        if len(token) >= _PREFIX_KEY_CHARS:
            keys.add("p:" + token[:_PREFIX_KEY_CHARS])
    return keys


class ClusteringEntityResolver:
    """``EntityResolver`` implementing the module docstring."""

    def __init__(self, rules: EntityRules, normalizer: RuleNormalizer) -> None:
        self._rules = rules
        self._normalizer = normalizer

    # -- levels ------------------------------------------------------------------------------

    def _level(self, similarity: int) -> Level | None:
        if similarity >= self._rules.strong_permille:
            return "strong"
        if similarity >= self._rules.good_permille:
            return "good"
        if similarity >= self._rules.weak_permille:
            return "weak"
        return None

    # -- clustering --------------------------------------------------------------------------

    def _cluster(
        self,
        counterparties: Sequence[Counterparty],
        names: Mapping[str, Mapping[str, AliasSource]],
        stats: Counter[str],
    ) -> dict[str, str]:
        """counterparty id -> root id (the smallest member id of its cluster)."""
        ids = [c.counterparty_id for c in counterparties]
        token_sets = {cp: {tok for name in names[cp] for tok in name.split()} for cp in ids}
        df: Counter[str] = Counter(tok for cp in ids for tok in token_sets[cp])
        rare_limit = max(
            MIN_RARE_LIMIT, len(ids) * self._rules.rare_token_max_frequency_permille // 1000
        )
        block_limit = min(
            rare_limit if self._rules.cluster_require_shared_rare_token else MAX_BLOCK_POSTING,
            MAX_BLOCK_POSTING,
        )
        stats["rare_token_limit"] = rare_limit
        stats["block_posting_limit"] = block_limit
        postings: dict[str, list[str]] = {}
        for cp in ids:  # ids are sorted, so every posting list is sorted
            for tok in token_sets[cp]:
                if 2 <= df[tok] <= block_limit:
                    postings.setdefault(tok, []).append(cp)
        # Whole-name keys: identical names are compared even when their tokens are common.
        by_name: dict[str, list[str]] = {}
        for cp in ids:
            for name in names[cp]:
                by_name.setdefault(name, []).append(cp)
        for name, members in by_name.items():
            if 2 <= len(members) <= MAX_BLOCK_POSTING:
                postings["\x00" + name] = members
        stats["blocking_keys"] = len(postings)
        stats["blocking_tokens_skipped"] = sum(1 for n in df.values() if n > block_limit)

        pairs: set[tuple[str, str]] = set()
        for members in postings.values():
            for i, a in enumerate(members):
                for b in members[i + 1 :]:
                    pairs.add((a, b))
        stats["cluster_candidate_pairs"] = len(pairs)

        links: list[tuple[int, str, str]] = []
        comparisons = 0
        threshold = self._rules.cluster_link_min_permille
        for a, b in pairs:
            best = 0
            for name_a in names[a]:
                for name_b in names[b]:
                    comparisons += 1
                    best = max(best, cluster_similarity_permille(name_a, name_b))
            if best >= threshold:
                links.append((best, a, b))
        stats["cluster_comparisons"] = comparisons
        stats["linked_pairs"] = len(links)

        digest_of = {c.counterparty_id: c.tax_id_digest for c in counterparties}
        by_digest: dict[str, list[str]] = {}
        for cp in ids:
            tax = digest_of[cp]
            if tax is not None:
                by_digest.setdefault(tax, []).append(cp)
        tax_links = [
            (1000, members[0], other)
            for _, members in sorted(by_digest.items())
            for other in members[1:]
        ]
        stats["tax_id_links"] = len(tax_links)

        uf = _UnionFind(ids, digest_of)
        # Tax-id links first (certain), then name links strongest first, ties by ids.
        for _, a, b in tax_links:
            uf.union(a, b)
        for _, a, b in sorted(links, key=lambda link: (-link[0], link[1], link[2])):
            uf.union(a, b)
        stats["unions"] = uf.unions
        stats["cannot_link_refusals"] = uf.refusals
        return {cp: uf.find(cp) for cp in ids}

    # -- payer matching ----------------------------------------------------------------------

    def _match_payer(
        self, payer: str, index: _MatchIndex, stats: Counter[str]
    ) -> tuple[EntityMatch, ...]:
        best: dict[str, _Candidate] = {}

        def offer(candidate: _Candidate) -> None:
            current = best.get(candidate.cluster_id)
            if current is None or candidate.key < current.key:
                best[candidate.cluster_id] = candidate

        for cluster_id, source in index.entries.get(payer, ()):
            offer(
                _Candidate(cluster_id, "alias_exact", 1000, MatchMethod.ALIAS_EXACT, payer, source)
            )

        if len(payer) >= self._rules.truncation_min_chars:
            for name in self._truncation_targets(payer, index, stats):
                level: Level = "strong" if len(payer) >= ACH_COMPANY_NAME_CHARS else "good"
                similarity = (
                    self._rules.strong_permille if level == "strong" else self._rules.good_permille
                )
                for cluster_id, source in index.entries[name]:
                    offer(
                        _Candidate(
                            cluster_id,
                            level,
                            similarity,
                            MatchMethod.TRUNCATED_PREFIX,
                            name,
                            source,
                        )
                    )

        for name in self._fuzzy_candidates(payer, index):
            stats["txn_comparisons"] += 1
            similarity, method = payer_similarity_permille(
                payer,
                name,
                contained_cap=self._rules.good_permille,
                fragment_cap=self._rules.weak_permille,
            )
            fuzzy_level = self._level(similarity)
            if fuzzy_level is None:
                continue
            for cluster_id, source in index.entries[name]:
                offer(_Candidate(cluster_id, fuzzy_level, similarity, method, name, source))

        ranked = sorted(
            best.values(), key=lambda c: (_LEVEL_RANK[c.level], -c.similarity, c.cluster_id)
        )
        return tuple(c.to_match() for c in ranked[: self._rules.txn_top_k])

    def _truncation_targets(self, payer: str, index: _MatchIndex, stats: Counter[str]) -> list[str]:
        targets: set[str] = set()
        variants = index.variants
        # Index arithmetic rather than slicing: a slice would copy the tail of the sorted name
        # list for every payer, making the prefix scan linear in the number of names.
        position = bisect.bisect_left(variants, (payer, ""))
        scanned = 0
        while position < len(variants) and scanned < MAX_TXN_CANDIDATE_NAMES:
            form, name = variants[position]
            if not form.startswith(payer):
                break
            position += 1
            scanned += 1
            if payer not in (form, name):
                targets.add(name)
        stats["truncation_scans"] += scanned
        head, _, last = payer.rpartition(" ")
        if head and self._normalizer.is_stop_prefix(last) and head in index.entries:
            targets.add(head)
        return sorted(targets)

    def _fuzzy_candidates(self, payer: str, index: _MatchIndex) -> list[str]:
        keys = sorted(
            (len(index.postings[k]), k) for k in _index_keys(payer) if k in index.postings
        )
        chosen: set[str] = set()
        for size, key in keys:
            if len(chosen) + size > MAX_TXN_CANDIDATE_NAMES:
                continue  # an over-common key: skip it, rarer keys already contributed
            chosen.update(index.postings[key])
        chosen.discard(payer)  # equality is handled as alias_exact
        return sorted(chosen)

    # -- entry point -------------------------------------------------------------------------

    def resolve(
        self,
        txns: Sequence[NormalizedTxn],
        items: Sequence[NormalizedItem],
        counterparties: Sequence[Counterparty],
        aliases: Sequence[Alias],
    ) -> EntityResolution:
        stats: Counter[str] = Counter({key: 0 for key in STAT_KEYS})
        cps = sorted(counterparties, key=lambda c: c.counterparty_id)
        known = {c.counterparty_id for c in cps}

        names: dict[str, dict[str, AliasSource]] = {c.counterparty_id: {} for c in cps}
        unstripped: dict[str, set[str]] = {}
        master_name: dict[str, str] = {}

        def register(cp: str, text: str, source: AliasSource) -> str:
            name = self._normalizer.normalize_name(text)
            _add_name(names[cp], name, source)
            if name:
                unstripped.setdefault(name, set()).add(self._normalizer.unstripped_name(text))
            return name

        for c in cps:
            master_name[c.counterparty_id] = register(
                c.counterparty_id, c.display_name, AliasSource.MASTER
            )
        for a in sorted(aliases, key=lambda a: (a.counterparty_id, a.text, a.source)):
            if a.counterparty_id not in known:
                raise EngineInputError(f"alias {a.text!r} references unknown counterparty")
            register(a.counterparty_id, a.text, a.source)
        stats["counterparties"] = len(cps)
        stats["names"] = sum(len(v) for v in names.values())

        root_of = self._cluster(cps, names, stats)

        # Names from validated documents widen payer matching but never link clusters: linking
        # rests on master data and curated aliases only.
        doc_names: dict[str, dict[str, AliasSource]] = {}
        for n in sorted(items, key=lambda n: n.item_id):
            cp = n.item.counterparty_id
            if cp not in known:
                raise EngineInputError(f"item {n.item_id} references unknown counterparty")
            for extra in n.extra_names:
                _add_name(doc_names.setdefault(cp, {}), extra, AliasSource.DOCUMENT)

        members: dict[str, list[str]] = {}
        for cp in sorted(root_of):
            members.setdefault(root_of[cp], []).append(cp)
        clusters: dict[str, EntityCluster] = {}
        cluster_of: dict[str, str] = {}
        cluster_names: dict[str, dict[str, AliasSource]] = {}
        for group in members.values():
            cluster_id = content_id("cl", group)
            merged: dict[str, AliasSource] = {}
            for cp in group:
                for name, source in (*names[cp].items(), *doc_names.get(cp, {}).items()):
                    _add_name(merged, name, source)
                cluster_of[cp] = cluster_id
            cluster_names[cluster_id] = merged
            clusters[cluster_id] = EntityCluster(
                cluster_id=cluster_id,
                counterparty_ids=tuple(group),
                canonical_name=master_name[group[0]],
                names=tuple(sorted(merged)),
            )
        stats["clusters"] = len(clusters)
        stats["multi_member_clusters"] = sum(1 for g in members.values() if len(g) > 1)

        index = _MatchIndex(cluster_names, unstripped)
        cache: dict[str, tuple[EntityMatch, ...]] = {}
        txn_matches: dict[str, tuple[EntityMatch, ...]] = {}
        for t in sorted(txns, key=lambda n: n.txn_id):
            payer = t.payer_name
            if not payer or not t.payer_tokens:
                txn_matches[t.txn_id] = ()
                continue
            stats["txns_with_payer"] += 1
            if payer not in cache:
                cache[payer] = self._match_payer(payer, index, stats)
            txn_matches[t.txn_id] = cache[payer]
            if cache[payer]:
                stats["txns_matched"] += 1
        stats["txns"] = len(txn_matches)
        stats["distinct_payers"] = len(cache)

        return EntityResolution(
            clusters=dict(sorted(clusters.items())),
            cluster_of=dict(sorted(cluster_of.items())),
            txn_matches=txn_matches,
            stats=dict(sorted(stats.items())),
        )


def build_entity_resolver(ruleset: Ruleset, options: PipelineOptions) -> EntityResolver:
    """Registry factory (``ledger.engine.registry``). Options do not affect resolution."""
    return ClusteringEntityResolver(ruleset.entities, RuleNormalizer(ruleset.normalization))
