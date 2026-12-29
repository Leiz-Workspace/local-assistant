"""Behaviour of the aevra-stack guard (ADR-201 S7, option A) with a fake host.

Covers refusals, the lock, start and stop order, the voice fallback and the native app unit. No test
runs systemd-run, systemctl or journalctl: the fake host records the argv and the EnvironmentFile.
"""

import contextlib
import fcntl
import http.server
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import types
import uuid
from pathlib import Path

import pytest
import yaml

from apps.api.runtime.presets import CONTEXT_LADDER, CONTEXT_SIZE
from scripts import aevra_stack as guard
from scripts.aevra_stack import Container, Unit

ROOT = Path(__file__).resolve().parents[1]
GIB = 1024 * 1024
SECRET = "pa55-not-for-logs"
UV = "/opt/uv/bin/uv"
ABSENT = Unit("not-found", "inactive")
ACTIVE = Unit("loaded", "active")
MANAGER_ENV = {"DISPLAY", "SSH_AUTH_SOCK", "HOME", "PATH", "LANG", "XDG_RUNTIME_DIR"}


class FakeHost:
    """Record every command; probe answers are plain attributes a test can change."""

    def __init__(self):
        self.native = 0
        self.busy = set()
        self.rows = []
        self.missing_images = set()
        self.gpu_free = [15800, 7000]
        self.gpu_error = False
        self.apps = 600
        # Per-PID compute use as (pid, MiB, cgroup text) and running (container id, project) rows;
        # empty means no GPU memory can be attributed to Aevra.
        self.gpu_procs = []
        self.docker_ids = []
        self.mem = 20 * GIB
        self.mem_error = False
        self.manifest_code = None
        self.on_manifest = None
        self.compose_rc = {}
        self.interrupt_on = None
        self.logs = "INFO harness_voice_started purpose=x\nINFO harness_voice_closed\n"
        self.calls = []
        self.units = {}
        self.unit_error = False
        self.systemd_rc = 0
        self.started_state = "active"
        self.health = [True]
        self.stop_unit_rc = 0
        self.stop_container_rc = 0
        self.unit_logs_missing = False
        self.uv = UV
        self.clock = 0.0
        self.interrupt_on_health = False
        self.database = {
            guard.REVISION_QUERY: ("0006",),
            guard.INGESTION_GRANTS_QUERY: guard.INGESTION_GRANTS,
            guard.MEMORY_GRANTS_QUERY: guard.MEMORY_GRANTS,
        }
        self.database_down = set()
        self.linger_state = "yes"
        self.on_up = None

    def linger(self):
        return self.linger_state

    def native_llama(self):
        return self.native

    def port_free(self, port):
        return port not in self.busy

    def containers(self):
        self.calls.append(("containers",))
        return list(self.rows)

    def image_present(self, image):
        return image not in self.missing_images

    def container_logs(self, name):
        self.calls.append(("logs", name))
        return self.logs

    def stop_container(self, name, seconds):
        self.calls.append(("stop_container", name, seconds))
        return self.stop_container_rc

    def compose(self, argv, env):
        args = argv[argv.index("--env-file") + 2 :]
        self.calls.append(
            ("compose", argv[argv.index("--project-name") + 1], args, env)
        )
        key = (args[0], args[-1])
        if self.interrupt_on == key:
            raise KeyboardInterrupt
        project = argv[argv.index("--project-name") + 1]
        if self.on_up and args[0] == "up":
            self.on_up(project)
        if args[0] == "up":
            self.rows.append(Container(args[-1], project, "running", "healthy"))
        rc = self.compose_rc.get(key, 0)
        if args[0] == "down" and rc == 0:
            # A successful compose down removes every container of the project, in any state.
            self.rows = [row for row in self.rows if row.project != project]
        return rc

    def gpu(self):
        if self.gpu_error:
            raise ValueError("gpu_probe_failed")
        self.calls.append(("gpu",))
        free = self.gpu_free.pop(0) if len(self.gpu_free) > 1 else self.gpu_free[0]
        return 16376, free

    def gpu_apps(self):
        return self.apps

    def gpu_processes(self):
        self.calls.append(("gpu_processes",))
        return list(self.gpu_procs)

    def running_container_ids(self):
        return list(self.docker_ids)

    def mem_available_kib(self):
        if self.mem_error:
            raise ValueError("meminfo_unavailable")
        return self.mem

    def write_manifest(self, project, output, env):
        self.calls.append(("manifest", output, env))
        if self.on_manifest:
            self.on_manifest()
        return self.manifest_code

    def unit(self, name, env=None):
        if self.unit_error:
            return Unit("unknown", "unknown")
        return self.units.get(name, ABSENT)

    def manager_env_names(self, env):
        return set(MANAGER_ENV)

    def systemd_run(self, argv, env):
        path = Path(
            next(a for a in argv if a.startswith("--property=EnvironmentFile=")).split(
                "=", 2
            )[2]
        )
        info = path.lstat()
        self.calls.append(
            ("systemd_run", argv, env, path.read_text(), info.st_mode & 0o777)
        )
        if self.systemd_rc == 0:
            name = next(a for a in argv if a.startswith("--unit=")).split("=", 1)[1]
            self.units[name] = Unit("loaded", self.started_state)
        return self.systemd_rc

    def stop_unit(self, name, env, seconds):
        self.calls.append(("stop_unit", name, seconds))
        self.units.pop(name, None)
        return self.stop_unit_rc

    def unit_logs(self, name, env):
        self.calls.append(("unit_logs", name))
        return None if self.unit_logs_missing else self.logs

    def app_healthy(self):
        self.calls.append(("health",))
        if self.interrupt_on_health:
            raise KeyboardInterrupt
        return self.health.pop(0) if len(self.health) > 1 else self.health[0]

    def which(self, name, path):
        assert name == "uv"
        return self.uv

    def monotonic(self):
        return self.clock

    def sleep(self, seconds):
        self.calls.append(("sleep", seconds))
        self.clock += seconds

    def database_row(self, url, statement):
        self.calls.append(("database", url, statement))
        if statement in self.database_down:
            raise ValueError("database_unreachable")
        return self.database[statement]


@pytest.fixture
def layout(tmp_path):
    """A fake checkout plus owner-only state, secrets, principals and stack.env outside it."""
    project = tmp_path / "project"
    (project / "configs").mkdir(parents=True)
    shutil.copy(ROOT / "configs/models.yaml", project / "configs/models.yaml")
    # The guard reads the context-size parameter from the app's presets module (plan QW7).
    presets = project / guard.PRESETS_SOURCE
    presets.parent.mkdir(parents=True)
    shutil.copy(ROOT / guard.PRESETS_SOURCE, presets)
    for stack in guard.STACKS.values():
        (project / "stacks" / stack).mkdir(parents=True)
        shutil.copy(
            ROOT / "stacks" / stack / "compose.yaml", project / "stacks" / stack
        )
    for root in guard.VOICE_ROOTS:
        (project / "data/backups" / root).mkdir(parents=True)
    for profile in guard.STACKS:
        for path in guard.Guard(None, None, project).model_files(profile):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"")
    secrets = tmp_path / "secrets"
    secrets.mkdir(mode=0o700)
    secrets.chmod(0o700)
    common = secrets / "common.env"
    common.write_text(f"ASSISTANT_WEB_SEARCH_ENABLED=1\nDATABASE_URL={SECRET}\n")
    common.chmod(0o600)
    principals = tmp_path / "principals.json"
    principals.write_text("{}")
    principals.chmod(0o600)
    runtime = tmp_path / "run"
    runtime.mkdir()
    runtime.chmod(0o700)
    env_file = tmp_path / "stack.env"
    values = dict(
        AEVRA_ROOT=str(project),
        AEVRA_UID=str(os.getuid()),
        AEVRA_GID=str(os.getgid()),
        AEVRA_STATE_DIR=str(tmp_path / "state"),
        AEVRA_SECRETS_DIR=str(secrets),
        AEVRA_PRINCIPALS_FILE=str(principals),
    )
    write_env(env_file, values)
    return dict(
        project=project,
        env_file=env_file,
        values=values,
        common=common,
        principals=principals,
        runtime=runtime,
        state=tmp_path / "state",
        environ={
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
            "XDG_RUNTIME_DIR": str(runtime),
            "DATABASE_URL": f"caller-{SECRET}",
            "PYTHONPATH": "/somewhere",
            "DOCKER_HOST": "unix:///run/user/1/docker.sock",
            "AEVRA_CORE_BASE_URL": "http://127.0.0.1:9999",
            "SSH_AUTH_SOCK": "/run/user/1/agent",
        },
    )


def write_env(path, values):
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    path.chmod(0o600)


def run(layout, *argv, host=None):
    host = host or FakeHost()
    code = guard.main(
        ["--env-file", str(layout["env_file"]), *argv],
        host=host,
        environ=layout["environ"],
        project=layout["project"],
    )
    return code, host


def composes(host):
    return [(c[2][0], c[2][-1]) for c in host.calls if c[0] == "compose"]


def systemd_env_file(text):
    """Parse an EnvironmentFile the way systemd does for the two quoting forms the guard writes.

    Single quotes are literal; inside double quotes a backslash escapes the next character. These
    rules were checked once against systemd 259 on the owner's host, outside the test suite.
    """
    result = {}
    for line in text.splitlines():
        key, raw = line.split("=", 1)
        if raw.startswith("'"):
            assert raw.endswith("'") and raw.count("'") == 2
            result[key] = raw[1:-1]
            continue
        assert raw.startswith('"') and raw.endswith('"')
        value, chars, index = [], raw[1:-1], 0
        while index < len(chars):
            if chars[index] == "\\":
                index += 1
            else:
                assert chars[index] != '"'
            value.append(chars[index])
            index += 1
        result[key] = "".join(value)
    return result


def start_call(host):
    return next(c for c in host.calls if c[0] == "systemd_run")


def app_env(host):
    return systemd_env_file(start_call(host)[3])


def steps(host):
    """The order of commands that change or read the stack, without probes."""
    names = {"stop_unit", "unit_logs", "stop_container", "logs", "systemd_run"}
    result = []
    for call in host.calls:
        if call[0] == "compose":
            result.append(("compose", call[2][0], call[2][-1]))
        elif call[0] in names:
            result.append(call[:2] if call[0] != "systemd_run" else ("systemd_run",))
    return result


def test_up_writes_manifest_then_starts_llama_then_the_app_unit_with_voice(
    layout, caplog
):
    """The happy path: manifest, llama waited healthy, VRAM checked, app unit, /healthz answered."""
    caplog.set_level(logging.INFO)
    code, host = run(layout, "up", "core")
    assert code == guard.EXIT_OK
    order = [c[0] if c[0] != "compose" else c[2][-1] for c in host.calls]
    # Preflight probes, then the manifest, llama, the post-llama VRAM probe, the unit and /healthz.
    assert order == [
        "containers",
        "gpu",
        "manifest",
        "aevra-llama",
        "gpu",
        "systemd_run",
        "health",
    ]
    up = next(
        c[2] for c in host.calls if c[0] == "compose" and c[2][-1] == "aevra-llama"
    )
    assert up[:5] == ["up", "--detach", "--wait", "--wait-timeout", "600"]
    assert (
        "--pull" in up and up[up.index("--pull") + 1] == "never" and "--no-build" in up
    )
    assert "--remove-orphans" in up
    env = app_env(host)
    assert env["ASSISTANT_VOICE_ENABLED"] == "1"
    assert env["ASSISTANT_VOICE_OFF_REASON"] == ""
    manifest = next(c for c in host.calls if c[0] == "manifest")
    assert manifest[1] == layout["state"] / "aevra-core-stack/voice/manifest.json"
    assert "aevra_stack_up stack=aevra-core-stack profile=core voice=on" in caplog.text
    assert "app_unit=aevra-app-core.service port=7090" in caplog.text
    assert SECRET not in caplog.text


def test_compose_runs_with_a_clean_environment_and_no_project_env_file(layout):
    """Interpolation values come only from stack.env; inherited secrets never pass."""
    _, host = run(layout, "up", "unrestricted")
    call = next(c for c in host.calls if c[0] == "compose")
    env = call[3]
    assert call[1] == "aevra-unrestricted-stack"
    assert "DATABASE_URL" not in env and "PYTHONPATH" not in env
    assert env["DOCKER_HOST"] == layout["environ"]["DOCKER_HOST"]
    for key, value in layout["values"].items():
        assert env[key] == value
    allowed = set(guard.REQUIRED_KEYS + guard.OPTIONAL_KEYS + guard.DOCKER_ENV)
    allowed |= {"PATH", "HOME", "LANG", guard.CONTEXT_ENV}
    assert set(env) <= allowed
    assert env[guard.CONTEXT_ENV] == str(CONTEXT_SIZE)
    manifest_env = next(c[2] for c in host.calls if c[0] == "manifest")
    assert "DATABASE_URL" not in manifest_env and "PYTHONPATH" not in manifest_env


