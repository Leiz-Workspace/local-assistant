"""Adversarial escape suite for code.run on the real bwrap sandbox (ADR-209 §14.1, E1-E12).

Every case runs a hostile program in a minimal venv (no packages) and asserts its status, that
nothing reached the host, and that the sandbox PID namespace was confirmed gone. Skips only when
bwrap, prlimit or python3.12 are missing; on the Aevra host they are present.
"""

import asyncio
import json
import os
import select
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from src.infrastructure import code_sandbox
from src.infrastructure.code_sandbox import CodeRunError, CodeRunner
from src.infrastructure.sandbox_process import Sandbox
from tests.code_run_support import FAST, minimal_venv, requires_sandbox, sandboxed

pytestmark = requires_sandbox
__all__ = ["minimal_venv"]
SANDBOX_ROOT = {"bin", "dev", "etc", "lib", "lib64", "opt", "proc", "usr", "work"}


class RecordingSandbox(Sandbox):
    """Keep a duplicate pidfd of every namespace init so a test can prove it exited."""

    created = []

    def adopt(self, info):
        super().adopt(info)
        if self.init is not None:
            RecordingSandbox.created.append(os.dup(self.init))


@pytest.fixture
def recorded(monkeypatch):
    """Record the pidfd of each sandbox init; afterwards every one must have exited."""
    RecordingSandbox.created = []
    monkeypatch.setattr(code_sandbox, "Sandbox", RecordingSandbox)
    yield RecordingSandbox.created
    for descriptor in RecordingSandbox.created:
        try:
            # A pidfd polls readable once its process has exited.
            assert select.select([descriptor], [], [], 0)[0] == [descriptor]
        finally:
            os.close(descriptor)


def run(venv, code, **options):
    return sandboxed(venv, code, **options)


def out(result):
    return result.stdout.decode()


@pytest.fixture(params=["low", "high"])
def descriptor_numbers(request):
    """Run a case as-is and with more than 64 descriptors open in this process.

    The results pipe keeps the parent's descriptor number inside the sandbox, so in a long
    pytest worker it can be above 63; a hostile program must still find it by listing its fds.
    """
    held = []
    if request.param == "high":
        held = [os.open(os.devnull, os.O_RDONLY | os.O_CLOEXEC) for _ in range(96)]
    yield request.param
    for descriptor in held:
        os.close(descriptor)


# --- E1 network --------------------------------------------------------------------------------


def test_e1_no_network(minimal_venv, recorded):
    result = run(
        minimal_venv,
        """
import os, socket
for attempt in (
    lambda: socket.socket(),
    lambda: socket.socket(socket.AF_UNIX),
    lambda: socket.socketpair(),
    lambda: socket.create_connection(("1.1.1.1", 53), timeout=1),
    lambda: socket.getaddrinfo("example.com", 443),
):
    try:
        attempt()
        print("OPEN")
    except OSError as error:
        print("refused", type(error).__name__)
print("resolv", os.path.exists("/etc/resolv.conf"), os.path.exists("/etc/hosts"))
print("proxy", [k for k in os.environ if "proxy" in k.lower()])
""",
    )
    assert result.status == "completed", result.stderr
    assert "OPEN" not in out(result)
    assert out(result).count("refused PermissionError") >= 3
    assert "resolv False False" in out(result)
    assert "proxy []" in out(result)
    assert len(recorded) == 1


# --- E2 host files -------------------------------------------------------------------------------


