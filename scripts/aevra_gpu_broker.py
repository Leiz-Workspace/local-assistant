#!/usr/bin/env python3
"""Host broker for exclusive GPU jobs of the Aevra app (ADR-228 §5, INFRA-4).

The app (apps/harness/gpu_broker.py) only writes $XDG_RUNTIME_DIR/aevra-gpu/request.json
{id, job_kind, stack, eta_seconds, requested_at}. aevra-gpu.path starts aevra-gpu.service, whose main command is
``aevra-gpu-broker handle-request``. That command, outside the app's cgroup:

1. takes the handler lock and renames request.json to processing.json (the path unit then does
   not trigger again), validates it strictly and refuses anything older than 120 s;
2. checks, before anything changes, that the owner's private worker allowlist
   (~/.config/aevra/gpu-workers.json) names a worker for this job kind and that the job's
   directory (~/.local/state/aevra/gpu-jobs/<id>) is a private directory of this user;
3. arms a dead-man timer (systemd-run --user --on-active) that runs
   ``aevra-stack llama-resume <stack> --job <id> --lock-wait 960`` if this handler dies or its own
   resume fails; it waits for the guard's flock, so it is never used up while this handler's
   resume still runs, and it is a no-op once CORE is back;
4. runs ``aevra-stack llama-pause <stack> --job <id>``; the guard refuses under a live measurement
   lock, voice or image VRAM in the app, a pending stack switch or an unhealthy CORE;
5. runs the allowlisted worker in its own process group with a minimal environment, bounded by
   min(eta_seconds, the allowlist's max_seconds) (eta_seconds is the bound on the owner's
   approval card) and a MemAvailable floor, and stops it on cancel.json or a signal;
6. kills the worker's whole process group and waits until it is gone;
7. ALWAYS runs ``aevra-stack llama-resume <stack> --job <id>`` once the pause was attempted, and
   disarms the dead-man only after the resume succeeded;
8. writes state.json at every step (pausing, running, resuming, then done, failed or cancelled).

``finish-request`` (ExecStopPost) resumes CORE and records ``interrupted`` when the handler was
killed. The request never names a command, path, flag or environment variable: the job kind
selects an entry of the owner's allowlist and the job id selects a directory under a fixed root.
Only ids, kinds, states, codes and counts are logged.
"""

import argparse
import datetime
import fcntl
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

LOGGER = logging.getLogger("aevra_gpu_broker")
PROJECT = Path(__file__).resolve().parents[1]
# Each name below must equal apps/harness/gpu_broker.py; tests/test_gpu_broker_host.py pins them.
DIRECTORY_NAME = "aevra-gpu"
REQUEST = "request.json"
PROCESSING = "processing.json"
STATE = "state.json"
CANCEL = "cancel.json"
HANDLER_LOCK = "handler.lock"
REQUEST_BYTES = 512
STATE_BYTES = 4096
CANCEL_BYTES = 256
REQUEST_KEYS = frozenset({"id", "job_kind", "stack", "eta_seconds", "requested_at"})
JOB_KINDS = ("image", "image_edit", "video")
# Kinds that no longer exist; an owner allowlist may still name them, and they never run.
RETIRED_KINDS = frozenset({"lipsync"})
STACKS = ("core", "unrestricted")
FINAL = frozenset({"done", "failed", "cancelled"})
MAX_REQUEST_AGE_SECONDS = 120
CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
GUARD_LINE = re.compile(
    r"aevra_stack_(?:refused|failed|interrupted) command=[a-z-]+(?: code=([a-z][a-z0-9_]{0,63}))?"
)
# Equal to gpu_admission.MAX_EXCLUSIVE_SECONDS and the guard's PAUSE_MAX_SECONDS.
MAX_JOB_SECONDS = 2700
# Bounds of the guard commands: llama-pause stops llama (30 s) and waits for the GPU (60 s);
# llama-resume waits for its gates (180 s) and for compose up --wait (600 s).
PAUSE_COMMAND_SECONDS = 300
RESUME_GATE_SECONDS = 180
RESUME_COMMAND_SECONDS = 900
KILL_GRACE_SECONDS = 10
GROUP_GONE_SECONDS = 30
POLL_SECONDS = 1.0
DEADMAN_MARGIN_SECONDS = 120
# The dead-man's llama-resume waits this long for the guard's flock (aevra-stack --lock-wait): the
# handler's own llama-resume holds it for at most RESUME_COMMAND_SECONDS, then is killed.
DEADMAN_LOCK_WAIT_SECONDS = RESUME_COMMAND_SECONDS + 60
SYSTEMD_SECONDS = 30
CONFIG_BYTES = 16384
CONFIG_NAME = "aevra/gpu-workers.json"
JOB_ROOT = Path(".local/state/aevra/gpu-jobs")
JOB_DIR_PLACEHOLDER = "{job_dir}"
MAX_ARGV = 32
MAX_ARG_CHARS = 512
MEM_FLOOR_DEFAULT_MIB = 2048
MEM_FLOOR_MAX_MIB = 65536
UNIT_PREFIX = "aevra-gpu-deadman-"
SERVICE_UNIT = "aevra-gpu.service"
UNIT_FILES = ("aevra-gpu-dir.service", "aevra-gpu.path", "aevra-gpu.service")
UNIT_SOURCE = PROJECT / "stacks" / "systemd"
ROOT_PLACEHOLDER = "@AEVRA_ROOT@"
# Passed from the handler to the guard, as aevra-shell does for the stack switch.
PASS_ENV = (
    "HOME",
    "PATH",
    "XDG_RUNTIME_DIR",
    "LANG",
    "USER",
    "LOGNAME",
    "XDG_CONFIG_HOME",
    "DBUS_SESSION_BUS_ADDRESS",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "AEVRA_STACK_ENV",
)
WORKER_PATH = "/usr/local/bin:/usr/bin:/bin"
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_REFUSED = 3
EXIT_FAILED = 4
EXIT_INTERRUPTED = 130


