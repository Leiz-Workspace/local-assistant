"""Measurement lock and health probe for live benchmark runners (ADR-222 section 8.8).

Everything runs against temporary state and runtime directories and a loopback test server; no
test touches the real stacks, CORE or the app.
"""

import fcntl
import http.server
import json
import multiprocessing
import os
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from benchmarks import measurement_lock as ml
from scripts import aevra_stack


@pytest.fixture
def dirs(tmp_path):
    state = tmp_path / "state"
    for name in ml.STACK_DIRS.values():
        (state / name).mkdir(parents=True)
    runtime = tmp_path / "run"
    runtime.mkdir(mode=0o700)
    # An empty config dir, so no test ever reads the real stack.env.
    return dict(
        state=state, runtime=runtime, environ={"XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    )


def make(dirs, stack="core", **kwargs):
    values = dict(
        owner="bench-r2",
        purpose="ADR-222 §8 r2 đo file-code",
        expected_seconds=3600,
        state_root=dirs["state"],
        runtime_dir=str(dirs["runtime"]),
        environ=dirs["environ"],
    )
    values.update(kwargs)
    return ml.MeasurementLock(stack, **values)


def lock_path(dirs, stack="core"):
    return dirs["state"] / ml.STACK_DIRS[stack] / ml.LOCK_NAME


def dead_pid():
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def write_lock(path, **record):
    record.setdefault("pid_ns", ml.pid_namespace())
    path.write_text(json.dumps(record))
    path.chmod(0o600)


ROOT = Path(__file__).resolve().parents[2]
BWRAP_PID = ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-pid"]


def bwrap_pid_namespace_available():
    """Report whether bwrap can start a process in a new pid namespace on this host."""
    if shutil.which("bwrap") is None:
        return False
    try:
        result = subprocess.run(
            ["bwrap", *BWRAP_PID, "true"], capture_output=True, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


needs_bwrap = pytest.mark.skipif(
    not bwrap_pid_namespace_available(),
    reason="bwrap cannot create a pid namespace here",
)


def in_pid_namespace(tmp_path, script, *args, **kwargs):
    """Start ``python -c script`` in a new pid namespace with tmp_path writable."""
    return subprocess.Popen(
        [
            "bwrap",
            *BWRAP_PID,
            "--bind",
            str(tmp_path),
            str(tmp_path),
            "--chdir",
            str(ROOT),
            sys.executable,
            "-c",
            script,
            *args,
        ],
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        text=True,
        **kwargs,
    )


SANDBOXED_RUNNER = (
    "import json, sys\n"
    "from benchmarks import measurement_lock as ml\n"
    "lock = ml.MeasurementLock('core', owner='sandboxed', purpose='p', expected_seconds=600,"
    " state_root=sys.argv[1], runtime_dir=sys.argv[2], environ={})\n"
    "with lock:\n"
    "    print(json.dumps(dict(lock.record, held=lock.held())), flush=True)\n"
    "    sys.stdin.readline()\n"
)


def test_stack_dirs_match_the_guard():
    assert ml.STACK_DIRS == aevra_stack.STACKS
    assert ml.LOCK_NAME == aevra_stack.MEASUREMENT_LOCK
    assert ml.PID_MAX_LIMIT == aevra_stack.PID_MAX_LIMIT
    assert ml.PID_NS_PATTERN.pattern == aevra_stack.PID_NS_PATTERN.pattern
    assert ml.pid_namespace() == aevra_stack.pid_namespace()
    assert ml.PID_NS_PATTERN.fullmatch(ml.pid_namespace())


@needs_bwrap
def test_a_runner_in_another_pid_namespace_is_foreign_never_stale(dirs, tmp_path):
    """Review finding: a namespaced pid must not read as a dead host pid and let CORE stop."""
    runner = in_pid_namespace(
        tmp_path,
        SANDBOXED_RUNNER,
        str(dirs["state"]),
        str(dirs["runtime"]),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        record = json.loads(runner.stdout.readline())
        assert record["held"] is True
        assert record["pid_ns"] != ml.pid_namespace()
        assert ml.read_lock(lock_path(dirs))[0] == "foreign"
        assert aevra_stack.read_measurement_lock(lock_path(dirs))[0] == "foreign"
        with pytest.raises(ml.MeasurementLockRefused) as error:
            make(dirs).acquire()
        assert error.value.code == "measurement_lock_foreign"
        assert error.value.details["owner"] == "sandboxed"
        assert lock_path(dirs).exists()
    finally:
        runner.communicate("\n", timeout=30)
    assert runner.returncode == 0
    # The runner removed its own lock: the token matched inside its namespace.
    assert not lock_path(dirs).exists()


@needs_bwrap
def test_a_dead_runner_from_another_pid_namespace_still_blocks(dirs, tmp_path):
    script = (
        "import os, sys\n"
        "from benchmarks import measurement_lock as ml\n"
        "ml.MeasurementLock('core', owner='gone', purpose='p', expected_seconds=5,"
        " state_root=sys.argv[1], runtime_dir=sys.argv[2], environ={}).acquire()\n"
        "os._exit(9)\n"
    )
    runner = in_pid_namespace(
        tmp_path, script, str(dirs["state"]), str(dirs["runtime"])
    )
    assert runner.wait(30) == 9
    # Its pid cannot be checked from here, so it is never called stale or removed.
    assert ml.read_lock(lock_path(dirs))[0] == "foreign"
    with pytest.raises(ml.MeasurementLockRefused) as error:
        make(dirs).acquire()
    assert error.value.code == "measurement_lock_foreign"
    assert lock_path(dirs).exists()


@needs_bwrap
def test_a_reader_in_another_pid_namespace_sees_a_host_lock_as_foreign(dirs, tmp_path):
    script = (
        "import sys\n"
        "from benchmarks import measurement_lock as ml\n"
        "from scripts import aevra_stack\n"
        "print(ml.read_lock(sys.argv[1])[0], aevra_stack.read_measurement_lock(sys.argv[1])[0])\n"
    )
    with make(dirs):
        reader = in_pid_namespace(
            tmp_path, script, str(lock_path(dirs)), stdout=subprocess.PIPE
        )
        output, _ = reader.communicate(timeout=30)
    assert reader.returncode == 0
    assert output.split() == ["foreign", "foreign"]


def test_a_lock_naming_another_pid_namespace_is_foreign(dirs):
    write_lock(lock_path(dirs), owner="elsewhere", pid=dead_pid(), pid_ns="pid:[1]")
    assert ml.read_lock(lock_path(dirs))[0] == "foreign"
    with pytest.raises(ml.MeasurementLockRefused) as error:
        make(dirs).acquire()
    assert error.value.code == "measurement_lock_foreign"
    assert error.value.details["owner"] == "elsewhere"


def test_an_unknown_own_namespace_makes_every_lock_foreign(dirs, monkeypatch):
    write_lock(lock_path(dirs), pid=dead_pid())
    assert ml.read_lock(lock_path(dirs))[0] == "stale"
    monkeypatch.setattr(ml, "pid_namespace", lambda: None)
    assert ml.read_lock(lock_path(dirs))[0] == "foreign"


def test_a_runner_whose_namespace_is_unknown_refuses_to_take_the_lock(
    dirs, monkeypatch
):
    monkeypatch.setattr(ml, "pid_namespace", lambda: None)
    with pytest.raises(ml.MeasurementLockRefused) as error:
        make(dirs).acquire()
    assert error.value.code == "pid_namespace_unknown"
    assert not lock_path(dirs).exists()


@pytest.mark.parametrize("module", [ml, aevra_stack])
def test_pid_namespace_is_unknown_when_proc_is_not_our_own(module, monkeypatch):
    real = os.readlink

    def foreign_proc(path, *args, **kwargs):
        if str(path) == "/proc/self":
            return "1" if os.getpid() != 1 else "2"
        return real(path, *args, **kwargs)

    monkeypatch.setattr(module.os, "readlink", foreign_proc)
    assert module.pid_namespace() is None


@pytest.mark.parametrize("module", [ml, aevra_stack])
@pytest.mark.parametrize("pid", [0, -1, 2**22 + 1, 2**31, 2**63, 10**30, "1", True])
def test_pid_alive_rejects_pids_out_of_range_without_raising(module, pid):
    assert module.pid_alive(pid) is False


def test_acquire_writes_the_record_and_release_removes_it(dirs):
    lock = make(dirs, clock=lambda: 1_800_000_000)
    with lock as held:
        path = lock_path(dirs)
        record = json.loads(path.read_text())
        assert record["owner"] == "bench-r2"
        assert record["purpose"] == "ADR-222 §8 r2 đo file-code"
        assert record["pid"] == os.getpid()
        assert record["pid_start"] == ml.proc_start_ticks(os.getpid())
        assert record["pid_ns"] == ml.pid_namespace()
        assert record["started_at"] == "2027-01-15T08:00:00+00:00"
        assert record["expected_end"] == "2027-01-15T09:00:00+00:00"
        assert oct(path.stat().st_mode & 0o777) == "0o600"
        assert held.held()
        assert ml.read_lock(path)[0] == "live"
    assert not path.exists()
    assert not lock.held()


def test_release_on_exception_and_lock_can_be_taken_again(dirs):
    with pytest.raises(RuntimeError):
        with make(dirs):
            raise RuntimeError("case failed")
    assert not lock_path(dirs).exists()
    with make(dirs):
        assert lock_path(dirs).exists()


def test_a_live_lock_refuses_a_second_runner_with_holder_details(dirs):
    with make(dirs, owner="session-a"):
        with pytest.raises(ml.MeasurementLockRefused) as error:
            make(dirs, owner="session-b").acquire()
    assert error.value.code == "measurement_lock_held"
    assert error.value.details["owner"] == "session-a"
    assert error.value.details["pid"] == os.getpid()
    assert error.value.details["stack"] == "aevra-core-stack"
    assert "until=" in str(error.value)


def test_locks_are_per_stack(dirs):
    with make(dirs, stack="core"), make(dirs, stack="unrestricted"):
        assert lock_path(dirs, "core").exists()
        assert lock_path(dirs, "unrestricted").exists()


def test_a_stale_lock_is_removed_and_replaced(dirs, caplog):
    write_lock(lock_path(dirs), owner="gone", pid=dead_pid(), expected_end="x")
    assert ml.read_lock(lock_path(dirs))[0] == "stale"
    with make(dirs):
        assert json.loads(lock_path(dirs).read_text())["pid"] == os.getpid()
    assert "measurement_lock_stale_removed" in caplog.text


def test_a_reused_pid_with_another_start_time_is_stale(dirs):
    start = ml.proc_start_ticks(os.getpid())
    write_lock(lock_path(dirs), pid=os.getpid(), pid_start=start + 1)
    assert ml.read_lock(lock_path(dirs))[0] == "stale"
    write_lock(lock_path(dirs), pid=os.getpid(), pid_start=start)
    assert ml.read_lock(lock_path(dirs))[0] == "live"


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{",
        b"[]",
        b'{"pid": "1"}',
        b'{"pid": 1, "pid": 2}',
        b'{"pid": 1}' + b" " * ml.MAX_LOCK_BYTES,
        # A pid but no namespace label: nobody can tell where that pid lives.
        b'{"pid": 1}',
        b'{"pid": 1, "pid_ns": null}',
        b'{"pid": 1, "pid_ns": 4026531836}',
        b'{"pid": 1, "pid_ns": "net:[4026531840]"}',
        b'{"pid": 1, "pid_ns": "pid:[]"}',
        # Pids no kernel hands out; os.kill would raise OverflowError on the larger ones.
        *(
            json.dumps({"pid": pid, "pid_ns": "pid:[4026531836]"}).encode()
            for pid in (0, -1, 2**22 + 1, 2**31, 2**63, 10**30)
        ),
        b'{"pid": true, "pid_ns": "pid:[4026531836]"}',
    ],
)
def test_an_invalid_lock_refuses_and_is_kept(dirs, content):
    path = lock_path(dirs)
    path.write_bytes(content)
    with pytest.raises(ml.MeasurementLockRefused) as error:
        make(dirs).acquire()
    assert error.value.code == "measurement_lock_invalid"
    assert path.read_bytes() == content


def test_a_symlinked_lock_is_invalid(dirs, tmp_path):
    target = tmp_path / "elsewhere.json"
    write_lock(target, pid=os.getpid())
    lock_path(dirs).symlink_to(target)
    assert ml.read_lock(lock_path(dirs)) == ("invalid", None)
    with pytest.raises(ml.MeasurementLockRefused) as error:
        make(dirs).acquire()
    assert error.value.code == "measurement_lock_invalid"


def test_a_busy_stack_flock_refuses_without_creating_the_lock(dirs):
    descriptor = os.open(
        dirs["runtime"] / ml.STACK_FLOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600
    )
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ml.MeasurementLockRefused) as error:
            make(dirs).acquire()
        assert error.value.code == "stack_operation_in_progress"
        assert not lock_path(dirs).exists()
    finally:
        os.close(descriptor)


@pytest.mark.parametrize(
    "kwargs, code",
    [
        (dict(owner=""), "owner_invalid"),
        (dict(owner="a b"), "owner_invalid"),
        (dict(owner="x" * 65), "owner_invalid"),
        (dict(purpose=""), "purpose_invalid"),
        (dict(purpose="a\nb"), "purpose_invalid"),
        (dict(purpose="p" * 161), "purpose_invalid"),
        (dict(expected_seconds=0), "expected_seconds_invalid"),
        (dict(expected_seconds=-1), "expected_seconds_invalid"),
        (dict(expected_seconds=True), "expected_seconds_invalid"),
        (
            dict(expected_seconds=ml.MAX_EXPECTED_SECONDS + 1),
            "expected_seconds_invalid",
        ),
        (dict(state_root=None), "state_root_unknown"),
        (dict(state_root="relative"), "state_root_unknown"),
    ],
)
def test_invalid_arguments_refuse(dirs, kwargs, code):
    with pytest.raises(ml.MeasurementLockRefused) as error:
        make(dirs, **kwargs)
    assert error.value.code == code


def test_boundary_arguments_are_accepted(dirs):
    make(
        dirs,
        owner="x" * 64,
        purpose="p" * 160,
        expected_seconds=ml.MAX_EXPECTED_SECONDS,
    )


def test_unknown_stack_and_missing_runtime_or_state_refuse(dirs, tmp_path):
    with pytest.raises(ml.MeasurementLockRefused) as error:
        make(dirs, stack="other")
    assert error.value.code == "stack_unknown"
    with pytest.raises(ml.MeasurementLockRefused) as error:
        make(dirs, runtime_dir="").acquire()
    assert error.value.code == "runtime_dir_missing"
    with pytest.raises(ml.MeasurementLockRefused) as error:
        make(dirs, state_root=tmp_path / "nowhere").acquire()
    assert error.value.code == "stack_state_missing"


def test_state_root_comes_from_stack_env(tmp_path, dirs):
    env_file = tmp_path / "stack.env"
    env_file.write_text(f"AEVRA_ROOT=/x\nAEVRA_STATE_DIR={dirs['state']}\n")
    environ = {
        "AEVRA_STACK_ENV": str(env_file),
        "XDG_RUNTIME_DIR": str(dirs["runtime"]),
    }
    lock = ml.MeasurementLock(
        "core", owner="o", purpose="p", expected_seconds=1, environ=environ
    )
    assert lock.path == lock_path(dirs)
    config = tmp_path / "cfg" / "aevra/stacks"
    config.mkdir(parents=True)
    (config / "stack.env").write_text(f"AEVRA_STATE_DIR={dirs['state']}\n")
    assert (
        ml.read_state_root({"XDG_CONFIG_HOME": str(tmp_path / "cfg")}) == dirs["state"]
    )
    (config / "stack.env").write_text("AEVRA_STATE_DIR=relative\n")
    assert ml.read_state_root({"XDG_CONFIG_HOME": str(tmp_path / "cfg")}) is None
    assert ml.read_state_root({"AEVRA_STACK_ENV": str(tmp_path / "missing")}) is None


def test_release_leaves_a_lock_that_is_no_longer_ours(dirs, caplog):
    lock = make(dirs)
    lock.acquire()
    path = lock_path(dirs)
    path.unlink()
    write_lock(path, owner="other", pid=os.getpid(), token="other")
    assert not lock.held()
    assert lock.release() is False
    assert path.exists()
    assert "measurement_lock_lost" in caplog.text


def test_acquire_twice_on_one_object_refuses(dirs):
    lock = make(dirs)
    with lock:
        with pytest.raises(ml.MeasurementLockRefused) as error:
            lock.acquire()
        assert error.value.code == "already_held"


def test_create_exclusive_never_replaces(dirs):
    path = lock_path(dirs)
    assert ml.create_exclusive(path, b"first")
    assert not ml.create_exclusive(path, b"second")
    assert path.read_bytes() == b"first"


def race_create(path, barrier, results, index):
    barrier.wait()
    results[index] = 1 if ml.create_exclusive(Path(path), str(index).encode()) else 0


def test_concurrent_o_excl_creates_have_exactly_one_winner(dirs):
    context = multiprocessing.get_context("fork")
    count = 8
    barrier = context.Barrier(count)
    results = context.Array("i", [-1] * count)
    path = lock_path(dirs)
    processes = [
        context.Process(target=race_create, args=(str(path), barrier, results, index))
        for index in range(count)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(30)
        assert process.exitcode == 0
    assert sorted(results) == [0] * (count - 1) + [1]
    winner = list(results).index(1)
    assert path.read_bytes() == str(winner).encode()


def race_acquire(state, runtime, barrier, results, index, hold):
    barrier.wait()
    lock = ml.MeasurementLock(
        "core",
        owner=f"runner-{index}",
        purpose="race",
        expected_seconds=60,
        state_root=Path(state),
        runtime_dir=runtime,
        environ={},
    )
    try:
        lock.acquire()
    except ml.MeasurementLockRefused as error:
        results[index] = 2 if error.code == "measurement_lock_held" else 3
        return
    results[index] = 1
    hold.wait(30)
    lock.release()


def test_concurrent_acquires_let_exactly_one_runner_hold_the_lock(dirs):
    context = multiprocessing.get_context("fork")
    count = 6
    barrier = context.Barrier(count)
    hold = context.Event()
    results = context.Array("i", [0] * count)
    processes = [
        context.Process(
            target=race_acquire,
            args=(
                str(dirs["state"]),
                str(dirs["runtime"]),
                barrier,
                results,
                index,
                hold,
            ),
        )
        for index in range(count)
    ]
    for process in processes:
        process.start()
    try:
        # Every loser is refused (held, or the flock while the winner creates); one winner holds.
        for _ in range(600):
            if all(results):
                break
            threading.Event().wait(0.05)
        assert list(results).count(1) == 1
        assert all(value in (1, 2, 3) for value in results)
        winner = list(results).index(1)
        assert json.loads(lock_path(dirs).read_text())["owner"] == f"runner-{winner}"
    finally:
        hold.set()
        for process in processes:
            process.join(30)
    assert not lock_path(dirs).exists()


def test_a_killed_runner_leaves_a_stale_lock_the_next_runner_replaces(dirs):
    script = (
        "import os, sys\n"
        "from benchmarks import measurement_lock as ml\n"
        "lock = ml.MeasurementLock('core', owner='crash', purpose='p', expected_seconds=5,"
        f" state_root={str(dirs['state'])!r}, runtime_dir={str(dirs['runtime'])!r}, environ={{}})\n"
        "lock.acquire()\n"
        "os._exit(9)\n"
    )
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root)},
    )
    assert result.returncode == 9
    assert ml.read_lock(lock_path(dirs))[0] == "stale"
    with make(dirs):
        assert json.loads(lock_path(dirs).read_text())["owner"] == "bench-r2"


