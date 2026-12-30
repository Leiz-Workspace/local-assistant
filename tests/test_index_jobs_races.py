"""ADR-221 §4.3 (PR 2) review fixes: scope lock-out, turn-first start, eviction order, joins."""

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from apps.harness.index_jobs import RETRY, SCOPE, UPLOAD, IndexJobs, _IndexJob
from apps.harness.service import PreemptibleAdmission
from src.application.services.harness_index import (
    HarnessIndexError,
    HarnessIndexService,
)
from src.infrastructure.artifact_store import ArtifactStore
from tests.test_index_jobs_retry import FakeIndex, jobs_for, messages, settle

OWNER = UUID("00000000-0000-0000-0000-00000000000a")
OTHER = UUID("00000000-0000-0000-0000-00000000000b")
ROOT = Path(__file__).resolve().parents[1]
SELECTION = json.loads((ROOT / "configs/embedding-selected.json").read_text())


def fid(number):
    return UUID(int=0x3000 + number)


# --- 1. a scope job that ends without an active index never locks its file out ----------


@pytest.mark.asyncio
async def test_a_dropped_stale_project_file_is_queued_again_by_a_later_turn(caplog):
    caplog.set_level(logging.INFO)
    admission = PreemptibleAdmission()
    index = FakeIndex()
    index.states[(OWNER, fid(1))] = "stale"
    jobs = jobs_for(index, admission, queue_per_owner=2)
    try:
        await admission.acquire()
        assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 1
        # Two uploads overflow the owner's bound: the project job goes first.
        await jobs.enqueue(OWNER, fid(2))
        await jobs.enqueue(OWNER, fid(3))
        assert {job.file_id for job in jobs._queue} == {fid(2), fid(3)}
        # The stale row is active in the journal: not deferred, no retry, key released.
        assert index.states[(OWNER, fid(1))] == "stale"
        assert jobs.retrying() == 0
        assert (OWNER, fid(1)) not in jobs._scoped
        admission.release()
        await settle(lambda: jobs.queued() == 0 and jobs._running is None)
        assert (OWNER, fid(1)) not in index.calls
        # The next turn queues it again and it is re-indexed.
        assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 1
        await settle(lambda: index.states.get((OWNER, fid(1))) == "active")
    finally:
        if admission.locked():
            admission.release()
        await jobs.close()
    lines = messages(caplog)
    # The audit says what the row is, never "deferred" for a row that was kept.
    assert (
        f"index_job_dropped owner_id={OWNER} file_id={fid(1)} attempt=0 state=active"
        in lines
    )
    assert not any("state=deferred" in line and str(fid(1)) in line for line in lines)


@pytest.mark.asyncio
async def test_a_stale_project_file_preempted_in_planning_is_queued_again(caplog):
    caplog.set_level(logging.INFO)
    started = asyncio.Event()

    async def plan_slowly(owner, file_id, call):
        # Preempted before index() writes its queued row: the journal row stays active.
        started.set()
        await asyncio.Event().wait()

    admission = PreemptibleAdmission()
    index = FakeIndex(plan_slowly)
    index.states[(OWNER, fid(1))] = "stale"
    jobs = jobs_for(index, admission, attempts=3)
    try:
        assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 1
        for _ in range(3):
            await settle(started.is_set)
            started.clear()
            async with asyncio.timeout(1):
                await admission.acquire()
            admission.release()
        await settle(lambda: jobs.queued() == 0 and jobs._running is None)
        assert len(index.calls) == 3
        assert index.states[(OWNER, fid(1))] == "stale"
        assert jobs.retrying() == 0 and (OWNER, fid(1)) not in jobs._scoped
        index.behaviour = None
        assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 1
        await settle(lambda: index.states.get((OWNER, fid(1))) == "active")
    finally:
        await jobs.close()
    lines = messages(caplog)
    assert (
        f"index_job_preempted owner_id={OWNER} file_id={fid(1)} attempt=3 state=active"
        in lines
    )
    assert not any(line.startswith("index_job_deferred") for line in lines)