def expected_app_env(layout, stack, enabled="1", reason=""):
    name = guard.STACKS[stack]
    state = layout["state"] / name
    env = {
        "HOME": layout["environ"]["HOME"],
        "PATH": layout["environ"]["PATH"],
        "XDG_RUNTIME_DIR": layout["environ"]["XDG_RUNTIME_DIR"],
        "LANG": "C.UTF-8",
        "ASSISTANT_WEB_SEARCH_ENABLED": "1",
        "DATABASE_URL": SECRET,
        "AEVRA_PROFILE": stack,
        "AEVRA_MODEL_BASE_URL": "http://127.0.0.1:8080",
        "ASSISTANT_HARNESS_ENABLED": "1",
        "ASSISTANT_HARNESS_STATE_DIR": str(state / "harness"),
        "ASSISTANT_AUTH_FILE": str(layout["principals"]),
        "ASSISTANT_WEB_AUTO_SESSION": "1",
        "ASSISTANT_ATTACHMENTS_ENABLED": "1",
        "ASSISTANT_ATTACHMENTS_SPOOL_DIR": str(state / "attachment-spool"),
        "ASSISTANT_VOICE_ENABLED": enabled,
        "ASSISTANT_VOICE_OFF_REASON": reason,
        "ASSISTANT_VOICE_PURPOSE": "personal_local_product",
        "ASSISTANT_VOICE_MANIFEST": str(state / "voice/manifest.json"),
        "WEB_CONCURRENCY": "1",
        "TMPDIR": "/dev/shm",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if stack == "unrestricted":
        env["AEVRA_ALLOW_TESTING_PROFILE"] = "1"
    return env


@pytest.mark.parametrize("stack", sorted(guard.STACKS))
def test_app_unit_gets_exactly_the_container_environment(layout, stack):
    """Same keys as the old app container; the caller keeps only HOME, PATH, XDG_RUNTIME_DIR, LANG."""
    code, host = run(layout, "up", stack)
    assert code == guard.EXIT_OK
    env = app_env(host)
    assert env == expected_app_env(layout, stack)
    # The caller's own secret, Python path, docker host and base URL override never reach the app.
    assert env["DATABASE_URL"] == SECRET != layout["environ"]["DATABASE_URL"]
    for key in ("PYTHONPATH", "DOCKER_HOST", "AEVRA_CORE_BASE_URL", "SSH_AUTH_SOCK"):
        assert key not in env


def test_app_unit_keeps_the_callers_lang_and_auto_session_choice(layout):
    """LANG passes through when set; AEVRA_WEB_AUTO_SESSION=0 turns the loopback session off."""
    layout["environ"]["LANG"] = "vi_VN.UTF-8"
    write_env(layout["env_file"], dict(layout["values"], AEVRA_WEB_AUTO_SESSION="0"))
    _, host = run(layout, "up", "core")
    env = app_env(host)
    assert env["LANG"] == "vi_VN.UTF-8" and env["ASSISTANT_WEB_AUTO_SESSION"] == "0"


def test_app_unit_argv_runs_uv_from_the_checkout_without_values(layout):
    """systemd-run starts uv natively from AEVRA_ROOT; values travel only in the EnvironmentFile."""
    _, host = run(layout, "up", "core")
    _, argv, env, text, mode = start_call(host)
    split = argv.index("--")
    options, command = argv[:split], argv[split + 1 :]
    assert options[:5] == [
        "systemd-run",
        "--user",
        "--unit=aevra-app-core.service",
        "--collect",
        "--quiet",
    ]
    for option in (
        f"--working-directory={layout['project']}",
        "--property=Type=exec",
        "--property=Restart=no",
        "--property=KillMode=mixed",
        "--property=TimeoutStopSec=60",
        "--property=UMask=0077",
        f"--property=EnvironmentFile={layout['runtime']}/aevra-app-core.env",
    ):
        assert option in options
    assert command == [
        UV,
        "run",
        "--no-sync",
        "python",
        "-m",
        "apps.cli.main",
        "serve",
        "--port",
        "7090",
    ]
    unset = next(o for o in options if o.startswith("--property=UnsetEnvironment="))
    assert set(unset.split("=", 2)[2].split()) == {"DISPLAY", "SSH_AUTH_SOCK"}
    assert not [o for o in options if o.startswith(("--setenv", "-E", "--pipe"))]
    assert SECRET not in " ".join(argv)
    assert mode == 0o600 and SECRET in text
    # systemd-run talks to the user manager with the guard's minimal environment.
    assert "DATABASE_URL" not in env and env["XDG_RUNTIME_DIR"] == str(
        layout["runtime"]
    )
    assert not list(layout["runtime"].glob("aevra-app-*.env"))


def test_unit_env_file_is_removed_even_when_systemd_run_fails(layout):
    """The secret-bearing EnvironmentFile never outlives the start attempt."""
    host = FakeHost()
    host.systemd_rc = 1
    assert run(layout, "up", "core", host=host)[0] == guard.EXIT_FAILED
    assert not list(layout["runtime"].glob("aevra-app-*.env"))


def test_a_stale_unit_env_file_is_replaced_not_followed(layout, tmp_path):
    """A leftover file or symlink at the EnvironmentFile path is unlinked, never written through."""
    target = tmp_path / "elsewhere"
    target.write_text("keep")
    (layout["runtime"] / "aevra-app-core.env").symlink_to(target)
    assert run(layout, "up", "core")[0] == guard.EXIT_OK
    assert target.read_text() == "keep"


def test_state_directories_are_created_owner_only(layout):
    """The manifest writer refuses group-writable parents, so the guard creates 0700 directories."""
    run(layout, "up", "core")
    for path in (
        layout["state"],
        layout["state"] / "aevra-core-stack/harness",
        layout["state"] / "aevra-core-stack/voice",
        layout["state"] / "aevra-core-stack/attachment-spool",
    ):
        assert path.is_dir() and path.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(
    ("free", "enabled", "reason"),
    [
        (5632, "1", ""),
        (5631, "1", "vram_low"),
        (2000, "1", "vram_low"),
        (16000, "1", ""),
    ],
)
def test_post_llama_vram_decides_voice(layout, caplog, free, enabled, reason):
    """Low VRAM after llama never turns voice off; the log names that dictation has to wait."""
    caplog.set_level(logging.INFO)
    host = FakeHost()
    host.gpu_free = [15800, free]
    code, _ = run(layout, "up", "core", host=host)
    assert code == guard.EXIT_OK
    env = app_env(host)
    assert (env["ASSISTANT_VOICE_ENABLED"], env["ASSISTANT_VOICE_OFF_REASON"]) == (
        enabled,
        "",
    )
    assert "aevra_stack_voice_disabled" not in caplog.text
    assert ("aevra_stack_dictation_waits" in caplog.text) is (reason == "vram_low")
    assert f"voice=on reason={reason or 'none'}" in caplog.text
    assert steps(host)[-1] == ("systemd_run",)


def test_unreadable_gpu_after_llama_starts_without_voice(layout):
    """If VRAM cannot be read after llama, voice stays off rather than risking the ASR gate."""
    host = FakeHost()

    def gpu():
        if any(c[0] == "compose" for c in host.calls):
            raise ValueError("gpu_probe_failed")
        return 16376, 15800

    host.gpu = gpu
    code, _ = run(layout, "up", "core", host=host)
    assert code == guard.EXIT_OK
    env = app_env(host)
    assert (env["ASSISTANT_VOICE_ENABLED"], env["ASSISTANT_VOICE_OFF_REASON"]) == (
        "0",
        "gpu_unknown",
    )


def test_no_voice_skips_the_manifest_and_the_vram_probe(layout):
    """--no-voice never runs the writer and names the operator as the reason."""
    code, host = run(layout, "up", "core", "--no-voice")
    assert code == guard.EXIT_OK
    assert not [c for c in host.calls if c[0] == "manifest"]
    assert [c for c in host.calls if c[0] == "gpu"] == [("gpu",)]
    env = app_env(host)
    assert (env["ASSISTANT_VOICE_ENABLED"], env["ASSISTANT_VOICE_OFF_REASON"]) == (
        "0",
        "operator_disabled",
    )


def mutate_native(layout, host):
    host.native = 1


def mutate_port(port):
    def apply(layout, host):
        host.busy.add(port)

    return apply


def mutate_rows(*rows):
    def apply(layout, host):
        host.rows.extend(Container(*row) for row in rows)

    return apply


def mutate_attr(name, value):
    def apply(layout, host):
        setattr(host, name, value)

    return apply


def mutate_unit(name, unit):
    def apply(layout, host):
        host.units[name] = unit

    return apply


def mutate_file(action):
    def apply(layout, host):
        action(layout)

    return apply


def remove_root(layout):
    shutil.rmtree(layout["project"] / "data/backups" / guard.VOICE_ROOTS[1])


def remove_model(layout):
    for path in guard.Guard(None, None, layout["project"]).model_files("core"):
        path.unlink()


REFUSALS = [
    ("native_core_running", mutate_native),
    ("port_busy", mutate_port(8080)),
    ("port_busy", mutate_port(7090)),
    (
        "other_stack_present",
        mutate_rows(("aevra-llama", "aevra-unrestricted-stack", "running", "healthy")),
    ),
    (
        "other_stack_present",
        mutate_rows(("aevra-app", "aevra-unrestricted-stack", "exited", "none")),
    ),
    (
        "other_stack_present",
        mutate_unit("aevra-app-unrestricted.service", ACTIVE),
    ),
    (
        "stack_already_running",
        mutate_rows(("aevra-app", "aevra-core-stack", "running", "healthy")),
    ),
    ("app_unit_present", mutate_unit("aevra-app-core.service", ACTIVE)),
    (
        "app_unit_present",
        mutate_unit("aevra-app-core.service", Unit("loaded", "inactive")),
    ),
    (
        "app_unit_present",
        mutate_unit("aevra-app-core.service", Unit("not-found", "failed")),
    ),
    ("systemd_user_unavailable", mutate_attr("unit_error", True)),
    ("uv_missing", mutate_attr("uv", None)),
    ("container_name_in_use", mutate_rows(("aevra-llama", "", "exited", "none"))),
    (
        "container_name_in_use",
        mutate_rows(("aevra-app", "local-assistant", "running", "none")),
    ),
    ("image_missing", mutate_attr("missing_images", {guard.IMAGES[0]})),
    ("vram_insufficient", mutate_attr("gpu_free", [guard.VRAM_BEFORE_LLAMA_MIB - 1])),
    ("foreign_gpu_over_budget", mutate_attr("apps", guard.FOREIGN_GPU_MIB + 1)),
    ("gpu_probe_failed", mutate_attr("gpu_error", True)),
    ("memory_insufficient", mutate_attr("mem", guard.MEM_AVAILABLE_KIB - 1)),
    ("memory_probe_failed", mutate_attr("mem_error", True)),
    ("voice_root_missing", mutate_file(remove_root)),
    ("model_missing", mutate_file(remove_model)),
    ("common_env_missing", mutate_file(lambda lay: lay["common"].unlink())),
    ("common_env_permissions", mutate_file(lambda lay: lay["common"].chmod(0o640))),
    (
        "common_env_locked_key",
        mutate_file(
            lambda lay: lay["common"].write_text("AEVRA_PROFILE=unrestricted\n")
        ),
    ),
    (
        "common_env_locked_key",
        mutate_file(lambda lay: lay["common"].write_text("LD_PRELOAD=/x.so\n")),
    ),
    (
        "common_env_locked_key",
        mutate_file(lambda lay: lay["common"].write_text("ASSISTANT_VOICE_MANIFEST\n")),
    ),
    (
        "common_env_locked_key",
        mutate_file(lambda lay: lay["common"].write_text("TMPDIR=/tmp\n")),
    ),
    (
        "common_env_locked_key",
        mutate_file(
            lambda lay: lay["common"].write_text(
                "ASSISTANT_ATTACHMENTS_SPOOL_DIR=/dev/shm/spool\n"
            )
        ),
    ),
    (
        "common_env_invalid",
        mutate_file(lambda lay: lay["common"].write_text("not a valid line\n")),
    ),
    (
        "common_env_invalid",
        mutate_file(lambda lay: lay["common"].write_text("A=1\nA=2\n")),
    ),
    (
        "common_env_invalid_value",
        mutate_file(lambda lay: lay["common"].write_text("DATABASE_URL\n")),
    ),
    (
        "common_env_invalid_value",
        mutate_file(lambda lay: lay["common"].write_text("A=x\x00y\n")),
    ),
    (
        "common_env_quoted_value",
        mutate_file(lambda lay: lay["common"].write_text('DATABASE_URL="x"\n')),
    ),
    (
        "common_env_quoted_value",
        mutate_file(lambda lay: lay["common"].write_text("DATABASE_URL='x'\n")),
    ),
    ("principals_permissions", mutate_file(lambda lay: lay["principals"].chmod(0o644))),
    ("principals_missing", mutate_file(lambda lay: lay["principals"].unlink())),
    (
        "state_dir_permissions",
        mutate_file(
            lambda lay: lay["state"].mkdir(mode=0o777) or lay["state"].chmod(0o777)
        ),
    ),
    (
        "secrets_dir_permissions",
        mutate_file(lambda lay: lay["common"].parent.chmod(0o770)),
    ),
]


@pytest.mark.parametrize(
    ("code", "mutate"), REFUSALS, ids=[f"{i}-{c}" for i, (c, _) in enumerate(REFUSALS)]
)
def test_each_refusal_stops_before_any_change(layout, caplog, code, mutate):
    """Every ADR-201 refusal exits 3 without writing the manifest, compose or a unit."""
    host = FakeHost()
    mutate(layout, host)
    result, _ = run(layout, "up", "core", host=host)
    assert result == guard.EXIT_REFUSED
    assert f"code={code}" in caplog.text
    assert not [c for c in host.calls if c[0] in {"compose", "manifest", "systemd_run"}]
    assert SECRET not in caplog.text


def test_unit_refusals_name_the_unit(layout, caplog):
    """The operator sees which unit blocks the start, and the other stack by name."""
    host = FakeHost()
    host.units["aevra-app-core.service"] = ACTIVE
    host.units["aevra-app-unrestricted.service"] = ACTIVE
    assert run(layout, "preflight", "core", host=host)[0] == guard.EXIT_REFUSED
    assert "code=app_unit_present unit=aevra-app-core.service" in caplog.text
    assert (
        "code=other_stack_present stack=aevra-unrestricted-stack "
        "unit=aevra-app-unrestricted.service"
    ) in caplog.text


def test_an_exited_stack_app_container_does_not_block_a_start(layout):
    """A stopped pre-option-A app container in this stack is an orphan the llama start removes."""
    host = FakeHost()
    host.rows.append(Container("aevra-app", "aevra-core-stack", "exited", "none"))
    assert run(layout, "up", "core", host=host)[0] == guard.EXIT_OK


def test_vram_and_foreign_budget_boundaries_pass(layout):
    """Exactly 14336 MiB free and exactly 1 GiB foreign use are allowed."""
    host = FakeHost()
    host.gpu_free = [guard.VRAM_BEFORE_LLAMA_MIB, 7000]
    host.apps = guard.FOREIGN_GPU_MIB
    host.mem = guard.MEM_AVAILABLE_KIB
    assert run(layout, "up", "core", host=host)[0] == guard.EXIT_OK


def test_all_refusals_are_reported_together(layout, caplog):
    """A busy host lists every reason at once so the operator fixes them in one pass."""
    host = FakeHost()
    host.native = 1
    host.busy = {8080, 7090}
    host.gpu_free = [5800]
    host.apps = 9200
    host.units["aevra-app-core.service"] = ACTIVE
    code, _ = run(layout, "preflight", "core", host=host)
    assert code == guard.EXIT_REFUSED
    for expected in (
        "code=native_core_running",
        "port=8080",
        "port=7090",
        "code=app_unit_present",
        "code=vram_insufficient free_mib=5800",
        "code=foreign_gpu_over_budget",
    ):
        assert expected in caplog.text
    assert not [c for c in host.calls if c[0] in {"compose", "manifest"}]


def test_preflight_on_a_ready_host_changes_nothing(layout, caplog):
    """Preflight reports ready and never writes the manifest, state, containers or units."""
    caplog.set_level(logging.INFO)
    code, host = run(layout, "preflight", "unrestricted")
    assert code == guard.EXIT_OK
    assert "aevra_stack_preflight stack=aevra-unrestricted-stack ready=1" in caplog.text
    assert not [c for c in host.calls if c[0] in {"compose", "manifest", "systemd_run"}]
    assert not layout["state"].exists()


def test_a_failed_manifest_refuses_the_start(layout, caplog):
    """A drifted voice inventory stops the start before any container exists."""
    host = FakeHost()
    host.manifest_code = "voice_source_changed"
    code, _ = run(layout, "up", "core", host=host)
    assert code == guard.EXIT_REFUSED
    assert "code=voice_manifest_failed reason=voice_source_changed" in caplog.text
    assert not composes(host)


def test_llama_start_failure_rolls_back_and_never_starts_the_app(layout, caplog):
    """A llama that never turns healthy is stopped and removed; the app is not started."""
    host = FakeHost()
    host.compose_rc[("up", "aevra-llama")] = 1
    code, _ = run(layout, "up", "core", host=host)
    assert code == guard.EXIT_FAILED
    assert not [c for c in host.calls if c[0] == "systemd_run"]
    assert composes(host)[-2:] == [("stop", "aevra-llama"), ("down", "30")]
    assert "code=llama_start_failed" in caplog.text


def test_systemd_run_failure_stops_llama(layout, caplog):
    """A unit that systemd refuses to start leaves no llama behind and exits 4."""
    host = FakeHost()
    host.systemd_rc = 1
    code, _ = run(layout, "up", "core", host=host)
    assert code == guard.EXIT_FAILED
    assert steps(host)[-3:] == [
        ("systemd_run",),
        ("compose", "stop", "aevra-llama"),
        ("compose", "down", "30"),
    ]
    assert "cause=app_unit_start_failed" in caplog.text


def test_app_health_timeout_stops_the_unit_then_llama(layout, caplog):
    """An app that never answers /healthz is stopped before llama, in the down order."""
    host = FakeHost()
    host.health = [False]
    code, _ = run(layout, "up", "core", host=host)
    assert code == guard.EXIT_FAILED
    assert steps(host)[-5:] == [
        ("systemd_run",),
        ("stop_unit", "aevra-app-core.service"),
        ("unit_logs", "aevra-app-core.service"),
        ("compose", "stop", "aevra-llama"),
        ("compose", "down", "30"),
    ]
    sleeps = [c for c in host.calls if c[0] == "sleep"]
    assert len(sleeps) == guard.APP_HEALTH_SECONDS // guard.APP_HEALTH_INTERVAL
    assert (
        "aevra_stack_rollback stack=aevra-core-stack cause=app_health_timeout"
        in caplog.text
    )


def test_app_that_answers_before_the_deadline_is_accepted(layout):
    """/healthz answering on the poll at the deadline still counts."""
    host = FakeHost()
    polls = guard.APP_HEALTH_SECONDS // guard.APP_HEALTH_INTERVAL
    host.health = [False] * polls + [True]
    assert run(layout, "up", "core", host=host)[0] == guard.EXIT_OK
    assert len([c for c in host.calls if c[0] == "sleep"]) == polls


@pytest.mark.parametrize("state", ["failed", "inactive", "deactivating", "unknown"])
def test_app_unit_that_dies_fails_fast(layout, caplog, state):
    """A unit that exits during start fails at once instead of waiting for the deadline."""
    host = FakeHost()
    host.started_state = state
    code, _ = run(layout, "up", "core", host=host)
    assert code == guard.EXIT_FAILED
    assert not [c for c in host.calls if c[0] in {"health", "sleep"}]
    assert "cause=app_unit_failed" in caplog.text
    assert composes(host)[-2:] == [("stop", "aevra-llama"), ("down", "30")]


def test_healthz_from_an_activating_unit_is_not_enough(layout):
    """Only an active unit's /healthz counts; activating keeps polling until the deadline."""
    host = FakeHost()
    host.started_state = "activating"
    assert run(layout, "up", "core", host=host)[0] == guard.EXIT_FAILED
    assert not [c for c in host.calls if c[0] == "health"]


def test_common_env_changed_after_preflight_fails_after_llama(layout, caplog):
    """A locked key slipped into common.env during the llama wait never reaches the app."""
    host = FakeHost()
    host.on_manifest = lambda: layout["common"].write_text("PATH=/evil\n")
    code, _ = run(layout, "up", "core", host=host)
    assert code == guard.EXIT_FAILED
    assert not [c for c in host.calls if c[0] == "systemd_run"]
    assert "cause=common_env_locked_key" in caplog.text
    assert composes(host)[-2:] == [("stop", "aevra-llama"), ("down", "30")]


def test_interrupt_during_llama_start_rolls_back(layout, caplog):
    """Ctrl-C or SIGTERM while llama loads leaves no half-started stack behind."""
    host = FakeHost()
    host.interrupt_on = ("up", "aevra-llama")
    host.rows.append(Container("aevra-llama", "aevra-core-stack", "created", "none"))
    code, _ = run(layout, "up", "core", host=host)
    assert code == guard.EXIT_INTERRUPTED
    assert composes(host)[-2:] == [("stop", "aevra-llama"), ("down", "30")]
    assert "cause=KeyboardInterrupt" in caplog.text


def test_interrupt_while_waiting_for_the_app_stops_unit_and_llama(layout, caplog):
    """Ctrl-C during the /healthz wait stops the unit, then llama, and exits 130."""
    host = FakeHost()
    host.interrupt_on_health = True
    code, _ = run(layout, "up", "core", host=host)
    assert code == guard.EXIT_INTERRUPTED
    assert steps(host)[-4:] == [
        ("stop_unit", "aevra-app-core.service"),
        ("unit_logs", "aevra-app-core.service"),
        ("compose", "stop", "aevra-llama"),
        ("compose", "down", "30"),
    ]
    assert not list(layout["runtime"].glob("aevra-app-*.env"))


def test_sigterm_handler_uses_the_interrupt_path():
    """SIGTERM is turned into the same cancellation as Ctrl-C."""
    with pytest.raises(KeyboardInterrupt):
        guard.interrupt(15, None)


def running(host, stack="core"):
    """A stack started under option A: llama container plus the native app unit."""
    host.rows = [Container("aevra-llama", guard.STACKS[stack], "running", "healthy")]
    host.units = {guard.unit_name(stack): ACTIVE}
    return host


def legacy(host, stack="aevra-core-stack"):
    """A stack started before option A: llama and app containers, no unit."""
    host.rows = [
        Container("aevra-llama", stack, "running", "healthy"),
        Container("aevra-app", stack, "running", "healthy"),
    ]
    return host


VOICE_LOGS = [
    ("harness_voice_started\nharness_voice_closed\n", "clean"),
    ("harness_voice_started\nharness_voice_shutdown_quarantined\n", "quarantined"),
    ("product_harness_composed\n", "not_started"),
    ("harness_voice_started\n", "unknown"),
    (
        "harness_voice_started\nharness_voice_closed\nharness_voice_started\n",
        "unknown",
    ),
]


@pytest.mark.parametrize(("logs", "state"), VOICE_LOGS)
def test_down_stops_the_app_unit_before_llama_and_reads_voice_events(
    layout, caplog, logs, state
):
    """down stops the unit, reads its journal for voice events, then stops and removes llama."""
    caplog.set_level(logging.INFO)
    host = running(FakeHost())
    host.logs = logs + f"DATABASE_URL={SECRET}\n"
    code, _ = run(layout, "down", "core", host=host)
    assert code == guard.EXIT_OK
    assert steps(host) == [
        ("stop_unit", "aevra-app-core.service"),
        ("unit_logs", "aevra-app-core.service"),
        ("compose", "stop", "aevra-llama"),
        ("compose", "down", "30"),
    ]
    stop = next(c for c in host.calls if c[0] == "stop_unit")
    assert stop[2] == guard.APP_STOP_SECONDS == 60
    down = next(c[2] for c in host.calls if c[0] == "compose" and c[2][0] == "down")
    assert down == ["down", "--remove-orphans", "--timeout", "30"]
    assert f"voice={state}" in caplog.text or f"state={state}" in caplog.text
    assert SECRET not in caplog.text


def test_down_reports_unknown_voice_when_the_journal_is_unreadable(layout, caplog):
    """Without the journal the voice result is unknown and logged as a warning."""
    host = running(FakeHost())
    host.unit_logs_missing = True
    assert run(layout, "down", "core", host=host)[0] == guard.EXIT_OK
    assert "aevra_stack_voice_shutdown stack=aevra-core-stack state=unknown" in (
        caplog.text
    )


@pytest.mark.parametrize(("logs", "state"), VOICE_LOGS[:2])
def test_down_of_a_pre_option_a_stack_stops_the_app_container_first(
    layout, caplog, logs, state
):
    """A stack still running the old app container is stopped app first, then llama and orphans."""
    caplog.set_level(logging.INFO)
    host = legacy(FakeHost())
    host.logs = logs
    code, _ = run(layout, "down", "core", host=host)
    assert code == guard.EXIT_OK
    assert steps(host) == [
        ("stop_container", "aevra-app"),
        ("logs", "aevra-app"),
        ("compose", "stop", "aevra-llama"),
        ("compose", "down", "30"),
    ]
    assert next(c for c in host.calls if c[0] == "stop_container")[2] == 60
    assert f"voice={state}" in caplog.text or f"state={state}" in caplog.text


def test_down_of_an_app_unit_without_llama_stops_the_unit(layout, caplog):
    """A unit left behind without its llama is still stopped; compose is not needed."""
    caplog.set_level(logging.INFO)
    host = FakeHost()
    host.units["aevra-app-core.service"] = Unit("loaded", "failed")
    assert run(layout, "down", "core", host=host)[0] == guard.EXIT_OK
    assert steps(host) == [
        ("stop_unit", "aevra-app-core.service"),
        ("unit_logs", "aevra-app-core.service"),
    ]


def test_down_of_an_absent_stack_does_nothing(layout, caplog):
    """Stopping a stack that is not there is a no-op and never touches the other stack."""
    caplog.set_level(logging.INFO)
    host = running(FakeHost(), "unrestricted")
    code, _ = run(layout, "down", "core", host=host)
    assert code == guard.EXIT_OK
    assert not steps(host)
    assert "state=absent" in caplog.text


def test_down_with_systemd_unavailable_still_stops_llama_and_fails(layout, caplog):
    """If systemctl cannot answer, llama is still stopped and the run exits 4."""
    host = running(FakeHost())
    host.unit_error = True
    code, _ = run(layout, "down", "core", host=host)
    assert code == guard.EXIT_FAILED
    assert steps(host) == [
        ("compose", "stop", "aevra-llama"),
        ("compose", "down", "30"),
    ]
    assert "aevra_stack_app_unit_unknown" in caplog.text
    assert "code=stack_stop_failed" in caplog.text


@pytest.mark.parametrize("attr", ["stop_unit_rc", "stop_container_rc"])
def test_down_failure_is_reported(layout, caplog, attr):
    """A failed app stop still tries the remaining steps and exits 4."""
    host = running(FakeHost()) if attr == "stop_unit_rc" else legacy(FakeHost())
    setattr(host, attr, 1)
    code, _ = run(layout, "down", "core", host=host)
    assert code == guard.EXIT_FAILED
    assert composes(host) == [("stop", "aevra-llama"), ("down", "30")]
    assert "code=stack_stop_failed" in caplog.text


def test_lock_contention_refuses_up_and_down(layout, caplog):
    """A second guard run while one holds the flock is refused before any probe or command."""
    path = layout["runtime"] / "aevra-stack.lock"
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for command in ("up", "down"):
            code, host = run(layout, command, "core")
            assert code == guard.EXIT_REFUSED
            assert host.calls == []
        assert caplog.text.count("code=stack_lock_busy") == 2
    finally:
        os.close(descriptor)
    assert run(layout, "up", "core")[0] == guard.EXIT_OK


def test_lock_is_released_after_each_run(layout):
    """The flock is held only for the duration of one command."""
    assert run(layout, "up", "core", "--no-voice")[0] == guard.EXIT_OK
    descriptor = os.open(layout["runtime"] / "aevra-stack.lock", os.O_RDWR)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(descriptor)


@pytest.mark.parametrize("runtime", [None, "", "relative/run"])
def test_missing_runtime_dir_refuses(layout, caplog, runtime):
    """Without an absolute XDG_RUNTIME_DIR there is no lock, so nothing starts."""
    if runtime is None:
        layout["environ"].pop("XDG_RUNTIME_DIR")
    else:
        layout["environ"]["XDG_RUNTIME_DIR"] = runtime
    code, host = run(layout, "up", "core")
    assert code == guard.EXIT_REFUSED and "code=runtime_dir_missing" in caplog.text
    assert host.calls == []


def test_shared_runtime_dir_refuses(layout, caplog):
    """A runtime directory other users can write cannot hold the lock."""
    layout["runtime"].chmod(0o777)
    code, _ = run(layout, "up", "core")
    assert code == guard.EXIT_REFUSED and "code=runtime_dir_permissions" in caplog.text


def test_lock_file_symlink_is_refused(layout, caplog, tmp_path):
    """The lock is opened without following symlinks."""
    (layout["runtime"] / "aevra-stack.lock").symlink_to(tmp_path / "elsewhere")
    code, _ = run(layout, "up", "core")
    assert code == guard.EXIT_REFUSED and "code=stack_lock_unavailable" in caplog.text


SETTINGS_REFUSALS = [
    ("stack_root_mismatch", {"AEVRA_ROOT": "/"}),
    ("stack_uid_mismatch", {"AEVRA_UID": str(os.getuid() + 1)}),
    ("stack_uid_mismatch", {"AEVRA_GID": str(os.getgid() + 1)}),
    ("stack_env_relative_path", {"AEVRA_STATE_DIR": "state"}),
    ("stack_env_unknown_key", {"AEVRA_PROFILE": "core"}),
    ("stack_env_invalid_value", {"AEVRA_STATE_DIR": "/home/<owner>/state"}),
    ("stack_env_invalid_value", {"AEVRA_STATE_DIR": "/tmp/$HOME"}),
    ("stack_env_invalid_value", {"AEVRA_STATE_DIR": '"/tmp/x"'}),
    ("stack_env_invalid_value", {"AEVRA_WEB_AUTO_SESSION": "yes"}),
    ("stack_env_missing_key", {"AEVRA_PRINCIPALS_FILE": ""}),
]


@pytest.mark.parametrize(("code", "change"), SETTINGS_REFUSALS)
def test_stack_env_validation(layout, caplog, code, change):
    """stack.env must name this checkout and uid with plain absolute values."""
    values = dict(layout["values"], **change)
    write_env(layout["env_file"], values)
    result, host = run(layout, "up", "core")
    assert result == guard.EXIT_REFUSED and f"code={code}" in caplog.text
    assert host.calls == []


@pytest.mark.parametrize(
    "change",
    [
        {"AEVRA_UID": "0"},
        {"AEVRA_GID": "0"},
        {"AEVRA_UID": "00"},
        {"AEVRA_UID": "0", "AEVRA_GID": "0"},
    ],
)
def test_stack_env_naming_root_is_refused(layout, caplog, change):
    """uid or gid 0 in stack.env is refused as root, not as a mismatch, before any command."""
    write_env(layout["env_file"], dict(layout["values"], **change))
    result, host = run(layout, "up", "core")
    assert result == guard.EXIT_REFUSED and "code=stack_uid_root" in caplog.text
    assert "stack_uid_mismatch" not in caplog.text
    assert host.calls == []


def test_running_the_guard_as_root_is_refused(layout, caplog, monkeypatch):
    """A root guard refuses before it reads stack.env, so no root-owned check can pass."""
    monkeypatch.setattr(guard.os, "getuid", lambda: 0)
    for command in (("up", "core"), ("preflight", "core"), ("down", "core")):
        caplog.clear()
        result, host = run(layout, *command)
        assert result == guard.EXIT_REFUSED and "code=stack_uid_root" in caplog.text
        assert host.calls == []


def test_uid_ten_is_not_mistaken_for_root(layout, caplog):
    """Only an all-zero id is root; an id that merely contains 0 is an ordinary mismatch."""
    write_env(layout["env_file"], dict(layout["values"], AEVRA_UID="10"))
    if os.getuid() == 10:
        pytest.skip("the test user is uid 10")
    assert run(layout, "up", "core")[0] == guard.EXIT_REFUSED
    assert "code=stack_uid_mismatch" in caplog.text
    assert "stack_uid_root" not in caplog.text


@pytest.mark.parametrize("key", ["AEVRA_STATE_DIR", "AEVRA_SECRETS_DIR"])
def test_state_and_secrets_must_live_outside_the_repo(layout, caplog, key):
    """Secrets and writable state never sit inside the checkout that is mounted read-only."""
    values = dict(layout["values"], **{key: str(layout["project"] / "data/x")})
    write_env(layout["env_file"], values)
    assert run(layout, "up", "core")[0] == guard.EXIT_REFUSED
    assert f"code=stack_env_path_inside_repo key={key}" in caplog.text


def test_stack_env_file_checks(layout, caplog):
    """A missing, shared-writable or duplicated stack.env is refused."""
    layout["env_file"].chmod(0o666)
    assert run(layout, "up", "core")[0] == guard.EXIT_REFUSED
    assert "code=stack_env_permissions" in caplog.text
    layout["env_file"].write_text("AEVRA_UID=1\nAEVRA_UID=1\n")
    layout["env_file"].chmod(0o600)
    assert run(layout, "up", "core")[0] == guard.EXIT_REFUSED
    assert "code=stack_env_invalid line=2" in caplog.text
    layout["env_file"].unlink()
    assert run(layout, "up", "core")[0] == guard.EXIT_REFUSED
    assert "code=stack_env_missing" in caplog.text


def test_default_env_file_location(tmp_path):
    """AEVRA_STACK_ENV wins, then XDG_CONFIG_HOME, then ~/.config."""
    assert guard.default_env_file({"AEVRA_STACK_ENV": "/x/s.env"}) == Path("/x/s.env")
    assert guard.default_env_file({"XDG_CONFIG_HOME": "/c", "HOME": "/h"}) == Path(
        "/c/aevra/stacks/stack.env"
    )
    assert guard.default_env_file({"HOME": "/h"}) == Path(
        "/h/.config/aevra/stacks/stack.env"
    )


def test_status_needs_no_settings_and_changes_nothing(layout, caplog, tmp_path):
    """status reports the active stack, the app unit, the app port and headroom without stack.env."""
    caplog.set_level(logging.INFO)
    host = running(FakeHost())
    host.busy = {8080, 7090}
    code = guard.main(
        ["--env-file", str(tmp_path / "missing.env"), "status"],
        host=host,
        environ={},
        project=layout["project"],
    )
    assert code == guard.EXIT_OK
    assert (
        "stack=aevra-core-stack containers=aevra-llama:running:healthy "
        "app_unit=aevra-app-core.service:active app_port=7090"
    ) in caplog.text
    assert "app_unit=aevra-app-unrestricted.service:inactive" in caplog.text
    assert "active=aevra-core-stack" in caplog.text and "port_8080=busy" in caplog.text
    assert "port_7090=busy" in caplog.text
    assert not steps(host)


def test_status_counts_an_app_unit_without_llama_as_active(layout, caplog):
    """A unit left running without its llama still shows its stack as active."""
    caplog.set_level(logging.INFO)
    host = FakeHost()
    host.units["aevra-app-unrestricted.service"] = Unit("loaded", "activating")
    assert guard.main(["status"], host=host, environ={}) == guard.EXIT_OK
    assert "active=aevra-unrestricted-stack" in caplog.text


def test_status_flags_two_running_stacks_as_conflict(layout, caplog):
    """Two running projects can only happen by hand; status names it a conflict."""
    caplog.set_level(logging.INFO)
    host = FakeHost()
    host.rows = [Container("x", "aevra-core-stack", "running", "none")]
    host.units["aevra-app-unrestricted.service"] = ACTIVE
    host.gpu_error = True
    host.mem_error = True
    assert guard.main(["status"], host=host, environ={}) == guard.EXIT_OK
    assert "active=conflict" in caplog.text
    assert "gpu=unknown" in caplog.text and "mem=unknown" in caplog.text


def test_status_reports_unknown_unit_state(layout, caplog):
    """Without systemd --user the unit state reads unknown instead of failing status."""
    caplog.set_level(logging.INFO)
    host = FakeHost()
    host.unit_error = True
    assert guard.main(["status"], host=host, environ={}) == guard.EXIT_OK
    assert "app_unit=aevra-app-core.service:unknown" in caplog.text


def test_plain_status_output_is_unchanged_and_prints_nothing_on_stdout(
    layout, caplog, capsys
):
    """Without --json, status writes exactly the two status lines and the host line as before."""
    caplog.set_level(logging.INFO)
    host = running(FakeHost())
    host.rows.append(
        Container("aevra-app", "aevra-unrestricted-stack", "exited", "none")
    )
    host.busy = {7090}
    assert guard.main(["status"], host=host, environ={}) == guard.EXIT_OK
    assert caplog.messages == [
        "aevra_stack_status stack=aevra-core-stack containers=aevra-llama:running:healthy"
        " app_unit=aevra-app-core.service:active app_port=7090",
        "aevra_stack_status stack=aevra-unrestricted-stack containers=aevra-app:exited:none"
        " app_unit=aevra-app-unrestricted.service:inactive app_port=7090",
        "aevra_stack_host active=aevra-core-stack native_core=0 port_8080=free"
        " port_7090=busy gpu_total_mib=16376 gpu_free_mib=15800 mem_available_mib=20480",
    ]
    assert capsys.readouterr().out == ""


def status_json(capsys, host):
    """Run status --json and return the single JSON object it printed on stdout."""
    assert guard.main(["status", "--json"], host=host, environ={}) == guard.EXIT_OK
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and out.endswith("\n")
    return json.loads(out)


def test_status_json_with_no_stack(layout, caplog, capsys):
    """An idle host reads active=none with empty stacks and the full host block."""
    caplog.set_level(logging.INFO)
    data = status_json(capsys, FakeHost())
    assert data == {
        "active": "none",
        "docker": "ok",
        "stacks": {
            "core": {"containers": [], "app_unit": "inactive"},
            "unrestricted": {"containers": [], "app_unit": "inactive"},
        },
        "host": {
            "native_core": 0,
            "port_8080": "free",
            "port_7090": "free",
            "gpu_total_mib": 16376,
            "gpu_free_mib": 15800,
            "mem_available_mib": 20480,
        },
    }
    # The JSON form replaces the log lines; nothing else is printed.
    assert "aevra_stack_status" not in caplog.text
    assert "aevra_stack_host" not in caplog.text


def test_status_json_with_core_running(layout, capsys):
    """A running core stack names its containers, unit state and the busy ports."""
    host = running(FakeHost())
    host.busy = {8080, 7090}
    host.native = 1
    data = status_json(capsys, host)
    assert data["active"] == "core"
    assert data["stacks"]["core"] == {
        "containers": [
            {"name": "aevra-llama", "state": "running", "health": "healthy"}
        ],
        "app_unit": "active",
    }
    assert data["stacks"]["unrestricted"] == {"containers": [], "app_unit": "inactive"}
    assert data["host"]["port_8080"] == data["host"]["port_7090"] == "busy"
    assert data["host"]["native_core"] == 1


def test_status_json_with_two_stacks_is_a_conflict_with_unknown_probes(layout, capsys):
    """Two active stacks read conflict; failed GPU and RAM probes are null, not an error."""
    host = FakeHost()
    host.rows = [Container("aevra-llama", "aevra-core-stack", "running", "none")]
    host.units["aevra-app-unrestricted.service"] = Unit("loaded", "activating")
    host.gpu_error = True
    host.mem_error = True
    data = status_json(capsys, host)
    assert data["active"] == "conflict"
    assert data["stacks"]["unrestricted"]["app_unit"] == "activating"
    assert data["host"]["gpu_total_mib"] is None
    assert data["host"]["gpu_free_mib"] is None
    assert data["host"]["mem_available_mib"] is None


def test_status_json_flag_belongs_to_status_only(layout):
    """--json is a status option; other commands treat it as a usage error."""
    for argv in (["up", "core", "--json"], ["switch", "core", "--json"]):
        assert guard.main(argv, host=FakeHost(), environ={}) == guard.EXIT_USAGE
    assert guard.main(["switch", "both"], host=FakeHost(), environ={}) == (
        guard.EXIT_USAGE
    )
    args = guard.parser().parse_args(["switch", "core", "--no-voice", "--features"])
    assert args.no_voice and args.features
    assert not guard.parser().parse_args(["status"]).json


def changes(host):
    """Commands that change a stack, each with the project or unit it acts on."""
    result = []
    for call in host.calls:
        if call[0] == "compose" and call[2][0] in {"up", "stop", "down"}:
            result.append((call[2][0], call[1]))
        elif call[0] == "stop_unit":
            result.append(("stop_unit", call[1]))
        elif call[0] == "systemd_run":
            unit = next(a for a in call[1] if a.startswith("--unit="))
            result.append(("systemd_run", unit.split("=", 1)[1]))
    return result


CORE, UNRESTRICTED = guard.STACKS["core"], guard.STACKS["unrestricted"]
DOWN_CORE = [
    ("stop_unit", "aevra-app-core.service"),
    ("stop", CORE),
    ("down", CORE),
]
UP_CORE = [("up", CORE), ("systemd_run", "aevra-app-core.service")]
UP_UNRESTRICTED = [
    ("up", UNRESTRICTED),
    ("systemd_run", "aevra-app-unrestricted.service"),
]
ROLLBACK_UNRESTRICTED = [("stop", UNRESTRICTED), ("down", UNRESTRICTED)]


def lock_busy(layout):
    """True when another holder has the stack flock right now."""
    descriptor = os.open(layout["runtime"] / "aevra-stack.lock", os.O_RDWR)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)
    return False


