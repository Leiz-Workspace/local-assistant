"""Behaviour of the aevra-stack guard (ADR-201 S7, option A) with a fake host.

Covers refusals, the lock, start and stop order, the voice fallback and the native app unit. No test
runs systemd-run, systemctl or journalctl: the fake host records the argv and the EnvironmentFile.
"""

import fcntl
import http.server
import logging
import os
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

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
        if args[0] == "up":
            project = argv[argv.index("--project-name") + 1]
            self.rows.append(Container(args[-1], project, "running", "healthy"))
        return self.compose_rc.get(key, 0)

    def gpu(self):
        if self.gpu_error:
            raise ValueError("gpu_probe_failed")
        self.calls.append(("gpu",))
        free = self.gpu_free.pop(0) if len(self.gpu_free) > 1 else self.gpu_free[0]
        return 16376, free

    def gpu_apps(self):
        return self.apps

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


@pytest.fixture
def layout(tmp_path):
    """A fake checkout plus owner-only state, secrets, principals and stack.env outside it."""
    project = tmp_path / "project"
    (project / "configs").mkdir(parents=True)
    shutil.copy(ROOT / "configs/models.yaml", project / "configs/models.yaml")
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
    allowed |= {"PATH", "HOME", "LANG"}
    assert set(env) <= allowed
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
    ):
        assert path.is_dir() and path.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(
    ("free", "enabled", "reason"),
    [
        (6144, "1", ""),
        (6143, "0", "vram_low"),
        (2000, "0", "vram_low"),
        (16000, "1", ""),
    ],
)
def test_post_llama_vram_decides_voice(layout, caplog, free, enabled, reason):
    """Under 6144 MiB free after llama the app starts with voice off and a named reason."""
    caplog.set_level(logging.INFO)
    host = FakeHost()
    host.gpu_free = [15800, free]
    code, _ = run(layout, "up", "core", host=host)
    assert code == guard.EXIT_OK
    env = app_env(host)
    assert (env["ASSISTANT_VOICE_ENABLED"], env["ASSISTANT_VOICE_OFF_REASON"]) == (
        enabled,
        reason,
    )
    assert ("aevra_stack_voice_disabled" in caplog.text) is (enabled == "0")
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
