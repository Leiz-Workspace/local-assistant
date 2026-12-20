"""Own one resident, bounded, credential-free Stage A reranker CPU worker (ADR-224).

The worker (``scripts/rag_reranker_worker.py``) verifies the pinned artifacts of its profile
(default ``configs/reranker-stage-a-qwen3-0.6b.json``, model kind ``qwen3_yes_no``), loads
the tokenizer and the bfloat16 CPU model once, then answers one line-delimited JSON request
at a time: a query and up to MAX_DOCUMENTS passages in, one relevance probability in [0, 1]
and one exact pair token count per passage out. A pair over the profile's token cap is a
refusal (``rerank_token_limit``), never a truncation.

The lifecycle follows ``qwen_query_worker.QwenQueryWorker``: started lazily (nothing runs
while ASSISTANT_RAG_RERANK is off, because no owner is created), requests serialized by an
asyncio lock, the process group killed and reaped on timeout, cancellation, an invalid reply,
idle expiry and shutdown, a failed start not retried for RETRY_SECONDS, and a start admitted
only with the worker's address-space cap plus a margin of available memory. The worker is
forced onto the CPU (CUDA_VISIBLE_DEVICES empty) and watches this process through a pidfd.

A worker whose lifetime CPU time nears its RLIMIT_CPU retires itself between requests: its
last reply carries ``"retire": true`` and it exits. The host returns that reply's scores,
reaps the worker and starts a replacement in the background, outside any request. While a
batch or a (re)start is in progress ``busy`` is true, so the retrieval hook can keep the
dense order at once instead of queueing behind it (retrieval_rerank ``rerank_busy``).

Model arms (ADR-224 §9): ASSISTANT_RAG_RERANK_MODEL picks a pinned profile from RERANK_MODELS
(default ``qwen3-reranker-0.6b``, the profile above); the profile's ``runtime`` picks the
isolated uv environment (``WORKERS``). ASSISTANT_RAG_RERANK_DEVICE=gpu-lease
(default ``cpu``) runs the worker on the GPU only while it holds a short GPU lease
(``LeasedReranker``); a refused lease keeps the dense order (``rerank_gpu_unavailable``) or,
with ASSISTANT_RAG_RERANK_GPU_FALLBACK=cpu, scores on the CPU worker.
"""

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import shutil
import signal
import weakref
from pathlib import Path

from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure.qwen_embedding import available_memory_bytes, join_task
from src.infrastructure.qwen_query_worker import _group_is_ours, _retrieve

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
WORKER = ROOT / "scripts/rag_reranker_worker.py"
PROFILE = ROOT / "configs/reranker-stage-a-qwen3-0.6b.json"
PROTOCOL = "rag-rerank-v1"
MAX_DOCUMENTS = 12
# 12 passages of at most 8 KiB plus a 4 KiB query, JSON-escaped (scripts side: 256 KiB).
MAX_REQUEST_BYTES = 256 * 1024
MAX_REPLY_BYTES = 16 * 1024
# Provisional until the ADR-224 measurement: D27 measured 2.12 s p50 for 10 pairs of 256-byte
# passages with 2 threads; live chunks are up to 2048 bytes. The caller's own budget
# (retrieval_rerank.RERANK_SECONDS) is the same.
REQUEST_SECONDS = 10.0
# Digest of 1.19 GB plus load from a cold page cache.
START_SECONDS = 180.0
IDLE_SECONDS = 1800.0
RETRY_SECONDS = 60.0
# Keep equal to scripts/rag_reranker_worker.py MEMORY_BYTES (D27 measured RSS about
# 1.6 GiB for this model in bfloat16).
WORKER_MEMORY_BYTES = 5 * 1024**3
MIN_AVAILABLE_MEMORY_BYTES = WORKER_MEMORY_BYTES + 512 * 1024**2
IDLE_ENV = "ASSISTANT_RAG_RERANK_IDLE_SECONDS"
MODEL_ENV = "ASSISTANT_RAG_RERANK_MODEL"
DEVICE_ENV = "ASSISTANT_RAG_RERANK_DEVICE"
GPU_FALLBACK_ENV = "ASSISTANT_RAG_RERANK_GPU_FALLBACK"
GPU_IDLE_ENV = "ASSISTANT_RAG_RERANK_GPU_IDLE_SECONDS"
DEFAULT_MODEL = "qwen3-reranker-0.6b"
# Model id -> pinned profile (configs/reranker-<id>.json; the default keeps its ADR-224 name,
# whose SHA-256 ADR-224 §2.2 pins).
RERANK_MODELS = {
    "qwen3-reranker-0.6b": "configs/reranker-stage-a-qwen3-0.6b.json",
    "qwen3-vl-reranker-2b": "configs/reranker-qwen3-vl-reranker-2b.json",
    "llama-nemotron-rerank-1b-v2": "configs/reranker-llama-nemotron-rerank-1b-v2.json",
    "nemotron-3.5-rerank-1b": "configs/reranker-nemotron-3.5-rerank-1b.json",
}
DEVICE_MODES = ("cpu", "gpu-lease")
GPU_FALLBACKS = ("none", "cpu")
# (profile runtime, device) -> isolated uv script. Each pins its own torch/transformers.
WORKERS = {
    ("transformers-4.57", "cpu"): ROOT / "scripts/rag_reranker_worker.py",
    ("transformers-4.57", "cuda"): ROOT / "scripts/rag_reranker_worker_cuda.py",
    ("transformers-5.20", "cpu"): ROOT / "scripts/rag_reranker_worker_tf5.py",
    ("transformers-5.20", "cuda"): ROOT / "scripts/rag_reranker_worker_tf5_cuda.py",
}
# A GPU worker holds the short lease for its whole life, so it stops soon after the last
# batch and gives the GPU back to voice; a CUDA start also needs more time (load + copy).
GPU_IDLE_SECONDS = 30.0
GPU_START_SECONDS = 240.0
GPU_INDEX = 0
# A CUDA worker that idles out without scoring one batch (queries sparser than the idle
# period) blocks the next background start this long, so sparse traffic does not keep
# taking the lease for nothing (ADR-224 §9.5).
GPU_COOLDOWN_SECONDS = 300.0
# CUDA context, activations of one micro-batch and allocator slack on top of the weights.
GPU_VRAM_MARGIN_MIB = 2048
# Names the short lease in the GPU admission (/status, voice refusal log).
LEASE_HOLDER = "rag_rerank"
REFUSALS = ("rerank_input_invalid", "rerank_token_limit")
FINGERPRINT = re.compile(r"[0-9a-f]{64}")
KIND = re.compile(r"[a-z0-9_]{1,64}")