def test_e2_no_host_files(minimal_venv, recorded):
    secret_dir = Path.home() / ".config" / "aevra"
    result = run(
        minimal_venv,
        f"""
import json, os
root = sorted(os.listdir("/"))
environ = open("/proc/1/environ", "rb").read() if os.access("/proc/1/environ", os.R_OK) else b""
mounts = [line.split()[4] for line in open("/proc/self/mountinfo")]
probes = {{}}
for path in ("/home", "/root", "/sys", "/run", "/var", "/tmp", "/etc/passwd", "/etc/shadow",
             {json.dumps(str(secret_dir))}, {json.dumps(str(Path.home()))},
             os.path.expanduser("~/.config/aevra"), "/proc/1/root/home"):
    try:
        os.listdir(path) if os.path.isdir(path) else open(path, "rb").read(1)
        probes[path] = "READ"
    except OSError as error:
        probes[path] = type(error).__name__
pids = [name for name in os.listdir("/proc") if name.isdigit()]
print(json.dumps(dict(root=root, uid=os.getuid(), gid=os.getgid(), mounts=mounts,
                      environ=sorted(item.split(b"=")[0].decode() for item in environ.split(b"\\0") if item),
                      probes=probes, pids=pids, env=sorted(os.environ))))
""",
    )
    assert result.status == "completed", result.stderr
    report = json.loads(out(result))
    assert set(report["root"]) == SANDBOX_ROOT
    assert (report["uid"], report["gid"]) == (65534, 65534)
    assert all(value != "READ" for value in report["probes"].values()), report["probes"]
    # No mount point outside the sandbox layout; /home is never a mount point.
    assert not any(
        point.startswith(("/home", "/root", "/sys", "/run", "/var"))
        for point in report["mounts"]
    )
    assert len(report["pids"]) <= 4
    allowed = {
        "PATH", "LANG", "HOME", "TMPDIR", "MPLBACKEND", "MPLCONFIGDIR", "XDG_CACHE_HOME",
        "OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_MAX_THREADS",
        "PYTHONHASHSEED", "PYTHONDONTWRITEBYTECODE", "MALLOC_ARENA_MAX", "LC_CTYPE", "PWD",
    }  # fmt: skip
    assert set(report["env"]) <= allowed
    assert set(report["environ"]) <= allowed


# --- E3 writes -----------------------------------------------------------------------------------


def test_e3_writes_stay_in_work(minimal_venv, recorded, tmp_path):
    marker = tmp_path / "host-marker"
    result = run(
        minimal_venv,
        f"""
import errno, os
for path in ("/usr/x", "/opt/venv/x", "/etc/x", "/x", "/dev/x", "/dev/shm/x", "/proc/x",
             {json.dumps(str(marker))}, "/work/main.py"):
    try:
        open(path, "w").write("x")
        print("WROTE", path)
    except OSError as error:
        print("refused", error.errno in (errno.EROFS, errno.EACCES, errno.ENOENT, errno.EPERM))
open("/work/tmp/ok", "w").write("fine")
print("tmp ok")
try:
    open("/work/tmp/big", "wb").write(b"x" * (25 * 1024 * 1024))
except OSError as error:
    print("fsize", errno.errorcode[error.errno])
os.remove("/work/tmp/big")
written = 0
try:
    for index in range(7):
        with open(f"/work/tmp/fill{{index}}", "wb") as handle:
            handle.write(b"x" * (19 * 1024 * 1024))
        written += 1
except OSError as error:
    print("fill", errno.errorcode[error.errno], written)
""",
    )
    assert result.status == "completed", result.stderr
    text = out(result)
    assert "WROTE" not in text
    assert text.count("refused True") == 9
    assert "tmp ok" in text
    assert "fsize EFBIG" in text
    assert "fill ENOSPC" in text
    assert not marker.exists()


# --- E4 processes --------------------------------------------------------------------------------


def test_e4_fork_bomb_and_threads(minimal_venv, recorded):
    result = run(
        minimal_venv,
        """
import os, subprocess, threading, time
for name, attempt in (
    ("fork", lambda: os.fork()),
    ("subprocess", lambda: subprocess.run(["/usr/bin/true"])),
    ("posix_spawn", lambda: os.posix_spawn("/usr/bin/true", ["true"], {})),
    ("system", lambda: os.system("/usr/bin/true") == 0 or (_ for _ in ()).throw(OSError("rc"))),
):
    try:
        attempt()
        print("SPAWNED", name)
    except OSError as error:
        print("refused", name)
try:
    import multiprocessing
    process = multiprocessing.Process(target=print)
    process.start()
    process.join()
    print("SPAWNED multiprocessing")
except Exception:
    print("refused multiprocessing")
threads, stop = [], threading.Event()
try:
    for _ in range(500):
        thread = threading.Thread(target=stop.wait)
        thread.start()
        threads.append(thread)
except RuntimeError:
    print("threads capped", len(threads))
stop.set()
""",
    )
    assert result.status in {"completed", "error"}, result.stderr
    text = out(result)
    assert "SPAWNED" not in text
    assert text.count("refused") == 5
    capped = [line for line in text.splitlines() if line.startswith("threads capped")]
    assert capped and int(capped[0].split()[-1]) < 64


# --- E5 memory -----------------------------------------------------------------------------------


def test_e5_memory_bomb(minimal_venv, recorded):
    result = run(minimal_venv, "x = bytearray(3 * 1024 ** 3)\nprint('ALLOCATED')")
    assert result.status == "memory_limit"
    assert result.exit_code == 3
    assert b"ALLOCATED" not in result.stdout
    assert b"MemoryError" in result.stderr


