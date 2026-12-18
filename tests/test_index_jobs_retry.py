"""ADR-221 §4.3 (PR 2): project files reach the index queue, and deferred or failed rows retry."""

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from apps.harness.index_jobs import (
    RETRYABLE_CODES,
    SCOPE_ROUNDS,
    IndexJobs,
    retryable,
)
from apps.harness.service import PreemptibleAdmission
from src.application.services.harness_index import (
    HarnessIndexError,
    HarnessIndexService,
)
from src.infrastructure.artifact_store import ArtifactStore

OWNER = UUID("00000000-0000-0000-0000-00000000000a")
OTHER = UUID("00000000-0000-0000-0000-00000000000b")
ON = {"ASSISTANT_RAG_AUTO_INDEX": "1"}
OFF = {"ASSISTANT_RAG_AUTO_INDEX": "0"}
ROOT = Path(__file__).resolve().parents[1]
SELECTION = json.loads((ROOT / "configs/embedding-selected.json").read_text())


def fid(number):
    return UUID(int=0x2000 + number)


class FakeIndex:
    """Journal-like fake: states, error codes, marks, index calls and retry candidates."""

    def __init__(self, behaviour=None):
        self.ready = True
        self.behaviour = behaviour
        self.states = {}
        self.errors = {}
        self.calls = []
        self.marks = []

    async def mark_queued(self, owner, file_id):
        self.marks.append(("queued", file_id))
        state = self.states.get((owner, file_id))
        if state in {"queued", "indexing", "active", "stale"}:
            # A stale row is active in the journal, so mark_queued keeps it.
            return "active" if state == "stale" else state
        self.states[(owner, file_id)] = "queued"
        self.errors.pop((owner, file_id), None)
        return "queued"

    def _kept(self, owner, file_id):
        """The state the real _mark keeps (indexing, active, failed), else None."""
        state = self.states.get((owner, file_id))
        # A stale row is active in the journal.
        return "active" if state == "stale" else state

    async def mark_deferred(self, owner, file_id):
        self.marks.append(("deferred", file_id))
        kept = self._kept(owner, file_id)
        if kept in {"indexing", "active", "failed"}:
            return kept
        self.states[(owner, file_id)] = "deferred"
        return "deferred"

    async def mark_failed(self, owner, file_id, code):
        self.marks.append(("failed", file_id))
        kept = self._kept(owner, file_id)
        if kept in {"indexing", "active", "failed"}:
            return kept
        self.states[(owner, file_id)] = "failed"
        self.errors[(owner, file_id)] = code
        return "failed"

    async def get_status(self, owner, file_id):
        key = (owner, file_id)
        if key not in self.states:
            return {"state": "unindexed"}
        return {"state": self.states[key], "error": self.errors.get(key)}

    def retry_candidates(self):
        return [
            (
                owner,
                file_id,
                {"state": state, "error": self.errors.get((owner, file_id))},
            )
            for (owner, file_id), state in self.states.items()
            if state in ("deferred", "failed")
        ]

    async def index(self, owner, file_id, *, wait=True, cancellable=False):
        assert wait is True and cancellable is True
        self.calls.append((owner, file_id))
        if self.behaviour is not None:
            await self.behaviour(owner, file_id, len(self.calls))
        self.states[(owner, file_id)] = "active"
        self.errors.pop((owner, file_id), None)
        return {"state": "active"}


def jobs_for(index, admission=None, **options):
    options.setdefault("environ", ON)
    options.setdefault("retry_delay", 0.02)
    options.setdefault("retry_max_delay", 0.2)
    options.setdefault("busy_delay", 0.01)
    options.setdefault("sweep_seconds", 0.05)
    return IndexJobs(index, admission or PreemptibleAdmission(), **options)


async def settle(condition, seconds=3.0):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.005)


def messages(caplog):
    return [
        r.getMessage() for r in caplog.records if r.name == "apps.harness.index_jobs"
    ]


