"""llama-pause and llama-resume of the aevra-stack guard (ADR-228, INFRA-3) with a fake host.

No test stops a container, reads NVML or touches the real runtime directory: the fake host models
llama, the app unit and a foreign GPU tenant, and every record lives under pytest's tmp_path.
"""

import ast
import fcntl
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from benchmarks import gpu_measurement_lock, measurement_lock
from scripts import aevra_stack as guard
from scripts.aevra_stack import Container
from src.application.services import gpu_admission
from src.infrastructure import gpu_pause_state
from test_aevra_stack_guard import (  # noqa: F401 (layout is a fixture)
    ACTIVE,
    FakeHost,
    layout,
    measurement_lock as write_measurement_lock,
    run,
    state_dir,
)

LLAMA_ID = "a" * 64
TOTAL_MIB = 16376
JOB = "job-0001"
CORE = guard.STACKS["core"]
VIDEO, MUSIC = guard.EXCLUSIVE_KEYS


class PauseHost(FakeHost):
    """A host with llama, the app unit and a foreign tenant on one GPU.

    ``free`` is derived from what the processes hold, so stopping llama frees its memory unless
    ``release_stuck`` keeps it (a driver that did not let go). ``app_flag`` is the running app's
    video switch (None: its environment is unreadable); its music switch is ``app_music``.
    """

    def __init__(self, stack="core"):
        super().__init__()
        self.stack = stack
        self.rows = [Container(guard.LLAMA, guard.STACKS[stack], "running", "healthy")]
        self.units = {guard.unit_name(stack): ACTIVE}
        self.llama_mib = 9000
        self.app_mib = 0
        self.foreign_mib = 200
        self.reserve_mib = 500
        self.release_stuck = False
        self.app_flag = "1"
        self.app_music = ""
        self.processes_error = False
        self.on_sleep = None

    def llama_up(self):
        return any(
            row.name == guard.LLAMA and row.state == "running" for row in self.rows
        )

    def gpu_processes(self):
        self.calls.append(("gpu_processes",))
        if self.processes_error:
            raise ValueError("gpu_probe_failed")
        rows = []
        if self.llama_up() or self.release_stuck:
            rows.append(
                (101, self.llama_mib, f"0::/user.slice/docker-{LLAMA_ID}.scope\n")
            )
        if self.app_mib:
            unit = guard.unit_name(self.stack)
            rows.append((202, self.app_mib, f"0::/user.slice/app.slice/{unit}\n"))
        if self.foreign_mib:
            rows.append((303, self.foreign_mib, "0::/user.slice/lustra.scope\n"))
        return rows

    def running_container_ids(self):
        return [(LLAMA_ID, guard.STACKS[self.stack])] if self.llama_up() else []

    def gpu_apps(self):
        if self.processes_error:
            raise ValueError("gpu_probe_failed")
        return sum(used for _, used, _ in self.gpu_processes())

    def gpu(self):
        if self.gpu_error:
            raise ValueError("gpu_probe_failed")
        self.calls.append(("gpu",))
        return TOTAL_MIB, TOTAL_MIB - self.gpu_apps() - self.reserve_mib

    def compose(self, argv, env):
        args = argv[argv.index("--env-file") + 2 :]
        project = argv[argv.index("--project-name") + 1]
        if args[0] == "stop" and self.compose_rc.get(("stop", args[-1]), 0) == 0:
            if self.interrupt_on == ("stop", args[-1]):
                self.calls.append(("compose", project, args, env))
                raise KeyboardInterrupt
            self.rows = [
                Container(r.name, r.project, "exited", "")
                if r.name == args[-1] and r.project == project
                else r
                for r in self.rows
            ]
        if args[0] == "up" and self.compose_rc.get(("up", args[-1]), 0) == 0:
            self.rows = [r for r in self.rows if r.name != args[-1]]
        return super().compose(argv, env)

    def unit_env_value(self, name, key, env):
        self.calls.append(("unit_env", name, key))
        return {VIDEO: self.app_flag, MUSIC: self.app_music}[key]

    def sleep(self, seconds):
        super().sleep(seconds)
        if self.on_sleep is not None:
            self.on_sleep()


@pytest.fixture
def exclusive(layout):  # noqa: F811
    """The layout with video switched on in common.env."""
    common = layout["common"]
    common.write_text(common.read_text() + f"{VIDEO}=1\n")
    return layout


def record_path(layout):  # noqa: F811
    return layout["runtime"] / guard.GPU_STATE_NAME


def read_record(layout):  # noqa: F811
    return json.loads(record_path(layout).read_text())


def write_record(layout, **values):  # noqa: F811
    record = dict(
        version=1,
        stack="core",
        state="paused",
        job=JOB,
        code=None,
        started_at="2026-12-18T01:00:00+00:00",
        expected_end="2999-01-01T00:00:00+00:00",
        paused_at="2026-12-18T01:00:40+00:00",
    )
    record.update(values)
    path = record_path(layout)
    path.write_text(json.dumps(record))
    path.chmod(0o600)
    return path


def compose_steps(host):
    """Every compose subcommand with its service, in order."""
    return [(c[2][0], c[2][-1]) for c in host.calls if c[0] == "compose"]


def compose_args(host, command):
    return next(c[2] for c in host.calls if c[0] == "compose" and c[2][0] == command)


def paused_host(layout):  # noqa: F811
    """A host whose llama the guard has just paused (record written, container exited)."""
    host = PauseHost()
    code, host = run(layout, "llama-pause", "core", "--job", JOB, host=host)
    assert code == guard.EXIT_OK
    host.calls.clear()
    return host


# -- llama-pause --------------------------------------------------------------------------------


