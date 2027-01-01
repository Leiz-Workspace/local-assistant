"""Static checks of the Aevra compose stacks against ADR-201 sections 2.4, 2.5 and slice S7.

Since option A (2026-11-30) the stacks hold llama only; the app runs natively as a systemd user unit
(tests/test_aevra_stack_guard.py covers its environment).
"""

import copy
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from apps.api.runtime.presets import CONTEXT_LADDER, CONTEXT_SIZE
from apps.harness.core_pool import PLACES, POOL_TOKENS
from scripts import aevra_stack

ROOT = Path(__file__).resolve().parents[1]
STACKS = ROOT / "stacks"
BASE = STACKS / "base/compose.base.yaml"
PROFILES = ("core", "unrestricted")
MODELS = yaml.safe_load((ROOT / "configs/models.yaml").read_text())["models"]
# The app-container-only D1 relaxations; option A removed the app container, so none may remain.
APP_ONLY_RELAXATIONS = (
    "seccomp=unconfined",
    "apparmor=unconfined",
    "systempaths=unconfined",
)
COMPOSE_FILES = (BASE, STACKS / "aevra-core-stack/compose.yaml")
COMPOSE_FILES += (STACKS / "aevra-unrestricted-stack/compose.yaml",)
# The single context-size parameter (plan QW7): the guard fills it from the app's CONTEXT_SIZE.
CTX_SIZE_VALUE = "${AEVRA_CTX_SIZE:?set by aevra-stack}"
# D74/B4 set from benchmarks/scripts/d14_completion.py with port 8080 (ADR-201 D6), plus explicit MTP off
# and a 2 GiB cap on old prompts kept in RAM (the llama.cpp default is 8 GiB, too much for this host).
# Since ADR-258 several places share the one context memory; the app books room in it.
B4_FLAGS = [
    ("--host", "127.0.0.1"),
    ("--port", "8080"),
    ("--n-gpu-layers", "99"),
    ("--ctx-size", CTX_SIZE_VALUE),
    ("--parallel", str(PLACES)),
    ("--reasoning", "off"),
    ("--threads", "2"),
    ("--threads-batch", "2"),
    ("--threads-http", "2"),
    ("--batch-size", "512"),
    ("--ubatch-size", "128"),
    ("--cache-ram", "2048"),
    ("--spec-type", "none"),
]
B4_SWITCHES = ["--kv-unified", "--offline", "--no-warmup", "--no-webui", "--slots"]


def load(path):
    return yaml.safe_load(path.read_text())


def stack_file(profile):
    return STACKS / f"aevra-{profile}-stack/compose.yaml"


def merged(profile, service):
    """Apply compose extends the way the engine does for the keys these files use."""
    local = load(stack_file(profile))["services"][service]
    extends = local["extends"]
    assert (stack_file(profile).parent / extends["file"]).resolve() == BASE
    result = copy.deepcopy(load(BASE)["services"][extends["service"]])
    for key, value in local.items():
        if key == "extends":
            continue
        if key == "environment":
            result.setdefault("environment", {}).update(value)
        elif key == "volumes":
            result["volumes"] = result.get("volumes", []) + value
        else:
            result[key] = value
    return result


def flag(command, name):
    """Return the value following a flag; the flag must appear exactly once."""
    assert command.count(name) == 1, name
    return command[command.index(name) + 1]


def model_path(profile, key):
    return "${AEVRA_ROOT}/" + MODELS[profile][key]


def model_flag(profile):
    """The --model value fails closed when AEVRA_ROOT is unset (no app working_dir enforces it)."""
    return "${AEVRA_ROOT:?set by aevra-stack}/" + MODELS[profile]["path"]


@pytest.mark.parametrize("profile", PROFILES)
def test_stack_projects_extend_the_shared_base(profile):
    """Each stack is its own project with exactly the llama service from the base file (option A)."""
    data = load(stack_file(profile))
    assert data["name"] == f"aevra-{profile}-stack" == aevra_stack.STACKS[profile]
    assert set(data["services"]) == {"aevra-llama"}
    assert data["services"]["aevra-llama"]["extends"]["service"] == "llama"
    assert "networks" not in data and "volumes" not in data


