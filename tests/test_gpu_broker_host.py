"""The host broker for exclusive GPU jobs (scripts/aevra_gpu_broker.py, ADR-228 §5, INFRA-4).

Most tests drive the broker with a fake host that records every command (systemd-run, the guard's
llama-pause and llama-resume, systemctl) and scripts the worker. Two tests run the real script as
a subprocess in a temporary project with a fake guard and fake systemd tools, and a tiny shell
worker; nothing here touches a GPU, docker, systemd or the real runtime directory.
"""

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from apps.harness import gpu_broker as app_broker
from apps.harness import gpu_jobs
from scripts import aevra_gpu_broker as broker
from scripts import aevra_stack
from src.application.services import gpu_admission

PROJECT = Path(__file__).resolve().parents[1]


class FakeProcess:
    """A worker that exits with ``code`` after ``polls`` polls (None: never on its own)."""

    def __init__(self, host, code=0, polls=2, children=False):
        self.host, self.code, self.polls = host, code, polls
        self.pid = 4242
        self.returncode = None
        self.alive_group = True
        self.children = children

    def poll(self):
        if self.returncode is None and self.polls is not None:
            if self.polls <= 0:
                self.returncode = self.code
                # Children of the worker keep the group alive after it exits.
                self.alive_group = self.children
            else:
                self.polls -= 1
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode = -9 if self.host.killed else self.code
        return self.returncode


class FakeHost:
    def __init__(self, *, codes=None, worker=None, mem_kib=20 * 1024 * 1024):
        self.clock = 1_800_000_000.0
        self.mono = 0.0
        self.calls = []
        self.codes = dict(
            {"systemd-run": 0, "llama-pause": 0, "llama-resume": 0, "systemctl": 0},
            **(codes or {}),
        )
        self.texts = {}
        self.worker = worker
        self.spawned = []
        self.killed = []
        self.mem_kib = mem_kib
        self.on_sleep = None
        self.process = None
        self.service_state = "inactive"
        self.tools = {
            "systemd-run": "/usr/bin/systemd-run",
            "systemctl": "/usr/bin/systemctl",
        }

    def now(self):
        return self.clock

    def monotonic(self):
        return self.mono

    def sleep(self, seconds):
        self.mono += seconds
        self.clock += seconds
        if self.on_sleep is not None:
            self.on_sleep(self)

    def name(self, argv):
        if argv[0].endswith("aevra-stack"):
            return argv[1]
        return os.path.basename(argv[0])

    def run(self, argv, *, env, timeout):
        name = self.name(argv)
        self.calls.append((name, list(argv), dict(env), timeout))
        code = self.codes[name]
        if callable(code):
            code = code(argv)
        return code, self.texts.get(name, "")

    def output(self, argv, *, env, timeout):
        self.calls.append(("is-active", list(argv), dict(env), timeout))
        return 0, self.service_state + "\n"

    def spawn(self, argv, *, env, cwd, log):
        if isinstance(self.worker, Exception):
            raise self.worker
        self.spawned.append((list(argv), dict(env), cwd))
        self.process = self.worker or FakeProcess(self)
        return self.process

    def kill_group(self, pgid, signum):
        self.killed.append(signum)
        process = self.process
        if process is None:
            return
        if signum == signal.SIGTERM:
            # The worker stops on TERM; children it started ignore it.
            if process.returncode is None:
                process.returncode = -15
                process.alive_group = process.children
        elif signum == signal.SIGKILL:
            if process.returncode is None:
                process.returncode = -9
            process.alive_group = False

    def group_alive(self, pgid):
        process = self.process
        if process is None:
            return False
        return True if process.returncode is None else process.alive_group

    def mem_available_kib(self):
        return self.mem_kib

    def which(self, name, path):
        return self.tools.get(name)

    def commands(self):
        return [name for name, *_ in self.calls]


@pytest.fixture
def layout(tmp_path):
    """A private runtime dir, HOME with an allowlist and a job dir, and a project with a guard."""
    runtime = tmp_path / "run"
    runtime.mkdir(mode=0o700)
    directory = runtime / broker.DIRECTORY_NAME
    directory.mkdir(mode=0o700)
    home = tmp_path / "home"
    config = home / ".config" / "aevra"
    config.mkdir(parents=True)
    project = tmp_path / "project"
    (project / "stacks" / "bin").mkdir(parents=True)
    guard = project / "stacks" / "bin" / "aevra-stack"
    guard.write_text("#!/bin/sh\nexit 0\n")
    guard.chmod(0o755)
    worker = tmp_path / "bin" / "worker"
    worker.parent.mkdir()
    worker.write_text("#!/bin/sh\nexit 0\n")
    worker.chmod(0o755)
    job_id = str(uuid4())
    root = home / broker.JOB_ROOT
    root.mkdir(parents=True, mode=0o700)
    os.chmod(root, 0o700)
    (root / job_id).mkdir(mode=0o700)
    environ = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "XDG_RUNTIME_DIR": str(runtime),
        "LANG": "C.UTF-8",
        "DOCKER_HOST": "unix:///run/user/1000/docker.sock",
        "SECRET_TOKEN": "zqx-must-not-pass",
        "SERVICE_RESULT": "success",
    }
    layout = dict(
        runtime=runtime,
        directory=directory,
        home=home,
        project=project,
        worker=worker,
        job_id=job_id,
        job_dir=root / job_id,
        environ=environ,
        config=config / "gpu-workers.json",
    )
    write_config(layout)
    return layout


