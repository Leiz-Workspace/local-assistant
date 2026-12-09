"""Background indexing of kept uploads (ADR-209 §10.1).

One worker task indexes queued files in the background of the single CORE slot, the same
way as the ADR-207 memory jobs: it waits until the slot is idle, lets queued memory work go
first, enters ``admission.background()`` and is cancelled by any foreground request. A
preempted job is requeued at the back; after ``attempts`` tries its journal row becomes
``deferred`` and the owner can press Index later. Audit lines carry ids and states only,
never file names or text.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections import deque
from dataclasses import dataclass
from uuid import UUID

from apps.harness.service import AdmissionBusy, AdmissionPreempted
from src.application.services.harness_index import HarnessIndexError

LOGGER = logging.getLogger(__name__)

AUTO_INDEX_ENV = "ASSISTANT_RAG_AUTO_INDEX"
BUSY_DELAY_SECONDS = 5.0
MEMORY_POLL_SECONDS = 1.0


def auto_index_enabled(environ=None) -> bool:
    """Read the auto-index switch; only the exact value 1 turns it on (default off)."""
    environ = os.environ if environ is None else environ
    return environ.get(AUTO_INDEX_ENV, "0") == "1"


@dataclass
class _IndexJob:
    owner: UUID
    file_id: UUID
    attempt: int = 0
    not_before: float = 0.0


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
        environ=None,
    ):
        self.index_service, self.admission = index_service, admission
        self.memory_jobs = memory_jobs
        self.queue_per_owner, self.queue_total = queue_per_owner, queue_total
        self.attempts, self.job_seconds = attempts, job_seconds
        self.busy_delay, self.memory_poll = busy_delay, memory_poll
        self.environ = environ
        self.closed = False
        self._queue: deque[_IndexJob] = deque()
        self._running: tuple | None = None
        self._loop = None
        self._worker = None
        self._wake = None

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
        """Drop one queued job on overflow; its row says deferred so the UI offers Index."""
        self._audit("dropped", job, "deferred")
        try:
            await self.index_service.mark_deferred(job.owner, job.file_id)
        except HarnessIndexError as error:
            LOGGER.warning("index_job_mark_failed code=%s", error.code)

    async def enqueue(self, owner, file_id):
        """Queue one owned file for background indexing; return "queued" or None (no-op)."""
        if not self._ready():
            return None
        if not isinstance(owner, UUID) or not isinstance(file_id, UUID):
            return None
        if self._running == (owner, file_id) or any(
            job.owner == owner and job.file_id == file_id for job in self._queue
        ):
            return "queued"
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
        job = _IndexJob(owner, file_id)
        self._queue.append(job)
        self._audit("queued", job, "queued")
        dropped = []
        while self.queued(owner) > self.queue_per_owner:
            oldest = next(item for item in self._queue if item.owner == owner)
            self._queue.remove(oldest)
            dropped.append(oldest)
        while len(self._queue) > self.queue_total:
            dropped.append(self._queue.popleft())
        for item in dropped:
            await self._drop(item)
        return "queued" if job in self._queue else None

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

    async def _run(self):
        while not self.closed:
            job, delay = self._next()
            if job is None:
                self._wake.clear()
                try:
                    async with asyncio.timeout(delay):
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
                await self._settle(job, "index_failed")
            finally:
                self._running = None

    async def _attempt(self, job):
        """Run one job once in the background of the CORE slot."""
        while True:
            await self.admission.wait_idle()
            if self._memory_first():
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
                await self._settle(job, None)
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
                try:
                    # A refusal before embedding left the row queued; say it failed.
                    await self.index_service.mark_failed(
                        job.owner, job.file_id, error.code
                    )
                except HarnessIndexError:
                    pass
                return
            self._audit("finished", job, (row or {}).get("state", "unknown"))
            return

    async def _settle(self, job, code):
        """Leave a job that ended without a result as failed (code) or deferred (no code)."""
        try:
            if code is None:
                await self.index_service.mark_deferred(job.owner, job.file_id)
            else:
                await self.index_service.mark_failed(job.owner, job.file_id, code)
        except Exception as error:
            LOGGER.warning(
                "index_job_mark_failed code=%s",
                getattr(error, "code", type(error).__name__),
            )

    async def _preempted(self, job):
        if job.attempt >= self.attempts:
            self._audit("deferred", job, "deferred")
            try:
                await self.index_service.mark_deferred(job.owner, job.file_id)
            except HarnessIndexError as error:
                LOGGER.warning("index_job_mark_failed code=%s", error.code)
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
        worker, self._worker = self._worker, None
        if worker is not None and not worker.done():
            worker.cancel()
        if worker is not None:
            await asyncio.gather(worker, return_exceptions=True)
        for job in dropped:
            await self._settle(job, None)
        LOGGER.info("index_jobs_closed dropped=%d", len(dropped))