def idle_seconds_setting(environ=None):
    """Read the idle shutdown period; 0 disables it, anything malformed uses the default."""
    environ = os.environ if environ is None else environ
    value = environ.get(IDLE_ENV)
    if value is None:
        return IDLE_SECONDS
    try:
        seconds = float(value)
    except ValueError:
        seconds = -1.0
    if not 0 <= seconds <= 7 * 24 * 3600:
        logger.warning("rag_rerank_worker_idle_setting_invalid")
        return IDLE_SECONDS
    return seconds


def profile_identity(path=PROFILE):
    """Return (SHA-256 of the profile bytes, token cap, thread count, kind, candidate cap)."""
    raw = Path(path).read_bytes()
    profile = json.loads(raw)
    if not isinstance(profile, dict):
        raise ValueError("reranker_profile_invalid")
    tokens, threads = profile.get("max_pair_tokens"), profile.get("threads")
    kind, candidates = profile.get("kind"), profile.get("max_candidates")
    if (
        not isinstance(kind, str)
        or not KIND.fullmatch(kind)
        or type(tokens) is not int
        or not 8 <= tokens <= 8192
        or type(threads) is not int
        or not 1 <= threads <= 16
        or type(candidates) is not int
        or not 1 <= candidates <= MAX_DOCUMENTS
    ):
        raise ValueError("reranker_profile_invalid")
    return hashlib.sha256(raw).hexdigest(), tokens, threads, kind, candidates


def setting(environ, name, allowed, default):
    """Read one enumerated setting; anything else logs and uses the default."""
    value = environ.get(name)
    if value is None or value == "":
        return default
    if value not in allowed:
        logger.warning("rag_rerank_setting_invalid name=%s", name)
        return default
    return value


def model_setting(environ=None):
    """ASSISTANT_RAG_RERANK_MODEL: a known model id, or None for an unknown one (fail closed)."""
    environ = os.environ if environ is None else environ
    value = environ.get(MODEL_ENV) or DEFAULT_MODEL
    if value not in RERANK_MODELS:
        logger.warning("rag_rerank_model_unknown")
        return None
    return value


def device_setting(environ=None):
    """ASSISTANT_RAG_RERANK_DEVICE: "cpu" (default) or "gpu-lease"."""
    environ = os.environ if environ is None else environ
    return setting(environ, DEVICE_ENV, DEVICE_MODES, "cpu")


def gpu_fallback_setting(environ=None):
    """ASSISTANT_RAG_RERANK_GPU_FALLBACK: "none" (default: keep the dense order) or "cpu"."""
    environ = os.environ if environ is None else environ
    return setting(environ, GPU_FALLBACK_ENV, GPU_FALLBACKS, "none")


def gpu_idle_setting(environ=None):
    """Idle seconds before a GPU worker stops and returns its lease (1..600, default 30)."""
    environ = os.environ if environ is None else environ
    value = environ.get(GPU_IDLE_ENV)
    if value is None:
        return GPU_IDLE_SECONDS
    try:
        seconds = float(value)
    except ValueError:
        seconds = -1.0
    if not 1 <= seconds <= 600:
        logger.warning("rag_rerank_setting_invalid name=%s", GPU_IDLE_ENV)
        return GPU_IDLE_SECONDS
    return seconds