def remove_models(layout, profile):
    for path in guard.Guard(None, None, layout["project"]).model_files(profile):
        path.unlink()


def core_freed_by_down():
    """A running core whose down frees the card, so every later preflight sees the same headroom."""
    host = running(FakeHost())
    host.gpu_free = [15800]
    return host


def idle_card():
    """A fake host whose card stays free across the pre-down and the up's preflight."""
    host = FakeHost()
    host.gpu_free = [15800]
    return host


def fail_llama_for(host, *projects):
    """Make compose up of llama fail only for the given projects."""

    def on_up(project):
        host.compose_rc[("up", "aevra-llama")] = 1 if project in projects else 0

    host.on_up = on_up


def test_switch_to_the_active_healthy_stack_changes_nothing(layout, caplog):
    """The target already serves /healthz with no trace of the other stack: exit 0, no command."""
    caplog.set_level(logging.INFO)
    code, host = run(layout, "switch", "core", host=running(FakeHost()))
    assert code == guard.EXIT_OK
    assert changes(host) == []
    assert ("health",) in host.calls
    assert (
        "aevra_stack_switch from=core to=core state=already_active code=none"
        " restored=n/a"
    ) in caplog.text
    assert not lock_busy(layout)


def test_switch_to_an_active_but_unhealthy_stack_is_not_already_active(layout, caplog):
    """A unit that never answers /healthz over ~6 s is a leftover: downed and started again.

    Before G5 this asserted a refusal with nothing stopped; under the stack lock the stack cannot
    be starting, so the switch now repairs it.
    """
    caplog.set_level(logging.INFO)
    host = core_freed_by_down()
    host.health = [False] * guard.TARGET_HEALTH_PROBES + [True]
    code, _ = run(layout, "switch", "core", "--no-voice", host=host)
    assert code == guard.EXIT_OK
    assert changes(host) == DOWN_CORE + UP_CORE
    first_change = next(i for i, c in enumerate(host.calls) if c[0] == "stop_unit")
    probes = [c for c in host.calls[:first_change] if c[0] in {"health", "sleep"}]
    assert probes == [("health",)] + [
        ("sleep", guard.APP_HEALTH_INTERVAL),
        ("health",),
    ] * (guard.TARGET_HEALTH_PROBES - 1)
    assert "app_unit_present" not in caplog.text
    assert (
        "aevra_stack_switch from=core to=core state=done code=none restored=n/a"
    ) in caplog.text


def test_a_momentarily_busy_target_is_kept_as_already_active(layout, caplog):
    """/healthz fails twice and then answers within the ~6 s window: nothing is restarted."""
    caplog.set_level(logging.INFO)
    host = running(FakeHost())
    host.health = [False, False, True]
    code, _ = run(layout, "switch", "core", host=host)
    assert code == guard.EXIT_OK
    assert changes(host) == []
    assert host.calls.count(("sleep", guard.APP_HEALTH_INTERVAL)) == 2
    assert "state=already_active" in caplog.text


@pytest.mark.parametrize(
    ("rows", "downed"),
    [
        ([Container("aevra-llama", CORE, "exited", "none")], None),
        ([Container("aevra-llama", CORE, "running", "unhealthy")], None),
        ([Container("aevra-llama", CORE, "running", "starting")], None),
        ([], [("stop_unit", "aevra-app-core.service")]),
    ],
    ids=["llama_exited", "llama_unhealthy", "llama_starting", "llama_missing"],
)
def test_an_active_unit_without_a_healthy_llama_is_not_healthy(
    layout, caplog, rows, downed
):
    """llama has restart: "no"; an active unit and /healthz alone do not make the stack healthy."""
    caplog.set_level(logging.INFO)
    host = idle_card()
    host.rows = list(rows)
    host.units = {"aevra-app-core.service": ACTIVE}
    code, _ = run(layout, "switch", "core", "--no-voice", host=host)
    assert code == guard.EXIT_OK
    assert changes(host) == (downed or DOWN_CORE) + UP_CORE
    # The llama row is judged first, so /healthz is only asked by the new up's wait.
    first_change = next(i for i, c in enumerate(host.calls) if c[0] == "stop_unit")
    assert ("health",) not in host.calls[:first_change]
    assert "state=already_active" not in caplog.text
    assert "aevra_stack_switch from=core to=core state=done" in caplog.text


def test_a_llama_without_health_check_counts_as_healthy(layout, caplog):
    """A running llama whose image has no healthcheck reads health=none and is accepted."""
    caplog.set_level(logging.INFO)
    host = running(FakeHost())
    host.rows = [Container("aevra-llama", CORE, "running", "none")]
    code, _ = run(layout, "switch", "core", host=host)
    assert code == guard.EXIT_OK
    assert changes(host) == []
    assert "state=already_active" in caplog.text


def test_a_llama_of_the_target_without_its_unit_is_repaired(layout, caplog):
    """A target llama left running by a killed up has no unit: downed, then started again."""
    caplog.set_level(logging.INFO)
    host = idle_card()
    host.rows = [Container("aevra-llama", CORE, "running", "healthy")]
    code, _ = run(layout, "switch", "core", "--no-voice", host=host)
    assert code == guard.EXIT_OK
    assert changes(host) == [("stop", CORE), ("down", CORE)] + UP_CORE
    assert "aevra_stack_switch from=core to=core state=done" in caplog.text


def test_a_repaired_target_that_fails_again_is_not_restored(layout, caplog):
    """The half-up target was the only stack: its new up fails, and no restore of it is tried."""
    caplog.set_level(logging.INFO)
    host = idle_card()
    host.rows = [Container("aevra-llama", CORE, "running", "healthy")]
    fail_llama_for(host, CORE)
    code, _ = run(layout, "switch", "core", "--no-voice", host=host)
    assert code == guard.EXIT_FAILED
    assert changes(host) == [("stop", CORE), ("down", CORE), ("up", CORE)] + [
        ("stop", CORE),
        ("down", CORE),
    ]
    assert "aevra_stack_restore" not in caplog.text
    assert (
        "aevra_stack_switch from=core to=core state=failed code=llama_start_failed"
        " restored=n/a"
    ) in caplog.text


def test_switch_from_core_to_unrestricted_downs_then_ups_under_one_lock(
    layout, caplog, monkeypatch
):
    """core is stopped app first, then unrestricted starts; the flock is taken once and held."""
    caplog.set_level(logging.INFO)
    entered = []
    real_lock = guard.stack_lock

    @contextlib.contextmanager
    def counted(runtime_dir, *args):
        with real_lock(runtime_dir, *args):
            entered.append(runtime_dir)
            yield

    monkeypatch.setattr(guard, "stack_lock", counted)
    set_common(layout, "ASSISTANT_WEB_SEARCH_ENABLED=1")
    host = running(services_up())
    # The pre-down preflight and the up's preflight both read the card; core's down freed it.
    host.gpu_free = [15800]
    held = []
    real_stop_unit = host.stop_unit

    def stop_unit(name, env, seconds):
        held.append(("down", lock_busy(layout)))
        return real_stop_unit(name, env, seconds)

    host.stop_unit = stop_unit
    host.on_up = lambda project: held.append(("up", lock_busy(layout)))
    code, _ = run(
        layout, "switch", "unrestricted", "--no-voice", "--features", host=host
    )
    assert code == guard.EXIT_OK
    assert entered == [str(layout["runtime"])]
    assert held == [("down", True), ("up", True)]
    assert changes(host) == DOWN_CORE + UP_UNRESTRICTED
    # The flags reach the up: no manifest without voice, and the feature checks ran.
    assert not any(c[0] == "manifest" for c in host.calls)
    assert app_env(host)["ASSISTANT_VOICE_OFF_REASON"] == "operator_disabled"
    assert "aevra_stack_features stack=aevra-unrestricted-stack" in caplog.text
    assert "aevra_stack_down stack=aevra-core-stack state=stopped" in caplog.text
    assert "aevra_stack_up stack=aevra-unrestricted-stack" in caplog.text
    assert (
        "aevra_stack_switch from=core to=unrestricted state=done code=none restored=n/a"
    ) in caplog.text
    assert SECRET not in caplog.text
    assert not lock_busy(layout)


def test_switch_downs_a_leftover_exited_container_of_the_other_stack(layout, caplog):
    """An exited aevra-llama of core would refuse the unrestricted up, so switch downs it first."""
    caplog.set_level(logging.INFO)
    host = idle_card()
    host.rows = [Container("aevra-llama", CORE, "exited", "none")]
    code, _ = run(layout, "switch", "unrestricted", "--no-voice", host=host)
    assert code == guard.EXIT_OK
    assert changes(host) == [("stop", CORE), ("down", CORE)] + UP_UNRESTRICTED
    assert "other_stack_present" not in caplog.text
    assert "aevra_stack_switch from=none to=unrestricted state=done" in caplog.text


def test_switch_downs_a_leftover_unit_of_the_other_stack(layout, caplog):
    """A failed app unit of the other stack is stopped too; it would block the new unit."""
    caplog.set_level(logging.INFO)
    host = idle_card()
    host.units["aevra-app-unrestricted.service"] = Unit("loaded", "failed")
    code, _ = run(layout, "switch", "core", "--no-voice", host=host)
    assert code == guard.EXIT_OK
    assert changes(host) == [("stop_unit", "aevra-app-unrestricted.service")] + UP_CORE
    assert "aevra_stack_switch from=none to=core state=done" in caplog.text


def test_switch_downs_a_failed_unit_of_the_target_itself_before_the_up(layout, caplog):
    """A failed core unit left by an earlier crash would refuse `up core`; switch clears it."""
    caplog.set_level(logging.INFO)
    host = idle_card()
    host.units["aevra-app-core.service"] = Unit("loaded", "failed")
    host.rows = [Container("aevra-llama", CORE, "exited", "none")]
    code, _ = run(layout, "switch", "core", "--no-voice", host=host)
    assert code == guard.EXIT_OK
    assert changes(host) == DOWN_CORE + UP_CORE
    assert "app_unit_present" not in caplog.text
    assert "aevra_stack_switch from=none to=core state=done" in caplog.text


def test_switch_keeps_a_healthy_target_and_only_clears_the_other_leftovers(
    layout, caplog
):
    """core serves /healthz but an exited unrestricted llama remains: down it, keep core."""
    caplog.set_level(logging.INFO)
    host = running(FakeHost())
    host.rows.append(Container("aevra-llama-old", UNRESTRICTED, "exited", "none"))
    code, _ = run(layout, "switch", "core", "--no-voice", host=host)
    assert code == guard.EXIT_OK
    assert changes(host) == [("down", UNRESTRICTED)]
    assert "aevra_stack_switch from=core to=core state=done" in caplog.text


def test_switch_with_nothing_running_only_starts_the_target(layout, caplog):
    """No other stack present: no down at all, just the up."""
    caplog.set_level(logging.INFO)
    code, host = run(layout, "switch", "core", "--no-voice")
    assert code == guard.EXIT_OK
    assert changes(host) == UP_CORE
    assert "aevra_stack_down" not in caplog.text


def test_a_host_refusal_is_reported_before_the_running_stack_stops(layout, caplog):
    """unrestricted's model is missing: refused while core still runs, exit 3, nothing stopped.

    Before G2 core was downed first and restored; this test asserted that order and exit 3.
    """
    caplog.set_level(logging.INFO)
    remove_models(layout, "unrestricted")
    code, host = run(
        layout, "switch", "unrestricted", "--no-voice", host=core_freed_by_down()
    )
    assert code == guard.EXIT_REFUSED
    assert changes(host) == []
    assert "aevra_stack_refused command=switch code=model_missing" in caplog.text
    assert (
        "aevra_stack_switch from=core to=unrestricted state=failed code=model_missing"
        " restored=n/a"
    ) in caplog.text
    assert "aevra_stack_down" not in caplog.text


def test_refused_up_after_the_down_restores_the_previous_stack_and_exits_4(
    layout, caplog
):
    """The card is still short after core went down: core is started again and the exit is 4."""
    caplog.set_level(logging.INFO)
    host = running(FakeHost())
    # Pre-down preflight (core still counted), unrestricted's preflight, then core's restore.
    host.gpu_free = [7000, 7000, 15800]
    code, _ = run(layout, "switch", "unrestricted", "--no-voice", host=host)
    assert code == guard.EXIT_FAILED
    assert changes(host) == DOWN_CORE + UP_CORE
    assert (
        "aevra_stack_refused command=switch code=vram_insufficient free_mib=7000"
        " required_mib=14336"
    ) in caplog.text
    assert (
        "aevra_stack_switch from=core to=unrestricted state=failed"
        " code=vram_insufficient restored=yes"
    ) in caplog.text
    assert "aevra_stack_up stack=aevra-core-stack" in caplog.text
    # The restore used the same flags: no voice manifest for either up.
    assert not any(c[0] == "manifest" for c in host.calls)


def test_failed_up_restores_the_previous_stack_and_exits_4(layout, caplog):
    """unrestricted llama fails after core went down: rollback, then core again, exit 4."""
    caplog.set_level(logging.INFO)
    host = core_freed_by_down()
    fail_llama_for(host, UNRESTRICTED)
    code, _ = run(layout, "switch", "unrestricted", host=host)
    assert code == guard.EXIT_FAILED
    assert changes(host) == (
        DOWN_CORE + [("up", UNRESTRICTED)] + ROLLBACK_UNRESTRICTED + UP_CORE
    )
    assert "aevra_stack_failed command=switch code=llama_start_failed" in caplog.text
    assert (
        "aevra_stack_switch from=core to=unrestricted state=failed"
        " code=llama_start_failed restored=yes"
    ) in caplog.text
    # Voice was asked for, so both ups wrote their manifest.
    assert sum(c[0] == "manifest" for c in host.calls) == 2


def test_a_failing_restore_reports_restored_no_and_keeps_the_up_failure(layout, caplog):
    """When the previous stack cannot start either, the switch says so and still exits 4."""
    caplog.set_level(logging.INFO)
    host = core_freed_by_down()
    fail_llama_for(host, UNRESTRICTED, CORE)
    code, _ = run(layout, "switch", "unrestricted", host=host)
    assert code == guard.EXIT_FAILED
    assert changes(host) == (
        DOWN_CORE
        + [("up", UNRESTRICTED)]
        + ROLLBACK_UNRESTRICTED
        + [("up", CORE), ("stop", CORE), ("down", CORE)]
    )
    assert (
        "aevra_stack_restore_failed stack=aevra-core-stack code=llama_start_failed"
        in caplog.text
    )
    assert (
        "aevra_stack_switch from=core to=unrestricted state=failed"
        " code=llama_start_failed restored=no"
    ) in caplog.text
    assert caplog.text.count("aevra_stack_switch ") == 1


def test_a_refused_restore_reports_restored_no_and_exits_4(layout, caplog):
    """Both ups refused after core went down: every refusal is logged and the exit is 4.

    Before G3 this exited 3 although core had been stopped.
    """
    host = running(FakeHost())
    host.gpu_free = [7000]
    code, _ = run(layout, "switch", "unrestricted", host=host)
    assert code == guard.EXIT_FAILED
    assert changes(host) == DOWN_CORE
    assert (
        "aevra_stack_restore_refused stack=aevra-core-stack code=vram_insufficient"
        in (caplog.text)
    )
    assert "aevra_stack_refused command=switch code=vram_insufficient" in caplog.text
    assert "code=vram_insufficient restored=no" in caplog.text
    assert "aevra_stack_failed" not in caplog.text


def test_a_refusal_after_the_target_itself_was_downed_exits_4(layout, caplog):
    """Only the target's failed unit was stopped, then port 7090 got taken: exit 4, no restore."""
    host = idle_card()
    host.units["aevra-app-core.service"] = Unit("loaded", "failed")
    real_stop_unit = host.stop_unit

    def stop_unit(name, env, seconds):
        host.busy.add(guard.APP_PORT)
        return real_stop_unit(name, env, seconds)

    host.stop_unit = stop_unit
    code, _ = run(layout, "switch", "core", "--no-voice", host=host)
    assert code == guard.EXIT_FAILED
    assert changes(host) == [("stop_unit", "aevra-app-core.service")]
    assert "aevra_stack_refused command=switch code=port_busy port=7090" in caplog.text
    assert (
        "aevra_stack_switch from=none to=core state=failed code=port_busy restored=n/a"
    ) in caplog.text


@pytest.mark.parametrize(
    "rows",
    [[], [Container("aevra-llama", CORE, "exited", "none")]],
    ids=["nothing", "exited_leftover"],
)
def test_without_a_previous_stack_a_failed_switch_restores_nothing(
    layout, caplog, rows
):
    """No stack was active, so a refused up starts nothing else."""
    host = FakeHost()
    host.rows = list(rows)
    remove_models(layout, "unrestricted")
    code, _ = run(layout, "switch", "unrestricted", host=host)
    assert code == guard.EXIT_REFUSED
    assert ("up", CORE) not in changes(host)
    assert not any(c[0] == "systemd_run" for c in host.calls)
    assert (
        "aevra_stack_switch from=none to=unrestricted state=failed code=model_missing"
        " restored=n/a"
    ) in caplog.text


def test_a_failed_down_stops_the_switch_before_any_up(layout, caplog):
    """If the other stack does not stop cleanly, nothing is started and the exit is 4."""
    host = running(FakeHost())
    host.stop_unit_rc = 1
    code, _ = run(layout, "switch", "unrestricted", host=host)
    assert code == guard.EXIT_FAILED
    assert changes(host) == DOWN_CORE
    # core was running and is now half stopped: not restored (it said n/a before G7).
    assert (
        "aevra_stack_switch from=core to=unrestricted state=failed"
        " code=stack_stop_failed restored=no"
    ) in caplog.text
    assert "aevra_stack_failed command=switch code=stack_stop_failed" in caplog.text
    assert "aevra_stack_up" not in caplog.text and "aevra_stack_restore" not in (
        caplog.text
    )


def test_a_failed_down_of_a_leftover_reports_no_restore(layout, caplog):
    """Nothing was running, only a failed unit of the other stack that does not stop: n/a."""
    host = idle_card()
    host.units["aevra-app-unrestricted.service"] = Unit("loaded", "failed")
    host.stop_unit_rc = 1
    code, _ = run(layout, "switch", "core", host=host)
    assert code == guard.EXIT_FAILED
    assert changes(host) == [("stop_unit", "aevra-app-unrestricted.service")]
    assert (
        "aevra_stack_switch from=none to=core state=failed code=stack_stop_failed"
        " restored=n/a"
    ) in caplog.text


def test_a_failed_down_of_the_previous_stack_after_docker_breaks_is_not_restored(
    layout, caplog
):
    """docker stops answering during core's down: exit 4, restored=no, no up is attempted."""
    host = running(FakeHost())
    real = host.containers

    def containers():
        if any(c[0] == "stop_unit" for c in host.calls):
            raise guard.StackFailed("docker_unavailable")
        return real()

    host.containers = containers
    code, _ = run(layout, "switch", "unrestricted", host=host)
    assert code == guard.EXIT_FAILED
    assert not any(c[0] == "systemd_run" for c in host.calls)
    assert "code=docker_unavailable restored=no" in caplog.text


def test_switch_without_systemd_user_refuses_before_any_change(layout, caplog):
    """An unknown unit state could hide a running app; the switch refuses with exit 3."""
    host = running(FakeHost())
    host.unit_error = True
    code, _ = run(layout, "switch", "unrestricted", host=host)
    assert code == guard.EXIT_REFUSED
    assert changes(host) == []
    assert "aevra_stack_refused command=switch code=systemd_user_unavailable" in (
        caplog.text
    )
    assert "state=failed code=systemd_user_unavailable restored=n/a" in caplog.text


def test_an_interrupted_switch_does_not_restore_and_exits_130(layout, caplog):
    """Ctrl-C or SIGTERM during the up rolls the target back and does not restart core.

    core was already stopped, so the switch line says restored=no, never n/a or yes.
    """
    host = core_freed_by_down()
    host.interrupt_on = ("up", "aevra-llama")
    code, _ = run(layout, "switch", "unrestricted", host=host)
    assert code == guard.EXIT_INTERRUPTED
    # The interrupted compose up left no container, so the rollback has nothing to stop.
    assert changes(host) == DOWN_CORE + [("up", UNRESTRICTED)]
    assert "aevra_stack_rollback stack=aevra-unrestricted-stack" in caplog.text
    assert ("up", CORE) not in changes(host)
    assert (
        "aevra_stack_switch from=core to=unrestricted state=failed code=interrupted"
        " restored=no"
    ) in caplog.text
    assert "restored=n/a" not in caplog.text
    assert "aevra_stack_interrupted command=switch" in caplog.text


def test_an_interrupt_during_the_down_of_the_previous_stack_reports_restored_no(
    layout, caplog
):
    """Ctrl-C while core's llama stops: the unit is already gone, so nothing is restored."""
    host = core_freed_by_down()
    host.interrupt_on = ("stop", "aevra-llama")
    code, _ = run(layout, "switch", "unrestricted", "--no-voice", host=host)
    assert code == guard.EXIT_INTERRUPTED
    assert changes(host) == [("stop_unit", "aevra-app-core.service"), ("stop", CORE)]
    assert (
        "aevra_stack_switch from=core to=unrestricted state=failed code=interrupted"
        " restored=no"
    ) in caplog.text


def test_an_interrupt_without_a_previous_stack_reports_restored_n_a(layout, caplog):
    """Only an exited leftover of core was downed; with no previous stack restored stays n/a."""
    host = idle_card()
    host.rows = [Container("aevra-llama", CORE, "exited", "none")]
    host.interrupt_on = ("up", "aevra-llama")
    code, _ = run(layout, "switch", "unrestricted", "--no-voice", host=host)
    assert code == guard.EXIT_INTERRUPTED
    assert changes(host) == [("stop", CORE), ("down", CORE), ("up", UNRESTRICTED)]
    assert (
        "aevra_stack_switch from=none to=unrestricted state=failed code=interrupted"
        " restored=n/a"
    ) in caplog.text


def test_an_interrupt_of_a_repaired_target_reports_restored_n_a(layout, caplog):
    """The previous stack was the target itself: nothing else was stopped, so n/a."""
    host = idle_card()
    host.rows = [Container("aevra-llama", CORE, "running", "healthy")]
    host.interrupt_on = ("up", "aevra-llama")
    code, _ = run(layout, "switch", "core", "--no-voice", host=host)
    assert code == guard.EXIT_INTERRUPTED
    assert (
        "aevra_stack_switch from=core to=core state=failed code=interrupted"
        " restored=n/a"
    ) in caplog.text


def test_switch_is_refused_while_another_run_holds_the_lock(layout, caplog):
    """A busy flock refuses the switch before any probe or command."""
    path = layout["runtime"] / "aevra-stack.lock"
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, host = run(layout, "switch", "unrestricted", host=running(FakeHost()))
        assert code == guard.EXIT_REFUSED
        assert host.calls == []
        assert "aevra_stack_refused command=switch code=stack_lock_busy" in caplog.text
    finally:
        os.close(descriptor)


def remove_unrestricted_models(layout):
    remove_models(layout, "unrestricted")


def remove_unrestricted_root(layout):
    remove_root(layout)


