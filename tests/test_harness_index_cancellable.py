"""ADR-209 §10.1: cancellable indexing and the queued/deferred/failed journal states."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from src.application.services.harness_index import (
    HarnessIndexError,
    HarnessIndexService,
)
from src.infrastructure.artifact_store import ArtifactStore

OWNER = UUID("00000000-0000-0000-0000-000000000001")
ROOT = Path(__file__).resolve().parents[1]
SELECTION = json.loads((ROOT / "configs/embedding-selected.json").read_text())


class Vectors:
    def __init__(self):
        self.calls = []

    async def upsert(self, plan, batch):
        self.calls.append("upsert")

    async def activate(self, plan, batch):
        self.calls.append("activate")
        return [point.point_id for point in plan.points]


class GatedEncoder:
    """Blocks every embedding until ``gate`` is set; records the start."""

    def __init__(self):
        self.started = asyncio.Event()
        self.gate = asyncio.Event()

    async def encode(self, plan):
        self.started.set()
        await self.gate.wait()
        return SimpleNamespace(model_fingerprint=plan.model_fingerprint)


def service_for(tmp_path):
    store = ArtifactStore(tmp_path / "state")
    vectors, encoder = Vectors(), GatedEncoder()
    service = HarnessIndexService(
        store,
        tmp_path / "index",
        selection=SELECTION,
        encoder=encoder,
        vectors=vectors,
        namespace_id=OWNER,
    )
    row = store.put(OWNER, b"alpha beta gamma\n", name="notes.txt", kind="files")
    return service, encoder, vectors, UUID(str(row["id"]))


@pytest.mark.asyncio
async def test_cancellable_index_stops_the_embedding(tmp_path):
    service, encoder, vectors, file_id = service_for(tmp_path)
    task = asyncio.create_task(service.index(OWNER, file_id, cancellable=True))
    await encoder.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    row = await service.get_status(OWNER, file_id)
    assert row["state"] == "cancelled"
    assert vectors.calls == []
    assert service._tasks == {}
    await service.close()


@pytest.mark.asyncio
async def test_default_index_still_waits_for_the_embedding(tmp_path):
    service, encoder, vectors, file_id = service_for(tmp_path)
    task = asyncio.create_task(service.index(OWNER, file_id))
    await encoder.started.wait()
    task.cancel()
    await asyncio.sleep(0.01)
    # The shielded job keeps running; the cancelled caller waits for it.
    assert not task.done()
    encoder.gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    row = await service.get_status(OWNER, file_id)
    assert row["state"] == "active"
    assert vectors.calls == ["upsert", "activate"]
    await service.close()


@pytest.mark.asyncio
async def test_cancellable_index_completes_normally(tmp_path):
    service, encoder, _, file_id = service_for(tmp_path)
    encoder.gate.set()
    row = await service.index(OWNER, file_id, cancellable=True)
    assert row["state"] == "active"
    await service.close()


@pytest.mark.asyncio
async def test_mark_states_and_status_counts(tmp_path):
    service, encoder, _, file_id = service_for(tmp_path)
    other = UUID(int=7)
    assert await service.mark_queued(OWNER, file_id) == "queued"
    assert await service.mark_queued(OWNER, file_id) == "queued"
    assert await service.mark_queued(OWNER, other) == "queued"
    assert await service.mark_deferred(OWNER, other) == "deferred"
    status = service.status(OWNER)
    assert (status["queued"], status["deferred"], status["pending"]) == (1, 1, 1)
    # A deferred row can be queued again; a failed refusal records its code only.
    assert await service.mark_queued(OWNER, other) == "queued"
    assert await service.mark_failed(OWNER, other, "file_not_found") == "failed"
    row = await service.get_status(OWNER, other)
    assert (row["state"], row["error"]) == ("failed", "file_not_found")
    # An active row is never hidden by a later queue mark.
    encoder.gate.set()
    await service.index(OWNER, file_id, cancellable=True)
    assert await service.mark_queued(OWNER, file_id) == "active"
    assert await service.mark_deferred(OWNER, file_id) == "active"
    assert service.status(UUID(int=99))["queued"] == 0
    await service.close()


@pytest.mark.asyncio
async def test_mark_refuses_non_uuid(tmp_path):
    service, *_ = service_for(tmp_path)
    with pytest.raises(HarnessIndexError):
        await service.mark_queued(str(OWNER), UUID(int=1))
    await service.close()


@pytest.mark.asyncio
async def test_a_restart_turns_unfinished_rows_into_deferred(tmp_path):
    """Rows left queued or indexing by the last process are deferred, so the owner can press Index."""
    service, encoder, _, file_id = service_for(tmp_path)
    queued, indexing, failed = UUID(int=7), UUID(int=8), UUID(int=9)
    await service.mark_queued(OWNER, queued)
    await service.journal.put(
        {
            "key": f"{OWNER}:{indexing}",
            "owner_id": str(OWNER),
            "file_id": str(indexing),
            "state": "indexing",
        },
        replace=True,
    )
    await service.mark_failed(OWNER, failed, "file_not_found")
    encoder.gate.set()
    await service.index(OWNER, file_id, cancellable=True)
    await service.close()
    restarted = HarnessIndexService(
        service.store,
        tmp_path / "index",
        selection=SELECTION,
        encoder=GatedEncoder(),
        vectors=Vectors(),
        namespace_id=OWNER,
    )
    states = {
        key: (await restarted.get_status(OWNER, key))["state"]
        for key in (queued, indexing, failed, file_id)
    }
    assert states == {
        queued: "deferred",
        indexing: "deferred",
        failed: "failed",
        file_id: "active",
    }
    assert restarted.status(OWNER)["queued"] == 0
    assert restarted.active_ids(OWNER, (queued, file_id, failed, UUID(int=99))) == (
        file_id,
    )
    await restarted.close()