def write_config(layout, workers=None, mode=0o600):
    if workers is None:
        workers = {
            "video": {
                "argv": [str(layout["worker"]), "--job-dir", "{job_dir}"],
                "max_seconds": 60,
                "mem_floor_mib": 1024,
            }
        }
    path = layout["config"]
    path.write_text(json.dumps({"version": 1, "workers": workers}))
    path.chmod(mode)


def write_request(layout, **values):
    body = dict(
        id=layout["job_id"],
        job_kind="video",
        stack="core",
        eta_seconds=60,
        requested_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    body.update(values)
    path = layout["directory"] / broker.REQUEST
    path.write_text(json.dumps(body))
    path.chmod(0o600)


def handle(layout, host):
    host.clock = time.time()
    return broker.Broker(host, layout["environ"], layout["project"]).handle()


def state(layout):
    return json.loads((layout["directory"] / broker.STATE).read_text())


@pytest.fixture
def recorded(monkeypatch):
    seen = []
    original = broker.write_at

    def write_at(dfd, name, record):
        if name == broker.STATE:
            seen.append(
                record["state"]
                if record.get("code") is None
                else (record["state"], record["code"])
            )
        return original(dfd, name, record)

    monkeypatch.setattr(broker, "write_at", write_at)
    return seen


# -- the whole job ---------------------------------------------------------------------------------


def test_a_job_pauses_runs_the_allowlisted_worker_and_always_resumes(layout, recorded):
    host = FakeHost()
    write_request(layout)
    assert handle(layout, host) == broker.EXIT_OK
    assert host.commands() == [
        "systemd-run",
        "llama-pause",
        "llama-resume",
        "systemctl",
    ]
    assert recorded == ["pausing", "running", "resuming", "done"]
    final = state(layout)
    assert final["id"] == layout["job_id"] and final["worker_exit"] == 0
    assert final["finished_at"].endswith("Z") and final["expected_end"].endswith("Z")
    names = sorted(p.name for p in layout["directory"].iterdir())
    assert names == [broker.HANDLER_LOCK, broker.STATE]
    assert stat.S_IMODE(os.lstat(layout["directory"] / broker.STATE).st_mode) == 0o600
    _, pause, env, _ = host.calls[1]
    assert pause[1:] == [
        "llama-pause",
        "core",
        "--job",
        layout["job_id"],
        "--seconds",
        "360",
    ]
    assert "SECRET_TOKEN" not in env and env["DOCKER_HOST"].startswith("unix:")
    resume = host.calls[2][1]
    assert resume[1:] == [
        "llama-resume",
        "core",
        "--job",
        layout["job_id"],
        "--timeout",
        "180",
    ]
    deadman = host.calls[0][1]
    assert f"--unit=aevra-gpu-deadman-{layout['job_id']}" in deadman
    assert "--on-active=520s" in deadman
    assert deadman[-8:-2] == resume[1:] and deadman[-9] == resume[0]
    # The dead-man waits for the guard's flock instead of being used up by a busy lock.
    assert deadman[-2:] == ["--lock-wait", str(broker.DEADMAN_LOCK_WAIT_SECONDS)]
    assert not any("SECRET" in part for part in deadman)
    assert host.calls[3][1][-2:] == [
        "stop",
        f"aevra-gpu-deadman-{layout['job_id']}.timer",
    ]
    argv, env, cwd = host.spawned[0]
    assert argv == [str(layout["worker"]), "--job-dir", str(layout["job_dir"])]
    assert cwd == str(layout["job_dir"])
    assert env == dict(
        HOME=str(layout["home"]),
        PATH=broker.WORKER_PATH,
        LANG="C.UTF-8",
        CUDA_VISIBLE_DEVICES="0",
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        PYTHONNOUSERSITE="1",
    )
    log = layout["job_dir"] / "worker.log"
    assert stat.S_IMODE(os.lstat(log).st_mode) == 0o600


def test_no_request_is_a_quiet_no_op(layout):
    host = FakeHost()
    assert handle(layout, host) == broker.EXIT_OK
    assert host.calls == [] and not (layout["directory"] / broker.STATE).exists()


@pytest.mark.parametrize(
    "change",
    [
        dict(extra=1),
        dict(id="not-a-uuid"),
        dict(id="12345678-1234-1234-1234-123456789abc"),
        dict(job_kind="shell"),
        dict(stack="other"),
        dict(requested_at="2026-12-18T00:00:00"),
        dict(requested_at="2026-12-18T07:00:00+07:00"),
        dict(requested_at=17),
        dict(eta_seconds=0),
        dict(eta_seconds=2701),
        dict(eta_seconds=60.0),
        dict(eta_seconds=True),
        dict(eta_seconds="60"),
        dict(eta_seconds=None),
    ],
)
def test_an_invalid_request_is_refused_before_anything(layout, change):
    host = FakeHost()
    write_request(layout, **change)
    assert handle(layout, host) == broker.EXIT_REFUSED
    assert host.calls == [] and host.spawned == []
    assert state(layout)["code"] == "request_invalid"
    assert not (layout["directory"] / broker.PROCESSING).exists()


@pytest.mark.parametrize(
    "raw", ['{"id":1,"id":2}', "[]", "x" * 600, "NaN", '{"a":NaN}']
)
def test_malformed_bytes_are_refused(layout, raw):
    host = FakeHost()
    (layout["directory"] / broker.REQUEST).write_text(raw)
    assert handle(layout, host) == broker.EXIT_REFUSED
    assert host.calls == [] and state(layout)["code"] == "request_invalid"


def test_a_symlinked_request_is_refused(layout, tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text("{}")
    (layout["directory"] / broker.REQUEST).symlink_to(target)
    host = FakeHost()
    assert handle(layout, host) == broker.EXIT_REFUSED
    assert state(layout)["code"] == "request_invalid" and target.exists()


def test_an_old_request_expires(layout):
    host = FakeHost()
    old = datetime.now(timezone.utc) - timedelta(
        seconds=broker.MAX_REQUEST_AGE_SECONDS + 5
    )
    write_request(layout, requested_at=old.strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert handle(layout, host) == broker.EXIT_REFUSED
    assert host.calls == [] and state(layout)["code"] == "request_expired"


def mutate_config_mode(layout):
    layout["config"].chmod(0o644)


def mutate_relative_argv(layout):
    write_config(layout, {"video": {"argv": ["worker"], "max_seconds": 60}})


def mutate_embedded_placeholder(layout):
    write_config(
        layout,
        {
            "video": {
                "argv": [str(layout["worker"]), "--dir={job_dir}"],
                "max_seconds": 60,
            }
        },
    )


def mutate_unknown_kind(layout):
    write_config(layout, {"shell": {"argv": ["/bin/sh"], "max_seconds": 60}})


def mutate_long_job(layout):
    write_config(
        layout, {"video": {"argv": [str(layout["worker"])], "max_seconds": 2701}}
    )


def mutate_extra_key(layout):
    write_config(
        layout,
        {
            "video": {
                "argv": [str(layout["worker"])],
                "max_seconds": 60,
                "env": {"A": "1"},
            }
        },
    )


def mutate_no_entry(layout):
    write_config(layout, {})


def mutate_no_file(layout):
    layout["config"].unlink()


def mutate_missing_worker(layout):
    layout["worker"].unlink()


def mutate_job_dir_missing(layout):
    layout["job_dir"].rmdir()


def mutate_job_dir_open(layout):
    layout["job_dir"].chmod(0o755)


def mutate_job_dir_link(layout):
    layout["job_dir"].rmdir()
    target = layout["home"] / "elsewhere"
    target.mkdir(mode=0o700)
    layout["job_dir"].symlink_to(target)


def mutate_guard_missing(layout):
    (layout["project"] / "stacks" / "bin" / "aevra-stack").unlink()


@pytest.mark.parametrize(
    "mutate,code",
    [
        (mutate_config_mode, "config_invalid"),
        (mutate_relative_argv, "config_invalid"),
        (mutate_embedded_placeholder, "config_invalid"),
        (mutate_unknown_kind, "config_invalid"),
        (mutate_long_job, "config_invalid"),
        (mutate_extra_key, "config_invalid"),
        (mutate_no_entry, "job_kind_unavailable"),
        (mutate_no_file, "job_kind_unavailable"),
        (mutate_missing_worker, "worker_unavailable"),
        (mutate_job_dir_missing, "job_dir_invalid"),
        (mutate_job_dir_open, "job_dir_invalid"),
        (mutate_job_dir_link, "job_dir_invalid"),
        (mutate_guard_missing, "config_invalid"),
    ],
)
def test_preflight_refusals_change_nothing_on_the_host(layout, mutate, code):
    mutate(layout)
    host = FakeHost()
    write_request(layout)
    assert handle(layout, host) == broker.EXIT_REFUSED
    assert host.calls == [] and host.spawned == []
    assert state(layout)["code"] == code


def test_a_cancel_before_the_start_changes_nothing(layout):
    host = FakeHost()
    write_request(layout)
    (layout["directory"] / broker.CANCEL).write_text(
        json.dumps({"id": layout["job_id"]})
    )
    assert handle(layout, host) == broker.EXIT_OK
    assert host.calls == [] and state(layout)["state"] == "cancelled"
    assert not (layout["directory"] / broker.CANCEL).exists()


def test_another_jobs_cancel_is_ignored(layout):
    host = FakeHost()
    write_request(layout)
    (layout["directory"] / broker.CANCEL).write_text(json.dumps({"id": str(uuid4())}))
    assert handle(layout, host) == broker.EXIT_OK
    assert state(layout)["state"] == "done"


@pytest.mark.parametrize("missing", [True, False])
def test_without_a_dead_man_nothing_pauses(layout, missing):
    host = FakeHost(codes={"systemd-run": 1})
    if missing:
        host.tools.pop("systemd-run")
    write_request(layout)
    assert handle(layout, host) == broker.EXIT_REFUSED
    assert "llama-pause" not in host.commands() and host.spawned == []
    assert state(layout)["code"] == "deadman_unavailable"


def test_a_refused_pause_reports_the_guard_code_and_disarms(layout, recorded):
    host = FakeHost(codes={"llama-pause": broker.EXIT_REFUSED})
    host.texts["llama-pause"] = (
        "ERROR aevra_stack_refused command=llama-pause code=measurement_lock_held stack=core\n"
        "ERROR aevra_stack_refused command=llama-pause code=app_gpu_resident\n"
    )
    write_request(layout)
    assert handle(layout, host) == broker.EXIT_REFUSED
    assert host.commands() == ["systemd-run", "llama-pause", "systemctl"]
    assert recorded == ["pausing", ("failed", "measurement_lock_held")]


def test_a_failed_pause_runs_no_worker_but_still_resumes(layout, recorded):
    host = FakeHost(codes={"llama-pause": broker.EXIT_FAILED})
    host.texts["llama-pause"] = (
        "ERROR aevra_stack_failed command=llama-pause code=gpu_release_unverified\n"
    )
    write_request(layout)
    assert handle(layout, host) == broker.EXIT_FAILED
    assert host.commands() == [
        "systemd-run",
        "llama-pause",
        "llama-resume",
        "systemctl",
    ]
    assert host.spawned == []
    assert recorded[-1] == ("failed", "gpu_release_unverified")


def test_an_interrupted_pause_still_resumes(layout, recorded):
    host = FakeHost(codes={"llama-pause": broker.EXIT_INTERRUPTED})
    write_request(layout)
    assert handle(layout, host) == broker.EXIT_INTERRUPTED
    assert "llama-resume" in host.commands() and recorded[-1] == (
        "failed",
        "interrupted",
    )


def test_a_failing_worker_is_reported_after_the_resume(layout, recorded):
    host = FakeHost()
    host.worker = FakeProcess(host, code=3)
    write_request(layout)
    assert handle(layout, host) == broker.EXIT_FAILED
    assert host.commands()[-2:] == ["llama-resume", "systemctl"]
    assert (
        recorded[-1] == ("failed", "worker_failed")
        and state(layout)["worker_exit"] == 3
    )


def test_a_worker_that_cannot_start_still_resumes(layout, recorded):
    host = FakeHost(worker=OSError("exec"))
    write_request(layout)
    assert handle(layout, host) == broker.EXIT_FAILED
    assert "llama-resume" in host.commands()
    assert recorded[-1] == ("failed", "worker_start_failed")


def test_a_worker_over_its_time_is_killed_as_a_group(layout, recorded):
    host = FakeHost()
    host.worker = FakeProcess(host, polls=None)
    write_request(layout)
    assert handle(layout, host) == broker.EXIT_FAILED
    assert host.killed[0] == signal.SIGTERM
    assert recorded[-1] == ("failed", "gpu_job_timeout")
    assert host.commands()[-2:] == ["llama-resume", "systemctl"]


def test_children_left_after_the_worker_exits_are_killed(layout):
    host = FakeHost()
    host.worker = FakeProcess(host, polls=1, children=True)
    write_request(layout)
    assert handle(layout, host) == broker.EXIT_OK
    assert signal.SIGTERM in host.killed and signal.SIGKILL in host.killed


def test_low_memory_stops_the_worker(layout, recorded):
    host = FakeHost(mem_kib=512 * 1024)
    host.worker = FakeProcess(host, polls=None)
    write_request(layout)
    assert handle(layout, host) == broker.EXIT_FAILED
    assert recorded[-1] == ("failed", "gpu_job_memory_floor")


def test_unknown_memory_counts_as_too_low(layout, recorded):
    host = FakeHost(mem_kib=None)
    host.worker = FakeProcess(host, polls=None)
    write_request(layout)
    handle(layout, host)
    assert recorded[-1] == ("failed", "gpu_job_memory_floor")


def test_a_cancel_mid_job_stops_the_worker_and_resumes(layout, recorded):
    host = FakeHost()
    host.worker = FakeProcess(host, polls=None)

    def cancel_once(fake):
        path = layout["directory"] / broker.CANCEL
        if fake.mono >= 3 and not path.exists() and fake.process.returncode is None:
            path.write_text(json.dumps({"id": layout["job_id"]}))

    host.on_sleep = cancel_once
    write_request(layout)
    assert handle(layout, host) == broker.EXIT_OK
    assert recorded[-1] == "cancelled" and signal.SIGTERM in host.killed
    assert host.commands()[-2:] == ["llama-resume", "systemctl"]


def test_a_signal_mid_job_stops_the_worker_and_still_resumes(layout, recorded):
    host = FakeHost()
    host.worker = FakeProcess(host, polls=None)
    worker = broker.Broker(host, layout["environ"], layout["project"])

    def stop(fake):
        if fake.mono >= 2:
            worker.on_signal(signal.SIGTERM, None)

    host.on_sleep = stop
    write_request(layout)
    host.clock = time.time()
    assert worker.handle() == broker.EXIT_INTERRUPTED
    assert recorded[-1] == ("failed", "interrupted")
    assert "llama-resume" in host.commands()


def test_a_failed_resume_keeps_the_dead_man_armed(layout, recorded):
    host = FakeHost(codes={"llama-resume": broker.EXIT_REFUSED})
    write_request(layout)
    assert handle(layout, host) == broker.EXIT_FAILED
    assert host.commands() == ["systemd-run", "llama-pause", "llama-resume"]
    assert recorded[-1] == ("failed", "core_resume_failed")


def test_an_unexpected_error_mid_job_still_resumes(layout, recorded, monkeypatch):
    host = FakeHost()

    def boom(self, job, worker):
        raise RuntimeError("bug")

    monkeypatch.setattr(broker.Broker, "run_worker", boom)
    write_request(layout)
    assert handle(layout, host) == broker.EXIT_FAILED
    assert (
        recorded[-1] == ("failed", "broker_error") and "llama-resume" in host.commands()
    )


def test_a_second_handler_leaves_the_request_alone(layout):
    import fcntl

    write_request(layout)
    lock = os.open(
        layout["directory"] / broker.HANDLER_LOCK, os.O_RDWR | os.O_CREAT, 0o600
    )
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        host = FakeHost()
        assert handle(layout, host) == broker.EXIT_REFUSED
        assert (layout["directory"] / broker.REQUEST).exists() and host.calls == []
    finally:
        os.close(lock)


@pytest.mark.parametrize("mode", [0o755, 0o750])
def test_a_shared_request_directory_is_refused(layout, mode):
    layout["directory"].chmod(mode)
    write_request(layout)
    host = FakeHost()
    assert handle(layout, host) == broker.EXIT_REFUSED and host.calls == []


def test_an_unset_runtime_dir_is_refused(layout):
    layout["environ"].pop("XDG_RUNTIME_DIR")
    assert handle(layout, FakeHost()) == broker.EXIT_REFUSED


# -- finish-request ----------------------------------------------------------------------------------


def leave_processing(layout, last="running"):
    path = layout["directory"] / broker.PROCESSING
    write_request(layout)
    os.rename(layout["directory"] / broker.REQUEST, path)
    record = dict(id=layout["job_id"], job_kind="video", stack="core", state=last)
    (layout["directory"] / broker.STATE).write_text(json.dumps(record))


def finish(layout, host):
    host.clock = time.time()
    return broker.Broker(host, layout["environ"], layout["project"]).finish()


def test_finish_resumes_a_killed_handlers_job(layout):
    leave_processing(layout)
    host = FakeHost()
    assert finish(layout, host) == broker.EXIT_OK
    assert host.commands() == ["llama-resume", "systemctl"]
    assert host.calls[0][1][1:4] == ["llama-resume", "core", "--job"]
    final = state(layout)
    assert (final["state"], final["code"]) == ("failed", "interrupted")
    assert not (layout["directory"] / broker.PROCESSING).exists()


def test_finish_reports_a_failed_resume(layout):
    leave_processing(layout)
    host = FakeHost(codes={"llama-resume": broker.EXIT_REFUSED})
    assert finish(layout, host) == broker.EXIT_OK
    assert state(layout)["code"] == "core_resume_failed"


def test_finish_after_a_clean_run_does_nothing(layout):
    host = FakeHost()
    assert finish(layout, host) == broker.EXIT_OK and host.calls == []


def test_finish_does_not_resume_a_job_that_already_ended(layout):
    leave_processing(layout, last="done")
    host = FakeHost()
    assert finish(layout, host) == broker.EXIT_OK
    assert "llama-resume" not in host.commands()


@pytest.mark.parametrize(
    "service", ["active", "activating", "deactivating", "weird state"]
)
def test_finish_by_hand_refuses_while_the_service_runs(layout, service):
    layout["environ"].pop("SERVICE_RESULT")
    leave_processing(layout)
    host = FakeHost()
    host.service_state = service
    assert finish(layout, host) == broker.EXIT_REFUSED
    assert "llama-resume" not in host.commands()
    assert (layout["directory"] / broker.PROCESSING).exists()


def test_finish_by_hand_runs_when_the_service_is_inactive(layout):
    layout["environ"].pop("SERVICE_RESULT")
    leave_processing(layout)
    host = FakeHost()
    assert finish(layout, host) == broker.EXIT_OK
    assert "llama-resume" in host.commands()


# -- units, install and shared constants -------------------------------------------------------------


def test_the_example_worker_list_is_accepted_once_private(tmp_path):
    """The runbook's example parses as is; only its mode has to become owner-only."""
    copy = tmp_path / "gpu-workers.json"
    shutil.copyfile(PROJECT / "stacks" / "gpu-workers.json.example", copy)
    copy.chmod(0o644)
    with pytest.raises(broker.BrokerRefused) as error:
        broker.load_workers(copy)
    assert error.value.code == "config_invalid"
    copy.chmod(0o600)
    workers = broker.load_workers(copy)
    # Lip sync was dropped (ADR-227 §16), so video is the only worker.
    assert set(workers) == {"video"}
    worker = workers["video"]
    assert worker.argv.count(broker.JOB_DIR_PLACEHOLDER) == 1
    script = Path(worker.argv[2])
    assert (PROJECT / "scripts" / script.name).is_file()
    # The host's ceiling is never below the bound the approval card prints.
    from src.infrastructure.video_generation import EXCLUSIVE_SECONDS

    assert EXCLUSIVE_SECONDS <= worker.max_seconds <= broker.MAX_JOB_SECONDS


@pytest.mark.parametrize(
    "entry",
    [
        {"argv": ["/usr/bin/true", "{job_dir}"], "max_seconds": 60},
        {"argv": ["relative"], "max_seconds": "long", "unknown": True},
        None,
    ],
    ids=["whole", "odd", "empty"],
)
def test_a_retired_kind_in_the_owners_list_is_ignored(layout, recorded, entry):
    """An old line about lip sync must not take video away, and never runs anything."""
    video = json.loads(layout["config"].read_text())["workers"]["video"]
    write_config(layout, {"lipsync": entry, "video": video})
    assert set(broker.load_workers(layout["config"])) == {"video"}
    host = FakeHost()
    write_request(layout)
    assert handle(layout, host) == broker.EXIT_OK
    assert recorded[-1] == "done" and len(host.spawned) == 1
    # Only that one name is forgiven, and the kept kinds are checked as strictly as ever.
    broken = video | {"argv": ["relative"]}
    for workers in ({"lipsink": entry, "video": video}, {"video": broken}):
        write_config(layout, workers)
        with pytest.raises(broker.BrokerRefused) as error:
            broker.load_workers(layout["config"])
        assert error.value.code == "config_invalid"


def test_a_request_for_a_retired_kind_is_refused(layout, recorded):
    worker = {"argv": [str(layout["worker"]), "{job_dir}"], "max_seconds": 60}
    write_config(layout, {"lipsync": worker})
    host = FakeHost()
    write_request(layout, job_kind="lipsync")
    handle(layout, host)
    assert recorded == [("failed", "request_invalid")]
    assert host.spawned == [] and "llama-pause" not in host.commands()
    assert "lipsync" not in broker.JOB_KINDS


def test_install_units_renders_this_checkout(tmp_path):
    target = tmp_path / "units"
    written = broker.install_units(target, PROJECT, PROJECT / "stacks" / "systemd")
    assert [path.name for path in written] == list(broker.UNIT_FILES)
    service = (target / "aevra-gpu.service").read_text()
    assert f"ExecStart={PROJECT}/stacks/bin/aevra-gpu-broker handle-request" in service
    assert (
        f"ExecStopPost={PROJECT}/stacks/bin/aevra-gpu-broker finish-request" in service
    )
    assert "@AEVRA_ROOT@" not in service
    for path in written:
        assert stat.S_IMODE(path.stat().st_mode) == 0o644
    with pytest.raises(broker.BrokerRefused):
        broker.install_units(
            target, Path("/tmp/has space"), PROJECT / "stacks" / "systemd"
        )


def test_the_service_bounds_cover_the_longest_job():
    service = (PROJECT / "stacks/systemd/aevra-gpu.service.in").read_text()
    values = dict(
        line.split("=", 1)
        for line in service.splitlines()
        if "=" in line and not line.startswith("#")
    )
    stop = broker.KILL_GRACE_SECONDS + broker.GROUP_GONE_SECONDS
    assert int(values["TimeoutStartSec"]) >= (
        broker.MAX_JOB_SECONDS
        + broker.PAUSE_COMMAND_SECONDS
        + stop
        + broker.RESUME_COMMAND_SECONDS
    )
    assert int(values["TimeoutStopSec"]) >= stop + broker.RESUME_COMMAND_SECONDS
    assert values["KillMode"] == "mixed" and values["Type"] == "oneshot"
    path_unit = (PROJECT / "stacks/systemd/aevra-gpu.path.in").read_text()
    assert "PathExists=%t/aevra-gpu/request.json" in path_unit
    directory_unit = (PROJECT / "stacks/systemd/aevra-gpu-dir.service.in").read_text()
    assert "mkdir -p -m 0700 %t/aevra-gpu" in directory_unit


def test_names_and_bounds_match_the_app_and_the_guard():
    for name in (
        "DIRECTORY_NAME",
        "REQUEST",
        "PROCESSING",
        "STATE",
        "CANCEL",
        "REQUEST_BYTES",
        "STATE_BYTES",
        "CANCEL_BYTES",
        "JOB_KINDS",
        "STACKS",
        "FINAL",
        "JOB_ROOT",
    ):
        assert getattr(broker, name) == getattr(app_broker, name), name
    assert broker.MAX_REQUEST_AGE_SECONDS == app_broker.STALE_REQUEST_SECONDS
    assert broker.MAX_JOB_SECONDS == gpu_admission.MAX_EXCLUSIVE_SECONDS
    assert app_broker.MAX_JOB_SECONDS == broker.MAX_JOB_SECONDS
    # The dead-man outwaits the handler's own resume, and the guard accepts that wait.
    assert broker.DEADMAN_LOCK_WAIT_SECONDS > broker.RESUME_COMMAND_SECONDS
    assert broker.DEADMAN_LOCK_WAIT_SECONDS <= aevra_stack.LOCK_WAIT_MAX_SECONDS
    assert broker.DIRECTORY_NAME == aevra_stack.GPU_BROKER_DIRECTORY
    assert broker.PROCESSING == aevra_stack.GPU_BROKER_PROCESSING
    assert broker.HANDLER_LOCK == aevra_stack.GPU_BROKER_HANDLER_LOCK
    from apps.harness import gpu_routes

    assert gpu_routes.MAX_EXCLUSIVE_SECONDS == gpu_admission.MAX_EXCLUSIVE_SECONDS
    assert broker.MAX_JOB_SECONDS == aevra_stack.PAUSE_MAX_SECONDS
    assert broker.RESUME_GATE_SECONDS == aevra_stack.RESUME_GATE_SECONDS
    assert broker.RESUME_COMMAND_SECONDS <= aevra_stack.RESUME_MAX_SECONDS
    assert broker.STACKS == tuple(sorted(aevra_stack.STACKS))
    # The app waits at least as long as the host's own steps take.
    assert gpu_jobs.PAUSE_SECONDS >= broker.PAUSE_COMMAND_SECONDS
    assert (
        gpu_jobs.RESUME_SECONDS
        >= broker.RESUME_COMMAND_SECONDS - broker.RESUME_GATE_SECONDS
    )
    assert gpu_jobs.PICKUP_SECONDS < broker.MAX_REQUEST_AGE_SECONDS


def test_a_request_the_app_writes_is_valid_for_the_host(tmp_path):
    directory = tmp_path / "d"
    directory.mkdir(mode=0o700)
    job_id = str(uuid4())
    app_broker.write_request(directory, job_id, "image_edit", "unrestricted", 75)
    raw = (directory / app_broker.REQUEST).read_bytes()
    reason, job = broker.validate_request(raw, time.time())
    assert reason is None and job == broker.Job(
        job_id, "image_edit", "unrestricted", 75
    )
    reason, _ = broker.validate_request(raw, time.time() + 121)
    assert reason == "expired"


def test_a_state_the_host_writes_is_valid_for_the_app(tmp_path):
    directory = tmp_path / "d"
    directory.mkdir(mode=0o700)
    host = FakeHost()
    worker = broker.Broker(host, {"XDG_RUNTIME_DIR": str(tmp_path)}, PROJECT)
    worker.dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        worker.started = time.time()
        worker.expected_end = worker.started + 600
        job = broker.Job(str(uuid4()), "video", "core")
        for name, code, exit_code in (
            ("pausing", None, None),
            ("running", None, None),
            ("resuming", None, 0),
            ("failed", "core_resume_failed", 300),
        ):
            worker.record(job, name, code, exit_code)
            read = app_broker.read_state(directory)
            assert read["state"] == name and read["id"] == job.id
        assert read["worker_exit"] == 255 and read["code"] == "core_resume_failed"
        worker.record(broker.Job("", "", ""), "failed", "request_invalid")
        assert app_broker.read_state(directory)["id"] is None
    finally:
        os.close(worker.dfd)


# -- the real script, as a subprocess -----------------------------------------------------------------


FAKE_GUARD = """#!/bin/sh
echo "$@" >> "$(dirname "$0")/guard.log"
exit 0
"""
FAKE_TOOL = """#!/bin/sh
echo "$(basename "$0") $@" >> "{log}"
exit 0
"""


def script_project(tmp_path, layout):
    project = tmp_path / "proj"
    (project / "scripts").mkdir(parents=True)
    shutil.copy(PROJECT / "scripts" / "aevra_gpu_broker.py", project / "scripts")
    bindir = project / "stacks" / "bin"
    bindir.mkdir(parents=True)
    guard = bindir / "aevra-stack"
    guard.write_text(FAKE_GUARD)
    guard.chmod(0o755)
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("systemd-run", "systemctl"):
        tool = tools / name
        tool.write_text(FAKE_TOOL.format(log=tmp_path / "tools.log"))
        tool.chmod(0o755)
    environ = dict(layout["environ"], PATH=f"{tools}:/usr/bin:/bin")
    return project, environ


def run_script(project, environ, *args):
    return subprocess.run(
        [sys.executable, "-I", str(project / "scripts" / "aevra_gpu_broker.py"), *args],
        env=environ,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_the_script_runs_a_real_worker_end_to_end(tmp_path, layout):
    project, environ = script_project(tmp_path, layout)
    write_config(
        layout,
        {
            "image": {
                "argv": ["/bin/sh", "-c", 'echo ok > "$1/out.txt"', "sh", "{job_dir}"],
                "max_seconds": 30,
                "mem_floor_mib": 0,
            }
        },
    )
    write_request(layout, job_kind="image")
    completed = run_script(project, environ, "handle-request")
    assert completed.returncode == 0, completed.stderr
    assert (layout["job_dir"] / "out.txt").read_text() == "ok\n"
    assert state(layout)["state"] == "done"
    guard_log = (project / "stacks" / "bin" / "guard.log").read_text().splitlines()
    assert [line.split()[0] for line in guard_log] == ["llama-pause", "llama-resume"]
    tools = (tmp_path / "tools.log").read_text()
    assert "systemd-run --user" in tools and "systemctl --user stop" in tools
    assert "zqx-must-not-pass" not in completed.stderr


def test_the_script_kills_a_stuck_workers_whole_group(tmp_path, layout):
    project, environ = script_project(tmp_path, layout)
    pidfile = layout["job_dir"] / "child.pid"
    write_config(
        layout,
        {
            "video": {
                "argv": [
                    "/bin/sh",
                    "-c",
                    'sleep 60 & echo $! > "$1/child.pid"; wait',
                    "sh",
                    "{job_dir}",
                ],
                "max_seconds": 1,
                "mem_floor_mib": 0,
            }
        },
    )
    write_request(layout)
    started = time.monotonic()
    completed = run_script(project, environ, "handle-request")
    assert completed.returncode == broker.EXIT_FAILED, completed.stderr
    assert time.monotonic() - started < 30
    assert state(layout)["code"] == "gpu_job_timeout"
    child = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)
    guard_log = (project / "stacks" / "bin" / "guard.log").read_text()
    assert "llama-resume core --job" in guard_log


def test_the_script_refuses_unknown_commands(tmp_path, layout):
    project, environ = script_project(tmp_path, layout)
    assert (
        run_script(project, environ, "run", "rm -rf /").returncode == broker.EXIT_USAGE
    )


# -- review fixes: the approved eta bounds the worker ------------------------------------------------


@pytest.mark.parametrize("eta,bound", [(20, 20), (60, 60), (2700, 60)])
def test_the_owner_approved_eta_bounds_the_worker_and_the_pause(
    layout, recorded, eta, bound
):
    host = FakeHost()
    host.worker = FakeProcess(host, polls=None)
    write_request(layout, eta_seconds=eta)
    assert handle(layout, host) == broker.EXIT_FAILED
    assert recorded[-1] == ("failed", "gpu_job_timeout")
    pause = host.calls[1][1]
    assert pause[pause.index("--seconds") + 1] == str(
        bound + broker.PAUSE_COMMAND_SECONDS
    )
    deadman = host.calls[0][1]
    stop = broker.KILL_GRACE_SECONDS + broker.GROUP_GONE_SECONDS
    seconds = (
        broker.PAUSE_COMMAND_SECONDS + bound + stop + broker.DEADMAN_MARGIN_SECONDS
    )
    assert f"--on-active={seconds}s" in deadman
    # The worker ran for its bound (one poll of slack), not for the allowlist's max_seconds.
    assert bound <= host.mono < bound + 2 + broker.KILL_GRACE_SECONDS


def test_the_expected_end_follows_the_approved_eta(layout):
    host = FakeHost()
    write_request(layout, eta_seconds=20)
    worker = broker.Broker(host, layout["environ"], layout["project"])
    host.clock = time.time()
    assert worker.handle() == broker.EXIT_OK
    assert worker.expected_end - worker.started == (
        broker.PAUSE_COMMAND_SECONDS
        + 20
        + broker.KILL_GRACE_SECONDS
        + broker.GROUP_GONE_SECONDS
        + broker.RESUME_GATE_SECONDS
    )


def test_a_failed_resume_leaves_a_dead_man_that_outwaits_the_flock(layout, recorded):
    host = FakeHost(codes={"llama-resume": broker.EXIT_FAILED})
    host.texts["llama-resume"] = (
        "ERROR aevra_stack_failed command=llama-resume code=llama_start_failed"
    )
    write_request(layout)
    assert handle(layout, host) == broker.EXIT_FAILED
    # Not disarmed: the timer (or its service, already waiting on the flock) retries once more.
    assert host.commands() == ["systemd-run", "llama-pause", "llama-resume"]
    assert recorded[-1] == ("failed", "core_resume_failed")
    deadman = host.calls[0][1]
    assert deadman[deadman.index("--lock-wait") + 1] == str(
        broker.DEADMAN_LOCK_WAIT_SECONDS
    )