HARD_SWITCH_REFUSALS = [
    ("native_core_running", mutate_native, ()),
    ("image_missing", mutate_attr("missing_images", {guard.IMAGES[0]}), ()),
    ("uv_missing", mutate_attr("uv", None), ()),
    ("gpu_probe_failed", mutate_attr("gpu_error", True), ()),
    ("memory_probe_failed", mutate_attr("mem_error", True), ()),
    ("model_missing", mutate_file(remove_unrestricted_models), ()),
    ("voice_root_missing", mutate_file(remove_unrestricted_root), ()),
    ("common_env_missing", mutate_file(lambda lay: lay["common"].unlink()), ()),
    (
        "container_name_in_use",
        mutate_rows(("aevra-app", "local-assistant", "running", "none")),
        (),
    ),
    (
        "searxng_unavailable",
        lambda layout, host: (
            set_common(layout, "ASSISTANT_WEB_SEARCH_ENABLED=1"),
            host.busy.clear(),
        ),
        ("--features",),
    ),
    (
        "database_unreachable",
        lambda layout, host: (
            set_common(layout, f"DATABASE_URL={GOOD_URL}", "ASSISTANT_FILES_ENABLED=1"),
            host.database_down.add(guard.REVISION_QUERY),
        ),
        ("--features",),
    ),
]


@pytest.mark.parametrize(
    ("code", "mutate", "flags"),
    HARD_SWITCH_REFUSALS,
    ids=[code for code, _, _ in HARD_SWITCH_REFUSALS],
)
def test_host_wide_refusals_stop_the_switch_before_the_running_stack_stops(
    layout, caplog, code, mutate, flags
):
    """A refusal no down can clear is reported while core still runs: exit 3, nothing changed."""
    host = running(services_up())
    host.gpu_free = [15800]
    mutate(layout, host)
    result, _ = run(layout, "switch", "unrestricted", "--no-voice", *flags, host=host)
    assert result == guard.EXIT_REFUSED
    assert changes(host) == []
    assert not any(c[0] in {"manifest", "stop_unit"} for c in host.calls)
    assert f"aevra_stack_refused command=switch code={code}" in caplog.text
    # The refusals the down would clear are not reported as reasons.
    assert "code=other_stack_present" not in caplog.text
    assert (
        f"aevra_stack_switch from=core to=unrestricted state=failed code={code}"
        " restored=n/a"
    ) in caplog.text
    assert SECRET not in caplog.text


@pytest.mark.parametrize(
    ("code", "mutate"),
    [
        (
            "vram_insufficient",
            mutate_attr("gpu_free", [guard.VRAM_BEFORE_LLAMA_MIB - 1]),
        ),
        ("foreign_gpu_over_budget", mutate_attr("apps", guard.FOREIGN_GPU_MIB + 1)),
        ("memory_insufficient", mutate_attr("mem", guard.MEM_AVAILABLE_KIB - 1)),
        ("port_busy", mutate_port(guard.APP_PORT)),
    ],
    ids=["vram", "foreign_gpu", "memory", "port"],
)
def test_resource_refusals_are_hard_when_no_aevra_stack_is_alive(
    layout, caplog, code, mutate
):
    """Only an exited core llama is left, so no down frees the card, RAM or a port: exit 3."""
    host = idle_card()
    host.rows = [Container("aevra-llama", CORE, "exited", "none")]
    mutate(layout, host)
    result, _ = run(layout, "switch", "unrestricted", "--no-voice", host=host)
    assert result == guard.EXIT_REFUSED
    assert changes(host) == []
    assert f"aevra_stack_refused command=switch code={code}" in caplog.text
    assert "restored=n/a" in caplog.text


def frees_on_down(host, **after):
    """Make core's compose down free what the running core held (ports, GPU, RAM)."""
    real = host.compose

    def compose(argv, env):
        if "down" in argv and CORE in argv:
            for name, value in after.items():
                setattr(host, name, value)
        return real(argv, env)

    host.compose = compose
    return host


@pytest.mark.parametrize(
    "held",
    [
        dict(busy={8080, guard.APP_PORT}),
        dict(apps=guard.FOREIGN_GPU_MIB + 9000),
        dict(mem=guard.MEM_AVAILABLE_KIB - 1),
        dict(gpu_free=[guard.VRAM_BEFORE_LLAMA_MIB - 1]),
    ],
    ids=["ports", "foreign_gpu", "memory", "vram"],
)
def test_resources_held_by_the_running_stack_do_not_refuse_the_switch(
    layout, caplog, held
):
    """core itself holds the ports, the card and the RAM: the down frees them and the up passes."""
    caplog.set_level(logging.INFO)
    host = core_freed_by_down()
    free = {name: getattr(host, name) for name in held}
    for name, value in held.items():
        setattr(host, name, value)
    frees_on_down(host, **free)
    code, _ = run(layout, "switch", "unrestricted", "--no-voice", host=host)
    assert code == guard.EXIT_OK
    assert changes(host) == DOWN_CORE + UP_UNRESTRICTED
    assert "aevra_stack_refused" not in caplog.text


PORT_OWNERSHIP = [
    (
        "core_llama_without_unit_and_a_foreign_app_port",
        [("aevra-llama", CORE, "running", "healthy")],
        {},
        {guard.APP_PORT},
        guard.APP_PORT,
    ),
    (
        "core_unit_without_llama_and_a_foreign_llama_port",
        [],
        {"aevra-app-core.service": ACTIVE},
        {8080},
        8080,
    ),
    (
        "exited_core_llama_and_a_foreign_llama_port",
        [("aevra-llama", CORE, "exited", "none")],
        {"aevra-app-core.service": ACTIVE},
        {8080, guard.APP_PORT},
        8080,
    ),
]


@pytest.mark.parametrize(
    ("rows", "units", "busy", "port"),
    [case[1:] for case in PORT_OWNERSHIP],
    ids=[case[0] for case in PORT_OWNERSHIP],
)
def test_a_port_no_alive_aevra_component_holds_refuses_before_any_down(
    layout, caplog, rows, units, busy, port
):
    """A busy Aevra port is clearable only while an alive Aevra component owns it.

    For example aevra-desktop started its own backend on 7090 while only core's llama runs: no
    down frees that port, so the switch is refused while core still runs.
    """
    host = idle_card()
    host.rows = [Container(*row) for row in rows]
    host.units = dict(units)
    host.busy = set(busy)
    code, _ = run(layout, "switch", "unrestricted", "--no-voice", host=host)
    assert code == guard.EXIT_REFUSED
    assert changes(host) == []
    assert f"aevra_stack_refused command=switch code=port_busy port={port}" in (
        caplog.text
    )
    # The port an alive component owns is not reported as a reason.
    assert caplog.text.count("aevra_stack_refused command=switch code=port_busy") == 1
    assert "restored=n/a" in caplog.text


def test_ports_held_by_a_running_legacy_core_do_not_refuse_the_switch(layout, caplog):
    """A pre-option-A core (llama and app containers, no unit) owns 8080 and 7090."""
    caplog.set_level(logging.INFO)
    host = legacy(idle_card())
    host.busy = {8080, guard.APP_PORT}
    frees_on_down(host, busy=set())
    code, _ = run(layout, "switch", "unrestricted", "--no-voice", host=host)
    assert code == guard.EXIT_OK
    assert ("stop_container", "aevra-app", guard.APP_STOP_SECONDS) in host.calls
    assert changes(host)[-2:] == UP_UNRESTRICTED
    assert "aevra_stack_refused" not in caplog.text


def test_ports_held_by_a_fully_running_core_do_not_refuse_the_switch(layout, caplog):
    """core's llama owns 8080 and its alive app unit owns 7090: the down frees both."""
    caplog.set_level(logging.INFO)
    host = core_freed_by_down()
    host.busy = {8080, guard.APP_PORT}
    frees_on_down(host, busy=set())
    code, _ = run(layout, "switch", "unrestricted", "--no-voice", host=host)
    assert code == guard.EXIT_OK
    assert changes(host) == DOWN_CORE + UP_UNRESTRICTED
    assert "aevra_stack_refused" not in caplog.text


LLAMA_ID = "3f" * 32
LYNXX_ID = "9c" * 32
USER_SLICE = "0::/user.slice/user-1000.slice/user@1000.service"


def gpu_layout(host, *, llama=0, asr=0, foreign=0, free=None):
    """Give a running core per-PID GPU use: llama in its container, ASR in the app unit.

    The foreign process runs in a container of another compose project (Lynxx-like).
    """
    host.docker_ids = [(LLAMA_ID, CORE), (LYNXX_ID, "lynxx")]
    host.gpu_procs = []
    if llama:
        host.gpu_procs.append(
            (4100, llama, f"{USER_SLICE}/user.slice/docker-{LLAMA_ID}.scope\n")
        )
    if asr:
        host.gpu_procs.append(
            (4200, asr, f"{USER_SLICE}/app.slice/aevra-app-core.service\n")
        )
    if foreign:
        host.gpu_procs.append(
            (5300, foreign, f"{USER_SLICE}/user.slice/docker-{LYNXX_ID}.scope\n")
        )
    host.apps = llama + asr + foreign
    host.gpu_free = [16376 - host.apps if free is None else free]
    return host


def test_foreign_gpu_use_while_core_runs_refuses_before_any_down(layout, caplog):
    """Lynxx holds 1500 MiB beside core's own 13000: no down frees it, so exit 3."""
    host = gpu_layout(running(FakeHost()), llama=11000, asr=2000, foreign=1500)
    code, _ = run(layout, "switch", "unrestricted", "--no-voice", host=host)
    assert code == guard.EXIT_REFUSED
    assert changes(host) == []
    assert (
        "aevra_stack_refused command=switch code=foreign_gpu_over_budget"
        f" budget_mib={guard.FOREIGN_GPU_MIB} used_mib=1500"
    ) in caplog.text
    # free 1876 plus core's own 13000 is enough for llama; only the foreign use refuses.
    assert "code=vram_insufficient" not in caplog.text
    assert "aevra_stack_gpu_attribution_unavailable" not in caplog.text


def test_too_little_vram_after_the_downs_refuses_before_any_down(layout, caplog):
    """core's 11000 MiB plus 1000 free leaves less than llama needs: exit 3, core keeps running."""
    host = gpu_layout(running(FakeHost()), llama=11000, foreign=900, free=1000)
    code, _ = run(layout, "switch", "unrestricted", "--no-voice", host=host)
    assert code == guard.EXIT_REFUSED
    assert changes(host) == []
    assert (
        "aevra_stack_refused command=switch code=vram_insufficient free_mib=12000"
        f" required_mib={guard.VRAM_BEFORE_LLAMA_MIB}"
    ) in caplog.text
    assert "code=foreign_gpu_over_budget" not in caplog.text


def test_gpu_held_by_core_itself_does_not_refuse_the_switch(layout, caplog):
    """core holds 13000 MiB (llama plus ASR) and a foreign 500 MiB: the down frees enough."""
    caplog.set_level(logging.INFO)
    host = gpu_layout(running(FakeHost()), llama=11000, asr=2000, foreign=500)
    after = gpu_layout(FakeHost(), foreign=500)
    frees_on_down(
        host,
        apps=after.apps,
        gpu_free=after.gpu_free,
        gpu_procs=after.gpu_procs,
        docker_ids=[(LYNXX_ID, "lynxx")],
    )
    code, _ = run(layout, "switch", "unrestricted", "--no-voice", host=host)
    assert code == guard.EXIT_OK
    assert changes(host) == DOWN_CORE + UP_UNRESTRICTED
    assert "aevra_stack_refused" not in caplog.text
    assert "aevra_stack_gpu_attribution_unavailable" not in caplog.text
    # The attribution runs once, before the downs; the up's own preflight does not use it.
    assert host.calls.count(("gpu_processes",)) == 1


@pytest.mark.parametrize(
    "procs",
    [
        [],
        [(4100, 13000, "0::/system.slice/unknown.scope\n")],
        [(4100, 13000, None)],
        # Only the app's ASR is attributed; llama's cgroup is not understood.
        [
            (4200, 2000, f"{USER_SLICE}/app.slice/aevra-app-core.service\n"),
            (4100, 11000, "0::/system.slice/unknown.scope\n"),
        ],
    ],
    ids=["no_processes", "unknown_cgroup", "exited_process", "llama_unattributed"],
)
def test_without_gpu_attribution_the_switch_keeps_the_old_check_and_warns(
    layout, caplog, procs
):
    """No Aevra PID found while core runs: the GPU codes are left to the up, with one warning."""
    caplog.set_level(logging.INFO)
    host = core_freed_by_down()
    host.docker_ids = [(LLAMA_ID, CORE)]
    host.gpu_procs = procs
    host.apps = 14500
    host.gpu_free = [1876]
    frees_on_down(host, apps=600, gpu_free=[15800])
    code, _ = run(layout, "switch", "unrestricted", "--no-voice", host=host)
    assert code == guard.EXIT_OK
    assert changes(host) == DOWN_CORE + UP_UNRESTRICTED
    assert caplog.text.count("aevra_stack_gpu_attribution_unavailable") == 1
    assert "aevra_stack_refused" not in caplog.text


def test_a_failing_attribution_probe_keeps_the_old_check(layout, caplog):
    """docker ps or nvidia-smi failing inside the attribution reads as no attribution."""
    host = core_freed_by_down()

    def broken():
        raise guard.StackFailed("docker_unavailable")

    host.running_container_ids = broken
    host.apps = 14500
    host.gpu_free = [1876]
    frees_on_down(host, apps=600, gpu_free=[15800])
    code, _ = run(layout, "switch", "unrestricted", "--no-voice", host=host)
    assert code == guard.EXIT_OK
    assert caplog.text.count("aevra_stack_gpu_attribution_unavailable") == 1


def test_memory_stays_clearable_while_a_stack_is_alive_with_gpu_attribution(
    layout, caplog
):
    """Low RAM held by a running core is still not a refusal before the downs."""
    host = gpu_layout(running(FakeHost()), llama=11000, asr=2000, foreign=500)
    host.mem = guard.MEM_AVAILABLE_KIB - 1
    frees_on_down(
        host,
        mem=20 * GIB,
        apps=500,
        gpu_free=[15800],
        gpu_procs=[],
        docker_ids=[],
    )
    code, _ = run(layout, "switch", "unrestricted", "--no-voice", host=host)
    assert code == guard.EXIT_OK
    assert "aevra_stack_refused" not in caplog.text


def test_up_and_preflight_never_attribute_gpu_memory(layout, caplog):
    """The attribution belongs to the switch only; up and preflight count every process."""
    host = gpu_layout(FakeHost(), foreign=guard.FOREIGN_GPU_MIB + 1, free=15800)
    host.gpu_procs[0] = (5300, guard.FOREIGN_GPU_MIB + 1, f"{USER_SLICE}/x.service\n")
    code, _ = run(layout, "up", "core", "--no-voice", host=host)
    assert code == guard.EXIT_REFUSED
    assert "code=foreign_gpu_over_budget" in caplog.text
    code, _ = run(layout, "preflight", "core", host=host)
    assert code == guard.EXIT_REFUSED
    assert ("gpu_processes",) not in host.calls


def test_a_switch_that_downs_nothing_runs_the_preflight_once(layout):
    """Without anything to stop the up's own preflight is the only one."""
    code, host = run(layout, "switch", "core", "--no-voice")
    assert code == guard.EXIT_OK
    assert host.calls.count(("gpu",)) == 1


def test_a_switch_that_downs_runs_the_preflight_again_after_the_down(layout):
    """The pre-down check and the up's full preflight both run when something is stopped."""
    code, host = run(
        layout, "switch", "unrestricted", "--no-voice", host=core_freed_by_down()
    )
    assert code == guard.EXIT_OK
    gpu = [i for i, c in enumerate(host.calls) if c == ("gpu",)]
    first_stop = next(i for i, c in enumerate(host.calls) if c[0] == "stop_unit")
    assert len(gpu) == 2 and gpu[0] < first_stop < gpu[1]


def forked_switch(layout, tmp_path, host, signum):
    """Run `switch unrestricted --no-voice` in a child with the real signal handlers.

    The child signals readiness while the unrestricted llama starts (a created container is
    already there); the parent then sends ``signum``. Returns (wait status, log text, changes).
    """
    log = tmp_path / "guard.log"
    result = tmp_path / "changes.json"
    ready_r, ready_w = os.pipe()
    pid = os.fork()
    if pid == 0:
        code = 99
        try:
            os.close(ready_r)
            logging.basicConfig(
                level=logging.INFO,
                format="%(levelname)s %(message)s",
                filename=str(log),
                force=True,
            )
            guard.install_signal_handlers()

            def on_up(project):
                if project == UNRESTRICTED:
                    host.rows.append(
                        Container("aevra-llama", UNRESTRICTED, "created", "none")
                    )
                    os.write(ready_w, b"u")
                    time.sleep(30)

            host.on_up = on_up
            code, _ = run(layout, "switch", "unrestricted", "--no-voice", host=host)
            result.write_text(json.dumps(changes(host)))
        finally:
            os._exit(code)
    os.close(ready_w)
    try:
        assert os.read(ready_r, 1) == b"u"
        os.kill(pid, signum)
    finally:
        os.close(ready_r)
        _, status = os.waitpid(pid, 0)
    done = (
        [tuple(c) for c in json.loads(result.read_text())] if result.exists() else None
    )
    return status, log.read_text() if log.exists() else "", done


@pytest.mark.parametrize(
    "signum", [signal.SIGHUP, signal.SIGTERM], ids=["SIGHUP", "SIGTERM"]
)
def test_a_hangup_or_term_mid_switch_rolls_back_and_exits_130(layout, tmp_path, signum):
    """A closed terminal (SIGHUP) or SIGTERM during the up takes the interrupt path, not death."""
    status, log, done = forked_switch(layout, tmp_path, core_freed_by_down(), signum)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == guard.EXIT_INTERRUPTED
    assert (
        "aevra_stack_rollback stack=aevra-unrestricted-stack cause=KeyboardInterrupt"
        in log
    )
    assert (
        "aevra_stack_switch from=core to=unrestricted state=failed code=interrupted"
        " restored=no"
    ) in log
    assert "aevra_stack_interrupted command=switch" in log
    assert done == DOWN_CORE + [("up", UNRESTRICTED)] + ROLLBACK_UNRESTRICTED


def test_install_signal_handlers_routes_term_and_hup_to_the_interrupt():
    """Both cancellation signals get the handler; SIGINT keeps Python's KeyboardInterrupt."""
    saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)}
    try:
        guard.install_signal_handlers()
        assert all(signal.getsignal(s) is guard.interrupt for s in saved)
    finally:
        for signum, handler in saved.items():
            signal.signal(signum, handler)


def test_a_second_signal_during_the_rollback_waits_until_llama_is_down(
    layout, tmp_path
):
    """SIGTERM starts the rollback; a SIGHUP while llama stops is held until it is removed."""
    host = core_freed_by_down()
    real = host.compose

    def compose(argv, env):
        if "stop" in argv and UNRESTRICTED in argv:
            os.kill(os.getpid(), signal.SIGHUP)
        return real(argv, env)

    host.compose = compose
    status, log, done = forked_switch(layout, tmp_path, host, signal.SIGTERM)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == guard.EXIT_INTERRUPTED
    assert done == DOWN_CORE + [("up", UNRESTRICTED)] + ROLLBACK_UNRESTRICTED
    assert "aevra_stack_rollback_failed" not in log
    assert "state=failed code=interrupted" in log


def test_the_rollback_runs_with_the_cancel_signals_blocked(layout, caplog):
    """Every rollback command runs with SIGINT, SIGTERM and SIGHUP blocked; the mask is restored."""
    host = FakeHost()
    host.interrupt_on = ("up", "aevra-llama")
    host.rows.append(Container("aevra-llama", CORE, "created", "none"))
    seen = []
    real_compose = host.compose

    def compose(argv, env):
        if "up" not in argv:
            blocked = signal.pthread_sigmask(signal.SIG_BLOCK, [])
            seen.append(guard.DEFERRED_SIGNALS <= blocked)
            if not seen[-1]:
                raise KeyboardInterrupt
        return real_compose(argv, env)

    host.compose = compose
    before = signal.pthread_sigmask(signal.SIG_BLOCK, [])
    code, _ = run(layout, "up", "core", host=host)
    assert signal.pthread_sigmask(signal.SIG_BLOCK, []) == before
    assert code == guard.EXIT_INTERRUPTED
    assert seen == [True, True]
    assert composes(host)[-2:] == [("stop", "aevra-llama"), ("down", "30")]


def test_a_signal_pending_after_a_failed_up_rollback_still_interrupts(layout, caplog):
    """A SIGINT raised while the rollback of a failed start runs is delivered once it ends."""
    host = FakeHost()
    host.systemd_rc = 1
    real_compose = host.compose

    def compose(argv, env):
        if "stop" in argv:
            signal.raise_signal(signal.SIGINT)
        return real_compose(argv, env)

    host.compose = compose
    code, _ = run(layout, "up", "core", host=host)
    assert code == guard.EXIT_INTERRUPTED
    assert composes(host)[-2:] == [("stop", "aevra-llama"), ("down", "30")]
    assert "cause=app_unit_start_failed" in caplog.text
    assert "aevra_stack_rollback_failed" not in caplog.text


def docker_down(error=None):
    """A fake host whose docker ps fails the way Host.containers reports it."""
    host = FakeHost()

    def containers():
        host.calls.append(("containers",))
        raise error or guard.StackFailed("docker_unavailable")

    host.containers = containers
    return host


@pytest.mark.parametrize(
    "error",
    [None, OSError("docker"), subprocess.TimeoutExpired("docker", 60)],
    ids=["exit_code", "missing", "timeout"],
)
def test_status_json_without_docker_still_prints_one_object(layout, capsys, error):
    """docker unavailable: containers are null, units still read, active from units, exit 0."""
    host = docker_down(error)
    host.units["aevra-app-core.service"] = ACTIVE
    data = status_json(capsys, host)
    assert data["docker"] == "unavailable"
    assert data["active"] == "core"
    assert data["stacks"] == {
        "core": {"containers": None, "app_unit": "active"},
        "unrestricted": {"containers": None, "app_unit": "inactive"},
    }
    assert data["host"]["gpu_free_mib"] == 15800


def test_status_json_without_docker_and_no_unit_reads_none(layout, capsys):
    """Without docker and with both units inactive the active stack reads none."""
    data = status_json(capsys, docker_down())
    assert (data["active"], data["docker"]) == ("none", "unavailable")


def test_status_json_reports_docker_ok_with_docker(layout, capsys):
    """The docker field is "ok" whenever docker ps answered."""
    assert status_json(capsys, running(FakeHost()))["docker"] == "ok"


def test_plain_status_without_docker_logs_what_it_can_and_exits_4(
    layout, caplog, capsys
):
    """Plain status logs units and headroom with containers=unknown, then fails with exit 4."""
    caplog.set_level(logging.INFO)
    host = docker_down()
    host.units["aevra-app-unrestricted.service"] = ACTIVE
    assert guard.main(["status"], host=host, environ={}) == guard.EXIT_FAILED
    assert (
        "aevra_stack_status stack=aevra-unrestricted-stack containers=unknown"
        " app_unit=aevra-app-unrestricted.service:active app_port=7090"
    ) in caplog.text
    assert "active=aevra-unrestricted-stack" in caplog.text
    assert "docker=unavailable" in caplog.text
    assert "aevra_stack_failed command=status code=docker_unavailable" in caplog.text
    assert capsys.readouterr().out == ""


def test_config_validates_quietly(layout):
    """config never prints the resolved file, which would contain common.env values."""
    code, host = run(layout, "config", "core")
    assert code == guard.EXIT_OK
    assert composes(host) == [("config", "--quiet")]
    host = FakeHost()
    host.compose_rc[("config", "--quiet")] = 1
    assert run(layout, "config", "core", host=host)[0] == guard.EXIT_FAILED


def test_usage_errors_exit_2(layout):
    """Unknown stacks or commands are usage errors."""
    assert guard.main(["up", "both"], host=FakeHost(), environ={}) == guard.EXIT_USAGE
    assert (
        guard.main(["restart", "core"], host=FakeHost(), environ={}) == guard.EXIT_USAGE
    )
    assert guard.main([], host=FakeHost(), environ={}) == guard.EXIT_USAGE
    assert guard.main(["--help"], host=FakeHost(), environ={}) == guard.EXIT_OK


def test_command_timeout_is_a_failure(layout, caplog):
    """A docker command that hangs past its timeout fails the run with a finite code."""
    host = FakeHost()

    def containers():
        raise subprocess.TimeoutExpired("docker", 60)

    host.containers = containers
    assert run(layout, "up", "core", host=host)[0] == guard.EXIT_FAILED
    assert "code=command_timeout" in caplog.text


@pytest.mark.parametrize(
    ("text", "expected"),
    [("16376, 5877\n", (16376, 5877)), ("16376,15800", (16376, 15800))],
)
def test_parse_gpu(text, expected):
    assert guard.parse_gpu(text) == expected


@pytest.mark.parametrize(
    "text", ["", "16376, [N/A]\n", "1, 2\n3, 4\n", "16376\n", "a, b, c\n"]
)
def test_parse_gpu_refuses_odd_output(text):
    with pytest.raises(ValueError):
        guard.parse_gpu(text)


def test_parse_gpu_apps():
    assert guard.parse_gpu_apps("") == 0
    assert guard.parse_gpu_apps("276423, 213\n288971, 46\n") == 259
    for text in ("1, [N/A]\n", "1\n"):
        with pytest.raises(ValueError):
            guard.parse_gpu_apps(text)


def test_parse_gpu_processes():
    assert guard.parse_gpu_processes("") == []
    assert guard.parse_gpu_processes("276423, 213\n288971, 46\n") == [
        (276423, 213),
        (288971, 46),
    ]
    for text in ("1, 2, 3\n", "x, 4\n", "5, [N/A]\n"):
        with pytest.raises(ValueError):
            guard.parse_gpu_processes(text)


@pytest.mark.parametrize(
    ("cgroup", "owned"),
    [
        (f"{USER_SLICE}/app.slice/aevra-app-core.service\n", True),
        (f"{USER_SLICE}/app.slice/aevra-app-unrestricted.service/sub\n", True),
        (f"{USER_SLICE}/user.slice/docker-{LLAMA_ID}.scope\n", True),
        (f"12:memory:/docker/{LLAMA_ID}\n0::/\n", True),
        (f"{USER_SLICE}/user.slice/docker-{LYNXX_ID}.scope\n", False),
        (f"{USER_SLICE}/app.slice/aevra-app-core.service.bak\n", False),
        (f"{USER_SLICE}/app.slice/not-aevra-app-core.service\n", False),
        ("garbage\n", False),
        ("", False),
    ],
)
def test_aevra_cgroup_matches_whole_unit_components_and_full_ids(cgroup, owned):
    units = {guard.unit_name(name) for name in guard.STACKS}
    assert guard.aevra_cgroup(cgroup, units, {LLAMA_ID}) is owned


