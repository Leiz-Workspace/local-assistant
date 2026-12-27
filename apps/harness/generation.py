"""Own optional generation jobs and bounded owner-scoped artifacts without model auto-selection (ADR-204, ADR-227).

Port v2 kinds (image_edit, video, lipsync, speech) are admitted only when their flag is on and the
host wired a backend. Inputs are owner artifact ids resolved and checked here, never paths. Still
images stay in process memory as in v1; video, lip sync and speech are kept in the artifact store.
"""

import asyncio
import contextvars
import hashlib
import logging
import math
from functools import partial
from uuid import UUID, uuid4

from apps.harness.service import CorePausedError, HarnessError, TERMINAL
from src.application.ports.media_generation import (
    KIND_LIMITS,
    MAX_INPUT_TOTAL_BYTES,
    MAX_PROGRESS_STEPS,
    PROGRESS_PHASES,
    ROLE_MAX_BYTES,
    ROLE_MEDIA,
    GeneratedMedia,
    GenerationError,
    GenerationRequest,
    ResolvedInput,
    media_duration,
)
from src.application.services.media_names import media_artifact_name
from src.application.services.media_safety import REVIEW_KINDS, SCREEN_KINDS
from src.infrastructure.artifact_store import ArtifactStoreError

LOGGER = logging.getLogger(__name__)
# Job rows kept in memory, in total and per owner.
MAX_JOBS = 16
MAX_OWNER_JOBS = 4
DEFAULT_JOB_SECONDS = 120
# The local image backend's whole-job bound: 900 s CPU worker bound plus 30 s for the GPU
# probe, readiness and PNG verification (image_generation.TOTAL_SECONDS).
MAX_JOB_SECONDS = KIND_LIMITS["image"].max_job_seconds
# A queued job waits at most this long for the shared CORE admission before it fails as busy.
ADMISSION_SECONDS = 120
# The injected prepare hook (prompt translation, screening) runs under its own bound: the
# hook's ``timeout_seconds`` when it declares one (media_prompt.generation_prepare derives it
# from its parts), else this default. A declared bound is capped at MAX_PREPARE_SECONDS.
PREPARE_SECONDS = 120
MAX_PREPARE_SECONDS = 900
# The injected review hook (L1 classifiers, L2 CORE vision review, AI label) runs under its own bound.
REVIEW_SECONDS = 420
# The job a prepare or review hook is running for (audit lines only; set per job task).
CURRENT_JOB = contextvars.ContextVar("generation_job", default=None)
DETAIL_KEYS = 16
# In-memory artifacts (still images): one at most 8 MiB, all together at most 32 MiB.
MEMORY_TOTAL_BYTES = 33554432
# A time-based result may run this much past its cap (encoder padding, frame rounding).
DURATION_SLACK_SECONDS = 0.5
STORE_KINDS = ("files", "artifacts")


async def finish_task(task):
    """Join owned thread work despite caller cancellation, so no write outlives the job."""
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                return task.result()


def job_seconds(backend, kind="image"):
    """Return the backend's whole-job bound (default 120 s), capped by the kind's limit.

    ``timeout_seconds`` may be a number or a function of the kind; odd values use the default.
    """
    value = getattr(backend, "timeout_seconds", DEFAULT_JOB_SECONDS)
    if callable(value):
        try:
            value = value(kind)
        except Exception:
            value = DEFAULT_JOB_SECONDS
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        return DEFAULT_JOB_SECONDS
    return min(value, KIND_LIMITS[kind].max_job_seconds)


def screening(hook):
    """Mark a prepare hook as one that runs the L0 screen on every prompt and speech text.

    Kinds in SCREEN_KINDS are admitted only with such a hook (ADR-227 WP12): the reviewed
    kinds and speech never reach a backend unscreened, whatever the translation flag says.
    """
    hook.screens_prompts = True
    return hook


def prepare_seconds(hook):
    """Return the prepare hook's declared bound, capped, or the module default for odd values."""
    value = getattr(hook, "timeout_seconds", None)
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        return PREPARE_SECONDS
    return min(value, MAX_PREPARE_SECONDS)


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


def request_options(request):
    """Return the prompt-free job options; v1 image rows keep exactly their v1 keys."""
    values = request.model_dump()
    options = {
        key: value
        for key, value in values.items()
        if key not in ("prompt", "speech_text", "inputs", "consent")
    }
    if request.inputs:
        options["inputs"] = [
            dict(artifact_id=item.artifact_id, role=item.role)
            for item in request.inputs
        ]
    if request.consent:
        options["consent"] = True
    return options


