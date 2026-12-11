"""Text primitives shared by normalisation, entity resolution and duplicate detection.

Every function here is pure and total (any ``str`` in, no exceptions), and every similarity is
an integer in permille computed from integer edit distances. No floating-point value is
produced or consumed: rapidfuzz is used only through ``Levenshtein.distance`` and
``Indel.distance``, which return ``int``; its ratio/score APIs (which return floats) are not
used anywhere in the engine.

Text forms
----------
``prepare_text``
    Unicode-folded, upper-case text with punctuation intact. Rule-set regular expressions
    (processor prefixes, noise patterns, reference patterns) run on this form, because they
    legitimately use punctuation (``P.O.``, ``INV#``, ``12/31``, ``****1234``).
``normalize_text``
    ``prepare_text`` plus punctuation folding: every punctuation or symbol character becomes a
    space, except a single connector (``- / . _``) between two alphanumerics inside a token that
    contains a digit. Such tokens are reference-like (``INV-1001``, ``2024/77``) and their
    internal punctuation is kept so a reference reads the same in cleaned text as in the source.
    Whitespace is collapsed. Idempotent.

Unicode folding (``prepare_text``): NFKC (full-width forms, ligatures, superscripts), upper
case, removal of combining marks (``CAFÉ`` -> ``CAFE``; bank feeds routinely strip accents, so
master data must be folded the same way to compare), every Unicode decimal digit mapped to its
ASCII digit, apostrophes deleted (``O'NEIL`` -> ``ONEIL``, ``MACY'S`` -> ``MACYS``: a space
would split one word into two tokens) and ``&`` spelled ``AND``.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Final

from rapidfuzz.distance import Indel, Levenshtein

__all__ = [
    "canonical_reference",
    "char_similarity_permille",
    "edit_distance",
    "indel_permille",
    "normalize_text",
    "prepare_text",
    "similarity_permille",
    "token_set_permille",
    "token_sort",
    "tokens",
]

_APOSTROPHES: Final = frozenset("'\u2018\u2019\u02bc`\u00b4")
# A run of alphanumerics optionally joined by single connector characters. ``[^\W_]`` is a
# Unicode alphanumeric (``\w`` minus underscore).
_TOKEN_RE: Final = re.compile(r"[^\W_]+(?:[-/._][^\W_]+)*")
_CONNECTOR_RE: Final = re.compile(r"[-/._]")
_WS_RE: Final = re.compile(r"\s+")


def _fold_char(ch: str) -> str:
    if ch in _APOSTROPHES:
        return ""
    if ch == "&":
        return " AND "
    if ch.isdecimal() and not ch.isascii():
        return str(unicodedata.decimal(ch))
    return ch


def prepare_text(text: str) -> str:
    """Unicode-folded upper-case text, punctuation kept, whitespace collapsed."""
    upper = unicodedata.normalize("NFKC", text).upper()
    # NFKD after upper-casing: upper() can itself produce decomposable characters
    # (e.g. U+01F0 -> 'J' + COMBINING CARON), which must lose their marks too.
    decomposed = unicodedata.normalize("NFKD", upper)
    stripped = "".join(_fold_char(ch) for ch in decomposed if unicodedata.category(ch) != "Mn")
    recomposed = unicodedata.normalize("NFKC", stripped)
    return _WS_RE.sub(" ", recomposed).strip()


def _fold_token(token: str) -> str:
    """Keep connectors only inside digit-bearing tokens (reference-like); else split."""
    if any(ch.isdigit() for ch in token):
        return token
    return _CONNECTOR_RE.sub(" ", token)


def normalize_text(text: str) -> str:
    """Comparison form of free text; see the module docstring. Idempotent."""
    prepared = prepare_text(text)
    return " ".join(_fold_token(tok) for tok in _TOKEN_RE.findall(prepared)).strip()


def tokens(text: str) -> tuple[str, ...]:
    """Whitespace tokens of ``normalize_text(text)``, in text order (duplicates kept)."""
    return tuple(normalize_text(text).split())


def token_sort(text: str) -> str:
    """Tokens of already-normalised ``text`` sorted and re-joined (word-order-free form)."""
    return " ".join(sorted(text.split()))


# --------------------------------------------------------------------------------------------
# Integer similarities
# --------------------------------------------------------------------------------------------


def edit_distance(a: str, b: str) -> int:
    """Levenshtein distance (unit insert/delete/substitute costs) as an ``int``."""
    return int(Levenshtein.distance(a, b))


def _ceil_div(numerator: int, denominator: int) -> int:
    return -(-numerator // denominator)


def similarity_permille(a: str, b: str) -> int:
    """``1000 - ceil(1000 * levenshtein(a, b) / max(len(a), len(b)))``; 0 if either is empty.

    Rounding is towards *lower* similarity (ceiling of the distance share). Flooring, as a
    naive integer port of a ratio would, maps any single edit in strings longer than 1000
    characters to a perfect 1000; rounding down keeps the invariant "1000 if and only if the
    strings are equal" for every length, and never overstates evidence.
    """
    if not a or not b:
        return 0
    return 1000 - _ceil_div(1000 * edit_distance(a, b), max(len(a), len(b)))


def indel_permille(a: str, b: str) -> int:
    """Normalised Indel similarity ``1000 - ceil(1000 * indel(a, b) / (len(a) + len(b)))``.

    Indel distance (insertions and deletions only) is the distance behind rapidfuzz's
    ``ratio``; this is its exact integer counterpart, rounded towards lower similarity.
    Two empty strings compare as 0 (no evidence), not as identical.
    """
    total = len(a) + len(b)
    if total == 0:
        return 0
    return 1000 - _ceil_div(1000 * int(Indel.distance(a, b)), total)


def char_similarity_permille(a: str, b: str) -> int:
    """Character similarity of two normalised names, independent of word order."""
    return similarity_permille(token_sort(a), token_sort(b))


def token_set_permille(a: str, b: str) -> int:
    """Integer token-set ratio of two normalised strings (rapidfuzz ``token_set_ratio`` form).

    With ``I`` the sorted intersection of the token sets and ``A``/``B`` the sorted leftovers,
    the result is the best Indel similarity among ``(I, I+A)``, ``(I, I+B)`` and
    ``(I+A, I+B)``. Consequently a string whose tokens are a subset of the other's scores
    1000; callers that must not treat "one shared word" as identity guard against that case
    (see ``ledger.engine.entities``). Empty token sets score 0.
    """
    set_a, set_b = set(a.split()), set(b.split())
    if not set_a or not set_b:
        return 0
    common = " ".join(sorted(set_a & set_b))
    only_a = " ".join(sorted(set_a - set_b))
    only_b = " ".join(sorted(set_b - set_a))
    with_a = f"{common} {only_a}".strip()
    with_b = f"{common} {only_b}".strip()
    best = indel_permille(with_a, with_b)
    if common:
        best = max(best, indel_permille(common, with_a), indel_permille(common, with_b))
    return best


# --------------------------------------------------------------------------------------------
# References
# --------------------------------------------------------------------------------------------

_DIGIT_RUN_RE: Final = re.compile(r"[0-9]+")


def _strip_zeros(match: re.Match[str]) -> str:
    return match.group(0).lstrip("0") or "0"


def canonical_reference(raw: str, strip_leading_zeros: bool) -> str:
    """Comparison key of a reference: upper-case alphanumerics, separators removed.

    With ``strip_leading_zeros`` every digit run of the *joined* string loses its leading
    zeros (an all-zero run keeps one ``0``). Joining first makes the key independent of
    separators: ``INV-000123``, ``INV 000123`` and ``INV000123`` all map to ``INV123``.
    Idempotent; empty when ``raw`` has no alphanumerics.
    """
    joined = "".join(ch for ch in prepare_text(raw) if ch.isalnum())
    if strip_leading_zeros:
        joined = _DIGIT_RUN_RE.sub(_strip_zeros, joined)
    return joined