def test_pause_stops_only_llama_and_records_core_paused(exclusive, caplog):
    caplog.set_level(logging.INFO)
    before = time.time()
    code, host = run(
        exclusive,
        "llama-pause",
        "core",
        "--job",
        JOB,
        "--seconds",
        "1200",
        host=PauseHost(),
    )
    assert code == guard.EXIT_OK
    assert compose_steps(host) == [("stop", guard.LLAMA)]
    stop = compose_args(host, "stop")
    assert stop == ["stop", "--timeout", str(guard.LLAMA_STOP_SECONDS), guard.LLAMA]
    # The app unit keeps running: nothing stops, starts or restarts it.
    assert not any(c[0] in {"stop_unit", "systemd_run"} for c in host.calls)
    assert host.units[guard.unit_name("core")] == ACTIVE
    record = read_record(exclusive)
    assert record["state"] == "paused" and record["stack"] == "core"
    assert record["job"] == JOB and record["code"] is None
    end = guard.datetime.fromisoformat(record["expected_end"]).timestamp()
    assert before + 1200 - 2 <= end <= time.time() + 1200 + 2
    assert record_path(exclusive).stat().st_mode & 0o777 == 0o600
    assert f"aevra_stack_llama_paused stack={CORE} job={JOB}" in caplog.text
    # The running app was asked for both switches, by key only.
    assert [c for c in host.calls if c[0] == "unit_env"] == [
        ("unit_env", "aevra-app-core.service", key) for key in guard.EXCLUSIVE_KEYS
    ]


def test_the_app_reads_the_guard_record_as_core_paused(exclusive):
    """Writer and reader agree: after llama-pause the app's probe fails chat fast."""
    run(
        exclusive,
        "llama-pause",
        "core",
        "--job",
        JOB,
        "--seconds",
        "600",
        host=PauseHost(),
    )
    probe = gpu_pause_state.HostPauseState.from_environ(
        "core", {"XDG_RUNTIME_DIR": str(exclusive["runtime"])}
    )
    paused = probe()
    assert paused.state == "paused" and paused.job == JOB
    assert 590 <= paused.retry_after <= 600
    other = gpu_pause_state.HostPauseState.from_environ(
        "unrestricted", {"XDG_RUNTIME_DIR": str(exclusive["runtime"])}
    )
    assert other() is None


def configure(host, layout, case):  # noqa: F811
    """Put the host or the layout into one refusal case."""
    if case == "flag_off":
        text = layout["common"].read_text()
        layout["common"].write_text(text.replace(f"{VIDEO}=1", f"{VIDEO}=0"))
    elif case == "flag_missing":
        text = layout["common"].read_text()
        layout["common"].write_text(text.replace(f"{VIDEO}=1\n", ""))
    elif case == "only_the_old_switch":
        text = layout["common"].read_text()
        layout["common"].write_text(
            text.replace(f"{VIDEO}=1", "ASSISTANT_GPU_EXCLUSIVE_JOBS=1")
        )
    elif case == "flag_not_exactly_1":
        text = layout["common"].read_text()
        layout["common"].write_text(text.replace(f"{VIDEO}=1", f"{VIDEO}=true"))
    elif case == "app_flag_off":
        host.app_flag = "0"
    elif case == "app_env_unreadable":
        host.app_flag = None
    elif case == "app_music_unreadable":
        host.app_music = None
    elif case == "voice_resident":
        host.app_mib = 3200
    elif case == "switch_processing":
        directory = layout["runtime"] / guard.SWITCH_DIRECTORY
        directory.mkdir(mode=0o700)
        (directory / "processing.json").write_text("{}")
    elif case == "switch_request":
        directory = layout["runtime"] / guard.SWITCH_DIRECTORY
        directory.mkdir(mode=0o700)
        (directory / "request.json").write_text("{}")
    elif case == "core_stopped":
        host.rows = []
    elif case == "core_unhealthy":
        host.rows = [Container(guard.LLAMA, CORE, "running", "starting")]
    elif case == "other_stack":
        host.rows.append(
            Container("aevra-app", guard.STACKS["unrestricted"], "running", "healthy")
        )
    elif case == "app_inactive":
        host.units = {}
    elif case == "systemd_unknown":
        host.unit_error = True
    elif case == "already_paused":
        write_record(layout)
    elif case == "invalid_record":
        record_path(layout).write_text("{not json")
        record_path(layout).chmod(0o600)
    elif case == "foreign_over_budget":
        host.foreign_mib = 1500
    elif case == "gpu_probe_failed":
        host.processes_error = True
    elif case == "measurement_lock":
        write_measurement_lock(layout)
    else:
        raise AssertionError(case)


@pytest.mark.parametrize(
    "case, code",
    [
        ("flag_off", "exclusive_jobs_disabled"),
        ("flag_missing", "exclusive_jobs_disabled"),
        ("only_the_old_switch", "exclusive_jobs_disabled"),
        ("flag_not_exactly_1", "exclusive_jobs_disabled"),
        ("app_flag_off", "app_flag_not_loaded"),
        ("app_env_unreadable", "app_environment_unreadable"),
        ("app_music_unreadable", "app_environment_unreadable"),
        ("voice_resident", "app_gpu_resident"),
        ("switch_processing", "switch_in_progress"),
        ("switch_request", "switch_in_progress"),
        ("core_stopped", "core_not_running"),
        ("core_unhealthy", "core_not_running"),
        ("other_stack", "other_stack_present"),
        ("app_inactive", "app_unit_not_active"),
        ("systemd_unknown", "systemd_user_unavailable"),
        ("already_paused", "core_already_paused"),
        ("invalid_record", "gpu_state_invalid"),
        ("foreign_over_budget", "foreign_gpu_over_budget"),
        ("gpu_probe_failed", "gpu_probe_failed"),
        ("measurement_lock", "measurement_lock_held"),
    ],
)
def test_pause_refusal_matrix_changes_nothing(exclusive, caplog, case, code):
    host = PauseHost()
    configure(host, exclusive, case)
    before = (
        record_path(exclusive).read_bytes() if record_path(exclusive).exists() else None
    )
    result, host = run(exclusive, "llama-pause", "core", "--job", JOB, host=host)
    assert result == guard.EXIT_REFUSED
    assert compose_steps(host) == []
    assert f"command=llama-pause code={code}" in caplog.text
    after = (
        record_path(exclusive).read_bytes() if record_path(exclusive).exists() else None
    )
    assert after == before