@pytest.mark.asyncio
async def test_an_unindexed_project_file_left_deferred_still_retries():
    """A scope job whose row the mark did defer keeps the normal retry path."""
    admission = PreemptibleAdmission()
    index = FakeIndex()
    jobs = jobs_for(index, admission, queue_per_owner=1)
    try:
        await admission.acquire()
        assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 1
        await jobs.enqueue(OWNER, fid(2))
        assert index.states[(OWNER, fid(1))] == "deferred"
        assert jobs.retrying(OWNER) == 1
        assert (OWNER, fid(1)) not in jobs._scoped
        admission.release()
        await settle(lambda: index.states.get((OWNER, fid(1))) == "active")
    finally:
        if admission.locked():
            admission.release()
        await jobs.close()


@pytest.mark.asyncio
async def test_a_refused_scope_admission_does_not_lock_the_file_out():
    index = FakeIndex()
    real = index.mark_queued
    refuse = True

    async def flaky(owner, file_id):
        if refuse:
            raise HarnessIndexError("index_journal_unavailable", 503)
        return await real(owner, file_id)

    index.mark_queued = flaky
    jobs = jobs_for(index)
    try:
        assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 0
        assert jobs._scoped == set() and jobs._scope_rounds == {}
        refuse = False
        assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 1
        await settle(lambda: index.states.get((OWNER, fid(1))) == "active")
    finally:
        await jobs.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["status", "mark"])
async def test_a_turn_cancelled_inside_enqueue_scope_does_not_lock_the_file_out(where):
    index = FakeIndex()
    gate = asyncio.Event()
    entered = asyncio.Event()
    target = "get_status" if where == "status" else "mark_queued"
    real = getattr(index, target)

    async def blocked(owner, file_id):
        entered.set()
        await gate.wait()
        return await real(owner, file_id)

    setattr(index, target, blocked)
    jobs = jobs_for(index)
    try:
        turn = asyncio.create_task(jobs.enqueue_scope(OWNER, [fid(1)]))
        await settle(entered.is_set)
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
        assert jobs._scoped == set() and jobs.queued() == 0
        setattr(index, target, real)
        assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 1
        await settle(lambda: index.states.get((OWNER, fid(1))) == "active")
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_a_failed_scope_job_with_a_final_code_is_not_retried_or_requeued():
    async def final(owner, file_id, call):
        raise HarnessIndexError("index_type_unsupported", 415)

    index = FakeIndex(final)
    jobs = jobs_for(index)
    try:
        assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 1
        await settle(lambda: len(index.calls) == 1 and jobs._running is None)
        assert index.states[(OWNER, fid(1))] == "failed"
        assert jobs.retrying() == 0 and (OWNER, fid(1)) not in jobs._scoped
        # A failed row is not a scope state: later turns leave it to the owner.
        assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 0
    finally:
        await jobs.close()


# --- 2. the turn that names a project file takes the CORE slot first ----------------------


@pytest.mark.asyncio
async def test_a_scope_job_waits_busy_delay_so_the_turn_acquires_first(caplog):
    """The /chat/stream gap: the response starts (several loop turns) before acquire()."""
    caplog.set_level(logging.INFO)
    admission = PreemptibleAdmission()
    index = FakeIndex()
    jobs = jobs_for(index, admission, busy_delay=0.2)
    try:
        assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 1
        for _ in range(5):
            await asyncio.sleep(0)
        await asyncio.sleep(0.02)
        async with asyncio.timeout(1):
            await admission.acquire()
        assert index.calls == []
        await asyncio.sleep(0.3)
        assert index.calls == []  # the turn still holds the slot
        admission.release()
        await settle(lambda: index.states.get((OWNER, fid(1))) == "active")
    finally:
        if admission.locked():
            admission.release()
        await jobs.close()
    lines = messages(caplog)
    assert not any(line.startswith("index_job_preempted") for line in lines)
    assert sum(line.startswith("index_job_started") for line in lines) == 1


@pytest.mark.asyncio
async def test_an_upload_still_starts_without_the_scope_delay():
    index = FakeIndex()
    jobs = jobs_for(index, busy_delay=5.0)
    try:
        await jobs.enqueue(OWNER, fid(1))
        await settle(lambda: index.states.get((OWNER, fid(1))) == "active", 1.0)
    finally:
        await jobs.close()