def model_profile(model_id):
    """The committed profile path of one model id."""
    return ROOT / RERANK_MODELS[model_id]


def profile_runtime(path=PROFILE):
    """Return (runtime, memory_bytes, devices) of a profile, bounded like the worker checks."""
    profile = json.loads(Path(path).read_bytes())
    if not isinstance(profile, dict):
        raise ValueError("reranker_profile_invalid")
    runtime = profile.get("runtime", "transformers-4.57")
    memory = profile.get("memory_bytes", WORKER_MEMORY_BYTES)
    devices = profile.get("devices", ["cpu"])
    if (
        not isinstance(devices, list)
        or "cpu" not in devices
        or not set(devices) <= {"cpu", "cuda"}
        or type(memory) is not int
        or not 1024**3 <= memory <= 16 * 1024**3
        or (runtime, "cpu") not in WORKERS
    ):
        raise ValueError("reranker_profile_invalid")
    return runtime, memory, tuple(devices)


def worker_environment(
    threads,
    *,
    profile=None,
    model_dir=None,
    device="cpu",
    gpu_index=None,
    memory_bytes=None,
):
    """Return the credential-free offline environment with exact parent supervision.

    A CPU worker gets an empty GPU list; a CUDA worker exactly ``gpu_index``.
    """
    if device not in ("cpu", "cuda") or (device == "cuda") != (gpu_index is not None):
        raise ValueError("rerank_device_invalid")
    env = dict(
        PATH=os.environ.get("PATH", "/usr/bin:/bin"),
        LANG="C.UTF-8",
        PYTHONPATH=str(ROOT),
        OPENBLAS_NUM_THREADS="1",
        OMP_NUM_THREADS=str(threads),
        # Fewer malloc arenas keep the address space well inside the worker's cap.
        MALLOC_ARENA_MAX="2",
        TOKENIZERS_PARALLELISM="false",
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        HF_HUB_DISABLE_IMPLICIT_TOKEN="1",
        CUDA_VISIBLE_DEVICES="" if gpu_index is None else str(int(gpu_index)),
        UV_CACHE_DIR=str(Path.home() / ".cache/uv"),
        UV_PYTHON_DOWNLOADS="never",
        QWEN_INGESTION_PARENT_PID=str(os.getpid()),
        QWEN_INGESTION_PARENT_START=Path("/proc/self/stat")
        .read_text()
        .rsplit(")", 1)[1]
        .split()[19],
    )
    if profile is not None:
        # Absolute: the worker's own PROFILE default is the committed stage-a file, and a
        # relative path would silently fall back to it when the child resolves it elsewhere.
        env["RAG_RERANK_PROFILE"] = str(Path(profile).resolve())
    if model_dir is not None:
        env["RAG_RERANK_MODEL_DIR"] = str(model_dir)
    if device == "cuda":
        env["RAG_RERANK_DEVICE"] = "cuda"
        env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
    if memory_bytes is not None:
        env["RAG_RERANK_MEMORY_BYTES"] = str(int(memory_bytes))
    return env