class BrokerRefused(Exception):
    """A refusal before anything on the host changed; ``code`` is a finite word."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Job:
    """One validated request: labels only."""

    id: str
    job_kind: str
    stack: str
    # The wall time the owner approved (1..MAX_JOB_SECONDS); 0 only in a refused, partial request.
    eta_seconds: int = 0


@dataclass(frozen=True)
class Worker:
    """One allowlisted worker of the owner's private configuration."""

    argv: tuple
    max_seconds: int
    mem_floor_mib: int


def utc_now_text(now):
    return (
        datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
        .replace(microsecond=0)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def unique_object(pairs):
    """Build a JSON object, refusing a duplicated key instead of keeping the last one."""
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate_key")
        value[key] = item
    return value


def reject_constant(_name):
    raise ValueError("bad_constant")


def parse_json(raw):
    return json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=unique_object,
        parse_constant=reject_constant,
    )


def job_identifier(value):
    """The canonical UUID4 text, or None."""
    if not isinstance(value, str):
        return None
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return None
    return value if str(parsed) == value and parsed.version == 4 else None


# -- the private request directory ----------------------------------------------------------------


def open_private_dir(path):
    """Open the request directory; it must be a real directory of this user with mode 0700."""
    descriptor = os.open(
        path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    )
    info = os.fstat(descriptor)
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(descriptor)
        raise PermissionError("request_dir_not_private")
    return descriptor


def read_at(dfd, name, limit):
    """Read a regular file of this user in the directory; None when absent; ValueError if odd."""
    try:
        info = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("not_regular")
    if info.st_uid != os.getuid():
        raise ValueError("wrong_owner")
    if info.st_size > limit:
        raise ValueError("too_large")
    descriptor = os.open(
        name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd
    )
    try:
        fst = os.fstat(descriptor)
        if (fst.st_dev, fst.st_ino) != (info.st_dev, info.st_ino):
            raise ValueError("not_regular")
        data = os.read(descriptor, limit + 1)
    finally:
        os.close(descriptor)
    if len(data) > limit:
        raise ValueError("too_large")
    return data


