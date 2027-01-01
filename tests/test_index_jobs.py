"""ADR-209 §10.1: background indexing of kept uploads, preemptible by foreground admission."""

import asyncio
import logging
from uuid import UUID

import pytest

from apps.harness.index_jobs import IndexJobs, auto_index_enabled
from apps.harness.service import PreemptibleAdmission
from src.application.services.harness_index import HarnessIndexError

OWNER = UUID("00000000-0000-0000-0000-00000000000a")
OTHER = UUID("00000000-0000-0000-0000-00000000000b")


def fid(number):
    return UUID(int=0x1000 + number)


class FakeIndex:
    """Records marks and index calls; ``behaviour`` decides what one index call does."""

    def __init__(self, behaviour=None, ready=True):
        self.ready = ready
        self.behaviour = behaviour
        self.states = {}
        self.calls = []
        self.cancelled = []

    async def mark_queued(self, owner, file_id):
        state = self.states.get((owner, file_id))
        if state in {"queued", "indexing", "active"}:
            return state
        self.states[(owner, file_id)] = "queued"
        return "queued"

    async def mark_deferred(self, owner, file_id):
        self.states[(owner, file_id)] = "deferred"
        return "deferred"

    async def mark_failed(self, owner, file_id, code):
        self.states[(owner, file_id)] = f"failed:{code}"
        return "failed"

    async def index(self, owner, file_id, *, wait=True, cancellable=False):
        assert wait is True and cancellable is True
        self.calls.append((owner, file_id))
        try:
            if self.behaviour is not None:
                await self.behaviour(owner, file_id, len(self.calls))
        except asyncio.CancelledError:
            self.cancelled.append(file_id)
            self.states[(owner, file_id)] = "cancelled"
            raise
        self.states[(owner, file_id)] = "active"
        return {"state": "active"}


def jobs_for(index, admission=None, **options):
    options.setdefault("environ", {"ASSISTANT_RAG_AUTO_INDEX": "1"})
    return IndexJobs(index, admission or PreemptibleAdmission(), **options)


async def settle(jobs, condition, seconds=2.0):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.005)


@pytest.mark.parametrize(
    ("environ", "expected"),
    [({"ASSISTANT_RAG_AUTO_INDEX": "1"}, True)]
    + [({"ASSISTANT_RAG_AUTO_INDEX": value}, False) for value in ("0", "", "yes")]
    + [({}, False)],
    ids=["one", "zero", "empty", "yes", "unset"],
)
def test_flag(environ, expected):
    assert auto_index_enabled(environ) is expected


@pytest.mark.asyncio
async def test_indexes_a_queued_file_and_logs_ids_only(caplog):
    caplog.set_level(logging.INFO)
    index = FakeIndex()
    jobs = jobs_for(index)
    try:
        assert await jobs.enqueue(OWNER, fid(1)) == "queued"
        await settle(jobs, lambda: index.states.get((OWNER, fid(1))) == "active")
    finally:
        await jobs.close()
    lines = [
        r.getMessage() for r in caplog.records if r.name == "apps.harness.index_jobs"
    ]
    assert any(line.startswith("index_job_queued") for line in lines)
    assert any(
        "index_job_finished" in line and "state=active" in line for line in lines
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["flag-off", "not-ready", "closed", "bad-id"])
async def test_enqueue_no_op(case):
    index = FakeIndex(ready=case != "not-ready")
    environ = {"ASSISTANT_RAG_AUTO_INDEX": "0" if case == "flag-off" else "1"}
    jobs = jobs_for(index, environ=environ)
    if case == "closed":
        await jobs.close()
    file_id = "not-a-uuid" if case == "bad-id" else fid(1)
    assert await jobs.enqueue(OWNER, file_id) is None
    assert index.states == {} and index.calls == []
    await jobs.close()


@pytest.mark.asyncio
async def test_none_index_service_is_inert():
    jobs = jobs_for(None)
    assert await jobs.enqueue(OWNER, fid(1)) is None
    await jobs.close()


@pytest.mark.asyncio
async def test_dedupe_and_queue_bounds():
    admission = PreemptibleAdmission()
    await admission.acquire()  # hold the slot: nothing runs while we fill the queue
    index = FakeIndex()
    jobs = jobs_for(index, admission, queue_per_owner=2, queue_total=3)
    try:
        assert await jobs.enqueue(OWNER, fid(1)) == "queued"
        assert await jobs.enqueue(OWNER, fid(1)) == "queued"
        assert jobs.queued() == 1
        await jobs.enqueue(OWNER, fid(2))
        await jobs.enqueue(OWNER, fid(3))
        # Per-owner bound: the oldest of this owner is dropped and deferred.
        assert jobs.queued(OWNER) == 2
        assert index.states[(OWNER, fid(1))] == "deferred"
        await jobs.enqueue(OTHER, fid(4))
        await jobs.enqueue(OTHER, fid(5))
        # Total bound: the oldest overall goes.
        assert jobs.queued() == 3
        assert index.states[(OWNER, fid(2))] == "deferred"
        assert index.calls == []
    finally:
        admission.release()
        await jobs.close()