def test_base_holds_only_the_llama_template():
    """The app template is gone: nothing extends it now that the app runs natively."""
    assert set(load(BASE)["services"]) == {"llama"}
    assert not [key for key in load(BASE) if key.startswith("x-")]


@pytest.mark.parametrize("profile", PROFILES)
def test_llama_uses_host_networking_without_published_ports(profile):
    """Loopback binding relies on host networking; nothing is published or networked."""
    config = merged(profile, "aevra-llama")
    assert config["network_mode"] == "host"
    assert "ports" not in config and "networks" not in config and "expose" not in config
    assert config["restart"] == "no" and config["pull_policy"] == "never"
    assert "build" not in config


@pytest.mark.parametrize("profile", PROFILES)
def test_llama_runs_the_full_b4_flag_set_on_loopback_8080(profile):
    """Host, port and every D74/B4 flag appear exactly once; no other option sneaks in."""
    command = merged(profile, "aevra-llama")["command"]
    for name, value in B4_FLAGS:
        assert flag(command, name) == value
    for name in B4_SWITCHES:
        assert command.count(name) == 1
    expected = {name for name, _ in B4_FLAGS} | set(B4_SWITCHES)
    expected |= {"--model", "--mmproj", "--alias"}
    assert {item for item in command if item.startswith("--")} == expected
    assert len(command) == 2 * (len(B4_FLAGS) + 3) + len(B4_SWITCHES)


@pytest.mark.parametrize("profile", PROFILES)
def test_llama_pause_and_resume_keep_the_b4_container(profile):
    """ADR-228: llama-pause stops and llama-resume restarts the same container, never a new one.

    The stack holds llama only, so stopping it leaves the native app unit untouched; restart "no"
    keeps a paused llama down even when dockerd restarts; the pause's stop timeout equals the
    grace period; and resume's ``up --no-recreate`` keeps the B4 command it was created with.
    """
    config = merged(profile, "aevra-llama")
    assert aevra_stack.LLAMA == "aevra-llama" == config["container_name"]
    assert set(load(stack_file(profile))["services"]) == {aevra_stack.LLAMA}
    assert config["restart"] == "no"
    assert config["stop_grace_period"] == f"{aevra_stack.LLAMA_STOP_SECONDS}s"
    start = int(config["healthcheck"]["start_period"].rstrip("s"))
    assert start <= aevra_stack.WAIT_SECONDS
    source = (ROOT / "scripts/aevra_stack.py").read_text()
    resume = source[source.index("    def llama_resume(") :]
    resume = resume[: resume.index("\n    def ", 10)]
    assert '"--no-recreate"' in resume and '"--no-deps"' in resume
    assert "--force-recreate" not in resume and "--remove-orphans" not in resume


@pytest.mark.parametrize(
    "path", [BASE, stack_file("core"), stack_file("unrestricted")], ids=str
)
def test_no_draft_mtp_and_no_extra_projector_offload(path):
    """Draft-MTP costs VRAM the ASR gate needs, so no service definition enables it."""
    text = json.dumps(load(path)["services"]).lower()
    assert "mtp" not in text
    assert "--mmproj-offload" not in text and "--no-mmproj" not in text


def test_both_stacks_use_identical_container_names():
    """Docker refuses a second stack because the container names collide."""
    names = {merged(profile, "aevra-llama")["container_name"] for profile in PROFILES}
    assert names == {"aevra-llama"}
    # aevra-app stays reserved: a stack started before option A still has an app container.
    assert set(aevra_stack.CONTAINERS) == {"aevra-llama", "aevra-app"}


