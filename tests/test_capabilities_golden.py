"""Every tool list and 4416 O2 catalogs equal the committed capabilities golden (ADR-210 §8.4).

The fixture was captured from a clean copy of the base commit (C1), matched byte for byte after
the derivation (C2), and was then updated on purpose for the drift fixes and the P5 rows (C3).
The catalogs are built with only the keywords the base accepted, so every P5 component is
inert there: a later change that alters one of them fails here.
"""

import json
import shutil
import sys

import pytest

from scripts import capabilities_golden as golden
from src.application.services import tool_registry

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="needs node for the browser lists"
)


@pytest.fixture(scope="module")
def captured():
    return golden.capture()


def test_capture_equals_the_committed_golden(captured):
    recorded = golden.FIXTURE.read_text(encoding="utf-8")
    assert golden.changed_keys(json.loads(recorded), captured) == []
    assert golden.dumps(captured) == recorded


def test_the_matrix_is_complete(captured):
    keys = [key for key, _ in golden.matrix()]
    assert len(keys) == len(set(keys)) == len(captured["catalogs"]["cases"]) == 4416
    assert captured["catalogs"]["matrix"] == golden.digest(keys)
    # The matrix reaches every built-in tool, the creation cap and the promoted entries.
    names = set()
    for item in captured["catalogs"]["distinct"].values():
        names.update(item["names"].split(","))
    assert names == {
        "time.now",
        "calc",
        "web.search",
        "web.fetch",
        "knowledge.search",
        "file.outline",
        "file.read_range",
        "file.grep",
        "file.search",
        "memory.remember",
        "skill.load",
        "code.run",
        "workspace.inventory",
        "workspace.search",
        "workspace.read",
        *tool_registry.CREATE_TOOLS,
    }


def test_the_golden_detects_a_changed_description(captured, monkeypatch):
    # Guard against a vacuous comparison: one changed description byte changes catalogs.
    monkeypatch.setitem(
        tool_registry.CREATE_DESCRIPTIONS,
        "doc.create_pdf",
        tool_registry.CREATE_DESCRIPTIONS["doc.create_pdf"] + " ",
    )
    changed = golden.changed_keys(captured, golden.capture())
    assert "python:tool_registry.CREATE_DESCRIPTIONS" in changed
    assert any(key.startswith("catalog:") and "r=pdf" in key for key in changed)
    assert not any(key.startswith("catalog:c=off;") for key in changed)


def test_capture_refuses_modules_of_another_checkout(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "path", list(sys.path))
    with pytest.raises(SystemExit, match="module_outside_root"):
        golden.load(tmp_path)
