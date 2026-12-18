"""ADR-224: Stage A rerank helpers, the retrieval hook after revalidation, and passive order."""

import asyncio
import contextlib
import logging
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from apps.harness import routes
from src.application.services import passive_retrieval as pr
from src.application.services import retrieval_rerank as rr
from src.application.services import tool_retrieval_guard
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.harness_index import (
    HarnessIndexService,
    HarnessRetrievalService,
)
from src.infrastructure.artifact_store import ArtifactStore
from tests.test_passive_retrieval import Store, body_for, hit

OWNER = UUID("00000000-0000-0000-0000-0000000000a1")
SECRET = "Mật khẩu kho là 4417"


def hits_of(*scores):
    return [
        {"file_id": "f", "chunk_id": f"c{i}", "score": s, "text": f"t{i}"}
        for i, s in enumerate(scores)
    ]


class Scorer:
    """Records what it was asked and returns fixed scores, an error or a delay."""

    def __init__(self, scores=None, error=None, delay=0.0):
        self.scores, self.error, self.delay = scores, error, delay
        self.calls = []

    async def score(self, query, texts):
        self.calls.append((query, list(texts)))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        if callable(self.scores):
            return self.scores(texts)
        return self.scores


@pytest.mark.parametrize(
    ("value", "enabled"),
    [(None, False), ("0", False), ("true", False), (" 1", False), ("1", True)],
)
def test_flag_is_off_unless_exactly_one(value, enabled):
    environ = {} if value is None else {rr.RERANK_ENV: value}
    assert rr.rerank_enabled(environ) is enabled


def test_flag_defaults_off(monkeypatch):
    monkeypatch.delenv(rr.RERANK_ENV, raising=False)
    assert rr.rerank_enabled() is False


@pytest.mark.asyncio
async def test_reorders_head_stably_keeps_tail_and_cosine():
    hits = hits_of(*[0.9 - i * 0.01 for i in range(14)])
    original = [dict(h) for h in hits]
    scores = [0.1] * 12
    scores[5], scores[7] = 0.9, 0.9
    scorer = Scorer(scores)
    ranked, outcome = await rr.rerank_hits(scorer, "q", hits)
    assert outcome == "reranked"
    assert [h["chunk_id"] for h in ranked[:3]] == ["c5", "c7", "c0"]
    # Hits past MAX_CANDIDATES keep their place, carry no rerank score.
    assert [h["chunk_id"] for h in ranked[12:]] == ["c12", "c13"]
    assert all("rerank_score" not in h for h in ranked[12:])
    assert all("rerank_score" in h for h in ranked[:12])
    # Cosine scores and the input list are untouched; nothing is dropped.
    assert {h["chunk_id"]: h["score"] for h in ranked} == {
        h["chunk_id"]: h["score"] for h in original
    }
    assert hits == original
    (call,) = scorer.calls
    assert call == ("q", [f"t{i}" for i in range(12)])


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 1])
async def test_fewer_than_two_hits_skip_the_scorer(count):
    scorer = Scorer([0.5])
    hits = hits_of(*[0.9] * count)
    ranked, outcome = await rr.rerank_hits(scorer, "q", hits)
    assert outcome == "skipped" and ranked == hits and scorer.calls == []


@pytest.mark.asyncio
async def test_exactly_twelve_and_thirteen_candidates():
    scorer = Scorer(lambda texts: [0.5] * len(texts))
    _, outcome = await rr.rerank_hits(scorer, "q", hits_of(*[0.5] * 12))
    assert outcome == "reranked" and len(scorer.calls[0][1]) == 12
    await rr.rerank_hits(scorer, "q", hits_of(*[0.5] * 13))
    assert len(scorer.calls[1][1]) == 12


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scorer", "code"),
    [
        (
            Scorer(error=StoragePolicyError("rerank_token_limit", 422)),
            "rerank_token_limit",
        ),
        (
            Scorer(error=StoragePolicyError("rerank_unavailable", 503)),
            "rerank_unavailable",
        ),
        (Scorer(error=StoragePolicyError("retrieval_busy", 429)), "rerank_failed"),
        (Scorer(error=RuntimeError("boom")), "rerank_failed"),
        (Scorer([0.5]), "rerank_reply_invalid"),
        (Scorer([0.5, float("nan"), 0.1]), "rerank_reply_invalid"),
        (Scorer([0.5, 1.5, 0.1]), "rerank_reply_invalid"),
        (Scorer([0.5, True, 0.1]), "rerank_reply_invalid"),
        (Scorer(None), "rerank_reply_invalid"),
    ],
)
async def test_failures_keep_the_original_order(scorer, code, caplog):
    caplog.set_level(logging.INFO, logger=rr.LOGGER.name)
    hits = hits_of(0.9, 0.8, 0.7)
    ranked, outcome = await rr.rerank_hits(scorer, SECRET, hits)
    assert outcome == code and ranked == hits
    (line,) = [r.getMessage() for r in caplog.records]
    assert line.startswith(f"rag_rerank_failed code={code} candidates=3 ")
    assert SECRET not in caplog.text and "t0" not in caplog.text