@pytest.mark.asyncio
async def test_active_file_is_not_requeued():
    index = FakeIndex()
    index.states[(OWNER, fid(1))] = "active"
    jobs = jobs_for(index)
    assert await jobs.enqueue(OWNER, fid(1)) is None
    assert jobs.queued() == 0
    await jobs.close()


@pytest.mark.asyncio
async def test_foreground_preempts_then_requeues_then_defers():
    started = asyncio.Event()

    async def block(owner, file_id, call):
        started.set()
        await asyncio.Event().wait()

    admission = PreemptibleAdmission()
    index = FakeIndex(block)
    jobs = jobs_for(index, admission, attempts=2)
    try:
        await jobs.enqueue(OWNER, fid(1))
        for attempt in (1, 2):
            await settle(jobs, started.is_set)
            started.clear()
            # A foreground request takes the slot at once and cancels the job.
            async with asyncio.timeout(1):
                await admission.acquire()
            assert len(index.cancelled) == attempt
            admission.release()
        await settle(jobs, lambda: index.states.get((OWNER, fid(1))) == "deferred")
        assert len(index.calls) == 2
        assert jobs.queued() == 0
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_memory_jobs_go_first():
    class Memory:
        busy = True

        def pending(self):
            return self.busy

    memory = Memory()
    index = FakeIndex()
    jobs = jobs_for(index, memory_jobs=memory, memory_poll=0.01)
    try:
        await jobs.enqueue(OWNER, fid(1))
        await asyncio.sleep(0.08)
        assert index.calls == []
        memory.busy = False
        await settle(jobs, lambda: index.calls)
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_index_jobs_take_turns_with_other_background_work():
    order = []

    async def note(owner, file_id, call):
        order.append("index")

    async def other():
        await admission.wait_turn("pages")
        async with admission.background():
            order.append("pages")

    admission = PreemptibleAdmission()
    await admission.acquire()
    jobs = jobs_for(FakeIndex(note), admission)
    try:
        for number in range(2):
            await jobs.enqueue(OWNER, fid(number))
        await settle(jobs, lambda: ["index"] in admission._waiting)
        tasks = [asyncio.create_task(other()) for _ in range(2)]
        await settle(jobs, lambda: admission._waiting.count(["pages"]) == 2)
        admission.release()
        await settle(jobs, lambda: len(order) == 4)
        await asyncio.gather(*tasks)
        assert order == ["index", "pages", "index", "pages"]
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_yielding_to_a_memory_job_does_not_cost_an_index_job_its_turn():
    class Memory:
        busy = True

        def pending(self):
            return self.busy

    admission, memory, index = PreemptibleAdmission(), Memory(), FakeIndex()
    jobs = jobs_for(index, admission, memory_jobs=memory, memory_poll=0.01)
    try:
        await jobs.enqueue(OWNER, fid(1))
        await asyncio.sleep(0.05)
        assert index.calls == [] and admission._served == {}
        memory.busy = False
        await settle(jobs, lambda: index.calls)
        assert list(admission._served) == ["index"]
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_extraction_slot_busy_retries_later():
    async def busy_once(owner, file_id, call):
        if call == 1:
            raise HarnessIndexError("index_busy", 429)

    index = FakeIndex(busy_once)
    jobs = jobs_for(index, busy_delay=0.02)
    try:
        await jobs.enqueue(OWNER, fid(1))
        await settle(jobs, lambda: index.states.get((OWNER, fid(1))) == "active")
        assert len(index.calls) == 2
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_refusal_marks_failed_and_worker_continues():
    async def refuse(owner, file_id, call):
        if file_id == fid(1):
            raise HarnessIndexError("index_type_unsupported", 415)

    index = FakeIndex(refuse)
    jobs = jobs_for(index)
    try:
        await jobs.enqueue(OWNER, fid(1))
        await jobs.enqueue(OWNER, fid(2))
        await settle(jobs, lambda: index.states.get((OWNER, fid(2))) == "active")
        assert index.states[(OWNER, fid(1))] == "failed:index_type_unsupported"
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_unexpected_error_does_not_end_the_worker():
    async def crash(owner, file_id, call):
        if call == 1:
            raise RuntimeError("boom")

    index = FakeIndex(crash)
    jobs = jobs_for(index)
    try:
        await jobs.enqueue(OWNER, fid(1))
        await jobs.enqueue(OWNER, fid(2))
        await settle(jobs, lambda: index.states.get((OWNER, fid(2))) == "active")
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_job_bound_cancels_the_index():
    async def slow(owner, file_id, call):
        await asyncio.sleep(10)

    index = FakeIndex(slow)
    admission = PreemptibleAdmission()
    jobs = jobs_for(index, admission, job_seconds=0.05)
    try:
        await jobs.enqueue(OWNER, fid(1))
        await settle(jobs, lambda: index.cancelled)
        # The slot is free again after the bound.
        await settle(jobs, lambda: not admission.in_use())
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_close_cancels_and_joins_the_running_job():
    started = asyncio.Event()

    async def block(owner, file_id, call):
        started.set()
        await asyncio.Event().wait()

    admission = PreemptibleAdmission()
    index = FakeIndex(block)
    jobs = jobs_for(index, admission)
    await jobs.enqueue(OWNER, fid(1))
    await jobs.enqueue(OWNER, fid(2))
    await settle(jobs, started.is_set)
    await jobs.close()
    assert index.cancelled == [fid(1)]
    assert jobs.queued() == 0 and jobs._worker is None
    assert not admission.in_use()
    assert await jobs.enqueue(OWNER, fid(3)) is None