def test_music_alone_allows_a_pause(exclusive, caplog):
    """Either feature may ask for the whole card, here and in the running app."""
    common = exclusive["common"]
    common.write_text(common.read_text().replace(f"{VIDEO}=1", f"{MUSIC}=1"))
    host = PauseHost()
    host.app_flag, host.app_music = "0", "1"
    code, _ = run(exclusive, "llama-pause", "core", "--job", JOB, host=host)
    assert code == guard.EXIT_OK


def test_an_old_switch_request_does_not_block_a_pause(exclusive):
    directory = exclusive["runtime"] / guard.SWITCH_DIRECTORY
    directory.mkdir(mode=0o700)
    request = directory / "request.json"
    request.write_text("{}")
    old = time.time() - guard.SWITCH_REQUEST_SECONDS - 60
    os.utime(request, (old, old))
    code, _ = run(exclusive, "llama-pause", "core", "--job", JOB, host=PauseHost())
    assert code == guard.EXIT_OK


def test_every_pause_refusal_is_reported_at_once(exclusive, caplog):
    host = PauseHost()
    host.app_mib = 3200
    host.app_flag = "0"
    write_record(exclusive)
    code, host = run(exclusive, "llama-pause", "core", "--job", JOB, host=host)
    assert code == guard.EXIT_REFUSED
    for name in ("app_gpu_resident", "app_flag_not_loaded", "core_already_paused"):
        assert f"code={name}" in caplog.text


@pytest.mark.parametrize(
    "argv, code",
    [
        (["--job", "bad job"], "pause_job_invalid"),
        (["--job=-dash"], "pause_job_invalid"),
        (["--job", "x" * 65], "pause_job_invalid"),
        (["--job", JOB, "--seconds", "0"], "pause_seconds_invalid"),
        (
            ["--job", JOB, "--seconds", str(guard.PAUSE_MAX_SECONDS + 1)],
            "pause_seconds_invalid",
        ),
    ],
)
def test_pause_arguments_are_bounded(exclusive, caplog, argv, code):
    result, host = run(exclusive, "llama-pause", "core", *argv, host=PauseHost())
    assert result == guard.EXIT_REFUSED and compose_steps(host) == []
    assert f"code={code}" in caplog.text
    assert not record_path(exclusive).exists()


def test_pause_boundaries_are_accepted(exclusive):
    code, _ = run(
        exclusive,
        "llama-pause",
        "core",
        "--job",
        "x" * 64,
        "--seconds",
        str(guard.PAUSE_MAX_SECONDS),
        host=PauseHost(),
    )
    assert code == guard.EXIT_OK
    assert read_record(exclusive)["job"] == "x" * 64


def test_pause_requires_the_job_argument(exclusive):
    code, host = run(exclusive, "llama-pause", "core", host=PauseHost())
    assert code == guard.EXIT_USAGE and host.calls == []


def test_unreleased_vram_fails_closed_and_llama_stays_down(exclusive, caplog):
    host = PauseHost()
    host.release_stuck = True
    code, host = run(exclusive, "llama-pause", "core", "--job", JOB, host=host)
    assert code == guard.EXIT_FAILED
    assert "command=llama-pause code=gpu_release_unverified" in caplog.text
    record = read_record(exclusive)
    assert record["state"] == "failed" and record["code"] == "gpu_release_unverified"
    # Bounded wait, never a start: two models must not share the card.
    assert compose_steps(host) == [("stop", guard.LLAMA)]
    sleeps = [c[1] for c in host.calls if c[0] == "sleep"]
    assert sum(sleeps) >= guard.PAUSE_RELEASE_SECONDS
    assert len(sleeps) <= guard.PAUSE_RELEASE_SECONDS // guard.GATE_POLL_SECONDS + 1


def test_a_failed_stop_records_failed(exclusive, caplog):
    host = PauseHost()
    host.compose_rc[("stop", guard.LLAMA)] = 1
    code, _ = run(exclusive, "llama-pause", "core", "--job", JOB, host=host)
    assert code == guard.EXIT_FAILED
    assert read_record(exclusive)["code"] == "llama_stop_failed"


def test_an_interrupted_pause_records_failed(exclusive, caplog):
    host = PauseHost()
    host.interrupt_on = ("stop", guard.LLAMA)
    code, _ = run(exclusive, "llama-pause", "core", "--job", JOB, host=host)
    assert code == guard.EXIT_INTERRUPTED
    record = read_record(exclusive)
    assert record["state"] == "failed" and record["code"] == "interrupted"


def test_pause_refuses_while_another_guard_command_holds_the_flock(exclusive, caplog):
    path = exclusive["runtime"] / "aevra-stack.lock"
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, host = run(
            exclusive, "llama-pause", "core", "--job", JOB, host=PauseHost()
        )
    finally:
        os.close(descriptor)
    assert code == guard.EXIT_REFUSED and host.calls == []
    assert "code=stack_lock_busy" in caplog.text


# -- llama-resume -------------------------------------------------------------------------------