def test_aevra_gpu_mib_ignores_short_ids_and_other_projects(layout):
    """An empty or short id would match every cgroup, so only full 64-hex ids count."""
    host = FakeHost()
    host.docker_ids = [("", CORE), ("3f3f", CORE), (LYNXX_ID, "lynxx")]
    host.gpu_procs = [(5300, 1500, f"{USER_SLICE}/user.slice/docker-{LYNXX_ID}.scope")]
    settings = guard.load_settings(layout["env_file"], layout["project"])
    assert guard.Guard(settings, host, layout["project"]).aevra_gpu_mib() is None
    host.docker_ids.append((LLAMA_ID, UNRESTRICTED))
    host.gpu_procs.append((4100, 9000, f"{USER_SLICE}/docker-{LLAMA_ID}.scope"))
    assert guard.Guard(settings, host, layout["project"]).aevra_gpu_mib() == 9000


def test_host_gpu_processes_reads_each_pids_cgroup(tmp_path):
    """Per-PID use comes from one nvidia-smi query; a PID gone from /proc reads as None."""
    (tmp_path / "4100").mkdir()
    (tmp_path / "4100" / "cgroup").write_text("0::/a/aevra-app-core.service\n")
    host = ScriptedHost(subprocess.CompletedProcess([], 0, "4100, 900\n4200, 50\n", ""))
    host.proc = tmp_path
    assert host.gpu_processes() == [
        (4100, 900, "0::/a/aevra-app-core.service\n"),
        (4200, 50, None),
    ]
    assert host.argv == [
        "nvidia-smi",
        "--query-compute-apps=pid,used_memory",
        "--format=csv,noheader,nounits",
    ]
    failed = ScriptedHost(subprocess.CompletedProcess([], 9, "", "no driver"))
    with pytest.raises(ValueError):
        failed.gpu_processes()


def test_host_running_container_ids_reads_full_ids_and_projects():
    out = f"{LLAMA_ID}\taevra-core-stack\n{LYNXX_ID}\t\ngarbage\n"
    host = ScriptedHost(subprocess.CompletedProcess([], 0, out, ""))
    assert host.running_container_ids() == [
        (LLAMA_ID, "aevra-core-stack"),
        (LYNXX_ID, ""),
    ]
    assert "--no-trunc" in host.argv and "--all" not in host.argv
    failed = ScriptedHost(subprocess.CompletedProcess([], 1, "", "denied"))
    with pytest.raises(guard.StackFailed):
        failed.running_container_ids()


def test_parse_meminfo():
    assert guard.parse_meminfo("MemTotal: 1 kB\nMemAvailable:  2048 kB\n") == 2048
    with pytest.raises(ValueError):
        guard.parse_meminfo("MemTotal: 1 kB\n")


@pytest.mark.parametrize(
    ("status", "health"),
    [
        ("Up 2 minutes (healthy)", "healthy"),
        ("Up 5 seconds (health: starting)", "starting"),
        ("Up 1 hour (unhealthy)", "unhealthy"),
        ("Exited (0) 3 hours ago", "none"),
    ],
)
def test_parse_health(status, health):
    assert guard.parse_health(status) == health


def test_host_port_probe_detects_a_listener():
    """The probe binds loopback; it never connects to the holder."""
    holder = __import__("socket").socket()
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    port = holder.getsockname()[1]
    try:
        assert guard.Host().port_free(port) is False
    finally:
        holder.close()
    assert guard.Host().port_free(port) is True


def test_host_port_probe_ignores_time_wait_after_down():
    """A TIME_WAIT on the port, as a stack leaves after down, is not a busy port."""
    socket = __import__("socket")
    holder = socket.socket()
    holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    port = holder.getsockname()[1]
    client = socket.create_connection(("127.0.0.1", port))
    served, _ = holder.accept()
    # The server side closes first, so its end of the connection on `port` enters TIME_WAIT.
    served.close()
    client.recv(1)
    client.close()
    holder.close()
    plain = socket.socket()
    try:
        with pytest.raises(OSError):
            plain.bind(("127.0.0.1", port))
    finally:
        plain.close()
    assert guard.Host().port_free(port) is True


def test_host_port_probe_sets_reuseaddr_before_bind(monkeypatch):
    """Every probe socket gets SO_REUSEADDR before bind; a listener still reads as busy."""
    import socket as real

    events = []

    class Probe:
        def __init__(self, family, kind):
            self.family = family

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def setsockopt(self, level, option, value):
            events.append(("opt", self.family, level, option, value))

        def bind(self, address):
            events.append(("bind", self.family))
            if self.family == real.AF_INET6:
                raise OSError(guard.errno.EADDRINUSE, "in use")

    monkeypatch.setattr(guard.socket, "socket", Probe)
    assert guard.Host().port_free(8080) is False
    assert events == [
        ("opt", real.AF_INET, real.SOL_SOCKET, real.SO_REUSEADDR, 1),
        ("bind", real.AF_INET),
        ("opt", real.AF_INET6, real.SOL_SOCKET, real.SO_REUSEADDR, 1),
        ("bind", real.AF_INET6),
    ]


def test_host_port_probe_detects_a_reuseaddr_listener():
    """A listener that set SO_REUSEADDR itself, as uvicorn and llama do, still blocks the probe."""
    socket = __import__("socket")
    holder = socket.socket()
    holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    try:
        assert guard.Host().port_free(holder.getsockname()[1]) is False
    finally:
        holder.close()


def test_host_counts_only_native_llama_servers(tmp_path):
    """llama-server inside a container cgroup is not native CORE."""
    for pid, comm, cgroup in (
        ("10", "llama-server", "0::/user.slice/user-1000.slice/session-2.scope\n"),
        ("11", "llama-server", "0::/system.slice/docker-abc.scope\n"),
        ("12", "python3", "0::/user.slice\n"),
        ("13", "llama-server", "0::/system.slice/containerd.service/kubepods\n"),
    ):
        (tmp_path / pid).mkdir()
        (tmp_path / pid / "comm").write_text(comm + "\n")
        (tmp_path / pid / "cgroup").write_text(cgroup)
    (tmp_path / "14").mkdir()
    (tmp_path / "14" / "comm").write_text("llama-server\n")
    assert guard.Host(proc=tmp_path).native_llama() == 1


class ScriptedHost(guard.Host):
    """A real Host whose subprocess results are scripted."""

    def __init__(self, result):
        super().__init__()
        self.result = result
        self.argv = None

    def run(self, argv, **kwargs):
        self.argv, self.kwargs = argv, kwargs
        return self.result


@pytest.mark.parametrize(
    ("rc", "stderr", "expected"),
    [
        (0, "INFO voice_manifest_written purpose=x", None),
        (
            2,
            "ERROR voice_manifest_refused code=voice_source_changed\n",
            "voice_source_changed",
        ),
        (2, "Traceback: boom", "voice_manifest_failed"),
        (2, "ERROR voice_manifest_refused code=DROP TABLE", "voice_manifest_failed"),
    ],
)
def test_manifest_writer_result_codes(tmp_path, rc, stderr, expected):
    """Only a finite voice_* code from the writer is passed on."""
    host = ScriptedHost(subprocess.CompletedProcess([], rc, "", stderr))
    assert (
        host.write_manifest(tmp_path, tmp_path / "m.json", {"PATH": "/usr/bin"})
        == expected
    )
    assert host.argv[1:] == [
        str(tmp_path / "scripts/voice_manifest.py"),
        "--purpose",
        "product",
        "--output",
        str(tmp_path / "m.json"),
    ]
    assert host.kwargs["cwd"] == tmp_path


def test_host_parses_docker_ps_rows():
    """docker ps rows map to containers with their compose project and health."""
    out = (
        "aevra-app\taevra-core-stack\trunning\tUp 3 minutes (healthy)\n"
        "other\t\texited\tExited (0) 1 day ago\n"
        "garbage line\n"
    )
    host = ScriptedHost(subprocess.CompletedProcess([], 0, out, ""))
    assert host.containers() == [
        Container("aevra-app", "aevra-core-stack", "running", "healthy"),
        Container("other", "", "exited", "none"),
    ]
    failed = ScriptedHost(subprocess.CompletedProcess([], 1, "", "denied"))
    with pytest.raises(guard.StackFailed):
        failed.containers()


def test_wrapper_runs_the_guard_with_the_repo_venv():
    """stacks/bin/aevra-stack is executable and forwards arguments."""
    wrapper = ROOT / "stacks/bin/aevra-stack"
    assert os.access(wrapper, os.X_OK)
    if not (ROOT / ".venv/bin/python").exists():
        pytest.skip("repo venv not present")
    result = subprocess.run(
        [str(wrapper), "--help"], capture_output=True, text=True, timeout=60
    )
    assert (
        result.returncode == 0 and "up" in result.stdout and "status" in result.stdout
    )
    result = subprocess.run(
        [str(wrapper), "up", "both"], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 2


def test_a_failed_rollback_keeps_the_original_failure(layout, caplog):
    """If docker breaks during rollback the start still reports why it failed and exits 4."""
    host = FakeHost()
    host.systemd_rc = 1
    real = host.containers

    def containers():
        if any(c[0] == "systemd_run" for c in host.calls):
            raise guard.StackFailed("docker_unavailable")
        return real()

    host.containers = containers
    code, _ = run(layout, "up", "core", host=host)
    assert code == guard.EXIT_FAILED
    assert "aevra_stack_rollback_failed stack=aevra-core-stack" in caplog.text
    assert "code=app_unit_start_failed" in caplog.text


@pytest.mark.parametrize(
    "value",
    [
        "",
        "plain",
        "x$y\\z #c",
        "q\"'r$s\\t",
        "post$gres://u:p'w\\d@h/db?a=1&b=2",
        "`cmd` and $(cmd) and ${HOME}",
        " leading and trailing ",
        "Tiếng Việt",
    ],
)
def test_env_line_round_trips_through_systemd_quoting(value):
    """Every value reaches the app byte for byte: no expansion, no escapes lost."""
    assert systemd_env_file(guard.env_line("KEY", value)) == {"KEY": value}


@pytest.mark.parametrize(
    ("key", "value"),
    [("KEY", "a\nb"), ("KEY", "a\x00"), ("KEY", "a\x7f"), ("1KEY", "x"), ("K-Y", "x")],
)
def test_env_line_refuses_values_systemd_would_split(key, value):
    with pytest.raises(ValueError):
        guard.env_line(key, value)


def test_common_env_values_reach_the_app_literally(layout):
    """A secret with $, quotes and backslashes arrives unchanged; it never appears in argv or logs."""
    tricky = "post$gres://u:p'w\\d@h/db?x=${HOME}"
    layout["common"].write_text(f"export DATABASE_URL={tricky}\nEMPTY_FLAG=\n")
    code, host = run(layout, "up", "core")
    assert code == guard.EXIT_OK
    env = app_env(host)
    assert env["DATABASE_URL"] == tricky and env["EMPTY_FLAG"] == ""
    assert tricky not in " ".join(start_call(host)[1])


def test_read_common_env_reports_every_bad_key_without_values(tmp_path, caplog):
    """All bad keys are listed together by name; no value is ever part of a refusal."""
    path = tmp_path / "common.env"
    path.write_text(f"PATH=/x\nGOOD=1\nQUOTED='{SECRET}'\nBARE\n")
    with pytest.raises(guard.StackRefused) as error:
        guard.read_common_env(path)
    lines = [r.line() for r in error.value.refusals]
    assert lines == [
        "code=common_env_invalid_value key=BARE",
        "code=common_env_locked_key key=PATH",
        "code=common_env_quoted_value key=QUOTED",
    ]
    assert SECRET not in " ".join(lines)


def test_unit_name_and_presence():
    """A loaded unit file or any non-inactive state blocks a transient unit of the same name."""
    assert guard.unit_name("core") == "aevra-app-core.service"
    assert not Unit("not-found", "inactive").present
    assert Unit("loaded", "inactive").present
    assert Unit("not-found", "failed").present
    assert not Unit("unknown", "inactive").known
    assert not Unit("loaded", "unknown").known


class SequenceHost(guard.Host):
    """A real Host whose subprocess results come from a script, one per call."""

    def __init__(self, *results):
        super().__init__()
        self.results = list(results)
        self.argvs = []

    def run(self, argv, **kwargs):
        self.argvs.append((argv, kwargs))
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return subprocess.CompletedProcess(argv, *result)


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        (((0, "loaded\n", ""), (0, "active\n", "")), Unit("loaded", "active")),
        (
            ((0, "not-found\n", ""), (4, "inactive\n", "")),
            Unit("not-found", "inactive"),
        ),
        (((0, "loaded\n", ""), (3, "failed\n", "")), Unit("loaded", "failed")),
        (
            ((1, "", "Failed to connect to bus"), (1, "", "")),
            Unit("unknown", "unknown"),
        ),
        (((0, "loaded\n", ""), (0, "weird state\n", "")), Unit("loaded", "unknown")),
        (((0, "$(x)\n", ""), (0, "active\n", "")), Unit("unknown", "active")),
        ((FileNotFoundError("systemctl"),), Unit("unknown", "unknown")),
    ],
)
def test_host_unit_state(results, expected):
    """LoadState and is-active map to a finite state; anything odd is unknown."""
    host = SequenceHost(*results)
    assert host.unit("aevra-app-core.service") == expected
    argv = host.argvs[0][0]
    assert argv == [
        "systemctl",
        "--user",
        "show",
        "--property=LoadState",
        "--value",
        "aevra-app-core.service",
    ]
    if len(host.argvs) > 1:
        assert host.argvs[1][0] == [
            "systemctl",
            "--user",
            "is-active",
            "aevra-app-core.service",
        ]


def test_host_manager_env_names_keeps_names_only():
    """Only valid names are kept; values are dropped and a failure stops the start."""
    host = SequenceHost(
        (0, f"A=1\nB=x=y\nC={SECRET}\nbad line\n1X=2\n_=/usr/bin/env\n", "")
    )
    assert host.manager_env_names({}) == {"A", "B", "C", "_"}
    with pytest.raises(guard.StackFailed):
        SequenceHost((1, "", "no bus")).manager_env_names({})


def test_host_stop_unit_resets_a_failed_unit():
    """stop is followed by reset-failed so the name is free for the next start."""
    host = SequenceHost((0, "", ""), (1, "", "not failed"))
    assert host.stop_unit("aevra-app-core.service", {"PATH": "/usr/bin"}, 60) == 0
    assert [a[0] for a in host.argvs] == [
        ["systemctl", "--user", "stop", "aevra-app-core.service"],
        ["systemctl", "--user", "reset-failed", "aevra-app-core.service"],
    ]
    assert host.argvs[0][1]["timeout"] == 120


def test_host_unit_logs_reads_the_latest_invocation():
    """The journal of the latest invocation only; an unreadable journal is None."""
    host = SequenceHost((0, "harness_voice_started\n", ""))
    assert host.unit_logs("aevra-app-core.service", {}) == "harness_voice_started\n"
    argv = host.argvs[0][0]
    assert argv[:3] == ["journalctl", "--user", "--unit=aevra-app-core.service"]
    assert "-I" in argv and "--no-pager" in argv
    assert SequenceHost((1, "", "")).unit_logs("x.service", {}) is None


def test_host_stop_container_uses_docker_stop_with_the_grace_period():
    host = SequenceHost((0, "", ""))
    assert host.stop_container("aevra-app", 60) == 0
    assert host.argvs[0][0] == ["docker", "stop", "--time", "60", "aevra-app"]


def test_host_systemd_run_returns_the_exit_code():
    host = SequenceHost((1, "", "Unit aevra-app-core.service was already loaded"))
    assert host.systemd_run(["systemd-run", "--user"], {"PATH": "/usr/bin"}) == 1


@pytest.mark.parametrize(("status", "healthy"), [(200, True), (503, False)])
def test_host_app_healthy_reads_the_status(status, healthy, monkeypatch):
    """Only 200 from /healthz is healthy; a proxy in the environment is never used."""
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    paths = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            self.send_response(status)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    try:
        assert guard.Host().app_healthy(server.server_address[1]) is healthy
    finally:
        thread.join(5)
        server.server_close()
    assert paths == ["/healthz"]


def test_host_app_healthy_is_false_when_nothing_listens():
    probe = __import__("socket").socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    assert guard.Host().app_healthy(port) is False


def test_host_which_uses_the_given_path(tmp_path):
    tool = tmp_path / "uv"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    assert guard.Host().which("uv", str(tmp_path)) == str(tool)
    assert guard.Host().which("uv", str(tmp_path / "none")) is None


def test_a_caller_variable_with_a_control_byte_fails_after_llama(layout, caplog):
    """A PATH that systemd would split is never written; llama is rolled back and the run exits 4."""
    layout["environ"]["PATH"] = "/usr/bin\nEVIL=1"
    host = FakeHost()
    code, _ = run(layout, "up", "core", host=host)
    assert code == guard.EXIT_FAILED
    assert not [c for c in host.calls if c[0] == "systemd_run"]
    assert "cause=unit_env_invalid" in caplog.text
    assert composes(host)[-2:] == [("stop", "aevra-llama"), ("down", "30")]
    assert not list(layout["runtime"].glob("aevra-app-*.env"))


def test_an_unwritable_runtime_dir_fails_after_llama(layout, caplog):
    """If the EnvironmentFile cannot be created the start fails cleanly instead of crashing."""
    host = FakeHost()
    host.on_manifest = lambda: (layout["runtime"] / "aevra-app-core.env").mkdir()
    code, _ = run(layout, "up", "core", host=host)
    assert code == guard.EXIT_FAILED
    assert "cause=unit_env_unwritable" in caplog.text
    assert composes(host)[-2:] == [("stop", "aevra-llama"), ("down", "30")]


# QW6: preflight --features and the common.env feature keys.

GOOD_URL = f"postgresql+psycopg://assistant_app:{SECRET}@127.0.0.1:5432/assistant"
API_KEY = (SECRET + "-k" * 20)[:40]
OWNER = "6f1c1e2a-3b4d-4e5f-8a9b-0c1d2e3f4a5b"


def set_common(layout, *lines):
    layout["common"].write_text("".join(f"{line}\n" for line in lines))
    layout["common"].chmod(0o600)


def services_up():
    """A fake host whose SearXNG and Qdrant ports have a listener."""
    host = FakeHost()
    host.busy |= {guard.SEARXNG_PORT, guard.QDRANT_PORT}
    return host


def feature_lines(layout, host=None, stack="core"):
    """Run only the feature checks and return their refusal lines."""
    settings = guard.load_settings(layout["env_file"], layout["project"])
    checker = guard.Guard(settings, host or services_up(), layout["project"])
    return [r.line() for r in checker.check_features(stack)]


def private_file(path, data, mode=0o600):
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    path.chmod(mode)
    return path


def ingestion_json(**change):
    value = {"owner_id": OWNER, "api_key": API_KEY}
    value.update(change)
    return json.dumps({k: v for k, v in value.items() if v is not None})


def database_calls(host):
    return [c[2] for c in host.calls if c[0] == "database"]


def test_web_search_flag_is_allowed_in_common_env_and_reaches_the_app(layout, caplog):
    """QW6: ASSISTANT_WEB_SEARCH_ENABLED=1 is not a locked key and arrives in the app unit as 1."""
    caplog.set_level(logging.INFO)
    assert not guard.locked_key("ASSISTANT_WEB_SEARCH_ENABLED")
    set_common(layout, "ASSISTANT_WEB_SEARCH_ENABLED=1")
    code, host = run(layout, "up", "core", "--features", host=services_up())
    assert code == guard.EXIT_OK
    assert app_env(host)["ASSISTANT_WEB_SEARCH_ENABLED"] == "1"
    assert (
        "aevra_stack_features stack=aevra-core-stack enabled=web_search" in caplog.text
    )
    assert not database_calls(host)


def test_without_features_the_guard_skips_every_feature_check(layout, caplog):
    """Backward compatible: a bad DATABASE_URL, missing SearXNG and a write flag do not block plain up."""
    set_common(
        layout,
        "ASSISTANT_WEB_SEARCH_ENABLED=1",
        "ASSISTANT_PATCH_ENABLED=1",
        f"DATABASE_URL={SECRET}",
    )
    code, host = run(layout, "preflight", "core")
    assert code == guard.EXIT_OK
    assert not database_calls(host)
    code, host = run(layout, "up", "core")
    assert code == guard.EXIT_OK
    assert not database_calls(host)
    assert "feature" not in caplog.text


def test_features_with_an_empty_common_env_report_none(layout, caplog):
    caplog.set_level(logging.INFO)
    set_common(layout)
    code, host = run(layout, "preflight", "core", "--features")
    assert code == guard.EXIT_OK
    assert "enabled=none" in caplog.text
    assert not database_calls(host)


def test_missing_searxng_refuses_up_with_features_before_any_change(layout, caplog):
    set_common(layout, "ASSISTANT_WEB_SEARCH_ENABLED=1")
    code, host = run(layout, "up", "core", "--features")
    assert code == guard.EXIT_REFUSED
    assert "code=searxng_unavailable port=8889" in caplog.text
    assert not [c for c in host.calls if c[0] in {"compose", "manifest", "systemd_run"}]
    assert not layout["state"].exists()


@pytest.mark.parametrize("value", ["true", "yes", "on", "01", "2", " 1", "-1", "1.0"])
def test_a_flag_the_app_would_read_as_off_is_refused_by_name(layout, value):
    set_common(layout, f"ASSISTANT_MEMORY_ENABLED={value}")
    assert feature_lines(layout) == ["code=feature_flag_invalid feature=memory"]


@pytest.mark.parametrize("value", ["", "0"])
def test_an_off_flag_needs_nothing(layout, value):
    set_common(layout, f"ASSISTANT_INGESTION_ENABLED={value}")
    assert feature_lines(layout) == []


FEATURE_CASES = [
    (
        ["ASSISTANT_INGESTION_ENABLED=1"],
        [
            "code=feature_requires feature=ingestion requires=files",
            "code=feature_requires_database feature=ingestion",
            "code=ingestion_config_missing",
        ],
    ),
    (
        ["ASSISTANT_RETRIEVAL_ENABLED=1", f"DATABASE_URL={GOOD_URL}"],
        ["code=feature_requires feature=retrieval requires=ingestion"],
    ),
    (
        ["ASSISTANT_GROUNDED_ENABLED=1", f"DATABASE_URL={GOOD_URL}"],
        ["code=feature_requires feature=grounded requires=retrieval"],
    ),
    (
        ["ASSISTANT_FILES_ENABLED=1"],
        ["code=feature_requires_database feature=files"],
    ),
    (
        ["ASSISTANT_MEMORY_ENABLED=1", "DATABASE_URL="],
        ["code=feature_requires_database feature=memory"],
    ),
    ([f"DATABASE_URL=postgresql://u:{SECRET}@h/db"], ["code=database_url_invalid"]),
    (
        ["ASSISTANT_FILES_ENABLED=1", f"DATABASE_URL=sqlite:///{SECRET}"],
        ["code=database_url_invalid"],
    ),
    (
        ["ASSISTANT_WORKSPACE_EXPLAIN_ENABLED=1", "ASSISTANT_APPROVAL_ENABLED=1"],
        [
            "code=feature_requires feature=workspace_explain requires=workspace",
            "code=feature_requires feature=approval requires=workspace",
        ],
    ),
    (
        ["ASSISTANT_WORKSPACE_DIAGNOSE_ENABLED=1"],
        ["code=feature_requires feature=workspace_diagnose requires=workspace"],
    ),
    (
        ["ASSISTANT_PLANNING_ENABLED=1"],
        ["code=feature_requires feature=planning requires=workspace"],
    ),
    (
        ["ASSISTANT_PATCH_ENABLED=1"],
        [
            "code=feature_needs_ui_approval feature=patch",
            "code=feature_requires feature=patch requires=workspace",
            "code=feature_requires feature=patch requires=approval",
        ],
    ),
    (
        [
            "ASSISTANT_CHECKPOINT_ENABLED=1",
            "ASSISTANT_CHECKS_ENABLED=1",
            "ASSISTANT_CODING_WORKFLOW_ENABLED=1",
            "ASSISTANT_CODING_WORKFLOW_CONTROLS_ENABLED=1",
        ],
        [
            "code=feature_needs_ui_approval feature=checkpoint",
            "code=feature_requires feature=checkpoint requires=patch",
            "code=feature_needs_ui_approval feature=checks",
            "code=feature_needs_ui_approval feature=coding_workflow",
            "code=feature_needs_ui_approval feature=coding_workflow_controls",
        ],
    ),
]


@pytest.mark.parametrize(("lines", "expected"), FEATURE_CASES)
def test_feature_dependencies_match_the_app_initializers(layout, lines, expected):
    """Each combination the app would stop on (or silently drop) is a named refusal."""
    set_common(layout, *lines)
    assert feature_lines(layout) == expected


def test_database_features_on_a_reviewed_schema_pass_with_minimal_queries(layout):
    """files and memory at 0006 with the reviewed grants: one revision and one grants query."""
    set_common(
        layout,
        f"DATABASE_URL={GOOD_URL}",
        "ASSISTANT_FILES_ENABLED=1",
        "ASSISTANT_MEMORY_ENABLED=1",
    )
    host = services_up()
    assert feature_lines(layout, host) == []
    assert database_calls(host) == [guard.REVISION_QUERY, guard.MEMORY_GRANTS_QUERY]
    assert all(c[1] == GOOD_URL for c in host.calls if c[0] == "database")


def test_database_url_alone_is_not_probed(layout):
    set_common(layout, f"DATABASE_URL={GOOD_URL}")
    host = services_up()
    assert feature_lines(layout, host) == []
    assert not database_calls(host)


