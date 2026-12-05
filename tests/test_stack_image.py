"""Check the ADR-201 stack image definition statically and the image audit script on built fixtures."""

import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
DOCKERFILE = ROOT / "docker/aevra-stack.Dockerfile"
WEB_DOCKERFILE = ROOT / "docker/aevra-web.Dockerfile"
DOCKERIGNORE = ROOT / ".dockerignore"
AUDIT = ROOT / "scripts/audit_stack_image.sh"
ADR = ROOT / "docs/ADR/201-aevra-core-and-unrestricted-stacks.md"
ADR_PACKAGES = {
    "python3.12",
    "bubblewrap",
    "util-linux",
    "tini",
    "poppler-utils",
    "ffmpeg",
    "git",
    "libsndfile1",
    "libgomp1",
    "ca-certificates",
}
PACKAGES = ADR_PACKAGES | {"tesseract-ocr", "tesseract-ocr-eng"}
VOICE_VENVS = (
    "data/backups/d68-asr-evaluation/venv",
    "data/backups/d69-vad-evaluation/venv",
    "data/backups/d74-cuda-asr-sdk-first/venv",
    "data/backups/d74-vi-approved-campaign-20261103/venv",
)
TTS_VENV = VOICE_VENVS[3]
SITE = "lib/python3.12/site-packages"
PYTHON = Path(os.path.realpath(sys.executable))
needs_gcc = pytest.mark.skipif(
    shutil.which("gcc") is None, reason="gcc builds the ELF fixtures"
)


def instructions():
    """Return Dockerfile instructions with continuation lines joined and comments dropped."""
    joined, current = [], ""
    for line in DOCKERFILE.read_text().splitlines():
        if not current and (not line.strip() or line.lstrip().startswith("#")):
            continue
        current += line.rstrip("\\").strip() + " "
        if not line.endswith("\\"):
            joined.append(current.strip())
            current = ""
    return joined


def of_kind(kind):
    """Return the arguments of every instruction of one kind, in order."""
    return [
        line.split(None, 1)[1]
        for line in instructions()
        if line.split(None, 1)[0] == kind
    ]


def dockerignore_rules():
    """Return the non-comment .dockerignore rules in order."""
    return [
        line.strip()
        for line in DOCKERIGNORE.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]


def test_every_base_image_is_pinned_by_a_required_digest():
    lines = instructions()
    first_from = next(i for i, line in enumerate(lines) if line.startswith("FROM "))
    global_args = [
        line.split(None, 1)[1] for line in lines[:first_from] if line.startswith("ARG ")
    ]
    assert global_args == ["UBUNTU_DIGEST", "UV_DIGEST"]
    froms = of_kind("FROM")
    assert froms == [
        "ghcr.io/astral-sh/uv:0.9.13@sha256:${UV_DIGEST} AS uv",
        "ubuntu:24.04@sha256:${UBUNTU_DIGEST}",
    ]
    assert all("latest" not in value for value in froms)


def test_uv_version_matches_the_web_image_and_the_audit():
    web = re.search(r"uv==([0-9.]+)", WEB_DOCKERFILE.read_text()).group(1)
    stack = re.search(r"astral-sh/uv:([0-9.]+)@", DOCKERFILE.read_text()).group(1)
    audit = re.search(r'UV_VERSION="([0-9.]+)"', AUDIT.read_text()).group(1)
    assert web == stack == audit == "0.9.13"
    assert "COPY --from=uv /uv /uvx /usr/local/bin/" in instructions()


def test_package_list_is_exact_and_covers_the_adr():
    runs = [value for value in of_kind("RUN") if "apt-get install" in value]
    assert len(runs) == 1
    run = runs[0]
    assert "apt-get install -y --no-install-recommends" in run
    assert run.endswith("rm -rf /var/lib/apt/lists/*")
    listed = run.split("--no-install-recommends", 1)[1].split("&&", 1)[0].split()
    assert len(listed) == len(set(listed))
    assert set(listed) == PACKAGES
    adr_line = next(
        line
        for line in ADR.read_text().splitlines()
        if "aevra-stack.Dockerfile` adds" in line
    )
    quoted = re.findall(r"`([^`]+)`", adr_line)
    assert quoted[1] == "ubuntu:24.04@sha256:<pin>"
    assert {quoted[2], *quoted[3].split()} == ADR_PACKAGES


