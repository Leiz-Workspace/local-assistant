"""Read-only GPU telemetry for the harness /status route (ADR-223, INFRA-1).

Behind ASSISTANT_GPU_TELEMETRY (apps/harness/assistant_flags.py, off unless exactly "1"). With
the flag off nothing here is imported or run and /status keeps its exact bytes. With it on,
/status gains one ``gpu`` block:

- device memory from NVML (the pynvml module voice already loads from its verified CUDA venv):
  total, used and free MiB;
- the MiB of compute processes split into the stack llama-server, this app's own process tree
  (voice and image workers) and everything else ("foreign", the ADR-176 budget);
- the in-app GPU lease (voice residency, image lease) when voice is composed;
- the holder of the host measurement lock (``<state>/<stack dir>/measurement.lock``, written by the
  benchmark runners of the measurement-lock branch); labels only, never purpose text.

Nothing here changes GPU state, takes a lock or starts a process. NVML is sampled at most once per
SAMPLE_TTL seconds, in one worker thread with a deadline, so a wedged driver cannot hang /status.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import re
import stat
import sys
import time
from datetime import datetime
from pathlib import Path

LOGGER = logging.getLogger(__name__)
# Optional absolute path to a pynvml.py; unset uses the voice manifest's cuda_venv.
NVML_ENV = "ASSISTANT_GPU_TELEMETRY_NVML"
# Set by aevra-stack whether or not voice is composed (voice off still names the manifest).
VOICE_MANIFEST_ENV = "ASSISTANT_VOICE_MANIFEST"
VOICE_MANIFEST_MAX_BYTES = 16 * 1024**2
NVML_RELATIVE = Path("lib/python3.12/site-packages/pynvml.py")
NVML_MODULE = "_harness_gpu_nvml"
NVML_MAX_BYTES = 4 * 1024**2
SAMPLE_TTL = 2.0
SAMPLE_TIMEOUT = 2.0
MIB = 1024**2
NVML_UNKNOWN_FLOOR = 2**63
# Must equal scripts/aevra_stack.py STACKS; a test pins the two together.
STACK_DIRS = {"core": "aevra-core-stack", "unrestricted": "aevra-unrestricted-stack"}
LOCK_NAME = "measurement.lock"
LOCK_MAX_BYTES = 4096
PID_MAX_LIMIT = 4194304
PID_NS_PATTERN = re.compile(r"pid:\[[0-9]{1,20}\]")
OWNER_PATTERN = re.compile(r"[A-Za-z0-9._:@+-]{1,64}")
REASONS = frozenset(
    {"nvml_not_configured", "nvml_unavailable", "nvml_error", "timeout"}
)


def trusted_file(path):
    """Accept a regular, bounded, non-symlink file owned by us or root that others cannot write.

    Group write is accepted only for our own primary group (the default umask of a uv venv).
    """
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid in (0, os.geteuid())
        and not info.st_mode & 0o002
        and not (info.st_mode & 0o020 and info.st_gid != os.getegid())
        and info.st_size <= NVML_MAX_BYTES
    )


def read_private_file(path, limit):
    """Read one private (0600-style) regular non-symlink file of ours up to limit bytes, else None."""
    try:
        descriptor = os.open(
            path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        )
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_size > limit
        ):
            return None
        chunks, size = [], 0
        while chunk := os.read(descriptor, min(1024**2, limit + 1 - size)):
            chunks.append(chunk)
            size += len(chunk)
            if size > limit:
                return None
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(descriptor)


def manifest_cuda_venv(environ):
    """Read the voice manifest's cuda_venv path without locking or verifying it; None when unusable.

    Used only when voice is not composed (for example the operator started the stack without it), so
    telemetry still finds pynvml exactly when the GPU is contended. The manifest is read with the
    same ownership and mode rules VoiceManifest.load applies; its flock is never taken.
    """
    value = environ.get(VOICE_MANIFEST_ENV, "")
    if not value or not Path(value).is_absolute():
        return None
    data = read_private_file(value, VOICE_MANIFEST_MAX_BYTES)
    if data is None:
        return None
    try:
        record = json.loads(data)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    paths = record.get("paths") if isinstance(record, dict) else None
    venv = paths.get("cuda_venv") if isinstance(paths, dict) else None
    if not isinstance(venv, str) or "\x00" in venv or not Path(venv).is_absolute():
        return None
    return Path(venv)


def nvml_path(app, environ=None):
    """Return the pynvml.py to load: the explicit env path, else the voice cuda_venv's, else None.

    The voice cuda_venv comes from the composed voice settings, else (voice off) from the manifest
    file the stack still names in ASSISTANT_VOICE_MANIFEST.
    """
    source = os.environ if environ is None else environ
    explicit = source.get(NVML_ENV, "")
    if explicit:
        path = Path(explicit)
        return path if path.is_absolute() else None
    voice = getattr(getattr(app, "state", None), "harness_voice", None)
    settings = getattr(voice, "settings", None)
    paths = getattr(settings, "paths", None)
    if isinstance(paths, dict) and isinstance(paths.get("cuda_venv"), Path):
        return paths["cuda_venv"] / NVML_RELATIVE
    venv = manifest_cuda_venv(source)
    return None if venv is None else venv / NVML_RELATIVE


def load_nvml(path):
    """Load pynvml from one trusted file without writing bytecode; raises OSError when unusable."""
    if path is None or not trusted_file(path):
        raise OSError("nvml_unavailable")
    spec = importlib.util.spec_from_file_location(NVML_MODULE, path)
    if spec is None or spec.loader is None:
        raise OSError("nvml_unavailable")
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        sys.modules[NVML_MODULE] = module
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(NVML_MODULE, None)
        raise OSError("nvml_unavailable") from None
    finally:
        sys.dont_write_bytecode = previous
    return module


def row_bytes(row):
    """Return a process row's exact VRAM bytes, or None when NVML does not know the size."""
    used = getattr(row, "usedGpuMemory", None)
    if type(used) is not int or not 0 <= used < NVML_UNKNOWN_FLOOR:
        return None
    return used


