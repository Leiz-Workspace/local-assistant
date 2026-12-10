"""Chunk-size ladder: every indexed chunk fits the encoder's 512-token passage limit.

The fakes count "tokens" by bytes; no Qdrant, no Qwen and no owner data.  The opt-in test at
the end runs the real offline tokenizer preflight when the pinned artifacts are present.
"""

import ast
import asyncio
import hashlib
import io
import json
import os
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from src.application.services.document_chunks import (
    CHUNK_VERSION,
    ChunkSource,
    build_chunks,
    text_unit,
)
from src.application.services import harness_index
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.harness_index import (
    CHUNK_BYTES_LADDER,
    HarnessIndexError,
    HarnessIndexService,
    HarnessRetrievalService,
)
from src.application.services.ingestion_contract import digest, plan_ingestion
from src.infrastructure import qwen_token_preflight
from src.infrastructure.artifact_store import ArtifactStore

OWNER = UUID("00000000-0000-0000-0000-000000000001")
FILE = UUID(int=0x51)
ROOT = Path(__file__).resolve().parents[1]
SELECTION = json.loads((ROOT / "configs/embedding-selected.json").read_text())
# 3800 bytes of Vietnamese markdown: two chunks at 2048 bytes.
FITTING = (
    "# Ghi chú bảo trì\n\nSao lưu Postgres lúc 02:30 mỗi đêm; kiểm tra Qdrant lúc 03:00.\n"
    * 40
).encode()
# Chunk ids of FITTING computed with the code before the ladder (literal max_bytes 2048).
FITTING_IDS = [
    "chk_c0973a7fdd8e1513d8a6871c045206e35bd651b3a4766b6c52825f65f47f8685",
    "chk_122fed6868c913bac493d0ae9678d798bf48e84361e121ee114d1ed13e96a401",
]
DENSE = b"0123456789 " * 500


class Store:
    """One fixed-id markdown file, so chunk ids are reproducible across runs."""

    def __init__(self, data, name="bao-tri.md"):
        self.data, self.name = data, name

    def owned(self, owner, kind, file_id):
        return {"name": self.name, "sha256": hashlib.sha256(self.data).hexdigest()}

    def open(self, owner, file_id, kind):
        return None, io.BytesIO(self.data)


class Encoder:
    def __init__(self):
        self.plans = []

    async def encode(self, plan):
        self.plans.append(plan)
        return SimpleNamespace(model_fingerprint=plan.model_fingerprint)


class Vectors:
    def __init__(self):
        self.calls = []

    async def upsert(self, plan, batch):
        self.calls.append("upsert")

    async def activate(self, plan, batch):
        self.calls.append("activate")
        return [point.point_id for point in plan.points]


class Preflight:
    """Fake exact counter: a passage over ``limit`` bytes is over the token limit."""

    def __init__(self, limit=None, error=None):
        self.limit, self.error = limit, error
        self.sizes = []

    async def __call__(self, plan):
        self.sizes.append(max(len(point.text.encode()) for point in plan.points))
        if self.error is not None:
            raise self.error
        if any(len(point.text.encode()) > self.limit for point in plan.points):
            raise StoragePolicyError("ingestion_token_limit", 422)
        return tuple(1 for _ in plan.points)


def service_for(tmp_path, data, preflight, *, store=None, slot=None):
    encoder, vectors = Encoder(), Vectors()
    service = HarnessIndexService(
        Store(data) if store is None else store,
        tmp_path / "index",
        selection=SELECTION,
        encoder=encoder,
        vectors=vectors,
        namespace_id=OWNER,
        slot=slot,
        preflight=preflight,
    )
    return service, encoder, vectors


def retrieval_for(service, hits):
    """Retrieval with a fake query encoder and a fake search returning ``hits``."""
    retrieval = HarnessRetrievalService.__new__(HarnessRetrievalService)
    retrieval.index, retrieval.closing = service, False
    retrieval._admission = asyncio.Lock()

    class QueryEncoder:
        async def encode(self, query):
            return [0.0]

    class Search:
        async def search(self, owner, namespace, vector, *, top_k, file_ids):
            return hits

    retrieval.encoder, retrieval.vectors = QueryEncoder(), Search()
    return retrieval