def discard(dfd, name):
    """Remove a file (or a directory planted in its place) without following links."""
    try:
        info = os.stat(name, dir_fd=dfd, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            shutil.rmtree(name, dir_fd=dfd)
        else:
            os.unlink(name, dir_fd=dfd)
    except FileNotFoundError:
        pass


def write_at(dfd, name, record):
    """Write a JSON record atomically with mode 0600 (temporary file, fsync, rename)."""
    payload = (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")
    temporary = f".{name}.{os.getpid()}.tmp"
    discard(dfd, temporary)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open(temporary, flags, 0o600, dir_fd=dfd)
    try:
        os.write(descriptor, payload)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    os.fsync(dfd)


def validate_request(raw, now):
    """Return (reason, job); reason is None when valid, "expired" when only the time is off."""
    if raw is None:
        return "missing", None
    try:
        data = parse_json(raw)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return "bad_json", None
    if not isinstance(data, dict):
        return "not_object", None
    identifier = job_identifier(data.get("id"))
    kind = data.get("job_kind") if data.get("job_kind") in JOB_KINDS else None
    stack = data.get("stack") if data.get("stack") in STACKS else None
    eta = data.get("eta_seconds")
    if type(eta) is not int or not 1 <= eta <= MAX_JOB_SECONDS:
        eta = None
    partial = Job(identifier or "", kind or "", stack or "", eta or 0)
    if set(data) != REQUEST_KEYS:
        return "bad_keys", partial
    if identifier is None:
        return "bad_id", partial
    if kind is None:
        return "bad_job_kind", partial
    if stack is None:
        return "bad_stack", partial
    if eta is None:
        return "bad_eta", partial
    requested = data.get("requested_at")
    if not isinstance(requested, str) or not 10 <= len(requested) <= 40:
        return "bad_time", partial
    try:
        moment = datetime.datetime.fromisoformat(requested)
    except ValueError:
        return "bad_time", partial
    if moment.tzinfo is None or moment.utcoffset() != datetime.timedelta(0):
        return "bad_time", partial
    if abs(now - moment.timestamp()) > MAX_REQUEST_AGE_SECONDS:
        return "expired", partial
    return None, partial


# -- the owner's worker allowlist -----------------------------------------------------------------


def config_path(environ):
    base = environ.get("XDG_CONFIG_HOME") or os.path.join(
        environ.get("HOME", ""), ".config"
    )
    return Path(base) / CONFIG_NAME


def load_workers(path):
    """Return {job_kind: Worker} from the owner's private allowlist; {} when it is absent.

    The file must be a regular file of this user with no group or other bits, at most 16 KiB,
    JSON without duplicate keys: {"version": 1, "workers": {kind: {argv, max_seconds,
    mem_floor_mib}}}. argv[0] is an absolute executable; "{job_dir}" may appear only as a whole
    argument. An entry of a retired kind is ignored, whatever it holds. Anything else refuses every
    job with config_invalid.
    """
    try:
        descriptor = os.open(
            path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        )
    except FileNotFoundError:
        return {}
    except OSError:
        raise BrokerRefused("config_invalid") from None
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_size > CONFIG_BYTES
        ):
            raise BrokerRefused("config_invalid")
        raw = os.read(descriptor, CONFIG_BYTES + 1)
    finally:
        os.close(descriptor)
    try:
        data = parse_json(raw)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise BrokerRefused("config_invalid") from None
    if (
        not isinstance(data, dict)
        or set(data) != {"version", "workers"}
        or data["version"] != 1
        or not isinstance(data["workers"], dict)
        or not set(data["workers"]) <= RETIRED_KINDS.union(JOB_KINDS)
    ):
        raise BrokerRefused("config_invalid")
    workers = {}
    for kind, entry in data["workers"].items():
        if kind not in RETIRED_KINDS:
            workers[kind] = worker_entry(entry)
    return workers


def worker_entry(entry):
    """Validate one allowlist entry."""
    if not isinstance(entry, dict) or not set(entry) <= {
        "argv",
        "max_seconds",
        "mem_floor_mib",
    }:
        raise BrokerRefused("config_invalid")
    argv, seconds = entry.get("argv"), entry.get("max_seconds")
    floor = entry.get("mem_floor_mib", MEM_FLOOR_DEFAULT_MIB)
    if (
        not isinstance(argv, list)
        or not 1 <= len(argv) <= MAX_ARGV
        or not all(
            isinstance(item, str)
            and 0 < len(item) <= MAX_ARG_CHARS
            and "\x00" not in item
            for item in argv
        )
        or not os.path.isabs(argv[0])
        or any(
            JOB_DIR_PLACEHOLDER in item and item != JOB_DIR_PLACEHOLDER for item in argv
        )
        or type(seconds) is not int
        or not 1 <= seconds <= MAX_JOB_SECONDS
        or type(floor) is not int
        or not 0 <= floor <= MEM_FLOOR_MAX_MIB
    ):
        raise BrokerRefused("config_invalid")
    return Worker(tuple(argv), seconds, floor)


def job_directory(environ, job_id):
    """Return ~/.local/state/aevra/gpu-jobs/<id> when it and its root are private directories."""
    home = environ.get("HOME", "")
    if not home or not os.path.isabs(home):
        raise BrokerRefused("job_dir_invalid")
    root = Path(home) / JOB_ROOT
    for path in (root, root / job_id):
        try:
            info = os.lstat(path)
        except OSError:
            raise BrokerRefused("job_dir_invalid") from None
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise BrokerRefused("job_dir_invalid")
    return root / job_id


# -- host operations (faked in tests) -------------------------------------------------------------


class Host:
    """Real host operations; tests substitute a fake with the same methods."""

    def now(self):
        return time.time()

    def monotonic(self):
        return time.monotonic()

    def sleep(self, seconds):
        time.sleep(seconds)

    def run(self, argv, *, env, timeout):
        """Run a command; return (exit code, bounded stderr text). Timeout reads as exit 4."""
        try:
            completed = subprocess.run(
                argv,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            return EXIT_FAILED, (error.stderr or b"")[-8192:].decode(
                "utf-8", "replace"
            ) + "\ncommand_timeout"
        except OSError:
            return EXIT_FAILED, "command_unavailable"
        return completed.returncode, completed.stderr[-8192:].decode("utf-8", "replace")

    def output(self, argv, *, env, timeout):
        """Run a command; return (exit code, bounded stdout text)."""
        try:
            completed = subprocess.run(
                argv,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            return EXIT_FAILED, ""
        return completed.returncode, completed.stdout[:256].decode("ascii", "replace")

    def spawn(self, argv, *, env, cwd, log):
        return subprocess.Popen(
            argv,
            env=env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            close_fds=True,
        )

    def kill_group(self, pgid, signum):
        try:
            os.killpg(pgid, signum)
        except ProcessLookupError:
            pass

    def group_alive(self, pgid):
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def mem_available_kib(self):
        try:
            with open("/proc/meminfo", encoding="ascii") as stream:
                for line in stream:
                    if line.startswith("MemAvailable:"):
                        return int(line.split()[1])
        except (OSError, ValueError, IndexError):
            return None
        return None

    def which(self, name, path):
        return shutil.which(name, path=path)


# -- the broker -----------------------------------------------------------------------------------


class Broker:
    """One handle-request or finish-request run."""

    def __init__(self, host, environ, project=PROJECT):
        self.host, self.environ, self.project = host, environ, project
        self.interrupted = False
        runtime = environ.get("XDG_RUNTIME_DIR", "")
        self.directory = (
            Path(runtime) / DIRECTORY_NAME
            if runtime and os.path.isabs(runtime)
            else None
        )
        self.stack_bin = project / "stacks" / "bin" / "aevra-stack"
        self.dfd = None
        self.started = None
        self.expected_end = None

    # -- signals and environment ----------------------------------------------------------

    def on_signal(self, signum, frame):
        """A stop of the service: finish the job's cleanup, never leave CORE paused."""
        if not self.interrupted:
            LOGGER.warning("aevra_gpu_broker_signal signal=%d", signum)
        self.interrupted = True

    def guard_env(self):
        return {name: self.environ[name] for name in PASS_ENV if self.environ.get(name)}

    def worker_env(self):
        env = dict(
            HOME=self.environ.get("HOME", ""),
            PATH=WORKER_PATH,
            LANG="C.UTF-8",
            CUDA_VISIBLE_DEVICES="0",
            HF_HUB_OFFLINE="1",
            TRANSFORMERS_OFFLINE="1",
            PYTHONNOUSERSITE="1",
        )
        return env

    # -- state.json -------------------------------------------------------------------------

    def record(self, job, state, code=None, worker_exit=None):
        """Write state.json for the app; a failure to write is logged, never raised."""
        record = dict(
            id=job.id or None,
            job_kind=job.job_kind or None,
            stack=job.stack or None,
            state=state,
        )
        if code is not None:
            record["code"] = code
        if worker_exit is not None:
            record["worker_exit"] = max(-255, min(255, worker_exit))
        record["started_at"] = utc_now_text(self.started or self.host.now())
        if self.expected_end is not None:
            record["expected_end"] = utc_now_text(self.expected_end)
        if state in FINAL:
            record["finished_at"] = utc_now_text(self.host.now())
        try:
            write_at(self.dfd, STATE, record)
        except OSError:
            LOGGER.error(
                "aevra_gpu_broker_state_write_failed id=%s state=%s", job.id, state
            )
        LOGGER.info(
            "aevra_gpu_broker_state id=%s kind=%s stack=%s state=%s code=%s",
            job.id or "-",
            job.job_kind or "-",
            job.stack or "-",
            state,
            code or "-",
        )

    def cancel_requested(self, job):
        """Whether cancel.json names this job."""
        try:
            raw = read_at(self.dfd, CANCEL, CANCEL_BYTES)
            data = parse_json(raw) if raw is not None else None
        except (OSError, ValueError, UnicodeDecodeError, RecursionError):
            return False
        return isinstance(data, dict) and data.get("id") == job.id

    def clear(self):
        for name in (PROCESSING, CANCEL):
            try:
                discard(self.dfd, name)
            except OSError:
                LOGGER.warning("aevra_gpu_broker_discard_failed name=%s", name)

    # -- guard and systemd ----------------------------------------------------------------------

    def guard(self, *args, timeout):
        """Run aevra-stack; return (exit code, the first refusal or failure code it logged)."""
        code, text = self.host.run(
            [str(self.stack_bin), *args], env=self.guard_env(), timeout=timeout
        )
        found = None
        for line in text.splitlines():
            match = GUARD_LINE.search(line)
            if match and match.group(1):
                found = match.group(1)
                break
        if found is None and "command_timeout" in text:
            found = "command_timeout"
        return code, found

    def unit(self, job):
        return UNIT_PREFIX + job.id

    def arm_deadman(self, job, seconds):
        """Arm the systemd timer that resumes CORE for this job if the handler dies."""
        path = self.environ.get("PATH", WORKER_PATH)
        systemd_run = self.host.which("systemd-run", path)
        if systemd_run is None:
            raise BrokerRefused("deadman_unavailable")
        argv = [
            systemd_run,
            "--user",
            "--quiet",
            "--collect",
            f"--unit={self.unit(job)}",
            f"--on-active={seconds}s",
            "--timer-property=AccuracySec=1s",
            "--description=Aevra GPU job dead-man resume",
        ]
        for name in PASS_ENV:
            value = self.environ.get(name)
            if value and name not in {"HOME", "PATH", "XDG_RUNTIME_DIR"}:
                argv.append(f"--setenv={name}={value}")
        argv += [
            str(self.stack_bin),
            "llama-resume",
            job.stack,
            "--job",
            job.id,
            "--timeout",
            str(RESUME_GATE_SECONDS),
            "--lock-wait",
            str(DEADMAN_LOCK_WAIT_SECONDS),
        ]
        code, _ = self.host.run(argv, env=self.guard_env(), timeout=SYSTEMD_SECONDS)
        if code != 0:
            raise BrokerRefused("deadman_unavailable")
        LOGGER.info("aevra_gpu_broker_deadman_armed id=%s seconds=%d", job.id, seconds)

    def disarm_deadman(self, job):
        path = self.environ.get("PATH", WORKER_PATH)
        systemctl = self.host.which("systemctl", path)
        if systemctl is None:
            LOGGER.warning("aevra_gpu_broker_deadman_disarm_failed id=%s", job.id)
            return
        code, _ = self.host.run(
            [systemctl, "--user", "stop", self.unit(job) + ".timer"],
            env=self.guard_env(),
            timeout=SYSTEMD_SECONDS,
        )
        if code == 0:
            LOGGER.info("aevra_gpu_broker_deadman_disarmed id=%s", job.id)
        else:
            # A later dead-man resume of this job is a no-op: the guard skips when the record is
            # gone or names another job.
            LOGGER.warning("aevra_gpu_broker_deadman_disarm_failed id=%s", job.id)

    # -- handle-request -----------------------------------------------------------------------

    def take(self):
        """Rename request.json to processing.json; None when there was none."""
        try:
            os.rename(REQUEST, PROCESSING, src_dir_fd=self.dfd, dst_dir_fd=self.dfd)
        except FileNotFoundError:
            return None
        except OSError:
            # A directory planted at processing.json blocks the rename; clear it once.
            discard(self.dfd, PROCESSING)
            os.rename(REQUEST, PROCESSING, src_dir_fd=self.dfd, dst_dir_fd=self.dfd)
        try:
            return read_at(self.dfd, PROCESSING, REQUEST_BYTES)
        except (OSError, ValueError):
            return b""

    def handle(self):
        if self.directory is None:
            LOGGER.error("aevra_gpu_broker_refused code=runtime_dir_unset")
            return EXIT_REFUSED
        try:
            self.dfd = open_private_dir(self.directory)
        except OSError:
            LOGGER.error("aevra_gpu_broker_refused code=request_dir_invalid")
            return EXIT_REFUSED
        lock = None
        try:
            lock = os.open(
                HANDLER_LOCK,
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=self.dfd,
            )
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                LOGGER.warning("aevra_gpu_broker_refused code=handler_busy")
                return EXIT_REFUSED
            return self.handle_locked()
        finally:
            if lock is not None:
                os.close(lock)
            os.close(self.dfd)
            self.dfd = None

    def handle_locked(self):
        raw = self.take()
        if raw is None:
            LOGGER.info("aevra_gpu_broker_request_none")
            return EXIT_OK
        self.started = self.host.now()
        reason, job = validate_request(raw, self.started)
        job = job or Job("", "", "")
        if reason is not None:
            code = "request_expired" if reason == "expired" else "request_invalid"
            if reason != "expired":
                LOGGER.warning("aevra_gpu_broker_request_invalid reason=%s", reason)
            self.record(job, "failed", code)
            self.clear()
            return EXIT_REFUSED
        LOGGER.info(
            "aevra_gpu_broker_request id=%s kind=%s stack=%s",
            job.id,
            job.job_kind,
            job.stack,
        )
        try:
            worker = self.preflight(job)
        except BrokerRefused as refusal:
            self.record(job, "failed", refusal.code)
            self.clear()
            return EXIT_REFUSED
        if self.cancel_requested(job):
            self.record(job, "cancelled", "cancelled_before_start")
            self.clear()
            return EXIT_OK
        return self.run_job(job, worker)

    def preflight(self, job):
        """Everything that can refuse before the host changes."""
        if not os.access(self.stack_bin, os.X_OK):
            raise BrokerRefused("config_invalid")
        workers = load_workers(config_path(self.environ))
        worker = workers.get(job.job_kind)
        if worker is None:
            raise BrokerRefused("job_kind_unavailable")
        executable = worker.argv[0]
        if not (os.path.isfile(executable) and os.access(executable, os.X_OK)):
            raise BrokerRefused("worker_unavailable")
        job_directory(self.environ, job.id)
        return worker

    @staticmethod
    def job_seconds(job, worker):
        """The worker's wall time: the owner-approved eta, never above the allowlist's bound."""
        return min(job.eta_seconds, worker.max_seconds)

    def run_job(self, job, worker):
        seconds = self.job_seconds(job, worker)
        pause_seconds = min(MAX_JOB_SECONDS, seconds + PAUSE_COMMAND_SECONDS)
        self.expected_end = (
            self.started
            + PAUSE_COMMAND_SECONDS
            + seconds
            + KILL_GRACE_SECONDS
            + GROUP_GONE_SECONDS
            + RESUME_GATE_SECONDS
        )
        self.record(job, "pausing")
        try:
            self.arm_deadman(
                job,
                PAUSE_COMMAND_SECONDS
                + seconds
                + KILL_GRACE_SECONDS
                + GROUP_GONE_SECONDS
                + DEADMAN_MARGIN_SECONDS,
            )
        except BrokerRefused as refusal:
            self.record(job, "failed", refusal.code)
            self.clear()
            return EXIT_REFUSED
        code, found = self.guard(
            "llama-pause",
            job.stack,
            "--job",
            job.id,
            "--seconds",
            str(pause_seconds),
            timeout=PAUSE_COMMAND_SECONDS,
        )
        if code == EXIT_REFUSED:
            # Nothing changed on the host; the guard says why (measurement lock, voice...).
            self.disarm_deadman(job)
            self.record(job, "failed", found or "pause_refused")
            self.clear()
            return EXIT_REFUSED
        worker_exit, outcome = None, None
        try:
            if code == EXIT_INTERRUPTED:
                outcome = "interrupted"
            elif code != EXIT_OK:
                # llama may be stopped (failed record): resume below gives it back.
                outcome = found or "pause_failed"
            elif self.interrupted:
                outcome = "interrupted"
            elif self.cancel_requested(job):
                outcome = "cancelled"
            else:
                self.record(job, "running")
                worker_exit, outcome = self.run_worker(job, worker)
        except BrokerRefused as refusal:
            outcome = refusal.code
        except Exception:
            LOGGER.exception("aevra_gpu_broker_error id=%s", job.id)
            outcome = "broker_error"
        finally:
            # Once the pause was attempted, CORE is always given back.
            exit_code = self.resume(job, worker_exit, outcome)
        return exit_code

    def resume(self, job, worker_exit, outcome):
        """Run llama-resume and record the job's final state; return the handler's exit code."""
        if self.interrupted and outcome is None:
            outcome = "interrupted"
        self.record(job, "resuming", None, worker_exit)
        code, found = self.guard(
            "llama-resume",
            job.stack,
            "--job",
            job.id,
            "--timeout",
            str(RESUME_GATE_SECONDS),
            timeout=RESUME_COMMAND_SECONDS,
        )
        exit_code = EXIT_OK
        if code == EXIT_OK:
            self.disarm_deadman(job)
            if outcome is None and worker_exit != 0:
                outcome = "worker_failed"
            if outcome is None:
                self.record(job, "done", None, worker_exit)
            elif outcome == "cancelled":
                self.record(job, "cancelled", None, worker_exit)
            else:
                self.record(job, "failed", outcome, worker_exit)
                exit_code = (
                    EXIT_INTERRUPTED if outcome == "interrupted" else EXIT_FAILED
                )
        else:
            # The dead-man stays armed: it fires at its deadline, or is already waiting for the
            # guard's flock (--lock-wait) when it fired during this resume, and tries once more.
            # Until then the guard's record keeps chat failing fast.
            LOGGER.error(
                "aevra_gpu_broker_resume_failed id=%s code=%s job_outcome=%s",
                job.id,
                found or code,
                outcome or "done",
            )
            self.record(job, "failed", "core_resume_failed", worker_exit)
            exit_code = EXIT_FAILED
        self.clear()
        return exit_code

    def run_worker(self, job, worker):
        """Run the allowlisted worker; return (exit code or None, outcome code or None)."""
        job_dir = job_directory(self.environ, job.id)
        argv = [
            str(job_dir) if item == JOB_DIR_PLACEHOLDER else item
            for item in worker.argv
        ]
        try:
            log = os.open(
                job_dir / "worker.log",
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
            )
        except OSError:
            return None, "worker_start_failed"
        try:
            try:
                process = self.host.spawn(
                    argv, env=self.worker_env(), cwd=str(job_dir), log=log
                )
            except OSError:
                return None, "worker_start_failed"
        finally:
            os.close(log)
        LOGGER.info(
            "aevra_gpu_broker_worker_started id=%s kind=%s", job.id, job.job_kind
        )
        deadline = self.host.monotonic() + self.job_seconds(job, worker)
        floor_kib = worker.mem_floor_mib * 1024
        outcome = None
        try:
            while process.poll() is None:
                if self.interrupted:
                    outcome = "interrupted"
                elif self.cancel_requested(job):
                    outcome = "cancelled"
                elif self.host.monotonic() >= deadline:
                    outcome = "gpu_job_timeout"
                elif floor_kib:
                    available = self.host.mem_available_kib()
                    if available is None or available < floor_kib:
                        outcome = "gpu_job_memory_floor"
                if outcome is not None:
                    break
                self.host.sleep(POLL_SECONDS)
        finally:
            # Children of the worker stay in its group, even after the worker itself exited.
            self.stop_group(job, process)
        returncode = process.returncode
        LOGGER.info(
            "aevra_gpu_broker_worker_finished id=%s exit=%s outcome=%s",
            job.id,
            returncode,
            outcome or "-",
        )
        return returncode, outcome

    def stop_group(self, job, process):
        """TERM, then KILL the worker's process group and reap the worker; wait until it is gone."""
        pgid = process.pid
        if self.host.group_alive(pgid):
            self.host.kill_group(pgid, signal.SIGTERM)
            deadline = self.host.monotonic() + KILL_GRACE_SECONDS
            while self.host.group_alive(pgid) and self.host.monotonic() < deadline:
                if process.poll() is not None and not self.host.group_alive(pgid):
                    break
                self.host.sleep(0.2)
        if self.host.group_alive(pgid):
            self.host.kill_group(pgid, signal.SIGKILL)
        try:
            process.wait(timeout=GROUP_GONE_SECONDS)
        except subprocess.TimeoutExpired:
            LOGGER.error("aevra_gpu_broker_worker_unreaped id=%s", job.id)
        deadline = self.host.monotonic() + GROUP_GONE_SECONDS
        while self.host.group_alive(pgid) and self.host.monotonic() < deadline:
            self.host.sleep(0.2)
        if self.host.group_alive(pgid):
            # llama-resume still refuses while the GPU is not free (gpu_release_unverified).
            LOGGER.error("aevra_gpu_broker_worker_group_unverified id=%s", job.id)

    # -- finish-request (ExecStopPost) --------------------------------------------------------

    def finish(self):
        """After an unclean end of the service: resume CORE for the job, record interrupted."""
        if self.directory is None:
            return EXIT_OK
        if not self.environ.get("SERVICE_RESULT"):
            # By hand (no ExecStopPost): only while the service is not running a job.
            state = self.service_state()
            if state not in {"inactive", "failed"}:
                LOGGER.error(
                    "aevra_gpu_broker_recover_refused service=%s", state or "unknown"
                )
                return EXIT_REFUSED
        try:
            self.dfd = open_private_dir(self.directory)
        except OSError:
            return EXIT_OK
        try:
            try:
                raw = read_at(self.dfd, PROCESSING, REQUEST_BYTES)
            except (OSError, ValueError):
                raw = b""
            if raw is None:
                return EXIT_OK
            _, job = validate_request(raw, self.host.now())
            self.started = self.host.now()
            code = "interrupted"
            if job is not None and job.id and job.stack:
                state = self.last_state(job)
                if state not in FINAL:
                    rc, found = self.guard(
                        "llama-resume",
                        job.stack,
                        "--job",
                        job.id,
                        "--timeout",
                        str(RESUME_GATE_SECONDS),
                        timeout=RESUME_COMMAND_SECONDS,
                    )
                    if rc == EXIT_OK:
                        self.disarm_deadman(job)
                    else:
                        code = "core_resume_failed"
                    self.record(job, "failed", code)
            else:
                self.record(Job("", "", ""), "failed", code)
            self.clear()
            LOGGER.warning("aevra_gpu_broker_recovered code=%s", code)
            return EXIT_OK
        finally:
            os.close(self.dfd)
            self.dfd = None

    def service_state(self):
        """systemctl --user is-active aevra-gpu.service as one word, or None."""
        systemctl = self.host.which("systemctl", self.environ.get("PATH", WORKER_PATH))
        if systemctl is None:
            return None
        _, text = self.host.output(
            [systemctl, "--user", "is-active", SERVICE_UNIT],
            env=self.guard_env(),
            timeout=SYSTEMD_SECONDS,
        )
        word = text.strip()
        return word if re.fullmatch(r"[a-z-]{1,32}", word) else None

    def last_state(self, job):
        """The state.json state of this job, or None."""
        try:
            raw = read_at(self.dfd, STATE, STATE_BYTES)
            data = parse_json(raw) if raw is not None else None
        except (OSError, ValueError, UnicodeDecodeError, RecursionError):
            return None
        if isinstance(data, dict) and data.get("id") == job.id:
            return data.get("state")
        return None


# -- install-units --------------------------------------------------------------------------------


def install_units(target, project=PROJECT, source=UNIT_SOURCE):
    """Render the three unit templates with this checkout's path into ``target`` (mode 0644)."""
    root = str(project)
    if any(char in root for char in "\n\r%\"'\\ ") or not os.path.isabs(root):
        raise BrokerRefused("project_path_unsupported")
    target.mkdir(parents=True, exist_ok=True)
    written = []
    for name in UNIT_FILES:
        text = (source / (name + ".in")).read_text(encoding="utf-8")
        rendered = text.replace(ROOT_PLACEHOLDER, root)
        path = target / name
        temporary = target / f".{name}.{os.getpid()}.tmp"
        temporary.write_text(rendered, encoding="utf-8")
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
        written.append(path)
    return written


def parser():
    root = argparse.ArgumentParser(prog="aevra-gpu-broker", description=__doc__)
    sub = root.add_subparsers(dest="command", required=True)
    sub.add_parser("handle-request", help="run one queued job (aevra-gpu.service)")
    sub.add_parser(
        "finish-request", help="after an unclean end: resume CORE, record interrupted"
    )
    install = sub.add_parser(
        "install-units", help="write the systemd user units for this checkout"
    )
    install.add_argument(
        "--unit-dir",
        type=Path,
        help="target directory (default ~/.config/systemd/user)",
    )
    return root


def main(argv=None, *, host=None, environ=None, project=PROJECT):
    environ = os.environ if environ is None else environ
    try:
        args = parser().parse_args(argv)
    except SystemExit as error:
        return EXIT_OK if error.code == 0 else EXIT_USAGE
    host = Host() if host is None else host
    if args.command == "install-units":
        target = args.unit_dir or (
            Path(
                environ.get("XDG_CONFIG_HOME")
                or Path(environ.get("HOME", "")) / ".config"
            )
            / "systemd"
            / "user"
        )
        try:
            written = install_units(target, project)
        except (BrokerRefused, OSError) as error:
            LOGGER.error(
                "aevra_gpu_broker_refused code=%s",
                getattr(error, "code", "unit_write_failed"),
            )
            return EXIT_REFUSED
        for path in written:
            print(path)
        print(
            "systemctl --user daemon-reload && systemctl --user enable --now aevra-gpu.path"
        )
        return EXIT_OK
    broker = Broker(host, environ, project)
    previous = {}
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        previous[signum] = signal.signal(signum, broker.on_signal)
    try:
        if args.command == "handle-request":
            return broker.handle()
        return broker.finish()
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(main())
