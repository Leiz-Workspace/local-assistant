"""Stage A rerank of revalidated retrieval hits (ADR-224, ADR-221 PR 6), pure helpers.

Off unless ASSISTANT_RAG_RERANK=1. When on, the host scores the first MAX_CANDIDATES hits
that already passed the source and ACL revalidation, in one batch per query, and reorders
them by the reranker's relevance probability (Qwen3-Reranker: softmax of its yes/no
next-token logits); hits past MAX_CANDIDATES keep their place after them. Every failure (worker start, timeout, refusal such as a pair over the token
cap, a malformed reply) keeps the original order and is logged with a finite code only: the
rerank never removes a hit and never fails the search. No query or passage text is logged.

The cosine ``score`` of a hit is never changed; a reranked hit gains ``rerank_score``.

A scorer may cap its batch (``max_candidates``, from its pinned profile) below
MAX_CANDIDATES, and may report ``busy`` (a batch or a worker start in progress): then the hook
keeps the dense order at once (``rerank_busy``) instead of queueing behind the other batch
and timing out, and the breaker does not count it as a fault.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time

RERANK_ENV = "ASSISTANT_RAG_RERANK"
# ADR-221 §4.6: one batch of 10-12 merged candidates per query.
MAX_CANDIDATES = 12
# Wait for the scores (including a cold worker start) at most this long, then keep the
# original order. Provisional until the ADR-224 measurement fixes a budget.
RERANK_SECONDS = 10.0
MIN_CANDIDATES = 2
# After this many consecutive faults (timeout, worker failure or an invalid reply; not a
# refusal such as a pair over the token cap), skip the rerank for BREAKER_SECONDS. A timed
# out request kills the worker, so without this a reranker slower than RERANK_SECONDS would
# restart and time out on every query.
BREAKER_FAULTS = 3
BREAKER_SECONDS = 300.0
REFUSAL_CODES = frozenset({"rerank_token_limit", "rerank_input_invalid"})
# Outcomes that say nothing about the worker's health: neither a fault nor a success. A
# refused GPU lease (ADR-224 §9.3: voice or an image job holds the GPU) is one of them, and
# so is a batch that found no resident CUDA worker (§9.5: its start runs in the background,
# or a cooldown after a worker that scored nothing).
NEUTRAL_CODES = frozenset(
    {
        "skipped",
        "rerank_busy",
        "rerank_breaker_open",
        "rerank_gpu_unavailable",
        "rerank_gpu_starting",
        "rerank_gpu_cooldown",
    }
)
LOGGER = logging.getLogger(__name__)


class RerankBreaker:
    """Count consecutive rerank faults; open for a cooldown after BREAKER_FAULTS of them."""

    def __init__(self, faults=BREAKER_FAULTS, seconds=BREAKER_SECONDS, clock=None):
        self.faults, self.seconds = faults, seconds
        self.clock = time.monotonic if clock is None else clock
        self.count = 0
        self.until = None

    def open(self) -> bool:
        """Whether the rerank is skipped now; the cooldown ending closes it again."""
        if self.until is None:
            return False
        if self.clock() >= self.until:
            self.until, self.count = None, 0
            return False
        return True

    def record(self, outcome):
        """Feed one rerank outcome code."""
        if outcome == "reranked":
            self.count = 0
        elif outcome not in NEUTRAL_CODES and outcome not in REFUSAL_CODES:
            self.count += 1
            if self.count >= self.faults and self.until is None:
                self.until = self.clock() + self.seconds
                LOGGER.warning(
                    "rag_rerank_breaker_open faults=%d seconds=%.0f",
                    self.count,
                    self.seconds,
                )


def rerank_enabled(environ=None) -> bool:
    """Read the rerank switch; it is off unless set to exactly 1."""
    environ = os.environ if environ is None else environ
    return environ.get(RERANK_ENV, "0") == "1"


def valid_scores(scores, count) -> bool:
    """Whether ``scores`` holds ``count`` finite probabilities (bool is not a number)."""
    return (
        isinstance(scores, (list, tuple))
        and len(scores) == count
        and all(
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and 0.0 <= value <= 1.0
            for value in scores
        )
    )


def candidate_limit(scorer, limit=MAX_CANDIDATES) -> int:
    """``limit``, lowered to the scorer's own ``max_candidates`` when it declares a valid one."""
    cap = getattr(scorer, "max_candidates", None)
    if type(cap) is int and 1 <= cap < limit:
        return cap
    return limit


