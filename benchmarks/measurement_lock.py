"""Measurement lock and CORE health probe for live benchmark runners (ADR-222 section 8.8).

A runner holds ``<AEVRA_STATE_DIR>/<stack dir>/measurement.lock`` for the whole run, so
``stacks/bin/aevra-stack up|down|switch`` refuses instead of stopping CORE mid-measurement. The
lock is created with O_EXCL while the guard's own flock (``$XDG_RUNTIME_DIR/aevra-stack.lock``) is
held, so a guard command either finishes before the lock exists or sees it. ``probe_core`` and
``probe_app`` give one cheap loopback health sample a runner can record per case.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import http.client
import json
import logging
import os
import re
import stat
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

LOGGER = logging.getLogger("measurement_lock")
# Must equal scripts/aevra_stack.py STACKS; a test pins the two together.
STACK_DIRS = {"core": "aevra-core-stack", "unrestricted": "aevra-unrestricted-stack"}
LOCK_NAME = "measurement.lock"
STACK_FLOCK_NAME = "aevra-stack.lock"
# Must equal scripts/aevra_stack.py GPU_STATE_NAME: while the guard's CORE pause record exists
# (ADR-228 llama-pause), CORE is down for an exclusive GPU job and no measurement may start.
GPU_STATE_NAME = "aevra-gpu-state.json"
MAX_LOCK_BYTES = 4096
# Must equal scripts/aevra_stack.py PID_MAX_LIMIT and PID_NS_PATTERN; a test pins them together.
PID_MAX_LIMIT = 4194304
PID_NS_PATTERN = re.compile(r"pid:\[[0-9]{1,20}\]")
MAX_EXPECTED_SECONDS = 7 * 24 * 3600
OWNER_PATTERN = re.compile(r"[A-Za-z0-9._:@+-]{1,64}")
MAX_PURPOSE_CHARS = 160
CORE_HEALTH_URL = "http://127.0.0.1:8080/health"
APP_HEALTH_URL = "http://127.0.0.1:7090/healthz"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MAX_HEALTH_BODY = 65536


class MeasurementLockRefused(Exception):
    """The lock was not taken; ``code`` is finite and ``details`` holds labels only."""

    def __init__(self, code, **details):
        super().__init__(code)
        self.code = code
        self.details = details

    def __str__(self):
        extra = "".join(
            f" {key}={value}" for key, value in sorted(self.details.items())
        )
        return f"code={self.code}{extra}"


def proc_start_ticks(pid):
    """Return a process's start time in clock ticks since boot, or None when unreadable."""
    try:
        data = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
        return int(data.rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def pid_namespace():
    """Return this process's pid namespace label ("pid:[inode]"), or None when it cannot be trusted.

    None also when /proc is not this process's own (``/proc/self`` names another pid), because the
    pid and start time written into a lock would then name another process.
    """
    try:
        if os.readlink("/proc/self") != str(os.getpid()):
            return None
        label = os.readlink("/proc/self/ns/pid")
    except OSError:
        return None
    return label if PID_NS_PATTERN.fullmatch(label) else None


def pid_alive(pid, start=None):
    """Report whether pid runs and, when start is known, is the same process that took the lock."""
    if type(pid) is not int or not 0 < pid <= PID_MAX_LIMIT:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except (OSError, OverflowError):
        return False
    if type(start) is int:
        current = proc_start_ticks(pid)
        if current is not None and current != start:
            return False
    return True


def read_lock(path):
    """Classify a lock file as ("absent"|"live"|"stale"|"foreign"|"invalid", record or None).

    Same rules as the guard: anything but a small regular JSON object owned by this uid with a pid
    in range and a pid namespace label is invalid and blocks, because nobody can tell whether its
    measurement still runs. A lock from another pid namespace, or read where this process's own
    namespace is unknown, is "foreign" and blocks too: its pid cannot be checked from here.
    """
    try:
        descriptor = os.open(
            path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        )
    except FileNotFoundError:
        return "absent", None
    except OSError:
        return "invalid", None
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_size > MAX_LOCK_BYTES
        ):
            return "invalid", None
        data = os.read(descriptor, MAX_LOCK_BYTES + 1)
    except OSError:
        return "invalid", None
    finally:
        os.close(descriptor)

    def unique(pairs):
        if len({key for key, _ in pairs}) != len(pairs):
            raise ValueError("duplicate_key")
        return dict(pairs)

    try:
        record = json.loads(data, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        return "invalid", None
    if not isinstance(record, dict):
        return "invalid", None
    pid, namespace = record.get("pid"), record.get("pid_ns")
    if (
        type(pid) is not int
        or not 0 < pid <= PID_MAX_LIMIT
        or not isinstance(namespace, str)
        or not PID_NS_PATTERN.fullmatch(namespace)
    ):
        return "invalid", None
    if namespace != pid_namespace():
        return "foreign", record
    return ("live" if pid_alive(pid, record.get("pid_start")) else "stale"), record


def read_state_root(environ=None):
    """Return AEVRA_STATE_DIR from the guard's stack.env (AEVRA_STACK_ENV or XDG config), or None."""
    environ = os.environ if environ is None else environ
    if environ.get("AEVRA_STACK_ENV"):
        env_file = Path(environ["AEVRA_STACK_ENV"])
    else:
        config = environ.get("XDG_CONFIG_HOME") or str(
            Path(environ.get("HOME", "~")).expanduser() / ".config"
        )
        env_file = Path(config) / "aevra/stacks/stack.env"
    try:
        text = env_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    for line in text.splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key == "AEVRA_STATE_DIR" and value and Path(value).is_absolute():
            return Path(value)
    return None


def iso_utc(seconds):
    """Format epoch seconds as an ISO-8601 UTC timestamp with a +00:00 offset."""
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds")


@contextlib.contextmanager
def stack_flock(runtime_dir):
    """Hold the guard's per-user flock without waiting; refuse when an up/down/switch runs."""
    if not runtime_dir or not Path(runtime_dir).is_absolute():
        raise MeasurementLockRefused("runtime_dir_missing")
    path = Path(runtime_dir) / STACK_FLOCK_NAME
    try:
        descriptor = os.open(
            path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
        )
    except OSError:
        raise MeasurementLockRefused("stack_flock_unavailable") from None
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MeasurementLockRefused("stack_operation_in_progress") from None
        yield
    finally:
        os.close(descriptor)


def create_exclusive(path, data):
    """Create path with O_EXCL and write data once; return False when it already exists."""
    try:
        descriptor = os.open(
            path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
    except FileExistsError:
        return False
    try:
        written = os.write(descriptor, data)
        if written != len(data):
            raise OSError(errno.EIO, "short write")
        os.fsync(descriptor)
    except BaseException:
        os.close(descriptor)
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    os.close(descriptor)
    return True


def holder_details(record, stack):
    """Labels naming who holds a lock and until when."""
    return dict(
        stack=STACK_DIRS[stack],
        owner=str(record.get("owner", "unknown"))[:64],
        pid=record.get("pid"),
        until=str(record.get("expected_end", "unknown"))[:40],
    )


class MeasurementLock:
    """Hold one stack's measurement lock for a ``with`` block; refuse if another one is live.

    ``stack`` is "core" or "unrestricted"; ``owner`` a short label (session or runner name);
    ``purpose`` free text up to 160 printable characters; ``expected_seconds`` the planned run time
    written as ``expected_end``. The guard refuses up/down/switch while this process lives, also
    after ``expected_end``. A stale lock left by a dead runner is removed when the next one is taken.
    """

    def __init__(
        self,
        stack,
        *,
        owner,
        purpose,
        expected_seconds,
        state_root=None,
        runtime_dir=None,
        environ=None,
        clock=time.time,
    ):
        if stack not in STACK_DIRS:
            raise MeasurementLockRefused("stack_unknown")
        if not isinstance(owner, str) or not OWNER_PATTERN.fullmatch(owner):
            raise MeasurementLockRefused("owner_invalid")
        if (
            not isinstance(purpose, str)
            or not 1 <= len(purpose) <= MAX_PURPOSE_CHARS
            or not purpose.isprintable()
        ):
            raise MeasurementLockRefused("purpose_invalid")
        if (
            type(expected_seconds) not in (int, float)
            or not 0 < expected_seconds <= MAX_EXPECTED_SECONDS
        ):
            raise MeasurementLockRefused("expected_seconds_invalid")
        environ = os.environ if environ is None else environ
        root = Path(state_root) if state_root is not None else read_state_root(environ)
        if root is None or not root.is_absolute():
            raise MeasurementLockRefused("state_root_unknown")
        self.stack, self.owner, self.purpose = stack, owner, purpose
        self.expected_seconds = expected_seconds
        self.directory = root / STACK_DIRS[stack]
        self.path = self.directory / LOCK_NAME
        self.runtime_dir = (
            runtime_dir if runtime_dir is not None else environ.get("XDG_RUNTIME_DIR")
        )
        self.clock = clock
        self.record = None

    def check_directory(self):
        """Require the stack state directory: a real directory owned by this uid."""
        try:
            info = os.lstat(self.directory)
        except FileNotFoundError:
            raise MeasurementLockRefused(
                "stack_state_missing", stack=STACK_DIRS[self.stack]
            ) from None
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise MeasurementLockRefused(
                "stack_state_permissions", stack=STACK_DIRS[self.stack]
            )

    def acquire(self):
        """Take the lock; return its record. Raise MeasurementLockRefused when it is not ours."""
        if self.record is not None:
            raise MeasurementLockRefused("already_held")
        self.check_directory()
        namespace = pid_namespace()
        if namespace is None:
            # The guard could not check this pid; a lock it cannot check is no lock.
            raise MeasurementLockRefused("pid_namespace_unknown")
        now = self.clock()
        pid = os.getpid()
        record = dict(
            owner=self.owner,
            purpose=self.purpose,
            pid=pid,
            pid_ns=namespace,
            pid_start=proc_start_ticks(pid),
            started_at=iso_utc(now),
            expected_end=iso_utc(now + self.expected_seconds),
            stack=self.stack,
            token=uuid.uuid4().hex,
        )
        data = json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8")
        with stack_flock(self.runtime_dir):
            if os.path.lexists(Path(self.runtime_dir) / GPU_STATE_NAME):
                # Any record, readable or not: the guard decides on resume, not the runner.
                raise MeasurementLockRefused("core_paused")
            state, existing = read_lock(self.path)
            if state in ("live", "foreign"):
                raise MeasurementLockRefused(
                    "measurement_lock_held"
                    if state == "live"
                    else "measurement_lock_foreign",
                    **holder_details(existing, self.stack),
                )
            if state == "invalid":
                raise MeasurementLockRefused(
                    "measurement_lock_invalid", stack=STACK_DIRS[self.stack]
                )
            if state == "stale":
                LOGGER.warning(
                    "measurement_lock_stale_removed stack=%s pid=%s",
                    STACK_DIRS[self.stack],
                    existing.get("pid"),
                )
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(self.path)
            if not create_exclusive(self.path, data):
                # Only a creator that skipped the flock can get here; its lock wins.
                raise MeasurementLockRefused(
                    "measurement_lock_held", stack=STACK_DIRS[self.stack]
                )
        self.record = record
        LOGGER.info(
            "measurement_lock_acquired stack=%s pid=%d expected_seconds=%d",
            STACK_DIRS[self.stack],
            pid,
            int(self.expected_seconds),
        )
        return dict(record)

    def held(self):
        """Report whether the lock file still carries this holder's token (no override removed it)."""
        if self.record is None:
            return False
        state, existing = read_lock(self.path)
        return state == "live" and existing.get("token") == self.record["token"]

    def release(self):
        """Remove the lock only when it is still ours; a replaced or removed lock is left alone."""
        if self.record is None or self.record["pid"] != os.getpid():
            # A forked child never removes its parent's lock.
            return False
        token, self.record = self.record["token"], None
        state, existing = read_lock(self.path)
        if state in ("live", "stale", "foreign") and existing.get("token") == token:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self.path)
            LOGGER.info("measurement_lock_released stack=%s", STACK_DIRS[self.stack])
            return True
        LOGGER.warning(
            "measurement_lock_lost stack=%s state=%s", STACK_DIRS[self.stack], state
        )
        return False

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


@dataclass(frozen=True)
class HealthSample:
    """One health probe result a runner records next to a case; no response body is kept."""

    target: str
    ok: bool
    status: int | None
    reason: str
    latency_ms: int
    checked_at: str

    def as_record(self):
        return asdict(self)


def probe_health(
    url, *, target, timeout=2.0, clock=time.time, monotonic=time.monotonic
):
    """GET one loopback health URL; never raises for network errors, only for a non-loopback URL.

    ``ok`` is true only for HTTP 200. ``reason`` is "ok", "http_<status>", "connection_refused",
    "timeout" or "unreachable".
    """
    parts = urlsplit(url)
    if parts.scheme != "http" or parts.hostname not in LOOPBACK_HOSTS:
        raise ValueError("health_url_not_loopback")
    checked_at = iso_utc(clock())
    started = monotonic()
    status, reason = None, "unreachable"
    connection = http.client.HTTPConnection(
        parts.hostname, parts.port or 80, timeout=timeout
    )
    try:
        connection.request("GET", parts.path or "/", headers={"Connection": "close"})
        response = connection.getresponse()
        response.read(MAX_HEALTH_BODY)
        status = response.status
        reason = "ok" if status == 200 else f"http_{status}"
    except ConnectionRefusedError:
        reason = "connection_refused"
    except TimeoutError:
        reason = "timeout"
    except (OSError, http.client.HTTPException):
        reason = "unreachable"
    finally:
        connection.close()
    latency = max(0, int((monotonic() - started) * 1000))
    return HealthSample(target, status == 200, status, reason, latency, checked_at)


def probe_core(url=CORE_HEALTH_URL, **kwargs):
    """Probe llama's /health on the CORE loopback port (503 while the model loads)."""
    return probe_health(url, target="core", **kwargs)


def probe_app(url=APP_HEALTH_URL, **kwargs):
    """Probe the Aevra app's /healthz on port 7090."""
    return probe_health(url, target="app", **kwargs)