@pytest.mark.parametrize("profile", PROFILES)
def test_model_projector_and_alias_equal_models_yaml(profile):
    """The served model, projector and alias are exactly the configured profile's."""
    command = merged(profile, "aevra-llama")["command"]
    assert flag(command, "--model") == model_flag(profile)
    assert flag(command, "--mmproj") == model_path(profile, "mmproj_path")
    assert flag(command, "--alias") == MODELS[profile]["name"]
    inference = MODELS[profile]["inference"]
    assert flag(command, "--ctx-size") == CTX_SIZE_VALUE
    assert inference["context_size"] == CONTEXT_SIZE
    # models.yaml still says parallel: 1. The voice manifest pins that file, so the number of
    # places lives in apps/harness/core_pool.py (ADR-258).
    assert flag(command, "--reasoning") == inference["reasoning"]
    assert flag(command, "--port") == str(inference["port"])
    assert flag(command, "--host") == inference["host"]


@pytest.mark.parametrize("profile", PROFILES)
def test_model_mounts_are_read_only_at_identical_paths(profile):
    """Only the model and projector are mounted, read-only, with source equal to target."""
    volumes = merged(profile, "aevra-llama")["volumes"]
    expected = {model_path(profile, "path"), model_path(profile, "mmproj_path")}
    assert {v["source"] for v in volumes} == expected
    for volume in volumes:
        assert volume["type"] == "bind" and volume["read_only"] is True
        assert volume["source"] == volume["target"]
        assert volume["bind"] == {"create_host_path": False}


@pytest.mark.parametrize("profile", PROFILES)
def test_llama_hardening_and_exact_security_options(profile):
    """llama drops every capability on a read-only root and keeps default seccomp and AppArmor."""
    llama = merged(profile, "aevra-llama")
    assert llama["read_only"] is True
    assert llama["cap_drop"] == ["ALL"] and "cap_add" not in llama
    assert "privileged" not in llama and "devices" not in llama
    assert llama["user"] == (
        "${AEVRA_UID:?set by aevra-stack}:${AEVRA_GID:?set by aevra-stack}"
    )
    assert llama["gpus"] == "all"
    assert llama["security_opt"] == ["no-new-privileges:true"]
    assert llama["tmpfs"] == ["/tmp:size=64m,mode=1777"]
    for key in ("pid", "ipc", "userns_mode", "shm_size", "env_file"):
        assert key not in llama


@pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda p: p.parent.name)
def test_no_app_container_relaxations_remain(path):
    """seccomp/AppArmor/systempaths unconfined and pid: host were app-only; none survive option A."""
    text = path.read_text()
    data = load(path)
    for relaxation in APP_ONLY_RELAXATIONS:
        assert relaxation not in text
    for service in data["services"].values():
        assert "pid" not in service and "env_file" not in service
        assert "aevra-stack:local" not in json.dumps(service)


SECRET = re.compile(
    r"(?i)(password|passwd|secret|token|api[_-]?key|database_url|qdrant|vault)\s*[:=]\s*\S"
    r"|[a-z]+://[^\s/:]+:[^\s@]+@"
)


@pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda p: p.parent.name)
def test_compose_files_hold_no_literal_secrets(path):
    """No credential, connection string or secret-bearing key is written into a compose file."""
    text = path.read_text()
    assert not SECRET.search(text)
    data = load(path)
    for service in data["services"].values():
        for key in service.get("environment", {}):
            assert not aevra_stack.locked_key(key) or key.startswith(
                ("AEVRA_", "ASSISTANT_", "NVIDIA_", "PYTHON", "HOME", "TMPDIR", "WEB_")
            )
            assert "DATABASE" not in key and "TOKEN" not in key and "KEY" not in key


def test_env_templates_hold_placeholders_only():
    """stack.env.example names exactly the guard's keys; common.env.example sets nothing."""
    stack = aevra_stack.parse_env((STACKS / "stack.env.example").read_text(), "invalid")
    assert set(stack) == set(aevra_stack.REQUIRED_KEYS + aevra_stack.OPTIONAL_KEYS)
    for key in (
        "AEVRA_ROOT",
        "AEVRA_STATE_DIR",
        "AEVRA_SECRETS_DIR",
        "AEVRA_PRINCIPALS_FILE",
    ):
        assert "<owner>" in stack[key]
    common = aevra_stack.parse_env(
        (STACKS / "common.env.example").read_text(), "invalid"
    )
    assert common == {}
    commented = re.findall(
        r"^#\s*([A-Z_]+)=(.*)$", (STACKS / "common.env.example").read_text(), re.M
    )
    assert commented, "the template should show optional keys"
    for key, value in commented:
        assert not aevra_stack.locked_key(key)
        assert not SECRET.search(f"{key}=x") or value.startswith("<")