@pytest.mark.asyncio
async def test_timeout_keeps_order():
    hits = hits_of(0.9, 0.8)
    ranked, outcome = await rr.rerank_hits(
        Scorer([0.1, 0.9], delay=1.0), "q", hits, seconds=0.05
    )
    assert outcome == "rerank_timeout" and ranked == hits


@pytest.mark.asyncio
async def test_cancellation_propagates():
    task = asyncio.create_task(
        rr.rerank_hits(Scorer([0.1, 0.9], delay=5.0), "q", hits_of(0.9, 0.8))
    )
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_success_log_has_counts_only(caplog):
    caplog.set_level(logging.INFO, logger=rr.LOGGER.name)
    await rr.rerank_hits(Scorer([0.1, 0.9, 0.5]), SECRET, hits_of(0.9, 0.8, 0.7))
    (line,) = [r.getMessage() for r in caplog.records]
    assert line.startswith("rag_rerank_done candidates=3 moved=3 seconds=")
    assert SECRET not in caplog.text


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


@pytest.mark.asyncio
async def test_breaker_opens_after_consecutive_faults_and_closes_after_cooldown():
    clock = Clock()
    breaker = rr.RerankBreaker(faults=3, seconds=60.0, clock=clock)
    failing = Scorer(error=StoragePolicyError("rerank_timeout", 503))
    hits = hits_of(0.9, 0.8)
    for _ in range(3):
        assert (await rr.rerank_hits(failing, "q", hits, breaker=breaker))[
            1
        ] == "rerank_timeout"
    assert len(failing.calls) == 3 and breaker.open()
    good = Scorer([0.1, 0.9])
    ranked, outcome = await rr.rerank_hits(good, "q", hits, breaker=breaker)
    assert outcome == "rerank_breaker_open" and ranked == hits and good.calls == []
    clock.now += 60.0
    ranked, outcome = await rr.rerank_hits(good, "q", hits, breaker=breaker)
    assert outcome == "reranked" and len(good.calls) == 1
    assert breaker.count == 0 and not breaker.open()


@pytest.mark.asyncio
async def test_breaker_ignores_refusals_and_success_resets_the_count():
    breaker = rr.RerankBreaker(faults=2, seconds=60.0, clock=Clock())
    hits = hits_of(0.9, 0.8)
    for code in ("rerank_token_limit", "rerank_input_invalid") * 3:
        await rr.rerank_hits(
            Scorer(error=StoragePolicyError(code, 422)), "q", hits, breaker=breaker
        )
    assert breaker.count == 0 and not breaker.open()
    await rr.rerank_hits(Scorer(error=RuntimeError("x")), "q", hits, breaker=breaker)
    await rr.rerank_hits(Scorer([0.2, 0.1]), "q", hits, breaker=breaker)
    await rr.rerank_hits(Scorer(error=RuntimeError("x")), "q", hits, breaker=breaker)
    assert breaker.count == 1 and not breaker.open()
    # A one-hit search is skipped without counting.
    await rr.rerank_hits(
        Scorer(error=RuntimeError("x")), "q", hits[:1], breaker=breaker
    )
    assert breaker.count == 1


