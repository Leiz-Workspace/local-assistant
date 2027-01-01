"""Provide private authentication files for HTTP tests without runtime credential bypasses."""

import hashlib
import json
import logging
import os
import secrets
from uuid import uuid4

import pytest

from src.application.services.special_literals import reset_binding_for_tests
from tests.private_roots import (
    DATABASE,
    restored,
    temporary_home,
    without_private_settings,
)

logger = logging.getLogger(__name__)
# Budget for the one fixture template build per test run, not for any code under test.
CHECK_RUNTIME_TEMPLATE_SECONDS = 600
# The owner's home while the tests run; its GPU job folder belongs to the running app.
OWNER_HOME = os.environ.get("HOME", "")


@pytest.fixture(scope="session", autouse=True)
def private_data_out_of_reach(tmp_path_factory):
    """Run the session without the owner's database, files, settings and home directory."""
    root = tmp_path_factory.mktemp("private-roots")
    with without_private_settings(root), temporary_home(root):
        yield


@pytest.fixture(autouse=True)
def database_only_when_asked(private_data_out_of_reach):
    """Take the real database away again after a test that asked for it."""
    with restored((DATABASE,)):
        yield


@pytest.fixture(autouse=True)
def unrecorded_special_literal_binding():
    """Start and end every test unrecorded, because application startup records the model binding process-wide."""
    reset_binding_for_tests()
    yield
    reset_binding_for_tests()


def without_env(*names):
    """Remove variables for one test and restore them afterwards.

    Autouse fixtures must not request ``monkeypatch``: doing so makes the shared monkeypatch
    outlive every other fixture, so a test's patches (for example of ``os.fstat``) would still
    be active while those fixtures tear down.
    """
    saved = {name: os.environ.pop(name) for name in names if name in os.environ}
    try:
        yield
    finally:
        for name in names:
            os.environ.pop(name, None)
        os.environ.update(saved)


@pytest.fixture(autouse=True)
def voice_not_requested():
    """Keep harness voice composition opt-in per test, whatever the shell exports (ADR-201 S4)."""
    yield from without_env("ASSISTANT_VOICE_ENABLED", "ASSISTANT_VOICE_OFF_REASON")


@pytest.fixture(autouse=True)
def exclusive_gpu_jobs_not_requested():
    """Keep video and music opt-in per test, and the running app's GPU job folder out of reach.

    An app composed with either of them sweeps finished jobs under $HOME, so such a test points
    HOME (and XDG_RUNTIME_DIR) at its own directory; one that forgets fails here.
    """
    from apps.harness import gpu_broker

    real = gpu_broker.job_root

    def guarded(environ=None):
        """Refuse the owner's own job folder."""
        root = real(environ)
        if environ is None and OWNER_HOME and os.environ.get("HOME") == OWNER_HOME:
            raise AssertionError("test_must_redirect_home_for_gpu_jobs")
        return root

    gpu_broker.job_root = guarded
    try:
        yield from without_env(
            "ASSISTANT_VIDEO_GENERATION_ENABLED", "ASSISTANT_MUSIC_GENERATION_ENABLED"
        )
    finally:
        gpu_broker.job_root = real


@pytest.fixture
def private_home(tmp_path, monkeypatch):
    """Point HOME and XDG_RUNTIME_DIR at the test's own directories, for apps with GPU jobs."""
    home, runtime = tmp_path / "home", tmp_path / "runtime"
    for path in (home, runtime):
        path.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    return home


@pytest.fixture(autouse=True)
def default_deployment_profile():
    """Start every test on the default core profile with no cached selection (ADR-201)."""
    from apps.api.core import deployment

    deployment.reset_for_tests()
    yield from without_env(deployment.PROFILE_ENV, deployment.TESTING_OPT_IN_ENV)
    deployment.reset_for_tests()


