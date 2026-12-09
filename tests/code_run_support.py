"""Shared fixtures of the code.run tests: a minimal venv and probed runners on the real bwrap."""

import asyncio
import os
import shutil
import subprocess
from dataclasses import replace

import pytest

from src.infrastructure.code_sandbox import BWRAP, CodePolicy, CodeRunner, run_code

PYTHON = "/usr/bin/python3.12"
# Shorter limits for the resource cases; every other value stays the production policy.
FAST = replace(CodePolicy(), wall_seconds=6, cpu_soft_seconds=2, cpu_hard_seconds=3)


def sandbox_available():
    """True when the host has bwrap, prlimit and the pinned interpreter."""
    return all(
        os.path.isfile(path) and os.access(path, os.X_OK)
        for path in (BWRAP, "/usr/bin/prlimit", PYTHON)
    )


requires_sandbox = pytest.mark.skipif(
    not sandbox_available(), reason="bwrap, prlimit or python3.12 missing"
)


def make_minimal_venv(path):
    """Create a package-free venv on the pinned interpreter, owner-writable only."""
    subprocess.run(
        [PYTHON, "-m", "venv", "--without-pip", str(path)],
        check=True,
        env={"PATH": "/usr/bin", "LANG": "C.UTF-8"},
    )
    for directory, names, files in os.walk(path):
        os.chmod(directory, 0o755)
        for name in files:
            target = os.path.join(directory, name)
            if not os.path.islink(target):
                os.chmod(target, os.stat(target).st_mode & ~0o022)
    return path


@pytest.fixture(scope="session")
def minimal_venv(tmp_path_factory):
    """One minimal venv per session (the escape suite never depends on the real venv)."""
    if not sandbox_available():
        pytest.skip("bwrap, prlimit or python3.12 missing")
    return make_minimal_venv(tmp_path_factory.mktemp("code-venv") / "venv")


def sandboxed(venv, code, inputs=(), policy=FAST, stop=None):
    """Run one program synchronously on the real sandbox."""
    import threading

    return run_code(policy, venv, code, inputs, stop or threading.Event())


async def probed_runner(venv, policy=FAST, **options):
    """Return a CodeRunner on ``venv`` (manifest check off) that passed its probe."""
    runner = CodeRunner(venv, policy=policy, verify_manifest=False, **options)
    assert await runner.probe(), runner.reason
    return runner


def run_probed(venv, policy=FAST):
    """Synchronous helper for fixtures: a probed runner."""
    return asyncio.run(probed_runner(venv, policy))


def real_venv():
    """Return the configured real venv, or fail unless AEVRA_CODE_VENV_OPTIONAL=1 skips."""
    from src.infrastructure.code_sandbox import DEFAULT_VENV, readiness

    venv = os.environ.get("ASSISTANT_CODE_VENV") or str(DEFAULT_VENV)
    ready, reason = readiness(venv)
    if not ready:
        message = f"real code venv not ready ({reason}); run scripts/setup_code_venv.py"
        if os.environ.get("AEVRA_CODE_VENV_OPTIONAL") == "1":
            pytest.skip(message)
        pytest.fail(message)
    return venv


def uv_available():
    """True when uv is on PATH."""
    return shutil.which("uv") is not None