@pytest.mark.asyncio
async def test_breaker_does_not_swallow_cancellation():
    breaker = rr.RerankBreaker(faults=1, seconds=60.0, clock=Clock())
    task = asyncio.create_task(
        rr.rerank_hits(
            Scorer([0.1, 0.9], delay=5.0), "q", hits_of(0.9, 0.8), breaker=breaker
        )
    )
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert breaker.count == 0 and not breaker.open()


@pytest.mark.asyncio
async def test_service_breaker_skips_the_worker_after_repeated_timeouts(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(rr.RERANK_ENV, "1")
    index, candidates = await indexed(tmp_path, TEXTS)
    scorer = Scorer(error=StoragePolicyError("rerank_timeout", 503))
    monkeypatch.setattr(index, "reranker", lambda: scorer)
    retrieval = retrieval_over(index, candidates)
    for _ in range(rr.BREAKER_FAULTS + 2):
        async with retrieval.operation(OWNER, "q") as (payload, _):
            assert payload["reranked"] is False
            assert [h["text"] for h in payload["hits"]] == TEXTS
    assert len(scorer.calls) == rr.BREAKER_FAULTS


@pytest.mark.asyncio
async def test_busy_scorer_keeps_dense_order_at_once_and_is_not_a_fault():
    breaker = rr.RerankBreaker(faults=1, seconds=60.0, clock=Clock())
    scorer = Scorer([0.1, 0.9])
    scorer.busy = True
    hits = hits_of(0.9, 0.8)
    for _ in range(3):
        ranked, outcome = await rr.rerank_hits(scorer, "q", hits, breaker=breaker)
        assert outcome == "rerank_busy" and ranked == hits
    assert scorer.calls == [] and breaker.count == 0 and not breaker.open()
    scorer.busy = False
    assert (await rr.rerank_hits(scorer, "q", hits, breaker=breaker))[1] == "reranked"


def test_breaker_neutral_codes_neither_count_nor_reset():
    breaker = rr.RerankBreaker(faults=3, seconds=60.0, clock=Clock())
    breaker.record("rerank_timeout")
    for code in ("skipped", "rerank_busy", "rerank_breaker_open"):
        breaker.record(code)
    assert breaker.count == 1
    breaker.record("reranked")
    assert breaker.count == 0


@pytest.mark.parametrize(
    ("cap", "limit"),
    [(None, 12), (6, 6), (1, 1), (12, 12), (16, 12), (0, 12), (True, 12), ("6", 12)],
)
def test_candidate_limit_follows_a_valid_scorer_cap(cap, limit):
    scorer = SimpleNamespace() if cap is None else SimpleNamespace(max_candidates=cap)
    assert rr.candidate_limit(scorer) == limit


@pytest.mark.asyncio
async def test_scorer_cap_limits_the_batch_and_keeps_the_tail():
    scorer = Scorer(lambda texts: [0.1 * (i + 1) for i in range(len(texts))])
    scorer.max_candidates = 3
    hits = hits_of(*[0.9 - i / 100 for i in range(8)])
    ranked, outcome = await rr.rerank_hits(scorer, "q", hits)
    assert outcome == "reranked" and len(scorer.calls[0][1]) == 3
    assert [h["chunk_id"] for h in ranked] == ["c2", "c1", "c0"] + [
        f"c{i}" for i in range(3, 8)
    ]
    assert all("rerank_score" not in h for h in ranked[3:])


@pytest.mark.asyncio
async def test_retrieval_views_share_one_breaker(tmp_path, monkeypatch):
    monkeypatch.setenv(rr.RERANK_ENV, "1")
    index, candidates = await indexed(tmp_path, TEXTS)
    scorer = Scorer(error=StoragePolicyError("rerank_timeout", 503))
    monkeypatch.setattr(index, "reranker", lambda: scorer)
    passive, tool = retrieval_over(index, candidates), retrieval_over(index, candidates)
    assert passive.rerank_breaker is tool.rerank_breaker
    for number in range(rr.BREAKER_FAULTS + 2):
        view = passive if number % 2 else tool
        async with view.operation(OWNER, "q") as (payload, _):
            assert payload["reranked"] is False
    assert len(scorer.calls) == rr.BREAKER_FAULTS


def test_margin_report_only_helper():
    assert rr.margin([0.2, 0.9, 0.5]) == pytest.approx(0.4)
    assert rr.margin([0.9]) is None and rr.margin(None) is None


# The hook inside HarnessRetrievalService.operation, after the revalidation fences.


class Vectors:
    def __init__(self, candidates):
        self.candidates = candidates

    async def search(self, owner, namespace, vector, *, top_k, file_ids):
        return self.candidates


class QueryEncoder:
    async def encode(self, query):
        return [0.0]


async def indexed(tmp_path, texts, stale=()):
    """An index with one active single-chunk text file per text (``stale`` ones not active)."""
    store = ArtifactStore(tmp_path / "state")
    index = HarnessIndexService(
        store,
        str(tmp_path / "index"),
        selection={
            "collection": {
                "collection_name": "rerank_test_v1",
                "model_fingerprint": "a" * 64,
            }
        },
        namespace_id=OWNER,
    )
    candidates = []
    for number, text in enumerate(texts):
        row = store.put(OWNER, text.encode(), name=f"f{number}.txt", kind="files")
        file_id = UUID(str(row["id"]))
        source = index._source(OWNER, file_id)
        chunk = index._make_view(OWNER, source)["chunks"][0]["id"]
        await index.journal.put(
            {
                "key": f"{OWNER}:{file_id}",
                "owner_id": str(OWNER),
                "file_id": str(file_id),
                "state": "deleted" if number in stale else "active",
                "source_sha256": source["actual_sha256"],
                "generation": "g1",
            }
        )
        candidates.append(
            {
                "score": 0.9 - number * 0.01,
                "payload": {
                    "file_id": str(file_id),
                    "source_sha256": source["actual_sha256"],
                    "index_generation": "g1",
                    "chunk_id": chunk,
                },
            }
        )
    return index, candidates


def retrieval_over(index, candidates):
    retrieval = HarnessRetrievalService(index)
    retrieval.encoder, retrieval.vectors = QueryEncoder(), Vectors(candidates)
    return retrieval


TEXTS = ["alpha one", "beta two", SECRET, "gamma four"]


@pytest.mark.asyncio
async def test_flag_off_creates_no_reranker_and_payload_is_unchanged(
    tmp_path, monkeypatch
):
    monkeypatch.delenv(rr.RERANK_ENV, raising=False)
    index, candidates = await indexed(tmp_path, TEXTS)
    assert index.reranker() is None and index._reranker is None
    retrieval = retrieval_over(index, candidates)
    assert retrieval.reranker is None and retrieval.reranking is False
    async with retrieval.operation(OWNER, "q") as (payload, retained):
        assert set(payload) == {"hits", "content_trust"}
        assert [h["text"] for h in payload["hits"]] == TEXTS
        assert all(
            set(h) == {"file_id", "chunk_id", "score", "text"} for h in payload["hits"]
        )
    assert retained == ()


@pytest.mark.asyncio
async def test_flag_on_reranks_only_revalidated_hits(tmp_path, monkeypatch):
    monkeypatch.setenv(rr.RERANK_ENV, "1")
    index, candidates = await indexed(tmp_path, TEXTS, stale=(2,))
    scorer = Scorer(lambda texts: [0.1 * (i + 1) for i in range(len(texts))])
    monkeypatch.setattr(index, "reranker", lambda: scorer)
    retrieval = retrieval_over(index, candidates)
    assert retrieval.reranking is True
    async with retrieval.operation(OWNER, "q") as (payload, _):
        assert payload["reranked"] is True
        assert [h["text"] for h in payload["hits"]] == [
            "gamma four",
            "beta two",
            "alpha one",
        ]
        assert [h["score"] for h in payload["hits"]] == [0.87, 0.89, 0.9]
    # The candidate that failed the journal fence never reached the reranker.
    (call,) = scorer.calls
    assert call == ("q", ["alpha one", "beta two", "gamma four"])
    assert SECRET not in str(scorer.calls)


@pytest.mark.asyncio
async def test_flag_on_worker_failure_keeps_dense_order(tmp_path, monkeypatch):
    monkeypatch.setenv(rr.RERANK_ENV, "1")
    index, candidates = await indexed(tmp_path, TEXTS)
    scorer = Scorer(error=StoragePolicyError("rerank_timeout", 503))
    monkeypatch.setattr(index, "reranker", lambda: scorer)
    retrieval = retrieval_over(index, candidates)
    async with retrieval.operation(OWNER, "q") as (payload, _):
        assert payload["reranked"] is False
        assert [h["text"] for h in payload["hits"]] == TEXTS
    assert not retrieval._admission.locked()


@pytest.mark.asyncio
async def test_cancelled_rerank_releases_admission(tmp_path, monkeypatch):
    monkeypatch.setenv(rr.RERANK_ENV, "1")
    index, candidates = await indexed(tmp_path, TEXTS)
    scorer = Scorer([0.5] * 4, delay=5.0)
    monkeypatch.setattr(index, "reranker", lambda: scorer)
    retrieval = retrieval_over(index, candidates)

    async def search():
        async with retrieval.operation(OWNER, "q"):
            pass

    task = asyncio.create_task(search())
    for _ in range(200):
        if scorer.calls:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not retrieval._admission.locked()


@pytest.mark.asyncio
async def test_index_creates_one_lazy_worker_and_closes_it(tmp_path, monkeypatch):
    monkeypatch.setenv(rr.RERANK_ENV, "1")
    index, _ = await indexed(tmp_path, TEXTS[:1])
    first = index.reranker()
    assert first is not None and first is index.reranker() and first.pid is None
    assert HarnessRetrievalService(index).reranker is first
    await index.close()
    assert first.closed is True


@pytest.mark.asyncio
async def test_unreadable_profile_fails_open(tmp_path, monkeypatch, caplog):
    from src.infrastructure import rag_rerank

    monkeypatch.setenv(rr.RERANK_ENV, "1")
    monkeypatch.setattr(rag_rerank, "PROFILE", tmp_path / "missing.json")
    index, _ = await indexed(tmp_path, TEXTS[:1])
    caplog.set_level(logging.WARNING)
    assert index.reranker() is None
    assert HarnessRetrievalService(index).reranking is False
    assert "rag_rerank_unavailable" in caplog.text


# Passive selection: S1/S2 on cosine as before; only the order follows a successful rerank.


def test_ranked_floor_keeps_decisions_and_follows_given_order():
    given = [
        hit(0.84, "b", chunk="b"),
        hit(0.7, "c", chunk="c"),
        hit(0.9, "a", chunk="a"),
        hit(0.86, "d", chunk="d"),
    ]
    plain = pr.floor_hits(given)
    ranked = pr.floor_hits(given, ranked=True)
    assert (ranked.total, ranked.pruned, ranked.top1) == (
        plain.total,
        plain.pruned,
        plain.top1,
    )
    assert {h["chunk_id"] for h in ranked.hits} == {h["chunk_id"] for h in plain.hits}
    assert [h["chunk_id"] for h in plain.hits] == ["a", "d", "b"]
    assert [h["chunk_id"] for h in ranked.hits] == ["b", "a", "d"]


def test_ranked_floor_below_tau_and_empty():
    assert pr.floor_hits([hit(0.2)], ranked=True).floor
    assert pr.floor_hits([], ranked=True) == pr.Selection((), 0, 0, None)
    assert pr.floor_hits([{"score": True, "text": "x"}], ranked=True).total == 0


def test_ranked_floor_caps_at_max_hits_in_given_order():
    given = [hit(0.9 - i * 0.001, chunk=str(i)) for i in range(6)][::-1]
    selection = pr.floor_hits(given, ranked=True)
    assert [h["chunk_id"] for h in selection.hits] == ["5", "4", "3", "2"]
    assert selection.pruned == 0


def test_search_budget_grows_only_when_reranking():
    assert pr.search_seconds() == pr.search_seconds(False) == pr.SEARCH_SECONDS
    assert pr.search_seconds(True) == pr.SEARCH_SECONDS + rr.RERANK_SECONDS


class RouteRetrieval:
    def __init__(self, hits, reranking, reranked):
        self.hits, self.reranking, self.reranked = hits, reranking, reranked

    @contextlib.asynccontextmanager
    async def operation(self, owner, query, *, top_k=5, file_ids=None):
        payload = {"hits": self.hits, "content_trust": "untrusted"}
        if self.reranked is not None:
            payload["reranked"] = self.reranked
        yield payload, ()


def route_request(retrieval):
    state = SimpleNamespace(retrieval_service=retrieval, artifact_store=Store())
    return SimpleNamespace(app=SimpleNamespace(state=state), state=SimpleNamespace())


ROUTE_HITS = [
    hit(0.85, "Gia hạn tự động.", chunk="b"),
    hit(0.9, "Hạn là 31/12.", chunk="a"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reranking", "reranked", "first"),
    [
        (False, None, "chunk=a):"),
        # A failed rerank: cosine order as before.
        (True, False, "chunk=a):"),
        # A retrieval that does not declare reranking cannot change the order.
        (False, True, "chunk=a):"),
        (True, True, "chunk=b):"),
    ],
)
async def test_route_uses_rerank_order_only_after_a_successful_rerank(
    monkeypatch, reranking, reranked, first
):
    monkeypatch.setenv("ASSISTANT_RAG_PASSIVE", "1")
    retrieval = RouteRetrieval(ROUTE_HITS, reranking, reranked)
    result = await routes.with_passive_retrieval(
        route_request(retrieval), OWNER, body_for(), {"evidence": []}
    )
    block = result["evidence"][-1].decode()
    assert block.split("\n")[1].endswith(first)


class GuardedRouteRetrieval(RouteRetrieval):
    """A retrieval reached through the ADR-221 tool guard (any extra option accepted)."""

    def __init__(self, hits, reranking, reranked):
        super().__init__(hits, reranking, reranked)
        self.calls = []

    @contextlib.asynccontextmanager
    async def operation(self, owner, query, *, top_k=5, file_ids=None, **options):
        self.calls.append(list(file_ids or ()))
        payload = {"hits": self.hits, "content_trust": "untrusted"}
        if self.reranked is not None:
            payload["reranked"] = self.reranked
        yield payload, ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reranking", "reranked", "first"),
    [
        (False, None, "chunk=a):"),
        (True, False, "chunk=a):"),
        (False, True, "chunk=a):"),
        (True, True, "chunk=b):"),
    ],
)
async def test_route_with_the_tool_guard_keeps_the_rerank_order_too(
    monkeypatch, reranking, reranked, first
):
    monkeypatch.setenv("ASSISTANT_RAG_PASSIVE", "1")
    monkeypatch.setenv(tool_retrieval_guard.TOOL_GUARD_ENV, "1")
    retrieval = GuardedRouteRetrieval(ROUTE_HITS, reranking, reranked)
    result = await routes.with_passive_retrieval(
        route_request(retrieval), OWNER, body_for(), {"evidence": []}
    )
    assert len(retrieval.calls) == 1
    block = result["evidence"][-1].decode()
    assert block.split("\n")[1].endswith(first)


@pytest.mark.asyncio
async def test_passive_hits_reports_a_rerank_only_for_a_single_call():
    retrieval = GuardedRouteRetrieval(ROUTE_HITS, True, True)
    status = {}
    hits = await tool_retrieval_guard.passive_hits(
        retrieval,
        OWNER,
        "q",
        top_k=4,
        file_ids=[uuid4()],
        wait=4.0,
        extra={},
        status=status,
    )
    assert hits == ROUTE_HITS and status == {"reranked": True}
    # A scope over 16 ids is batched and merged by cosine score: never "reranked".
    status = {}
    hits = await tool_retrieval_guard.passive_hits(
        retrieval,
        OWNER,
        "q",
        top_k=4,
        file_ids=[uuid4() for _ in range(17)],
        wait=4.0,
        extra={},
        status=status,
    )
    assert len(retrieval.calls) == 3 and status == {"reranked": False}
    assert [h["chunk_id"] for h in hits] == ["a", "b"]
    # Without ``status`` the call is exactly as before.
    retrieval.reranked = False
    hits = await tool_retrieval_guard.passive_hits(
        retrieval, OWNER, "q", top_k=4, file_ids=[uuid4()], wait=4.0, extra={}
    )
    assert hits == ROUTE_HITS
