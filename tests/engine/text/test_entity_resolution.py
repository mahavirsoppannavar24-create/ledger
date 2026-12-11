"""Entity resolution: clusters, cannot-link, payer matching, ranking, blocking bounds."""

from __future__ import annotations

import random
import time
from math import comb

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from engine.text.text_kit import StageRun, normalizer, resolver, run_stages
from ledger.canonical import digest
from ledger.config.ruleset import Ruleset
from ledger.contracts.engine import EntityMatch, MatchMethod
from ledger.domain import AliasSource, BankTransaction, CounterpartyRole
from ledger.engine.entities import (
    MAX_BLOCK_POSTING,
    MAX_TXN_CANDIDATE_NAMES,
    STAT_KEYS,
    cluster_similarity_permille,
    payer_similarity_permille,
)
from ledger.errors import EngineInputError
from testkit.builders import alias, counterparty, example_ruleset, item, txn


def _cluster_members(run: StageRun) -> set[tuple[str, ...]]:
    return {c.counterparty_ids for c in run.resolution.clusters.values()}


def _matches(run: StageRun, t: BankTransaction) -> tuple[EntityMatch, ...]:
    return run.resolution.txn_matches[t.txn_id]


# -- clusters ----------------------------------------------------------------------------------


def test_name_variants_form_one_cluster(ruleset: Ruleset) -> None:
    a = counterparty("The Home Depot")
    b = counterparty("HOME DEPOT INC")
    c = counterparty("Lowe's Companies")
    run = run_stages(ruleset, counterparties=[a, b, c])
    pair = tuple(sorted([a.counterparty_id, b.counterparty_id]))
    assert _cluster_members(run) == {pair, (c.counterparty_id,)}
    cluster = run.resolution.clusters[run.resolution.cluster_of[a.counterparty_id]]
    assert cluster.canonical_name == "HOME DEPOT"
    assert run.resolution.cluster_of[b.counterparty_id] == cluster.cluster_id


def test_cluster_ignores_role(ruleset: Ruleset) -> None:
    as_customer = counterparty("Riverside Builders", role=CounterpartyRole.CUSTOMER)
    as_vendor = counterparty("Riverside Builders LLC", role=CounterpartyRole.VENDOR)
    run = run_stages(ruleset, counterparties=[as_customer, as_vendor])
    assert len(run.resolution.clusters) == 1


def test_same_name_different_tax_ids_never_merge(ruleset: Ruleset) -> None:
    a = counterparty("Summit Roofing", counterparty_id="cp_a", tax_id_digest="tax-1")
    b = counterparty("Summit Roofing", counterparty_id="cp_b", tax_id_digest="tax-2")
    t = txn("120.00", "ACH CREDIT SUMMIT ROOFING")
    run = run_stages(ruleset, txns=[t], counterparties=[a, b])
    assert _cluster_members(run) == {("cp_a",), ("cp_b",)}
    assert run.resolution.stats["cannot_link_refusals"] == 1
    # The payer matches both, as alias_exact, ranked by cluster id.
    matches = _matches(run, t)
    assert [m.level for m in matches] == ["alias_exact", "alias_exact"]
    assert [m.cluster_id for m in matches] == sorted(m.cluster_id for m in matches)
    assert {m.alias_source for m in matches} == {AliasSource.MASTER}


def test_same_tax_id_links_different_names(ruleset: Ruleset) -> None:
    a = counterparty("Blue Harbor Holdings", tax_id_digest="tax-9")
    b = counterparty("BH Marina Services", tax_id_digest="tax-9")
    run = run_stages(ruleset, counterparties=[a, b])
    assert len(run.resolution.clusters) == 1
    assert run.resolution.stats["tax_id_links"] == 1


def test_cannot_link_keeps_the_strongest_link(ruleset: Ruleset) -> None:
    # B is similar to both A and C; A and C have different tax ids. B joins the more similar.
    a = counterparty("Granite Peak Excavation", counterparty_id="cp_a", tax_id_digest="t1")
    b = counterparty("Granite Peak Excavating", counterparty_id="cp_b")
    c = counterparty("Granite Peak Excavatin", counterparty_id="cp_c", tax_id_digest="t2")
    sim_ab = cluster_similarity_permille("GRANITE PEAK EXCAVATION", "GRANITE PEAK EXCAVATING")
    sim_bc = cluster_similarity_permille("GRANITE PEAK EXCAVATING", "GRANITE PEAK EXCAVATIN")
    assert sim_bc > sim_ab >= ruleset.entities.cluster_link_min_permille
    for order in ([a, b, c], [c, b, a], [b, c, a]):
        run = run_stages(ruleset, counterparties=order)
        assert _cluster_members(run) == {("cp_a",), ("cp_b", "cp_c")}
        # A-C is refused directly, A-B once B has joined C.
        assert run.resolution.stats["cannot_link_refusals"] == 2