def test_chat_stream_queues_project_files_only_after_it_holds_the_slot():
    import inspect

    from apps.harness import routes

    source = inspect.getsource(routes.chat_stream)
    events = source.index("async def events():")
    # The slot is taken by the frames that tell the waiting client its place (ADR-203 §51).
    acquire = source.index("slot_frames(request, service.admission")
    queued = source.index("await queue_project_index(request, owner, body)")
    assert events < acquire < queued
    assert source.index("acquired = True") < queued


# --- 3. overflow evicts project and retry jobs before uploads -----------------------------


@pytest.mark.asyncio
async def test_overflow_evicts_project_jobs_before_uploads():
    """10 uploads, a 32-file project turn fills the bound, then one more upload."""
    admission = PreemptibleAdmission()
    index = FakeIndex()
    jobs = jobs_for(index, admission, queue_per_owner=16, queue_total=64)
    try:
        await admission.acquire()
        for number in range(1, 11):
            await jobs.enqueue(OWNER, fid(number))
        assert await jobs.enqueue_scope(OWNER, [fid(100 + n) for n in range(32)]) == 6
        assert jobs.queued(OWNER) == 16
        await jobs.enqueue(OWNER, fid(11))
        uploads = [job.file_id for job in jobs._queue if job.origin == UPLOAD]
        assert uploads == [fid(n) for n in range(1, 12)]
        # The newest project job went; no upload was deferred.
        assert index.states[(OWNER, fid(105))] == "deferred"
        assert all(index.states[(OWNER, fid(n))] == "queued" for n in range(1, 12))
        assert [job.file_id for job in jobs._queue if job.origin == SCOPE] == [
            fid(100 + n) for n in range(5)
        ]
    finally:
        admission.release()
        await jobs.close()


@pytest.mark.asyncio
async def test_overflow_evicts_retry_jobs_before_uploads_and_oldest_upload_last():
    admission = PreemptibleAdmission()
    index = FakeIndex()
    jobs = jobs_for(index, admission, queue_per_owner=3, queue_total=64)
    try:
        await admission.acquire()
        await jobs.enqueue(OWNER, fid(1))
        jobs._queue.append(_IndexJob(OWNER, fid(2), origin=RETRY))
        index.states[(OWNER, fid(2))] = "queued"
        await jobs.enqueue(OWNER, fid(3))
        await jobs.enqueue(OWNER, fid(4))
        assert [job.file_id for job in jobs._queue] == [fid(1), fid(3), fid(4)]
        assert index.states[(OWNER, fid(2))] == "deferred"
        # Only uploads left: the oldest one goes, as before.
        await jobs.enqueue(OWNER, fid(5))
        assert [job.file_id for job in jobs._queue] == [fid(3), fid(4), fid(5)]
        assert index.states[(OWNER, fid(1))] == "deferred"
    finally:
        admission.release()
        await jobs.close()


@pytest.mark.asyncio
async def test_total_overflow_evicts_another_owners_project_job_first():
    admission = PreemptibleAdmission()
    index = FakeIndex()
    jobs = jobs_for(index, admission, queue_per_owner=4, queue_total=3)
    try:
        await admission.acquire()
        await jobs.enqueue(OTHER, fid(1))
        assert await jobs.enqueue_scope(OTHER, [fid(2)]) == 1
        await jobs.enqueue(OWNER, fid(3))
        await jobs.enqueue(OWNER, fid(4))
        assert [(job.owner, job.file_id) for job in jobs._queue] == [
            (OTHER, fid(1)),
            (OWNER, fid(3)),
            (OWNER, fid(4)),
        ]
        assert index.states[(OTHER, fid(2))] == "deferred"
    finally:
        admission.release()
        await jobs.close()


@pytest.mark.asyncio
async def test_jobs_compare_by_identity():
    """Two jobs of one file are different queue entries (remove() takes the right one)."""
    first, second = _IndexJob(OWNER, fid(1)), _IndexJob(OWNER, fid(1))
    assert first != second and first == first


# --- 4. a second index of the same file joins the running embedding -----------------------