def test_image_is_non_root_with_tini_and_runs_the_tools_audit_at_build():
    users = of_kind("USER")
    assert users == ["1000:1000"]
    lines = instructions()
    assert lines.index("USER 1000:1000") > max(
        i for i, line in enumerate(lines) if line.startswith("RUN ")
    )
    assert of_kind("ENTRYPOINT") == ['["/usr/bin/tini", "--"]']
    assert of_kind("CMD") == [
        '["/usr/local/bin/aevra-audit-stack-image", "--tools-only"]'
    ]
    audit_run = lines.index("RUN /usr/local/bin/aevra-audit-stack-image --tools-only")
    install = next(i for i, line in enumerate(lines) if "apt-get install" in line)
    uv_copy = lines.index("COPY --from=uv /uv /uvx /usr/local/bin/")
    assert install < uv_copy < audit_run
    assert (
        "COPY --chmod=0755 scripts/audit_stack_image.sh /usr/local/bin/aevra-audit-stack-image"
        in lines
    )


def test_environment_keeps_uv_offline_and_temp_files_in_shared_memory():
    env = " ".join(of_kind("ENV"))
    for setting in (
        "PYTHONDONTWRITEBYTECODE=1",
        "TMPDIR=/dev/shm",
        "UV_OFFLINE=1",
        "UV_NO_CACHE=1",
        "UV_PYTHON=/usr/bin/python3.12",
        "UV_PYTHON_DOWNLOADS=never",
    ):
        assert setting in env
    assert "DEBIAN_FRONTEND" not in env
    assert "ARG DEBIAN_FRONTEND=noninteractive" in instructions()


def test_app_sources_are_copied_but_no_local_state_or_secret():
    copies = [value for value in of_kind("COPY") if not value.startswith("--")]
    sources = {part for value in copies for part in value.split()[:-1]}
    assert sources == {
        "pyproject.toml",
        "uv.lock",
        "alembic.ini",
        "apps",
        "src",
        "configs",
        "scripts",
        "migrations",
    }
    text = DOCKERFILE.read_text()
    for forbidden in (".venv", "data/", "models", ".env", "vault", "principals"):
        assert all(forbidden not in value for value in copies)
    assert "uv sync" not in text and "pip install" not in text
    assert "chmod -R a+rX,go-w /opt/aevra" in text


def test_dockerignore_allowlists_only_buildable_sources_and_denies_secrets_last():
    rules = dockerignore_rules()
    assert rules[0] == "*"
    allowed = {rule[1:].rstrip("/") for rule in rules if rule.startswith("!")}
    assert allowed == {
        "pyproject.toml",
        "uv.lock",
        "alembic.ini",
        "apps",
        "src",
        "configs",
        "scripts",
        "migrations",
    }
    last_allow = max(i for i, rule in enumerate(rules) if rule.startswith("!"))
    for deny in (
        "**/.env",
        "**/.env.*",
        "**/*.env",
        "**/vault-init*.json",
        "**/principals*.json",
    ):
        assert rules.index(deny) > last_allow
    for path in (DOCKERFILE, WEB_DOCKERFILE):
        for line in path.read_text().splitlines():
            if line.startswith("COPY ") and "--from=" not in line:
                for source in line.split()[1:-1]:
                    if not source.startswith("--"):
                        assert source.split("/", 1)[0] in allowed, (path.name, source)


def test_web_image_definition_is_unchanged_in_shape():
    text = WEB_DOCKERFILE.read_text()
    assert text.startswith("FROM python:3.12-slim\n")
    assert "COPY scripts" not in text and "COPY migrations" not in text


