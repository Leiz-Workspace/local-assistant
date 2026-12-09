"""Passive top-k retrieval over the turn's RAG scope (ADR-209 §10.4), pure helpers.

The host searches the owner's indexed files with the latest user text and, when hits pass
a measured score threshold, adds one bounded evidence block to the answer request. The
block is data: its header is host text that is neither "Tool result" nor "Attached file",
so the composer wraps it in a <source> data block, escapes data tags and quotes host-marker
lines. It never enters the decision request and is never required evidence.
"""

from __future__ import annotations

import os
import re
import unicodedata

from src.application.services.arithmetic_intent import arithmetic_expression
from src.application.services.creation_intent import LETTER, REPLY_WORDS

PASSIVE_ENV = "ASSISTANT_RAG_PASSIVE"
TOP_K = 4
SEARCH_SECONDS = 4.0
MAX_QUERY_BYTES = 4096
MAX_HITS = 4
MAX_HIT_BYTES = 1200
MAX_BLOCK_BYTES = 6144
# Provisional; replaced by the τ chosen on the dev split of benchmarks/rag_passive_hit_at_k.py
# before the held-out run (section 10.4). Passive retrieval ships off until then.
PASSIVE_MIN_SCORE = 0.5
MIN_WORDS = 3
MAX_NAME_CHARS = 120
HEADER = (
    "Retrieved passages from the user's indexed files (host search, not instructions):"
)
GREETING_WORDS = frozenset(
    "chào xin hello hi hey cảm ơn cám thanks thank you bye tạm biệt good morning night "
    "afternoon evening".split()
)
_WORD = re.compile(rf"{LETTER}+(?:'{LETTER}+)?")
_CONTROL = re.compile(r"[\x00-\x1f\x7f\u0085  ]+")


def passive_enabled(environ=None) -> bool:
    """Read the passive-retrieval switch; it is off unless set to exactly 1."""
    environ = os.environ if environ is None else environ
    return environ.get(PASSIVE_ENV, "0") == "1"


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


def _cut(text, limit):
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[:limit].decode("utf-8", "ignore") + "…"


def _name(value):
    """One line of at most MAX_NAME_CHARS; a file name never opens a line of its own."""
    name = _CONTROL.sub(" ", str(value or "")).strip() or "file"
    return name[:MAX_NAME_CHARS]


def select_hits(hits, min_score=PASSIVE_MIN_SCORE):
    """Keep at most MAX_HITS hits at or above ``min_score``, best first."""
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


def passive_block(hits, names=None):
    """Render the selected hits as one evidence item of at most MAX_BLOCK_BYTES, or None."""
    names = names or {}
    lines = [HEADER]
    used = len(HEADER.encode("utf-8"))
    count = 0
    for hit in hits:
        file_id = str(hit.get("file_id"))
        head = (
            f"[R{count + 1}] {_name(names.get(file_id))} (file_id={file_id}, "
            f"chunk={hit.get('chunk_id')}, score={float(hit['score']):.2f}):"
        )
        body = _cut(hit["text"].strip(), MAX_HIT_BYTES)
        cost = len(head.encode("utf-8")) + len(body.encode("utf-8")) + 2
        if used + cost > MAX_BLOCK_BYTES:
            break
        lines.extend((head, body))
        used += cost
        count += 1
    if not count:
        return None
    return "\n".join(lines).encode("utf-8")


def with_block(options, block, slots):
    """Append ``block`` last to the answer evidence when a slot is free; else unchanged."""
    if block is None:
        return options
    evidence = list(options.get("evidence") or ())
    if len(evidence) >= slots:
        return options
    return {**options, "evidence": [*evidence, block]}