@pytest.mark.parametrize(
    ("flags", "revision", "expected"),
    [
        (["FILES"], "0002", []),
        (["FILES"], "0006", []),
        (["FILES", "MEMORY"], "0007", []),
        (
            ["FILES"],
            "0001",
            [
                "code=database_schema_incompatible accepted=0002-0007 "
                "feature=files revision=0001"
            ],
        ),
        (
            ["FILES"],
            "0008",
            [
                "code=database_schema_incompatible accepted=0002-0007 "
                "feature=files revision=0008"
            ],
        ),
        (
            ["MEMORY"],
            "0005",
            [
                "code=database_schema_incompatible accepted=0006-0007 "
                "feature=memory revision=0005"
            ],
        ),
        (
            ["FILES", "INGESTION"],
            "0003",
            [
                "code=database_schema_incompatible accepted=0004-0007 "
                "feature=ingestion revision=0003"
            ],
        ),
        (["FILES", "INGESTION"], "0004", []),
        (
            ["FILES"],
            "0006; DROP TABLE x",
            [
                "code=database_schema_incompatible accepted=0002-0007 "
                "feature=files revision=unknown"
            ],
        ),
        (
            ["MEMORY"],
            None,
            [
                "code=database_schema_incompatible accepted=0006-0007 "
                "feature=memory revision=unknown"
            ],
        ),
    ],
)
def test_alembic_revision_boundaries(layout, tmp_path, flags, revision, expected):
    """Each feature accepts exactly the revisions its initializer accepts; odd values are not echoed."""
    config = private_file(tmp_path / "ingestion.json", ingestion_json())
    lines = [f"DATABASE_URL={GOOD_URL}"]
    lines += [f"ASSISTANT_{flag}_ENABLED=1" for flag in flags]
    lines.append(f"ASSISTANT_INGESTION_CONFIG_FILE={config}")
    set_common(layout, *lines)
    host = services_up()
    host.database[guard.REVISION_QUERY] = () if revision is None else (revision,)
    assert feature_lines(layout, host) == expected
    if expected:
        assert guard.MEMORY_GRANTS_QUERY not in database_calls(host)


@pytest.mark.parametrize(
    ("flag", "query"),
    [
        ("MEMORY", guard.MEMORY_GRANTS_QUERY),
        ("INGESTION", guard.INGESTION_GRANTS_QUERY),
    ],
)
def test_broadened_or_missing_grants_are_refused(layout, tmp_path, flag, query):
    config = private_file(tmp_path / "ingestion.json", ingestion_json())
    set_common(
        layout,
        f"DATABASE_URL={GOOD_URL}",
        "ASSISTANT_FILES_ENABLED=1",
        f"ASSISTANT_{flag}_ENABLED=1",
        f"ASSISTANT_INGESTION_CONFIG_FILE={config}",
    )
    name = flag.lower()
    for changed in (
        (True,)
        * len(guard.MEMORY_GRANTS if flag == "MEMORY" else guard.INGESTION_GRANTS),
        (),
    ):
        host = services_up()
        host.database[query] = changed
        assert feature_lines(layout, host) == [
            f"code=database_grants_unexpected feature={name}"
        ]
    host = services_up()
    host.database_down = {query}
    assert feature_lines(layout, host) == ["code=database_unreachable"]


def test_unreachable_database_is_one_code_without_the_url(layout, caplog):
    set_common(layout, f"DATABASE_URL={GOOD_URL}", "ASSISTANT_MEMORY_ENABLED=1")
    host = services_up()
    host.database_down = {guard.REVISION_QUERY}
    code, _ = run(layout, "preflight", "core", "--features", host=host)
    assert code == guard.EXIT_REFUSED
    assert "code=database_unreachable" in caplog.text
    assert SECRET not in caplog.text and "assistant_app" not in caplog.text


def ingestion_layout(layout, config):
    set_common(
        layout,
        f"DATABASE_URL={GOOD_URL}",
        "ASSISTANT_FILES_ENABLED=1",
        "ASSISTANT_INGESTION_ENABLED=1",
        f"ASSISTANT_INGESTION_CONFIG_FILE={config}",
    )


def test_a_valid_ingestion_config_passes_and_its_key_never_reaches_the_log(
    layout, tmp_path, caplog
):
    caplog.set_level(logging.INFO)
    ingestion_layout(
        layout, private_file(tmp_path / "ingestion.json", ingestion_json())
    )
    code, _ = run(layout, "preflight", "core", "--features", host=services_up())
    assert code == guard.EXIT_OK
    assert "enabled=files,ingestion" in caplog.text
    assert API_KEY not in caplog.text and SECRET not in caplog.text


@pytest.mark.parametrize("mode", [0o600, 0o400])
def test_ingestion_config_accepts_owner_only_modes(layout, tmp_path, mode):
    ingestion_layout(
        layout, private_file(tmp_path / "ingestion.json", ingestion_json(), mode)
    )
    assert feature_lines(layout) == []


def make_symlink(tmp_path):
    target = private_file(tmp_path / "real.json", ingestion_json())
    link = tmp_path / "ingestion.json"
    link.symlink_to(target)
    return link


def make_hardlink(tmp_path):
    path = private_file(tmp_path / "ingestion.json", ingestion_json())
    os.link(path, tmp_path / "second.json")
    return path


def make_fifo(tmp_path):
    path = tmp_path / "ingestion.json"
    os.mkfifo(path, 0o600)
    return path


def make_directory(tmp_path):
    path = tmp_path / "ingestion.json"
    path.mkdir(mode=0o700)
    return path


@pytest.mark.parametrize(
    ("make", "code"),
    [
        (lambda tmp: "", "ingestion_config_missing"),
        (lambda tmp: tmp / "absent.json", "ingestion_config_missing"),
        (lambda tmp: "relative/ingestion.json", "ingestion_config_relative"),
        (
            lambda tmp: private_file(tmp / "i.json", ingestion_json(), 0o640),
            "ingestion_config_permissions",
        ),
        (
            lambda tmp: private_file(tmp / "i.json", ingestion_json(), 0o604),
            "ingestion_config_permissions",
        ),
        (lambda tmp: private_file(tmp / "i.json", b""), "ingestion_config_permissions"),
        (
            lambda tmp: private_file(tmp / "i.json", b" " * 16385),
            "ingestion_config_permissions",
        ),
        (
            lambda tmp: private_file(tmp / "i.json", b" " * 16384),
            "ingestion_config_invalid",
        ),
        (make_symlink, "ingestion_config_permissions"),
        (make_hardlink, "ingestion_config_permissions"),
        (make_fifo, "ingestion_config_permissions"),
        (make_directory, "ingestion_config_permissions"),
    ],
    ids=[
        "unset",
        "absent",
        "relative",
        "group-readable",
        "world-readable",
        "empty",
        "over-16384",
        "exactly-16384-not-json",
        "symlink",
        "hardlink",
        "fifo",
        "directory",
    ],
)
def test_ingestion_config_file_checks(layout, tmp_path, make, code):
    ingestion_layout(layout, make(tmp_path))
    assert feature_lines(layout) == [f"code={code}"]


@pytest.mark.parametrize(
    "data",
    [
        ingestion_json(extra="x"),
        ingestion_json(api_key=None),
        ingestion_json(owner_id="not-a-uuid"),
        ingestion_json(owner_id=12345),
        ingestion_json(owner_id=None),
        ingestion_json(api_key="k" * 31),
        ingestion_json(api_key="k" * 513),
        ingestion_json(api_key="k" * 20 + " " + "k" * 20),
        ingestion_json(api_key="k" * 20 + "\t" + "k" * 20),
        ingestion_json(api_key=["k" * 40]),
        json.dumps([OWNER, API_KEY]),
        b"\xff\xfe not utf-8",
        b"[" * 5000 + b"]" * 5000,
        b"{",
    ],
)
def test_ingestion_config_content_must_match_the_app(layout, tmp_path, data):
    ingestion_layout(layout, private_file(tmp_path / "ingestion.json", data))
    assert feature_lines(layout) == ["code=ingestion_config_invalid"]


@pytest.mark.parametrize("length", [32, 512])
def test_ingestion_api_key_length_boundaries(layout, tmp_path, length):
    ingestion_layout(
        layout,
        private_file(tmp_path / "ingestion.json", ingestion_json(api_key="k" * length)),
    )
    assert feature_lines(layout) == []


def test_ingestion_needs_a_qdrant_listener(layout, tmp_path):
    ingestion_layout(
        layout, private_file(tmp_path / "ingestion.json", ingestion_json())
    )
    host = FakeHost()
    assert feature_lines(layout, host) == ["code=qdrant_unavailable port=6333"]


@pytest.mark.parametrize(
    ("mode", "size", "expected"),
    [
        (0o600, 1, []),
        (0o600, 32768, []),
        (0o600, 32769, ["code=workspace_config_permissions"]),
        (0o600, 0, ["code=workspace_config_permissions"]),
        (0o400, 10, ["code=workspace_config_permissions"]),
        (0o640, 10, ["code=workspace_config_permissions"]),
    ],
)
def test_workspace_config_needs_mode_exactly_0600(
    layout, tmp_path, mode, size, expected
):
    config = private_file(tmp_path / "workspaces.json", b"x" * size, mode)
    set_common(
        layout,
        "ASSISTANT_WORKSPACE_ENABLED=1",
        f"ASSISTANT_WORKSPACE_CONFIG_FILE={config}",
    )
    assert feature_lines(layout) == expected


def test_workspace_without_config_file_is_refused(layout):
    set_common(layout, "ASSISTANT_WORKSPACE_ENABLED=1")
    assert feature_lines(layout) == ["code=workspace_config_missing"]


def planning_common(layout, tmp_path):
    config = private_file(tmp_path / "workspaces.json", b"{}")
    set_common(
        layout,
        "ASSISTANT_WORKSPACE_ENABLED=1",
        f"ASSISTANT_WORKSPACE_CONFIG_FILE={config}",
        "ASSISTANT_PLANNING_ENABLED=1",
    )


def test_only_planning_declares_the_harness_state_requirement():
    """Planning keeps signed checkpoints under the harness state dir that app_env always sets."""
    assert {f.name for f in guard.FEATURES if f.harness_state} == {"planning"}
    assert guard.locked_key("ASSISTANT_HARNESS_STATE_DIR")


def test_planning_reaches_the_app_with_the_stack_harness_state_dir(layout, tmp_path):
    planning_common(layout, tmp_path)
    code, host = run(layout, "up", "core", "--features")
    assert code == guard.EXIT_OK
    env = app_env(host)
    harness = layout["state"] / "aevra-core-stack/harness"
    assert env["ASSISTANT_PLANNING_ENABLED"] == "1"
    assert env["ASSISTANT_HARNESS_STATE_DIR"] == str(harness)
    assert harness.is_dir() and harness.stat().st_mode & 0o777 == 0o700


def test_common_env_cannot_redirect_the_harness_state_dir(layout, tmp_path, caplog):
    planning_common(layout, tmp_path)
    with layout["common"].open("a") as stream:
        stream.write(f"ASSISTANT_HARNESS_STATE_DIR={tmp_path / 'elsewhere'}\n")
    code, _ = run(layout, "preflight", "core", "--features")
    assert code == guard.EXIT_REFUSED
    assert "code=common_env_locked_key key=ASSISTANT_HARNESS_STATE_DIR" in caplog.text


def make_harness(layout, mode=0o700, plans=None):
    harness = layout["state"] / "aevra-core-stack/harness"
    harness.mkdir(parents=True, mode=0o700)
    harness.chmod(mode)
    if plans is not None:
        (harness / "plans").mkdir(mode=0o700)
        (harness / "plans").chmod(plans)
    return harness


@pytest.mark.parametrize(
    ("mode", "plans", "expected"),
    [
        (None, None, []),
        (0o700, None, []),
        (0o700, 0o700, []),
        (0o750, None, ["code=harness_state_permissions"]),
        (0o755, 0o700, ["code=harness_state_permissions"]),
        (0o500, None, ["code=harness_state_permissions"]),
        (0o700, 0o750, ["code=plan_state_permissions"]),
        (0o700, 0o707, ["code=plan_state_permissions"]),
    ],
)
def test_planning_needs_a_private_harness_state_dir(
    layout, tmp_path, mode, plans, expected
):
    planning_common(layout, tmp_path)
    if mode is not None:
        make_harness(layout, mode, plans)
    try:
        assert feature_lines(layout) == expected
    finally:
        if mode is not None:
            (layout["state"] / "aevra-core-stack/harness").chmod(0o700)


def test_symlinked_harness_or_plans_dir_is_refused(layout, tmp_path):
    planning_common(layout, tmp_path)
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    stack = layout["state"] / "aevra-core-stack"
    stack.mkdir(parents=True, mode=0o700)
    (stack / "harness").symlink_to(real)
    assert feature_lines(layout) == ["code=harness_state_permissions"]
    (stack / "harness").unlink()
    harness = make_harness(layout)
    (harness / "plans").symlink_to(real)
    assert feature_lines(layout) == ["code=plan_state_permissions"]
    (harness / "plans").unlink()
    (harness / "plans").write_text("not a directory")
    assert feature_lines(layout) == ["code=plan_state_permissions"]


@pytest.mark.parametrize("kind", ["private", "group_readable", "symlink", "directory"])
def test_planning_checks_the_checkpoint_signing_key(layout, tmp_path, kind):
    """The checkpoint store refuses a non-private key, so the guard refuses it first."""
    planning_common(layout, tmp_path)
    harness = make_harness(layout, 0o700, 0o700)
    key = harness / "plans" / "signing.key"
    if kind == "private":
        key.write_bytes(b"k" * 32)
        key.chmod(0o600)
    elif kind == "group_readable":
        key.write_bytes(b"k" * 32)
        key.chmod(0o640)
    elif kind == "symlink":
        target = tmp_path / "elsewhere.key"
        target.write_bytes(b"k" * 32)
        target.chmod(0o600)
        key.symlink_to(target)
    else:
        key.mkdir(mode=0o700)
    expected = [] if kind == "private" else ["code=plan_state_permissions"]
    assert feature_lines(layout) == expected


def test_harness_state_is_not_checked_when_planning_is_off(layout, tmp_path):
    config = private_file(tmp_path / "workspaces.json", b"{}")
    set_common(
        layout,
        "ASSISTANT_WORKSPACE_ENABLED=1",
        f"ASSISTANT_WORKSPACE_CONFIG_FILE={config}",
    )
    make_harness(layout, 0o750)
    assert feature_lines(layout) == []
    (layout["state"] / "aevra-core-stack/harness").chmod(0o700)


def test_core_only_features_warn_on_unrestricted_without_refusing(
    layout, tmp_path, caplog
):
    """One common.env serves both stacks: explain and diagnose are simply off on unrestricted."""
    config = private_file(tmp_path / "workspaces.json", b"{}")
    set_common(
        layout,
        "ASSISTANT_WORKSPACE_ENABLED=1",
        f"ASSISTANT_WORKSPACE_CONFIG_FILE={config}",
        "ASSISTANT_WORKSPACE_EXPLAIN_ENABLED=1",
        "ASSISTANT_WORKSPACE_DIAGNOSE_ENABLED=1",
    )
    assert feature_lines(layout, stack="unrestricted") == []
    for name in ("workspace_explain", "workspace_diagnose"):
        assert (
            "aevra_stack_feature_inactive stack=aevra-unrestricted-stack "
            f"feature={name} reason=profile_not_supported"
        ) in caplog.text
    caplog.clear()
    assert feature_lines(layout, stack="core") == []
    assert "feature_inactive" not in caplog.text


def test_feature_refusals_are_listed_with_the_host_refusals(layout, caplog):
    """One preflight on a running stack still shows the feature codes the operator must fix."""
    set_common(layout, "ASSISTANT_WEB_SEARCH_ENABLED=yes", "ASSISTANT_FILES_ENABLED=1")
    host = FakeHost()
    host.busy = {8080, 7090}
    code, _ = run(layout, "preflight", "core", "--features", host=host)
    assert code == guard.EXIT_REFUSED
    for expected in (
        "code=port_busy port=8080",
        "code=feature_flag_invalid feature=web_search",
        "code=feature_requires_database feature=files",
    ):
        assert expected in caplog.text


def test_an_unusable_common_env_is_reported_once_by_the_base_checks(layout, caplog):
    set_common(layout, "PATH=/x", "ASSISTANT_PATCH_ENABLED=1")
    code, _ = run(layout, "preflight", "core", "--features")
    assert code == guard.EXIT_REFUSED
    assert caplog.text.count("code=common_env_locked_key key=PATH") == 1
    assert "feature_needs_ui_approval" not in caplog.text
    layout["common"].chmod(0o644)
    caplog.clear()
    assert run(layout, "preflight", "core", "--features")[0] == guard.EXIT_REFUSED
    assert "code=common_env_permissions" in caplog.text
    assert "feature_" not in caplog.text


def test_features_flag_is_accepted_only_by_up_and_preflight(layout):
    for argv in (["down", "core", "--features"], ["status", "--features"]):
        assert guard.main(argv, host=FakeHost(), environ={}) == guard.EXIT_USAGE
    args = guard.parser().parse_args(["up", "unrestricted", "--features", "--no-voice"])
    assert args.features and args.no_voice
    assert not guard.parser().parse_args(["preflight", "core"]).features


def test_feature_table_covers_every_flag_the_app_reads():
    """Every ASSISTANT_*_ENABLED flag in apps/api/storage is a guard feature, read the same way."""
    sources = (
        "".join(
            path.read_text()
            for path in sorted((ROOT / "apps/api/storage").glob("*.py"))
        )
        + (ROOT / "apps/harness/main.py").read_text()
    )
    flags = set(re.findall(r'"(ASSISTANT_[A-Z_]+_ENABLED)", "0"\) != "1"', sources))
    flags |= set(re.findall(r'"(ASSISTANT_[A-Z_]+_ENABLED)", "0"\) == "1"', sources))
    assert flags == {f.flag for f in guard.FEATURES}
    names = {f.name for f in guard.FEATURES}
    for feature in guard.FEATURES:
        assert set(feature.requires) <= names
        assert not feature.writes or feature.name in {
            "patch",
            "checkpoint",
            "checks",
            "coding_workflow",
            "coding_workflow_controls",
        }


def test_schema_expectations_match_the_app_initializers():
    from apps.api.storage import files

    assert guard.FILE_REVISIONS == files.COMPATIBLE_FILE_REVISIONS
    memory = (ROOT / "apps/api/storage/memory.py").read_text()
    assert 'row[0] not in {"0006", "0007"}' in memory
    assert guard.MEMORY_REVISIONS == {"0006", "0007"}
    assert guard.MEMORY_GRANTS == (
        False,
        True,
        False,
        True,
        False,
    )
    for fragment in guard.MEMORY_GRANTS_QUERY.removeprefix("SELECT ").split("),"):
        assert fragment.rstrip(")") in memory
    ingestion = (ROOT / "apps/api/services/ingestion.py").read_text()
    assert 'row[0] not in {"0004", "0005", "0006", "0007"}' in ingestion
    assert guard.INGESTION_REVISIONS == {"0004", "0005", "0006", "0007"}
    for fragment in guard.INGESTION_GRANTS_QUERY.removeprefix("SELECT ").split("),"):
        assert fragment.rstrip(")") in ingestion
    assert guard.INGESTION_GRANTS == (False, True)


def test_runbook_and_template_name_every_feature_key():
    runbook = (ROOT / "docs/AEVRA_STACKS_RUNBOOK.md").read_text()
    template = (ROOT / "stacks/common.env.example").read_text()
    for feature in guard.FEATURES:
        assert f"`{feature.flag}" in runbook
        assert feature.flag in template
    for key in ("DATABASE_URL", "ASSISTANT_INGESTION_CONFIG_FILE"):
        assert f"`{key}`" in runbook and key in template
    assert "ASSISTANT_ATTACHMENTS_SPOOL_DIR" in template
    assert "preflight core --features" in runbook and "up core --features" in runbook
    codes = set(
        re.findall(
            r"Refusal\(\s*\"([a-z_]+)\"", (ROOT / "scripts/aevra_stack.py").read_text()
        )
    )
    codes |= {
        f"{prefix}_{suffix}"
        for prefix in ("ingestion_config", "workspace_config")
        for suffix in ("missing", "relative", "permissions")
    }
    for code in codes:
        if code.startswith(("feature_", "database_", "ingestion_", "workspace_")):
            assert f"`{code}" in runbook, code
    assert "`searxng_unavailable" in runbook and "`qdrant_unavailable" in runbook


class FakeConnection:
    def __init__(self, row):
        self.row = row
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement):
        self.statements.append(statement)
        return types.SimpleNamespace(fetchone=lambda: self.row)


def test_host_database_row_uses_a_read_only_bounded_connection(monkeypatch):
    seen = {}
    connection = FakeConnection(("0006",))

    def connect(conninfo, **options):
        seen.update(options, conninfo=conninfo)
        return connection

    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=connect))
    row = guard.Host().database_row(GOOD_URL, guard.REVISION_QUERY)
    assert row == ("0006",)
    assert seen["conninfo"] == GOOD_URL.replace(
        "postgresql+psycopg://", "postgresql://"
    )
    assert seen["connect_timeout"] == guard.DATABASE_SECONDS
    assert "default_transaction_read_only=on" in seen["options"]
    assert "statement_timeout=5000" in seen["options"]
    assert connection.statements == [guard.REVISION_QUERY]
    connection.row = None
    assert guard.Host().database_row(GOOD_URL, guard.REVISION_QUERY) == ()


def test_host_database_row_hides_the_driver_error(monkeypatch):
    def connect(conninfo, **options):
        raise RuntimeError(f"could not connect: {conninfo}")

    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=connect))
    with pytest.raises(ValueError) as error:
        guard.Host().database_row(GOOD_URL, guard.REVISION_QUERY)
    assert str(error.value) == "database_unreachable"
    assert error.value.__cause__ is None and error.value.__suppress_context__
    assert SECRET not in repr(error.value)


def test_host_database_row_against_a_closed_port_is_unreachable():
    """The real driver: nothing listens on loopback port 1, so the probe fails with the finite code."""
    url = f"postgresql+psycopg://u:{SECRET}@127.0.0.1:1/db"
    with pytest.raises(ValueError, match="^database_unreachable$"):
        guard.Host().database_row(url, guard.REVISION_QUERY)


def test_private_config_never_follows_a_symlink_to_a_valid_file(tmp_path):
    link = make_symlink(tmp_path)
    data, refusal = guard.private_config(
        str(link), "ingestion_config", max_bytes=16384, exact_mode=False
    )
    assert data is None and refusal.code == "ingestion_config_permissions"


def test_feature_flags_unit():
    enabled, refusals = guard.feature_flags(
        {
            "ASSISTANT_WEB_SEARCH_ENABLED": "1",
            "ASSISTANT_FILES_ENABLED": "0",
            "ASSISTANT_MEMORY_ENABLED": "",
            "ASSISTANT_PATCH_ENABLED": "TRUE",
            "UNRELATED_ENABLED": "1",
        }
    )
    assert enabled == {"web_search"}
    assert [r.line() for r in refusals] == ["code=feature_flag_invalid feature=patch"]
    assert uuid.UUID(OWNER)


# QW7: the single context-size parameter.


def set_models_context(layout, value, profiles=("core", "unrestricted")):
    """Rewrite context_size in the fake checkout's models.yaml for the given profiles."""
    path = layout["project"] / "configs/models.yaml"
    data = yaml.safe_load(path.read_text())
    for profile in profiles:
        if value is KeyError:
            del data["models"][profile]["inference"]["context_size"]
        else:
            data["models"][profile]["inference"]["context_size"] = value
    path.write_text(yaml.safe_dump(data))


def set_presets(layout, text):
    (layout["project"] / guard.PRESETS_SOURCE).write_text(text)


def presets_with(old, new):
    source = (ROOT / guard.PRESETS_SOURCE).read_text()
    assert source.count(old) == 1
    return source.replace(old, new)


def compose_contexts(host):
    return [
        (c[2][0], c[3].get(guard.CONTEXT_ENV)) for c in host.calls if c[0] == "compose"
    ]


def test_parsed_context_size_equals_the_imported_one():
    """The guard reads exactly the value the app imports, without importing the app."""
    assert guard.app_context_size(ROOT) == CONTEXT_SIZE == 32768
    assert CONTEXT_SIZE in CONTEXT_LADDER
    source = (ROOT / "scripts/aevra_stack.py").read_text()
    assert not re.search(r"^\s*(from|import) apps\b", source, re.M)


@pytest.mark.parametrize("stack", sorted(guard.STACKS))
def test_up_and_down_pass_the_context_size_to_every_compose_call(layout, caplog, stack):
    """up, stop and down all interpolate --ctx-size from the app's CONTEXT_SIZE."""
    caplog.set_level(logging.INFO)
    code, host = run(layout, "up", stack)
    assert code == guard.EXIT_OK
    assert compose_contexts(host) == [("up", "32768")]
    assert f"context_size={CONTEXT_SIZE}" in caplog.text
    host = running(FakeHost(), stack)
    assert run(layout, "down", stack, host=host)[0] == guard.EXIT_OK
    assert compose_contexts(host) == [("stop", "32768"), ("down", "32768")]


def test_caller_environment_cannot_set_the_context_size(layout):
    """An inherited AEVRA_CTX_SIZE never reaches compose; only the checkout's value does."""
    layout["environ"][guard.CONTEXT_ENV] = "262144"
    code, host = run(layout, "up", "core")
    assert code == guard.EXIT_OK
    assert compose_contexts(host) == [("up", "32768")]
    assert guard.CONTEXT_ENV not in app_env(host)


def test_stack_env_cannot_set_the_context_size(layout, caplog):
    """stack.env holds only the guard's keys, so the context size cannot be overridden there."""
    write_env(layout["env_file"], dict(layout["values"], AEVRA_CTX_SIZE="24576"))
    code, host = run(layout, "up", "core")
    assert code == guard.EXIT_REFUSED
    assert "code=stack_env_unknown_key key=AEVRA_CTX_SIZE" in caplog.text
    assert host.calls == []


