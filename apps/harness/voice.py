"""Compose dictation and read-aloud voice into the product harness behind its browser boundary (ADR-201 S4)."""

import asyncio
import hashlib
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from apps.api.core.conversation_auth import authenticate_principal, load_principals
from apps.api.voice_identity import Actor
from apps.api.voice_routes import bounded_body, operation_id, strict_object
from apps.harness.attachments import AttachmentRoute, disconnected
from apps.harness.service import CorePausedError, HarnessError
from src.application.services.gpu_admission import (
    AdmissionBusy,
    CorePaused,
    GPUAdmission,
)
from src.application.services.voice_pipeline import VoiceError
from src.application.services.voice_session import PRODUCT_BUDGETS, VoiceSession
from src.application.services.web_fetch_tasks import finish_owned, spawn_owned
from src.infrastructure.voice.audio import decode_wave
from src.infrastructure.voice.manifest import PRODUCT, VoiceManifest

LOGGER = logging.getLogger(__name__)
PURPOSE_ENV = "ASSISTANT_VOICE_PURPOSE"
MANIFEST_ENV = "ASSISTANT_VOICE_MANIFEST"
WORKERS_ENV = "WEB_CONCURRENCY"
# Canonical 16 kHz mono 16-bit WAV of at most 20 s (voice_routes.py turn limit).
MAX_WAV_BYTES = 640044
# The reading policy refuses longer text (reading_policy.py:60).
MAX_SPEAK_BYTES = 2048
# JSON escaping can grow 2048 UTF-8 bytes to at most 6 bytes per input byte.
SPEAK_BODY_BYTES = 6 * MAX_SPEAK_BYTES + 64
CANCEL_BODY_BYTES = 128
MAX_RECORD_SECONDS = 20
WATCH_SECONDS = 1
STATUS_BY_CODE = {
    "invalid_input": 422,
    "no_speech": 422,
    "busy": 409,
    "gpu_busy": 409,
    "closed": 409,
    "timeout": 504,
    "invalid_result": 502,
    "dependency_failed": 503,
}
PRIVATE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


class VoiceConfigurationError(RuntimeError):
    """Refuse an enabled voice composition whose explicit preconditions do not hold."""


def voice_configuration():
    """Return the manifest path once the single-worker product purpose is explicitly configured."""
    if os.environ.get(WORKERS_ENV) != "1":
        raise VoiceConfigurationError("voice_requires_single_worker")
    if os.environ.get(PURPOSE_ENV) != PRODUCT:
        raise VoiceConfigurationError("voice_product_purpose_required")
    manifest = os.environ.get(MANIFEST_ENV, "")
    if not manifest or not Path(manifest).is_absolute():
        raise VoiceConfigurationError("voice_manifest_required")
    if not os.environ.get("ASSISTANT_AUTH_FILE"):
        raise VoiceConfigurationError("voice_auth_file_required")
    return Path(manifest)


def stack_llama_port():
    """Return the active profile's loopback llama port, or None when the configuration is unreadable."""
    from apps.api.core.deployment import active_profile
    from apps.api.core.model_config import ModelConfigError, get_model_profile

    try:
        parsed = urlsplit(get_model_profile(active_profile())["base_url"])
        return parsed.port or (443 if parsed.scheme == "https" else 80)
    except (ModelConfigError, ValueError):
        LOGGER.warning("harness_voice_llama_port_unavailable")
        return None


def native_runtime(settings, owner, admission, lease):
    """Bind the product manifest to one native dictation and read-aloud group."""
    from src.infrastructure.voice.native import NativeRuntime

    return NativeRuntime(settings, owner, admission, lease, stack_llama_port())


def credential_valid(actor):
    """Revalidate the exact credential digest to principal binding on every voice action."""
    try:
        principals = load_principals(Path(os.environ["ASSISTANT_AUTH_FILE"]))
        return principals.get(actor.credential) == actor.principal
    except (OSError, ValueError, TypeError, KeyError):
        LOGGER.warning("harness_voice_identity_store_unavailable")
        return False


class HarnessGPUAdmission(GPUAdmission):
    """Voice residency admission that also lends short GPU leases to image jobs (ADR-204, ADR-228).

    Voice and the local image worker share one GPU. While an image job holds the short lease,
    voice Prepare is refused with the existing AdmissionBusy (voice_gpu_busy); while voice is
    resident, running inference or quarantined, no short lease is lent and the image job uses the
    CPU. Without a short or exclusive lease every voice decision is exactly the parent's. The
    exclusive kind exists only after configure_exclusive() (ASSISTANT_GPU_EXCLUSIVE_JOBS=1).
    """

    @property
    def image_lease(self):
        """The outstanding short lease (the image job's), kept under its ADR-204 name."""
        return self.short

    def acquire(self):
        """Refuse voice residency while an image GPU job holds the lease, else defer to the parent."""
        if self.short is not None:
            # A short lease is an image job's unless its holder names another borrower
            # (the ADR-224 §9.3 GPU reranker).
            holder = getattr(self.short, "holder", None)
            LOGGER.warning(
                "gpu_residency_denied reason=%s",
                "rag_rerank" if holder == "rag_rerank" else "image_job",
            )
            raise AdmissionBusy("gpu_busy")
        return super().acquire()

    def try_image_lease(self):
        """Lend the GPU to one image job without waiting; None when voice holds or may hold it."""
        lease = self.grant_short()
        if lease is None:
            LOGGER.info("gpu_image_lease_denied")
            return None
        LOGGER.info("gpu_image_lease_acquired")
        return lease

    def release_image_lease(self, lease):
        """Return the exact image lease; a stale or foreign token changes nothing."""
        if lease is None or lease is not self.short:
            LOGGER.warning("gpu_image_lease_release_mismatch")
            return
        self.short = None
        LOGGER.info("gpu_image_lease_released")