def test_resume_starts_the_existing_llama_and_clears_the_record(exclusive, caplog):
    caplog.set_level(logging.INFO)
    host = paused_host(exclusive)
    code, host = run(exclusive, "llama-resume", "core", "--job", JOB, host=host)
    assert code == guard.EXIT_OK
    assert compose_steps(host) == [("up", guard.LLAMA)]
    up = compose_args(host, "up")
    # --no-recreate keeps the container llama-pause stopped, so its B4 command is unchanged.
    for item in ("--no-recreate", "--no-deps", "--no-build", "--wait", "--detach"):
        assert item in up
    assert up[up.index("--pull") + 1] == "never"
    assert "--remove-orphans" not in up and "--force-recreate" not in up
    assert not record_path(exclusive).exists()
    assert f"aevra_stack_llama_resumed stack={CORE} job={JOB}" in caplog.text
    assert "voice_headroom=ok" in caplog.text
    assert not any(c[0] in {"stop_unit", "systemd_run"} for c in host.calls)


def test_resume_waits_for_the_worker_to_exit(exclusive, caplog):
    host = paused_host(exclusive)
    worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:

        def finish():
            if worker.poll() is None:
                worker.kill()
                worker.wait()

        host.on_sleep = finish
        code, host = run(
            exclusive,
            "llama-resume",
            "core",
            "--worker-pid",
            str(worker.pid),
            "--timeout",
            "30",
            host=host,
        )
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait()
    assert code == guard.EXIT_OK
    assert [c[1] for c in host.calls if c[0] == "sleep"] == [guard.GATE_POLL_SECONDS]
    assert compose_steps(host) == [("up", guard.LLAMA)]


def test_a_worker_that_never_exits_keeps_llama_down(exclusive, caplog):
    host = paused_host(exclusive)
    worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        code, host = run(
            exclusive,
            "llama-resume",
            "core",
            "--worker-pid",
            str(worker.pid),
            "--timeout",
            "6",
            host=host,
        )
    finally:
        worker.kill()
        worker.wait()
    assert code == guard.EXIT_REFUSED
    assert f"code=worker_running pid={worker.pid}" in caplog.text
    assert compose_steps(host) == []
    record = read_record(exclusive)
    assert record["state"] == "paused" and record["code"] == "worker_running"


@pytest.mark.parametrize(
    "change, code",
    [
        (lambda host: setattr(host, "foreign_mib", 1500), "foreign_gpu_over_budget"),
        (lambda host: setattr(host, "release_stuck", True), "gpu_release_unverified"),
        (lambda host: setattr(host, "mem", 10 * 1024 * 1024), "memory_insufficient"),
        (lambda host: setattr(host, "mem_error", True), "memory_probe_failed"),
        (lambda host: setattr(host, "gpu_error", True), "gpu_probe_failed"),
        (lambda host: setattr(host, "native", 1), "native_core_running"),
        (lambda host: host.busy.add(guard.LLAMA_PORT), "port_busy"),
        (lambda host: host.missing_images.update(guard.IMAGES), "image_missing"),
    ],
)
def test_resume_gates_refuse_after_their_timeout_and_keep_the_record(
    exclusive, caplog, change, code
):
    host = paused_host(exclusive)
    change(host)
    result, host = run(exclusive, "llama-resume", "core", "--timeout", "10", host=host)
    assert result == guard.EXIT_REFUSED
    assert f"command=llama-resume code={code}" in caplog.text
    assert compose_steps(host) == []
    record = read_record(exclusive)
    assert record["state"] == "paused" and record["code"] == code
    sleeps = [c[1] for c in host.calls if c[0] == "sleep"]
    assert sum(sleeps) == 10


def test_a_foreign_tenant_that_leaves_in_time_lets_llama_start(exclusive):
    host = paused_host(exclusive)
    host.foreign_mib = 1500
    host.on_sleep = lambda: setattr(host, "foreign_mib", 300)
    code, host = run(exclusive, "llama-resume", "core", host=host)
    assert code == guard.EXIT_OK
    assert not record_path(exclusive).exists()


@pytest.mark.parametrize(
    "prepare, argv, code",
    [
        (None, [], "core_not_paused"),
        ("invalid", [], "gpu_state_invalid"),
        ("unrestricted", [], "gpu_state_stack_mismatch"),
        ("paused", ["--job=-bad"], "pause_job_invalid"),
        ("paused", ["--timeout", "0"], "resume_seconds_invalid"),
        (
            "paused",
            ["--timeout", str(guard.RESUME_MAX_SECONDS + 1)],
            "resume_seconds_invalid",
        ),
        ("paused", ["--worker-pid", "0"], "worker_pid_invalid"),
        (
            "paused",
            ["--worker-pid", str(guard.PID_MAX_LIMIT + 1)],
            "worker_pid_invalid",
        ),
    ],
)
def test_resume_refuses_without_a_matching_record(
    exclusive, caplog, prepare, argv, code
):
    host = PauseHost()
    host.rows = [Container(guard.LLAMA, CORE, "exited", "")]
    if prepare == "invalid":
        record_path(exclusive).write_text("[]")
        record_path(exclusive).chmod(0o600)
    elif prepare is not None:
        write_record(exclusive, stack="core" if prepare == "paused" else prepare)
    result, host = run(exclusive, "llama-resume", "core", *argv, host=host)
    assert result == guard.EXIT_REFUSED
    assert f"code={code}" in caplog.text
    assert compose_steps(host) == []


def test_a_symlinked_record_is_invalid(exclusive, caplog, tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps(dict(stack="core", state="paused")))
    record_path(exclusive).symlink_to(target)
    host = PauseHost()
    host.rows = [Container(guard.LLAMA, CORE, "exited", "")]
    code, _ = run(exclusive, "llama-resume", "core", host=host)
    assert code == guard.EXIT_REFUSED and "code=gpu_state_invalid" in caplog.text