@pytest.mark.parametrize("profile", PROFILES)
def test_llama_serves_the_stack_profile(profile):
    """The stack's llama serves the profile whose name the guard gives the app as AEVRA_PROFILE."""
    command = merged(profile, "aevra-llama")["command"]
    assert flag(command, "--alias") == MODELS[profile]["name"]
    assert flag(command, "--model") == model_flag(profile)
    assert MODELS[profile]["path"].startswith(f"models/{profile}/")
    inference = MODELS[profile]["inference"]
    assert aevra_stack.MODEL_BASE_URL == (
        f"http://{inference['host']}:{inference['port']}"
    )


def test_voice_roots_cover_the_manifest_template_paths():
    """Every path the voice template binds lies under one of the mounted voice roots."""
    template = ROOT / "data/backups/d74-main-integration-adr178/manifest-template.json"
    if not template.is_file():
        pytest.skip("private voice template not present")
    value = json.loads(template.read_text())
    roots = [str(ROOT / "data/backups" / r) for r in aevra_stack.VOICE_ROOTS]
    for path in list(value["paths"].values()) + list(value["inventory"]):
        assert any(path == r or path.startswith(r + "/") for r in roots), path


@pytest.mark.parametrize("profile", PROFILES)
def test_llama_healthcheck(profile):
    """llama is probed on /health by bash; the guard polls the native app's /healthz itself."""
    llama = merged(profile, "aevra-llama")
    assert "depends_on" not in llama
    test = llama["healthcheck"]["test"]
    assert test[:3] == ["CMD", "bash", "-c"]
    assert "/dev/tcp/127.0.0.1/8080" in test[3] and "GET /health " in test[3]
    assert "' 200 '" in test[3]
    assert llama["stop_grace_period"] == "30s"


def test_images_match_the_guard_and_the_llama_build():
    """The guard checks the image the stacks run; llama is the native runtime's commit."""
    llama = merged("core", "aevra-llama")["image"]
    assert (llama,) == aevra_stack.IMAGES
    commit = re.search(
        r"LLAMA_COMMIT=([0-9a-f]{40})", (ROOT / "docker/llama.Dockerfile").read_text()
    ).group(1)
    assert llama == "local-assistant/llama-cuda:" + commit[:9]
    assert merged("unrestricted", "aevra-llama")["image"] == llama
    # The optional app image keeps its tag in the Dockerfile header; the guard never requires it.
    dockerfile = (ROOT / "docker/aevra-stack.Dockerfile").read_text()
    assert f"-t {aevra_stack.APP_IMAGE} " in dockerfile
    assert aevra_stack.APP_IMAGE not in aevra_stack.IMAGES


def test_gitignore_keeps_stack_env_files_out_of_git():
    """Real env files are ignored while the templates stay tracked."""
    if shutil.which("git") is None or not (ROOT / ".git").exists():
        pytest.skip("git checkout required")
    ignored = ["stacks/stack.env", "stacks/common.env", "stacks/aevra-core-stack/.env"]
    ignored.append("stacks/aevra-unrestricted-stack/app.env")
    tracked = ["stacks/stack.env.example", "stacks/common.env.example"]
    for path in ignored:
        assert (
            subprocess.run(["git", "check-ignore", "-q", path], cwd=ROOT).returncode
            == 0
        )
    for path in tracked:
        assert (
            subprocess.run(["git", "check-ignore", "-q", path], cwd=ROOT).returncode
            == 1
        )


