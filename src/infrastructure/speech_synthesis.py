"""Synthesize a WAV artifact with the retained VieNeu preset reading voice on the CPU (ADR-227 WP16).

The ``speech`` generation kind reuses the voice lane's own TTS path unchanged: the product voice
manifest the harness already holds (no second lock, no new weights), the bubblewrap ``turbo``
worker (src/infrastructure/voice: VieNeu v3 Turbo, ONNX fp32 on 8 CPU threads, the fixed Truc Ly
preset, no network), the reading policy (prepare_answer) and the native-output verification
(verify_native, read_native). Only preset voices exist; nothing clones a voice.

One job starts one worker in a private directory under the media job root (never /tmp), reads
the owner's words piece by piece (src/application/services/speech_text.py), keeps at most 30 s
of audio at 48 kHz, and always joins the worker and removes the directory. It needs no GPU and
no voice residency, and it refuses to start while the voice group is resident (both would load
the same 8-thread CPU reader). Logs carry codes, counts and durations only, never the words.
"""

import asyncio
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path

from src.application.ports.media_generation import (
    KIND_LIMITS,
    GeneratedMedia,
    GenerationError,
    GenerationRequest,
)
from src.application.services.media_audio import pcm16_wav
from src.application.services.speech_text import speech_pieces

LOGGER = logging.getLogger(__name__)
FLAG = "ASSISTANT_SPEECH_SYNTHESIS_ENABLED"
SAMPLE_RATE = 48000
GAP_SECONDS = 0.25
MAX_SECONDS = KIND_LIMITS["speech"].max_media_seconds
JOB_SECONDS = KIND_LIMITS["speech"].max_job_seconds
# The voice worker's own floor (voice/ipc.py IPCWorker.start) and its per-worker RSS cap.
MIN_AVAILABLE_BYTES = 14 * 1024**3
WORKER_RSS_BYTES = 2 * 1024**3
DIRECTORY_BYTES = 64 * 1024**2
VOICE_TAG = "truc-ly"
READINESS_REASONS = (
    "speech_synthesis_disabled",
    "speech_voice_unavailable",
)
CODES = frozenset(
    {
        "speech_unavailable",
        "speech_busy",
        "speech_request_invalid",
        "speech_text_unsupported",
        "speech_text_too_long",
        "speech_too_long",
        "speech_memory_insufficient",
        "speech_workdir_unavailable",
        "speech_worker_failed",
        "speech_timeout",
        "speech_output_invalid",
    }
)


def flag_enabled(environ):
    """Read the opt-in flag; only exactly "1" turns speech synthesis on."""
    return environ.get(FLAG, "0") == "1"


def model_revision():
    """Return the pinned VieNeu, SDK and codec revisions the voice manifest attests."""
    from src.infrastructure.voice.manifest import PINS

    return "+".join(PINS[key][:12] for key in ("TTS", "TTS_SDK", "codec"))


def quantize(raw):
    """Convert native float32 mono samples to s16 like the voice lane's pcm_wave (no gain change)."""
    import numpy as np

    samples = np.frombuffer(raw, dtype="<f4")
    if (
        not len(samples)
        or not np.isfinite(samples).all()
        or float(np.abs(samples).max()) > 1
    ):
        raise ValueError("speech_samples")
    return (
        np.rint(np.where(samples < 0, samples * 32768, samples * 32767))
        .astype("<i2")
        .tobytes()
    )


def join_pieces(parts, rate=SAMPLE_RATE, gap=GAP_SECONDS):
    """Join s16 pieces with a fixed silence between them and wrap them in one WAV."""
    silence = b"\x00\x00" * round(rate * gap)
    return pcm16_wav(silence.join(parts), rate)


class SpeechRuntime:
    """Stand in for the voice group runtime one IPCWorker needs: root, settings and resource checks."""

    def __init__(self, settings, root, deadline, clock=time.monotonic):
        """Bind the held manifest and the private job directory; nothing starts here."""
        self.settings, self.root = settings, Path(root)
        self.deadline, self.clock = deadline, clock
        self.workers = []
        self.monitor = None

    def check_resources(self):
        """Stop the job past its deadline, over the worker RSS cap or over the directory cap."""
        from src.application.services.voice_pipeline import VoiceError
        from src.infrastructure.voice.resources import process_tree, rss_bytes

        if self.clock() >= self.deadline:
            raise VoiceError("timeout")
        for worker in self.workers:
            process = getattr(worker, "process", None)
            if process is None or process.returncode is not None:
                continue
            if sum(rss_bytes(pid) for pid in process_tree(process.pid)) > (
                WORKER_RSS_BYTES
            ):
                raise VoiceError("dependency_failed")
        total = 0
        for path in self.root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                total += path.stat().st_size
        if total > DIRECTORY_BYTES:
            raise VoiceError("dependency_failed")


def default_worker(runtime):
    """Return the voice lane's own bubblewrap reading worker for this job."""
    from src.infrastructure.voice.ipc import IPCWorker

    return IPCWorker(runtime, "turbo")


