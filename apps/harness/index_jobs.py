"""Background indexing of kept uploads and project files (ADR-209 §10.1, ADR-221 §4.3).

One worker task indexes queued files in the background of the single CORE slot, the same
way as the ADR-207 memory jobs: it waits for its turn, lets queued memory work go first,
enters ``admission.background()`` and is cancelled by any foreground request. A
preempted job is requeued at the back; after ``attempts`` tries its journal row becomes
``deferred``.

Deferred rows and failed rows with a transient code are re-queued by the worker itself
while the CORE slot is idle: at most ``retry_rounds`` rounds per file and process, with a
doubling delay, and only into free queue room, so retries never displace other jobs or
pass the per-owner and total bounds. The owner can also press "Thử lại" on the file's chip
or project row. Project files reach the queue through ``enqueue_scope`` when a turn names
them; they start after ``busy_delay``, so the turn takes the CORE slot first. On overflow
project and retry jobs are evicted before any upload. Everything is off unless
ASSISTANT_RAG_AUTO_INDEX=1. Audit lines carry ids, states and counts only, never file
names or text.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from dataclasses import dataclass
from uuid import UUID

from apps.harness.service import AdmissionBusy, AdmissionPreempted
from src.application.services import switches
from src.application.services.harness_index import HarnessIndexError

LOGGER = logging.getLogger(__name__)

AUTO_INDEX_ENV = "ASSISTANT_RAG_AUTO_INDEX"
BUSY_DELAY_SECONDS = 5.0
MEMORY_POLL_SECONDS = 1.0
RETRY_ROUNDS = 3
RETRY_DELAY_SECONDS = 60.0
RETRY_MAX_DELAY_SECONDS = 900.0
# A job that reached the job_seconds ceiling is likely to reach it again: retry it once.
TIMEOUT_ROUNDS = 1
SWEEP_SECONDS = 60.0
# Failure codes a later attempt can clear. Any other code (unsupported type, empty or
# oversized source, token or chunk limit, missing file) is final until the owner acts.
RETRYABLE_CODES = frozenset(
    {
        "index_failed",
        "index_busy",
        "index_not_ready",
        "index_unavailable",
        "index_token_preflight_failed",
        "index_activation_incomplete",
        "index_source_changed",
        "index_extraction_failed",
        "index_journal_unavailable",
        # Scanned pages of the file are still being read, or could not be fetched.
        "index_pages_unread",
        "index_pages_unavailable",
    }
)
# Effective states that mean "no usable index yet" for a project file named by a turn.
SCOPE_STATES = frozenset({"unindexed", "cancelled", "stale"})
# Times one project file may be queued by turns in a process before it becomes active.
SCOPE_ROUNDS = 3
# Journal states after a mark that leave the file to the automatic retry path.
RETRY_STATES = frozenset({"deferred", "failed"})
# Job origins; on overflow, scope and retry jobs go before uploads (newest first).
UPLOAD, SCOPE, RETRY = "upload", "scope", "retry"


def auto_index_enabled(environ=None) -> bool:
    """Read the auto-index switch; only the exact value 1 turns it on (default off)."""
    return switches.enabled(AUTO_INDEX_ENV, environ)


def retryable(row) -> bool:
    """Whether a journal row may be re-queued automatically: deferred, or failed transiently."""
    if not isinstance(row, dict):
        return False
    state = row.get("state")
    if state == "deferred":
        return True
    # A failed row without a code was written by an embedding or activation error.
    return state == "failed" and row.get("error", None) in RETRYABLE_CODES | {None}


@dataclass(eq=False)
class _IndexJob:
    owner: UUID
    file_id: UUID
    attempt: int = 0
    not_before: float = 0.0
    origin: str = UPLOAD


class IndexJobs:
    """A bounded, deduplicated queue of (owner, file_id) index jobs with one worker."""

    def __init__(
        self,
        index_service,
        admission,
        *,
        memory_jobs=None,
        queue_per_owner=16,
        queue_total=64,
        attempts=3,
        job_seconds=300.0,
        busy_delay=BUSY_DELAY_SECONDS,
        memory_poll=MEMORY_POLL_SECONDS,
        retry_rounds=RETRY_ROUNDS,
        retry_delay=RETRY_DELAY_SECONDS,
        retry_max_delay=RETRY_MAX_DELAY_SECONDS,
        sweep_seconds=SWEEP_SECONDS,
        environ=None,
    ):
        self.index_service, self.admission = index_service, admission
        self.memory_jobs = memory_jobs
        self.queue_per_owner, self.queue_total = queue_per_owner, queue_total
        self.attempts, self.job_seconds = attempts, job_seconds
        self.busy_delay, self.memory_poll = busy_delay, memory_poll
        self.retry_rounds, self.retry_delay = retry_rounds, retry_delay
        self.retry_max_delay, self.sweep_seconds = retry_max_delay, sweep_seconds
        self.environ = environ
        self.closed = False
        self._queue: deque[_IndexJob] = deque()
        self._running: tuple | None = None
        self._loop = None
        self._worker = None
        self._wake = None
        # Automatic retries (ADR-221 §4.3): rounds used and the loop time each may start.
        self._rounds: dict[tuple, int] = {}
        self._due: dict[tuple, float] = {}
        # Files queued through enqueue_scope whose job has not ended yet, and how many times
        # turns queued each file in this process (bounded by SCOPE_ROUNDS until it is active).
        self._scoped: set[tuple] = set()
        self._scope_rounds: dict[tuple, int] = {}
        self._next_sweep = 0.0

    @property
    def enabled(self) -> bool:
        return auto_index_enabled(self.environ)

    def _ready(self) -> bool:
        return (
            not self.closed
            and self.enabled
            and self.index_service is not None
            and getattr(self.index_service, "ready", False) is True
        )

    def queued(self, owner=None) -> int:
        """Count queued jobs, for one owner or all."""
        return sum(owner is None or job.owner == owner for job in self._queue)

    def retrying(self, owner=None) -> int:
        """Count files waiting for an automatic retry, for one owner or all."""
        return sum(owner is None or key[0] == owner for key in self._due)

    def _has(self, key) -> bool:
        return self._running == key or any(
            (job.owner, job.file_id) == key for job in self._queue
        )

    def _room(self, owner) -> bool:
        return (
            self.queued(owner) < self.queue_per_owner
            and len(self._queue) < self.queue_total
        )

    def start(self) -> bool:
        """Start the worker at app startup so earlier deferred rows are retried; no-op when off."""
        if not self._ready():
            return False
        return self._ensure_worker()

    def _ensure_worker(self) -> bool:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        if self._loop is None:
            self._loop = loop
        if loop is not self._loop:
            return False
        if self._wake is None:
            self._wake = asyncio.Event()
        if self._worker is None or self._worker.done():
            # The first journal sweep waits one period, so startup is not slowed by retries.
            self._next_sweep = loop.time() + self.sweep_seconds
            self._worker = loop.create_task(self._run(), name="index-jobs")
        self._wake.set()
        return True

    @staticmethod
    def _audit(event, job, state):
        LOGGER.info(
            "index_job_%s owner_id=%s file_id=%s attempt=%d state=%s",
            event,
            job.owner,
            job.file_id,
            job.attempt,
            state,
        )

    async def _drop(self, job):
        """Drop one queued job on overflow; a row left deferred gets an automatic retry."""
        state = await self._settle(job, None)
        self._audit("dropped", job, state or "unknown")
        self._ended(job, state)

    def _ended(self, job, state, *, timed_out=False):
        """Settle the bookkeeping of a job that ended without an active index.

        A retry is scheduled only when the row was left deferred or failed (or its state is
        unknown; ``_promote`` checks it again). A row that is still active (a stale file) or
        indexing (another run embeds it) needs none. A project file's key is released, so a
        later turn can queue it again within SCOPE_ROUNDS.
        """
        self._scoped.discard((job.owner, job.file_id))
        if state is None or state in RETRY_STATES:
            self._schedule_retry(job, timed_out=timed_out)

    async def enqueue(self, owner, file_id):
        """Queue one owned file for background indexing; return "queued" or None (no-op)."""
        return await self._admit(owner, file_id)

    async def enqueue_scope(self, owner, file_ids, *, indexable=None):
        """Queue a turn's project files that have no usable index yet; return the count.

        Only unindexed, cancelled and stale files are queued, one job at a time per file and
        at most SCOPE_ROUNDS times per process until the file is seen active, and only into
        free queue room: a project of 32 files never displaces queued uploads, and its jobs
        start after ``busy_delay``. Deferred and failed files are left to the retry path.
        ``indexable(file_id)`` (ownership and type) is asked only for files not yet capped.
        """
        if not self._ready() or not isinstance(owner, UUID):
            return 0
        get_status = getattr(self.index_service, "get_status", None)
        if not callable(get_status):
            return 0
        count = 0
        for file_id in dict.fromkeys(file_ids or ()):
            if not isinstance(file_id, UUID):
                continue
            key = (owner, file_id)
            if key in self._scoped or key in self._due or self._has(key):
                continue
            capped = self._scope_rounds.get(key, 0) >= SCOPE_ROUNDS
            if not capped and not self._room(owner):
                break
            # A capped file was queued before, so its ownership and type were checked.
            if not capped and indexable is not None and not indexable(file_id):
                continue
            try:
                row = await get_status(owner, file_id)
            except HarnessIndexError:
                continue
            state = (row or {}).get("state")
            if state == "active":
                # Indexed meanwhile (by a job or by the owner): a later staleness may be
                # queued SCOPE_ROUNDS times again.
                self._scope_rounds.pop(key, None)
            if (
                capped
                or state not in SCOPE_STATES
                or self._has(key)
                or key in self._scoped
            ):
                continue
            # A stale row stays active in the journal until index() re-embeds or reuses
            # its points, so it is queued without the queued mark (mark_queued keeps it).
            # The key is recorded only once a job holds it, so a refused or cancelled
            # admission never locks the file out of later turns.
            queued = await self._admit(
                owner, file_id, mark=state != "stale", origin=SCOPE
            )
            if queued == "queued":
                self._scoped.add(key)
                self._scope_rounds[key] = self._scope_rounds.get(key, 0) + 1
                count += 1
        if count:
            LOGGER.info("index_job_scope_queued owner_id=%s count=%d", owner, count)
        return count

    async def _admit(self, owner, file_id, *, mark=True, origin=UPLOAD):
        if not self._ready():
            return None
        if not isinstance(owner, UUID) or not isinstance(file_id, UUID):
            return None
        if self._has((owner, file_id)):
            return "queued"
        if mark:
            try:
                state = await self.index_service.mark_queued(owner, file_id)
            except HarnessIndexError as error:
                LOGGER.warning("index_job_mark_failed code=%s", error.code)
                return None
            if state != "queued":
                # Already indexing or active: nothing to do.
                return None
        if self.closed or not self._ensure_worker():
            # No worker will run it: leave a state the owner can act on, never "queued".
            await self._drop(_IndexJob(owner, file_id))
            return None
        if self._has((owner, file_id)):
            return "queued"
        # A fresh request replaces a pending automatic retry of the same file.
        self._due.pop((owner, file_id), None)
        job = _IndexJob(owner, file_id, origin=origin)
        if origin == SCOPE:
            # The turn that named this project file takes the CORE slot first.
            job.not_before = self._loop.time() + self.busy_delay
        self._queue.append(job)
        self._audit("queued", job, "queued")
        dropped = []
        while self.queued(owner) > self.queue_per_owner:
            victim = self._victim(owner)
            self._queue.remove(victim)
            dropped.append(victim)
        while len(self._queue) > self.queue_total:
            victim = self._victim(None)
            self._queue.remove(victim)
            dropped.append(victim)
        for item in dropped:
            await self._drop(item)
        return "queued" if job in self._queue else None

    def _victim(self, owner):
        """The job an overflow evicts: the newest scope or retry job, else the oldest upload."""
        jobs = [job for job in self._queue if owner is None or job.owner == owner]
        background = [job for job in jobs if job.origin != UPLOAD]
        return background[-1] if background else jobs[0]

    def _next(self):
        """Pop the first job whose delay has passed; else return the wait until one has."""
        now = self._loop.time()
        for job in self._queue:
            if job.not_before <= now:
                self._queue.remove(job)
                return job, None
        if not self._queue:
            return None, None
        return None, min(job.not_before for job in self._queue) - now

    def _memory_first(self) -> bool:
        pending = getattr(self.memory_jobs, "pending", None)
        return bool(pending()) if callable(pending) else False

    def _core_busy(self) -> bool:
        locked = getattr(self.admission, "locked", None)
        return bool(locked()) if callable(locked) else False

    def _schedule_retry(self, job, *, timed_out=False):
        """Schedule one automatic retry with a doubling delay, or log that the rounds are spent."""
        if self.closed or self._loop is None or not self._ready():
            return
        key = (job.owner, job.file_id)
        rounds = self._rounds.get(key, 0)
        if timed_out and rounds >= TIMEOUT_ROUNDS:
            rounds = self._rounds[key] = max(rounds, self.retry_rounds)
        if rounds >= self.retry_rounds:
            self._due.pop(key, None)
            # Recorded, so a later journal sweep does not start the rounds again.
            self._rounds[key] = rounds
            LOGGER.info(
                "index_job_retry_exhausted owner_id=%s file_id=%s rounds=%d",
                job.owner,
                job.file_id,
                rounds,
            )
            return
        delay = min(self.retry_max_delay, self.retry_delay * (2**rounds))
        self._due[key] = self._loop.time() + delay

    def _sweep(self):
        """Schedule journal rows left deferred or failed (an earlier process, /index) once.

        A file this process already retried is skipped: its next round, if any, comes from
        ``_schedule_retry`` with its delay, so a row that still looks retryable after a final
        refusal is never restarted by every sweep.
        """
        candidates = getattr(self.index_service, "retry_candidates", None)
        if not callable(candidates):
            return
        try:
            rows = candidates()
        except Exception as error:
            LOGGER.warning(
                "index_job_sweep_failed code=%s",
                getattr(error, "code", type(error).__name__),
            )
            return
        now = self._loop.time()
        added = 0
        for owner, file_id, row in rows:
            key = (owner, file_id)
            if (
                self.retry_rounds <= 0
                or key in self._due
                or key in self._rounds
                or self._has(key)
                or not retryable(row)
            ):
                continue
            self._due[key] = now
            added += 1
        if added:
            LOGGER.info("index_job_sweep scheduled=%d", added)

    async def _still_retryable(self, owner, file_id) -> bool:
        get_status = getattr(self.index_service, "get_status", None)
        if not callable(get_status):
            return True
        try:
            return retryable(await get_status(owner, file_id))
        except HarnessIndexError:
            return False

    async def _promote(self):
        """Move due retries into free queue room while the CORE slot is idle."""
        now = self._loop.time()
        for key, at in sorted(self._due.items(), key=lambda item: item[1]):
            if at > now or self._core_busy() or self.closed:
                break
            owner, file_id = key
            if not self._room(owner):
                continue
            del self._due[key]
            if self._has(key) or not await self._still_retryable(owner, file_id):
                continue
            try:
                state = await self.index_service.mark_queued(owner, file_id)
            except HarnessIndexError as error:
                LOGGER.warning("index_job_mark_failed code=%s", error.code)
                continue
            if state != "queued" or self._has(key):
                continue
            rounds = self._rounds[key] = self._rounds.get(key, 0) + 1
            self._queue.append(_IndexJob(owner, file_id, origin=RETRY))
            LOGGER.info(
                "index_job_retried owner_id=%s file_id=%s round=%d",
                owner,
                file_id,
                rounds,
            )

    async def _housekeep(self):
        """Sweep the journal now and then and promote due retries; nothing when off."""
        if not self._ready():
            return
        if self._loop.time() >= self._next_sweep:
            self._next_sweep = self._loop.time() + self.sweep_seconds
            self._sweep()
        if self._due:
            await self._promote()

    def _wait_seconds(self, delay):
        """The wait until the next queued job, due retry or sweep (None: until woken)."""
        if not self._ready():
            return delay
        now = self._loop.time()
        waits = [max(0.0, self._next_sweep - now)]
        if delay is not None:
            waits.append(delay)
        if self._due:
            # A due retry blocked by a busy slot or a full queue is checked again soon.
            waits.append(max(self.busy_delay, min(self._due.values()) - now))
        return min(waits)

    async def _run(self):
        while not self.closed:
            await self._housekeep()
            job, delay = self._next()
            if job is None:
                self._wake.clear()
                try:
                    async with asyncio.timeout(self._wait_seconds(delay)):
                        await self._wake.wait()
                except TimeoutError:
                    pass
                continue
            self._running = (job.owner, job.file_id)
            try:
                await self._attempt(job)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Never let one job end the worker; the row must not stay queued.
                LOGGER.exception("index_job_failed owner_id=%s", job.owner)
                self._ended(job, await self._settle(job, "index_failed"))
            finally:
                self._running = None

    async def _attempt(self, job):
        """Run one job once in the background of the CORE slot."""
        while True:
            # No suspension between the turn and background().
            await self.admission.wait_turn("index")
            if self._memory_first():
                # A memory job rests before it asks for its turn; this turn is not used up.
                await asyncio.sleep(self.memory_poll)
                continue
            try:
                async with self.admission.background():
                    job.attempt += 1
                    self._audit("started", job, "indexing")
                    async with asyncio.timeout(self.job_seconds):
                        row = await self.index_service.index(
                            job.owner, job.file_id, wait=True, cancellable=True
                        )
            except AdmissionBusy:
                continue
            except AdmissionPreempted:
                await self._preempted(job)
                return
            except TimeoutError:
                self._audit("finished", job, "timeout")
                self._ended(job, await self._settle(job, None), timed_out=True)
                return
            except HarnessIndexError as error:
                if error.code == "index_busy":
                    # The shared extraction slot is held (an upload or /read): retry soon.
                    job.attempt -= 1
                    job.not_before = self._loop.time() + self.busy_delay
                    self._queue.append(job)
                    self._audit("finished", job, "busy")
                    return
                self._audit("finished", job, error.code)
                # A refusal before embedding left the row queued; say it failed.
                state = await self._settle(job, error.code)
                if error.code in RETRYABLE_CODES:
                    self._ended(job, state)
                else:
                    self._scoped.discard((job.owner, job.file_id))
                return
            state = (row or {}).get("state", "unknown")
            self._audit("finished", job, state)
            key = (job.owner, job.file_id)
            if state == "active":
                self._rounds.pop(key, None)
                self._due.pop(key, None)
                self._scope_rounds.pop(key, None)
            # Any other state was written by the embedding run itself (a joined run that
            # was cancelled, for example); the retry and sweep paths see it in the journal.
            self._scoped.discard(key)
            return

    async def _settle(self, job, code):
        """Leave a job that ended without a result as failed (code) or deferred (no code).

        Returns the row's state after the mark (a kept active or indexing row stays as it
        is), or None when the journal could not be written.
        """
        try:
            if code is None:
                return await self.index_service.mark_deferred(job.owner, job.file_id)
            return await self.index_service.mark_failed(job.owner, job.file_id, code)
        except Exception as error:
            LOGGER.warning(
                "index_job_mark_failed code=%s",
                getattr(error, "code", type(error).__name__),
            )
            return None

    async def _preempted(self, job):
        if job.attempt >= self.attempts:
            state = await self._settle(job, None)
            # A kept active (stale) or indexing row is not deferred: say what it is.
            event = "deferred" if state == "deferred" else "preempted"
            self._audit(event, job, state or "unknown")
            self._ended(job, state)
            return
        self._audit("preempted", job, "queued")
        try:
            await self.index_service.mark_queued(job.owner, job.file_id)
        except HarnessIndexError as error:
            LOGGER.warning("index_job_mark_failed code=%s", error.code)
        self._queue.append(job)

    async def close(self) -> None:
        """Cancel and join the worker; queued and running jobs are left deferred."""
        self.closed = True
        dropped = list(self._queue)
        if self._running is not None:
            dropped.append(_IndexJob(*self._running))
        self._queue.clear()
        self._due.clear()
        worker, self._worker = self._worker, None
        if worker is not None and not worker.done():
            worker.cancel()
        if worker is not None:
            await asyncio.gather(worker, return_exceptions=True)
        for job in dropped:
            await self._settle(job, None)
        LOGGER.info("index_jobs_closed dropped=%d", len(dropped))