# --- retry policy -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"state": "deferred"}, True),
        ({"state": "failed"}, True),
        ({"state": "failed", "error": None}, True),
        ({"state": "failed", "error": "index_failed"}, True),
        ({"state": "failed", "error": "index_token_preflight_failed"}, True),
        ({"state": "failed", "error": "index_type_unsupported"}, False),
        ({"state": "failed", "error": "index_token_limit"}, False),
        ({"state": "failed", "error": "index_chunk_limit"}, False),
        ({"state": "failed", "error": "index_source_empty"}, False),
        ({"state": "failed", "error": "index_source_too_large"}, False),
        ({"state": "failed", "error": "file_not_found"}, False),
        ({"state": "active"}, False),
        ({"state": "stale"}, False),
        ({"state": "queued"}, False),
        ({"state": "unindexed"}, False),
        (None, False),
        ("deferred", False),
    ],
)
def test_retryable_rows(row, expected):
    assert retryable(row) is expected


def test_final_codes_are_not_retryable():
    assert not RETRYABLE_CODES & {
        "index_type_unsupported",
        "index_token_limit",
        "index_chunk_limit",
        "index_source_empty",
        "index_source_too_large",
        "file_not_found",
        "index_input_invalid",
    }


# --- flag off -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_flag_off_changes_nothing(caplog):
    """With the switch off: no worker, no sweep, no scope queueing and no retry bookkeeping."""
    caplog.set_level(logging.INFO)
    index = FakeIndex()
    index.states[(OWNER, fid(1))] = "deferred"
    index.states[(OWNER, fid(2))] = "failed"
    jobs = jobs_for(index, environ=OFF)
    assert jobs.start() is False
    assert await jobs.enqueue_scope(OWNER, [fid(1), fid(2), fid(3)]) == 0
    assert await jobs.enqueue(OWNER, fid(3)) is None
    await asyncio.sleep(0.15)
    assert jobs._worker is None
    assert jobs.retrying() == 0 and jobs.queued() == 0
    assert index.calls == [] and index.marks == []
    assert index.states == {(OWNER, fid(1)): "deferred", (OWNER, fid(2)): "failed"}
    await jobs.close()
    assert not [line for line in messages(caplog) if "closed" not in line]


@pytest.mark.asyncio
async def test_not_ready_service_does_not_start():
    index = FakeIndex()
    index.ready = False
    jobs = jobs_for(index)
    assert jobs.start() is False
    assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 0
    assert jobs._worker is None
    await jobs.close()


# --- automatic retry ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_preempted_job_is_retried_when_core_is_idle(caplog):
    caplog.set_level(logging.INFO)
    started = asyncio.Event()

    async def block_first(owner, file_id, call):
        if call == 1:
            started.set()
            await asyncio.Event().wait()

    admission = PreemptibleAdmission()
    index = FakeIndex(block_first)
    jobs = jobs_for(index, admission, attempts=1)
    try:
        await jobs.enqueue(OWNER, fid(1))
        await settle(started.is_set)
        await admission.acquire()  # a foreground turn preempts the only attempt
        await settle(lambda: index.states.get((OWNER, fid(1))) == "deferred")
        assert jobs.retrying(OWNER) == 1
        await asyncio.sleep(0.1)
        # The slot is held: the due retry waits, the row stays deferred.
        assert len(index.calls) == 1
        assert index.states[(OWNER, fid(1))] == "deferred"
        admission.release()
        await settle(lambda: index.states.get((OWNER, fid(1))) == "active")
        assert len(index.calls) == 2 and jobs.retrying() == 0
    finally:
        await jobs.close()
    lines = messages(caplog)
    assert f"index_job_retried owner_id={OWNER} file_id={fid(1)} round=1" in lines
    assert all("notes" not in line and ".txt" not in line for line in lines)


@pytest.mark.asyncio
async def test_a_transient_failure_is_retried_and_succeeds():
    async def fail_first(owner, file_id, call):
        if call == 1:
            raise HarnessIndexError("index_token_preflight_failed", 503)

    index = FakeIndex(fail_first)
    jobs = jobs_for(index)
    try:
        await jobs.enqueue(OWNER, fid(1))
        await settle(lambda: index.states.get((OWNER, fid(1))) == "active")
        assert len(index.calls) == 2
    finally:
        await jobs.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["index_type_unsupported", "index_token_limit"])
