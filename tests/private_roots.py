"""Keep every test away from the owner's database, stored files, memory and home directory.

The application starts its database features as soon as their settings exist, so a test run in
a shell that exports the running app's settings would open the owner's data. ``conftest.py``
removes those settings for the whole session; a test that needs the real database asks for it.
"""

import os
from contextlib import contextmanager
from pathlib import Path

# Imported before HOME moves: the path of the read-only code.run interpreter is fixed on import.
from src.infrastructure import code_sandbox  # noqa: F401

DATABASE = "DATABASE_URL"
PREFIX = "ASSISTANT_"
# The read-only interpreter of the code.run tests; it holds no owner data.
KEPT = frozenset({"ASSISTANT_CODE_VENV"})
HOME_NAMES = (
    "HOME",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_RUNTIME_DIR",
    "XDG_STATE_HOME",
)
_asked_values = {}


@contextmanager
def restored(names):
    """Put the listed variables back to what they were when the block started."""
    saved = {name: os.environ[name] for name in names if name in os.environ}
    try:
        yield
    finally:
        for name in names:
            os.environ.pop(name, None)
        os.environ.update(saved)


@contextmanager
def without_private_settings(root):
    """Remove the database and every application setting, and store files under ``root``."""
    names = {name for name in os.environ if name.startswith(PREFIX)} - KEPT
    names |= {DATABASE, "ASSISTANT_FILES_ROOT"}
    outer = dict(_asked_values)
    with restored(names):
        for name in names:
            value = os.environ.pop(name, None)
            if name == DATABASE and value:
                _asked_values[name] = value
        os.environ["ASSISTANT_FILES_ROOT"] = str(root / "files")
        try:
            yield
        finally:
            _asked_values.clear()
            _asked_values.update(outer)


@contextmanager
def temporary_home(root):
    """Point HOME and the XDG directories at ``root``; only the uv package cache is shared."""
    real = Path.home()
    home, runtime = root / "home", root / "run"
    for path in (home, runtime, home / ".cache"):
        path.mkdir(mode=0o700)
    if (real / ".cache/uv").is_dir():
        (home / ".cache/uv").symlink_to(real / ".cache/uv", target_is_directory=True)
    with restored(HOME_NAMES):
        for name in HOME_NAMES:
            os.environ.pop(name, None)
        os.environ.update(HOME=str(home), XDG_RUNTIME_DIR=str(runtime))
        yield


def ask_for_database():
    """Give the running test the real DATABASE_URL of the shell; False when none was set."""
    if DATABASE not in os.environ and DATABASE in _asked_values:
        os.environ[DATABASE] = _asked_values[DATABASE]
    return bool(os.environ.get(DATABASE))


def without_memory_service(monkeypatch):
    """Start the app on the real database without the memory service, whose upkeep covers every owner."""
    from apps.api.storage import lifecycle

    async def no_service(sessions):
        return None

    monkeypatch.setattr(lifecycle, "initialize_memory_service", no_service)