class HarnessVoice:
    """Own the product manifest, a residency-only GPU lease and one voice session for the harness."""

    def __init__(self, manifest, runtime_factory=None, *, clock=None):
        """Create the session without opening the manifest or loading any model."""
        self.manifest_path = manifest
        self.runtime_factory = runtime_factory or native_runtime
        self.settings = self.watcher = None
        # Residency lease only: chat inference paths are never bound to this coordinator. The
        # image backend borrows it as its GPU coordinator (ADR-204).
        self.admission = HarnessGPUAdmission()
        self.service = VoiceSession(
            self.build_runtime,
            self.admission,
            credential_valid,
            PRODUCT_BUDGETS,
            clock=clock,
        )

    def build_runtime(self, owner, admission, lease):
        """Bind the loaded product manifest to one explicitly prepared group."""
        if self.settings is None:
            raise VoiceError("closed")
        return self.runtime_factory(self.settings, owner, admission, lease)

    def capabilities(self):
        """Publish the composed modes; voice conversation stays disabled (ADR-201 §2.2 C)."""
        return dict(
            enabled=True,
            dictation=True,
            read_aloud=True,
            conversation=False,
            language="vi",
            max_record_seconds=MAX_RECORD_SECONDS,
            max_wav_bytes=MAX_WAV_BYTES,
            max_speak_bytes=MAX_SPEAK_BYTES,
            idle_release_seconds=PRODUCT_BUDGETS.idle_seconds,
            integrity="stat_signature",
        )

    async def start(self):
        """Open and lock the product manifest, then start the revocation and idle watchdog."""
        self.settings = await asyncio.to_thread(
            VoiceManifest.load, self.manifest_path, (PRODUCT,), True
        )
        self.watcher = spawn_owned(self.service.watch(WATCH_SECONDS))
        LOGGER.info("harness_voice_started purpose=%s", PRODUCT)

    async def close(self):
        """Join voice work and release the manifest lock only after verified retirement."""
        if self.watcher is not None:
            # The watchdog may be inside stop(); cancelling it there would interrupt retirement, so
            # close admission, wake it and let it finish its pass.
            self.service.stop_watch()
            await asyncio.gather(self.watcher, return_exceptions=True)
            self.watcher = None
        try:
            await finish_owned(spawn_owned(self.service.close()))
        finally:
            if self.service.runtime is None and not self.admission.poisoned:
                if self.settings is not None:
                    self.settings.close()
                LOGGER.info("harness_voice_closed")
            else:
                # Keep the manifest lock so no other process starts voice beside unjoined workers.
                self.admission.quarantine()
                LOGGER.error("harness_voice_shutdown_quarantined")


class VoiceRoute(AttachmentRoute):
    """Keep the harness principal, audit and streaming-body policy and map voice failures to finite codes."""

    def guarded_handler(self):
        """Translate voice lifecycle and residency failures before the audit log records the status."""
        guarded = super().guarded_handler()

        async def translated(request: Request):
            """Return voice failures as harness errors so status codes are audited exactly."""
            try:
                return await guarded(request)
            except VoiceError as error:
                raise HarnessError(
                    "voice_" + error.code, STATUS_BY_CODE.get(error.code, 409)
                ) from None
            except CorePaused as error:
                # ADR-228: CORE is paused for an exclusive GPU job; voice waits like chat.
                raise CorePausedError(error.retry_after) from None
            except AdmissionBusy:
                raise HarnessError("voice_gpu_busy", 409) from None

        return translated


router = APIRouter(prefix="/api/v1/harness/voice", route_class=VoiceRoute)


async def voice_actor(request):
    """Resolve the browser session actor or the local bearer credential before any body is read."""
    voice = getattr(request.app.state, "harness_voice", None)
    if voice is None:
        raise HarnessError("voice_unavailable", 503)
    actor = getattr(request.state, "ui_actor", None)
    if actor is None:
        principal = await authenticate_principal(request)
        token = request.headers["authorization"].partition(" ")[2]
        actor = Actor(principal, hashlib.sha256(token.encode()).hexdigest())
    return actor, voice.service