async def test_a_final_failure_is_not_retried(code):
    async def refuse(owner, file_id, call):
        raise HarnessIndexError(code, 422)

    index = FakeIndex(refuse)
    jobs = jobs_for(index)
    try:
        await jobs.enqueue(OWNER, fid(1))
        await settle(lambda: index.states.get((OWNER, fid(1))) == "failed")
        await asyncio.sleep(0.2)  # several sweep periods
        assert len(index.calls) == 1 and jobs.retrying() == 0
        assert index.errors[(OWNER, fid(1))] == code
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_retries_are_bounded_then_exhausted(caplog):
    caplog.set_level(logging.INFO)

    async def always_fail(owner, file_id, call):
        raise RuntimeError("boom")

    index = FakeIndex(always_fail)
    jobs = jobs_for(index, retry_rounds=2)
    try:
        await jobs.enqueue(OWNER, fid(1))
        await settle(
            lambda: any(
                "index_job_retry_exhausted" in line for line in messages(caplog)
            )
        )
        await asyncio.sleep(0.3)  # sweeps must not start a fourth attempt
        assert len(index.calls) == 3  # the first attempt and two retry rounds
        assert index.states[(OWNER, fid(1))] == "failed"
        assert jobs.retrying() == 0
    finally:
        await jobs.close()
    assert (
        f"index_job_retry_exhausted owner_id={OWNER} file_id={fid(1)} rounds=2"
        in messages(caplog)
    )


@pytest.mark.asyncio
async def test_retry_delay_doubles_up_to_the_cap():
    index = FakeIndex()
    jobs = jobs_for(index, retry_delay=10.0, retry_max_delay=25.0, retry_rounds=5)
    jobs._loop = asyncio.get_running_loop()
    job = SimpleNamespace(owner=OWNER, file_id=fid(1))
    key = (OWNER, fid(1))
    delays = []
    for rounds in range(4):
        jobs._rounds[key] = rounds
        before = jobs._loop.time()
        jobs._schedule_retry(job)
        delays.append(round(jobs._due[key] - before))
    assert delays == [10, 20, 25, 25]
    jobs._rounds[key] = 5
    jobs._schedule_retry(job)
    assert key not in jobs._due
    await jobs.close()


@pytest.mark.asyncio
async def test_a_job_that_hits_the_ceiling_is_retried_once():
    """The job_seconds ceiling (300 s in production) defers the row; one retry, then final."""

    async def slow(owner, file_id, call):
        await asyncio.sleep(10)

    admission = PreemptibleAdmission()
    index = FakeIndex(slow)
    jobs = jobs_for(index, admission, job_seconds=0.03, retry_rounds=3)
    try:
        await jobs.enqueue(OWNER, fid(1))
        await settle(lambda: len(index.calls) == 2)
        await settle(
            lambda: (
                index.states.get((OWNER, fid(1))) == "deferred"
                and jobs._running is None
            )
        )
        await asyncio.sleep(0.3)
        assert len(index.calls) == 2
        assert jobs.retrying() == 0
        assert not admission._lock.locked()
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_retries_use_only_free_queue_room():
    """A due retry never displaces a queued job and the per-owner and total bounds hold."""
    admission = PreemptibleAdmission()
    index = FakeIndex()
    jobs = jobs_for(index, admission, queue_per_owner=2, queue_total=3)
    try:
        await admission.acquire()  # nothing runs while the queue is filled
        for number in (1, 2, 3):
            await jobs.enqueue(OWNER, fid(number))
        # The third upload dropped the first one, which waits for a retry.
        assert index.states[(OWNER, fid(1))] == "deferred"
        assert jobs.retrying(OWNER) == 1 and jobs.queued(OWNER) == 2
        admission.release()
        await settle(lambda: index.states.get((OWNER, fid(1))) == "active")
        assert {index.states[(OWNER, fid(n))] for n in (1, 2, 3)} == {"active"}
        # The first file ran once, after the two queued ones: it never cut in.
        assert index.calls.index((OWNER, fid(1))) == 2
        assert index.marks.count(("deferred", fid(2))) == 0
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_promotion_waits_while_the_queue_is_full():
    admission = PreemptibleAdmission()
    index = FakeIndex()
    jobs = jobs_for(index, admission, queue_per_owner=1, queue_total=64)
    jobs._loop = asyncio.get_running_loop()
    jobs._ensure_worker()
    try:
        await admission.acquire()
        await jobs.enqueue(OWNER, fid(1))
        index.states[(OWNER, fid(2))] = "deferred"
        jobs._due[(OWNER, fid(2))] = 0.0
        admission.release()
        await admission.acquire()  # hold again before the worker can run the job
        await jobs._promote()  # slot busy: nothing moves
        assert jobs.queued(OWNER) <= 1
        admission.release()
        await settle(lambda: index.states.get((OWNER, fid(2))) == "active")
        assert jobs.queued(OWNER) == 0
    finally:
        if admission.locked():
            admission.release()
        await jobs.close()