def signature_ok(suffix, content):
    """Check the container signature of a v2 result: PNG, ISO-BMFF ftyp, or RIFF/WAVE."""
    if suffix == "png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if suffix == "mp4":
        return len(content) >= 12 and content[4:8] == b"ftyp"
    if suffix == "wav":
        return (
            len(content) >= 44 and content[:4] == b"RIFF" and content[8:12] == b"WAVE"
        )
    return False


def checked_result(request, result):
    """Accept one bounded result of the request's kind; v1 image results keep their v1 checks."""
    limits = KIND_LIMITS[request.kind]
    if (
        type(result) is not GeneratedMedia
        or type(result.content) is not bytes
        or not 1 <= len(result.content) <= limits.max_bytes
        or result.mime_type != limits.mime_type
        or not result.model_id
        or not result.model_revision
    ):
        if request.kind == "image":
            raise ValueError("invalid_generated_artifact")
        raise GenerationError("generation_output_invalid")
    if request.kind == "image":
        return result
    if not signature_ok(limits.suffix, result.content):
        raise GenerationError("generation_output_invalid")
    if limits.max_media_seconds is not None:
        cap = limits.max_media_seconds
        if request.seconds is not None:
            cap = min(cap, request.seconds)
        duration = media_duration(result.details)
        if duration is None or duration > cap + DURATION_SLACK_SECONDS:
            raise GenerationError("generation_output_invalid")
    return result


def progress_value(value):
    """Return a bounded non-negative step count, None, or raise for anything else."""
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= MAX_PROGRESS_STEPS:
        raise ValueError("progress_value")
    return value