def test_a_failed_start_stops_llama_again_and_records_failed(exclusive, caplog):
    host = paused_host(exclusive)
    host.compose_rc[("up", guard.LLAMA)] = 1
    code, host = run(exclusive, "llama-resume", "core", host=host)
    assert code == guard.EXIT_FAILED
    assert compose_steps(host) == [("up", guard.LLAMA), ("stop", guard.LLAMA)]
    record = read_record(exclusive)
    assert record["state"] == "failed" and record["code"] == "llama_start_failed"
    assert "code=llama_start_failed effect=llama_stopped" in caplog.text


def test_an_interrupted_resume_records_failed(exclusive):
    host = paused_host(exclusive)
    host.interrupt_on = ("up", guard.LLAMA)
    code, _ = run(exclusive, "llama-resume", "core", host=host)
    assert code == guard.EXIT_INTERRUPTED
    assert read_record(exclusive)["code"] == "interrupted"


def test_a_failed_pause_can_be_resumed_once_the_gpu_is_free(exclusive):
    host = PauseHost()
    host.release_stuck = True
    run(exclusive, "llama-pause", "core", "--job", JOB, host=host)
    host.release_stuck = False
    host.calls.clear()
    code, host = run(exclusive, "llama-resume", "core", "--job", JOB, host=host)
    assert code == guard.EXIT_OK
    assert not record_path(exclusive).exists()


@pytest.mark.parametrize("state", ["pausing", "paused", "resuming", "failed"])
def test_a_stale_record_beside_a_healthy_llama_is_cleared(exclusive, caplog, state):
    """The pause or resume died after llama was up again: CORE serves, so drop the record."""
    write_record(exclusive, state=state)
    code, host = run(exclusive, "llama-resume", "core", host=PauseHost())
    assert code == guard.EXIT_OK
    assert compose_steps(host) == []
    assert not record_path(exclusive).exists()
    assert (
        f"aevra_stack_gpu_state_stale_cleared stack={CORE} state={state}" in caplog.text
    )


def test_a_starting_llama_is_not_taken_for_a_stale_record(exclusive, caplog):
    write_record(exclusive)
    host = PauseHost()
    host.rows = [Container(guard.LLAMA, CORE, "running", "starting")]
    code, _ = run(exclusive, "llama-resume", "core", host=host)
    assert code == guard.EXIT_REFUSED and "code=llama_already_running" in caplog.text
    assert record_path(exclusive).exists()


def test_low_voice_headroom_after_resume_is_logged_not_fatal(exclusive, caplog):
    host = paused_host(exclusive)
    original = host.compose

    def compose(argv, env):
        rc = original(argv, env)
        host.reserve_mib = TOTAL_MIB - 9000 - 200 - 2000
        return rc

    host.compose = compose
    code, _ = run(exclusive, "llama-resume", "core", host=host)
    assert code == guard.EXIT_OK
    assert (
        "aevra_stack_voice_headroom stack=aevra-core-stack state=low reason=vram_low"
        in caplog.text
    )


def test_resume_goes_on_under_a_live_measurement_lock_and_says_so(exclusive, caplog):
    host = paused_host(exclusive)
    write_measurement_lock(exclusive)
    code, host = run(exclusive, "llama-resume", "core", host=host)
    assert code == guard.EXIT_OK
    assert (
        "aevra_stack_measurement_lock_resume_allowed command=llama-resume"
        " code=measurement_lock_held" in caplog.text
    )
    assert "measurement_lock_overridden" not in caplog.text


@pytest.mark.parametrize("lock", ["foreign", "invalid"])
def test_resume_goes_on_under_a_foreign_or_invalid_lock(exclusive, caplog, lock):
    host = paused_host(exclusive)
    path = write_measurement_lock(exclusive)
    if lock == "foreign":
        write_measurement_lock(exclusive, pid_ns="pid:[1]")
    else:
        path.write_text("{")
    code, _ = run(exclusive, "llama-resume", "core", host=host)
    assert code == guard.EXIT_OK
    assert f"code=measurement_lock_{lock}" in caplog.text


def test_a_resume_for_another_job_is_a_no_op(exclusive, caplog):
    host = paused_host(exclusive)
    before = record_path(exclusive).read_bytes()
    code, host = run(exclusive, "llama-resume", "core", "--job", "job-other", host=host)
    assert code == guard.EXIT_OK
    assert compose_steps(host) == []
    assert record_path(exclusive).read_bytes() == before
    assert (
        "aevra_stack_llama_resume_skipped stack=aevra-core-stack job=job-other"
        " reason=pause_job_mismatch" in caplog.text
    )


def test_a_late_resume_for_a_finished_job_is_a_no_op(exclusive, caplog):
    code, host = run(exclusive, "llama-resume", "core", "--job", JOB, host=PauseHost())
    assert code == guard.EXIT_OK and compose_steps(host) == []
    assert "reason=core_not_paused" in caplog.text


def runner_token(layout, **record):  # noqa: F811
    token = "0123456789abcdef0123456789abcdef"
    write_measurement_lock(layout, token=token, **record)
    return token


def test_a_runner_may_pause_under_its_own_lock(exclusive, caplog):
    token = runner_token(exclusive)
    code, host = run(
        exclusive,
        "llama-pause",
        "core",
        "--job",
        JOB,
        "--measurement-token",
        token,
        host=PauseHost(),
    )
    assert code == guard.EXIT_OK
    assert compose_steps(host) == [("stop", guard.LLAMA)]
    assert (
        'aevra_stack_measurement_lock_pause_allowed command=llama-pause stack=aevra-core-stack owner="bench-r2"'
        in caplog.text
    )
    assert token not in caplog.text