def default_verify(result, message, directory, binding):
    """Verify the worker's reading trace and native chunk hashes (voice reading_bridge)."""
    from src.infrastructure.voice.reading_bridge import verify_native

    verify_native(result, message, directory, binding)


def default_read(directory, identity, result):
    """Read and verify the native float/WAV pair (voice resources.read_native)."""
    from src.infrastructure.voice.resources import read_native

    return read_native(directory, identity, result)


def default_prepare(text):
    """Render one piece with the retained reading policy; return the spoken text."""
    from src.infrastructure.voice.reading_policy import prepare_answer

    return prepare_answer(text)[0]


def default_memory():
    """Return MemAvailable in bytes."""
    from src.infrastructure.voice.resources import mem_available

    return mem_available()


class VieNeuSpeechBackend:
    """Make one WAV per job from the owner's words with the pinned preset voice in the voice sandbox."""

    kinds = ("speech",)
    prompt_language = "vi"

    def __init__(
        self,
        *,
        environ=None,
        settings=None,
        voice_idle=None,
        work_root=None,
        worker_factory=default_worker,
        verify=default_verify,
        read=default_read,
        prepare=default_prepare,
        memory_probe=default_memory,
        clock=time.monotonic,
    ):
        """Bind seams only; ``settings()`` returns the harness's loaded voice manifest or None."""
        self.environ = os.environ if environ is None else environ
        self.composed = settings is not None
        self.settings = settings if settings is not None else (lambda: None)
        self.voice_idle = voice_idle if voice_idle is not None else (lambda: True)
        self.work_root = work_root
        self.worker_factory, self.verify, self.read = worker_factory, verify, read
        self.prepare = prepare
        self.memory_probe = memory_probe
        self.clock = clock
        self.lock = asyncio.Lock()

    def timeout_seconds(self, kind="speech"):
        """Return the whole-job bound the job manager applies (300 s)."""
        return JOB_SECONDS

    def readiness(self):
        """Report "configured" when the flag is on and the voice lane is composed."""
        if not flag_enabled(self.environ):
            return False, "speech_synthesis_disabled"
        if not self.composed:
            return False, "speech_voice_unavailable"
        return True, "configured"

    def media_work_root(self):
        """Return the media job directory (ASSISTANT_MEDIA_JOB_DIR or ~/.cache/aevra/media-jobs)."""
        if self.work_root is not None:
            return Path(self.work_root)
        from src.infrastructure.media_mux import default_work_root

        return default_work_root(self.environ)

    def report(self, progress, phase, step=None, total=None):
        """Forward one progress event; a failing sink never fails the job."""
        if progress is None:
            return
        try:
            progress(phase, step, total)
        except Exception:
            LOGGER.warning("speech_progress_sink_failed")

    def spoken_pieces(self, text):
        """Split and render the owner's words before any worker starts."""
        try:
            pieces = speech_pieces(text)
        except ValueError as error:
            raise GenerationError(
                "speech_text_too_long"
                if str(error) == "speech_text_too_long"
                else "speech_text_unsupported"
            ) from None
        spoken = []
        for piece in pieces:
            try:
                spoken.append(self.prepare(piece))
            except ValueError:
                raise GenerationError("speech_text_unsupported") from None
        return tuple(spoken)

    def make_job_dir(self):
        """Create the private job directory with the passwd/group files the voice sandbox binds."""
        from src.infrastructure.media_mux import MediaMuxError, private_dir

        root = self.media_work_root()
        try:
            os.close(private_dir(root))
            workdir = Path(tempfile.mkdtemp(prefix="speech-", dir=root))
        except (MediaMuxError, OSError):
            raise GenerationError("speech_workdir_unavailable") from None
        os.chmod(workdir, 0o700)
        for name, line in (
            (
                "passwd",
                f"asr-evaluation:x:{os.getuid()}:{os.getgid()}:voice:/tmp:/bin/false\n",
            ),
            ("group", f"asr-evaluation:x:{os.getgid()}:\n"),
        ):
            descriptor = os.open(
                workdir / name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
            )
            with os.fdopen(descriptor, "w") as stream:
                stream.write(line)
        return workdir

    @staticmethod
    def erase(directory, identity):
        """Delete one piece's native files as soon as they are read."""
        try:
            for path in Path(directory).iterdir():
                if path.name.startswith(identity) and not path.is_dir():
                    path.unlink()
        except OSError:
            LOGGER.warning("speech_native_erase_failed")

    async def synthesize(self, worker, settings, spoken, progress):
        """Read every piece through the worker; return the s16 pieces and their sample count."""
        from src.application.services.voice_pipeline import VoiceError
        from src.infrastructure.voice.reading_policy import VOICE

        parts, samples = [], 0
        budget = MAX_SECONDS * SAMPLE_RATE
        for index, text in enumerate(spoken):
            self.report(progress, "synthesizing", index, len(spoken))
            identity = f"speech-{index}"
            message = dict(op="synthesize", id=identity, text=text, voice=VOICE)
            try:
                result = await worker.call(message)
            except VoiceError as error:
                raise GenerationError(
                    "speech_timeout"
                    if error.code == "timeout"
                    else "speech_worker_failed"
                ) from None
            native = Path(worker.directory) / "native"
            try:
                self.verify(result, message, native, settings.value["reading_binding"])
                if result.get("sample_rate") != SAMPLE_RATE:
                    raise ValueError("speech_rate")
                raw = self.read(native, identity, result)
                pcm = quantize(raw)
            except (KeyError, TypeError, ValueError):
                raise GenerationError("speech_output_invalid") from None
            finally:
                self.erase(native, identity)
            samples += len(pcm) // 2 + (
                round(SAMPLE_RATE * GAP_SECONDS) if parts else 0
            )
            if samples > budget:
                raise GenerationError("speech_too_long")
            parts.append(pcm)
        self.report(progress, "synthesizing", len(spoken), len(spoken))
        return parts, samples

    async def close_worker(self, worker, force):
        """Join the worker's process group whatever happened; a close failure is only logged."""
        from src.application.services.web_fetch_tasks import finish_owned, spawn_owned

        if worker is None:
            return
        try:
            await finish_owned(spawn_owned(worker.close(force=force)))
        except BaseException:
            LOGGER.warning("speech_worker_close_failed")

    async def run_job(self, request, progress):
        """Start one reading worker, read every piece, join the worker and remove the directory."""
        from src.application.services.voice_pipeline import VoiceError
        from src.infrastructure.voice.resources import joined_io

        settings = self.settings()
        if settings is None:
            raise GenerationError("speech_unavailable")
        spoken = self.spoken_pieces(request.speech_text)
        available = self.memory_probe()
        if available is None or available < MIN_AVAILABLE_BYTES:
            LOGGER.warning("speech_synthesis_refused reason=memory")
            raise GenerationError("speech_memory_insufficient")
        try:
            await joined_io(settings.verify)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.warning("speech_synthesis_refused reason=voice_manifest")
            raise GenerationError("speech_unavailable") from None
        workdir = self.make_job_dir()
        started = self.clock()
        runtime = SpeechRuntime(settings, workdir, started + JOB_SECONDS, self.clock)
        worker, code, force = None, "speech_worker_failed", True
        try:
            worker = self.worker_factory(runtime)
            runtime.workers.append(worker)
            self.report(progress, "loading")
            try:
                await worker.start()
            except VoiceError as error:
                raise GenerationError(
                    "speech_timeout"
                    if error.code == "timeout"
                    else "speech_worker_failed"
                ) from None
            parts, samples = await self.synthesize(worker, settings, spoken, progress)
            content = join_pieces(parts)
            code, force = "ok", False
        except GenerationError as error:
            code = error.code
            raise
        except asyncio.CancelledError:
            code = "cancelled"
            raise
        except (OSError, ValueError):
            code = "speech_worker_failed"
            raise GenerationError(code) from None
        finally:
            await self.close_worker(worker, force)
            shutil.rmtree(workdir, ignore_errors=True)
            if workdir.exists():
                LOGGER.warning("speech_job_cleanup_incomplete")
            LOGGER.info(
                "speech_synthesis_finished code=%s pieces=%d ms=%d",
                code,
                len(spoken),
                int((self.clock() - started) * 1000),
            )
        from src.infrastructure.voice.reading_policy import MODEL

        details = dict(
            sample_rate=SAMPLE_RATE,
            channels=1,
            duration_seconds=round(samples / SAMPLE_RATE, 4),
            pieces=len(spoken),
            voice=VOICE_TAG,
            device="cpu",
            seconds=round(self.clock() - started, 3),
        )
        return GeneratedMedia(
            content, "audio/wav", MODEL, model_revision(), details=details
        )

    async def generate(self, request, *, inputs=(), progress=None):
        """Return one verified WAV or raise a finite GenerationError; cancellation joins the worker."""
        if (
            not isinstance(request, GenerationRequest)
            or request.kind != "speech"
            or request.speech_text is None
            or inputs
        ):
            raise GenerationError("speech_request_invalid")
        if self.lock.locked() or not self.voice_idle():
            raise GenerationError("speech_busy")
        async with self.lock:
            ready, reason = self.readiness()
            if not ready:
                LOGGER.warning("speech_synthesis_refused reason=%s", reason)
                raise GenerationError("speech_unavailable")
            return await self.run_job(request, progress)


def create_speech_backend(environ=None, *, settings=None, **options):
    """Build the backend only with the flag on and the voice lane composed; else None and the reason.

    With ASSISTANT_SPEECH_SYNTHESIS_ENABLED unset or 0 nothing is read besides the flag.
    """
    source = os.environ if environ is None else environ
    if not flag_enabled(source):
        reason = "speech_synthesis_disabled"
    elif settings is None:
        reason = "speech_voice_unavailable"
    else:
        reason = None
    LOGGER.info(
        "speech_synthesis_readiness ready=%s reason=%s",
        reason is None,
        reason or "configured",
    )
    if reason is not None:
        return None, reason
    return VieNeuSpeechBackend(
        environ=source, settings=settings, **options
    ), "configured"