def rank_order(scores):
    """Indexes of ``scores`` best first; ties keep the original (dense) order."""
    return sorted(range(len(scores)), key=lambda index: (-scores[index], index))


def reorder(hits, scores, limit=MAX_CANDIDATES):
    """Return new hit dicts: the first ``limit`` by score (stable on ties), then the rest.

    Only the reranked hits carry ``rerank_score``; the inputs are not mutated.
    """
    head = list(hits[:limit])
    order = rank_order(scores)
    ranked = [{**head[index], "rerank_score": float(scores[index])} for index in order]
    return ranked + list(hits[limit:])


def margin(scores) -> float | None:
    """Top-1 minus top-2 rerank score (report only); None with fewer than two scores."""
    if not isinstance(scores, (list, tuple)) or len(scores) < 2:
        return None
    ordered = sorted(scores, reverse=True)
    return float(ordered[0] - ordered[1])


async def rerank_hits(
    scorer,
    query,
    hits,
    *,
    limit=MAX_CANDIDATES,
    seconds=RERANK_SECONDS,
    breaker=None,
):
    """Return (hits, outcome): reranked hits, or the original list when the rerank fails.

    ``scorer.score(query, texts)`` returns one probability per text. ``outcome`` is a short
    code: "reranked", "skipped" (fewer than MIN_CANDIDATES hits), "rerank_breaker_open"
    (``breaker`` open: the scorer is not called), "rerank_busy" (the scorer reports
    ``busy``: not called) or the failure code. At most ``candidate_limit(scorer, limit)``
    hits are scored. A cancelled caller is cancelled; nothing else escapes.
    """
    if breaker is not None and breaker.open():
        LOGGER.info("rag_rerank_skipped code=rerank_breaker_open")
        return list(hits or ()), "rerank_breaker_open"
    result = await _rerank_hits(
        scorer, query, hits, candidate_limit(scorer, limit), seconds
    )
    if breaker is not None:
        breaker.record(result[1])
    return result


async def _rerank_hits(scorer, query, hits, limit, seconds):
    hits = list(hits or ())
    head = hits[:limit]
    if len(head) < MIN_CANDIDATES or any(
        not isinstance(hit, dict) or not isinstance(hit.get("text"), str)
        for hit in head
    ):
        return hits, "skipped"
    if getattr(scorer, "busy", False) is True:
        LOGGER.info("rag_rerank_skipped code=rerank_busy candidates=%d", len(head))
        return hits, "rerank_busy"
    started = time.monotonic()
    try:
        async with asyncio.timeout(seconds):
            scores = await scorer.score(query, [hit["text"] for hit in head])
    except TimeoutError:
        code = "rerank_timeout"
    except asyncio.CancelledError:
        raise
    except Exception as error:
        code = getattr(error, "code", None)
        if not isinstance(code, str) or not code.startswith("rerank_"):
            code = "rerank_failed"
    else:
        if valid_scores(scores, len(head)):
            ranked = reorder(hits, scores, limit)
            LOGGER.info(
                "rag_rerank_done candidates=%d moved=%d seconds=%.2f",
                len(head),
                sum(
                    position != index
                    for position, index in enumerate(rank_order(scores))
                ),
                time.monotonic() - started,
            )
            return ranked, "reranked"
        code = "rerank_reply_invalid"
    LOGGER.warning(
        "rag_rerank_failed code=%s candidates=%d seconds=%.2f",
        code,
        len(head),
        time.monotonic() - started,
    )
    return hits, code