@pytest.mark.parametrize(
    "setup, token, codes",
    [
        ("own", "f" * 32, ["measurement_lock_held", "measurement_token_unmatched"]),
        ("none", "0123456789abcdef0123456789abcdef", ["measurement_token_unmatched"]),
        ("own_and_other", None, ["measurement_lock_held"]),
        ("foreign", None, ["measurement_lock_foreign", "measurement_token_unmatched"]),
        ("invalid", None, ["measurement_lock_invalid", "measurement_token_unmatched"]),
        ("stale", None, ["measurement_token_unmatched"]),
        ("own", "0123456789ABCDEF0123456789ABCDEF", ["measurement_token_invalid"]),
        ("own", "short", ["measurement_token_invalid"]),
    ],
)
def test_a_pause_token_only_ever_matches_the_single_live_lock(
    exclusive, caplog, setup, token, codes
):
    own = "0123456789abcdef0123456789abcdef"
    if setup in ("own", "own_and_other"):
        runner_token(exclusive)
    if setup == "own_and_other":
        write_measurement_lock(exclusive, "unrestricted", owner="adr221-s0")
    if setup == "foreign":
        runner_token(exclusive, pid_ns="pid:[1]")
    if setup == "invalid":
        runner_token(exclusive)
        (state_dir(exclusive, "core") / guard.MEASUREMENT_LOCK).write_text("{")
    if setup == "stale":
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        process.wait()
        runner_token(exclusive, pid=process.pid)
    code, host = run(
        exclusive,
        "llama-pause",
        "core",
        "--job",
        JOB,
        "--measurement-token",
        token or own,
        host=PauseHost(),
    )
    assert code == guard.EXIT_REFUSED
    assert compose_steps(host) == [] and not record_path(exclusive).exists()
    for name in codes:
        assert f"code={name}" in caplog.text


def test_resume_has_no_override_flag_and_pause_keeps_it():
    with pytest.raises(SystemExit):
        guard.parser().parse_args(
            ["llama-resume", "core", "--override-measurement-lock"]
        )
    args = guard.parser().parse_args(
        ["llama-pause", "core", "--job", JOB, "--override-measurement-lock"]
    )
    assert args.override_measurement_lock and args.seconds == guard.PAUSE_MAX_SECONDS


# -- the other commands while CORE is paused ------------------------------------------------------


@pytest.mark.parametrize(
    "argv", [("up", "core"), ("up", "unrestricted"), ("switch", "unrestricted")]
)
def test_up_and_switch_refuse_while_core_is_paused(exclusive, caplog, argv):
    write_record(exclusive)
    host = PauseHost()
    host.rows = [Container(guard.LLAMA, CORE, "exited", "")]
    code, host = run(exclusive, *argv, host=host)
    assert code == guard.EXIT_REFUSED
    assert "code=core_paused stack=aevra-core-stack state=paused" in caplog.text
    assert compose_steps(host) == [] and not any(
        c[0] == "systemd_run" for c in host.calls
    )


def test_down_clears_the_pause_record_of_its_stack(exclusive, caplog):
    write_record(exclusive)
    host = PauseHost()
    host.rows = [Container(guard.LLAMA, CORE, "exited", "")]
    code, _ = run(exclusive, "down", "core", host=host)
    assert code == guard.EXIT_OK
    assert not record_path(exclusive).exists()
    assert (
        "aevra_stack_gpu_state_cleared stack=aevra-core-stack reason=down"
        in caplog.text
    )


def test_down_of_the_other_stack_keeps_the_record(exclusive):
    write_record(exclusive)
    code, _ = run(exclusive, "down", "unrestricted", host=PauseHost())
    assert code == guard.EXIT_OK
    assert record_path(exclusive).exists()


def test_status_and_preflight_ignore_the_pause(exclusive):
    write_record(exclusive)
    code, _ = run(exclusive, "status", host=PauseHost())
    assert code == guard.EXIT_OK
    assert record_path(exclusive).exists()


# -- the record and its readers ---------------------------------------------------------------


def test_every_reader_uses_the_guard_record_name_and_bounds():
    assert guard.GPU_STATE_NAME == gpu_pause_state.STATE_NAME
    assert guard.GPU_STATE_NAME == gpu_measurement_lock.GPU_STATE_NAME
    assert guard.GPU_STATE_MAX_BYTES == gpu_pause_state.MAX_BYTES
    assert guard.GPU_STATES == gpu_pause_state.STATES
    assert set(guard.STACKS) == gpu_pause_state.STACKS
    assert guard.PAUSE_MAX_SECONDS == gpu_pause_state.MAX_RETRY_SECONDS
    assert guard.PAUSE_MAX_SECONDS == gpu_admission.MAX_EXCLUSIVE_SECONDS
    assert guard.PAUSE_JOB.pattern == gpu_admission.JOB_ID.pattern
    assert guard.EXCLUSIVE_KEYS == gpu_pause_state.SWITCHES
    old = guard.switches.REMOVED["ASSISTANT_GPU_EXCLUSIVE_JOBS"]
    assert old.needs == guard.EXCLUSIVE_KEYS and old.any_need


def test_a_record_holds_labels_only(exclusive):
    run(exclusive, "llama-pause", "core", "--job", JOB, host=PauseHost())
    record = read_record(exclusive)
    assert set(record) == {
        "version",
        "stack",
        "state",
        "job",
        "code",
        "started_at",
        "expected_end",
        "paused_at",
    }
    text = record_path(exclusive).read_text()
    assert "DATABASE_URL" not in text and "pa55" not in text
    assert re.fullmatch(r"\{.*\}", text)


def test_a_measurement_cannot_start_while_core_is_paused(exclusive):
    write_record(exclusive)
    directory = state_dir(exclusive, "core")
    lock = gpu_measurement_lock.MeasurementLock(
        "core",
        owner="bench-test",
        purpose="pause check",
        expected_seconds=60,
        state_root=exclusive["state"],
        runtime_dir=str(exclusive["runtime"]),
    )
    with pytest.raises(measurement_lock.MeasurementLockRefused) as caught:
        lock.acquire()
    assert caught.value.code == "core_paused"
    assert not (directory / measurement_lock.LOCK_NAME).exists()
    record_path(exclusive).unlink()
    with lock:
        assert (directory / measurement_lock.LOCK_NAME).exists()