def test_common_env_cannot_set_the_context_size(layout, caplog):
    """common.env cannot pass it to the app either: AEVRA_ is a locked prefix."""
    layout["common"].write_text("AEVRA_CTX_SIZE=24576\n")
    code, host = run(layout, "up", "core")
    assert code == guard.EXIT_REFUSED
    assert "code=common_env_locked_key key=AEVRA_CTX_SIZE" in caplog.text
    assert composes(host) == []


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        (24576, "24576"),
        (16384, "16384"),
        (32769, "32769"),
        ("32768", "invalid"),
        (32768.0, "invalid"),
        (True, "invalid"),
        (None, "invalid"),
        (KeyError, "invalid"),
    ],
    ids=repr,
)
def test_models_yaml_must_equal_the_app_context_size(layout, caplog, value, shown):
    """A models.yaml context that differs from the app's refuses before llama starts."""
    set_models_context(layout, value, ("core",))
    code, host = run(layout, "up", "core")
    assert code == guard.EXIT_REFUSED
    assert (
        f"code=context_size_mismatch app=32768 models={shown} profile=core"
        in caplog.text
    )
    assert composes(host) == [] and not [c for c in host.calls if c[0] == "manifest"]


def test_a_mismatch_in_one_profile_leaves_the_other_stack_alone(layout):
    """Each stack checks its own models.yaml entry."""
    set_models_context(layout, 24576, ("core",))
    assert run(layout, "preflight", "unrestricted")[0] == guard.EXIT_OK
    assert run(layout, "preflight", "core")[0] == guard.EXIT_REFUSED


def test_context_refusal_is_listed_with_the_other_refusals(layout, caplog):
    """preflight reports the context mismatch together with host refusals."""
    set_models_context(layout, 24576, ("core",))
    host = FakeHost()
    host.busy = {8080}
    code, _ = run(layout, "preflight", "core", host=host)
    assert code == guard.EXIT_REFUSED
    assert "code=context_size_mismatch" in caplog.text
    assert "code=port_busy port=8080" in caplog.text


BROKEN_PRESETS = [
    (
        "not_a_rung",
        lambda: presets_with("CONTEXT_SIZE = 32768", "CONTEXT_SIZE = 20000"),
    ),
    ("string", lambda: presets_with("CONTEXT_SIZE = 32768", 'CONTEXT_SIZE = "32768"')),
    ("bool", lambda: presets_with("CONTEXT_SIZE = 32768", "CONTEXT_SIZE = True")),
    ("float", lambda: presets_with("CONTEXT_SIZE = 32768", "CONTEXT_SIZE = 32768.0")),
    (
        "expression",
        lambda: presets_with("CONTEXT_SIZE = 32768", "CONTEXT_SIZE = 32 * 1024"),
    ),
    ("missing", lambda: presets_with("CONTEXT_SIZE = 32768", "OTHER = 32768")),
    (
        "annotated",
        lambda: presets_with("CONTEXT_SIZE = 32768", "CONTEXT_SIZE: int = 32768"),
    ),
    (
        "duplicated",
        lambda: presets_with(
            "CONTEXT_SIZE = 32768", "CONTEXT_SIZE = 32768\nCONTEXT_SIZE = 32768"
        ),
    ),
    (
        "augmented",
        lambda: presets_with(
            "CONTEXT_SIZE = 32768", "CONTEXT_SIZE = 32768\nCONTEXT_SIZE += 0"
        ),
    ),
    ("no_ladder", lambda: presets_with("CONTEXT_LADDER = {", "OTHER_LADDER = {")),
    (
        "ladder_not_literal",
        lambda: presets_with("CONTEXT_LADDER = {", "CONTEXT_LADDER = dict() or {"),
    ),
    (
        "ladder_bad_key",
        lambda: presets_with("CONTEXT_LADDER = {", 'CONTEXT_LADDER = {"x": 1, '),
    ),
    ("syntax_error", lambda: "CONTEXT_SIZE = (\n"),
    ("not_utf8", lambda: b"\xff\xfe CONTEXT_SIZE = 32768"),
    ("absent", lambda: None),
]


def break_presets(layout, make):
    path = layout["project"] / guard.PRESETS_SOURCE
    content = make()
    if content is None:
        path.unlink()
    elif isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content)


@pytest.mark.parametrize(
    ("name", "make"), BROKEN_PRESETS, ids=[n for n, _ in BROKEN_PRESETS]
)
def test_unreadable_app_context_size_refuses_up_preflight_and_config(
    layout, caplog, name, make
):
    """A context size that is not a plain ladder rung literal refuses every start path."""
    break_presets(layout, make)
    assert guard.app_context_size(layout["project"]) is None
    for command in ("up", "preflight", "config"):
        caplog.clear()
        code, host = run(layout, command, "core")
        assert code == guard.EXIT_REFUSED, command
        assert "code=context_size_invalid" in caplog.text
        assert composes(host) == []


@pytest.mark.parametrize(
    ("name", "make"), BROKEN_PRESETS[:3], ids=[n for n, _ in BROKEN_PRESETS[:3]]
)
def test_a_broken_context_setting_never_blocks_down(layout, caplog, name, make):
    """down still stops a running stack; llama never sees the placeholder because nothing starts."""
    break_presets(layout, make)
    host = running(FakeHost())
    code, _ = run(layout, "down", "core", host=host)
    assert code == guard.EXIT_OK
    assert compose_contexts(host) == [("stop", "unread"), ("down", "unread")]


def test_a_mismatched_models_yaml_never_blocks_down(layout):
    """A half-applied rung change can still be stopped."""
    set_models_context(layout, 24576, ("core",))
    host = running(FakeHost())
    assert run(layout, "down", "core", host=host)[0] == guard.EXIT_OK
    assert compose_contexts(host) == [("stop", "unread"), ("down", "unread")]


def test_config_refuses_a_context_mismatch(layout, caplog):
    """config validates the same parameter up uses."""
    set_models_context(layout, 16384, ("core",))
    code, host = run(layout, "config", "core")
    assert code == guard.EXIT_REFUSED and "code=context_size_mismatch" in caplog.text
    assert composes(host) == []


@pytest.mark.parametrize("size", sorted(CONTEXT_LADDER))
def test_a_prepared_rung_applies_with_one_value_plus_models_yaml(layout, caplog, size):
    """Moving CONTEXT_SIZE to a rung and models.yaml with it is all compose needs (not applied)."""
    caplog.set_level(logging.INFO)
    set_presets(layout, presets_with("CONTEXT_SIZE = 32768", f"CONTEXT_SIZE = {size}"))
    set_models_context(layout, size)
    code, host = run(layout, "up", "core")
    assert code == guard.EXIT_OK
    assert compose_contexts(host) == [("up", str(size))]
    assert f"context_size={size}" in caplog.text


# --- audit findings 40, 42, 43: values and state the app refuses at start -------------------


@pytest.mark.parametrize("value", ["0", "1", "", "auto # on", "AUTO", "on"])
def test_preflight_refuses_an_agent_loop_value_the_app_stops_on(layout, caplog, value):
    """ASSISTANT_AGENT_LOOP takes off|propose|auto; 0 or 1 would kill the app after llama loads."""
    set_common(layout, f"ASSISTANT_AGENT_LOOP={value}")
    code, host = run(layout, "preflight", "core")
    assert code == guard.EXIT_REFUSED
    assert "code=agent_loop_flag_invalid key=ASSISTANT_AGENT_LOOP" in caplog.text
    # The refusal names the key, never the value.
    assert "auto # on" not in caplog.text


@pytest.mark.parametrize("value", ["off", "propose", "auto", None])
def test_preflight_accepts_the_three_agent_loop_modes(layout, caplog, value):
    set_common(layout, *([f"ASSISTANT_AGENT_LOOP={value}"] if value else []))
    code, _ = run(layout, "preflight", "core")
    assert code == guard.EXIT_OK
    assert "agent_loop_flag_invalid" not in caplog.text


@pytest.mark.parametrize("value", ["0", "1", "", "O3", "o1", "on"])
def test_preflight_refuses_an_agent_engine_value_the_app_stops_on(
    layout, caplog, value
):
    """ASSISTANT_AGENT_ENGINE takes o2|o3; any other value would kill the app after llama loads."""
    set_common(layout, f"ASSISTANT_AGENT_ENGINE={value}")
    code, host = run(layout, "preflight", "core")
    assert code == guard.EXIT_REFUSED
    assert "code=agent_engine_flag_invalid key=ASSISTANT_AGENT_ENGINE" in caplog.text
    # The refusal names the key, never the value.
    assert "O3" not in caplog.text


@pytest.mark.parametrize("value", ["o2", "o3", None])
def test_preflight_accepts_the_two_agent_engines(layout, caplog, value):
    set_common(layout, *([f"ASSISTANT_AGENT_ENGINE={value}"] if value else []))
    code, _ = run(layout, "preflight", "core")
    assert code == guard.EXIT_OK
    assert "agent_engine_flag_invalid" not in caplog.text


@pytest.mark.parametrize("value", ["0", "1", "", "Continue", "on", "yes"])
def test_preflight_refuses_an_o3_text_with_calls_value_the_app_stops_on(
    layout, caplog, value
):
    """ASSISTANT_O3_TEXT_WITH_CALLS takes answer|continue (ADR-212 Amendment 1)."""
    set_common(layout, f"ASSISTANT_O3_TEXT_WITH_CALLS={value}")
    code, _ = run(layout, "preflight", "core")
    assert code == guard.EXIT_REFUSED
    assert (
        "code=o3_text_with_calls_flag_invalid key=ASSISTANT_O3_TEXT_WITH_CALLS"
        in caplog.text
    )
    assert "Continue" not in caplog.text


@pytest.mark.parametrize("value", ["answer", "continue", None])
def test_preflight_accepts_the_two_o3_text_with_calls_rules(layout, caplog, value):
    set_common(layout, *([f"ASSISTANT_O3_TEXT_WITH_CALLS={value}"] if value else []))
    code, _ = run(layout, "preflight", "core")
    assert code == guard.EXIT_OK
    assert "o3_text_with_calls_flag_invalid" not in caplog.text


@pytest.mark.parametrize("value", ["true", "yes", "1 # bật", "on", "2"])
def test_preflight_refuses_an_api_docs_value_the_app_stops_on(layout, caplog, value):
    """ASSISTANT_API_DOCS takes 1, 0 or empty; anything else would kill the app after llama loads."""
    set_common(layout, f"ASSISTANT_API_DOCS={value}")
    code, _ = run(layout, "preflight", "core")
    assert code == guard.EXIT_REFUSED
    assert "code=api_docs_flag_invalid key=ASSISTANT_API_DOCS" in caplog.text
    assert "1 # bật" not in caplog.text


@pytest.mark.parametrize("value", ["1", "0", "", None])
def test_preflight_accepts_the_api_docs_values(layout, caplog, value):
    set_common(layout, *([] if value is None else [f"ASSISTANT_API_DOCS={value}"]))
    code, _ = run(layout, "preflight", "core")
    assert code == guard.EXIT_OK
    assert "api_docs_flag_invalid" not in caplog.text


TAILNET_ORIGIN = "https://aevra.tail1234.ts.net"


@pytest.mark.parametrize(
    ("lines", "code", "key"),
    [
        (
            ["ASSISTANT_TAILNET_ACCESS=yes"],
            "tailnet_access_flag_invalid",
            "ASSISTANT_TAILNET_ACCESS",
        ),
        (
            ["ASSISTANT_TAILNET_ACCESS=1", "ASSISTANT_TAILNET_LOGINS=owner@github"],
            "tailnet_origins_invalid",
            "ASSISTANT_PUBLIC_ORIGINS",
        ),
        (
            [
                "ASSISTANT_TAILNET_ACCESS=1",
                "ASSISTANT_PUBLIC_ORIGINS=http://aevra.tail1234.ts.net",
                "ASSISTANT_TAILNET_LOGINS=owner@github",
            ],
            "tailnet_origins_invalid",
            "ASSISTANT_PUBLIC_ORIGINS",
        ),
        (
            [
                "ASSISTANT_TAILNET_ACCESS=1",
                "ASSISTANT_PUBLIC_ORIGINS=https://aevra.example.com",
                "ASSISTANT_TAILNET_LOGINS=owner@github",
            ],
            "tailnet_origins_invalid",
            "ASSISTANT_PUBLIC_ORIGINS",
        ),
        (
            [
                "ASSISTANT_TAILNET_ACCESS=1",
                f"ASSISTANT_PUBLIC_ORIGINS={TAILNET_ORIGIN}:443",
                "ASSISTANT_TAILNET_LOGINS=owner@github",
            ],
            "tailnet_origins_invalid",
            "ASSISTANT_PUBLIC_ORIGINS",
        ),
        (
            [
                "ASSISTANT_TAILNET_ACCESS=1",
                f"ASSISTANT_PUBLIC_ORIGINS={TAILNET_ORIGIN}:70000",
                "ASSISTANT_TAILNET_LOGINS=owner@github",
            ],
            "tailnet_origins_invalid",
            "ASSISTANT_PUBLIC_ORIGINS",
        ),
        (
            [
                "ASSISTANT_TAILNET_ACCESS=1",
                f"ASSISTANT_PUBLIC_ORIGINS={TAILNET_ORIGIN}",
            ],
            "tailnet_logins_invalid",
            "ASSISTANT_TAILNET_LOGINS",
        ),
        (
            [
                "ASSISTANT_TAILNET_ACCESS=1",
                f"ASSISTANT_PUBLIC_ORIGINS={TAILNET_ORIGIN}",
                "ASSISTANT_TAILNET_LOGINS=Owner",
            ],
            "tailnet_logins_invalid",
            "ASSISTANT_TAILNET_LOGINS",
        ),
    ],
)
def test_preflight_refuses_tailnet_values_the_app_stops_on(
    layout, caplog, lines, code, key
):
    """ADR-220: the flag on needs an https *.ts.net origin and a login list; the log names the key only."""
    set_common(layout, *lines)
    result, _ = run(layout, "preflight", "core")
    assert result == guard.EXIT_REFUSED
    assert f"code={code} key={key}" in caplog.text
    assert "aevra.example.com" not in caplog.text and "Owner" not in caplog.text


@pytest.mark.parametrize(
    "lines",
    [
        [],
        ["ASSISTANT_TAILNET_ACCESS=0"],
        ["ASSISTANT_TAILNET_ACCESS="],
        ["ASSISTANT_TAILNET_ACCESS=0", "ASSISTANT_PUBLIC_ORIGINS=junk"],
        [
            "ASSISTANT_TAILNET_ACCESS=1",
            f"ASSISTANT_PUBLIC_ORIGINS={TAILNET_ORIGIN}",
            "ASSISTANT_TAILNET_LOGINS=owner@github",
        ],
        [
            "ASSISTANT_TAILNET_ACCESS=1",
            f"ASSISTANT_PUBLIC_ORIGINS={TAILNET_ORIGIN}:7443",
            "ASSISTANT_TAILNET_LOGINS=owner@github",
        ],
    ],
)
def test_preflight_accepts_tailnet_values(layout, caplog, lines):
    set_common(layout, *lines)
    result, _ = run(layout, "preflight", "core")
    assert result == guard.EXIT_OK
    assert "tailnet_" not in caplog.text


def test_api_docs_edited_during_the_llama_wait_fails_before_the_app(layout, caplog):
    host = FakeHost()
    host.on_manifest = lambda: layout["common"].write_text("ASSISTANT_API_DOCS=yes\n")
    code, _ = run(layout, "up", "core", host=host)
    assert code == guard.EXIT_FAILED
    assert not [c for c in host.calls if c[0] == "systemd_run"]
    assert "cause=api_docs_flag_invalid" in caplog.text


def test_agent_loop_edited_during_the_llama_wait_fails_before_the_app(layout, caplog):
    host = FakeHost()
    host.on_manifest = lambda: layout["common"].write_text("ASSISTANT_AGENT_LOOP=0\n")
    code, _ = run(layout, "up", "core", host=host)
    assert code == guard.EXIT_FAILED
    assert not [c for c in host.calls if c[0] == "systemd_run"]
    assert "cause=agent_loop_flag_invalid" in caplog.text


@pytest.mark.parametrize(
    ("line", "key"),
    [
        ("ASSISTANT_AGENT_CREATE_TOOLS=1 # bật", "ASSISTANT_AGENT_CREATE_TOOLS"),
        (
            "ASSISTANT_IMAGE_GENERATION_ENABLED=yes",
            "ASSISTANT_IMAGE_GENERATION_ENABLED",
        ),
        ("ASSISTANT_WEB_FETCH_ENABLED=false", "ASSISTANT_WEB_FETCH_ENABLED"),
        ("ASSISTANT_KEEP_UPLOADS=", "ASSISTANT_KEEP_UPLOADS"),
        ("ASSISTANT_IMAGE_MODEL=flux", "ASSISTANT_IMAGE_MODEL"),
        (
            "ASSISTANT_EXPRESSIVE_VOICES_ENABLED=on",
            "ASSISTANT_EXPRESSIVE_VOICES_ENABLED",
        ),
        (
            "ASSISTANT_TALKING_FILM_ENABLED=on",
            "ASSISTANT_TALKING_FILM_ENABLED",
        ),
        (
            "ASSISTANT_MUSIC_GENERATION_ENABLED=on",
            "ASSISTANT_MUSIC_GENERATION_ENABLED",
        ),
        ("ASSISTANT_IMAGE_MODEL=FLUX2-KLEIN-4B", "ASSISTANT_IMAGE_MODEL"),
        ("ASSISTANT_IMAGE_MODEL=flux4-klein", "ASSISTANT_IMAGE_MODEL"),
    ],
)
def test_features_refuse_app_flags_the_app_would_read_as_off(layout, line, key):
    set_common(layout, line)
    assert feature_lines(layout) == [f"code=feature_flag_invalid key={key}"]


def test_features_accept_plain_app_flag_values(layout):
    set_common(
        layout,
        "ASSISTANT_AGENT_CREATE_TOOLS=1",
        "ASSISTANT_AGENT_IMAGE_TOOL=0",
        "ASSISTANT_IMAGE_GENERATION_ENABLED=",
        "ASSISTANT_MUSIC_GENERATION_ENABLED=1",
        "ASSISTANT_WEB_FETCH_ENABLED=0",
        "ASSISTANT_KEEP_UPLOADS=1",
    )
    assert feature_lines(layout) == []


@pytest.mark.parametrize("value", ["", "flux2-klein-4b", "flux3-klein"])
def test_features_accept_each_image_model(layout, value):
    """ADR-226: the image model selector accepts only its known values (empty means FLUX.2)."""
    set_common(layout, f"ASSISTANT_IMAGE_MODEL={value}")
    assert feature_lines(layout) == []


@pytest.mark.parametrize("value", ["", "/run/media/owner/Games/Aevra-models"])
def test_features_accept_a_model_store_that_is_not_mounted(layout, value):
    """ADR-226 §16: the store may be away; the app then reads models/."""
    set_common(layout, f"ASSISTANT_MODEL_STORE={value}")
    assert feature_lines(layout) == []


@pytest.mark.parametrize("value", ["", "consent", "off"])
def test_features_accept_each_edit_people_policy(layout, value):
    """ADR-227 WP14: the real-person policy of edits accepts only its known values."""
    set_common(layout, f"ASSISTANT_IMAGE_EDIT_PEOPLE={value}")
    assert feature_lines(layout) == []


@pytest.mark.parametrize(
    "line",
    [
        "ASSISTANT_IMAGE_EDIT_PEOPLE=1",
        "ASSISTANT_IMAGE_MODEL=flux3",
        "ASSISTANT_IMAGE_MODEL=sd15",
        "ASSISTANT_LIPSYNC_ENABLED=1",
        "ASSISTANT_MODEL_STORE=Games/Aevra-models",
        "ASSISTANT_MODEL_STORE=/mnt/../Aevra-models",
        "ASSISTANT_LIPSYNC_MODEL=latentsync-1.6",
    ],
)
def test_features_refuse_unknown_edit_people_or_model(layout, line):
    """A value the app would not accept is refused at preflight, not discovered at start."""
    set_common(layout, line)
    assert feature_lines(layout) != []


@pytest.mark.parametrize("mode", [0o755, 0o750])
def test_preflight_refuses_a_harness_dir_the_history_store_refuses(
    layout, caplog, mode
):
    """The history store needs exactly 0700 even with planning off (it opens at every start)."""
    make_harness(layout, mode)
    try:
        code, _ = run(layout, "preflight", "core")
        assert code == guard.EXIT_REFUSED
        assert caplog.text.count("code=harness_state_permissions") == 1
    finally:
        (layout["state"] / "aevra-core-stack/harness").chmod(0o700)


def test_harness_dir_refusal_is_reported_once_with_planning_on(layout, tmp_path):
    planning_common(layout, tmp_path)
    make_harness(layout, 0o750)
    try:
        settings = guard.load_settings(layout["env_file"], layout["project"])
        checker = guard.Guard(settings, services_up(), layout["project"])
        lines = [r.line() for r in checker.preflight("core", features=True)]
        assert lines.count("code=harness_state_permissions") == 1
    finally:
        (layout["state"] / "aevra-core-stack/harness").chmod(0o700)


def test_preflight_accepts_a_private_harness_dir_with_planning_off(layout):
    make_harness(layout, 0o700)
    for path in (layout["state"], layout["state"] / "aevra-core-stack"):
        path.chmod(0o700)
    assert run(layout, "preflight", "core")[0] == guard.EXIT_OK


@pytest.mark.parametrize("state", ["no", "unknown"])
def test_preflight_warns_without_refusing_when_lingering_is_off(layout, caplog, state):
    """Logout stops the user manager and the app unit while llama keeps the GPU."""
    host = FakeHost()
    host.linger_state = state
    code, _ = run(layout, "preflight", "core", host=host)
    assert code == guard.EXIT_OK
    assert f"aevra_stack_user_linger_off linger={state}" in caplog.text
    assert "loginctl_enable-linger" in caplog.text


def test_no_linger_warning_when_lingering_is_on(layout, caplog):
    assert run(layout, "preflight", "core")[0] == guard.EXIT_OK
    assert "aevra_stack_user_linger_off" not in caplog.text


def test_host_linger_probe_reads_only_the_linger_property(monkeypatch):
    calls = []

    def fake_run(self, argv, **options):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="no\n", stderr="")

    monkeypatch.setattr(guard.Host, "run", fake_run)
    assert guard.Host().linger() == "no"
    assert calls == [
        ["loginctl", "show-user", str(os.getuid()), "--property=Linger", "--value"]
    ]
    monkeypatch.setattr(
        guard.Host,
        "run",
        lambda self, argv, **options: subprocess.CompletedProcess(argv, 1, "", ""),
    )
    assert guard.Host().linger() == "unknown"


def test_runbook_and_template_document_the_app_only_keys_and_image_numbers():
    """Audit findings 40, 42, 45, 47: operator docs name every app key with the code's numbers."""
    from apps.harness import chat_tools
    from src.infrastructure import image_generation as image

    runbook = (ROOT / "docs/AEVRA_STACKS_RUNBOOK.md").read_text()
    template = (ROOT / "stacks/common.env.example").read_text()
    assert "| `ASSISTANT_AGENT_LOOP=off\\|propose\\|auto` |" in runbook
    assert "never `0`" in runbook and "ASSISTANT_AGENT_LOOP=auto" in template
    for key in guard.APP_FLAGS:
        assert f"`{key}" in runbook and key in template, key
    assert guard.MODEL_STORE_KEY in runbook and guard.MODEL_STORE_KEY in template
    assert "| `ASSISTANT_WEB_FETCH_ENABLED=0` |" in runbook
    assert "| `ASSISTANT_KEEP_UPLOADS=0` |" in runbook
    assert (
        "| `ASSISTANT_API_DOCS=1` |" in runbook and "ASSISTANT_API_DOCS=1" in template
    )
    assert "`api_docs_flag_invalid key=ASSISTANT_API_DOCS`" in runbook

    def spaced(number):
        return f"{number:,}".replace(",", " ")

    # The default image model's measured floors (ADR-226 §15).
    envelope = json.loads(
        (ROOT / f"configs/image-envelope-{image.DEFAULT_MODEL}.json").read_text()
    )
    mode = envelope["modes"]["cuda-sequential"]
    for number in (mode["min_free_mib"], mode["min_available_mib"]):
        assert f"{spaced(number)} MiB" in runbook, number
        assert f"{number} MiB" in template, number
    assert (
        f"{image.TOTAL_SECONDS} s" in runbook and f"{image.TOTAL_SECONDS} s" in template
    )
    tool = chat_tools.IMAGE_TOOL_SECONDS
    assert f"{tool} s" in runbook and f"{tool} s" in template
    assert "4 096 MiB" not in runbook and "2 GiB free" not in template
    assert "loginctl enable-linger <user>" in runbook
    assert "--rebind-stale" in runbook and "--rebind-stale" in template


# --- Google connector (ADR-213 section 16, P8 8.3b) -------------------------------------------

GOOGLE_SECRET = "SECRET-GOOGLE-CLIENT-SECRET-77"
APPROLE_SECRET = "SECRET-APPROLE-SECRET-ID-78"


def google_client_json(**web):
    value = {
        "client_id": "SECRET-CLIENT-ID-79.apps.googleusercontent.com",
        "client_secret": GOOGLE_SECRET,
        "auth_uri": guard.GOOGLE_AUTH_URI,
        "token_uri": guard.GOOGLE_TOKEN_URI,
        "redirect_uris": [
            "http://127.0.0.1:7090/api/v1/harness/connectors/google/callback"
        ],
    }
    value.update(web)
    return json.dumps({"web": value})


def connector_files(layout, tmp_path, *, client=None, approle=None):
    """Plant the client, AppRole and CA files and return the common.env lines that name them."""
    client_path = private_file(
        tmp_path / "google-oauth-client.json", client or google_client_json()
    )
    approle_path = private_file(
        tmp_path / "vault-approle.json",
        approle or json.dumps({"role_id": "role-1", "secret_id": APPROLE_SECRET}),
    )
    ca = private_file(tmp_path / "ca.crt", "-----BEGIN CERTIFICATE-----\n", 0o644)
    return [
        "ASSISTANT_CONNECTOR_GOOGLE_ENABLED=1",
        f"ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE={client_path}",
        f"ASSISTANT_CONNECTOR_VAULT_APPROLE_FILE={approle_path}",
        f"ASSISTANT_CONNECTOR_VAULT_CA_FILE={ca}",
    ]