def test_one_shared_word_is_not_identity(ruleset: Ruleset) -> None:
    acme = counterparty("Acme")
    plumbing = counterparty("Acme Plumbing")
    hvac = counterparty("Acme HVAC Supply")
    run = run_stages(ruleset, counterparties=[acme, plumbing, hvac])
    assert len(run.resolution.clusters) == 3
    assert cluster_similarity_permille("ACME", "ACME PLUMBING") < 920


def test_identical_names_are_compared_even_when_their_tokens_are_common(
    ruleset: Ruleset,
) -> None:
    # "PROPERTIES" and "GROUP" are in every name, so no token is rare at 50 permille; the
    # whole-name key still brings the two identical names together.
    parties = [counterparty(f"Group Properties {w}") for w in ("North", "South", "East")]
    twin = counterparty("Group Properties North", counterparty_id="cp_twin")
    run = run_stages(ruleset, counterparties=[*parties, twin])
    assert len(run.resolution.clusters) == 3
    assert (
        run.resolution.cluster_of["cp_twin"]
        == run.resolution.cluster_of[parties[0].counterparty_id]
    )


def test_aliases_extend_cluster_names_and_unknown_alias_owner_is_rejected(
    ruleset: Ruleset,
) -> None:
    a = counterparty("Fairview Dental Group")
    learned = alias(a, "FVDG CLAIMS", AliasSource.LEARNED)
    t = txn("80.00", "ACH CREDIT FVDG CLAIMS")
    run = run_stages(ruleset, txns=[t], counterparties=[a], aliases=[learned])
    (match,) = _matches(run, t)
    assert (match.level, match.method, match.alias_source) == (
        "alias_exact",
        MatchMethod.ALIAS_EXACT,
        AliasSource.LEARNED,
    )
    stranger = alias(counterparty("Someone Else"), "OTHER")
    with pytest.raises(EngineInputError):
        run_stages(ruleset, counterparties=[a], aliases=[stranger])


def test_identical_alias_on_two_counterparties_matches_both(ruleset: Ruleset) -> None:
    a = counterparty("Oak Street Medical", counterparty_id="cp_1", tax_id_digest="x")
    b = counterparty("Oak Street Pharmacy", counterparty_id="cp_2", tax_id_digest="y")
    aliases = [alias(a, "OAK ST HEALTH"), alias(b, "OAK ST HEALTH")]
    t = txn("40.00", "DEPOSIT OAK ST HEALTH")
    run = run_stages(ruleset, txns=[t], counterparties=[a, b], aliases=aliases)
    matches = _matches(run, t)
    assert [m.level for m in matches] == ["alias_exact", "alias_exact"]
    ids = [m.cluster_id for m in matches]
    assert ids == sorted(ids)


# -- payer matching ----------------------------------------------------------------------------


def test_truncated_ach_names(ruleset: Ruleset) -> None:
    long_name = counterparty("Acme Plumbing Services")
    other = counterparty("Bayside Electrical Contractors Inc")
    cut16 = txn("1", "ORIG CO NAME:ACME PLUMBING SE")  # 16 characters
    cut12 = txn("2", "ACH CREDIT BAYSIDE ELEC")  # 13 characters
    cut_in_suffix = txn("3", "ACH CREDIT BAYSIDE ELECTRICAL CONTRACTORS IN")
    run = run_stages(ruleset, txns=[cut16, cut12, cut_in_suffix], counterparties=[long_name, other])
    best16 = _matches(run, cut16)[0]
    assert (best16.level, best16.method, best16.similarity_permille) == (
        "strong",
        MatchMethod.TRUNCATED_PREFIX,
        ruleset.entities.strong_permille,
    )
    assert best16.matched_name == "ACME PLUMBING SERVICES"
    best12 = _matches(run, cut12)[0]
    assert (best12.level, best12.method) == ("good", MatchMethod.TRUNCATED_PREFIX)
    best_suffix = _matches(run, cut_in_suffix)[0]
    assert best_suffix.cluster_id == run.resolution.cluster_of[other.counterparty_id]
    assert best_suffix.level == "strong"