def pause_lock(layout):  # noqa: F811
    return gpu_measurement_lock.MeasurementLock(
        "core",
        owner="bench-test",
        purpose="pause check",
        expected_seconds=60,
        state_root=layout["state"],
        runtime_dir=str(layout["runtime"]),
    )


def test_a_pause_written_while_the_lock_is_taken_is_seen_and_the_lock_released(
    exclusive, monkeypatch
):
    directory = state_dir(exclusive, "core")
    taken = []
    original = measurement_lock.MeasurementLock.acquire

    def acquire_then_pause(self):
        # The guard pauses after the first check and before this lock exists.
        record = original(self)
        taken.append((directory / measurement_lock.LOCK_NAME).exists())
        write_record(exclusive)
        return record

    monkeypatch.setattr(measurement_lock.MeasurementLock, "acquire", acquire_then_pause)
    lock = pause_lock(exclusive)
    with pytest.raises(measurement_lock.MeasurementLockRefused) as caught:
        lock.acquire()
    assert caught.value.code == "core_paused" and taken == [True]
    assert not (directory / measurement_lock.LOCK_NAME).exists()
    assert lock.record is None


def test_an_unreadable_pause_record_still_refuses(exclusive):
    record_path(exclusive).symlink_to(exclusive["runtime"] / "missing")
    directory = state_dir(exclusive, "core")
    with pytest.raises(measurement_lock.MeasurementLockRefused) as caught:
        pause_lock(exclusive).acquire()
    assert caught.value.code == "core_paused"
    assert not (directory / measurement_lock.LOCK_NAME).exists()


def test_a_missing_runtime_dir_keeps_the_base_refusal(exclusive):
    state_dir(exclusive, "core")
    lock = gpu_measurement_lock.MeasurementLock(
        "core",
        owner="bench-test",
        purpose="pause check",
        expected_seconds=60,
        state_root=exclusive["state"],
        runtime_dir="relative",
    )
    with pytest.raises(measurement_lock.MeasurementLockRefused) as caught:
        lock.acquire()
    assert caught.value.code == "runtime_dir_missing"


# The closed ADR-222 r2 runner keeps its registered bytes; it is never run again.
BARE_LOCK_ALLOWED = {"benchmarks/scripts/file_code_r2.py"}


def bare_lock_uses(tree):
    """Names of the #245 MeasurementLock class (not the ADR-228 subclass) a module takes."""
    aliases, found = set(), []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "benchmarks":
            aliases.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "measurement_lock"
            )
        elif isinstance(node, ast.Import):
            aliases.update(
                alias.asname
                for alias in node.names
                if alias.name == "benchmarks.measurement_lock" and alias.asname
            )
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "benchmarks.measurement_lock"
        ):
            found.extend(
                alias.name for alias in node.names if alias.name == "MeasurementLock"
            )
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "MeasurementLock"
            and isinstance(node.value, ast.Name)
            and node.value.id in aliases
        ):
            found.append(f"{node.value.id}.MeasurementLock")
    return found


def test_live_runners_take_the_lock_that_refuses_core_paused():
    root = Path(__file__).resolve().parents[1]
    offenders = {}
    for path in sorted((root / "benchmarks").rglob("*.py")):
        name = path.relative_to(root).as_posix()
        if name.startswith("benchmarks/tests/") or name in BARE_LOCK_ALLOWED | {
            "benchmarks/measurement_lock.py",
            "benchmarks/gpu_measurement_lock.py",
        }:
            continue
        uses = bare_lock_uses(ast.parse(path.read_text(encoding="utf-8")))
        if uses:
            offenders[name] = uses
    assert offenders == {}
    assert bare_lock_uses(
        ast.parse("from benchmarks import measurement_lock as m\nm.MeasurementLock")
    ) == ["m.MeasurementLock"]
    assert bare_lock_uses(
        ast.parse("from benchmarks.measurement_lock import MeasurementLock")
    ) == ["MeasurementLock"]


# -- review fixes: the dead-man's bounded wait for the flock, and a running broker job ----------


def hold_flock(layout, mode=fcntl.LOCK_EX):  # noqa: F811
    """Take the guard's flock as another guard command (the broker's own resume) would."""
    descriptor = os.open(
        layout["runtime"] / "aevra-stack.lock", os.O_RDWR | os.O_CREAT, 0o600
    )
    fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
    return descriptor


def test_a_dead_man_resume_waits_for_the_handlers_resume_and_then_retries(
    exclusive, caplog, monkeypatch
):
    """The handler's resume failed while it held the flock; the dead-man fired meanwhile."""
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(guard, "LOCK_WAIT_POLL_SECONDS", 0.02)
    host = paused_host(exclusive)
    # What the handler's failed llama-resume leaves: llama stopped, the record failed.
    record = read_record(exclusive)
    write_record(exclusive, **dict(record, state="failed", code="llama_start_failed"))
    descriptor = hold_flock(exclusive)
    timer = threading.Timer(0.3, os.close, (descriptor,))
    timer.start()
    started = time.monotonic()
    try:
        code, host = run(
            exclusive,
            "llama-resume",
            "core",
            "--job",
            JOB,
            "--lock-wait",
            "30",
            host=host,
        )
    finally:
        timer.join()
    assert code == guard.EXIT_OK
    assert 0.25 <= time.monotonic() - started < 10
    assert compose_steps(host) == [("up", guard.LLAMA)]
    assert not record_path(exclusive).exists()
    assert "aevra_stack_lock_waiting seconds=30" in caplog.text


