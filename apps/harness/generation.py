"""Own optional generation jobs and bounded owner-scoped in-memory artifacts without model auto-selection."""

import asyncio
import hashlib
import logging
import math
from uuid import uuid4

from apps.harness.service import CorePausedError, HarnessError, TERMINAL
from src.application.ports.media_generation import GeneratedMedia, GenerationError

LOGGER = logging.getLogger(__name__)
DEFAULT_JOB_SECONDS = 120
# The local image backend's whole-job bound: 900 s CPU worker bound plus 30 s for the GPU
# probe, readiness and PNG verification (image_generation.TOTAL_SECONDS).
MAX_JOB_SECONDS = 930
# A queued job waits at most this long for the shared CORE admission before it fails as busy.
ADMISSION_SECONDS = 120
DETAIL_KEYS = 16


def job_seconds(backend):
    """Return the backend's own whole-job bound (default 120 s), capped at 930 s; odd values use the default."""
    value = getattr(backend, "timeout_seconds", DEFAULT_JOB_SECONDS)
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        return DEFAULT_JOB_SECONDS
    return min(value, MAX_JOB_SECONDS)


def public_details(details):
    """Keep only small scalar run settings the adapter reported; prompts are never among them."""
    if not isinstance(details, dict):
        return {}
    return {
        key: value
        for key, value in list(details.items())[:DETAIL_KEYS]
        if isinstance(key, str)
        and key != "prompt"
        and isinstance(value, (str, int, float, bool))
        and (not isinstance(value, str) or len(value) <= 64)
    }


class GenerationJobs:
    """Coordinate explicitly supplied adapters while leaving generation unavailable by default."""

    def __init__(self, admission, *, backends=None):
        """Bind trusted adapters and shared admission without importing, downloading or loading a model."""
        self.admission, self.backends = admission, dict(backends or {})
        if set(self.backends) - {"image", "video"}:
            raise ValueError("unknown_generation_kind")
        self.jobs, self.tasks, self.artifacts = {}, {}, {}
        self.closed = False

    def get(self, owner, identifier):
        """Hide all cross-owner job metadata behind the same absent-job response."""
        row = self.jobs.get(identifier)
        if row is None or row["owner"] != owner:
            raise HarnessError("generation_not_found", 404)
        return {key: value for key, value in row.items() if key != "owner"}

    def start(self, owner, request):
        """Refuse missing capabilities before retaining prompts or allocating job resources."""
        if self.closed or request.kind not in self.backends:
            raise HarnessError("generation_capability_unavailable", 503)
        if (
            len(self.jobs) >= 16
            or sum(row["owner"] == owner for row in self.jobs.values()) >= 4
        ):
            raise HarnessError("generation_capacity", 429)
        identifier = uuid4()
        self.jobs[identifier] = dict(
            id=str(identifier), owner=owner, state="created", kind=request.kind
        )
        self.tasks[identifier] = asyncio.create_task(self.execute(identifier, request))
        LOGGER.info(
            "generation_job_created job_id=%s kind=%s", identifier, request.kind
        )
        return self.get(owner, identifier)

    async def execute(self, identifier, request):
        """Generate one bounded artifact without retries and clear unfinished output on failure or cancellation.

        The job first waits (bounded) for the shared CORE admission, then runs the adapter under
        its own bound; a GenerationError keeps its finite code in the job row.
        """
        row = self.jobs[identifier]
        backend = self.backends[request.kind]
        try:
            try:
                async with asyncio.timeout(ADMISSION_SECONDS):
                    await self.admission.acquire()
            except TimeoutError:
                row.update(state="failed", error={"code": "generation_busy"})
                return
            try:
                row["state"] = "running"
                async with asyncio.timeout(job_seconds(backend)):
                    result = await backend.generate(request)
                expected = "image/png" if request.kind == "image" else "video/mp4"
                if (
                    type(result) is not GeneratedMedia
                    or type(result.content) is not bytes
                    or not 1 <= len(result.content) <= 8388608
                    or result.mime_type != expected
                    or not result.model_id
                    or not result.model_revision
                ):
                    raise ValueError("invalid_generated_artifact")
                if (
                    sum(len(value.content) for value in self.artifacts.values())
                    + len(result.content)
                    > 33554432
                ):
                    raise ValueError("artifact_capacity")
                self.artifacts[identifier] = result
                row.update(
                    state="succeeded",
                    sha256=hashlib.sha256(result.content).hexdigest(),
                    bytes=len(result.content),
                    mime_type=result.mime_type,
                    model_id=result.model_id,
                    model_revision=result.model_revision,
                    options={
                        key: value
                        for key, value in request.model_dump().items()
                        if key != "prompt"
                    },
                    details=public_details(result.details),
                )
            finally:
                self.admission.release()
        except asyncio.CancelledError:
            row["state"] = "cancelled"
            raise
        except TimeoutError:
            row.update(state="failed", error={"code": "generation_timeout"})
        except CorePausedError as error:
            # ADR-228: CORE is paused for an exclusive GPU job; the job never queued for it.
            row.update(state="failed", error={"code": error.code})
        except GenerationError as error:
            row.update(state="failed", error={"code": error.code})
        except Exception:
            row.update(state="failed", error={"code": "generation_failed"})
        finally:
            LOGGER.info(
                "generation_job_finished job_id=%s state=%s code=%s",
                identifier,
                row["state"],
                (row.get("error") or {}).get("code"),
            )

    def artifact(self, owner, identifier):
        """Return only a completed artifact belonging to the current authenticated owner."""
        if self.get(owner, identifier)["state"] != "succeeded":
            raise HarnessError("artifact_not_ready")
        return self.artifacts[identifier]

    async def cancel(self, owner, identifier):
        """Wait for adapter cancellation cleanup without retrying an interrupted job."""
        self.get(owner, identifier)
        task = self.tasks[identifier]
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.jobs[identifier]["state"] = "cancelled"
        return self.get(owner, identifier)

    def remove(self, owner, identifier):
        """Delete retained terminal bytes and metadata without accepting arbitrary filesystem paths."""
        if self.get(owner, identifier)["state"] not in TERMINAL:
            raise HarnessError("generation_active")
        self.jobs.pop(identifier)
        self.tasks.pop(identifier)
        self.artifacts.pop(identifier, None)
        LOGGER.info("generation_job_removed job_id=%s", identifier)
        return {"removed": True}

    async def close(self):
        """Join owned workers and discard ephemeral bytes before shared admission is retired."""
        self.closed = True
        for task in self.tasks.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
        self.artifacts.clear()
        LOGGER.info("generation_jobs_closed")