def test_specific_name_outranks_a_one_word_name(ruleset: Ruleset) -> None:
    generic = counterparty("Acme")
    specific = counterparty("Acme Plumbing Services")
    t = txn("1", "ORIG CO NAME:ACME PLUMBING SE")
    rent = txn("2", "ACME RENT MARCH")
    run = run_stages(ruleset, txns=[t, rent], counterparties=[generic, specific])
    ranked = _matches(run, t)
    assert ranked[0].cluster_id == run.resolution.cluster_of[specific.counterparty_id]
    generic_match = next(
        m for m in ranked if m.cluster_id == run.resolution.cluster_of[generic.counterparty_id]
    )
    assert generic_match.level == "good"  # one shared word: capped, never strong
    (rent_match,) = _matches(run, rent)
    assert rent_match.level == "good"
    assert rent_match.cluster_id == run.resolution.cluster_of[generic.counterparty_id]


def test_payer_similarity_caps() -> None:
    sim, method = payer_similarity_permille(
        "ACME RENT", "ACME", contained_cap=800, fragment_cap=650
    )
    assert (sim, method) == (800, MatchMethod.TOKEN_SET)
    sim, _ = payer_similarity_permille("ACME", "ACME PLUMBING", contained_cap=800, fragment_cap=650)
    assert sim == 650
    sim, _ = payer_similarity_permille(
        "ACME PLUMBING RENT", "ACME PLUMBING", contained_cap=800, fragment_cap=650
    )
    assert sim == 1000


def test_character_similarity_catches_typos(ruleset: Ruleset) -> None:
    cp = counterparty("Greenfield Landscaping")
    t = txn("1", "ZELLE FROM GREENFEILD LANDSCAPNG")
    run = run_stages(ruleset, txns=[t], counterparties=[cp])
    (match,) = _matches(run, t)
    assert match.level in {"strong", "good"}
    assert 0 < match.similarity_permille < 1000


def test_levels_unknown_and_mismatch(ruleset: Ruleset) -> None:
    cp = counterparty("Harbor Freight")
    other = counterparty("Zephyr Analytics")
    nameless = txn("1", "DEPOSIT 12/01")
    named = txn("2", "ACH CREDIT HARBOR FREIGHT")
    run = run_stages(ruleset, txns=[nameless, named], counterparties=[cp, other])
    other_cluster = run.resolution.cluster_of[other.counterparty_id]
    assert run.resolution.level_for(run.txn(nameless.txn_id), other_cluster) == ("unknown", None)
    assert run.resolution.level_for(run.txn(named.txn_id), other_cluster)[0] == "mismatch"
    assert run.resolution.txn_matches[nameless.txn_id] == ()


def test_top_k_and_ranking_order(ruleset: Ruleset) -> None:
    parties = [
        counterparty(f"Pinecrest Realty {suffix}", tax_id_digest=f"t{i}")
        for i, suffix in enumerate(["North", "South", "East", "West", "Central", "Annex", "Group"])
    ]
    t = txn("1", "ACH CREDIT PINECREST REALTY")
    run = run_stages(ruleset, txns=[t], counterparties=parties)
    matches = _matches(run, t)
    assert len(matches) == ruleset.entities.txn_top_k
    keys = [
        (
            {"alias_exact": 0, "strong": 1, "good": 2, "weak": 3}[m.level],
            -m.similarity_permille,
            m.cluster_id,
        )
        for m in matches
    ]
    assert keys == sorted(keys)


def test_document_names_widen_matching_but_never_link(ruleset: Ruleset) -> None:
    from engine.text.text_kit import document

    vendor = counterparty("Northwind Traders", role=CounterpartyRole.VENDOR)
    lookalike = counterparty("NW Trading Partners", role=CounterpartyRole.VENDOR)
    bill = item(vendor, "10.00", doc_number="B1")
    doc = document(bill, VendorName="NW Trading Partners")
    t = txn("-10.00", "BILL PAY NW TRADING PARTNERS")
    run = run_stages(
        ruleset, txns=[t], items=[bill], counterparties=[vendor, lookalike], documents=[doc]
    )
    assert len(run.resolution.clusters) == 2
    matched = {m.cluster_id: m for m in _matches(run, t)}
    vendor_cluster = run.resolution.cluster_of[vendor.counterparty_id]
    assert matched[vendor_cluster].alias_source is AliasSource.DOCUMENT


# -- determinism -------------------------------------------------------------------------------

_WORDS = ["ACME", "ACMEE", "SUMMIT", "ROOFING", "ROOFNG", "DENTAL", "GROUP", "NORTH", "SUPPLY"]
_RS = example_ruleset()


