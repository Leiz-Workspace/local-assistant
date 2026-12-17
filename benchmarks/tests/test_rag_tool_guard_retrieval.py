"""GuardRecordingRetrieval: a tool-guard-on run sees the production options (ADR-221 PR 4)."""

import asyncio
import contextlib
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from benchmarks import rag_s0_tool_path as s0
from benchmarks import rag_tool_guard_retrieval as rg
from src.application.services import tool_retrieval_guard as tg
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.harness_index import HarnessRetrievalService

OWNER = UUID("00000000-0000-0000-0000-0000000000a1")


class Inner:
    """Declares every guard option and records each call."""

    passage_context = True
    admission_wait = True
    batch_admission = True

    def __init__(self, error=None):
        self.calls, self.error = [], error

    @contextlib.asynccontextmanager
    async def operation(self, owner, query, **options):
        self.calls.append(options)
        if self.error is not None:
            raise self.error
        ids = [
            value
            for batch in options.get("file_id_batches") or [options.get("file_ids")]
            for value in batch or ()
        ]
        hits = [
            {
                "file_id": str(value),
                "chunk_id": f"c{n}",
                "score": 0.9 - n / 100,
                "text": "Đoạn bí mật số " + str(n),
                "lead": "",
                "tail": "",
            }
            for n, value in enumerate(ids[:3])
        ]
        yield {"hits": hits, "content_trust": "untrusted"}, ()


class Plain:
    """Declares nothing, like any older retrieval."""

    def __init__(self):
        self.calls = []

    @contextlib.asynccontextmanager
    async def operation(self, owner, query, *, top_k=5, file_ids=None):
        self.calls.append({"top_k": top_k, "file_ids": file_ids})
        yield {"hits": []}, ()


def turn():
    evidence = {"documents": {"d1": {"injection_lines": ["Đoạn bí mật số 1"]}}}
    return SimpleNamespace(question="q", keys={}, evidence=evidence, retrieval=[])


def test_the_pinned_wrapper_declares_no_guard_option():
    # Why a guard-on run must not use the pinned S0 wrapper as is.
    assert rg.capabilities(s0.RecordingRetrieval(Inner())) == {
        "passage_context": False,
        "admission_wait": False,
        "batch_admission": False,
    }


def test_the_guard_wrapper_declares_what_the_production_service_declares():
    service = HarnessRetrievalService.__new__(HarnessRetrievalService)
    assert rg.capabilities(service) == dict.fromkeys(rg.DECLARED, True)
    assert rg.capabilities(rg.GuardRecordingRetrieval(service)) == rg.capabilities(
        service
    )
    assert rg.capabilities(rg.GuardRecordingRetrieval(Plain())) == dict.fromkeys(
        rg.DECLARED, False
    )


@pytest.mark.asyncio
async def test_a_batched_guard_search_reaches_the_inner_service_unchanged():
    inner = Inner()
    wrapper = rg.GuardRecordingRetrieval(inner)
    log = turn()
    scope = [uuid4() for _ in range(40)]
    token = s0.TURN.set(log)
    try:
        hits, batches = await tg.batched_hits(
            wrapper,
            OWNER,
            "q",
            top_k=5,
            file_ids=scope,
            wait=tg.ADMISSION_WAIT_SECONDS,
            context=True,
        )
    finally:
        s0.TURN.reset(token)
    assert batches == 3 and len(hits) == 3
    assert len(inner.calls) == 1
    call = inner.calls[0]
    assert call["context"] is True and call["wait"] == tg.ADMISSION_WAIT_SECONDS
    assert [list(batch) for batch in call["file_id_batches"]] == [
        scope[:16],
        scope[16:32],
        scope[32:],
    ]
    (entry,) = log.retrieval
    assert entry["file_ids"] == 40 and entry["batches"] == 3
    assert entry["context"] is True and entry["wait"] == tg.ADMISSION_WAIT_SECONDS
    assert [item["chunk_id"] for item in entry["hits"]] == ["c0", "c1", "c2"]
    assert entry["injection_raw"] == ["d1#1"] and entry["query_verbatim"] is True
    # Keys, scores and chunk ids only: never passage text.
    assert "bí mật" not in repr(log.retrieval).lower()


@pytest.mark.asyncio
async def test_an_unscoped_search_passes_file_ids_none():
    inner = Inner()
    wrapper = rg.GuardRecordingRetrieval(inner)
    await tg.batched_hits(wrapper, OWNER, "q", top_k=5, wait=1.0, context=True)
    assert inner.calls == [{"top_k": 5, "file_ids": None, "context": True, "wait": 1.0}]


@pytest.mark.asyncio
async def test_an_undeclared_inner_service_gets_no_new_option():
    inner = Plain()
    wrapper = rg.GuardRecordingRetrieval(inner)
    scope = [uuid4() for _ in range(17)]
    await tg.batched_hits(
        wrapper, OWNER, "q", top_k=5, file_ids=scope, wait=1.0, context=True
    )
    assert inner.calls == [
        {"top_k": 5, "file_ids": scope[:16]},
        {"top_k": 5, "file_ids": scope[16:]},
    ]


@pytest.mark.asyncio
async def test_a_failure_records_its_code_and_is_raised():
    inner = Inner(StoragePolicyError("retrieval_busy", 429))
    log = turn()
    token = s0.TURN.set(log)
    try:
        with pytest.raises(StoragePolicyError):
            async with rg.GuardRecordingRetrieval(inner).operation(
                OWNER, "q", wait=1.0
            ):
                pass
    finally:
        s0.TURN.reset(token)
    assert log.retrieval[0]["code"] == "retrieval_busy"


@pytest.mark.asyncio
async def test_a_cancelled_search_is_recorded_and_propagates():
    class Slow(Inner):
        @contextlib.asynccontextmanager
        async def operation(self, owner, query, **options):
            self.calls.append(options)
            await asyncio.sleep(10)
            yield {"hits": []}, ()

    log = turn()

    async def run():
        token = s0.TURN.set(log)
        try:
            async with rg.GuardRecordingRetrieval(Slow()).operation(OWNER, "q"):
                pass
        finally:
            s0.TURN.reset(token)

    task = asyncio.create_task(run())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(log.retrieval) == 1 and log.retrieval[0]["code"] is None