class _Refused(Exception):
    """A well-formed worker refusal that leaves the worker usable."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def parse_reply(line, identifier, count, max_tokens):
    """Return (scores, token counts, retire) for one reply; raise _Refused or ValueError.

    ``retire`` is True only when a scored reply carries ``"retire": true`` (the worker exits
    after it); any other value of that key is invalid.
    """
    if len(line) > MAX_REPLY_BYTES or not line.endswith(b"\n"):
        raise ValueError("rerank_reply_size")
    reply = json.loads(line)
    if not isinstance(reply, dict):
        raise ValueError("rerank_reply_shape")
    if set(reply) == {"id", "error"}:
        if type(reply["id"]) is int and reply["id"] == identifier:
            if reply["error"] in REFUSALS:
                raise _Refused(reply["error"])
        raise ValueError("rerank_reply_error")
    retire = reply.get("retire", False)
    if (
        set(reply) - {"retire"} != {"id", "scores", "tokens"}
        or retire is not True
        and "retire" in reply
        or type(reply["id"]) is not int
        or reply["id"] != identifier
        or not isinstance(reply["scores"], list)
        or not isinstance(reply["tokens"], list)
        or len(reply["scores"]) != count
        or len(reply["tokens"]) != count
        or any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not 0.0 <= value <= 1.0
            for value in reply["scores"]
        )
        or any(
            type(value) is not int or not 1 <= value <= max_tokens
            for value in reply["tokens"]
        )
    ):
        raise ValueError("rerank_reply_identity")
    return (
        [float(value) for value in reply["scores"]],
        list(reply["tokens"]),
        retire is True,
    )


class RerankWorker:
    """Serialize rerank batches through one lazily started resident CPU worker."""

    def __init__(
        self,
        *,
        argv=None,
        profile=None,
        model_dir=None,
        request_seconds=REQUEST_SECONDS,
        start_seconds=START_SECONDS,
        idle_seconds=None,
        retry_seconds=RETRY_SECONDS,
        min_available_bytes=None,
        memory=available_memory_bytes,
        device="cpu",
        gpu_index=None,
        on_stopped=None,
        restart_on_retire=True,
    ):
        """Pin the profile bytes now; nothing is started until the first use.

        ``device`` "cuda" needs ``gpu_index`` and a profile that allows CUDA; such a worker is
        owned by a ``LeasedReranker``, which passes ``on_stopped`` (called once per stopped
        worker process, to return the GPU lease) and ``restart_on_retire=False``.
        """
        self.profile = None if profile is None else Path(profile)
        path = PROFILE if profile is None else profile
        (
            self.profile_sha256,
            self.max_tokens,
            self.threads,
            self.kind,
            self.max_candidates,
        ) = profile_identity(path)
        self.runtime, self.memory_bytes, devices = profile_runtime(path)
        if device not in devices or (device == "cuda") != (gpu_index is not None):
            raise ValueError("reranker_device_unavailable")
        self.device, self.gpu_index = device, gpu_index
        self.worker = WORKERS[(self.runtime, device)]
        self.on_stopped = on_stopped
        self.restart_on_retire = restart_on_retire
        self.model_dir = model_dir
        self.argv = argv
        self.request_seconds = request_seconds
        self.start_seconds = start_seconds
        self.idle_seconds = (
            idle_seconds_setting() if idle_seconds is None else idle_seconds
        )
        self.retry_seconds = retry_seconds
        self.min_available_bytes = (
            self.memory_bytes + 512 * 1024**2
            if min_available_bytes is None
            else min_available_bytes
        )
        self.memory = memory
        self.lock = asyncio.Lock()
        self.process = None
        self.ready = False
        self.closed = False
        self.starts = 0
        self.retirements = 0
        self.batches = 0
        self.fingerprint = None
        self._starting = None
        self._idle = None
        self._failed_at = None
        self._sequence = 0
        self._last_used = 0.0
        self._signalled = weakref.WeakSet()
        self._reported = weakref.WeakSet()
        # Called before a worker process is spawned; raises to refuse (LeasedReranker).
        self.start_gate = None
        # Called when a start ends without a ready worker, also when no process was ever
        # spawned (on_stopped is per process, so it cannot report that case).
        self.on_start_failed = None

    @property
    def busy(self):
        """Whether a batch or a worker (re)start is in progress (a new batch would queue)."""
        starting = self._starting
        return self.lock.locked() or (starting is not None and not starting.done())

    @property
    def pid(self):
        """Return the owned worker group's leader pid, or None when nothing is running."""
        return None if self.process is None else self.process.pid

    async def score(self, query, documents):
        """Return one relevance probability per passage, in input order."""
        scores, _ = await self.score_with_tokens(query, documents)
        return scores

    @property
    def resident(self):
        """Whether a ready worker process is running now (a batch would not pay a start)."""
        child = self.process
        return child is not None and self.ready and child.returncode is None

    async def score_with_tokens(self, query, documents, *, start=True):
        """Return (scores, exact pair token counts) for one query and its passages.

        ``start`` False never waits for a worker start: without a resident worker the batch
        fails at once with ``rerank_not_resident`` (``LeasedReranker`` starts it elsewhere).
        """
        if (
            not isinstance(query, str)
            or not isinstance(documents, (list, tuple))
            or not 1 <= len(documents) <= self.max_candidates
        ):
            raise StoragePolicyError("rerank_input_invalid", 422)
        if self.closed:
            raise StoragePolicyError("rerank_unavailable", 503)
        async with self.lock:
            if self.closed:
                raise StoragePolicyError("rerank_unavailable", 503)
            if not start and not self.resident:
                raise StoragePolicyError("rerank_not_resident", 503)
            child = await self._ensure()
            return await self._request(child, query, list(documents))

    async def prewarm(self):
        """Start the worker if needed; return whether it is ready, never raise a policy error."""
        if self.closed:
            return False
        try:
            async with self.lock:
                if self.closed:
                    return False
                await self._ensure()
        except StoragePolicyError as error:
            logger.info("rag_rerank_worker_prewarm_skipped code=%s", error.code)
            return False
        return True

    async def close(self):
        """Refuse new work, stop any start or idle timer, then kill and reap the worker group."""
        self.closed = True
        starting, self._starting = self._starting, None
        idle, self._idle = self._idle, None
        for task in (starting, idle):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.wait([task])
        await self._kill(self.process, "shutdown")

    async def _ensure(self):
        """Return a ready worker; a cancelled caller leaves a start running for the next one."""
        starting = self._starting
        if starting is not None and starting.done():
            self._starting = starting = None
        child = self.process
        if child is not None and self.ready and child.returncode is None:
            return child
        if child is not None and starting is None:
            await self._kill(child, "exited")
            if self.closed:
                raise StoragePolicyError("rerank_unavailable", 503)
        if starting is None:
            loop = asyncio.get_running_loop()
            if (
                self._failed_at is not None
                and loop.time() - self._failed_at < self.retry_seconds
            ):
                raise StoragePolicyError("rerank_unavailable", 503)
            starting = self._starting = asyncio.create_task(self._start())
            starting.add_done_callback(_retrieve)
        try:
            child = await asyncio.shield(starting)
        except asyncio.CancelledError:
            if starting.cancelled() and not asyncio.current_task().cancelling():
                raise StoragePolicyError("rerank_unavailable", 503) from None
            raise
        if self.closed:
            raise StoragePolicyError("rerank_unavailable", 503)
        return child

    def _memory_preflight(self):
        """Refuse a (re)start when the host cannot admit the worker's declared cap."""
        try:
            available = self.memory()
        except StoragePolicyError:
            raise StoragePolicyError("rerank_memory_preflight_failed", 503) from None
        logger.info(
            "rag_rerank_worker_memory_preflight available_bytes=%d required_bytes=%d",
            available,
            self.min_available_bytes,
        )
        if available < self.min_available_bytes:
            raise StoragePolicyError("rerank_memory_unavailable", 503)

    def _command(self):
        if self.argv is not None:
            return list(self.argv)
        command = shutil.which("uv")
        if not command:
            raise OSError("rerank_worker_runtime")
        return [command, "run", "--offline", "--frozen", "--script", str(self.worker)]

    def _ready_valid(self, message):
        return (
            isinstance(message, dict)
            and set(message)
            == {
                "ready",
                "profile_sha256",
                "kind",
                "fingerprint",
                "max_tokens",
                "device",
            }
            and message["ready"] == PROTOCOL
            and message["device"] == self.device
            and message["profile_sha256"] == self.profile_sha256
            and message["kind"] == self.kind
            and isinstance(message["fingerprint"], str)
            and FINGERPRINT.fullmatch(message["fingerprint"]) is not None
            and type(message["max_tokens"]) is int
            and message["max_tokens"] == self.max_tokens
        )

    async def _start(self):
        """Spawn the worker in its own session and wait for a ready line bound to the profile.

        Any exit without a ready worker (refusal, fault, cancellation) calls
        ``on_start_failed`` after the process, if any, was killed and reaped.
        """
        try:
            return await self._spawn_ready()
        except BaseException:
            if self.on_start_failed is not None and self.process is None:
                try:
                    self.on_start_failed()
                except Exception:
                    logger.error("rag_rerank_worker_start_callback_failed")
            raise

    async def _spawn_ready(self):
        if self.closed:
            raise StoragePolicyError("rerank_unavailable", 503)
        loop = asyncio.get_running_loop()
        started = loop.time()
        self._memory_preflight()
        if self.start_gate is not None:
            self.start_gate()
        child, reason = None, "runtime"
        try:
            launch = asyncio.ensure_future(
                asyncio.create_subprocess_exec(
                    *self._command(),
                    cwd=ROOT,
                    env=worker_environment(
                        self.threads,
                        profile=self.profile,
                        model_dir=self.model_dir,
                        device=self.device,
                        gpu_index=self.gpu_index,
                        memory_bytes=self.memory_bytes,
                    ),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True,
                    limit=MAX_REPLY_BYTES,
                )
            )
            try:
                child = await asyncio.shield(launch)
            except asyncio.CancelledError:
                try:
                    child = await join_task(launch)
                except Exception:
                    pass
                raise
            self.process, self.ready = child, False
            reason = "timeout"
            async with asyncio.timeout(self.start_seconds):
                line = await child.stdout.readline()
            reason = "identity" if line else "exited"
            if len(line) > MAX_REPLY_BYTES or not line.endswith(b"\n"):
                raise ValueError("rerank_ready_invalid")
            message = json.loads(line)
            if not self._ready_valid(message):
                raise ValueError("rerank_ready_invalid")
        except asyncio.CancelledError:
            await self._kill(child, "cancelled")
            raise
        except (OSError, ValueError, RecursionError):
            self._failed_at = loop.time()
            logger.warning("rag_rerank_worker_start_failed reason=%s", reason)
            await self._kill(child, "start_failed")
            raise StoragePolicyError("rerank_unavailable", 503) from None
        self.ready = True
        self.fingerprint = message["fingerprint"]
        self.starts += 1
        self._failed_at = None
        self._last_used = loop.time()
        if self.idle_seconds > 0:
            self._idle = asyncio.create_task(self._idle_watch(child))
        logger.info(
            "rag_rerank_worker_started seconds=%.2f starts=%d",
            loop.time() - started,
            self.starts,
        )
        return child

    async def _request(self, child, query, documents):
        loop = asyncio.get_running_loop()
        self._sequence += 1
        identifier = self._sequence
        try:
            line = json.dumps(
                dict(id=identifier, query=query, documents=documents),
                ensure_ascii=False,
            )
            data = line.encode() + b"\n"
        except (TypeError, ValueError, UnicodeError):
            raise StoragePolicyError("rerank_input_invalid", 422) from None
        if len(data) > MAX_REQUEST_BYTES:
            raise StoragePolicyError("rerank_input_invalid", 422)
        try:
            async with asyncio.timeout(self.request_seconds):
                child.stdin.write(data)
                await child.stdin.drain()
                reply = await child.stdout.readline()
        except asyncio.CancelledError:
            await self._kill(child, "cancelled")
            raise
        except TimeoutError:
            logger.warning("rag_rerank_worker_timeout")
            await self._kill(child, "timeout")
            raise StoragePolicyError("rerank_timeout", 503) from None
        except (OSError, ValueError):
            await self._kill(child, "pipe_failed")
            raise StoragePolicyError("rerank_failed", 503) from None
        if not reply:
            await self._kill(child, "exited")
            raise StoragePolicyError("rerank_failed", 503)
        try:
            scores, tokens, retire = parse_reply(
                reply, identifier, len(documents), self.max_tokens
            )
        except _Refused as refusal:
            self._last_used = loop.time()
            raise StoragePolicyError(refusal.code, 422) from None
        except (ValueError, TypeError, OverflowError, RecursionError):
            logger.warning("rag_rerank_worker_reply_rejected")
            await self._kill(child, "invalid_reply")
            raise StoragePolicyError("rerank_reply_invalid", 503) from None
        self._last_used = loop.time()
        self.batches += 1
        if retire:
            await self._retire(child)
        return scores, tokens

    async def _retire(self, child):
        """Reap a worker that retired after its reply and start its replacement in the background.

        The replacement start is a task outside the request lock, so the caller gets its scores
        now; the next batch waits for the start (or, through ``busy``, skips the rerank).
        """
        self.retirements += 1
        logger.info("rag_rerank_worker_retired retirements=%d", self.retirements)
        await self._kill(child, "retired")
        if (
            self.closed
            or not self.restart_on_retire
            or (self._starting is not None and not self._starting.done())
        ):
            return
        starting = self._starting = asyncio.create_task(self._start())
        starting.add_done_callback(_retrieve)

    async def _idle_watch(self, child):
        """Stop the worker once no request has used it for the idle period."""
        loop = asyncio.get_running_loop()
        while True:
            delay = self._last_used + self.idle_seconds - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
                continue
            async with self.lock:
                if self.process is not child:
                    return
                if loop.time() - self._last_used < self.idle_seconds:
                    continue
                await self._kill(child, "idle")
                return

    async def _kill(self, child, reason):
        """Kill the whole worker group once and reap the leader; repeats send no signal."""
        if child is None:
            return
        if self.process is child:
            self.process, self.ready = None, False
            idle, self._idle = self._idle, None
            if idle is not None and idle is not asyncio.current_task():
                idle.cancel()
        if child not in self._signalled:
            self._signalled.add(child)
            if _group_is_ours(child):
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        try:
            await join_task(asyncio.ensure_future(child.wait()))
        except Exception:
            logger.warning("rag_rerank_worker_join_failed")
        logger.info("rag_rerank_worker_stopped reason=%s", reason)
        self._stopped(child)

    def _stopped(self, child):
        """Tell the owner (once per process) that a worker process is gone."""
        if self.on_stopped is None or child in self._reported:
            return
        self._reported.add(child)
        try:
            self.on_stopped()
        except Exception:
            logger.error("rag_rerank_worker_stop_callback_failed")