def hit(plan, index=0):
    point = plan.points[index]
    return {
        "score": 0.9,
        "payload": {
            "file_id": str(plan.file_id),
            "source_sha256": plan.source_sha256,
            "index_generation": plan.generation,
            "chunk_id": point.chunk_id,
        },
    }


async def search(retrieval):
    async with retrieval.operation(OWNER, "sao lưu postgres") as (result, _):
        return result["hits"]


@pytest.mark.asyncio
async def test_overflow_steps_down_and_retrieval_uses_the_recorded_size(tmp_path):
    preflight = Preflight(limit=1600)
    service, encoder, vectors = service_for(tmp_path, DENSE, preflight)
    row = await service.index(OWNER, FILE)
    assert row["state"] == "active" and row["chunk_max_bytes"] == 1536
    assert preflight.sizes == [2048, 1536]
    [plan] = encoder.plans
    assert max(len(point.text.encode()) for point in plan.points) <= 1536
    assert vectors.calls == ["upsert", "activate"]
    stored = await service.journal.get(OWNER, FILE)
    assert stored["chunk_max_bytes"] == 1536 and stored["generation"] == plan.generation

    retrieval = retrieval_for(service, [hit(plan, 1)])
    [found] = await search(retrieval)
    assert found["chunk_id"] == plan.points[1].chunk_id
    assert found["text"] == plan.points[1].text

    # Rebuilt at 2048 the chunk ids differ: the recorded size is what keeps them stable.
    del stored["chunk_max_bytes"]
    await service.journal.put(stored, replace=True)
    with pytest.raises(StoragePolicyError) as error:
        await search(retrieval)
    assert error.value.code == "retrieval_source_changed"
    await service.close()


@pytest.mark.asyncio
async def test_fitting_document_keeps_its_2048_chunk_ids_and_generation(tmp_path):
    preflight = Preflight(limit=2048)
    service, encoder, _ = service_for(tmp_path, FITTING, preflight)
    row = await service.index(OWNER, FILE)
    assert row["state"] == "active" and row["chunk_max_bytes"] == 2048
    assert preflight.sizes == [2048]
    [plan] = encoder.plans
    assert [point.chunk_id for point in plan.points] == FITTING_IDS

    # The view the code built before the ladder, field for field.
    source = service._source(OWNER, FILE)
    chunk_source = ChunkSource(OWNER, OWNER, FILE, source["sha256"], "harness-text-v1")
    built = build_chunks(
        chunk_source,
        [text_unit(f"file:{FILE}#text", FITTING.decode())],
        2048,
    )
    legacy = {
        "file_id": str(FILE),
        "sha256": source["sha256"],
        "processor": "harness-text-v1",
        "chunker": CHUNK_VERSION,
        "max_bytes": 2048,
        "span_unit": "unicode_code_points",
        "content_trust": "untrusted",
        "access": {
            "visibility": "private",
            "principal_id": str(OWNER),
            "scope": digest(chunk_source.identity()),
        },
        "chunks": built["chunks"],
        "empty_sources": built["empty_sources"],
    }
    expected = plan_ingestion(source, OWNER, OWNER, legacy, SELECTION)
    assert row["generation"] == expected.generation == plan.generation
    assert row["job_id"] == str(expected.job_id)

    # An active row for the same generation is returned without another preflight.
    again = await service.index(OWNER, FILE)
    assert again["generation"] == plan.generation
    assert preflight.sizes == [2048] and len(encoder.plans) == 1
    await service.close()


@pytest.mark.asyncio
async def test_every_size_overflowing_fails_closed_without_embedding(tmp_path):
    preflight = Preflight(limit=100)
    service, encoder, vectors = service_for(tmp_path, DENSE, preflight)
    with pytest.raises(HarnessIndexError) as error:
        await service.index(OWNER, FILE)
    assert (error.value.code, error.value.status) == ("index_token_limit", 422)
    assert preflight.sizes == list(CHUNK_BYTES_LADDER)
    assert encoder.plans == [] and vectors.calls == [] and service._tasks == {}
    row = await service.journal.get(OWNER, FILE)
    assert (row["state"], row["error"]) == ("failed", "index_token_limit")
    assert "chunk_max_bytes" not in row and "generation" not in row
    assert row["source_sha256"] == hashlib.sha256(DENSE).hexdigest()
    assert service.status(OWNER)["failed"] == 1
    await service.close()