class GenerationJobs:
    """Coordinate explicitly supplied adapters while leaving generation unavailable by default."""

    def __init__(
        self,
        admission,
        *,
        backends=None,
        enabled_kinds=None,
        store=None,
        prepare=None,
        review=None,
    ):
        """Bind trusted adapters and shared admission without importing, downloading or loading a model.

        ``enabled_kinds`` (from apps.harness.media_flags) limits which wired kinds are admitted;
        None admits every wired kind. ``prepare(owner, request, inputs)`` may return the request
        with a rewritten prompt and nothing else changed. ``review(request, result, inputs)`` is
        the output safety substitute (ADR-227 WP12): it returns the result to keep (possibly
        relabelled) or raises GenerationError; image_edit, video and lipsync are never admitted
        without it. Those kinds and speech also need a prepare hook marked by ``screening``
        (consent card plus the L0 screen of every prompt and speech text).
        """
        self.admission, self.backends = admission, dict(backends or {})
        if set(self.backends) - set(KIND_LIMITS):
            raise ValueError("unknown_generation_kind")
        self.enabled = (
            frozenset(self.backends)
            if enabled_kinds is None
            else frozenset(enabled_kinds)
        )
        self.store, self.prepare, self.review = store, prepare, review
        self.jobs, self.tasks, self.artifacts = {}, {}, {}
        self.closed = False

    def available(self, kind):
        """Return whether a job of this kind can be admitted: wired, switched on, and storable."""
        return (
            kind in self.backends
            and kind in self.enabled
            and (not KIND_LIMITS[kind].persist or self.store is not None)
            and (kind not in REVIEW_KINDS or self.review is not None)
            and (
                kind not in SCREEN_KINDS
                or getattr(self.prepare, "screens_prompts", False) is True
            )
        )

    def get(self, owner, identifier):
        """Hide all cross-owner job metadata behind the same absent-job response."""
        row = self.jobs.get(identifier)
        if row is None or row["owner"] != owner:
            raise HarnessError("generation_not_found", 404)
        return {key: value for key, value in row.items() if key != "owner"}

    def input_rows(self, owner, request):
        """Resolve each input id to this owner's kept upload or artifact and check its type and size.

        Only manifests are read here; a foreign or absent id is generation_input_missing.
        """
        if not request.inputs:
            return ()
        if self.store is None:
            raise HarnessError("generation_capability_unavailable", 503)
        rows, total = [], 0
        for item in request.inputs:
            identifier, found = UUID(item.artifact_id), None
            for kind in STORE_KINDS:
                try:
                    found = (kind, self.store.get(owner, identifier, kind))
                    break
                except ArtifactStoreError:
                    continue
            if found is None:
                raise HarnessError("generation_input_missing", 404)
            row = found[1]
            if row["media_type"] not in ROLE_MEDIA[item.role]:
                raise HarnessError("generation_input_unsupported", 415)
            if row["size"] > ROLE_MAX_BYTES[item.role]:
                raise HarnessError("generation_input_too_large", 413)
            total += row["size"]
            rows.append((item.role, found[0], row))
        if total > MAX_INPUT_TOTAL_BYTES:
            raise HarnessError("generation_input_too_large", 413)
        return tuple(rows)

    def full(self, owner):
        """Report whether the shared or the owner's job rows are at their cap."""
        mine = sum(row["owner"] == owner for row in self.jobs.values())
        return len(self.jobs) >= MAX_JOBS or mine >= MAX_OWNER_JOBS

    def make_room(self, owner):
        """Forget the owner's oldest finished jobs while the caps are reached.

        A finished job whose bytes live only here is never forgotten: its result would be lost.
        """
        for identifier, row in list(self.jobs.items()):
            if not self.full(owner):
                return
            if (
                row["owner"] == owner
                and row["state"] in TERMINAL
                and identifier not in self.artifacts
                and self.tasks[identifier].done()
            ):
                self.remove(owner, identifier)

    def start(self, owner, request):
        """Refuse missing capabilities and foreign inputs before retaining prompts or allocating job resources."""
        if self.closed or not self.available(request.kind):
            raise HarnessError("generation_capability_unavailable", 503)
        self.make_room(owner)
        if self.full(owner):
            raise HarnessError("generation_capacity", 429)
        rows = self.input_rows(owner, request)
        identifier = uuid4()
        self.jobs[identifier] = dict(
            id=str(identifier), owner=owner, state="created", kind=request.kind
        )
        self.tasks[identifier] = asyncio.create_task(
            self.execute(identifier, request, rows)
        )
        if request.kind == "image":
            LOGGER.info(
                "generation_job_created job_id=%s kind=%s", identifier, request.kind
            )
        else:
            LOGGER.info(
                "generation_job_created job_id=%s kind=%s inputs=%d consent=%s",
                identifier,
                request.kind,
                len(rows),
                "yes" if request.consent else "no",
            )
        return self.get(owner, identifier)

    def read_input(self, owner, role, kind, row):
        """Read one resolved input through the store's digest check; a changed item is refused."""
        try:
            meta, stream = self.store.open(owner, UUID(row["id"]), kind)
        except ArtifactStoreError as error:
            raise GenerationError(
                "generation_input_missing"
                if error.status == 404
                else "generation_input_unavailable"
            ) from None
        with stream:
            content = stream.read(row["size"] + 1)
        if (
            meta["sha256"] != row["sha256"]
            or len(content) != row["size"]
            or hashlib.sha256(content).hexdigest() != row["sha256"]
        ):
            raise GenerationError("generation_input_changed")
        return ResolvedInput(role, row["id"], row["media_type"], row["sha256"], content)

    async def load_inputs(self, owner, rows):
        """Read every resolved input off the event loop, joining each read before cancellation propagates."""
        loaded = []
        for role, kind, row in rows:
            task = asyncio.create_task(
                asyncio.to_thread(partial(self.read_input, owner, role, kind, row))
            )
            try:
                loaded.append(await asyncio.shield(task))
            except asyncio.CancelledError:
                try:
                    await finish_task(task)
                except Exception:
                    pass
                raise
        return tuple(loaded)

    async def prepared(self, owner, request, inputs):
        """Run the injected prepare hook; it may change the prompt and nothing else."""
        if self.prepare is None:
            return request
        try:
            async with asyncio.timeout(prepare_seconds(self.prepare)):
                result = await self.prepare(owner, request, inputs)
        except TimeoutError:
            raise GenerationError("generation_prepare_timeout") from None
        if type(result) is not GenerationRequest:
            raise GenerationError("generation_prepare_invalid")
        if result.prompt is not None and not 1 <= len(result.prompt) <= 6000:
            raise GenerationError("generation_prepare_invalid")
        before = request.model_dump(exclude={"prompt"})
        if result.model_dump(exclude={"prompt"}) != before or (
            (request.prompt is None) != (result.prompt is None)
        ):
            raise GenerationError("generation_prepare_invalid")
        return result

    async def reviewed(self, request, result, inputs):
        """Run the injected review hook; it may relabel the content but not change its kind or model."""
        if self.review is None:
            return result
        try:
            async with asyncio.timeout(REVIEW_SECONDS):
                kept = await self.review(request, result, inputs)
        except TimeoutError:
            raise GenerationError("generation_review_timeout") from None
        if (
            type(kept) is not GeneratedMedia
            or kept.mime_type != result.mime_type
            or kept.model_id != result.model_id
            or kept.model_revision != result.model_revision
        ):
            raise GenerationError("generation_review_invalid")
        try:
            return checked_result(request, kept)
        except ValueError:
            raise GenerationError("generation_review_invalid") from None

    def progress_sink(self, identifier, row):
        """Return a callback that records bounded progress while the job is running."""

        def report(phase, step=None, total=None):
            """Keep a known phase and finite step counts; anything else is ignored."""
            try:
                if row.get("state") != "running" or phase not in PROGRESS_PHASES:
                    return
                step, total = progress_value(step), progress_value(total)
                if total is not None and (total == 0 or (step or 0) > total):
                    return
            except ValueError:
                return
            previous = row.get("progress")
            row["progress"] = dict(phase=phase, step=step, total=total)
            if previous is None or previous["phase"] != phase:
                LOGGER.info(
                    "generation_job_progress job_id=%s phase=%s", identifier, phase
                )

        return report

    async def publish(self, owner, request, result):
        """Keep a v2 result as a new tool artifact; a cancelled publish removes what it wrote."""
        limits = KIND_LIMITS[request.kind]
        text = request.prompt if request.prompt is not None else request.speech_text
        put = asyncio.create_task(
            asyncio.to_thread(
                partial(
                    self.store.put,
                    owner,
                    result.content,
                    name=media_artifact_name(limits.name_prefix, limits.suffix, text),
                    kind="artifacts",
                    source="tool",
                    tool=limits.tool,
                )
            )
        )
        try:
            return await asyncio.shield(put)
        except asyncio.CancelledError:
            try:
                stored = await finish_task(put)
            except Exception:
                stored = None
            if stored is not None:
                removal = asyncio.create_task(
                    asyncio.to_thread(self.store.remove, owner, UUID(stored["id"]))
                )
                try:
                    await finish_task(removal)
                except Exception:
                    LOGGER.warning(
                        "generation_artifact_cleanup_failed artifact_id=%s",
                        stored["id"],
                    )
            raise

    async def execute(self, identifier, request, rows=()):
        """Generate one bounded artifact without retries and clear unfinished output on failure or cancellation.

        The job first waits (bounded) for the shared CORE admission, then (v2) reads its inputs
        and runs the prepare hook, then runs the adapter under its own bound; a GenerationError
        keeps its finite code in the job row.
        """
        row = self.jobs[identifier]
        owner = row["owner"]
        CURRENT_JOB.set(str(identifier))
        backend = self.backends[request.kind]
        limits = KIND_LIMITS[request.kind]
        legacy = request.kind == "image" and not rows
        try:
            try:
                async with asyncio.timeout(ADMISSION_SECONDS):
                    await self.admission.acquire()
            except TimeoutError:
                row.update(state="failed", error={"code": "generation_busy"})
                return
            try:
                inputs = ()
                if rows or self.prepare is not None:
                    row["state"] = "preparing"
                    inputs = await self.load_inputs(owner, rows)
                    generate_request = await self.prepared(owner, request, inputs)
                else:
                    generate_request = request
                row["state"] = "running"
                async with asyncio.timeout(job_seconds(backend, request.kind)):
                    if legacy:
                        result = await backend.generate(generate_request)
                    else:
                        result = await backend.generate(
                            generate_request,
                            inputs=inputs,
                            progress=self.progress_sink(identifier, row),
                        )
                result = checked_result(request, result)
                if self.review is not None:
                    row["state"] = "reviewing"
                    result = await self.reviewed(request, result, inputs)
                stored = None
                if limits.persist:
                    row["state"] = "publishing"
                    stored = await self.publish(owner, request, result)
                elif (
                    sum(len(value.content) for value in self.artifacts.values())
                    + len(result.content)
                    > MEMORY_TOTAL_BYTES
                ):
                    raise ValueError("artifact_capacity")
                else:
                    self.artifacts[identifier] = result
                row.update(
                    state="succeeded",
                    sha256=hashlib.sha256(result.content).hexdigest(),
                    bytes=len(result.content),
                    mime_type=result.mime_type,
                    model_id=result.model_id,
                    model_revision=result.model_revision,
                    options=request_options(request),
                    details=public_details(result.details),
                )
                if stored is not None:
                    row.update(artifact_id=stored["id"], name=stored["name"])
                if generate_request.prompt != request.prompt:
                    # The owner sees the English prompt on the job card; it is never logged.
                    row["prompt_en"] = generate_request.prompt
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
        except ArtifactStoreError as error:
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
        """Return only a completed in-memory artifact belonging to the current authenticated owner."""
        row = self.get(owner, identifier)
        if row["state"] != "succeeded":
            raise HarnessError("artifact_not_ready")
        if "artifact_id" in row:
            raise HarnessError("generation_artifact_stored")
        return self.artifacts[identifier]

    def stored_artifact(self, owner, identifier):
        """Return the store id of a completed kept result (video, lip sync, speech), else None."""
        row = self.get(owner, identifier)
        if row["state"] != "succeeded" or "artifact_id" not in row:
            return None
        return UUID(row["artifact_id"])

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
        """Delete retained terminal metadata and in-memory bytes; a kept artifact stays in the store."""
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
