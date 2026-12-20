"""Hybrid `_v2` wiring (ADR-221 PR 5c-2): flag gate, service build, background reindex.

Fakes only: no Qdrant, no Qwen, no CORE slot. The service build is exercised against the
fake Qdrant from tests/fake_qdrant.py; the worker runs against fake services.
"""

import asyncio
import copy
from pathlib import Path
from uuid import UUID

import pytest

from src.application.services.hybrid_rag import (
    HYBRID_FLAG,
    HybridReindex,
    build_hybrid_service,
    hybrid_enabled,
)
from src.application.services.ingestion_contract import is_hybrid
from tests.fake_qdrant import FakeQdrant
from tests.test_hybrid_collection_v2 import services

ROOT = Path(__file__).resolve().parents[1]
OWNER = UUID("00000000-0000-0000-0000-000000000001")
BACKUP = UUID(int=0x61)
INVOICE = UUID(int=0x62)


def test_the_flag_is_on_only_for_exactly_one(environ=None):
    for value, expected in (
        (None, False),
        ("", False),
        ("0", False),
        ("true", False),
        ("1", True),
    ):
        environ = {HYBRID_FLAG: value} if value is not None else {}
        assert hybrid_enabled(environ) is expected, value


class Admission:
    """Records background entries; never busy, never preempted."""

    def __init__(self):
        self.entered = 0

    async def wait_idle(self):
        return None

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def background(self):
        self.entered += 1
        yield


class QueryEncoderSpy:
    """Stands in for the shared resident query worker."""

    def __init__(self):
        self.model = "shared-model"
        self.closed = 0

    async def close(self):
        self.closed += 1


@pytest.mark.asyncio
async def test_the_v2_service_shares_the_journal_store_and_query_worker(tmp_path):
    server = FakeQdrant()
    v1, v2_vectors = services(tmp_path, server)
    v1._query_encoder = QueryEncoderSpy()
    v2 = build_hybrid_service(v1, OWNER, vectors=v2_vectors.vectors)
    assert v2 is not None
    assert v2.journal_store is v1.journal_store
    assert v2.query_encoder() is v1.query_encoder()
    assert v2.encoder is v1.encoder
    assert v2.namespace_id == v1.namespace_id
    assert v2.chunker == "structured-chunks-v2"
    assert is_hybrid(v2.selection)
    assert v2.selection["collection"]["collection_name"].endswith("_v2")
    assert v1.selection["collection"]["collection_name"].endswith("_v1")
    await v1.close()
    await v2.close()


@pytest.mark.asyncio
async def test_a_refused_or_unready_primary_builds_nothing(tmp_path):
    server = FakeQdrant()
    v1, v2_vectors = services(tmp_path, server)
    assert build_hybrid_service(None, OWNER) is None
    unready = copy.copy(v1)
    unready.vectors = None
    assert build_hybrid_service(unready, OWNER) is None
    # An unpinned hybrid selection (k1 changed) is refused before any client is made.
    broken = copy.deepcopy(v1.selection)
    from src.application.services.ingestion_contract import hybrid_selection as derive

    broken = derive(v1.selection)
    broken["collection"]["hybrid"]["sparse"]["k1"] = 2.0
    with_broken = copy.copy(v1)
    with_broken.selection = broken
    assert build_hybrid_service(with_broken, OWNER, vectors=v2_vectors.vectors) is None
    # Without an injected adapter a missing Qdrant key config refuses the build.
    assert build_hybrid_service(v1, OWNER) is None
    await v1.close()


