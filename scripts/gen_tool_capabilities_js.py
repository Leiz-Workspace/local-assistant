"""Write the browser's tool lists from the capability registry (ADR-210 §8.2).

The output, ``apps/harness/static/aevra/tool_capabilities.js``, is committed and served as a
static module; it is never fetched or rebuilt at runtime. ``tools.js`` and ``agent.js``
re-export its lists. Run with ``--check`` to fail when the committed file is stale.
"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.application.services import capabilities  # noqa: E402

OUTPUT = ROOT / "apps/harness/static/aevra/tool_capabilities.js"
HEADER = (
    "/** Tool names, slash menu entries and agent step labels. Generated from "
    "src/application/services/capabilities.py by scripts/gen_tool_capabilities_js.py; "
    "do not edit. */\n"
)


def text(value):
    """One JavaScript string literal (JSON is a subset)."""
    return json.dumps(value, ensure_ascii=False)


def menu_entry(name):
    """One slash menu entry of a /command."""
    item = capabilities.BY_COMMAND[name]
    ui = item.ui
    fields = (
        ("name", name),
        ("effect", item.effect),
        ("icon", ui.icon),
        ("usage", ui.usage),
        ("title", ui.command_title or ui.title),
        ("description", ui.menu_description),
    )
    return "{ " + ", ".join(f"{key}: {text(value)}" for key, value in fields) + " }"


def agent_entry(item):
    """One agent step label of a registry tool."""
    ui = item.ui
    return (
        f"{text(item.id)}: {{ icon: {text(ui.icon)}, title: {text(ui.title)}, "
        f"running: {text(ui.running)} }}"
    )


def render():
    """The whole module text."""
    names = ", ".join(text(name) for name in capabilities.COMMAND_ORDER)
    menu = "".join(f"  {menu_entry(name)},\n" for name in capabilities.COMMAND_ORDER)
    agents = "".join(
        f"  {agent_entry(item)},\n"
        for item in capabilities.CAPABILITIES
        if item.id is not None and item.ui.title and item.ui.running
    )
    return (
        HEADER
        + "\n// Same names as chat_tools.TOOLS on the server, in menu order.\n"
        + f"export const TOOL_NAMES = Object.freeze([{names}]);\n"
        + "\n/** One entry per tool: usage shown in the menu, the text a pick inserts, and "
        "what the card calls it. */\n"
        + f"export const TOOL_CATALOG = Object.freeze([\n{menu}]);\n"
        + "\n/** Host tool name -> icon, short title and the running label shown while the "
        "step runs. */\n"
        + f"export const AGENT_TOOLS = Object.freeze({{\n{agents}}});\n"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check", action="store_true", help="fail when the committed file is stale"
    )
    args = parser.parse_args(argv)
    content = render()
    if args.check:
        current = OUTPUT.read_text(encoding="utf-8") if OUTPUT.exists() else None
        if current != content:
            print("tool_capabilities_js_stale", file=sys.stderr)
            return 1
        return 0
    OUTPUT.write_text(content, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