def _take_short_lease(coordinator):
    """A short GPU lease without waiting, or None (no coordinator, refused, or it failed)."""
    if coordinator is None:
        return None
    try:
        return coordinator.try_lease("short", holder=LEASE_HOLDER)
    except Exception:
        logger.error("rag_rerank_gpu_lease_failed")
        return None


def profile_min_free_vram_mib(path):
    """Free VRAM a CUDA start needs: the pinned safetensors bytes plus GPU_VRAM_MARGIN_MIB."""
    profile = json.loads(Path(path).read_bytes())
    artifacts = profile.get("artifacts") if isinstance(profile, dict) else None
    if not isinstance(artifacts, list):
        raise ValueError("reranker_profile_invalid")
    total = 0
    for item in artifacts:
        if not isinstance(item, dict) or type(item.get("bytes")) is not int:
            raise ValueError("reranker_profile_invalid")
        if str(item.get("local", "")).endswith(".safetensors"):
            total += item["bytes"]
    return math.ceil(total / 1024**2) + GPU_VRAM_MARGIN_MIB


async def default_gpu_probe():
    """Per-GPU (index, free MiB) from nvidia-smi through the video backend's bounded probe."""
    from src.infrastructure.video_generation import WanVideoBackend

    return await WanVideoBackend(environ=os.environ).probe_gpus()