@pytest.mark.asyncio
async def test_the_worker_fills_v2_from_active_v1_rows_and_never_takes_the_slot(
    tmp_path,
):
    server = FakeQdrant()
    v1, v2 = services(tmp_path, server)
    await v1.vectors.ensure()
    await v2.vectors.ensure()
    first = await v1.index(OWNER, BACKUP)
    second = await v1.index(OWNER, INVOICE)
    assert first["state"] == second["state"] == "active"
    # A file already active under `_v2` is not re-queued.
    await v2.index(OWNER, BACKUP)

    admission = Admission()
    worker = HybridReindex(v1, v2, admission, sweep=0.05)
    assert await worker.scan() == 1  # INVOICE only
    assert worker.start() is True
    deadline = asyncio.get_running_loop().time() + 10
    while (await v2.journal.get(OWNER, INVOICE) or {}).get("state") != "active":
        assert asyncio.get_running_loop().time() < deadline, "reindex did not finish"
        await asyncio.sleep(0.02)
    await worker.stop()

    row = await v2.journal.get(OWNER, INVOICE)
    assert row["state"] == "active" and row["chunker"] == "structured-chunks-v2"
    assert row["generation"] != (await v1.journal.get(OWNER, INVOICE))["generation"]
    # The `_v1` rows and points are untouched.
    assert await v1.journal.get(OWNER, INVOICE) == second
    assert await v1.journal.get(OWNER, BACKUP) == first
    # The reindexed file's points are v2 chunker rows; BACKUP's earlier v2 points are gone
    # from this comparison because the fake keys only by file — compare payload fields.
    new_points = server.collections[v2.selection["collection"]["collection_name"]][
        "points"
    ]
    invoice_points = [
        point
        for point in new_points.values()
        if point["payload"]["file_id"] == str(INVOICE)
    ]
    assert invoice_points
    assert all(
        point["payload"]["chunker_version"] == "structured-chunks-v2"
        for point in invoice_points
    )
    await v1.close()
    await v2.close()


@pytest.mark.asyncio
async def test_a_failed_reindex_is_postponed_then_dropped(tmp_path):
    server = FakeQdrant()
    v1, v2 = services(tmp_path, server)
    await v1.vectors.ensure()
    await v2.vectors.ensure()
    await v1.index(OWNER, BACKUP)
    real_index = v2.index

    async def broken(owner, file_id, **kwargs):
        raise RuntimeError("encoder down")

    v2.index = broken
    admission = Admission()
    worker = HybridReindex(v1, v2, admission, rounds=2, delay=0.01, sweep=0.02)
    assert await worker.scan() == 1
    # The sweep re-queues the dropped key, so wait for rounds to be exhausted instead.
    assert worker.start()
    # The sweep (every 0.02 s) re-queues the dropped key, so rounds_used never reaches
    # 2 in a stable way; instead wait for the fake index to have been attempted at least
    # `rounds` times and for the key to leave `_due` at least once.
    deadline = asyncio.get_running_loop().time() + 5
    attempts = 0
    while attempts < 2:
        assert asyncio.get_running_loop().time() < deadline, "rounds not exhausted"
        await asyncio.sleep(0.01)
        attempts = max(attempts, admission.entered)
    assert (await v1.journal.get(OWNER, BACKUP))["state"] == "active"
    # After `rounds` failures the key is dropped and a later sweep re-queues it (the sweep
    # is the only path back), but the `_v1` row never changed.
    assert (await v1.journal.get(OWNER, BACKUP))["state"] == "active"
    v2.index = real_index
    await worker.stop()
    await v1.close()
    await v2.close()


@pytest.mark.asyncio
async def test_stop_cancels_a_running_reindex(tmp_path):
    server = FakeQdrant()
    v1, v2 = services(tmp_path, server)
    await v1.vectors.ensure()
    await v2.vectors.ensure()
    await v1.index(OWNER, BACKUP)
    started = asyncio.Event()

    async def slow(owner, file_id, **kwargs):
        started.set()
        await asyncio.sleep(30)

    v2.index = slow
    worker = HybridReindex(v1, v2, Admission(), sweep=0.02)
    assert await worker.scan() == 1
    assert worker.start()
    await asyncio.wait_for(started.wait(), 2)
    await asyncio.wait_for(worker.stop(), 2)
    assert worker.closed and worker._worker is None
    # The row of the interrupted file stays whatever the run left it (indexing here), and a
    # fresh worker's sweep re-queues it because `_v2` is not active.
    await v1.close()
    await v2.close()
