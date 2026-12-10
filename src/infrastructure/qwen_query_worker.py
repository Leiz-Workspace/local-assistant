"""Own one resident, bounded, credential-free Qwen query worker for low-latency retrieval encoding.

The worker (``scripts/qwen_query_worker.py``) verifies the pinned artifacts and loads the
tokenizer and CPU model once, then answers one line-delimited JSON request at a time.  This
owner starts it lazily (or from a background pre-warm), serializes requests with an asyncio
lock, kills and reaps its process group on timeout, cancellation, invalid replies, idle expiry
and shutdown, and restarts it on the next request.

It takes neither the ingestion encoder's admission nor the token preflight's admission, so a
background index job never blocks a chat query and a query never blocks indexing.  The cost is
that an index job's encoder and this resident worker may both be in RAM at the same time.
"""

import asyncio
import json
import logging
import os
import shutil
import signal
import weakref
from pathlib import Path

import numpy as np

from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure.qwen_embedding import available_memory_bytes, join_task

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
WORKER = ROOT / "scripts/qwen_query_worker.py"
PROTOCOL = "qwen-query-v1"
DIMENSION = 1024
MAX_TOKENS = 512
MAX_REQUEST_BYTES = 64 * 1024
MAX_REPLY_BYTES = 64 * 1024
# Warm requests take about 0.1 s (0.9 s for a 422-token query); passive retrieval allows 4 s.
REQUEST_SECONDS = 3.0
# Covers digest verification and model load on a cold page cache (measured 9-10 s).
START_SECONDS = 180.0
IDLE_SECONDS = 1800.0
# A failed start (missing runtime, artifacts, identity) is not retried for this long.
RETRY_SECONDS = 60.0
# Measured worker RSS is about 1.3 GiB plus about 30 MiB for the uv launcher, VmPeak about
# 3.1 GiB.  Like the ingestion encoder, admit a (re)start only when the worker's whole
# declared address-space cap (scripts/qwen_query_worker.py MEMORY_BYTES) plus a margin is free.
WORKER_MEMORY_BYTES = 4 * 1024**3
MIN_AVAILABLE_MEMORY_BYTES = WORKER_MEMORY_BYTES + 512 * 1024**2
IDLE_ENV = "ASSISTANT_RAG_QUERY_IDLE_SECONDS"
PREWARM_ENV = "ASSISTANT_RAG_QUERY_PREWARM"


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
        logger.warning("qwen_query_worker_idle_setting_invalid")
        return IDLE_SECONDS
    return seconds


def prewarm_enabled(environ=None):
    """Pre-warm at startup unless explicitly switched off with 0."""
    environ = os.environ if environ is None else environ
    return environ.get(PREWARM_ENV, "1") != "0"