class Handler(http.server.BaseHTTPRequestHandler):
    codes = {"/health": 200, "/loading": 503}

    def do_GET(self):
        code = self.codes.get(self.path, 404)
        body = b'{"status":"ok"}'
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def test_probe_core_reports_ok_for_200(server):
    sample = ml.probe_core(server + "/health", clock=lambda: 0)
    assert sample.ok and sample.status == 200 and sample.reason == "ok"
    assert sample.target == "core"
    assert sample.checked_at == "1970-01-01T00:00:00+00:00"
    record = sample.as_record()
    assert set(record) == {
        "target",
        "ok",
        "status",
        "reason",
        "latency_ms",
        "checked_at",
    }
    assert json.dumps(record)


def test_probe_reports_http_errors_as_not_ok(server):
    assert ml.probe_core(server + "/loading").reason == "http_503"
    sample = ml.probe_app(server + "/missing")
    assert (sample.ok, sample.status, sample.reason, sample.target) == (
        False,
        404,
        "http_404",
        "app",
    )


def test_probe_reports_a_closed_port_without_raising():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    sample = ml.probe_core(f"http://127.0.0.1:{port}/health", timeout=1)
    assert (sample.ok, sample.status, sample.reason) == (
        False,
        None,
        "connection_refused",
    )


def test_probe_reports_a_timeout():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    try:
        port = listener.getsockname()[1]
        sample = ml.probe_core(f"http://127.0.0.1:{port}/health", timeout=0.2)
        assert (sample.ok, sample.reason) == (False, "timeout")
    finally:
        listener.close()


@pytest.mark.parametrize(
    "url",
    ["http://10.0.0.1:8080/health", "https://127.0.0.1/health", "ftp://localhost/x"],
)
def test_probe_refuses_non_loopback_urls(url):
    with pytest.raises(ValueError):
        ml.probe_health(url, target="core")


def test_default_probe_urls_are_the_loopback_core_and_app():
    assert ml.CORE_HEALTH_URL == "http://127.0.0.1:8080/health"
    assert ml.APP_HEALTH_URL == "http://127.0.0.1:7090/healthz"