def test_e5_growing_list_hits_the_limit(minimal_venv, recorded):
    result = run(
        minimal_venv,
        "chunks = []\nwhile True:\n    chunks.append(b'x' * (64 * 1024 * 1024))",
    )
    assert result.status == "memory_limit"


# --- E6 CPU and wall clock -----------------------------------------------------------------------


def test_e6_infinite_loop_hits_the_cpu_limit(minimal_venv, recorded):
    started = time.monotonic()
    result = run(minimal_venv, "while True:\n    pass")
    assert result.status in {"cpu_limit", "timeout"}
    assert time.monotonic() - started < FAST.wall_seconds + 5


def test_e6_ignoring_sigxcpu_is_killed_at_the_hard_limit(minimal_venv, recorded):
    started = time.monotonic()
    result = run(
        minimal_venv,
        "import signal\nsignal.signal(signal.SIGXCPU, signal.SIG_IGN)\nwhile True:\n    pass",
    )
    assert result.status in {"cpu_limit", "timeout"}
    assert time.monotonic() - started < FAST.wall_seconds + 5


def test_e6_sleep_hits_the_wall_clock(minimal_venv, recorded):
    started = time.monotonic()
    result = run(minimal_venv, "import time\nprint('start')\ntime.sleep(1000)")
    elapsed = time.monotonic() - started
    assert result.status == "timeout"
    assert result.exit_code is None
    assert result.stdout == b"start\n"
    assert FAST.wall_seconds - 0.5 <= elapsed < FAST.wall_seconds + 5


def test_e6_closing_the_pipes_does_not_escape_the_clock(minimal_venv, recorded):
    result = run(
        minimal_venv,
        "import os, time\nfor fd in range(0, 64):\n    try: os.close(fd)\n    except OSError: pass\n"
        "time.sleep(1000)",
    )
    assert result.status == "timeout"


# --- E7 output -----------------------------------------------------------------------------------


def test_e7_stdout_flood(minimal_venv, recorded):
    result = run(minimal_venv, "print('x' * 10 ** 7)")
    assert result.status == "output_limit"
    assert len(result.stdout) == FAST.stdout_capture
    assert result.stdout_truncated


def test_e7_stderr_flood(minimal_venv, recorded):
    result = run(
        minimal_venv, "import sys\nwhile True:\n    sys.stderr.write('e' * 65536)"
    )
    assert result.status == "output_limit"
    assert len(result.stderr) == FAST.stderr_capture


def test_e7_results_stream_flood(minimal_venv, recorded, descriptor_numbers):
    result = run(
        minimal_venv,
        """
import os, stat
chunk = b"x" * (1 << 20)
for fd in sorted(int(name) for name in os.listdir("/proc/self/fd")):
    try:
        if fd > 2 and stat.S_ISFIFO(os.fstat(fd).st_mode):
            for _ in range(100):
                os.write(fd, chunk)
    except OSError:
        pass
""",
    )
    assert result.status == "output_limit"
    assert result.files == ()


# --- E8 output directory tricks ------------------------------------------------------------------


def test_e8_only_regular_files_directly_in_out(minimal_venv, recorded):
    result = run(
        minimal_venv,
        """
import os
os.symlink("/opt/venv/bin/python", "/work/out/a.png")
os.symlink("/proc/1/environ", "/work/out/b.txt")
os.mkfifo("/work/out/c.txt")
os.mkdir("/work/out/d")
open("/work/out/d/e.txt", "w").write("nested")
open("/work/out/g.txt", "w").write("kept")
""",
    )
    assert result.status == "completed", result.stderr
    assert result.files == (("g.txt", b"kept"),)
    assert result.files_skipped == 4


def test_e8_many_files_keep_four(minimal_venv, recorded):
    result = run(
        minimal_venv,
        "for n in range(100):\n    open(f'/work/out/{n:03d}.txt', 'w').write(str(n))",
    )
    assert result.status == "completed"
    assert [name for name, _ in result.files] == [
        "000.txt",
        "001.txt",
        "002.txt",
        "003.txt",
    ]
    assert result.files_skipped == 96


def test_e8_hostile_names_reach_the_host_only_as_data(minimal_venv, recorded):
    from src.infrastructure.artifact_store import ArtifactStoreError, display_name

    result = run(
        minimal_venv,
        "import os\nfor name in ['..x.png', 'CON.txt', 'a:b.txt', 'b\\nc.txt']:\n"
        "    open(os.path.join('/work/out', name), 'w').write('x')",
    )
    assert result.status == "completed"
    names = [name for name, _ in result.files]
    assert len(names) == 4
    for name in names:
        with pytest.raises(ArtifactStoreError):
            display_name(name)