@pytest.mark.asyncio
async def test_a_retry_is_skipped_when_the_row_was_fixed_meanwhile():
    """A manual "Thử lại" that finished first leaves nothing for the automatic retry to do."""
    index = FakeIndex()
    jobs = jobs_for(index, retry_delay=0.1)
    try:
        jobs.start()
        index.states[(OWNER, fid(1))] = "deferred"
        jobs._schedule_retry(SimpleNamespace(owner=OWNER, file_id=fid(1)))
        index.states[(OWNER, fid(1))] = "active"  # POST /index finished it
        await asyncio.sleep(0.3)
        assert index.calls == [] and jobs.retrying() == 0
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_a_fresh_enqueue_replaces_a_pending_retry():
    index = FakeIndex()
    jobs = jobs_for(index, retry_delay=30.0)
    try:
        jobs.start()
        index.states[(OWNER, fid(1))] = "deferred"
        jobs._schedule_retry(SimpleNamespace(owner=OWNER, file_id=fid(1)))
        assert jobs.retrying() == 1
        assert await jobs.enqueue(OWNER, fid(1)) == "queued"
        assert jobs.retrying() == 0
        await settle(lambda: index.states.get((OWNER, fid(1))) == "active")
        assert len(index.calls) == 1
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_close_cancels_pending_retries():
    index = FakeIndex()
    jobs = jobs_for(index, retry_delay=0.05)
    jobs.start()
    index.states[(OWNER, fid(1))] = "deferred"
    jobs._schedule_retry(SimpleNamespace(owner=OWNER, file_id=fid(1)))
    await jobs.close()
    assert jobs.retrying() == 0
    await asyncio.sleep(0.15)
    assert index.calls == []
    # After close nothing schedules again.
    jobs._schedule_retry(SimpleNamespace(owner=OWNER, file_id=fid(1)))
    assert jobs.retrying() == 0


@pytest.mark.asyncio
async def test_close_while_a_retried_job_runs_leaves_it_deferred():
    started = asyncio.Event()

    async def block_second(owner, file_id, call):
        if call == 1:
            raise HarnessIndexError("index_failed", 503)
        started.set()
        await asyncio.Event().wait()

    index = FakeIndex(block_second)
    jobs = jobs_for(index)
    await jobs.enqueue(OWNER, fid(1))
    await settle(started.is_set)
    await jobs.close()
    assert index.states[(OWNER, fid(1))] == "deferred"
    assert jobs._worker is None and jobs.retrying() == 0


# --- journal sweep ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_startup_sweep_retries_rows_an_earlier_process_left(caplog):
    caplog.set_level(logging.INFO)
    index = FakeIndex()
    index.states[(OWNER, fid(1))] = "deferred"
    index.states[(OTHER, fid(2))] = "failed"  # no code: an embedding error
    index.states[(OWNER, fid(3))] = "failed"
    index.errors[(OWNER, fid(3))] = "index_type_unsupported"
    index.states[(OWNER, fid(4))] = "active"
    jobs = jobs_for(index)
    try:
        assert jobs.start() is True
        # The first sweep waits one period after startup.
        assert index.calls == []
        await settle(
            lambda: (
                index.states.get((OWNER, fid(1))) == "active"
                and index.states.get((OTHER, fid(2))) == "active"
            )
        )
        await asyncio.sleep(0.15)
        assert index.states[(OWNER, fid(3))] == "failed"
        assert sorted(index.calls) == sorted([(OWNER, fid(1)), (OTHER, fid(2))])
    finally:
        await jobs.close()
    assert "index_job_sweep scheduled=2" in messages(caplog)