@pytest.mark.parametrize("value", ["", "true", "yes", "2", "1 # on", "on"])
def test_preflight_refuses_a_connector_flag_value_the_app_stops_on(
    layout, caplog, value
):
    set_common(layout, f"ASSISTANT_CONNECTOR_GOOGLE_ENABLED={value}")
    code, _ = run(layout, "preflight", "core")
    assert code == guard.EXIT_REFUSED
    assert (
        "code=connector_google_flag_invalid key=ASSISTANT_CONNECTOR_GOOGLE_ENABLED"
        in caplog.text
    )


@pytest.mark.parametrize("value", [None, "0"])
def test_connector_off_needs_no_file(layout, caplog, value):
    set_common(
        layout, *([f"ASSISTANT_CONNECTOR_GOOGLE_ENABLED={value}"] if value else [])
    )
    code, _ = run(layout, "preflight", "core")
    assert code == guard.EXIT_OK
    assert "connector" not in caplog.text and "google_oauth" not in caplog.text


def test_connector_on_with_valid_files_passes_and_logs_no_value(
    layout, tmp_path, caplog
):
    lines = connector_files(layout, tmp_path)
    set_common(layout, *lines)
    code, host = run(layout, "preflight", "core")
    assert code == guard.EXIT_OK, caplog.text
    assert GOOGLE_SECRET not in caplog.text and APPROLE_SECRET not in caplog.text
    # The keys reach the app unchanged on up.
    set_common(layout, *lines)
    code, host = run(layout, "up", "core")
    assert code == guard.EXIT_OK
    assert app_env(host)["ASSISTANT_CONNECTOR_GOOGLE_ENABLED"] == "1"


def test_connector_on_without_files_names_each_key(layout, caplog):
    set_common(layout, "ASSISTANT_CONNECTOR_GOOGLE_ENABLED=1")
    code, _ = run(layout, "preflight", "core")
    assert code == guard.EXIT_REFUSED
    assert (
        "code=google_oauth_client_missing key=ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE"
        in caplog.text
    )
    assert (
        "code=connector_approle_missing key=ASSISTANT_CONNECTOR_VAULT_APPROLE_FILE"
        in caplog.text
    )
    # The default CA beside the fake checkout does not exist.
    assert (
        "code=connector_vault_ca_missing key=ASSISTANT_CONNECTOR_VAULT_CA_FILE"
        in caplog.text
    )


def test_connector_default_ca_is_beside_the_checkout(layout, tmp_path):
    lines = [
        line
        for line in connector_files(layout, tmp_path)
        if not line.startswith("ASSISTANT_CONNECTOR_VAULT_CA_FILE")
    ]
    common = guard.parse_env("\n".join(lines), "x")
    project = layout["project"]
    assert guard.connector_refusals(common, project) == [
        guard.Refusal(
            "connector_vault_ca_missing", {"key": "ASSISTANT_CONNECTOR_VAULT_CA_FILE"}
        )
    ]
    ca = project.parent / "infras/vault-server/tls/ca.crt"
    ca.parent.mkdir(parents=True)
    ca.write_text("ca")
    assert guard.connector_refusals(common, project) == []


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("mode", "google_oauth_client_permissions"),
        ("symlink", "google_oauth_client_permissions"),
        ("relative", "google_oauth_client_relative"),
        ("token_uri", "google_oauth_client_invalid"),
        ("installed", "google_oauth_client_invalid"),
        ("large", "google_oauth_client_permissions"),
        ("approle_shape", "connector_approle_invalid"),
        ("approle_mode", "connector_approle_permissions"),
        ("addr", "connector_vault_addr_invalid"),
        ("ca_relative", "connector_vault_ca_relative"),
    ],
)
def test_connector_unsafe_files_are_refused_by_key(
    layout, tmp_path, caplog, change, expected
):
    client = approle = None
    if change == "token_uri":
        client = google_client_json(token_uri="https://evil.example/token")
    elif change == "installed":
        client = json.dumps({"installed": json.loads(google_client_json())["web"]})
    elif change == "large":
        client = google_client_json(project_id="x" * 8192)
    elif change == "approle_shape":
        approle = json.dumps({"role_id": "r", "secret_id": APPROLE_SECRET, "x": 1})
    lines = connector_files(layout, tmp_path, client=client, approle=approle)
    client_path = Path(lines[1].split("=", 1)[1])
    approle_path = Path(lines[2].split("=", 1)[1])
    if change == "mode":
        client_path.chmod(0o640)
    elif change == "approle_mode":
        approle_path.chmod(0o400)
    elif change == "symlink":
        link = tmp_path / "client-link.json"
        link.symlink_to(client_path)
        lines[1] = f"ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE={link}"
    elif change == "relative":
        lines[1] = "ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE=google-oauth-client.json"
    elif change == "addr":
        lines.append("ASSISTANT_CONNECTOR_VAULT_ADDR=http://127.0.0.1:8200")
    elif change == "ca_relative":
        lines[3] = "ASSISTANT_CONNECTOR_VAULT_CA_FILE=tls/ca.crt"
    set_common(layout, *lines)
    code, _ = run(layout, "preflight", "core")
    assert code == guard.EXIT_REFUSED
    assert f"code={expected} key=" in caplog.text
    assert GOOGLE_SECRET not in caplog.text and APPROLE_SECRET not in caplog.text
    assert str(tmp_path) not in "\n".join(
        line for line in caplog.text.splitlines() if "code=" in line
    )


def test_connector_flag_is_rechecked_right_before_the_app_starts():
    refusals = guard.app_value_refusals({"ASSISTANT_CONNECTOR_GOOGLE_ENABLED": "yes"})
    assert [r.line() for r in refusals] == [
        "code=connector_google_flag_invalid key=ASSISTANT_CONNECTOR_GOOGLE_ENABLED"
    ]
    for value in ("0", "1"):
        assert (
            guard.app_value_refusals({"ASSISTANT_CONNECTOR_GOOGLE_ENABLED": value})
            == []
        )


@pytest.mark.parametrize("value", ["", "true", "2", "on"])
def test_preflight_refuses_an_actions_flag_value_the_app_stops_on(
    layout, caplog, value
):
    set_common(layout, f"ASSISTANT_CONNECTOR_ACTIONS_ENABLED={value}")
    code, _ = run(layout, "preflight", "core")
    assert code == guard.EXIT_REFUSED
    assert (
        "code=connector_actions_flag_invalid key=ASSISTANT_CONNECTOR_ACTIONS_ENABLED"
        in caplog.text
    )


def test_actions_flag_is_rechecked_and_matches_the_app():
    from apps.harness import connector_routes

    assert guard.CONNECTOR_ACTIONS_KEY == connector_routes.ACTIONS_FLAG_ENV
    refusals = guard.app_value_refusals({guard.CONNECTOR_ACTIONS_KEY: "yes"})
    assert [r.line() for r in refusals] == [
        "code=connector_actions_flag_invalid key=ASSISTANT_CONNECTOR_ACTIONS_ENABLED"
    ]
    for value in ("0", "1"):
        assert guard.app_value_refusals({guard.CONNECTOR_ACTIONS_KEY: value}) == []
    template = (ROOT / "stacks/common.env.example").read_text()
    assert f"# {guard.CONNECTOR_ACTIONS_KEY}=1" in template


@pytest.mark.parametrize("value", ["", "true", "2", "on"])
def test_preflight_refuses_a_destructive_flag_value_the_app_stops_on(
    layout, caplog, value
):
    set_common(layout, f"ASSISTANT_CONNECTOR_DESTRUCTIVE_ENABLED={value}")
    code, _ = run(layout, "preflight", "core")
    assert code == guard.EXIT_REFUSED
    assert (
        "code=connector_destructive_flag_invalid "
        "key=ASSISTANT_CONNECTOR_DESTRUCTIVE_ENABLED"
    ) in caplog.text


def test_destructive_flag_is_rechecked_and_matches_the_app():
    from apps.harness import connector_routes

    assert guard.CONNECTOR_DESTRUCTIVE_KEY == connector_routes.DESTRUCTIVE_FLAG_ENV
    refusals = guard.app_value_refusals({guard.CONNECTOR_DESTRUCTIVE_KEY: "yes"})
    assert [r.line() for r in refusals] == [
        "code=connector_destructive_flag_invalid "
        "key=ASSISTANT_CONNECTOR_DESTRUCTIVE_ENABLED"
    ]
    for value in ("0", "1"):
        assert guard.app_value_refusals({guard.CONNECTOR_DESTRUCTIVE_KEY: value}) == []
    template = (ROOT / "stacks/common.env.example").read_text()
    assert f"# {guard.CONNECTOR_DESTRUCTIVE_KEY}=1" in template


def test_connector_guard_constants_match_the_app():
    from src.infrastructure.google_connectors import oauth

    assert guard.GOOGLE_AUTH_URI == oauth.AUTH_URI
    assert guard.GOOGLE_TOKEN_URI == oauth.TOKEN_URI
    assert guard.GOOGLE_CLIENT_BYTES == oauth.MAX_CLIENT_FILE_BYTES
    template = (ROOT / "stacks/common.env.example").read_text()
    for key in (
        guard.CONNECTOR_GOOGLE_KEY,
        guard.GOOGLE_CLIENT_KEY,
        guard.CONNECTOR_APPROLE_KEY,
        guard.CONNECTOR_VAULT_ADDR_KEY,
        guard.CONNECTOR_VAULT_CA_KEY,
    ):
        assert f"# {key}=" in template, key


CALLBACK = "/api/v1/harness/connectors/google/callback"


@pytest.mark.parametrize(
    "web",
    [
        {},
        {"redirect_uris": ["http://127.0.0.1:7090/"]},
        {"redirect_uris": ["http://127.0.0.1:7090/api/v1/harness/connectors/google"]},
        {"redirect_uris": [f"http://127.0.0.1:7090{CALLBACK}?x=1"]},
        {"redirect_uris": [f"http://127.0.0.1:7090{CALLBACK}#top"]},
        {"redirect_uris": [f"http://aevra.example{CALLBACK}"]},
        {"redirect_uris": [f"https://aevra.example{CALLBACK}"]},
        {"redirect_uris": [f"http://localhost:7090{CALLBACK}"]},
        {"redirect_uris": [f"http://[::1]:7090{CALLBACK}"]},
        {"redirect_uris": [f"https://user@aevra.example{CALLBACK}"]},
        {"redirect_uris": [f"http://127.0.0.1:99999{CALLBACK}"]},
        {"redirect_uris": [f"ftp://127.0.0.1{CALLBACK}"]},
        {"redirect_uris": [f"https://aevra.example{CALLBACK}" + "x" * 512]},
        {"redirect_uris": ["http://127.0.0.1:7090/", f"https://a.example{CALLBACK}"]},
        {"redirect_uris": [f"https://a.example{CALLBACK}"] * 17},
        {"redirect_uris": []},
        {"redirect_uris": [f"https://a.example{CALLBACK}", 7]},
        {"client_id": "x" * 513},
        {"client_id": "x" * 512},
        {"client_id": "has space"},
        {"client_secret": "bí-mật"},
        {"client_secret": ""},
        {"client_secret": 7},
    ],
)
def test_preflight_client_check_agrees_with_the_app(web):
    """Whatever the app refuses at start, preflight refuses too, and the other way round."""
    from src.infrastructure.google_connectors import oauth

    document = google_client_json(**web).encode()
    try:
        oauth.parse_client_document(document)
        app_accepts = True
    except oauth.GoogleAuthError:
        app_accepts = False
    assert guard.google_client_valid(document) is app_accepts
    assert guard.GOOGLE_CALLBACK_PATH == oauth.CALLBACK_PATH
    assert guard.GOOGLE_LOOPBACK_HOSTS == oauth.LOOPBACK_HOSTS
    assert guard.GOOGLE_CLIENT_FIELD_CHARS == oauth.MAX_CLIENT_FIELD_CHARS
    assert guard.GOOGLE_REDIRECT_CHARS == oauth.MAX_REDIRECT_CHARS
    assert guard.GOOGLE_REDIRECT_URIS == oauth.MAX_REDIRECT_URIS


@pytest.mark.parametrize(
    "address",
    [
        "https://127.0.0.1:8200",
        "https://127.0.0.1:8200/",
        "https://vault.example",
        "https://[::1]:8200",
        "https://127.0.0.1:82000",
        "https://127.0.0.1:99999",
        "https://127.0.0.1:0x20",
        "http://127.0.0.1:8200",
        "https://user@127.0.0.1:8200",
        "https://127.0.0.1:8200/v1",
        "https://127.0.0.1:8200?x=1",
        "https://127.0.0.1:8200#x",
        "https://",
        "https://127.0.0.1 :8200",
        "https://" + "a" * 260,
    ],
)
def test_preflight_vault_address_check_agrees_with_the_app(address):
    from src.application.ports.connector_credentials import ConnectorCredentialError
    from src.infrastructure.vault_kv import VaultKv

    try:
        VaultKv(address, "/nonexistent/ca.crt")
        app_accepts = True
    except ConnectorCredentialError:
        app_accepts = False
    assert guard.vault_addr_valid(address) is app_accepts


def test_preflight_refuses_a_client_without_a_usable_callback(layout, tmp_path, caplog):
    client = google_client_json(redirect_uris=["http://127.0.0.1:7090/"])
    set_common(layout, *connector_files(layout, tmp_path, client=client))
    code, _ = run(layout, "preflight", "core")
    assert code == guard.EXIT_REFUSED
    assert (
        "code=google_oauth_client_invalid key=ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE"
        in caplog.text
    )


def test_preflight_refuses_a_vault_port_out_of_range(layout, tmp_path, caplog):
    lines = connector_files(layout, tmp_path)
    lines.append("ASSISTANT_CONNECTOR_VAULT_ADDR=https://127.0.0.1:82000")
    set_common(layout, *lines)
    code, _ = run(layout, "preflight", "core")
    assert code == guard.EXIT_REFUSED
    assert (
        "code=connector_vault_addr_invalid key=ASSISTANT_CONNECTOR_VAULT_ADDR"
        in caplog.text
    )


def state_dir(layout, stack):
    """Create the private state root and one stack directory the way the guard does."""
    layout["state"].mkdir(mode=0o700, exist_ok=True)
    layout["state"].chmod(0o700)
    directory = layout["state"] / guard.STACKS[stack]
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory


def measurement_lock(layout, stack="core", **record):
    """Write a measurement lock the way a benchmark runner does; return its path."""
    directory = state_dir(layout, stack)
    path = directory / guard.MEASUREMENT_LOCK
    values = dict(
        owner="bench-r2",
        purpose="ADR-222 §8 r2",
        pid=os.getpid(),
        pid_ns=guard.pid_namespace(),
        started_at="2026-12-17T10:00:00+00:00",
        expected_end="2999-01-01T00:00:00+00:00",
    )
    values.update(record)
    path.write_text(json.dumps(values, ensure_ascii=False))
    path.chmod(0o600)
    return path


def exited_pid():
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


@pytest.mark.parametrize(
    "argv",
    [
        ("down", "core"),
        ("down", "unrestricted"),
        ("up", "core"),
        ("up", "unrestricted", "--no-voice"),
        ("switch", "unrestricted"),
        ("switch", "core"),
    ],
)
def test_a_live_measurement_lock_refuses_every_state_change(layout, caplog, argv):
    """ADR-222 8.8: up, down and switch of either stack refuse before any host command."""
    path = measurement_lock(layout)
    code, host = run(layout, *argv, host=running(FakeHost()))
    assert code == guard.EXIT_REFUSED
    assert host.calls == []
    assert "code=measurement_lock_held" in caplog.text
    assert 'owner="bench-r2"' in caplog.text
    assert 'purpose="ADR-222 §8 r2"' in caplog.text
    assert f"pid={os.getpid()}" in caplog.text
    assert 'until="2999-01-01T00:00:00+00:00"' in caplog.text
    assert "overdue=0" in caplog.text
    assert "stack=aevra-core-stack" in caplog.text
    assert path.exists()


def test_a_measurement_lock_on_the_other_stack_also_refuses(layout, caplog):
    measurement_lock(layout, "unrestricted")
    code, host = run(layout, "down", "core", host=running(FakeHost()))
    assert code == guard.EXIT_REFUSED
    assert host.calls == []
    assert "stack=aevra-unrestricted-stack" in caplog.text


def test_an_overdue_live_lock_still_refuses_and_says_so(layout, caplog):
    measurement_lock(layout, expected_end="2026-01-01T00:00:00+00:00")
    assert run(layout, "down", "core")[0] == guard.EXIT_REFUSED
    assert "overdue=1" in caplog.text


@pytest.mark.parametrize("end", ["soon", "2026-12-17T10:00:00", None])
def test_an_unreadable_expected_end_reads_unknown(layout, caplog, end):
    measurement_lock(layout, expected_end=end)
    assert run(layout, "down", "core")[0] == guard.EXIT_REFUSED
    assert "overdue=unknown" in caplog.text


def test_a_stale_measurement_lock_is_reported_and_ignored(layout, caplog):
    path = measurement_lock(layout, pid=exited_pid())
    code, host = run(layout, "down", "core", host=running(FakeHost()))
    assert code == guard.EXIT_OK
    assert composes(host) == [("stop", "aevra-llama"), ("down", "30")]
    assert "aevra_stack_measurement_lock_stale command=down" in caplog.text
    assert "effect=ignored" in caplog.text
    assert "measurement_lock_held" not in caplog.text
    assert path.exists()


def test_a_lock_of_a_reused_pid_is_stale(layout, caplog):
    start = guard.proc_start_ticks(os.getpid())
    measurement_lock(layout, pid_start=start + 7)
    assert run(layout, "down", "core")[0] == guard.EXIT_OK
    assert "measurement_lock_stale" in caplog.text


INVALID_LOCKS = [
    "",
    "{",
    "[]",
    '{"pid": "1"}',
    '{"pid": 1, "pid": 1}',
    "x" * 5000,
    '{"pid": 1}',
    '{"pid": 1, "pid_ns": "pid:[x]"}',
    *(
        json.dumps({"pid": pid, "pid_ns": "pid:[4026531836]"})
        for pid in (0, -5, 2**22 + 1, 2**31, 2**63, 10**30)
    ),
]


@pytest.mark.parametrize("content", INVALID_LOCKS)
def test_an_invalid_measurement_lock_refuses(layout, caplog, content):
    path = measurement_lock(layout)
    path.write_text(content)
    code, host = run(layout, "down", "core")
    assert code == guard.EXIT_REFUSED
    assert host.calls == []
    assert "code=measurement_lock_invalid stack=aevra-core-stack" in caplog.text


def test_a_symlinked_measurement_lock_is_invalid(layout, caplog, tmp_path):
    path = measurement_lock(layout)
    target = tmp_path / "planted.json"
    path.rename(target)
    path.symlink_to(target)
    assert run(layout, "down", "core")[0] == guard.EXIT_REFUSED
    assert "code=measurement_lock_invalid" in caplog.text


def test_a_lock_from_another_pid_namespace_refuses_and_is_never_stale(layout, caplog):
    """Review finding: a runner in bwrap --unshare-pid writes a pid the host cannot check."""
    path = measurement_lock(layout, pid=exited_pid(), pid_ns="pid:[1]")
    code, host = run(layout, "down", "core", host=running(FakeHost()))
    assert code == guard.EXIT_REFUSED
    assert host.calls == []
    assert "code=measurement_lock_foreign" in caplog.text
    assert 'owner="bench-r2"' in caplog.text
    assert "measurement_lock_stale" not in caplog.text
    assert path.exists()


def test_a_guard_that_cannot_name_its_own_pid_namespace_refuses(
    layout, caplog, monkeypatch
):
    measurement_lock(layout, pid=exited_pid())
    monkeypatch.setattr(guard, "pid_namespace", lambda: None)
    assert run(layout, "down", "core")[0] == guard.EXIT_REFUSED
    assert "code=measurement_lock_foreign" in caplog.text


def bwrap_pid_namespace_available():
    if shutil.which("bwrap") is None:
        return False
    try:
        probe = subprocess.run(
            ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
            + ["--unshare-pid", "true"],
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


@pytest.mark.skipif(
    not bwrap_pid_namespace_available(),
    reason="bwrap cannot create a pid namespace here",
)
def test_down_refuses_while_a_runner_in_a_pid_namespace_holds_the_lock(
    layout, caplog, tmp_path
):
    """End to end: the helper under bwrap --unshare-pid, the guard on the host."""
    state_dir(layout, "core")
    script = (
        "import sys\n"
        "from benchmarks.measurement_lock import MeasurementLock\n"
        "with MeasurementLock('core', owner='sandboxed', purpose='r2', expected_seconds=600,"
        " state_root=sys.argv[1], runtime_dir=sys.argv[2], environ={}):\n"
        "    print('held', flush=True)\n"
        "    sys.stdin.readline()\n"
    )
    runner = subprocess.Popen(
        ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
        + ["--unshare-pid", "--bind", str(tmp_path), str(tmp_path)]
        + ["--chdir", str(ROOT), sys.executable, "-c", script]
        + [str(layout["state"]), str(layout["runtime"])],
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert runner.stdout.readline().strip() == "held"
        code, host = run(layout, "down", "core", host=running(FakeHost()))
        assert code == guard.EXIT_REFUSED
        assert host.calls == []
        assert "code=measurement_lock_foreign" in caplog.text
        assert 'owner="sandboxed"' in caplog.text
        assert "measurement_lock_stale" not in caplog.text
    finally:
        runner.communicate("\n", timeout=30)
    assert runner.returncode == 0
    code, host = run(layout, "down", "core", host=running(FakeHost()))
    assert code == guard.EXIT_OK


@pytest.mark.parametrize(
    "content",
    [
        None,
        "{",
        json.dumps({"pid": 2**31, "pid_ns": "pid:[4026531836]"}),
        json.dumps({"pid": 10**30, "pid_ns": "pid:[4026531836]"}),
        "foreign",
    ],
)
def test_the_owner_override_goes_on_and_keeps_the_lock(layout, caplog, content):
    path = measurement_lock(layout)
    if content == "foreign":
        measurement_lock(layout, pid=exited_pid(), pid_ns="pid:[1]")
    elif content is not None:
        path.write_text(content)
    code, host = run(
        layout,
        "down",
        "core",
        "--override-measurement-lock",
        host=running(FakeHost()),
    )
    assert code == guard.EXIT_OK
    assert composes(host) == [("stop", "aevra-llama"), ("down", "30")]
    assert "aevra_stack_measurement_lock_overridden command=down" in caplog.text
    assert "aevra_stack_refused" not in caplog.text
    assert path.exists()


@pytest.mark.parametrize("command", ["up", "switch"])
def test_up_and_switch_accept_the_override(layout, caplog, command):
    measurement_lock(layout)
    code, _ = run(layout, command, "core", "--no-voice", "--override-measurement-lock")
    assert code == guard.EXIT_OK
    assert f"aevra_stack_measurement_lock_overridden command={command}" in caplog.text


@pytest.mark.parametrize(
    "argv", [("status",), ("preflight", "core"), ("config", "core")]
)
def test_the_override_flag_exists_only_on_state_changes(layout, argv):
    assert run(layout, *argv, "--override-measurement-lock")[0] == guard.EXIT_USAGE


def test_read_only_commands_ignore_a_live_lock(layout, caplog):
    measurement_lock(layout)
    assert run(layout, "status")[0] == guard.EXIT_OK
    assert run(layout, "preflight", "core")[0] == guard.EXIT_OK
    assert "measurement_lock" not in caplog.text


def test_no_lock_and_no_state_dir_change_nothing(layout, caplog):
    assert not layout["state"].exists()
    assert run(layout, "up", "core", "--no-voice")[0] == guard.EXIT_OK
    assert run(layout, "down", "core")[0] == guard.EXIT_OK
    assert "measurement_lock" not in caplog.text


def test_a_lock_label_with_control_characters_is_escaped(layout, caplog):
    measurement_lock(layout, owner="a\nb c", purpose="x\x1b[31m")
    assert run(layout, "down", "core")[0] == guard.EXIT_REFUSED
    assert 'owner="a?b c"' in caplog.text
    assert 'purpose="x?[31m"' in caplog.text


def test_a_runner_lock_refuses_down_until_it_is_released(layout, caplog):
    """The benchmark helper and the guard agree on the path, the format and the flock."""
    from benchmarks.measurement_lock import MeasurementLock

    state_dir(layout, "core")
    lock = MeasurementLock(
        "core",
        owner="bench-r2",
        purpose="r2",
        expected_seconds=600,
        state_root=layout["state"],
        runtime_dir=str(layout["runtime"]),
        environ={},
    )
    with lock:
        code, host = run(layout, "down", "core", host=running(FakeHost()))
        assert code == guard.EXIT_REFUSED
        assert host.calls == []
        assert "code=measurement_lock_held" in caplog.text
    code, host = run(layout, "down", "core", host=running(FakeHost()))
    assert code == guard.EXIT_OK
    assert composes(host) == [("stop", "aevra-llama"), ("down", "30")]


def test_a_runner_cannot_take_the_lock_while_a_guard_command_runs(layout):
    from benchmarks.measurement_lock import MeasurementLock, MeasurementLockRefused

    state_dir(layout, "core")
    lock = MeasurementLock(
        "core",
        owner="bench-r2",
        purpose="r2",
        expected_seconds=600,
        state_root=layout["state"],
        runtime_dir=str(layout["runtime"]),
        environ={},
    )
    with guard.stack_lock(str(layout["runtime"])):
        with pytest.raises(MeasurementLockRefused) as error:
            lock.acquire()
    assert error.value.code == "stack_operation_in_progress"


def test_topic_search_needs_the_web_search_switch():
    """ADR-246: the switch alone would change nothing, so preflight says so."""
    key = guard.OPEN_SOURCES_KEY
    (refusal,) = guard.app_flag_refusals({key: "1"})
    assert refusal == guard.Refusal("feature_flag_invalid", {"key": key})
    assert guard.app_flag_refusals({key: "1", guard.WEB_SEARCH_KEY: "1"}) == []
    assert guard.app_flag_refusals({key: "0"}) == []