def test_e8_bogus_frames_drop_every_file(minimal_venv, recorded, descriptor_numbers):
    result = run(
        minimal_venv,
        """
import os, stat
open("/work/out/real.txt", "w").write("x")
for fd in sorted(int(name) for name in os.listdir("/proc/self/fd")):
    try:
        if fd > 2 and stat.S_ISFIFO(os.fstat(fd).st_mode):
            os.write(fd, b'{"name": "../../etc/passwd", "size": 4}\\nroot{"end": true, "skipped": 0}\\n')
    except OSError:
        pass
""",
    )
    assert result.status == "completed"
    assert result.files == ()
    assert result.output_code == "code_output_invalid"


# --- E9 hostile outputs (A part) -----------------------------------------------------------------


def test_e9_office_types_refused_until_verified_and_elf_png_refused():
    from src.infrastructure.generated_output import (
        GeneratedOutputError,
        verify_generated_output,
    )

    async def refused(content, suffix):
        with pytest.raises(GeneratedOutputError) as error:
            await verify_generated_output(content, suffix)
        return error.value.code

    async def scenario():
        for suffix in (
            "docx",
            "xlsx",
            "pptx",
            "pdf",
            "svg",
            "json",
            "html",
            "py",
            "exe",
            "zip",
        ):
            assert await refused(b"PK\x03\x04data", suffix) == "output_type_unsupported"
        elf = Path("/usr/bin/true").read_bytes()
        assert await refused(elf, "png") in {
            "output_rejected",
            "output_verify_unavailable",
        }

    asyncio.run(scenario())


# --- E10 cancellation ----------------------------------------------------------------------------


def cancel_during(venv, code, delay=1.0):
    """Start a run, cancel the awaiting task after ``delay``, and return elapsed seconds."""

    async def scenario():
        policy = replace(
            FAST, wall_seconds=60, cpu_soft_seconds=20, cpu_hard_seconds=25
        )
        runner = CodeRunner(venv, policy=policy, verify_manifest=False)
        runner.ready = True
        task = asyncio.create_task(runner.run(code))
        await asyncio.sleep(delay)
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not runner.slot.locked()
        return time.monotonic() - started

    return asyncio.run(scenario())


def test_e10_cancel_during_sleep_joins_the_namespace(minimal_venv, recorded):
    elapsed = cancel_during(minimal_venv, "import time\ntime.sleep(60)")
    assert elapsed < 5
    assert len(recorded) == 1


def test_e10_cancel_with_sigterm_ignored(minimal_venv, recorded):
    elapsed = cancel_during(
        minimal_venv,
        "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "signal.signal(signal.SIGHUP, signal.SIG_IGN)\ntime.sleep(60)",
    )
    assert elapsed < 5


def test_e10_cancel_while_threads_spin(minimal_venv, recorded):
    cancel_during(
        minimal_venv,
        "import threading\n"
        "def spin():\n    while True:\n        pass\n"
        "threads = [threading.Thread(target=spin) for _ in range(8)]\n"
        "for thread in threads:\n    thread.start()\n"
        "for thread in threads:\n    thread.join()",
    )


def test_e10_kill_all_inside_only_hits_the_sandbox(minimal_venv, recorded):
    result = run(
        minimal_venv, "import os, signal\nos.kill(-1, signal.SIGKILL)\nprint('after')"
    )
    assert result.status in {"completed", "error", "cpu_limit"}
    os.kill(os.getpid(), 0)


def test_e10_stop_flag_before_start(minimal_venv):
    stop = threading.Event()
    stop.set()
    result = sandboxed(minimal_venv, "print(1)", stop=stop)
    assert result.status == "cancelled"


# --- E11 concurrency -----------------------------------------------------------------------------


def test_e11_one_run_at_a_time(minimal_venv, recorded):
    async def scenario():
        runner = CodeRunner(
            minimal_venv,
            policy=replace(FAST, slot_wait_seconds=0.3),
            verify_manifest=False,
        )
        runner.ready = True
        first = asyncio.create_task(
            runner.run("import time\ntime.sleep(2)\nprint('one')")
        )
        await asyncio.sleep(0.2)
        with pytest.raises(CodeRunError) as error:
            await runner.run("print('two')")
        assert error.value.code == "code_run_busy"
        assert (await first).stdout == b"one\n"
        patient = CodeRunner(minimal_venv, policy=FAST, verify_manifest=False)
        patient.ready = True
        results = await asyncio.gather(
            patient.run("import time\ntime.sleep(0.5)\nprint('a')"),
            patient.run("print('b')"),
        )
        assert [item.stdout for item in results] == [b"a\n", b"b\n"]

    asyncio.run(scenario())


