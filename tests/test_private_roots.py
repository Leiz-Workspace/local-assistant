"""The test session never sees the owner's database, stored files, settings or home directory."""

import os
import pwd
from pathlib import Path

import pytest

from apps.api.main import app
from apps.api.storage import files as file_startup
from tests import private_roots

OWNER_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
CHECKOUT = Path(__file__).resolve().parents[1]


def test_the_session_has_no_private_setting():
    """Only the temporary file root and the read-only interpreter path may be set."""
    assert private_roots.DATABASE not in os.environ
    names = {name for name in os.environ if name.startswith(private_roots.PREFIX)}
    assert names <= {"ASSISTANT_FILES_ROOT", *private_roots.KEPT}
    for path in (Path.home(), Path(os.environ["XDG_RUNTIME_DIR"])):
        assert path != OWNER_HOME and not path.is_relative_to("/run/user")
        assert path.stat().st_mode & 0o777 == 0o700
    root = Path(os.environ["ASSISTANT_FILES_ROOT"])
    assert root != CHECKOUT / "data/files" and not root.exists()


def test_the_real_database_must_be_asked_for(tmp_path, monkeypatch):
    """A shell that exports the running app's settings reaches a test only through the request."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://fixture")
    monkeypatch.setenv("ASSISTANT_HARNESS_STATE_DIR", "/owner/state")
    monkeypatch.setenv("ASSISTANT_FILES_ROOT", "/owner/files")
    with private_roots.without_private_settings(tmp_path):
        assert "DATABASE_URL" not in os.environ
        assert "ASSISTANT_HARNESS_STATE_DIR" not in os.environ
        assert os.environ["ASSISTANT_FILES_ROOT"] == str(tmp_path / "files")
        with private_roots.restored(("DATABASE_URL",)):
            assert private_roots.ask_for_database()
            assert os.environ["DATABASE_URL"] == "postgresql://fixture"
        assert "DATABASE_URL" not in os.environ
    assert os.environ["ASSISTANT_FILES_ROOT"] == "/owner/files"
    assert os.environ["ASSISTANT_HARNESS_STATE_DIR"] == "/owner/state"


def test_asking_without_a_database_says_no(tmp_path, monkeypatch):
    """Without DATABASE_URL in the shell a database test can only skip."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(private_roots, "_asked_values", {})
    with private_roots.without_private_settings(tmp_path):
        assert not private_roots.ask_for_database()


@pytest.mark.asyncio
async def test_the_app_starts_here_without_any_database_feature(monkeypatch):
    """A plain application start in a test opens no file root and no memory."""

    def refused(*args, **kwargs):
        raise AssertionError("a test opened the stored files")

    monkeypatch.setattr(file_startup, "LocalBlobStorage", refused)
    async with app.router.lifespan_context(app):
        for name in ("conversation", "file", "ingestion", "retrieval", "grounded"):
            assert getattr(app.state, name + "_service") is None
        assert app.state.memory_service is None
        assert app.state.workspace_service is None