def test_audit_script_is_executable_bash_that_parses():
    mode = AUDIT.stat().st_mode
    # CI runners check out with umask 027, so only the owner's execute bit is guaranteed.
    assert mode & stat.S_IXUSR
    assert AUDIT.read_text().startswith("#!/usr/bin/env bash\n")
    subprocess.run(["bash", "-n", str(AUDIT)], check=True)
    text = AUDIT.read_text()
    for tool in ("python3.12", "bwrap", "taskset", "prlimit", "pdftoppm", "ffmpeg"):
        assert f"/usr/bin/{tool}" in text
    assert re.search(r'PYTHON_VERSION="3\.12\.3"', text)


# Audit behaviour on fixtures.


def run_audit(tmp_path, *args, env=None, timeout=60):
    """Run the audit with a minimal environment and private TMPDIR, returning the completed process."""
    scratch = tmp_path / "tmp"
    scratch.mkdir(exist_ok=True)
    base = {"PATH": "/usr/bin:/bin", "TMPDIR": str(scratch), "LANG": "C.UTF-8"}
    base.update(env or {})
    return subprocess.run(
        [str(AUDIT), *args],
        env=base,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def summary(result):
    """Parse the final summary line into a dict."""
    line = result.stdout.strip().splitlines()[-1]
    assert line.startswith("stack_image_audit result=")
    return dict(part.split("=", 1) for part in line.split()[1:])


def make_venv(path, version="3.12.3", home="/usr/bin", python=None):
    """Create a minimal venv shape bound like the D74 venvs."""
    (path / SITE).mkdir(parents=True)
    (path / "bin").mkdir()
    (path / "pyvenv.cfg").write_text(
        f"home = {home}\nimplementation = CPython\nversion_info = {version}\n"
        "include-system-site-packages = false\n"
    )
    if python is None:
        (path / "bin/python").symlink_to(PYTHON)
    else:
        script = path / "bin/python"
        script.write_text(f"#!/bin/sh\necho {python}\n")
        script.chmod(0o755)
    return path


def compile_library(build, name, body, *flags):
    """Build one shared object from C source with gcc."""
    source = build / f"{name}.c"
    source.write_text(body)
    output = build / name
    subprocess.run(
        ["gcc", "-shared", "-fPIC", "-o", str(output), str(source), *flags],
        check=True,
        capture_output=True,
    )
    return output


def dependent_pair(build, soname="libdep.so", runpath=None):
    """Build libuser.so that needs a library with the given soname; return (user, dependency)."""
    build.mkdir(exist_ok=True)
    dependency = compile_library(
        build, soname, "int dep(void) { return 1; }\n", f"-Wl,-soname,{soname}"
    )
    flags = ["-Wl,--no-as-needed", str(dependency)]
    if runpath:
        flags.append(f"-Wl,-rpath,{runpath}")
    user = compile_library(
        build, "libuser.so", "int dep(void);\nint use(void) { return dep(); }\n", *flags
    )
    return user, dependency


@pytest.fixture
def python_3123():
    """Require the system interpreter the venv fixtures bind to."""
    out = subprocess.run(
        [str(PYTHON), "-V"], capture_output=True, text=True, check=True
    ).stdout
    if out.strip() != "Python 3.12.3":
        pytest.skip("fixtures bind to a system Python 3.12.3")


@needs_gcc
def test_resolved_and_shipped_libraries_pass(tmp_path, python_3123):
    venv = make_venv(tmp_path / "venv")
    user, dependency = dependent_pair(tmp_path / "build")
    package = venv / SITE / "pkg"
    package.mkdir()
    shutil.copy(user, package / "libuser.so")
    (venv / SITE / "pkg.libs").mkdir()
    shutil.copy(dependency, venv / SITE / "pkg.libs/libdep.so")
    (package / "notes.so").write_text("not an ELF file\n")

    result = run_audit(tmp_path, "--skip-tools", "--venv", str(venv))

    assert result.returncode == 0, result.stdout + result.stderr
    values = summary(result)
    assert values["result"] == "pass"
    assert values["internal"] == "1"
    assert values["missing"] == "0"
    # libdep.so has no DT_NEEDED entry, which ldd reports as statically linked.
    assert values["static"] == "1"
    assert values["not_elf"] == "1"
    assert values["shared_objects"] == "3"
    assert values["test_override"] == "0"
    assert f"venv={venv} status=ok" in result.stdout


@needs_gcc
def test_missing_system_library_fails_with_file_and_soname(tmp_path, python_3123):
    venv = make_venv(tmp_path / "venv")
    user, _ = dependent_pair(tmp_path / "build", soname="libgone.so.7")
    (venv / SITE / "pkg").mkdir()
    shutil.copy(user, venv / SITE / "pkg/libuser.so")

    result = run_audit(tmp_path, "--skip-tools", "--venv", str(venv))

    assert result.returncode == 1
    assert (
        f"library=missing venv={venv} file={SITE}/pkg/libuser.so needs=libgone.so.7"
        in result.stdout
    )
    assert "status=fail detail=libraries_missing" in result.stdout
    assert summary(result)["missing"] == "1"


@needs_gcc
def test_optional_plugins_are_counted_but_do_not_fail(tmp_path, python_3123):
    venv = make_venv(tmp_path / "venv")
    user, _ = dependent_pair(tmp_path / "build", soname="libucp.so.99")
    plugins = venv / SITE / "nvidia/nvshmem/lib"
    plugins.mkdir(parents=True)
    shutil.copy(user, plugins / "nvshmem_transport_ucx.so.3")
    # The same dependency outside the plugin allowlist is a real failure.
    (venv / SITE / "nvidia/other").mkdir(parents=True)
    shutil.copy(user, venv / SITE / "nvidia/other/libuser.so")

    result = run_audit(tmp_path, "--skip-tools", "--venv", str(venv))

    values = summary(result)
    assert values["optional"] == "1"
    assert values["missing"] == "1"
    assert "file=lib/python3.12/site-packages/nvidia/other/libuser.so" in result.stdout
    assert "nvshmem_transport_ucx" not in result.stdout


@needs_gcc
def test_driver_libraries_pass_unless_required(tmp_path, python_3123):
    venv = make_venv(tmp_path / "venv")
    user, _ = dependent_pair(tmp_path / "build", soname="libnvidia-aevra-test.so.1")
    shutil.copy(user, venv / SITE / "libuser.so")

    relaxed = run_audit(tmp_path, "--skip-tools", "--venv", str(venv))
    strict = run_audit(
        tmp_path, "--skip-tools", "--require-driver", "--venv", str(venv)
    )

    assert relaxed.returncode == 0 and summary(relaxed)["driver"] == "1"
    assert strict.returncode == 1 and summary(strict)["missing"] == "1"
    assert "needs=libnvidia-aevra-test.so.1" in strict.stdout


@needs_gcc
def test_missing_symbol_version_fails(tmp_path, python_3123):
    build = tmp_path / "build"
    build.mkdir()
    newer = build / "newer.map"
    newer.write_text("VER_1 { global: f1; local: *; };\nVER_2 { global: f2; } VER_1;\n")
    older = build / "older.map"
    older.write_text("VER_1 { global: f1; f2; local: *; };\n")
    body = "int f1(void) { return 1; }\nint f2(void) { return 2; }\n"
    compile_library(
        build,
        "libver.so",
        body,
        "-Wl,-soname,libver.so",
        f"-Wl,--version-script,{newer}",
    )
    user = compile_library(
        build,
        "libuser.so",
        "int f2(void);\nint use(void) { return f2(); }\n",
        str(build / "libver.so"),
        "-Wl,-rpath,$ORIGIN/../pkg.libs",
    )
    old = build / "old"
    old.mkdir()
    old_library = compile_library(
        old, "libver.so", body, "-Wl,-soname,libver.so", f"-Wl,--version-script,{older}"
    )
    venv = make_venv(tmp_path / "venv")
    (venv / SITE / "pkg").mkdir()
    (venv / SITE / "pkg.libs").mkdir()
    shutil.copy(user, venv / SITE / "pkg/libuser.so")
    shutil.copy(old_library, venv / SITE / "pkg.libs/libver.so")

    result = run_audit(tmp_path, "--skip-tools", "--venv", str(venv))

    assert result.returncode == 1
    assert (
        "file=lib/python3.12/site-packages/pkg/libuser.so needs=VER_2" in result.stdout
    )


@pytest.mark.parametrize(
    ("kwargs", "detail"),
    [
        ({"home": "/usr/local/bin"}, "venv_interpreter_binding"),
        ({"version": "3.12.4"}, "venv_interpreter_binding"),
        ({"python": "3.12.4"}, "venv_interpreter_unusable"),
    ],
)
def test_venv_bound_to_another_interpreter_fails(tmp_path, kwargs, detail, python_3123):
    venv = make_venv(tmp_path / "venv", **kwargs)

    result = run_audit(tmp_path, "--skip-tools", "--venv", str(venv))

    assert result.returncode == 1
    assert f"status=fail detail={detail}" in result.stdout
    assert summary(result)["venvs_failed"] == "1"


def test_missing_or_linked_venv_fails(tmp_path, python_3123):
    real = make_venv(tmp_path / "real")
    (tmp_path / "link").symlink_to(real)

    result = run_audit(
        tmp_path,
        "--skip-tools",
        "--venv",
        str(tmp_path / "absent"),
        "--venv",
        str(tmp_path / "link"),
    )

    assert result.returncode == 1
    assert result.stdout.count("detail=venv_missing") == 2
    assert summary(result)["venvs"] == "2"


def fake_root(tmp_path, skip=()):
    """Create a root holding the repo venv and the four voice venvs."""
    root = tmp_path / "root"
    for relative in (".venv", *VOICE_VENVS):
        if relative not in skip:
            make_venv(root / relative)
    return root


def test_default_targets_are_the_five_venvs(tmp_path, python_3123):
    root = fake_root(tmp_path)

    result = run_audit(tmp_path, "--skip-tools", "--root", str(root))

    assert result.returncode == 0, result.stdout
    assert summary(result)["venvs"] == "5"
    for relative in (".venv", *VOICE_VENVS):
        assert f"venv={relative} status=ok" in result.stdout


def test_default_targets_fail_when_a_voice_venv_is_absent(tmp_path, python_3123):
    root = fake_root(tmp_path, skip={VOICE_VENVS[1]})

    result = run_audit(tmp_path, "--skip-tools", env={"AEVRA_ROOT": str(root)})

    assert result.returncode == 1
    assert f"venv={VOICE_VENVS[1]} status=fail detail=venv_missing" in result.stdout


def test_espeak_reference_requires_the_library(tmp_path, python_3123):
    root = fake_root(tmp_path)
    marker = "private-tts-content-7f3a"
    (root / TTS_VENV / SITE / "g2p.py").write_text(
        f'LIB = "libespeak-ng.so.1"  # {marker}\n'
    )
    sysroot = tmp_path / "sysroot"
    library_dir = sysroot / "usr/lib/x86_64-linux-gnu"
    library_dir.mkdir(parents=True)

    absent = run_audit(
        tmp_path,
        "--skip-tools",
        "--root",
        str(root),
        env={"AEVRA_AUDIT_TEST_SYSROOT": str(sysroot)},
    )
    (library_dir / "libespeak-ng.so.1").write_bytes(b"")
    present = run_audit(
        tmp_path,
        "--skip-tools",
        "--root",
        str(root),
        env={"AEVRA_AUDIT_TEST_SYSROOT": str(sysroot)},
    )

    assert absent.returncode == 1
    assert "needs=libespeak-ng.so.1" in absent.stdout
    assert present.returncode == 0
    assert summary(present)["espeak_references"] == "1"
    assert summary(present)["test_override"] == "1"
    assert marker not in absent.stdout + present.stdout


TOOLS = {
    "usr/bin/python3.12": "echo 'Python 3.12.3'",
    "usr/bin/bwrap": "echo 'bubblewrap 0.9.0'",
    "usr/bin/taskset": "echo 'taskset from util-linux 2.39.3'",
    "usr/bin/prlimit": "echo 'prlimit from util-linux 2.39.3'",
    "usr/bin/pdftoppm": "echo 'pdftoppm version 24.02.0' >&2",
    "usr/bin/ffmpeg": "echo 'ffmpeg version 6.1.1'",
    "usr/bin/ffprobe": "echo 'ffprobe version 6.1.1'",
    "usr/bin/tesseract": (
        'if [ "$1" = --list-langs ]; then printf "List of available languages (2):\\neng\\nosd\\n"; '
        "else echo 'tesseract 5.3.4'; fi"
    ),
    "usr/bin/git": "echo 'git version 2.43.0'",
    "usr/bin/tini": "echo 'tini version 0.19.0'",
    "usr/local/bin/uv": "echo 'uv 0.9.13'",
    "usr/bin/ldd": "echo 'ldd (Ubuntu GLIBC 2.39) 2.39'",
}


def make_sysroot(tmp_path, overrides=None, skip=()):
    """Create fake tools that print the version lines the audit expects."""
    sysroot = tmp_path / "sysroot"
    for relative, body in {**TOOLS, **(overrides or {})}.items():
        if relative in skip:
            continue
        path = sysroot / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
    return sysroot


def tools_audit(tmp_path, sysroot, *args):
    return run_audit(
        tmp_path, "--tools-only", *args, env={"AEVRA_AUDIT_TEST_SYSROOT": str(sysroot)}
    )


def test_tools_audit_passes_with_every_tool(tmp_path):
    result = tools_audit(tmp_path, make_sysroot(tmp_path))

    assert result.returncode == 0, result.stdout
    values = summary(result)
    assert (
        values["mode"] == "tools"
        and values["tools"] == "14"
        and values["tools_failed"] == "0"
    )
    assert values["venvs"] == "0" and values["test_override"] == "1"


@pytest.mark.parametrize("tool", sorted(TOOLS))
def test_each_missing_tool_fails(tmp_path, tool):
    result = tools_audit(tmp_path, make_sysroot(tmp_path, skip={tool}))

    assert result.returncode == 1
    assert "detail=tool_missing" in result.stdout


@pytest.mark.parametrize(
    ("tool", "body", "check"),
    [
        ("usr/bin/python3.12", "echo 'Python 3.12.13'", "python3.12"),
        ("usr/bin/python3.12", "echo 'Python 3.12.3+'", "python3.12"),
        ("usr/local/bin/uv", "echo 'uv 0.9.130'", "uv"),
        ("usr/local/bin/uv", "echo 'uv 0.10.0'", "uv"),
        ("usr/bin/tesseract", "echo 'tesseract 5.3.4'; echo osd", "tesseract_eng"),
    ],
)
def test_wrong_tool_version_fails(tmp_path, tool, body, check):
    result = tools_audit(tmp_path, make_sysroot(tmp_path, {tool: body}))

    assert result.returncode == 1
    assert f"check={check} status=fail detail=tool_version_mismatch" in result.stdout


def test_failing_tool_and_setuid_bwrap_fail(tmp_path):
    sysroot = make_sysroot(tmp_path, {"usr/bin/ffmpeg": "exit 3"})
    bwrap = sysroot / "usr/bin/bwrap"
    bwrap.chmod(0o4755)
    if not bwrap.stat().st_mode & stat.S_ISUID:
        pytest.fail("the fixture filesystem dropped the setuid bit")

    result = tools_audit(tmp_path, sysroot)

    assert "check=ffmpeg status=fail detail=tool_failed" in result.stdout
    assert "check=bwrap_not_setuid status=fail detail=bwrap_setuid" in result.stdout
    assert summary(result)["tools_failed"] == "2"


def test_sandbox_probe_failure_fails(tmp_path):
    sysroot = make_sysroot(
        tmp_path,
        {
            "usr/bin/bwrap": 'if [ "$1" = --version ]; then echo "bubblewrap 0.9.0"; else exit 1; fi'
        },
    )

    result = tools_audit(tmp_path, sysroot, "--sandbox")

    assert result.returncode == 1
    assert "check=bwrap_sandbox status=fail detail=sandbox_failed" in result.stdout
    assert summary(result)["tools"] == "15"


@pytest.mark.parametrize(
    "args",
    [
        ["--tools-only", "--skip-tools"],
        ["--tools-only", "--venv", "/x"],
        ["--tools-only", "--root", "/x"],
        ["--root", "/x", "--venv", "/y"],
        ["--root", "relative", "--skip-tools"],
        ["--venv"],
        ["--unknown"],
    ],
)
def test_usage_errors_exit_2(tmp_path, args):
    result = run_audit(tmp_path, *args)

    assert result.returncode == 2
    assert "usage:" in result.stderr
    assert list((tmp_path / "tmp").iterdir()) == []


def fake_ldd(tmp_path, seconds):
    """Create an ldd stand-in that records its pid and then sleeps."""
    path = tmp_path / "fake-ldd"
    path.write_text(f'#!/bin/sh\necho $$ > "$LDD_MARKER"\nexec sleep {seconds}\n')
    path.chmod(0o755)
    return path


def library_venv(tmp_path):
    venv = make_venv(tmp_path / "venv")
    (venv / SITE / "libany.so").write_bytes(b"\x7fELF")
    return venv


def test_hanging_ldd_is_bounded(tmp_path, python_3123):
    venv = library_venv(tmp_path)
    env = {
        "AEVRA_AUDIT_TEST_LDD": str(fake_ldd(tmp_path, 30)),
        "AEVRA_AUDIT_LDD_TIMEOUT": "1",
        "LDD_MARKER": str(tmp_path / "pid"),
    }
    started = time.monotonic()

    result = run_audit(tmp_path, "--skip-tools", "--venv", str(venv), env=env)

    assert time.monotonic() - started < 15
    assert result.returncode == 1
    assert (
        "file=lib/python3.12/site-packages/libany.so needs=ldd_timeout" in result.stdout
    )
    assert summary(result)["test_override"] == "1"


def wait_for(predicate, limit=10.0):
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize(
    ("sent", "code"), [(signal.SIGTERM, 143), (signal.SIGINT, 130)]
)
def test_signal_stops_ldd_and_removes_scratch(tmp_path, sent, code, python_3123):
    venv = library_venv(tmp_path)
    marker = tmp_path / "pid"
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    env = {
        "PATH": "/usr/bin:/bin",
        "TMPDIR": str(scratch),
        "AEVRA_AUDIT_TEST_LDD": str(fake_ldd(tmp_path, 120)),
        "AEVRA_AUDIT_LDD_TIMEOUT": "300",
        "LDD_MARKER": str(marker),
    }
    process = subprocess.Popen(
        [str(AUDIT), "--skip-tools", "--venv", str(venv)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert wait_for(lambda: marker.exists() and marker.read_text().strip())
        child = int(marker.read_text())
        process.send_signal(sent)
        # The fake ldd sleeps 120 s, so 30 s still proves the signal stopped it; 10 s
        # was exceeded once under full-suite load (2026-12-05).
        stdout, _ = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()

    assert process.returncode == code
    assert stdout.strip().splitlines()[-1] == "stack_image_audit result=interrupted"
    assert wait_for(
        lambda: not Path(f"/proc/{child}").exists() or _zombie(child), limit=5
    )
    assert list(scratch.iterdir()) == []


def _zombie(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1].startswith("Z")
    except (FileNotFoundError, IndexError):
        return True
