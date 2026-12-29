"""The query and hit selection of the passive-retrieval v3 measurements (ADR-216 §5).

The product no longer searches passively; these pure helpers stay so the registered v3
reports reproduce, and because the S0 tool-path baseline that gates
ASSISTANT_RAG_TOOL_GUARD (ADR-221 D3) repeats the same searches.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from src.application.services.arithmetic_intent import arithmetic_expression
from src.application.services.courtesy import GREETING_WORDS
from src.application.services.creation_intent import LETTER, REPLY_WORDS
from src.application.services.tool_retrieval_guard import candidates

TOP_K = 4
MAX_QUERY_BYTES = 4096
MAX_HITS = 4
# The default far floor τ (S1); a report's own registered τ is passed explicitly.
PASSIVE_MIN_SCORE = 0.5
# S2: a hit is kept only within this distance of the best hit (ADR-216 §5.2).
RELATIVE_WIDTH = 0.08
# Slack of every S1/S2 comparison. 0.9 - 0.08 is 0.8200000000000001 in binary floating
# point, so a hit of exactly 0.82 would be dropped by a plain >=. Scores are float32
# cosines (about 6e-8 apart near 0.5), so 1e-9 only absorbs double rounding error and
# never admits a distinct float32 score; the benchmark's τ grid is 0.01 apart.
SCORE_SLACK = 1e-9
MIN_WORDS = 3
_WORD = re.compile(rf"{LETTER}+(?:'{LETTER}+)?")


def worth_retrieving(text) -> bool:
    """Whether the latest user text is a question worth a passive search."""
    if not isinstance(text, str):
        return False
    line = unicodedata.normalize("NFC", text).strip()
    if not line:
        return False
    words = _WORD.findall(line.lower())
    if not words:
        return False
    if len(words) < MIN_WORDS and not line.endswith("?"):
        return False
    if all(word in REPLY_WORDS or word in GREETING_WORDS for word in words):
        return False
    return arithmetic_expression(line) is None


def query_text(text) -> str:
    """Cut the latest user text to MAX_QUERY_BYTES on a character boundary."""
    data = text.strip().encode("utf-8")[:MAX_QUERY_BYTES]
    return data.decode("utf-8", "ignore")


def at_least(score, bound) -> bool:
    """``score >= bound`` up to SCORE_SLACK (see its comment)."""
    return score >= bound - SCORE_SLACK


def select_hits(hits, min_score=PASSIVE_MIN_SCORE):
    """ADR-209 absolute selection: at most MAX_HITS hits at or above ``min_score``, best first.

    The v1 and plateau-median-v2 benchmark rules keep it so their reports reproduce exactly.
    """
    kept = []
    for hit in hits or ():
        score = hit.get("score") if isinstance(hit, dict) else None
        if (
            isinstance(score, (int, float))
            and not isinstance(score, bool)
            and score >= min_score
            and isinstance(hit.get("text"), str)
            and hit["text"].strip()
        ):
            kept.append(hit)
    kept.sort(key=lambda hit: hit["score"], reverse=True)
    return kept[:MAX_HITS]


@dataclass(frozen=True)
class Selection:
    """The outcome of S1 and S2 over one search: counts only, for the audit line."""

    hits: tuple
    # Valid hits considered (``candidates``).
    total: int
    # Candidates dropped by the S2 cut (0 when S1 already failed); hits cut only by
    # MAX_HITS are neither kept nor pruned.
    pruned: int
    # Best valid score, or None without a candidate.
    top1: float | None

    @property
    def floor(self) -> bool:
        """Whether S1 left no block (no candidate, or the best is below τ)."""
        return not self.hits


def floor_hits(hits, tau=PASSIVE_MIN_SCORE, width=RELATIVE_WIDTH) -> Selection:
    """S1 far floor and S2 relative cut (ADR-216 §5.1-5.2), best first, at most MAX_HITS.

    No block unless the best valid score s1 reaches ``tau``; then a hit is kept when its
    score reaches max(tau, s1 - width). Both comparisons use ``at_least``.
    """
    ranked = candidates(hits)
    if not ranked:
        return Selection((), 0, 0, None)
    top1 = float(ranked[0]["score"])
    if not at_least(top1, tau):
        return Selection((), len(ranked), 0, top1)
    bound = max(tau, top1 - width)
    kept = [hit for hit in ranked if at_least(hit["score"], bound)]
    return Selection(tuple(kept[:MAX_HITS]), len(ranked), len(ranked) - len(kept), top1)