class Vectors:
    def __init__(self):
        self.calls = []

    async def upsert(self, plan, batch):
        self.calls.append("upsert")

    async def activate(self, plan, batch):
        self.calls.append("activate")
        return [point.point_id for point in plan.points]


class GatedEncoder:
    """Counts embeddings and blocks each one until ``gate`` is set."""

    def __init__(self):
        self.calls = 0
        self.started = asyncio.Event()
        self.gate = asyncio.Event()

    async def encode(self, plan):
        self.calls += 1
        self.started.set()
        await self.gate.wait()
        return SimpleNamespace(model_fingerprint=plan.model_fingerprint)


def service_for(tmp_path):
    store = ArtifactStore(tmp_path / "state")
    encoder, vectors = GatedEncoder(), Vectors()
    service = HarnessIndexService(
        store,
        tmp_path / "index",
        selection=SELECTION,
        encoder=encoder,
        vectors=vectors,
        namespace_id=OWNER,
    )
    row = store.put(OWNER, b"alpha beta gamma\n", name="notes.txt", kind="files")
    return service, encoder, UUID(str(row["id"]))


async def within(task, seconds=5.0):
    """The task's result; fails (never hangs) when a regression embeds a second time."""
    done, _ = await asyncio.wait({task}, timeout=seconds)
    assert done, "a second embedding started instead of joining the running one"
    return task.result()


def row_of(service, file_id):
    return service.journal._rows[f"{OWNER}:{file_id}"]


@pytest.mark.asyncio
async def test_a_manual_index_during_a_background_embedding_returns_its_row(tmp_path):
    service, encoder, file_id = service_for(tmp_path)
    background = asyncio.create_task(service.index(OWNER, file_id, cancellable=True))
    try:
        await encoder.started.wait()
        manual = await service.index(OWNER, file_id, wait=False)
        assert manual["state"] == "indexing"
        assert manual["job_id"] == row_of(service, file_id)["job_id"]
        encoder.gate.set()
        assert (await within(background))["state"] == "active"
        assert encoder.calls == 1
        assert service.active_ids(OWNER, (file_id,)) == (file_id,)
    finally:
        encoder.gate.set()
        await service.close()


@pytest.mark.asyncio
async def test_a_background_job_joins_a_manual_embedding_and_its_preemption_spares_it(
    tmp_path,
):
    """probe3: manual Thử lại runs, the worker's index() joins, a turn preempts the worker."""
    service, encoder, file_id = service_for(tmp_path)
    try:
        manual = await service.index(OWNER, file_id, wait=False)
        await encoder.started.wait()
        worker = asyncio.create_task(service.index(OWNER, file_id, cancellable=True))
        await asyncio.sleep(0.01)
        worker.cancel()  # a foreground turn preempts the background job
        with pytest.raises(asyncio.CancelledError):
            await worker
        # The manual embedding goes on and is not reported cancelled.
        assert row_of(service, file_id)["state"] == "indexing"
        encoder.gate.set()
        await settle(lambda: row_of(service, file_id)["state"] == "active")
        assert row_of(service, file_id)["job_id"] == manual["job_id"]
        assert encoder.calls == 1
        assert service.active_ids(OWNER, (file_id,)) == (file_id,)
        # A later job reuses the active points without a new embedding.
        again = await service.index(OWNER, file_id, cancellable=True)
        assert again["state"] == "active" and encoder.calls == 1
    finally:
        encoder.gate.set()
        await service.close()


@pytest.mark.asyncio
async def test_a_joining_call_gets_the_running_result_once(tmp_path):
    service, encoder, file_id = service_for(tmp_path)
    try:
        first = asyncio.create_task(service.index(OWNER, file_id))
        await encoder.started.wait()
        second = asyncio.create_task(service.index(OWNER, file_id))
        await asyncio.sleep(0.01)
        encoder.gate.set()
        one, two = await within(first), await within(second)
        assert one["state"] == two["state"] == "active"
        assert one["job_id"] == two["job_id"]
        assert encoder.calls == 1
        assert service._inflight == {}
    finally:
        encoder.gate.set()
        await service.close()