@st.composite
def _scenario(draw: st.DrawFn):  # type: ignore[no-untyped-def]
    n = draw(st.integers(min_value=1, max_value=9))
    cps = []
    for i in range(n):
        words = draw(st.lists(st.sampled_from(_WORDS), min_size=1, max_size=3))
        tax = draw(st.sampled_from([None, None, "t1", "t2"]))
        cps.append(counterparty(" ".join(words), counterparty_id=f"cp_{i}", tax_id_digest=tax))
    aliases = [
        alias(
            cps[draw(st.integers(0, n - 1))],
            " ".join(draw(st.lists(st.sampled_from(_WORDS), min_size=1, max_size=2))),
        )
        for _ in range(draw(st.integers(0, 3)))
    ]
    txns = [
        txn(
            str(i + 1),
            "ACH CREDIT " + " ".join(draw(st.lists(st.sampled_from(_WORDS), max_size=3))),
        )
        for i in range(draw(st.integers(0, 5)))
    ]
    return cps, aliases, txns


@settings(max_examples=60)
@given(_scenario(), st.randoms(use_true_random=False))
def test_resolution_is_invariant_to_input_order(scenario, rnd: random.Random) -> None:  # type: ignore[no-untyped-def]
    cps, aliases, txns = scenario
    norm = normalizer(_RS)
    res = resolver(_RS)
    n_txns = norm.normalize_transactions(txns, [])
    base = res.resolve(n_txns, (), cps, aliases)
    shuffled = [list(x) for x in (cps, aliases, n_txns)]
    for seq in shuffled:
        rnd.shuffle(seq)
    again = res.resolve(shuffled[2], (), shuffled[0], shuffled[1])
    assert digest(again) == digest(base)
    assert set(base.cluster_of) == {c.counterparty_id for c in cps}
    # Cannot-link holds in every cluster.
    tax = {c.counterparty_id: c.tax_id_digest for c in cps}
    for cluster in base.clusters.values():
        digests = {tax[m] for m in cluster.counterparty_ids} - {None}
        assert len(digests) <= 1


# -- blocking bounds ---------------------------------------------------------------------------

_SYLLABLES = ["KA", "LO", "MI", "RE", "TA", "NU", "SO", "VE", "DI", "PA", "GRO", "BEL", "COR"]
_COMMON = ["PROPERTIES", "SERVICES", "GROUP", "HOLDINGS", "SUPPLY", "DENTAL", "MEDICAL"]


def _random_name(rng: random.Random) -> str:
    distinct = "".join(rng.choice(_SYLLABLES) for _ in range(rng.randint(2, 4)))
    second = "".join(rng.choice(_SYLLABLES) for _ in range(rng.randint(2, 3)))
    words = [distinct, second] if rng.random() < 0.5 else [distinct]
    words.append(rng.choice(_COMMON))
    return " ".join(words)


def test_blocking_bounds_comparisons_on_5000_counterparties() -> None:
    """Comparisons stay near-linear: documented bound <= 50 candidate pairs per counterparty.

    5,000 seeded random names (syllable words plus one of seven very common business words);
    an all-pairs comparison would be 12.5 million pairs. Runs in about a second, so it is not
    marked slow.
    """
    rng = random.Random(20261210)
    n = 5000
    parties = [counterparty(_random_name(rng), counterparty_id=f"cp_{i:05d}") for i in range(n)]
    txns = [txn(str(i + 1), "ACH CREDIT " + _random_name(rng)) for i in range(2000)]
    norm = normalizer(_RS)
    n_txns = norm.normalize_transactions(txns, [])
    started = time.perf_counter()
    result = resolver(_RS).resolve(n_txns, (), parties, ())
    elapsed = time.perf_counter() - started
    stats = result.stats
    assert set(STAT_KEYS) <= set(stats)
    assert stats["counterparties"] == n
    assert stats["cluster_candidate_pairs"] <= 50 * n
    assert stats["cluster_candidate_pairs"] < comb(n, 2) // 100
    # Analytic bound: sum over blocking keys of C(min(df, cap), 2).
    assert stats["block_posting_limit"] <= MAX_BLOCK_POSTING
    assert stats["cluster_candidate_pairs"] <= stats["blocking_keys"] * comb(
        stats["block_posting_limit"], 2
    )
    assert stats["blocking_tokens_skipped"] >= len(_COMMON)  # the common words never block
    assert stats["txn_comparisons"] <= MAX_TXN_CANDIDATE_NAMES * stats["distinct_payers"]
    assert elapsed < 60


def test_ubiquitous_tokens_produce_no_comparisons(ruleset: Ruleset) -> None:
    parties = [counterparty(f"Properties {i}") for i in range(300)]
    run = run_stages(ruleset, counterparties=parties)
    assert run.resolution.stats["cluster_candidate_pairs"] == 0
    assert len(run.resolution.clusters) == 300
