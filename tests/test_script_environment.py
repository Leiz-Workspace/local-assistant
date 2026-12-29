"""The environment of a worker script: only its own, complete one counts."""

import pytest

from src.infrastructure import sound_effects as sounds
from src.infrastructure.script_environment import script_environment


@pytest.fixture
def uv(tmp_path):
    """A stand-in for uv: whether the environment is complete, and what it calls the interpreter."""
    root = tmp_path / "environment"
    (root / "bin").mkdir(parents=True)
    (root / "pyvenv.cfg").write_text("")

    def answers(complete=True, root=root):
        program = tmp_path / "uv"
        program.write_text(
            f"#!/bin/sh\n[ $1 = sync ] && exit {int(not complete)}\n"
            f"echo {root}/bin/python3\n"
        )
        program.chmod(0o755)
        return str(program)

    answers.root = root
    return answers


def test_only_the_complete_environment_of_the_script_counts(uv, tmp_path):
    assert script_environment(uv(), "worker.py") == uv.root
    # uv then names the interpreter of the project, which has a pyvenv.cfg too.
    assert script_environment(uv(complete=False), "worker.py") is None
    assert script_environment(uv(root=tmp_path / "system"), "worker.py") is None
    assert script_environment(None, "worker.py") is None
    assert script_environment(str(tmp_path / "gone"), "worker.py") is None


def test_the_sounds_are_not_ready_with_the_environment_of_the_project(uv, monkeypatch):
    backend = sounds.FoleyBackend(
        environ={sounds.EFFECTS_FLAG: "1"}, tools=lambda: True
    )
    monkeypatch.setattr(backend, "find_models", lambda: True)
    monkeypatch.setattr(backend, "find_code", lambda: True)
    monkeypatch.setattr(backend.host, "uv", lambda: uv(complete=False))
    assert backend.readiness().reason == "effects_environment_missing"
    monkeypatch.setattr(backend.host, "uv", uv)
    assert backend.readiness().ready