def worker_environment():
    """Return the credential-free offline CPU environment with exact parent supervision."""
    return dict(
        PATH=os.environ.get("PATH", "/usr/bin:/bin"),
        LANG="C.UTF-8",
        PYTHONPATH=str(ROOT),
        OPENBLAS_NUM_THREADS="1",
        OMP_NUM_THREADS="2",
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


class _Refused(Exception):
    """A well-formed worker refusal that leaves the worker usable."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def parse_reply(line, identifier, model):
    """Return (count, unit vector) for one reply, raise _Refused or ValueError otherwise."""
    if len(line) > MAX_REPLY_BYTES or not line.endswith(b"\n"):
        raise ValueError("query_reply_size")
    reply = json.loads(line)
    if not isinstance(reply, dict):
        raise ValueError("query_reply_shape")
    if set(reply) == {"id", "error"}:
        if type(reply["id"]) is int and reply["id"] == identifier:
            if reply["error"] in {"ingestion_token_limit", "retrieval_input_invalid"}:
                raise _Refused(reply["error"])
        raise ValueError("query_reply_error")
    if (
        set(reply) != {"id", "model_fingerprint", "count", "vector"}
        or type(reply["id"]) is not int
        or reply["id"] != identifier
        or reply["model_fingerprint"] != model
        or type(reply["count"]) is not int
        or not 1 <= reply["count"] <= MAX_TOKENS
        or not isinstance(reply["vector"], list)
        or len(reply["vector"]) != DIMENSION
        or any(
            isinstance(value, bool) or not isinstance(value, (int, float))
            for value in reply["vector"]
        )
    ):
        raise ValueError("query_reply_identity")
    vector = np.asarray(reply["vector"], dtype=np.float32)
    if not np.isfinite(vector).all() or abs(float(np.linalg.norm(vector)) - 1) > 1e-5:
        raise ValueError("query_reply_vector")
    return reply["count"], tuple(float(value) for value in vector)


def _group_is_ours(child):
    """Return whether a SIGKILL to the child's process group id can only reach our group.

    An unreaped leader (a zombie included) holds its pid, so the group id is still ours.  After
    asyncio reaped the leader, Linux keeps the number reserved while any member of our group
    remains; then no process can have that pid.  A live process with that pid means the number
    was reused, so nothing is sent.  Remnants must be killed: one holding the stdout pipe keeps
    ``wait()`` from returning.  The residual window is a reuse of an emptied group's number
    between this check and the signal (or between asyncio's waitpid and its returncode update).
    """
    if child.returncode is None:
        return True
    try:
        os.kill(child.pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _retrieve(task):
    """Mark a background start's outcome as observed; the owner records failures itself."""
    if not task.cancelled():
        task.exception()


class QwenQueryWorker:
    """Serialize instructed query encodings through one lazily started resident worker."""

    def __init__(
        self,
        model,
        *,
        argv=None,
        request_seconds=REQUEST_SECONDS,
        start_seconds=START_SECONDS,
        idle_seconds=None,
        retry_seconds=RETRY_SECONDS,
        min_available_bytes=MIN_AVAILABLE_MEMORY_BYTES,
        memory=available_memory_bytes,
    ):
        """Bind the approved model fingerprint; nothing is started until the first use."""
        self.model = model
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
        self._starting = None
        self._idle = None
        self._failed_at = None
        self._sequence = 0
        self._last_used = 0.0
        # Children whose group was already sent SIGKILL; one group-wide SIGKILL is final.
        self._signalled = weakref.WeakSet()

    @property
    def pid(self):
        """Return the owned worker group's leader pid, or None when nothing is running."""
        return None if self.process is None else self.process.pid

    async def encode(self, text):
        """Return (exact token count, unit vector) for one already-instructed query text."""
        if self.closed:
            raise StoragePolicyError("retrieval_unavailable", 503)
        async with self.lock:
            if self.closed:
                raise StoragePolicyError("retrieval_unavailable", 503)
            child = await self._ensure()
            return await self._request(child, text)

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
            logger.info("qwen_query_worker_prewarm_skipped code=%s", error.code)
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
        """Return a ready worker, starting one in a task that a cancelled caller does not stop.

        A caller cancelled while waiting (for example passive retrieval's 4 s budget during a
        cold start) leaves the start running, so the next request finds a warm worker.
        """
        starting = self._starting
        if starting is not None and starting.done():
            self._starting = starting = None
        child = self.process
        if child is not None and self.ready and child.returncode is None:
            return child
        if child is not None and starting is None:
            await self._kill(child, "exited")
            # close() may have run while the dead worker was reaped; never start after it.
            if self.closed:
                raise StoragePolicyError("retrieval_unavailable", 503)
        if starting is None:
            loop = asyncio.get_running_loop()
            if (
                self._failed_at is not None
                and loop.time() - self._failed_at < self.retry_seconds
            ):
                raise StoragePolicyError("retrieval_encoder_unavailable", 503)
            starting = self._starting = asyncio.create_task(self._start())
            starting.add_done_callback(_retrieve)
        try:
            child = await asyncio.shield(starting)
        except asyncio.CancelledError:
            # close() cancelled the start: report a finite code to a caller nobody cancelled.
            if starting.cancelled() and not asyncio.current_task().cancelling():
                raise StoragePolicyError("retrieval_unavailable", 503) from None
            raise
        if self.closed:
            # close() ran after the start finished but before this caller resumed.
            raise StoragePolicyError("retrieval_unavailable", 503)
        return child

    def _memory_preflight(self):
        """Refuse a (re)start when the host cannot admit the measured worker footprint."""
        try:
            available = self.memory()
        except StoragePolicyError:
            raise StoragePolicyError(
                "retrieval_encoder_memory_preflight_failed", 503
            ) from None
        logger.info(
            "qwen_query_worker_memory_preflight available_bytes=%d required_bytes=%d",
            available,
            self.min_available_bytes,
        )
        if available < self.min_available_bytes:
            raise StoragePolicyError("retrieval_encoder_memory_unavailable", 503)

    def _command(self):
        if self.argv is not None:
            return list(self.argv)
        command = shutil.which("uv")
        if not command:
            raise OSError("query_worker_runtime")
        return [command, "run", "--offline", "--frozen", "--script", str(WORKER)]

    async def _start(self):
        """Spawn the worker in its own session and wait for a ready line bound to this model."""
        if self.closed:
            raise StoragePolicyError("retrieval_unavailable", 503)
        loop = asyncio.get_running_loop()
        started = loop.time()
        self._memory_preflight()
        child, reason = None, "runtime"
        try:
            launch = asyncio.ensure_future(
                asyncio.create_subprocess_exec(
                    *self._command(),
                    cwd=ROOT,
                    env=worker_environment(),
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
                # The spawn may still complete; own that child so it is killed below.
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
                raise ValueError("query_ready_invalid")
            if json.loads(line) != dict(
                ready=PROTOCOL, model_fingerprint=self.model, max_tokens=MAX_TOKENS
            ):
                raise ValueError("query_ready_invalid")
        except asyncio.CancelledError:
            await self._kill(child, "cancelled")
            raise
        except (OSError, ValueError, RecursionError):
            # TimeoutError is an OSError; JSON and readline overruns are ValueErrors.
            self._failed_at = loop.time()
            logger.warning("qwen_query_worker_start_failed reason=%s", reason)
            await self._kill(child, "start_failed")
            raise StoragePolicyError("retrieval_encoder_unavailable", 503) from None
        self.ready = True
        self.starts += 1
        self._failed_at = None
        self._last_used = loop.time()
        if self.idle_seconds > 0:
            self._idle = asyncio.create_task(self._idle_watch(child))
        logger.info(
            "qwen_query_worker_started seconds=%.2f starts=%d",
            loop.time() - started,
            self.starts,
        )
        return child

    async def _request(self, child, text):
        loop = asyncio.get_running_loop()
        self._sequence += 1
        identifier = self._sequence
        try:
            line = json.dumps(dict(id=identifier, text=text), ensure_ascii=False)
            data = line.encode() + b"\n"
        except (TypeError, ValueError, UnicodeError):
            raise StoragePolicyError("retrieval_input_invalid", 422) from None
        if len(data) > MAX_REQUEST_BYTES:
            raise StoragePolicyError("retrieval_input_invalid", 422)
        try:
            async with asyncio.timeout(self.request_seconds):
                child.stdin.write(data)
                await child.stdin.drain()
                reply = await child.stdout.readline()
        except asyncio.CancelledError:
            # The reply may still arrive later; a killed worker cannot desynchronize the protocol.
            await self._kill(child, "cancelled")
            raise
        except TimeoutError:
            logger.warning("qwen_query_worker_timeout")
            await self._kill(child, "timeout")
            raise StoragePolicyError("retrieval_encoder_timeout", 503) from None
        except (OSError, ValueError):
            await self._kill(child, "pipe_failed")
            raise StoragePolicyError("retrieval_encoder_failed", 503) from None
        if not reply:
            await self._kill(child, "exited")
            raise StoragePolicyError("retrieval_encoder_failed", 503)
        try:
            count, vector = parse_reply(reply, identifier, self.model)
        except _Refused as refusal:
            self._last_used = loop.time()
            raise StoragePolicyError(refusal.code, 422) from None
        except (ValueError, TypeError, OverflowError, RecursionError):
            logger.warning("qwen_query_worker_reply_rejected")
            await self._kill(child, "invalid_reply")
            raise StoragePolicyError("retrieval_encoding_invalid", 503) from None
        self._last_used = loop.time()
        return count, vector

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
            # Decide once per child: a later call could only meet a reused group id.
            self._signalled.add(child)
            if _group_is_ours(child):
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        try:
            await join_task(asyncio.ensure_future(child.wait()))
        except Exception:
            logger.warning("qwen_query_worker_join_failed")
        logger.info("qwen_query_worker_stopped reason=%s", reason)