@pytest.mark.asyncio
async def test_a_joined_embedding_that_is_cancelled_returns_the_current_row(tmp_path):
    """A manual call that joined the worker's run gets the cancelled row, not an error."""
    service, encoder, file_id = service_for(tmp_path)
    try:
        worker = asyncio.create_task(service.index(OWNER, file_id, cancellable=True))
        await encoder.started.wait()
        joined = asyncio.create_task(service.index(OWNER, file_id))
        await asyncio.sleep(0.01)
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
        row = await within(joined)
        assert row["state"] == "cancelled"
        assert encoder.calls == 1
    finally:
        encoder.gate.set()
        await service.close()


@pytest.mark.asyncio
async def test_a_joined_embedding_that_fails_raises_its_error(tmp_path):
    service, encoder, file_id = service_for(tmp_path)

    async def broken(plan):
        encoder.started.set()
        await encoder.gate.wait()
        raise RuntimeError("encoder down")

    encoder.encode = broken
    try:
        first = asyncio.create_task(service.index(OWNER, file_id))
        await encoder.started.wait()
        second = asyncio.create_task(service.index(OWNER, file_id))
        await asyncio.sleep(0.01)
        encoder.gate.set()
        for task in (first, second):
            with pytest.raises(HarnessIndexError) as caught:
                await task
            assert caught.value.code == "index_failed"
        assert row_of(service, file_id)["state"] == "failed"
    finally:
        encoder.gate.set()
        await service.close()


@pytest.mark.asyncio
async def test_a_superseded_run_never_overwrites_the_current_row(tmp_path):
    """The cancel and failure writes of a run carry its job_id; another job's row stays."""
    service, encoder, file_id = service_for(tmp_path)
    try:
        task = asyncio.create_task(service.index(OWNER, file_id, cancellable=True))
        await encoder.started.wait()
        current = dict(row_of(service, file_id))
        newer = {**current, "job_id": "newer-job", "state": "active"}
        await service.journal.put(newer, replace=True)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert row_of(service, file_id)["job_id"] == "newer-job"
        assert row_of(service, file_id)["state"] == "active"
    finally:
        encoder.gate.set()
        await service.close()


@pytest.mark.asyncio
async def test_journal_put_with_a_job_id(tmp_path):
    service, _, _ = service_for(tmp_path)
    journal = service.journal
    row = {"key": "k", "generation": "g", "job_id": "a", "state": "queued"}
    assert await journal.put(row, replace=True)
    # Same job: written. Another job: refused. No row yet: written.
    assert await journal.put({**row, "state": "indexing"}, job_id="a")
    assert not await journal.put({**row, "state": "cancelled"}, job_id="b")
    assert journal._rows["k"]["state"] == "indexing"
    assert await journal.put({**row, "key": "fresh"}, job_id="z")
    await service.close()


@pytest.mark.asyncio
async def test_close_cancels_a_running_embedding_and_clears_inflight(tmp_path):
    service, encoder, file_id = service_for(tmp_path)
    manual = await service.index(OWNER, file_id, wait=False)
    await encoder.started.wait()
    assert set(service._inflight) == {f"{OWNER}:{file_id}"}
    await service.close()
    assert service._inflight == {}
    assert row_of(service, file_id)["state"] == "cancelled"
    assert row_of(service, file_id)["job_id"] == manual["job_id"]


@pytest.mark.asyncio
async def test_index_jobs_with_the_real_service_embed_a_retried_file_once(tmp_path):
    """probe2: a manual Thử lại while the worker embeds the same file starts no second run."""
    service, encoder, file_id = service_for(tmp_path)
    jobs = IndexJobs(
        service,
        PreemptibleAdmission(),
        environ={"ASSISTANT_RAG_AUTO_INDEX": "1"},
        busy_delay=0.01,
        sweep_seconds=60.0,
    )
    try:
        await jobs.enqueue(OWNER, file_id)
        await encoder.started.wait()
        manual = await service.index(OWNER, file_id, wait=False)
        assert manual["state"] == "indexing"
        encoder.gate.set()
        await settle(lambda: service.active_ids(OWNER, (file_id,)) == (file_id,))
        await settle(lambda: jobs._running is None)
        assert encoder.calls == 1
    finally:
        await jobs.close()
        await service.close()