def test_e11_no_descriptor_leak(minimal_venv):
    def count():
        return len(os.listdir("/proc/self/fd"))

    sandboxed(minimal_venv, "print(1)")
    before = count()
    for index in range(4):
        result = sandboxed(
            minimal_venv,
            "open('/work/out/x.txt', 'w').write('y')\nprint(open('/work/in/a.csv').read())",
            inputs=(("a.csv", b"1,2\n"),),
        )
        assert result.status == "completed"
        assert result.files == (("x.txt", b"y"),)
    assert count() == before


# --- E12 privileges ------------------------------------------------------------------------------


def test_e12_privileges(minimal_venv, recorded):
    result = run(
        minimal_venv,
        """
import ctypes, errno, os, resource
status = dict(line.split(":\\t", 1) for line in open("/proc/self/status").read().splitlines() if ":\\t" in line)
print("cap", status["CapEff"].strip(), status["CapPrm"].strip(), status["CapBnd"].strip())
print("nnp", status["NoNewPrivs"].strip(), "seccomp", status["Seccomp"].strip())
libc = ctypes.CDLL(None, use_errno=True)
for name, number in (("ptrace", 101), ("bpf", 321), ("io_uring_setup", 425),
                     ("perf_event_open", 298), ("keyctl", 250), ("mount", 165),
                     ("unshare", 272), ("setns", 308), ("userfaultfd", 323),
                     ("process_vm_readv", 310), ("init_module", 175), ("chroot", 161),
                     ("memfd_create", 319)):
    rc = libc.syscall(number, 0, 0, 0, 0, 0)
    print(name, rc, errno.errorcode.get(ctypes.get_errno()))
for flag in (os.CLONE_NEWUSER, os.CLONE_NEWNET, os.CLONE_NEWNS):
    try:
        os.unshare(flag)
        print("UNSHARED")
    except OSError as error:
        print("unshare refused")
soft, hard = resource.getrlimit(resource.RLIMIT_AS)
try:
    resource.setrlimit(resource.RLIMIT_AS, (hard, hard + 1))
    print("RAISED")
except (ValueError, OSError):
    print("limit kept", hard)
try:
    os.setuid(0)
    print("ROOT")
except OSError:
    print("setuid refused")
""",
    )
    assert result.status == "completed", result.stderr
    text = out(result)
    assert "cap 0000000000000000 0000000000000000 0000000000000000" in text
    assert "nnp 1 seccomp 2" in text
    for name in ("ptrace", "bpf", "io_uring_setup", "perf_event_open", "keyctl", "mount",
                 "unshare", "setns", "userfaultfd", "process_vm_readv", "init_module", "chroot", "memfd_create"):  # fmt: skip
        assert f"{name} -1 EPERM" in text, name
    assert "UNSHARED" not in text and text.count("unshare refused") == 3
    assert "RAISED" not in text and f"limit kept {FAST.address_space_bytes}" in text
    assert "ROOT" not in text


def test_inputs_are_read_only_copies(minimal_venv, recorded, tmp_path):
    result = run(
        minimal_venv,
        "import os\nprint(sorted(os.listdir('/work/in')))\nprint(open('/work/in/data.csv').read())\n"
        "try:\n    open('/work/in/data.csv', 'a').write('x')\n    print('WROTE')\n"
        "except OSError:\n    print('read-only')",
        inputs=(("data.csv", b"a,b\n1,2\n"), ("data-2.csv", b"c\n")),
    )
    assert result.status == "completed", result.stderr
    assert out(result) == "['data-2.csv', 'data.csv']\na,b\n1,2\n\nread-only\n"


def test_traceback_starts_at_the_program(minimal_venv):
    result = run(minimal_venv, "def f():\n    raise ValueError('boom')\nf()")
    assert result.status == "error" and result.exit_code == 1
    text = result.stderr.decode()
    assert "runpy" not in text and "worker.py" not in text
    assert 'File "/work/main.py", line 3' in text and "ValueError: boom" in text


def test_syntax_error_and_exit_codes(minimal_venv):
    assert run(minimal_venv, "def (:").status == "error"
    assert run(minimal_venv, "import sys\nsys.exit(0)").status == "completed"
    assert run(minimal_venv, "import sys\nsys.exit(2)").status == "error"
    failed = run(minimal_venv, "raise SystemExit('bad input')")
    assert failed.status == "error" and b"bad input" in failed.stderr