def test_a_dead_man_after_a_successful_handler_resume_is_a_no_op(
    exclusive, monkeypatch
):
    monkeypatch.setattr(guard, "LOCK_WAIT_POLL_SECONDS", 0.02)
    host = paused_host(exclusive)
    code, host = run(exclusive, "llama-resume", "core", "--job", JOB, host=host)
    assert code == guard.EXIT_OK
    host.calls.clear()
    code, host = run(
        exclusive, "llama-resume", "core", "--job", JOB, "--lock-wait", "5", host=host
    )
    assert code == guard.EXIT_OK and compose_steps(host) == []


def test_the_lock_wait_is_bounded_and_keeps_the_record(exclusive, caplog, monkeypatch):
    monkeypatch.setattr(guard, "LOCK_WAIT_POLL_SECONDS", 0.05)
    host = paused_host(exclusive)
    descriptor = hold_flock(exclusive)
    started = time.monotonic()
    try:
        code, host = run(
            exclusive,
            "llama-resume",
            "core",
            "--job",
            JOB,
            "--lock-wait",
            "1",
            host=host,
        )
    finally:
        os.close(descriptor)
    elapsed = time.monotonic() - started
    assert code == guard.EXIT_REFUSED and 1 <= elapsed < 5
    assert "code=stack_lock_busy" in caplog.text
    assert host.calls == [] and read_record(exclusive)["state"] == "paused"


def test_without_lock_wait_a_resume_refuses_a_busy_flock_at_once(exclusive, caplog):
    host = paused_host(exclusive)
    descriptor = hold_flock(exclusive)
    started = time.monotonic()
    try:
        code, host = run(exclusive, "llama-resume", "core", "--job", JOB, host=host)
    finally:
        os.close(descriptor)
    assert code == guard.EXIT_REFUSED and time.monotonic() - started < 0.5
    assert "code=stack_lock_busy" in caplog.text


@pytest.mark.parametrize("value", ["-1", str(guard.LOCK_WAIT_MAX_SECONDS + 1)])
def test_the_lock_wait_is_range_checked(exclusive, caplog, value):
    host = paused_host(exclusive)
    code, host = run(exclusive, "llama-resume", "core", "--lock-wait", value, host=host)
    assert code == guard.EXIT_REFUSED and host.calls == []
    assert "code=lock_wait_invalid" in caplog.text


@pytest.mark.parametrize(
    "argv",
    [("up", "core"), ("down", "core"), ("switch", "core"), ("llama-pause", "core")],
)
def test_only_llama_resume_takes_a_lock_wait(exclusive, argv):
    code, _ = run(exclusive, *argv, "--lock-wait", "5", host=PauseHost())
    assert code == guard.EXIT_USAGE


def broker_job(layout, *, held=True):  # noqa: F811
    """processing.json in the broker directory, with handler.lock held like a running handler."""
    directory = layout["runtime"] / guard.GPU_BROKER_DIRECTORY
    directory.mkdir(mode=0o700, exist_ok=True)
    (directory / guard.GPU_BROKER_PROCESSING).write_text("{}")
    descriptor = os.open(
        directory / guard.GPU_BROKER_HANDLER_LOCK, os.O_RDWR | os.O_CREAT, 0o600
    )
    if held:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return descriptor


@pytest.mark.parametrize(
    "argv",
    [("down", "core"), ("up", "core"), ("switch", "core"), ("switch", "unrestricted")],
)
def test_up_down_and_switch_refuse_while_a_broker_job_runs(exclusive, caplog, argv):
    write_record(exclusive)
    descriptor = broker_job(exclusive)
    host = PauseHost()
    host.rows = [Container(guard.LLAMA, CORE, "exited", "")]
    try:
        code, host = run(exclusive, *argv, host=host)
    finally:
        os.close(descriptor)
    assert code == guard.EXIT_REFUSED
    assert "code=gpu_job_active" in caplog.text
    # The pause record, the only host-wide sign of the job, stays.
    assert read_record(exclusive)["state"] == "paused"
    assert compose_steps(host) == [] and not any(
        c[0] in {"systemd_run", "stop_unit"} for c in host.calls
    )


def test_a_leftover_processing_file_without_a_handler_does_not_block_down(exclusive):
    write_record(exclusive)
    descriptor = broker_job(exclusive, held=False)
    host = PauseHost()
    host.rows = [Container(guard.LLAMA, CORE, "exited", "")]
    try:
        code, _ = run(exclusive, "down", "core", host=host)
    finally:
        os.close(descriptor)
    assert code == guard.EXIT_OK and not record_path(exclusive).exists()


def test_the_handlers_own_pause_and_resume_run_while_it_holds_the_job(exclusive):
    descriptor = broker_job(exclusive)
    try:
        code, host = run(
            exclusive, "llama-pause", "core", "--job", JOB, host=PauseHost()
        )
        assert code == guard.EXIT_OK
        code, _ = run(exclusive, "llama-resume", "core", "--job", JOB, host=host)
        assert code == guard.EXIT_OK
    finally:
        os.close(descriptor)
    assert not record_path(exclusive).exists()


def test_an_unopenable_handler_lock_counts_as_a_running_job(exclusive):
    directory = exclusive["runtime"] / guard.GPU_BROKER_DIRECTORY
    directory.mkdir(mode=0o700)
    (directory / guard.GPU_BROKER_PROCESSING).write_text("{}")
    target = exclusive["runtime"] / "elsewhere.lock"
    target.write_text("")
    (directory / guard.GPU_BROKER_HANDLER_LOCK).symlink_to(target)
    assert guard.gpu_job_active(str(exclusive["runtime"]))
    (directory / guard.GPU_BROKER_HANDLER_LOCK).unlink()
    assert not guard.gpu_job_active(str(exclusive["runtime"]))
    (directory / guard.GPU_BROKER_PROCESSING).unlink()
    assert not guard.gpu_job_active(str(exclusive["runtime"]))
