"""Run one model-written Python program in the code.run sandbox (ADR-209 §5).

Isolation: bwrap with every namespace unshared (no network), a user namespace that cannot
create more, uid/gid 65534, no capabilities, a cleared environment, read-only /usr and venv,
a private size-capped /work tmpfs, copies of the code and input files, a sealed seccomp deny
list and prlimit resource limits. The supervisor reads bounded stdout, stderr and framed
output files from pipes, enforces the wall clock, and returns only after the sandbox PID
namespace is confirmed gone (``Sandbox.retire``). Code, program output and file names never
reach a logger.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import platform
import selectors
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

from src.application.services.web_fetch_tasks import finish_owned, spawn_owned
from src.infrastructure.artifact_store import ArtifactStoreError, display_name
from src.infrastructure.code_seccomp import CodeSeccompError, code_filter, supported
from src.infrastructure.sandbox_process import Sandbox

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
WORKER = ROOT / "scripts" / "code_sandbox_worker.py"
LOCK = ROOT / "configs" / "code-venv" / "requirements.lock"
MANIFEST = "aevra-code-venv.json"
DEFAULT_VENV = Path.home() / ".local" / "share" / "aevra" / "code-venv"
BWRAP = "/usr/bin/bwrap"
PRLIMIT = "/usr/bin/prlimit"
VENV_MOUNT = "/opt/venv"
WORKER_MOUNT = "/opt/aevra/worker.py"
# ADR-222 §10: the office helper library, bound read-only only in the files layout; the
# worker puts its folder on sys.path when it exists, so ``import aevra_office`` works there.
OFFICE_LIB = ROOT / "scripts" / "code_sandbox_lib" / "aevra_office.py"
LIB_MOUNT = "/opt/aevra/lib/aevra_office.py"
FRAME_SLACK = 65536
# Input layouts (ADR-222): "data" is the measured /work/in layout; "files" puts the inputs,
# read-only, in the program's working directory /work/out, where its outputs are collected.
DATA_LAYOUT = "data"
FILES_LAYOUT = "files"
LAYOUTS = frozenset({DATA_LAYOUT, FILES_LAYOUT})
# The files layout lists the turn's and the conversation's files: at most this many, as many
# as one message may carry and as the data layout reads, within the same byte caps.
FILES_LAYOUT_INPUTS = 10
READ_CHUNK = 65536
# Finite readiness reasons (ADR-209 §5.6); "probe_pending" until the first probe finished
# and "cleanup_uncertain" after a run whose namespace could not be confirmed gone.
REASONS = frozenset(
    {
        "ready",
        "disabled",
        "platform_unsupported",
        "bwrap_missing",
        "prlimit_missing",
        "venv_missing",
        "venv_unsafe",
        "venv_stale",
        "seccomp_unsupported",
        "probe_failed",
        "probe_pending",
        "cleanup_uncertain",
    }
)
STATUSES = frozenset(
    {
        "completed",
        "error",
        "timeout",
        "cpu_limit",
        "memory_limit",
        "output_limit",
        "cancelled",
    }
)
# Finite failures of the run itself, with their HTTP status (ADR-209 §7.8).
STATUS = {
    "code_run_unavailable": 503,
    "code_run_busy": 429,
    "code_cleanup_uncertain": 503,
    "code_input_not_found": 404,
    "code_input_too_large": 413,
    "code_input_invalid": 422,
    "code_output_invalid": 502,
}


class CodeRunError(RuntimeError):
    """Carry one finite code.run failure code and its HTTP status."""

    def __init__(self, code):
        self.code = code if code in STATUS else "code_run_unavailable"
        self.status = STATUS[self.code]
        super().__init__(self.code)


@dataclass(frozen=True)
class CodePolicy:
    """Every limit of one run; the values are pinned by tests/test_code_sandbox.py."""

    code_chars: int = 12000
    code_bytes: int = 49152
    max_input_files: int = FILES_LAYOUT_INPUTS
    # The largest file the app keeps can be edited: 50 MiB in, its copy out, plan beside it.
    max_input_file_bytes: int = 50 * 1024 * 1024
    max_input_total_bytes: int = 52 * 1024 * 1024
    wall_seconds: float = 30
    cpu_soft_seconds: int = 20
    cpu_hard_seconds: int = 25
    address_space_bytes: int = 2147483648
    file_size_bytes: int = 54525952
    file_descriptors: int = 128
    threads: int = 64
    work_tmpfs_bytes: int = 100663296
    stdout_capture: int = 65536
    stderr_capture: int = 16384
    max_output_files: int = 4
    max_output_file_bytes: int = 50 * 1024 * 1024
    max_output_total_bytes: int = 52 * 1024 * 1024
    max_out_entries: int = 64
    # Above one whole run: the program or the edit plan that waits is written already.
    slot_wait_seconds: float = 35
    probe_seconds: float = 15


@dataclass(frozen=True)
class CodeRunResult:
    """The bounded outcome of one run; files are (name, bytes) pairs not yet verified."""

    status: str
    exit_code: int | None
    elapsed_ms: int
    stdout: bytes
    stdout_truncated: bool
    stderr: bytes
    files: tuple = ()
    files_skipped: int = 0
    output_code: str | None = None
    # The names of the inputs the program opened (data layout); None when that is not known.
    opened: tuple | None = None


def resource_arguments(policy):
    """Return the prlimit arguments derived from the policy."""
    return [
        f"--as={policy.address_space_bytes}",
        f"--cpu={policy.cpu_soft_seconds}:{policy.cpu_hard_seconds}",
        f"--fsize={policy.file_size_bytes}",
        f"--nofile={policy.file_descriptors}",
        f"--nproc={policy.threads}",
        "--core=0",
    ]


def font_cache(venv):
    """Return the matplotlib font cache the setup script built in the venv, or None."""
    folder = Path(venv) / "share" / "mpl"
    try:
        names = sorted(
            entry.name
            for entry in os.scandir(folder)
            if entry.name.startswith("fontlist-")
            and entry.name.endswith(".json")
            and entry.is_file(follow_symlinks=False)
        )
    except OSError:
        return None
    return names[-1] if names else None


def sandbox_command(
    policy,
    venv,
    *,
    code_fd,
    worker_fd,
    filter_fd,
    results_fd,
    inputs=(),
    layout=DATA_LAYOUT,
    lib_fd=None,
):
    """Build the exact bwrap argv; ``inputs`` are (descriptor, file name) pairs.

    The data layout binds each input read-only at /work/in/<name> and starts in /work. The
    files layout (ADR-222) binds them read-only in /work/out and starts there, so a program
    opens the user's files by name and saves its edited copies next to them; ``lib_fd``
    (files layout only) binds the office helper library read-only at LIB_MOUNT.
    """
    if layout not in LAYOUTS:
        raise ValueError("invalid_layout")
    venv = os.path.realpath(venv)
    folder, start = (
        ("/work/out/", "/work/out")
        if layout == FILES_LAYOUT
        else ("/work/in/", "/work")
    )
    command = [
        BWRAP,
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--assert-userns-disabled",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--uid",
        "65534",
        "--gid",
        "65534",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--dir",
        "/etc",
    ]
    if os.path.isdir("/etc/fonts"):
        command += ["--ro-bind", "/etc/fonts", "/etc/fonts"]
    command += [
        "--ro-bind",
        venv,
        VENV_MOUNT,
        "--ro-bind-data",
        str(worker_fd),
        WORKER_MOUNT,
    ]
    if layout == FILES_LAYOUT and lib_fd is not None:
        command += ["--ro-bind-data", str(lib_fd), LIB_MOUNT]
    command += [
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        # The /dev tmpfs is otherwise writable and not size-capped.
        "--remount-ro",
        "/dev",
        "--size",
        str(policy.work_tmpfs_bytes),
        "--perms",
        "0777",
        "--tmpfs",
        "/work",
        "--perms",
        "0777",
        "--dir",
        "/work/out",
        "--perms",
        "0777",
        "--dir",
        "/work/tmp",
        "--dir",
        "/work/in",
    ]
    cache = font_cache(venv)
    if cache is not None:
        command += [
            "--perms",
            "0777",
            "--dir",
            "/work/tmp/mpl",
            "--ro-bind",
            os.path.join(venv, "share", "mpl", cache),
            "/work/tmp/mpl/" + cache,
        ]
    command += ["--ro-bind-data", str(code_fd), "/work/main.py"]
    for descriptor, name in inputs:
        command += ["--ro-bind-data", str(descriptor), folder + name]
    command += [
        "--remount-ro",
        "/",
        "--chdir",
        start,
        "--setenv",
        "PATH",
        VENV_MOUNT + "/bin:/usr/bin",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "HOME",
        "/work/tmp",
        "--setenv",
        "TMPDIR",
        "/work/tmp",
        "--setenv",
        "MPLBACKEND",
        "Agg",
        "--setenv",
        "MPLCONFIGDIR",
        "/work/tmp/mpl",
        "--setenv",
        "XDG_CACHE_HOME",
        "/work/tmp/cache",
        "--setenv",
        "OPENBLAS_NUM_THREADS",
        "1",
        "--setenv",
        "OMP_NUM_THREADS",
        "1",
        "--setenv",
        "MKL_NUM_THREADS",
        "1",
        "--setenv",
        "NUMEXPR_MAX_THREADS",
        "1",
        "--setenv",
        "PYTHONHASHSEED",
        "0",
        "--setenv",
        "PYTHONDONTWRITEBYTECODE",
        "1",
        "--setenv",
        "MALLOC_ARENA_MAX",
        "2",
        "--seccomp",
        str(filter_fd),
        "--",
        PRLIMIT,
        *resource_arguments(policy),
        "--",
        VENV_MOUNT + "/bin/python",
        "-I",
        "-B",
        "-X",
        "utf8",
        WORKER_MOUNT,
        "--results-fd",
        str(results_fd),
    ]
    return command


def input_name(value):
    """Return a validated input file name (a plain display name) or raise code_input_invalid."""
    name = value
    try:
        display_name(value)
    except ArtifactStoreError:
        raise CodeRunError("code_input_invalid") from None
    if name in {".", ".."} or "/" in name or "\x00" in name:
        raise CodeRunError("code_input_invalid")
    return name


def check_code(policy, code):
    """Refuse code outside the policy bounds (the registry validates first)."""
    if (
        type(code) is not str
        or not code.strip()
        or len(code.encode("utf-16-le", "surrogatepass")) // 2 > policy.code_chars
    ):
        raise ValueError("invalid_tool_args")
    try:
        raw = code.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("invalid_tool_args") from None
    if len(raw) > policy.code_bytes:
        raise ValueError("invalid_tool_args")
    return raw


def check_inputs(policy, inputs):
    """Validate (name, bytes) inputs: count, unique names and byte caps."""
    inputs = tuple(inputs)
    if len(inputs) > policy.max_input_files:
        raise CodeRunError("code_input_invalid")
    names, total = set(), 0
    for item in inputs:
        if not isinstance(item, tuple) or len(item) != 2:
            raise CodeRunError("code_input_invalid")
        name, content = item
        name = input_name(name)
        if name in names or type(content) is not bytes:
            raise CodeRunError("code_input_invalid")
        if len(content) > policy.max_input_file_bytes:
            raise CodeRunError("code_input_too_large")
        total += len(content)
        names.add(name)
    if total > policy.max_input_total_bytes:
        raise CodeRunError("code_input_too_large")
    return inputs


def data_fd(name, content):
    """Return a CLOEXEC memfd holding ``content`` with its offset at 0 (bwrap reads from there)."""
    descriptor = os.memfd_create(name, os.MFD_CLOEXEC)
    try:
        view = memoryview(content)
        while view:
            count = os.write(descriptor, view)
            if count <= 0:
                raise OSError("memfd_write_failed")
            view = view[count:]
        os.lseek(descriptor, 0, os.SEEK_SET)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def parse_results(raw, policy):
    """Parse the strict frame stream; return (files, skipped, opened) or raise.

    ``opened`` are the input names the worker says the program opened, or None. The program
    runs beside the worker, so the names only word a note and decide about one more run.
    """
    files, offset, total, ended, skipped = [], 0, 0, False, 0
    opened = None
    try:
        while offset < len(raw):
            if ended:
                raise ValueError("data_after_end")
            end = raw.index(b"\n", offset)
            header = json.loads(raw[offset:end].decode("utf-8"))
            offset = end + 1
            if type(header) is not dict:
                raise ValueError("header")
            if set(header) - {"opened"} == {"end", "skipped"}:
                if header["end"] is not True or type(header["skipped"]) is not int:
                    raise ValueError("end")
                if header["skipped"] < 0:
                    raise ValueError("end")
                ended, skipped = True, header["skipped"]
                if "opened" in header:
                    names = header["opened"]
                    if type(names) is not list or any(
                        type(x) is not str for x in names
                    ):
                        raise ValueError("opened")
                    opened = tuple(names)
                continue
            if set(header) != {"name", "size"}:
                raise ValueError("header")
            name, size = header["name"], header["size"]
            if (
                type(name) is not str
                or not name
                or len(name) > 255
                or type(size) is not int
                or not 0 < size <= policy.max_output_file_bytes
                or len(files) >= policy.max_output_files
                or total + size > policy.max_output_total_bytes
                or offset + size > len(raw)
            ):
                raise ValueError("frame")
            files.append((name, bytes(raw[offset : offset + size])))
            offset += size
            total += size
        if not ended:
            raise ValueError("no_end")
    except (ValueError, UnicodeError, RecursionError):
        raise CodeRunError("code_output_invalid") from None
    return tuple(files), skipped, opened


def exit_status(returncode):
    """Map the launcher return code to a finite run status."""
    if returncode == 0:
        return "completed", None
    if returncode == 3:
        return "memory_limit", None
    if returncode == 4:
        return "error", "code_worker_protocol"
    # bwrap reports a signal death as 128 + signal; SIGXCPU at the soft limit, SIGKILL at
    # the hard limit (a program that ignores SIGXCPU).
    if returncode in (-24, 152, -9, 137):
        return "cpu_limit", None
    return "error", None


def run_code(
    policy,
    venv,
    code,
    inputs,
    stop,
    *,
    command=sandbox_command,
    worker=WORKER,
    layout=DATA_LAYOUT,
    library=OFFICE_LIB,
):
    """Run one program and return a CodeRunResult only after its namespace is gone.

    Raises CodeRunError for infrastructure failures (unavailable, cleanup uncertain).
    """
    if layout not in LAYOUTS:
        raise CodeRunError("code_input_invalid")
    raw_code = check_code(policy, code)
    inputs = check_inputs(policy, inputs)
    started = time.monotonic()
    deadline = started + policy.wall_seconds
    descriptors = []
    results_r = results_w = None
    sandbox = None
    status = None
    stdout, stderr, frames = bytearray(), bytearray(), bytearray()
    stdout_truncated = False
    selector = selectors.DefaultSelector()
    try:
        if stop.is_set():
            return CodeRunResult("cancelled", None, 0, b"", False, b"")
        try:
            worker_bytes = Path(worker).read_bytes()
            code_fd = data_fd("code-run-main", raw_code)
            descriptors.append(code_fd)
            worker_fd = data_fd("code-run-worker", worker_bytes)
            descriptors.append(worker_fd)
            lib_fd = None
            if layout == FILES_LAYOUT:
                lib_fd = data_fd("code-run-lib", Path(library).read_bytes())
                descriptors.append(lib_fd)
            input_fds = []
            for name, content in inputs:
                descriptor = data_fd("code-run-input", content)
                descriptors.append(descriptor)
                input_fds.append((descriptor, input_name(name)))
            results_r, results_w = os.pipe2(os.O_CLOEXEC)
        except OSError:
            raise CodeRunError("code_run_unavailable") from None
        try:
            with code_filter() as filter_fd:
                # The data layout keeps the measured call, so a custom command still fits.
                extra = (
                    {"layout": layout, "lib_fd": lib_fd}
                    if layout != DATA_LAYOUT
                    else {}
                )
                argv = command(
                    policy,
                    venv,
                    code_fd=code_fd,
                    worker_fd=worker_fd,
                    filter_fd=filter_fd,
                    results_fd=results_w,
                    inputs=input_fds,
                    **extra,
                )
                sandbox = Sandbox(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    pass_fds=(
                        code_fd,
                        worker_fd,
                        filter_fd,
                        results_w,
                        *(descriptor for descriptor, _ in input_fds),
                        *(() if lib_fd is None else (lib_fd,)),
                    ),
                    env={},
                    close_fds=True,
                    start_new_session=True,
                )
        except (OSError, CodeSeccompError):
            raise CodeRunError("code_run_unavailable") from None
        # The child holds its own copies; the write end must close here so EOF can arrive.
        os.close(results_w)
        results_w = None
        streams = {
            sandbox.process.stdout.fileno(): "stdout",
            sandbox.process.stderr.fileno(): "stderr",
            results_r: "results",
        }
        for descriptor, label in streams.items():
            os.set_blocking(descriptor, False)
            selector.register(descriptor, selectors.EVENT_READ, label)
        while selector.get_map() and status is None:
            if stop.is_set():
                status = "cancelled"
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                status = "timeout"
                break
            for key, _ in selector.select(min(0.05, remaining)):
                try:
                    data = os.read(key.fd, READ_CHUNK)
                except BlockingIOError:
                    continue
                except OSError:
                    data = b""
                if not data:
                    selector.unregister(key.fd)
                    continue
                if key.data == "stdout":
                    room = policy.stdout_capture - len(stdout)
                    stdout.extend(data[: max(room, 0)])
                    if len(data) > room:
                        stdout_truncated = True
                        status = "output_limit"
                        break
                elif key.data == "stderr":
                    room = policy.stderr_capture - len(stderr)
                    stderr.extend(data[: max(room, 0)])
                    if len(data) > room:
                        status = "output_limit"
                        break
                else:
                    frames.extend(data)
                    if len(frames) > policy.max_output_total_bytes + FRAME_SLACK:
                        status = "output_limit"
                        break
        if status is None:
            # Every pipe closed; a process may still run without them until the deadline.
            while True:
                if stop.is_set():
                    status = "cancelled"
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    status = "timeout"
                    break
                try:
                    sandbox.process.wait(timeout=min(0.05, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
    finally:
        selector.close()
        confirmed = True
        if sandbox is not None:
            confirmed = sandbox.retire(status or "exit")
            LOGGER.info("code_run_namespace_joined status=%s", status or "exit")
        for descriptor in descriptors:
            os.close(descriptor)
        for descriptor in (results_r, results_w):
            if descriptor is not None:
                os.close(descriptor)
        if sandbox is not None:
            for stream in (sandbox.process.stdout, sandbox.process.stderr):
                if stream is not None and not stream.closed:
                    stream.close()
    if not confirmed:
        raise CodeRunError("code_cleanup_uncertain")
    exit_code = sandbox.process.returncode
    output_code = None
    if status is None:
        status, output_code = exit_status(exit_code)
    files, skipped, opened = (), 0, None
    # Only a worker that returned ran its collector; any other stream is incomplete.
    if status in {"completed", "error", "memory_limit"}:
        try:
            files, skipped, opened = parse_results(bytes(frames), policy)
        except CodeRunError as error:
            output_code = output_code or error.code
    return CodeRunResult(
        status,
        exit_code if status not in {"timeout", "cancelled", "output_limit"} else None,
        round((time.monotonic() - started) * 1000),
        bytes(stdout),
        stdout_truncated,
        bytes(stderr),
        files,
        skipped,
        output_code,
        opened,
    )


def venv_reason(venv, *, verify_manifest=True, lock=LOCK):
    """Return the first static readiness failure of the venv, or None."""
    venv = Path(venv)
    try:
        info = os.stat(venv)
    except OSError:
        return "venv_missing"
    if not stat.S_ISDIR(info.st_mode):
        return "venv_missing"
    python = venv / "bin" / "python"
    if not os.path.lexists(python):
        return "venv_missing"
    real = Path(os.path.realpath(python))
    if real.parent != Path("/usr/bin") or not real.name.startswith("python3"):
        return "venv_unsafe"
    uid = os.getuid()
    try:
        for directory, names, files in os.walk(venv):
            entry = os.lstat(directory)
            if entry.st_uid != uid or entry.st_mode & 0o022:
                return "venv_unsafe"
            for name in (*names, *files):
                # Symlinks (lib64 -> lib, bin/python) have no mode of their own.
                path = os.path.join(directory, name)
                entry = os.lstat(path)
                if not stat.S_ISLNK(entry.st_mode) and (
                    entry.st_uid != uid or entry.st_mode & 0o022
                ):
                    return "venv_unsafe"
    except OSError:
        return "venv_unsafe"
    if not verify_manifest:
        return None
    try:
        manifest = json.loads((venv / MANIFEST).read_text(encoding="utf-8"))
        expected = hashlib.sha256(Path(lock).read_bytes()).hexdigest()
    except (OSError, ValueError):
        return "venv_stale"
    if (
        type(manifest) is not dict
        or manifest.get("schema") != 1
        or manifest.get("lock_sha256") != expected
    ):
        return "venv_stale"
    return None


def readiness(venv, *, verify_manifest=True, lock=LOCK):
    """Return (ready, reason) from static checks only; the probe decides the rest."""
    if sys.platform != "linux" or platform.machine() != "x86_64":
        return False, "platform_unsupported"
    if not (os.path.isfile(BWRAP) and os.access(BWRAP, os.X_OK)):
        return False, "bwrap_missing"
    if not (os.path.isfile(PRLIMIT) and os.access(PRLIMIT, os.X_OK)):
        return False, "prlimit_missing"
    if not supported():
        return False, "seccomp_unsupported"
    reason = venv_reason(venv, verify_manifest=verify_manifest, lock=lock)
    if reason is not None:
        return False, reason
    return True, "ready"


class CodeRunner:
    """Async facade: one run at a time, probed readiness, cancellation joins the namespace."""

    def __init__(
        self,
        venv=DEFAULT_VENV,
        *,
        policy=CodePolicy(),
        command=sandbox_command,
        verify_manifest=True,
        lock=LOCK,
    ):
        self.venv = Path(venv)
        self.policy = policy
        self.command = command
        self.verify_manifest = verify_manifest
        self.lock = lock
        self.slot = asyncio.Lock()
        self.ready = False
        self.reason = "probe_pending"
        self.closed = False

    async def probe(self):
        """Check the host and venv, then run print("ok") under the real policy."""
        ready, reason = await asyncio.to_thread(
            readiness, self.venv, verify_manifest=self.verify_manifest, lock=self.lock
        )
        if ready:
            try:
                policy = replace(self.policy, wall_seconds=self.policy.probe_seconds)
                async with asyncio.timeout(self.policy.probe_seconds + 10):
                    result = await self.execute('print("ok")', (), policy)
                ok = result.status == "completed" and result.stdout == b"ok\n"
            except (CodeRunError, TimeoutError, OSError):
                ok = False
            ready, reason = (True, "ready") if ok else (False, "probe_failed")
        if self.closed:
            ready, reason = False, "disabled"
        self.ready, self.reason = ready, reason
        LOGGER.info(
            "code_runner_ready ready=%s reason=%s", str(ready).lower(), self.reason
        )
        return ready

    async def execute(self, code, inputs, policy=None, layout=DATA_LAYOUT):
        """Run one program in a thread; a cancelled caller stops and joins it first."""
        stop = threading.Event()
        extra = {"layout": layout} if layout != DATA_LAYOUT else {}
        task = spawn_owned(
            asyncio.to_thread(
                run_code,
                policy or self.policy,
                self.venv,
                code,
                inputs,
                stop,
                command=self.command,
                **extra,
            )
        )
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            stop.set()
            try:
                await finish_owned(task)
            except Exception:
                pass
            raise

    async def run(self, code, inputs=(), layout=DATA_LAYOUT):
        """Run one program under the single slot; raises CodeRunError for infrastructure failures."""
        if self.closed or not self.ready:
            raise CodeRunError("code_run_unavailable")
        if layout not in LAYOUTS:
            raise CodeRunError("code_input_invalid")
        try:
            async with asyncio.timeout(max(self.policy.slot_wait_seconds, 0.001)):
                await self.slot.acquire()
        except TimeoutError:
            raise CodeRunError("code_run_busy") from None
        run_id = uuid4()
        try:
            LOGGER.info(
                "code_run_started run_id=%s code_bytes=%d inputs=%d",
                run_id,
                len(code.encode("utf-8", "replace")) if isinstance(code, str) else 0,
                len(tuple(inputs)),
            )
            try:
                if layout == DATA_LAYOUT:
                    result = await self.execute(code, inputs)
                else:
                    result = await self.execute(code, inputs, layout=layout)
            except CodeRunError as error:
                if error.code == "code_cleanup_uncertain":
                    self.ready, self.reason = False, "cleanup_uncertain"
                LOGGER.warning("code_run_failed run_id=%s code=%s", run_id, error.code)
                raise
            except asyncio.CancelledError:
                LOGGER.info("code_run_cancelled_joined run_id=%s", run_id)
                raise
            LOGGER.info(
                "code_run_finished run_id=%s status=%s exit_code=%s stdout_bytes=%d "
                "stderr_bytes=%d files=%d skipped=%d elapsed_ms=%d",
                run_id,
                result.status,
                result.exit_code if result.exit_code is not None else "-",
                len(result.stdout),
                len(result.stderr),
                len(result.files),
                result.files_skipped,
                result.elapsed_ms,
            )
            return result
        finally:
            self.slot.release()

    async def close(self):
        """Refuse new runs; a run in progress finishes or is cancelled by its own caller."""
        self.closed = True
        self.ready, self.reason = False, "disabled"