def attribute(rows, own, llama):
    """Split compute rows into stack llama, own tree and foreign MiB; unknown sizes are counted."""
    totals = dict(stack_llama=0, aevra=0, foreign=0)
    foreign_processes = unknown = 0
    seen = set()
    for row in rows:
        pid = getattr(row, "pid", None)
        if pid in seen:
            continue
        seen.add(pid)
        size = row_bytes(row)
        kind = "stack_llama" if pid in llama else "aevra" if pid in own else "foreign"
        if kind == "foreign":
            foreign_processes += 1
        if size is None:
            unknown += 1
            continue
        totals[kind] += size
    return dict(
        stack_llama_mib=totals["stack_llama"] // MIB,
        aevra_mib=totals["aevra"] // MIB,
        foreign_mib=totals["foreign"] // MIB,
        foreign_processes=foreign_processes,
        unknown_size_processes=unknown,
        attributed=sum(totals.values()),
    )


def parent_pid(pid):
    """Return a process's parent pid from /proc, or None when it is gone or unreadable."""
    try:
        data = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
        return int(data.rsplit(")", 1)[1].split()[1])
    except (OSError, IndexError, ValueError):
        return None


def default_own_pids(rows, root=None, depth=32):
    """The row pids that descend from this app process (voice and image workers), by parent chain."""
    root = os.getpid() if root is None else root
    own = set()
    for row in rows:
        current = getattr(row, "pid", None)
        for _ in range(depth):
            if type(current) is not int or current <= 1:
                break
            if current == root:
                own.add(row.pid)
                break
            current = parent_pid(current)
    return own


def default_llama_pids(rows, port):
    """PIDs among the rows that are the same-user llama-server owning the profile's loopback port."""
    if port is None:
        return set()
    from src.infrastructure.voice.ipc import is_stack_llama

    return {row.pid for row in rows if is_stack_llama(row.pid, port)}


class NvmlReader:
    """Hold one NVML client handle for device 0 and read memory and compute processes."""

    def __init__(self, module):
        """Initialise NVML once; the handle lives as long as the app process."""
        self.module = module
        module.nvmlInit()
        self.device = module.nvmlDeviceGetHandleByIndex(0)
        LOGGER.info("harness_gpu_telemetry_nvml_opened")

    def read(self):
        """Return (total, used, free) bytes and the compute process rows."""
        memory = self.module.nvmlDeviceGetMemoryInfo(self.device)
        rows = list(self.module.nvmlDeviceGetComputeRunningProcesses_v3(self.device))
        return (int(memory.total), int(memory.used), int(memory.free)), rows


# Measurement lock (read only). The format is the one benchmarks/measurement_lock.py writes:
# a small JSON object with pid, pid_ns, pid_start, owner, purpose, started_at, expected_end.