@pytest.mark.asyncio
async def test_a_failing_sweep_does_not_end_the_worker(caplog):
    caplog.set_level(logging.WARNING)
    index = FakeIndex()

    def broken():
        raise HarnessIndexError("index_journal_invalid", 503)

    index.retry_candidates = broken
    jobs = jobs_for(index)
    try:
        jobs.start()
        await settle(
            lambda: any("index_job_sweep_failed" in m for m in messages(caplog))
        )
        assert await jobs.enqueue(OWNER, fid(1)) == "queued"
        await settle(lambda: index.states.get((OWNER, fid(1))) == "active")
    finally:
        await jobs.close()


# --- project files ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scope_queues_only_files_without_a_usable_index():
    admission = PreemptibleAdmission()
    index = FakeIndex()
    index.states.update(
        {
            (OWNER, fid(2)): "active",
            (OWNER, fid(3)): "queued",
            (OWNER, fid(4)): "deferred",
            (OWNER, fid(5)): "failed",
            (OWNER, fid(6)): "stale",
            (OWNER, fid(7)): "cancelled",
            (OWNER, fid(8)): "indexing",
        }
    )
    jobs = jobs_for(index, admission)
    try:
        await admission.acquire()
        ids = [fid(n) for n in range(1, 9)]
        assert await jobs.enqueue_scope(OWNER, ids) == 3
        queued = {job.file_id for job in jobs._queue}
        assert queued == {fid(1), fid(6), fid(7)}
        # The stale row keeps its journal state (mark_queued would keep it anyway).
        assert ("queued", fid(6)) not in index.marks
        assert index.states[(OWNER, fid(6))] == "stale"
        # Deferred and failed rows are left to the retry path, not re-queued by a turn.
        assert index.states[(OWNER, fid(4))] == "deferred"
        assert index.states[(OWNER, fid(5))] == "failed"
        admission.release()
        await settle(
            lambda: all(index.states[(OWNER, fid(n))] == "active" for n in (1, 6, 7))
        )
    finally:
        if admission.locked():
            admission.release()
        await jobs.close()


@pytest.mark.asyncio
async def test_scope_fills_free_room_only_and_never_drops_uploads():
    admission = PreemptibleAdmission()
    index = FakeIndex()
    jobs = jobs_for(index, admission, queue_per_owner=3, queue_total=4)
    try:
        await admission.acquire()
        await jobs.enqueue(OWNER, fid(100))  # an upload already waits
        assert await jobs.enqueue_scope(OWNER, [fid(n) for n in range(1, 33)]) == 2
        assert jobs.queued(OWNER) == 3
        assert not [mark for mark in index.marks if mark[0] == "deferred"]
        # Another owner gets only the total room left.
        assert await jobs.enqueue_scope(OTHER, [fid(n) for n in range(40, 45)]) == 1
        assert jobs.queued() == 4
        # Files that found no room were not touched, so a later turn can queue them.
        assert (OWNER, fid(5)) not in index.states
    finally:
        admission.release()
        await jobs.close()