def operation_header(request):
    """Accept exactly one canonical random operation identifier header."""
    values = request.headers.getlist("x-voice-id")
    if len(values) != 1:
        raise VoiceError("invalid_input")
    return operation_id(values[0])


def media_type(request):
    """Return the single declared media type without parameters."""
    values = request.headers.getlist("content-type")
    if len(values) != 1:
        raise VoiceError("invalid_input")
    return values[0].split(";", 1)[0].strip().lower()


async def json_fields(request, limit, fields):
    """Read one bounded duplicate-free JSON object with exactly the given fields."""
    if media_type(request) != "application/json":
        raise VoiceError("invalid_input")
    try:
        value = strict_object(await bounded_body(request, limit))
        if type(value) is not dict or set(value) != fields:
            raise ValueError()
    except (ValueError, UnicodeError, RecursionError):
        raise VoiceError("invalid_input") from None
    return value


async def submitted(service, actor, operation, read_body, request, kind):
    """Run one admitted operation, cancel it on client disconnect and report a cancel as a finite code."""
    watch = None

    async def body():
        """Read the body, then start listening for the disconnect on the same receive channel."""
        nonlocal watch
        value = await read_body()
        watch = spawn_owned(disconnected(request))
        return value

    async def gone():
        """Report a disconnect seen by the listener; Request.is_disconnected misses it behind middleware."""
        return watch is not None and watch.done()

    try:
        return await service.submit(actor, operation, body, gone, kind=kind)
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise
        LOGGER.info("harness_voice_operation_cancelled kind=%s", kind)
        raise HarnessError("voice_cancelled", 409) from None
    finally:
        if watch is not None:
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)


@router.get("/status")
async def voice_status(request: Request):
    """Return readiness, remaining budgets and the last release reason without loading models."""
    actor, service = await voice_actor(request)
    voice = request.app.state.harness_voice
    return JSONResponse(
        dict(service.status(actor), capabilities=voice.capabilities()),
        headers=PRIVATE,
    )


@router.post("/prepare")
async def voice_prepare(request: Request):
    """Reserve residency and start loading only after an explicit empty-body owner action."""
    actor, service = await voice_actor(request)
    service.authorize(actor)
    await bounded_body(request, 0)
    await service.prepare(actor)
    return JSONResponse(service.status(actor), status_code=202, headers=PRIVATE)


@router.post("/release")
async def voice_release(request: Request):
    """Join any in-flight work and release this owner's group ("Tắt giọng nói")."""
    actor, service = await voice_actor(request)
    service.authorize(actor)
    await bounded_body(request, 0)
    await service.release(actor)
    return JSONResponse({"code": "released"}, headers=PRIVATE)


@router.post("/transcribe")
async def voice_transcribe(request: Request):
    """Run VAD and ASR on one bounded canonical WAV; the transcript is returned, never sent to chat."""
    actor, service = await voice_actor(request)
    service.authorize(actor)
    if media_type(request) != "audio/wav":
        raise VoiceError("invalid_input")
    operation = operation_header(request)

    async def read_body():
        """Admit the body only for the already reserved owner operation."""
        raw = await bounded_body(request, MAX_WAV_BYTES)
        decode_wave(raw)
        return raw

    value = await submitted(service, actor, operation, read_body, request, "transcribe")
    return JSONResponse(value, headers=PRIVATE)


@router.post("/speak")
async def voice_speak(request: Request):
    """Read one bounded text chunk aloud with the pinned reading voice and return a WAV."""
    actor, service = await voice_actor(request)
    service.authorize(actor)
    if media_type(request) != "application/json":
        raise VoiceError("invalid_input")
    operation = operation_header(request)

    async def read_body():
        """Admit one text chunk within the reading policy's byte bound."""
        text = (await json_fields(request, SPEAK_BODY_BYTES, {"text"}))["text"]
        try:
            size = len(text.encode()) if type(text) is str else 0
        except UnicodeError:
            # JSON admits lone surrogates; refuse them as input instead of failing the group.
            size = 0
        if not 0 < size <= MAX_SPEAK_BYTES:
            raise VoiceError("invalid_input")
        return text

    value = await submitted(service, actor, operation, read_body, request, "speak")
    return JSONResponse(value, headers=PRIVATE)


@router.post("/cancel")
async def voice_cancel(request: Request):
    """Cancel this owner's matching operation, or remember an early cancel for it."""
    actor, service = await voice_actor(request)
    service.authorize(actor)
    value = await json_fields(request, CANCEL_BODY_BYTES, {"id"})
    await service.cancel(actor, operation_id(value["id"]))
    return JSONResponse({"code": "cancelled"}, headers=PRIVATE)


def compose_voice(app, *, runtime_factory=None):
    """Attach voice routes and state to the harness app; the caller starts and closes the returned owner."""
    voice = HarnessVoice(voice_configuration(), runtime_factory)
    app.state.harness_voice = voice
    app.state.voice_composed = True
    app.include_router(router)
    LOGGER.info("harness_voice_composed modes=dictation,read_aloud conversation=False")
    return voice