def pid_namespace():
    """Return this process's pid namespace label, or None when /proc is not our own."""
    try:
        if os.readlink("/proc/self") != str(os.getpid()):
            return None
        label = os.readlink("/proc/self/ns/pid")
    except OSError:
        return None
    return label if PID_NS_PATTERN.fullmatch(label) else None


def start_ticks(pid):
    """Return a process's start time in clock ticks since boot, or None."""
    try:
        data = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
        return int(data.rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def pid_alive(pid, start):
    """Report whether pid runs and, when its start time is recorded, is the same process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except (OSError, OverflowError):
        return False
    if type(start) is int:
        current = start_ticks(pid)
        if current is not None and current != start:
            return False
    return True


def iso_time(value):
    """Return an ISO-8601 time with a zone from the lock unchanged, else None."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return value if parsed.tzinfo is not None else None


def read_lock(path, namespace, now):
    """Classify one measurement lock as None (absent) or a label-only record with its state."""
    try:
        descriptor = os.open(
            path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        )
    except FileNotFoundError:
        return None
    except OSError:
        return dict(state="invalid")
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_size > LOCK_MAX_BYTES
        ):
            return dict(state="invalid")
        data = os.read(descriptor, LOCK_MAX_BYTES + 1)
    except OSError:
        return dict(state="invalid")
    finally:
        os.close(descriptor)
    try:
        record = json.loads(data)
    except (UnicodeDecodeError, ValueError):
        record = None
    if not isinstance(record, dict):
        return dict(state="invalid")
    pid, label = record.get("pid"), record.get("pid_ns")
    if (
        type(pid) is not int
        or not 0 < pid <= PID_MAX_LIMIT
        or not isinstance(label, str)
        or not PID_NS_PATTERN.fullmatch(label)
    ):
        return dict(state="invalid")
    if label != namespace:
        state = "foreign"
    else:
        state = "held" if pid_alive(pid, record.get("pid_start")) else "stale"
    owner = record.get("owner")
    end = iso_time(record.get("expected_end"))
    return dict(
        state=state,
        owner=owner
        if isinstance(owner, str) and OWNER_PATTERN.fullmatch(owner)
        else "unknown",
        pid=pid,
        started_at=iso_time(record.get("started_at")),
        expected_end=end,
        overdue=None if end is None else datetime.fromisoformat(end).timestamp() < now,
    )


def state_root(environ=None):
    """Derive <AEVRA_STATE_DIR> from the stack-set harness state dir; None when it is not a stack's."""
    source = os.environ if environ is None else environ
    value = source.get("ASSISTANT_HARNESS_STATE_DIR", "")
    if not value or not Path(value).is_absolute():
        return None
    stack = Path(value).parent
    if stack.name not in STACK_DIRS.values():
        return None
    return stack.parent


def measurement_locks(root, now=None, namespace=None):
    """Report every stack's measurement lock; ``held`` is True when a stack change would be refused."""
    if root is None:
        return dict(state="unknown", held=None, locks=[])
    now = time.time() if now is None else now
    namespace = pid_namespace() if namespace is None else namespace
    locks = []
    for stack, directory in sorted(STACK_DIRS.items()):
        record = read_lock(Path(root) / directory / LOCK_NAME, namespace, now)
        if record is not None:
            locks.append(dict(stack=stack, **record))
    refusing = [lock for lock in locks if lock["state"] != "stale"]
    return dict(
        state="held" if refusing else "stale" if locks else "free",
        held=bool(refusing),
        locks=locks,
    )


def lease_state(app):
    """The in-app GPU lease when voice is composed: voice residency, in-flight calls, image lease."""
    voice = getattr(getattr(app, "state", None), "harness_voice", None)
    admission = getattr(voice, "admission", None)
    if admission is None:
        return None
    short = getattr(admission, "image_lease", None)
    rerank = short is not None and getattr(short, "holder", None) == "rag_rerank"
    state = dict(
        voice_resident=getattr(admission, "residency", None) is not None,
        voice_calls=len(getattr(admission, "calls", None) or ()),
        image=short is not None and not rerank,
        quarantined=bool(getattr(admission, "poisoned", False)),
    )
    if rerank:
        # Only while the ADR-224 GPU reranker holds the short lease, so the block is
        # byte-identical whenever ASSISTANT_RAG_RERANK_DEVICE is not gpu-lease.
        state["rag_rerank"] = True
    return state