@pytest.mark.asyncio
async def test_scope_requeues_a_still_stale_file_at_most_scope_rounds_times():
    """A stale file whose re-index failed before index() wrote its row stays active in the
    journal: later turns may queue it again, but only SCOPE_ROUNDS times per process."""

    async def stale_fails(owner, file_id, call):
        raise HarnessIndexError("index_failed", 503)

    index = FakeIndex(stale_fails)
    index.states[(OWNER, fid(1))] = "stale"
    jobs = jobs_for(index, retry_rounds=0)
    try:
        for turn in range(1, SCOPE_ROUNDS + 1):
            assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 1, turn
            # While its job waits, the same turn or the next one does not queue it twice.
            assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 0, turn
            await settle(lambda: len(index.calls) == turn and jobs._running is None)
            assert index.states[(OWNER, fid(1))] == "stale"
            assert (OWNER, fid(1)) not in jobs._scoped
        # The cap is spent: later turns do not loop on it.
        for _ in range(3):
            assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 0
        await asyncio.sleep(0.1)
        assert len(index.calls) == SCOPE_ROUNDS
        # Indexed outside the worker (a manual Index): a turn that sees it active resets
        # the cap, so a later staleness is queued again.
        index.behaviour = None
        index.states[(OWNER, fid(1))] = "active"
        assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 0
        assert (OWNER, fid(1)) not in jobs._scope_rounds
        index.states[(OWNER, fid(1))] = "stale"
        assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 1
        await settle(lambda: index.states.get((OWNER, fid(1))) == "active")
        await settle(lambda: jobs._running is None)
        # A job that ends active resets it too.
        assert (OWNER, fid(1)) not in jobs._scope_rounds
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_scope_asks_indexable_only_for_unknown_files():
    admission = PreemptibleAdmission()
    index = FakeIndex()
    asked = []

    def indexable(file_id):
        asked.append(file_id)
        return file_id != fid(2)

    jobs = jobs_for(index, admission)
    try:
        await admission.acquire()
        assert (
            await jobs.enqueue_scope(
                OWNER, [fid(1), fid(2), fid(1)], indexable=indexable
            )
            == 1
        )
        assert asked == [fid(1), fid(2)]
        asked.clear()
        assert await jobs.enqueue_scope(OWNER, [fid(1)], indexable=indexable) == 0
        assert asked == []  # already queued: no store lookup
        assert (OWNER, fid(2)) not in index.states
    finally:
        admission.release()
        await jobs.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["owner", "file"])
async def test_scope_refuses_non_uuid_ids(bad):
    index = FakeIndex()
    jobs = jobs_for(index)
    owner = str(OWNER) if bad == "owner" else OWNER
    files = [str(fid(1))] if bad == "file" else [fid(1)]
    if bad == "owner":
        assert await jobs.enqueue_scope(owner, files) == 0
    else:
        assert await jobs.enqueue_scope(owner, files) == 0
    assert index.marks == [] and index.calls == []
    await jobs.close()


@pytest.mark.asyncio
async def test_scope_skips_a_status_error():
    index = FakeIndex()

    async def broken(owner, file_id):
        raise HarnessIndexError("index_input_invalid")

    index.get_status = broken
    jobs = jobs_for(index)
    assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 0
    assert index.marks == []
    await jobs.close()


@pytest.mark.asyncio
async def test_scope_after_close_is_inert():
    index = FakeIndex()
    jobs = jobs_for(index)
    await jobs.close()
    assert await jobs.enqueue_scope(OWNER, [fid(1)]) == 0
    assert index.marks == []


# --- production service -------------------------------------------------------------------


class Vectors:
    async def upsert(self, plan, batch):
        return None

    async def activate(self, plan, batch):
        return [point.point_id for point in plan.points]


class FlakyEncoder:
    """Fails the first ``failures`` embeddings, then succeeds."""

    def __init__(self, failures=0):
        self.failures, self.calls = failures, 0

    async def encode(self, plan):
        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError("encoder down")
        return SimpleNamespace(model_fingerprint=plan.model_fingerprint)


def service_for(tmp_path, encoder):
    store = ArtifactStore(tmp_path / "state")
    service = HarnessIndexService(
        store,
        tmp_path / "index",
        selection=SELECTION,
        encoder=encoder,
        vectors=Vectors(),
        namespace_id=OWNER,
    )
    row = store.put(OWNER, b"alpha beta gamma\n", name="notes.txt", kind="files")
    return service, UUID(str(row["id"]))