@pytest.mark.asyncio
async def test_preflight_busy_answers_index_busy(tmp_path):
    preflight = Preflight(error=StoragePolicyError("ingestion_token_busy", 429))
    service, encoder, _ = service_for(tmp_path, FITTING, preflight)
    with pytest.raises(HarnessIndexError) as error:
        await service.index(OWNER, FILE)
    assert (error.value.code, error.value.status) == ("index_busy", 429)
    assert encoder.plans == [] and await service.journal.get(OWNER, FILE) is None
    await service.close()


@pytest.mark.asyncio
async def test_real_preflight_admission_held_answers_index_busy(tmp_path):
    """The real preflight refuses at once while its single admission is held."""
    service, encoder, _ = service_for(
        tmp_path, FITTING, qwen_token_preflight.preflight_plan_async
    )
    assert qwen_token_preflight.ADMISSION.acquire(blocking=False)
    try:
        with pytest.raises(HarnessIndexError) as error:
            await service.index(OWNER, FILE)
    finally:
        qwen_token_preflight.ADMISSION.release()
    assert error.value.code == "index_busy" and encoder.plans == []
    await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        StoragePolicyError("ingestion_token_preflight_failed", 503),
        StoragePolicyError("ingestion_token_runtime_unavailable", 503),
        RuntimeError("worker crashed"),
    ],
)
async def test_preflight_worker_failure_fails_closed(tmp_path, failure):
    """A tokenizer that cannot run refuses the index; the encoder needs the same runtime."""
    service, encoder, vectors = service_for(tmp_path, FITTING, Preflight(error=failure))
    with pytest.raises(HarnessIndexError) as error:
        await service.index(OWNER, FILE)
    assert (error.value.code, error.value.status) == (
        "index_token_preflight_failed",
        503,
    )
    assert encoder.plans == [] and vectors.calls == []
    assert await service.journal.get(OWNER, FILE) is None
    await service.close()


@pytest.mark.asyncio
async def test_other_preflight_refusal_keeps_its_code(tmp_path):
    service, _, _ = service_for(
        tmp_path,
        FITTING,
        Preflight(error=StoragePolicyError("ingestion_limits_exceeded", 413)),
    )
    with pytest.raises(HarnessIndexError) as error:
        await service.index(OWNER, FILE)
    assert (error.value.code, error.value.status) == ("ingestion_limits_exceeded", 413)
    await service.close()


@pytest.mark.asyncio
async def test_rows_without_a_size_rehydrate_at_2048(tmp_path):
    """Rows indexed before the ladder have no chunk_max_bytes and keep working."""
    service, encoder, _ = service_for(tmp_path, FITTING, None)
    await service.index(OWNER, FILE)
    [plan] = encoder.plans
    row = await service.journal.get(OWNER, FILE)
    del row["chunk_max_bytes"]
    await service.journal.put(row, replace=True)
    retrieval = retrieval_for(service, [hit(plan, 0)])
    [found] = await search(retrieval)
    assert found["chunk_id"] == FITTING_IDS[0]

    # Re-indexing an older active row reuses it without a preflight.
    preflight = Preflight(limit=2048)
    service._preflight = preflight
    again = await service.index(OWNER, FILE)
    assert again["generation"] == plan.generation and preflight.sizes == []
    assert len(encoder.plans) == 1

    # A size outside the ladder cannot rebuild the ids: the hit is skipped, not guessed.
    await service.journal.put({**row, "chunk_max_bytes": 1000}, replace=True)
    assert await search(retrieval) == []
    await service.close()


