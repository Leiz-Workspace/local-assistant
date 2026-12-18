"""App-side BM25 sparse vectors for the hybrid `_v2` collection (ADR-221 D6, D6b).

Chunk text never leaves the host: Qdrant receives only hashed term indices with BM25
term-frequency weights, plus the same hashed indices as an integer payload list so the
query side can count document frequencies per owner. IDF is computed at query time from
counts restricted by the tenant filter, so no statistic is shared across owners.

Terms are NFC-normalised, case-folded Unicode word runs (``\\w+``) and adjacent pairs of
them, so a Vietnamese compound such as "hợp đồng" also matches as one term. All numbers
here are pre-registered (ADR-221 §4.6) and pinned by configs/retrieval-hybrid-v2.json.
"""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata

SPARSE_NAME = "bm25"
SPARSE_VERSION = "la-bm25-hash-v1"
K1 = 1.2
B = 0.75
# Fixed average document length in unigram tokens: chunks are bounded (<= 2048 bytes), so a
# constant keeps stored weights independent of the rest of the library.
AVGDL = 256
MAX_TERM_CHARS = 64
MAX_QUERY_TERMS = 32
# Payload field holding the hashed term indices of a point (integer payload index).
TERMS_FIELD = "bm25_terms"
# A chunk without any word character (e.g. a rule of dashes) still needs a non-empty
# vector; this term cannot come from \w+ runs, so no query ever matches it.
EMPTY_TERM = "\x00empty"
WORD = re.compile(r"\w+")
SALT = SPARSE_VERSION.encode() + b"\x00"


def tokens(text: str) -> list[str]:
    """NFC, case-folded word runs; runs longer than MAX_TERM_CHARS are cut to that length."""
    folded = unicodedata.normalize("NFC", text).casefold()
    return [match.group()[:MAX_TERM_CHARS] for match in WORD.finditer(folded)]


def terms(text: str) -> list[str]:
    """Unigrams followed by adjacent bigrams ("a b"), in text order."""
    words = tokens(text)
    return words + [f"{first} {second}" for first, second in zip(words, words[1:])]


def term_index(term: str) -> int:
    """Stable 32-bit index of a term (salted SHA-256 prefix); collisions only merge weights."""
    return int.from_bytes(hashlib.sha256(SALT + term.encode()).digest()[:4], "big")


def document_vector(text: str) -> dict:
    """BM25 document-side weights tf*(k1+1)/(tf+k1*(1-b+b*dl/avgdl)), indices ascending."""
    found = terms(text) or [EMPTY_TERM]
    length = max(1, len(tokens(text)))
    counts: dict[int, int] = {}
    for term in found:
        index = term_index(term)
        counts[index] = counts.get(index, 0) + 1
    norm = K1 * (1 - B + B * length / AVGDL)
    indices = sorted(counts)
    return dict(
        indices=indices,
        values=[counts[index] * (K1 + 1) / (counts[index] + norm) for index in indices],
    )


def document_terms(vector: dict) -> list[int]:
    """The payload list of hashed term indices of a document vector."""
    return list(vector["indices"])


def query_indices(text: str) -> list[int]:
    """Distinct term indices of a query in first-seen order, at most MAX_QUERY_TERMS.

    Unigrams come first, so a long query keeps its words before its pairs.
    """
    seen: dict[int, None] = {}
    for term in terms(text):
        seen.setdefault(term_index(term), None)
        if len(seen) == MAX_QUERY_TERMS:
            break
    return list(seen)


def idf(total: int, frequency: int) -> float:
    """BM25 IDF ln(1 + (N - df + 0.5) / (df + 0.5)), always positive for 0 < df <= N."""
    return math.log(1 + (total - frequency + 0.5) / (frequency + 0.5))