class GPUTelemetry:
    """Sample NVML at most once per TTL in one bounded worker thread and build the /status block."""

    def __init__(
        self,
        app,
        *,
        loader=load_nvml,
        reader=NvmlReader,
        own_pids=default_own_pids,
        llama_pids=default_llama_pids,
        llama_port=None,
        environ=None,
        clock=time.monotonic,
        ttl=SAMPLE_TTL,
        timeout=SAMPLE_TIMEOUT,
    ):
        """Bind sources without touching NVML; the first report opens it."""
        self.app = app
        self.loader, self.reader_factory = loader, reader
        self.own_pids, self.llama_pids = own_pids, llama_pids
        self.llama_port = llama_port
        self.environ = environ
        self.clock, self.ttl, self.timeout = clock, ttl, timeout
        self.reader = None
        self.sample = None
        self.sampled_at = None
        self.task = None
        self.last_reason = None

    def collect(self):
        """Read the device once (worker thread); returns a dict or a dict with a reason code."""
        try:
            if self.reader is None:
                path = nvml_path(self.app, self.environ)
                if path is None:
                    return dict(reason="nvml_not_configured")
                self.reader = self.reader_factory(self.loader(path))
            (total, used, free), rows = self.reader.read()
            llama = self.llama_pids(rows, self.llama_port)
            split = attribute(rows, self.own_pids(rows), llama)
            attributed = split.pop("attributed")
            return dict(
                reason=None,
                total_mib=total // MIB,
                used_mib=used // MIB,
                free_mib=free // MIB,
                unattributed_mib=max(used - attributed, 0) // MIB,
                processes=len(rows),
                **split,
            )
        except OSError as error:
            code = str(error) if str(error) in REASONS else "nvml_unavailable"
            if self.reader is None:
                return dict(reason=code)
            return dict(reason="nvml_error")
        except Exception:
            return dict(reason="nvml_error")

    def timed_collect(self):
        """Collect one sample and stamp it with the clock at read time (worker thread)."""
        result = self.collect()
        return result, self.clock()

    def settle(self, task):
        """Record a finished sampling task's result with its read time; returns the result."""
        if task.cancelled() or task.exception() is not None:
            result, at = dict(reason="nvml_error"), self.clock()
        else:
            result, at = task.result()
        if self.task is task:
            self.task = None
            self.sample, self.sampled_at = result, at
            self.note(result["reason"])
        return result

    async def device(self):
        """Return the cached sample when fresh, else one new sample within the deadline.

        One sampling task at a time: a /status that times out or is cancelled leaves it running,
        and the next report waits on that same task instead of starting another thread. A sample
        keeps the time NVML was read, so one that finished unobserved long ago is discarded as
        stale instead of being served as current.
        """
        if self.task is not None and self.task.done():
            self.settle(self.task)
        stale = self.sample is None or self.clock() - self.sampled_at >= self.ttl
        if self.task is None and stale:
            self.task = asyncio.ensure_future(asyncio.to_thread(self.timed_collect))
        task = self.task
        if task is None:
            return self.sample
        # Concurrent reports share one task; only the waiter that still sees it stored records it.
        done, _ = await asyncio.wait({task}, timeout=self.timeout)
        if not done:
            self.note("timeout")
            return dict(reason="timeout")
        return self.settle(task)

    def note(self, reason):
        """Log a change of sampling outcome once, with the reason code only."""
        if reason == self.last_reason:
            return
        self.last_reason = reason
        if reason is None:
            LOGGER.info("harness_gpu_telemetry_sampled")
        else:
            LOGGER.warning("harness_gpu_telemetry_unavailable reason=%s", reason)

    async def report(self):
        """Build the /status ``gpu`` block: numbers and labels only, never text from a model or user."""
        sample = dict(await self.device())
        reason = sample.pop("reason")
        block = dict(
            telemetry="nvml",
            available=reason is None,
            reason=reason,
            total_mib=None,
            used_mib=None,
            free_mib=None,
            stack_llama_mib=None,
            aevra_mib=None,
            foreign_mib=None,
            foreign_processes=None,
            unknown_size_processes=None,
            unattributed_mib=None,
            processes=None,
        )
        block.update(sample)
        block["lease"] = lease_state(self.app)
        block["measurement_lock"] = measurement_locks(state_root(self.environ))
        return block


def telemetry_for(app):
    """Return the app's telemetry owner, creating it on first use (flag already checked)."""
    telemetry = getattr(app.state, "gpu_telemetry", None)
    if telemetry is None:
        from apps.harness.voice import stack_llama_port

        telemetry = app.state.gpu_telemetry = GPUTelemetry(
            app, llama_port=stack_llama_port()
        )
    return telemetry