@pytest.mark.asyncio
async def test_reindex_starts_at_the_recorded_size(tmp_path):
    preflight = Preflight(limit=1600)
    service, encoder, _ = service_for(tmp_path, DENSE, preflight)
    await service.index(OWNER, FILE)
    assert preflight.sizes == [2048, 1536]
    # An active row at 1536 is reused without counting again.
    assert (await service.index(OWNER, FILE))["chunk_max_bytes"] == 1536
    assert preflight.sizes == [2048, 1536]
    # A failed attempt at 1536 is retried at 1536, not from the top of the ladder.
    row = await service.journal.get(OWNER, FILE)
    await service.journal.put({**row, "state": "failed"}, replace=True)
    result = await service.index(OWNER, FILE)
    assert result["chunk_max_bytes"] == 1536 and preflight.sizes[2:] == [1536]
    assert encoder.plans[0].generation == encoder.plans[1].generation
    # Another model binding starts again from the top.
    await service.journal.put(
        {**row, "state": "failed", "model_fingerprint": "0" * 64}, replace=True
    )
    await service.index(OWNER, FILE)
    assert preflight.sizes[3:] == [2048, 1536]
    await service.close()


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.mark.asyncio
async def test_cancelled_index_frees_the_real_preflight_admission(
    tmp_path, monkeypatch
):
    """A preempted background index must not keep the admission the query encoder needs.

    The real preflight_plan_async runs a real worker group (a stand-in that never answers):
    when index() returns from the cancellation, the group is dead and the admission is free.
    """
    marker = tmp_path / "pids"
    stand_in = (
        "import os, subprocess, sys, time\n"
        "sys.stdin.read()\n"
        "child = subprocess.Popen(['sleep', '60'])\n"
        f"open({str(marker)!r}, 'w').write(f'{{os.getpid()}} {{child.pid}}')\n"
        "time.sleep(60)\n"
    )

    real = qwen_token_preflight._worker_request

    def request(plan):
        _, env, data = real(plan)
        return [sys.executable, "-I", "-c", stand_in], env, data

    monkeypatch.setattr(qwen_token_preflight.shutil, "which", lambda name: "/uv")
    monkeypatch.setattr(qwen_token_preflight, "_worker_request", request)
    service, encoder, _ = service_for(
        tmp_path, FITTING, qwen_token_preflight.preflight_plan_async
    )
    task = asyncio.create_task(service.index(OWNER, FILE, cancellable=True))
    deadline = time.monotonic() + 20
    while not marker.exists() or len(marker.read_text().split()) != 2:
        assert time.monotonic() < deadline and not task.done()
        await asyncio.sleep(0.02)
    pids = [int(value) for value in marker.read_text().split()]
    assert not qwen_token_preflight.ADMISSION.acquire(blocking=False)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Free at once: a query count (the chat's passive retrieval) would not answer busy.
    assert qwen_token_preflight.ADMISSION.acquire(blocking=False)
    qwen_token_preflight.ADMISSION.release()
    assert gone(pids[0])
    deadline = time.monotonic() + 5
    while not gone(pids[1]):
        assert time.monotonic() < deadline, "the worker's own child outlived the kill"
        await asyncio.sleep(0.02)
    # Nothing was queued: no job task, no journal row, and the index lock is free.
    assert service._tasks == {} and not service._lock.locked()
    assert await service.journal.get(OWNER, FILE) is None and encoder.plans == []
    await service.close()


# About 900 KB of dense Vietnamese text: 440 chunks at 2048 bytes, 880 at 1024, and over
# build_chunks' MAX_CHUNKS (1000) at 768 bytes.
LONG_DENSE = (
    "Theo quy định hiện hành, người lao động được hưởng chế độ bảo hiểm. " * 20000
).encode()[:900_000]


@pytest.mark.asyncio
async def test_ladder_ending_at_the_chunk_count_limit_fails_closed(tmp_path):
    preflight = Preflight(limit=100)
    service, encoder, vectors = service_for(tmp_path, LONG_DENSE, preflight)
    with pytest.raises(HarnessIndexError) as error:
        await service.index(OWNER, FILE)
    assert (error.value.code, error.value.status) == ("index_chunk_limit", 413)
    assert preflight.sizes == [2048, 1536, 1024]
    assert encoder.plans == [] and vectors.calls == [] and service._tasks == {}
    row = await service.journal.get(OWNER, FILE)
    assert (row["state"], row["error"]) == ("failed", "index_chunk_limit")
    assert "chunk_max_bytes" not in row and "generation" not in row
    await service.close()


@pytest.mark.asyncio
async def test_chunk_count_limit_at_the_first_size_stays_typed(tmp_path, monkeypatch):
    """At 2048 bytes no larger size was tried, so the build refusal keeps its own code."""

    def refuse(*args, **kwargs):
        raise StoragePolicyError("chunk_limits_exceeded", 413)

    monkeypatch.setattr(harness_index, "build_chunks", refuse)
    preflight = Preflight(limit=100)
    service, _, _ = service_for(tmp_path, FITTING, preflight)
    with pytest.raises(HarnessIndexError) as error:
        await service.index(OWNER, FILE)
    assert (error.value.code, error.value.status) == ("chunk_limits_exceeded", 413)
    assert preflight.sizes == [] and await service.journal.get(OWNER, FILE) is None
    await service.close()


@pytest.mark.asyncio
async def test_stepped_down_document_rehydrates_through_the_slot_branches(
    tmp_path, monkeypatch
):
    """A PDF/Office source indexed at 1536 bytes is rebuilt at 1536 on both view branches."""
    text = DENSE.decode()
    monkeypatch.setattr(
        harness_index, "document_text", lambda stream, suffix: (text, False)
    )
    store = ArtifactStore(tmp_path / "state")
    row = store.put(
        OWNER, b"PK fake", name="quy-trinh.docx", kind="files", source="upload"
    )
    file_id = UUID(str(row["id"]))
    slot = asyncio.Semaphore(1)
    preflight = Preflight(limit=1600)
    service, encoder, _ = service_for(tmp_path, b"", preflight, store=store, slot=slot)
    indexed = await service.index(OWNER, file_id)
    assert indexed["chunk_max_bytes"] == 1536 and preflight.sizes == [2048, 1536]
    [plan] = encoder.plans
    calls = []
    build = service._make_view

    def recording(owner, row, max_bytes=2048, *, sandboxed=True):
        calls.append((max_bytes, sandboxed))
        return build(owner, row, max_bytes, sandboxed=sandboxed)

    service._make_view = recording
    retrieval = retrieval_for(service, [hit(plan, 1)])
    # Cached text: the slot-free branch rebuilds the chunks.
    [found] = await search(retrieval)
    assert found["chunk_id"] == plan.points[1].chunk_id and calls == [(1536, False)]
    # Evicted text: the cache miss takes the slot and extracts again at the same size.
    service._texts.clear()
    calls.clear()
    [found] = await search(retrieval)
    assert found["chunk_id"] == plan.points[1].chunk_id
    assert calls == [(1536, False), (1536, True)] and not slot.locked()
    await service.close()


def test_main_passes_the_token_preflight():
    """The app wires the real preflight; without it the ladder never steps down."""
    tree = ast.parse((ROOT / "apps/harness/main.py").read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", getattr(node.func, "attr", None))
        == "HarnessIndexService"
    ]
    assert calls
    for call in calls:
        keyword = next(kw for kw in call.keywords if kw.arg == "preflight")
        assert getattr(keyword.value, "id", None) == "preflight_plan_async"


# Dense Vietnamese text with numbers: about 0.3 Qwen tokens per UTF-8 byte, so a 2048-byte
# chunk is over 512 tokens and a 1536-byte chunk is under (measured 2026-12-10: max 480).
DENSE_VIETNAMESE = (
    "Theo quy định hiện hành, người lao động được hưởng chế độ bảo hiểm xã hội, bảo hiểm y tế "
    "và bảo hiểm thất nghiệp; doanh nghiệp phải đóng đầy đủ, đúng hạn cho cơ quan bảo hiểm. "
    "Mã số thuế 0312345678-001, tài khoản 1903 2468 1357 9, hạn chót 15/07/2026. "
) * 30


def real_preflight_ready():
    from src.infrastructure.qwen_embedding import model_artifacts_present

    return shutil.which("uv") is not None and model_artifacts_present(SELECTION)


@pytest.mark.asyncio
async def test_real_preflight_steps_dense_vietnamese_down_to_1536(tmp_path):
    if os.environ.get("LOCAL_ASSISTANT_EMBEDDING_COMPARE_LIVE") != "1":
        pytest.skip("explicit offline Qwen tokenizer integration flag not configured")
    if not real_preflight_ready():
        pytest.skip("pinned Qwen artifacts or uv are not present")
    counted = []

    async def preflight(plan):
        counted.append(await qwen_token_preflight.preflight_plan_async(plan))
        return counted[-1]

    service, encoder, _ = service_for(tmp_path, DENSE_VIETNAMESE.encode(), preflight)
    row = await service.index(OWNER, FILE)
    assert row["state"] == "active" and row["chunk_max_bytes"] == 1536
    [counts] = counted
    assert len(counts) == len(encoder.plans[0].points)
    assert all(1 <= count <= 512 for count in counts)
    await service.close()
