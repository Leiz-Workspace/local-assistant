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


def worker_environment(threads, *, profile=None, model_dir=None):
    """Return the credential-free offline CPU environment with exact parent supervision."""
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
        CUDA_VISIBLE_DEVICES="",
        UV_CACHE_DIR=str(Path.home() / ".cache/uv"),
        UV_PYTHON_DOWNLOADS="never",
        QWEN_INGESTION_PARENT_PID=str(os.getpid()),
        QWEN_INGESTION_PARENT_START=Path("/proc/self/stat")
        .read_text()
        .rsplit(")", 1)[1]
        .split()[19],
    )
    if profile is not None:
        env["RAG_RERANK_PROFILE"] = str(profile)
    if model_dir is not None:
        env["RAG_RERANK_MODEL_DIR"] = str(model_dir)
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
        min_available_bytes=MIN_AVAILABLE_MEMORY_BYTES,
        memory=available_memory_bytes,
    ):
        """Pin the profile bytes now; nothing is started until the first use."""
        self.profile = None if profile is None else Path(profile)
        (
            self.profile_sha256,
            self.max_tokens,
            self.threads,
            self.kind,
            self.max_candidates,
        ) = profile_identity(PROFILE if profile is None else profile)
        self.model_dir = model_dir
        self.argv = argv
        self.request_seconds = request_seconds
        self.start_seconds = start_seconds
        self.idle_seconds = (
            idle_seconds_setting() if idle_seconds is None else idle_seconds
        )
        self.retry_seconds = retry_seconds
        self.min_available_bytes = min_available_bytes
        self.memory = memory
        self.lock = asyncio.Lock()
        self.process = None
        self.ready = False
        self.closed = False
        self.starts = 0
        self.retirements = 0
        self.fingerprint = None
        self._starting = None
        self._idle = None
        self._failed_at = None
        self._sequence = 0
        self._last_used = 0.0
        self._signalled = weakref.WeakSet()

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

    async def score_with_tokens(self, query, documents):
        """Return (scores, exact pair token counts) for one query and its passages."""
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
        return [command, "run", "--offline", "--frozen", "--script", str(WORKER)]

    def _ready_valid(self, message):
        return (
            isinstance(message, dict)
            and set(message)
            == {"ready", "profile_sha256", "kind", "fingerprint", "max_tokens"}
            and message["ready"] == PROTOCOL
            and message["profile_sha256"] == self.profile_sha256
            and message["kind"] == self.kind
            and isinstance(message["fingerprint"], str)
            and FINGERPRINT.fullmatch(message["fingerprint"]) is not None
            and type(message["max_tokens"]) is int
            and message["max_tokens"] == self.max_tokens
        )

    async def _start(self):
        """Spawn the worker in its own session and wait for a ready line bound to the profile."""
        if self.closed:
            raise StoragePolicyError("rerank_unavailable", 503)
        loop = asyncio.get_running_loop()
        started = loop.time()
        self._memory_preflight()
        child, reason = None, "runtime"
        try:
            launch = asyncio.ensure_future(
                asyncio.create_subprocess_exec(
                    *self._command(),
                    cwd=ROOT,
                    env=worker_environment(
                        self.threads, profile=self.profile, model_dir=self.model_dir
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
        if self.closed or (self._starting is not None and not self._starting.done()):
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