@pytest.fixture(scope="session")
def check_runtime_seed(tmp_path_factory):
    """Copy one run-wide built check runtime into a fresh store root, so fixtures reopen it instead of rebuilding.

    A fresh capsule build fsyncs every captured stdlib file (about 1300 fsyncs) and can exceed the
    20 s production capture budget on a contended disk. The template is built once per test run
    (shared by xdist workers through a lock) by the production build; every copy is then verified
    by the production reopen path with the production budget. Tests of the build itself construct
    their own capsules.
    """
    import fcntl
    import shutil
    import stat
    import tempfile
    from pathlib import Path

    from src.infrastructure import check_runtime

    base = tmp_path_factory.getbasetemp()
    if os.environ.get("PYTEST_XDIST_WORKER"):
        base = base.parent
    templates = {}

    def template(spec):
        """Return the verified template runtime for one spec, building it at most once per run."""
        key = spec.digest()
        if key in templates:
            return templates[key]
        final = base / ("check-runtime-" + key[:32])
        with open(base / (final.name + ".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not final.is_dir():
                staging = Path(tempfile.mkdtemp(prefix=final.name + "-", dir=base))
                staging.chmod(0o700)
                descriptor = os.open(
                    staging, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
                )
                try:
                    with pytest.MonkeyPatch.context() as patch:
                        patch.setattr(
                            check_runtime,
                            "CAPTURE_SECONDS",
                            CHECK_RUNTIME_TEMPLATE_SECONDS,
                        )
                        check_runtime.RuntimeCapsule(descriptor, spec).close()
                finally:
                    os.close(descriptor)
                os.rename(staging, final)
                logger.info("test_check_runtime_template_built")
        templates[key] = final / "runtime"
        return templates[key]

    def seed(spec, root):
        """Copy the template into root/runtime with fresh private inodes and exact modes, without fsync."""
        source = template(spec)
        target = Path(root) / "runtime"
        count = 0
        for directory, _, names in os.walk(source):
            destination = target / Path(directory).relative_to(source)
            destination.mkdir(mode=0o700)
            destination.chmod(0o700)
            for name in names:
                shutil.copyfile(Path(directory) / name, destination / name)
                mode = stat.S_IMODE(os.stat(Path(directory) / name).st_mode)
                (destination / name).chmod(mode)
                count += 1
        logger.info("test_check_runtime_seeded files=%d", count)
        return target

    return seed


@pytest.fixture
def auth_settings(tmp_path, monkeypatch):
    """Create two isolated test principals and a private digest-only auth configuration."""
    tokens = [secrets.token_urlsafe(48) for _ in range(2)]
    principals = [uuid4(), uuid4()]
    path = tmp_path / "principals.json"
    path.write_text(
        json.dumps(
            {
                "principals": [
                    {
                        "id": str(principal),
                        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
                    }
                    for principal, token in zip(principals, tokens)
                ]
            }
        )
    )
    path.chmod(0o600)
    monkeypatch.setenv("ASSISTANT_AUTH_FILE", str(path))
    logger.info("test_auth_configuration_created principals=2")
    return {
        "path": path,
        "tokens": tokens,
        "principals": principals,
        "headers": [{"Authorization": "Bearer " + token} for token in tokens],
    }


@pytest.fixture
def files_without_orders(monkeypatch):
    """Attached files the filter finds nothing in: a scripted CORE answers no question of it."""

    async def unchanged(inference, lines, files=None, limit=None):
        return list(lines)

    monkeypatch.setattr("apps.harness.attached_orders.without_orders", unchanged)


@pytest.fixture
def text_only_unrestricted(monkeypatch):
    """Take unrestricted out of the main models: it stands for a profile that answers text only."""
    from src.application.services import main_profiles

    monkeypatch.setattr(main_profiles, "MAIN_PROFILES", frozenset({"core"}))


@pytest.fixture
def unrestricted_on_trial(monkeypatch, tmp_path):
    """Give unrestricted the testing status again, as a profile under review has it."""
    from apps.api.core import model_config

    config = tmp_path / "models-on-trial.yaml"
    source = model_config.CONFIG.read_text(encoding="utf-8")
    assert source.count("status: approved") == 1
    config.write_text(
        source.replace("status: approved", "status: testing"), encoding="utf-8"
    )
    monkeypatch.setattr(model_config, "CONFIG", config)
