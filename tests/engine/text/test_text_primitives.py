"""Text primitives: folding, punctuation rules, integer similarities, canonical references."""

from __future__ import annotations

import ast
import inspect

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ledger.engine import duplicates, entities, normalize, text
from ledger.engine.text import (
    canonical_reference,
    char_similarity_permille,
    edit_distance,
    indel_permille,
    normalize_text,
    prepare_text,
    similarity_permille,
    token_set_permille,
    tokens,
)

# Unicode text including combining marks, full-width forms, ligatures and punctuation.
any_text = st.text(alphabet=st.characters(codec="utf-8"), max_size=40)
name_like = st.text(alphabet="ABCDE XYZ-&.'0123", max_size=24)


# -- folding and punctuation -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Café  Société", "CAFE SOCIETE"),
        # full-width letters and an ideographic space
        ("\uff21\uff23\uff2d\uff25\u3000\uff23\uff2f\uff32\uff30", "ACME CORP"),
        ("\uff2f\u2019Neil & Sons", "ONEIL AND SONS"),
        ("ﬁne ﬂowers", "FINE FLOWERS"),  # ligatures
        ("Straße", "STRASSE"),
        ("INV-000123, paid.", "INV-000123 PAID"),
        ("A.B.C. Corp.", "A B C CORP"),
        ("12/31/2026", "12/31/2026"),
        ("ACME--WEST // 7", "ACME WEST 7"),
        ("***", ""),
        ("", ""),
        ("٣٤٥ dollars", "345 DOLLARS"),  # Arabic-Indic digits
    ],
)
def test_normalize_text_examples(raw: str, expected: str) -> None:
    assert normalize_text(raw) == expected


def test_prepare_text_keeps_punctuation_for_rule_patterns() -> None:
    assert prepare_text("p.o. #55  card ****1234") == "P.O. #55 CARD ****1234"


def test_tokens_are_normalised_whitespace_tokens() -> None:
    assert tokens("the Home-Depot #4432") == ("THE", "HOME", "DEPOT", "4432")


@given(any_text)
def test_normalize_text_is_idempotent(s: str) -> None:
    once = normalize_text(s)
    assert normalize_text(once) == once


@given(any_text)
def test_prepare_text_is_idempotent(s: str) -> None:
    once = prepare_text(s)
    assert prepare_text(once) == once


@given(any_text)
def test_normalized_text_has_no_lowercase_or_double_spaces(s: str) -> None:
    out = normalize_text(s)
    assert out == out.strip()
    assert "  " not in out
    assert out == out.upper()


# -- similarities ------------------------------------------------------------------------------


def test_edit_distance_is_integer_levenshtein() -> None:
    assert edit_distance("KITTEN", "SITTING") == 3
    assert type(edit_distance("A", "B")) is int


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("ACME", "ACME", 1000),
        ("ACME", "ACNE", 750),  # 1 edit / 4
        ("KITTEN", "SITTING", 571),  # 1000 - ceil(3000 / 7) = 1000 - 429
        ("", "ACME", 0),
        ("", "", 0),
    ],
)
def test_similarity_permille_examples(a: str, b: str, expected: int) -> None:
    assert similarity_permille(a, b) == expected


def test_similarity_rounds_towards_lower_similarity_on_long_strings() -> None:
    a = "A" * 1500
    b = "A" * 1499 + "B"
    # A floor-division port would report 1000 here for two different strings.
    assert similarity_permille(a, b) == 999


@given(name_like, name_like)
def test_similarity_symmetric_bounded_and_exact_only_for_equal(a: str, b: str) -> None:
    for fn in (similarity_permille, token_set_permille, char_similarity_permille, indel_permille):
        value = fn(a, b)
        assert type(value) is int
        assert 0 <= value <= 1000
        assert value == fn(b, a)
    sim = similarity_permille(a, b)
    assert (sim == 1000) == (a == b and a != "")


@given(st.text(min_size=1, max_size=1200))
def test_similarity_is_1000_iff_equal_for_long_strings(a: str) -> None:
    assert similarity_permille(a, a) == 1000
    assert similarity_permille(a, a + "X") < 1000


def test_token_set_examples() -> None:
    assert token_set_permille("HOME DEPOT", "DEPOT HOME") == 1000
    assert token_set_permille("ACME", "ACME PLUMBING") == 1000  # subset shortcut, by design
    assert token_set_permille("ACME PLUMB", "ACME PLUMBING") == 869  # 1000 - ceil(3000 / 23)
    assert token_set_permille("", "ACME") == 0
    assert token_set_permille("ALPHA", "OMEGA") < 500


def test_char_similarity_ignores_word_order() -> None:
    assert char_similarity_permille("DEPOT HOME", "HOME DEPOT") == 1000


# -- references --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "strip", "expected"),
    [
        ("INV-000123", True, "INV123"),
        ("INV 000123", True, "INV123"),
        ("inv000123", True, "INV123"),
        ("INV-000123", False, "INV000123"),
        ("2024-0012", True, "20240012"),  # separators never change the key
        ("A-000", True, "A0"),  # an all-zero run keeps one digit
        ("--", True, ""),
        ("\uff29\uff2e\uff36\uff0d\uff10\uff11\uff12", True, "INV12"),
    ],
)
def test_canonical_reference_examples(raw: str, strip: bool, expected: str) -> None:
    assert canonical_reference(raw, strip) == expected


def test_canonical_references_agree_across_formats() -> None:
    assert canonical_reference("INV-000123", True) == canonical_reference("INV123", True)


@given(any_text, st.booleans())
def test_canonical_reference_is_idempotent(s: str, strip: bool) -> None:
    once = canonical_reference(s, strip)
    assert canonical_reference(once, strip) == once
    assert all(ch.isalnum() for ch in once)


# -- no floats in the decision path ------------------------------------------------------------


@pytest.mark.parametrize("module", [text, normalize, entities, duplicates])
def test_modules_use_no_float_apis(module: object) -> None:
    """No float literal, ``float(...)`` call, ``/`` division or rapidfuzz ratio API."""
    tree = ast.parse(inspect.getsource(module))  # type: ignore[arg-type]
    for node in ast.walk(tree):
        assert not (isinstance(node, ast.Constant) and isinstance(node.value, float)), node.lineno
        assert not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)), node.lineno
        if isinstance(node, ast.Name):
            assert node.id != "float", node.lineno
        if isinstance(node, ast.Attribute):
            assert node.attr not in {
                "ratio",
                "partial_ratio",
                "token_set_ratio",
                "token_sort_ratio",
                "WRatio",
                "QRatio",
                "normalized_distance",
                "normalized_similarity",
            }, node.lineno