@pytest.mark.asyncio
async def test_a_memory_job_in_flight_is_not_starved_by_queued_index_jobs(tmp_path):
    """A memory extraction that arrives between index jobs runs before the rest of the queue."""
    from apps.harness.memory_jobs import MemoryJobs
    from src.application.services.harness_memory import HarnessMemoryStore
    from tests.test_memory_jobs import NOTHING, Service, turn

    order = []

    async def step(owner, file_id, call):
        await asyncio.sleep(0.03)
        order.append(("index", call))

    service = Service([NOTHING])
    plan = service.inference.plan

    async def recording_plan(*args, **options):
        order.append(("memory", len(order)))
        return await plan(*args, **options)

    service.inference.plan = recording_plan
    memory = MemoryJobs(
        service,
        HarnessMemoryStore(tmp_path / "state"),
        quiet_seconds=0.05,
        summary_delay=60,
        summary_min_interval=0,
    )
    index = FakeIndex(step)
    jobs = jobs_for(index, service.admission, memory_jobs=memory, memory_poll=0.01)
    try:
        for number in range(8):
            await jobs.enqueue(OWNER, fid(number))
        await settle(jobs, lambda: index.calls)
        memory.turn_completed(turn(OWNER))
        await settle(jobs, lambda: len(index.calls) == 8, seconds=5.0)
        position = next(i for i, item in enumerate(order) if item[0] == "memory")
        # Ready after the 50 ms quiet wait: it runs after at most a few index jobs, not after all 8.
        assert position <= 4, order
    finally:
        await jobs.close()
        await memory.close()


@pytest.mark.asyncio
async def test_lost_jobs_never_stay_queued():
    """A timed-out, crashed or dropped-on-close job leaves a state the owner can act on."""

    async def behave(owner, file_id, call):
        if file_id == fid(1):
            await asyncio.sleep(10)
        if file_id == fid(2):
            raise RuntimeError("boom")

    index = FakeIndex(behave)
    jobs = jobs_for(index, job_seconds=0.05)
    try:
        await jobs.enqueue(OWNER, fid(1))
        await jobs.enqueue(OWNER, fid(2))
        await settle(jobs, lambda: index.states.get((OWNER, fid(2))) != "queued")
        await settle(jobs, lambda: index.states.get((OWNER, fid(1))) == "deferred")
        assert index.states[(OWNER, fid(2))] == "failed:index_failed"
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_close_defers_queued_and_running_jobs():
    started = asyncio.Event()

    async def block(owner, file_id, call):
        started.set()
        await asyncio.Event().wait()

    index = FakeIndex(block)
    jobs = jobs_for(index)
    for number in (1, 2, 3):
        await jobs.enqueue(OWNER, fid(number))
    await settle(jobs, started.is_set)
    await jobs.close()
    assert {index.states[(OWNER, fid(n))] for n in (1, 2, 3)} == {"deferred"}


@pytest.mark.asyncio
async def test_enqueue_without_a_worker_defers(monkeypatch):
    index = FakeIndex()
    jobs = jobs_for(index)
    monkeypatch.setattr(jobs, "_ensure_worker", lambda: False)
    assert await jobs.enqueue(OWNER, fid(1)) is None
    assert index.states[(OWNER, fid(1))] == "deferred"
    await jobs.close()