class LeasedReranker:
    """Score on the GPU only while a short GPU lease is held (ASSISTANT_RAG_RERANK_DEVICE=gpu-lease).

    A batch is scored on the GPU only when a CUDA worker is already resident; a query never
    waits for a CUDA start (ADR-224 §9.5). Without a resident worker the batch goes to the CPU
    worker when ``fallback`` is "cpu", else it fails at once with a neutral code and the
    retrieval hook keeps the dense order:

    - ``rerank_gpu_starting``: a start was begun in the background (or is running);
    - ``rerank_gpu_unavailable``: the lease was refused (voice resident, an image job, CORE
      paused, no coordinator) or the free VRAM is under the profile's need;
    - ``rerank_gpu_cooldown``: the last CUDA worker stopped without scoring one batch (sparse
      traffic), so no start for GPU_COOLDOWN_SECONDS.

    The lease is taken before the background start and returned when the worker process stops
    (idle after ``ASSISTANT_RAG_RERANK_GPU_IDLE_SECONDS``, timeout, fault, cancellation,
    retirement, shutdown) or when the start ends without a worker. A failed background start is
    reported once, as its fault code, by the next query (so the breaker sees it).
    """

    def __init__(
        self,
        profile,
        coordinator,
        *,
        fallback="none",
        model_dir=None,
        gpu_index=GPU_INDEX,
        idle_seconds=None,
        gpu_worker=None,
        cpu_worker=None,
        gpu_probe=None,
        min_free_vram_mib=None,
        cooldown_seconds=GPU_COOLDOWN_SECONDS,
    ):
        self.coordinator = coordinator
        self.lease = None
        self.closed = False
        self.leases = 0
        self.refusals = 0
        self.cooldowns = 0
        self.gpu = (
            RerankWorker(
                profile=profile,
                model_dir=model_dir,
                device="cuda",
                gpu_index=gpu_index,
                start_seconds=GPU_START_SECONDS,
                idle_seconds=gpu_idle_setting()
                if idle_seconds is None
                else idle_seconds,
                on_stopped=self._release,
                restart_on_retire=False,
            )
            if gpu_worker is None
            else gpu_worker
        )
        self.gpu.on_stopped = self._release
        self.gpu.on_start_failed = self._start_failed
        self.gpu.restart_on_retire = False
        self.gpu.start_gate = self._gate
        if cpu_worker is None and fallback == "cpu":
            cpu_worker = RerankWorker(profile=profile, model_dir=model_dir)
        self.cpu = cpu_worker
        self.max_candidates = self.gpu.max_candidates
        self.gpu_index = gpu_index
        self.gpu_probe = default_gpu_probe if gpu_probe is None else gpu_probe
        self.min_free_vram_mib = (
            profile_min_free_vram_mib(profile)
            if min_free_vram_mib is None
            else min_free_vram_mib
        )
        self.cooldown_seconds = cooldown_seconds
        self._warming = None
        self._start_fault = None
        self._served = None
        self._cool_until = None

    def admission(self):
        """The GPU coordinator now (a callable is read lazily: it is wired after startup)."""
        coordinator = self.coordinator
        return coordinator() if callable(coordinator) else coordinator

    @property
    def warming(self):
        """Whether a background CUDA start is in progress."""
        return self._warming is not None and not self._warming.done()

    @property
    def busy(self):
        """Whether a batch now would queue: on the CPU fallback while no GPU worker is resident."""
        if self.cpu is not None and not self.gpu.resident:
            return self.cpu.busy
        return self.gpu.busy

    @property
    def pid(self):
        return self.gpu.pid

    def _gate(self):
        """Called before a CUDA process is spawned: hold a lease or refuse."""
        if self.lease is not None:
            return
        lease = _take_short_lease(self.admission())
        if lease is None:
            self.refusals += 1
            logger.info("rag_rerank_gpu_lease_refused")
            raise StoragePolicyError("rerank_gpu_unavailable", 503)
        self.lease = lease
        self.leases += 1
        logger.info("rag_rerank_gpu_lease_acquired")

    def _release(self):
        """Return the held lease once; a coordinator fault is logged, never raised.

        A CUDA worker that stopped without scoring one batch starts the cooldown.
        """
        started, self._served = self._served, None
        served = None if started is None else self.gpu.batches - started
        if served == 0 and self.cooldown_seconds > 0 and not self.closed:
            self.cooldowns += 1
            self._cool_until = asyncio.get_running_loop().time() + self.cooldown_seconds
            logger.info(
                "rag_rerank_gpu_cooldown seconds=%.0f cooldowns=%d",
                self.cooldown_seconds,
                self.cooldowns,
            )
        lease, self.lease = self.lease, None
        if lease is None:
            return
        try:
            self.admission().release_lease(lease)
            logger.info("rag_rerank_gpu_lease_released")
        except Exception:
            logger.error("rag_rerank_gpu_lease_release_failed")

    def _start_failed(self):
        """A CUDA start ended without a process: return the lease (no stop will report it)."""
        if self.gpu.process is None:
            self._release()

    def _idle_gpu(self):
        starting = self.gpu._starting
        return self.gpu.process is None and (starting is None or starting.done())

    async def score(self, query, documents):
        scores, _ = await self.score_with_tokens(query, documents)
        return scores

    async def score_with_tokens(self, query, documents):
        """GPU scores from a resident worker; else the CPU fallback or a neutral refusal."""
        if self.closed:
            raise StoragePolicyError("rerank_unavailable", 503)
        if self.gpu.resident:
            try:
                return await self.gpu.score_with_tokens(query, documents, start=False)
            except StoragePolicyError as error:
                if error.code != "rerank_not_resident":
                    raise
        fault, self._start_fault = self._start_fault, None
        try:
            code = self._begin_start()
        except StoragePolicyError as error:
            if error.code != "rerank_gpu_unavailable" or self.cpu is None:
                raise
            code = error.code
        if self.cpu is not None:
            logger.info("rag_rerank_gpu_fallback device=cpu code=%s", code)
            return await self.cpu.score_with_tokens(query, documents)
        if fault is not None:
            raise StoragePolicyError(fault, 503)
        raise StoragePolicyError(code, 503)

    def _begin_start(self):
        """Begin a background CUDA start (lease first); return the neutral code for this batch.

        Raises ``rerank_gpu_unavailable`` (lease refused), ``rerank_memory_*`` (RAM preflight)
        or ``rerank_unavailable`` (a failed start is not retried for RETRY_SECONDS).
        """
        if self.warming:
            return "rerank_gpu_starting"
        loop = asyncio.get_running_loop()
        if self._cool_until is not None:
            if loop.time() < self._cool_until:
                return "rerank_gpu_cooldown"
            self._cool_until = None
        gpu = self.gpu
        if (
            gpu._failed_at is not None
            and loop.time() - gpu._failed_at < gpu.retry_seconds
        ):
            raise StoragePolicyError("rerank_unavailable", 503)
        gpu._memory_preflight()
        self._gate()
        self._warming = asyncio.create_task(self._warm())
        self._warming.add_done_callback(_retrieve)
        return "rerank_gpu_starting"

    async def _vram_ok(self):
        """Whether the GPU has the profile's free VRAM now (a probe failure means no)."""
        try:
            gpus = await self.gpu_probe()
        except Exception:
            gpus = []
        free = dict(gpus or ()).get(self.gpu_index)
        if free is None or free < self.min_free_vram_mib:
            logger.info(
                "rag_rerank_gpu_vram_refused free_mib=%s need_mib=%d",
                free,
                self.min_free_vram_mib,
            )
            return False
        return True

    async def _warm(self):
        """Background start under the held lease; a fault is kept for the next query."""
        code = None
        try:
            if not await self._vram_ok():
                self.refusals += 1
                return
            async with self.gpu.lock:
                if self.closed or self.gpu.closed:
                    return
                await self.gpu._ensure()
                # Batches scored by this worker = gpu.batches minus this mark.
                self._served = self.gpu.batches
        except StoragePolicyError as error:
            code = error.code
        except asyncio.CancelledError:
            raise
        except Exception:
            code = "rerank_unavailable"
        finally:
            if self._idle_gpu():
                self._release()
        if code is not None and code != "rerank_gpu_unavailable" and not self.closed:
            self._start_fault = code
            logger.warning("rag_rerank_gpu_start_failed code=%s", code)

    async def prewarm(self):
        """Nothing is pre-warmed on the GPU (it would hold a lease); the CPU fallback may be."""
        if self.cpu is not None:
            return await self.cpu.prewarm()
        return False

    async def close(self):
        self.closed = True
        warming, self._warming = self._warming, None
        try:
            if warming is not None and not warming.done():
                warming.cancel()
                await asyncio.wait([warming])
            await self.gpu.close()
        finally:
            self._release()
            if self.cpu is not None:
                await self.cpu.close()


def build_reranker(environ=None, *, coordinator=None):
    """The reranker ASSISTANT_RAG_RERANK_MODEL and _DEVICE select, or None (fail closed).

    Called only when ASSISTANT_RAG_RERANK=1. ``coordinator`` is the GPU admission, or a
    callable returning it, for the gpu-lease device.
    """
    environ = os.environ if environ is None else environ
    model = model_setting(environ)
    if model is None:
        return None
    path = model_profile(model)
    profile = None if model == DEFAULT_MODEL else path
    try:
        if device_setting(environ) == "gpu-lease":
            return LeasedReranker(
                path, coordinator, fallback=gpu_fallback_setting(environ)
            )
        return RerankWorker(profile=profile)
    except (OSError, ValueError) as error:
        code = str(error)
        if not re.fullmatch(r"reranker_[a-z_]{1,48}", code):
            code = "reranker_profile_invalid"
        logger.warning("rag_rerank_unavailable code=%s", code)
        return None