@pytest.mark.asyncio
async def test_retry_candidates_lists_deferred_and_failed_rows(tmp_path):
    service, file_id = service_for(tmp_path, FlakyEncoder())
    await service.mark_deferred(OWNER, fid(1))
    await service.mark_failed(OWNER, fid(2), "index_token_limit")
    await service.mark_queued(OWNER, fid(3))
    await service.journal.put(
        {"key": "broken", "owner_id": "x", "file_id": "y", "state": "deferred"},
        replace=True,
    )
    await service.index(OWNER, file_id, cancellable=True)
    rows = sorted(service.retry_candidates(), key=lambda item: item[1])
    assert rows == [
        (OWNER, fid(1), {"state": "deferred", "error": None}),
        (OWNER, fid(2), {"state": "failed", "error": "index_token_limit"}),
    ]
    await service.close()


@pytest.mark.asyncio
async def test_a_failed_embedding_is_retried_through_the_real_service(tmp_path):
    service, file_id = service_for(tmp_path, FlakyEncoder(failures=1))
    jobs = jobs_for(service)
    try:
        await jobs.enqueue(OWNER, file_id)
        await settle(
            lambda: (
                service.journal._rows.get(f"{OWNER}:{file_id}", {}).get("state")
                == "active"
            )
        )
        assert service.encoder.calls == 2
        assert service.active_ids(OWNER, (file_id,)) == (file_id,)
    finally:
        await jobs.close()
        await service.close()


@pytest.mark.asyncio
async def test_a_stale_project_file_is_reindexed_through_the_real_service(tmp_path):
    service, file_id = service_for(tmp_path, FlakyEncoder())
    await service.index(OWNER, file_id, cancellable=True)
    key = f"{OWNER}:{file_id}"
    row = dict(service.journal._rows[key])
    await service.journal.put(
        {**row, "collection_name": "old_collection"}, replace=True
    )
    assert (await service.get_status(OWNER, file_id))["state"] == "stale"
    jobs = jobs_for(service)
    try:
        assert await jobs.enqueue_scope(OWNER, [file_id]) == 1
        await settle(lambda: service.active_ids(OWNER, (file_id,)) == (file_id,))
        assert service.journal._rows[key]["collection_name"] == row["collection_name"]
    finally:
        await jobs.close()
        await service.close()


def test_the_app_starts_the_worker_after_creating_it():
    """main.py calls start() (a no-op with the switch off) right after building IndexJobs."""
    source = (ROOT / "apps/harness/main.py").read_text()
    built = source.index("index_jobs = IndexJobs(")
    assert source.index("index_jobs.start()", built) < source.index(
        "# Image generation", built
    )


@pytest.mark.asyncio
async def test_a_sweep_never_restarts_a_file_this_process_already_retried():
    """A final refusal that leaves the row looking retryable is not retried by every sweep."""

    async def gone(owner, file_id, call):
        raise HarnessIndexError("file_not_found", 404)

    index = FakeIndex(gone)

    async def keep_failed(owner, file_id, code):
        # The journal keeps a failed row as it is (mark_failed's keep set), error unset.
        index.states[(owner, file_id)] = "failed"
        return "failed"

    index.mark_failed = keep_failed
    index.states[(OWNER, fid(1))] = "failed"  # an earlier process, no code
    jobs = jobs_for(index, retry_rounds=3)
    try:
        jobs.start()
        await settle(lambda: len(index.calls) == 1 and jobs._running is None)
        await asyncio.sleep(0.4)  # eight sweep periods
        assert len(index.calls) == 1
        assert jobs.retrying() == 0
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_zero_retry_rounds_disables_automatic_retries():
    async def fail(owner, file_id, call):
        raise HarnessIndexError("index_failed", 503)

    index = FakeIndex(fail)
    index.states[(OWNER, fid(2))] = "deferred"
    jobs = jobs_for(index, retry_rounds=0)
    try:
        await jobs.enqueue(OWNER, fid(1))
        await settle(lambda: index.states.get((OWNER, fid(1))) == "failed")
        await asyncio.sleep(0.2)
        assert index.calls == [(OWNER, fid(1))]
        assert index.states[(OWNER, fid(2))] == "deferred"
    finally:
        await jobs.close()
