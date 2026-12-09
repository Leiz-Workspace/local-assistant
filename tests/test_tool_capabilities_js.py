"""The committed tool_capabilities.js equals the generator output (ADR-210 §8.2, D2)."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts import gen_tool_capabilities_js as generator
from src.application.services import capabilities

AEVRA = Path(__file__).resolve().parents[1] / "apps/harness/static/aevra"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
NODE_SCRIPT = """
import { pathToFileURL } from "node:url";
const base = process.argv[1] + "/";
const tools = await import(pathToFileURL(base + "tools.js").href);
const agent = await import(pathToFileURL(base + "agent.js").href);
const generated = await import(pathToFileURL(base + "tool_capabilities.js").href);
process.stdout.write(JSON.stringify({
  names: [...tools.TOOL_NAMES],
  catalog: tools.TOOL_CATALOG,
  agent: Object.entries(agent.AGENT_TOOLS),
  same: tools.TOOL_NAMES === generated.TOOL_NAMES && tools.TOOL_CATALOG === generated.TOOL_CATALOG
    && agent.AGENT_TOOLS === generated.AGENT_TOOLS,
  frozen: Object.isFrozen(generated.TOOL_NAMES) && Object.isFrozen(generated.TOOL_CATALOG)
    && Object.isFrozen(generated.AGENT_TOOLS),
}));
"""


def test_committed_file_equals_the_generator_output():
    assert generator.OUTPUT.read_text(encoding="utf-8") == generator.render()
    assert generator.main(["--check"]) == 0


def test_check_reports_a_stale_file(tmp_path, monkeypatch):
    stale = tmp_path / "tool_capabilities.js"
    stale.write_text(generator.render() + "// edited\n", encoding="utf-8")
    monkeypatch.setattr(generator, "OUTPUT", stale)
    assert generator.main(["--check"]) == 1


@pytest.fixture(scope="module")
def browser():
    completed = subprocess.run(
        ["node", "--input-type=module", "-e", NODE_SCRIPT, str(AEVRA)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(completed.stdout)


@needs_node
def test_tools_and_agent_modules_re_export_the_generated_lists(browser):
    assert browser["same"] is True and browser["frozen"] is True
    assert browser["names"] == list(capabilities.COMMAND_ORDER)
    assert [item["name"] for item in browser["catalog"]] == browser["names"]
    for item in browser["catalog"]:
        spec = capabilities.BY_COMMAND[item["name"]]
        assert item["effect"] == spec.effect
        assert item["title"] == (spec.ui.command_title or spec.ui.title)
        assert item["usage"].startswith("/" + item["name"])


@needs_node
def test_agent_labels_cover_every_registry_tool(browser):
    """D2: the workspace reads (and the P5 tools) have Vietnamese card labels."""
    labels = dict(browser["agent"])
    assert list(labels) == list(capabilities.BY_ID)
    for name in ("workspace.inventory", "workspace.search", "workspace.read"):
        assert labels[name]["title"] and labels[name]["running"].startswith("Đang ")
    for name, label in labels.items():
        ui = capabilities.BY_ID[name].ui
        assert label == {"icon": ui.icon, "title": ui.title, "running": ui.running}
        assert label["running"].startswith("Đang ") and label["running"].endswith("…")