def compose_config(profile, tmp_path, **overrides):
    """Run docker compose config with placeholder values; it never contacts a container."""
    secrets = tmp_path / "secrets"
    secrets.mkdir(exist_ok=True)
    (secrets / "common.env").write_text("")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "AEVRA_ROOT": str(ROOT),
        "AEVRA_UID": "1000",
        "AEVRA_GID": "1000",
        "AEVRA_STATE_DIR": str(tmp_path / "state"),
        "AEVRA_SECRETS_DIR": str(secrets),
        "AEVRA_PRINCIPALS_FILE": str(tmp_path / "principals.json"),
        "AEVRA_CTX_SIZE": str(CONTEXT_SIZE),
    }
    env.update(overrides)
    env = {k: v for k, v in env.items() if v is not None}
    return subprocess.run(
        ["docker", "compose", "-f", str(stack_file(profile)), "--env-file", os.devnull]
        + ["config", "--format", "json"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


docker_compose = pytest.mark.skipif(
    shutil.which("docker") is None, reason="docker CLI not installed"
)


@docker_compose
@pytest.mark.parametrize("profile", PROFILES)
def test_docker_compose_config_merges_the_stack(profile, tmp_path):
    """The engine's own merge keeps hardening, mounts and the profile (validation only, no up)."""
    result = compose_config(profile, tmp_path)
    assert result.returncode == 0, result.stderr
    services = json.loads(result.stdout)["services"]
    assert set(services) == {"aevra-llama"}
    llama = services["aevra-llama"]
    assert llama["security_opt"] == ["no-new-privileges:true"]
    assert llama["network_mode"] == "host" and "pid" not in llama
    assert (
        llama["command"][llama["command"].index("--alias") + 1]
        == MODELS[profile]["name"]
    )
    assert llama["container_name"] == "aevra-llama"
    command = llama["command"]
    assert command[command.index("--ctx-size") + 1] == str(CONTEXT_SIZE) == "32768"
    assert {v["target"] for v in llama["volumes"]} == {
        f"{ROOT}/{MODELS[profile]['path']}",
        f"{ROOT}/{MODELS[profile]['mmproj_path']}",
    }


@docker_compose
@pytest.mark.parametrize(
    "missing", ["AEVRA_ROOT", "AEVRA_UID", "AEVRA_GID", "AEVRA_CTX_SIZE"]
)
@pytest.mark.parametrize("profile", PROFILES)
def test_docker_compose_config_refuses_missing_guard_values(missing, profile, tmp_path):
    """Running compose by hand without the guard's values fails before anything starts."""
    result = compose_config(profile, tmp_path, **{missing: None})
    assert result.returncode != 0
    assert missing in result.stderr


@docker_compose
@pytest.mark.parametrize("profile", PROFILES)
def test_docker_compose_config_refuses_an_empty_context_size(profile, tmp_path):
    """An empty value would let llama pick the model's full training context; :? refuses it."""
    result = compose_config(profile, tmp_path, AEVRA_CTX_SIZE="")
    assert result.returncode != 0
    assert "AEVRA_CTX_SIZE" in result.stderr


@docker_compose
@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("size", sorted(CONTEXT_LADDER))
def test_docker_compose_config_passes_every_ladder_rung_through(
    profile, size, tmp_path
):
    """The prepared rungs reach --ctx-size unchanged; nothing else in the command moves."""
    base = compose_config(profile, tmp_path)
    rung = compose_config(profile, tmp_path, AEVRA_CTX_SIZE=str(size))
    assert base.returncode == rung.returncode == 0, rung.stderr
    before = json.loads(base.stdout)["services"]["aevra-llama"]["command"]
    after = json.loads(rung.stdout)["services"]["aevra-llama"]["command"]
    index = after.index("--ctx-size") + 1
    assert after[index] == str(size)
    assert after[:index] + after[index + 1 :] == before[:index] + before[index + 1 :]


def test_the_app_books_what_the_places_of_both_stacks_share():
    """Another number in the app would leave places unused or let them overfill the memory."""
    assert POOL_TOKENS == CONTEXT_SIZE
    for profile in PROFILES:
        command = merged(profile, "aevra-llama")["command"]
        assert flag(command, "--parallel") == str(PLACES)
        assert command.count("--kv-unified") == (PLACES > 1)


def test_context_size_has_one_value_across_the_stack():
    """compose, presets, models.yaml and the guard agree, and the value is still 32768 (QW7)."""
    assert CONTEXT_SIZE == 32768
    assert aevra_stack.app_context_size(ROOT) == CONTEXT_SIZE
    assert {MODELS[p]["inference"]["context_size"] for p in PROFILES} == {CONTEXT_SIZE}
    for path in COMPOSE_FILES[1:]:
        text = path.read_text()
        assert text.count("--ctx-size") == 1 and text.count("AEVRA_CTX_SIZE") == 1
        assert not re.search(r'"\d+"\s*\n\s*- --parallel', text)


# Literal mirrors of the context size outside the stack: src/ must not import apps/, the browser
# assets are static, and the voice checks compare a running CORE. A rung change must update them.
CONTEXT_MIRRORS = (
    ("src/infrastructure/voice/core.py", r'"--ctx-size": "(\d+)"'),
    ("src/infrastructure/voice/core.py", r'\["n_ctx"\] != (\d+)'),
    ("src/infrastructure/voice/native.py", r'meta\.get\("context_size"\) != (\d+)'),
    ("apps/voice_trial/native.py", r'meta\.get\("context_size"\) != (\d+)'),
    ("apps/harness/static/aevra/ui/composer.js", r"context_size \|\| (\d+);"),
)


@pytest.mark.parametrize(("path", "pattern"), CONTEXT_MIRRORS, ids=str)
def test_context_size_mirrors_equal_the_stack_parameter(path, pattern):
    """Every literal copy of the context size names the stack parameter's value."""
    matches = re.findall(pattern, (ROOT / path).read_text(encoding="utf-8"))
    assert len(matches) == 1, path
    value = "".join(matches[0]) if isinstance(matches[0], tuple) else matches[0]
    assert int(value) == CONTEXT_SIZE


def test_browser_props_report_the_stack_parameter():
    """The pinned llama UI's /props context follows CONTEXT_SIZE instead of a literal."""
    source = (ROOT / "apps/harness/browser.py").read_text(encoding="utf-8")
    assert "n_ctx=CONTEXT_SIZE," in source and "n_ctx=32768" not in source


def test_voice_off_reasons_agree_between_guard_status_and_ui():
    """The guard's reasons are exactly what /status passes on and the UI explains."""
    from apps.harness.routes import VOICE_OFF_REASONS

    script = (ROOT / "apps/harness/static/aevra/voice/voice.js").read_text()
    ui = re.search(r"export const VOICE_OFF_REASONS = \[([^\]]*)\]", script).group(1)
    assert set(aevra_stack.VOICE_OFF_REASONS) == VOICE_OFF_REASONS
    assert set(re.findall(r'"([a-z_]+)"', ui)) == VOICE_OFF_REASONS
    for reason in VOICE_OFF_REASONS:
        assert f"off_{reason}:" in script


def test_runbook_documents_the_parameter_and_every_rung():
    """The runbook names the refusals, the variable and each rung's budgets as in the code."""
    text = (ROOT / "docs/AEVRA_STACKS_RUNBOOK.md").read_text(encoding="utf-8")
    section = text[text.index("## 15. Context size") :]
    for word in ("context_size_invalid", "context_size_mismatch", "AEVRA_CTX_SIZE"):
        assert word in text
    assert "q8_0" in section and "prepared, not applied" in section
    for size, (fast, balanced, deep) in CONTEXT_LADDER.items():
        row = "| " + f"{size:,}".replace(",", " ") + " | f16 |"
        line = next(x for x in section.splitlines() if row in x)
        budgets = f"| {fast} | {balanced[0]} / {balanced[1]} | {deep[0]} / {deep[1]} |"
        assert line.endswith(budgets), line
