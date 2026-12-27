"""Capture every tool-list constant and a matrix of O2 catalogs as one canonical JSON (ADR-210 §8.4).

The golden is captured once from a clean checkout of the base commit (C1) and compared byte for
byte after the capability registry refactor (C2). Run it against any checkout with
``--root <checkout>``; it imports that checkout's modules first and refuses to run when a module
resolves elsewhere. Sets and dicts read only by key are written sorted; tuples, lists and dicts
whose iteration order reaches a catalog, a menu or /status keep their order.
The browser lists are read through Node from the same checkout. No model, network or owner
state is touched: the registries are built from inert stand-ins.
"""

import argparse
import hashlib
import importlib
import itertools
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Path("benchmarks/fixtures/capabilities_golden_p5.json")
SCHEMA = 1
OWNER = UUID(int=1)
DIGEST_CHARS = 16
MODULES = {
    "tool_registry": "src.application.services.tool_registry",
    "agent_loop": "src.application.services.agent_loop",
    "memory_policy": "src.application.services.memory_policy",
    "code_intent": "src.application.services.code_intent",
    "inference": "apps.harness.inference",
    "chat_tools": "apps.harness.chat_tools",
    "document_tools": "apps.harness.document_tools",
    "routes": "apps.harness.routes",
    "route_hints": "apps.harness.route_hints",
    "cli_tools": "apps.cli.tools",
}
# Node reads the browser modules from the checkout and prints their lists in order.
NODE_SCRIPT = """
import { pathToFileURL } from "node:url";
const base = process.argv[1] + "/apps/harness/static/aevra/";
const tools = await import(pathToFileURL(base + "tools.js").href);
const agent = await import(pathToFileURL(base + "agent.js").href);
process.stdout.write(JSON.stringify({
  "tools.TOOL_NAMES": [...tools.TOOL_NAMES],
  "tools.TOOL_CATALOG": tools.TOOL_CATALOG.map((item) => Object.entries(item)),
  "agent.AGENT_TOOLS": Object.entries(agent.AGENT_TOOLS).map(([name, item]) => [name, Object.entries(item)]),
}));
"""


def load(root):
    """Import the modules of ``root`` and prove each one comes from that checkout."""
    root = Path(root).resolve()
    if str(root) not in sys.path[:1]:
        sys.path.insert(0, str(root))
    loaded = {}
    for key, name in MODULES.items():
        module = importlib.import_module(name)
        origin = Path(module.__file__).resolve()
        if root not in origin.parents:
            raise SystemExit(f"module_outside_root: {name}")
        loaded[key] = module
    return SimpleNamespace(**loaded)


def ordered(mapping):
    """A dict whose order matters, as a list of [key, value] pairs."""
    return [[key, value] for key, value in mapping.items()]


def lookup(mapping):
    """A dict read by key only (never iterated for output): sorted by key."""
    return dict(sorted(mapping.items()))


def ordered_set_map(mapping):
    """A dict of sets used by membership only: sorted keys, sorted values."""
    return {key: sorted(mapping[key]) for key in sorted(mapping)}


def digest(value):
    """Short SHA-256 of the exact JSON bytes the product would serialize."""
    raw = json.dumps(value, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:DIGEST_CHARS]


def status_order(m):
    """Key order of chat_tools.capabilities() (STATUS_ORDER) with every service absent."""
    app = SimpleNamespace(state=SimpleNamespace())
    tools = m.chat_tools.ChatTools(app, fetcher=object(), office=object())
    return list(tools.capabilities(False)["tools"])


def python_constants(m):
    """Every constant of ADR-210 §8.2 (plus the lists that §8.3 pins) in canonical form."""
    tr, al, mp, inf, ct = (
        m.tool_registry,
        m.agent_loop,
        m.memory_policy,
        m.inference,
        m.chat_tools,
    )
    return {
        "tool_registry.MAX_ITEMS": tr.MAX_ITEMS,
        "tool_registry.MAX_CREATE_ITEMS": tr.MAX_CREATE_ITEMS,
        "tool_registry.CREATE_TOOLS": ordered(tr.CREATE_TOOLS),
        "tool_registry.CREATE_DESCRIPTIONS": lookup(tr.CREATE_DESCRIPTIONS),
        "tool_registry.FILE_DESCRIPTIONS": lookup(tr.FILE_DESCRIPTIONS),
        "tool_registry.WORKSPACE_DESCRIPTIONS": lookup(tr.WORKSPACE_DESCRIPTIONS),
        "tool_registry.CODE_DESCRIPTION": tr.CODE_DESCRIPTION,
        "tool_registry.EXTRA_ITEMS": list(tr.EXTRA_ITEMS),
        "tool_registry.PROMOTED_ITEMS": list(tr.PROMOTED_ITEMS),
        "tool_registry.WORKSPACE_TOOLS": list(tr.WORKSPACE_TOOLS),
        "tool_registry.CODE_RUN_SECONDS": tr.CODE_RUN_SECONDS,
        "inference.CREATE_TOOL_NAMES": sorted(inf.CREATE_TOOL_NAMES),
        "inference.FORMAT_TOOL_NAMES": sorted(inf.FORMAT_TOOL_NAMES),
        "inference.CODE_TOOL_NAMES": sorted(inf.CODE_TOOL_NAMES),
        "inference.DOCUMENT_CREATE_TOOLS": sorted(inf.DOCUMENT_CREATE_TOOLS),
        "agent_loop.FOLLOW_UPS": ordered_set_map(al.FOLLOW_UPS),
        "agent_loop.CREATE_AFTER": sorted(al.CREATE_AFTER),
        "agent_loop.CODE_AFTER": sorted(al.CODE_AFTER),
        "agent_loop.CALC_AFTER": sorted(al.CALC_AFTER),
        "agent_loop.CREATION_KINDS": lookup(al.CREATION_KINDS),
        "agent_loop.DATA_READS": sorted(al.DATA_READS),
        "agent_loop.NOT_SOURCES": sorted(al.NOT_SOURCES),
        "memory_policy.UNTAINTED_AGENT_TOOLS": sorted(mp.UNTAINTED_AGENT_TOOLS),
        "memory_policy.UNTAINTED_EXPLICIT_TOOLS": sorted(mp.UNTAINTED_EXPLICIT_TOOLS),
        "chat_tools.TOOLS": [
            [name, spec.name, spec.effect, spec.seconds, spec.needs_argument]
            for name, spec in ct.TOOLS.items()
        ],
        "chat_tools.CREATION_TOOLS": list(ct.CREATION_TOOLS),
        "chat_tools.IMAGE_TOOL_SECONDS": ct.IMAGE_TOOL_SECONDS,
        "chat_tools.STATUS": lookup(ct.STATUS),
        "chat_tools.capabilities.order": status_order(m),
        "document_tools.TOOL_NAMES": lookup(m.document_tools.TOOL_NAMES),
        # A Literal compares as a set, so its argument order carries no meaning (D7).
        "route_hints.Tool": sorted(m.route_hints.Tool.__args__),
        "route_hints.RULES": list(m.route_hints.RULES),
        "routes.TOOL_STUB_NAMES": sorted(m.routes.TOOL_STUB_NAMES),
        "cli.TOOL_SECONDS": ordered(m.cli_tools.TOOL_SECONDS),
        "cli.CHAT_TOOL_SECONDS": lookup(m.cli_tools.CHAT_TOOL_SECONDS),
        "cli.NEEDS_ARGUMENT": sorted(m.cli_tools.NEEDS_ARGUMENT),
        "cli.CREATION_TOOLS": list(m.cli_tools.CREATION_TOOLS),
        "cli.TOOL_HELP": lookup(m.cli_tools.TOOL_HELP),
    }


def js_lists(root):
    """The browser tool lists of ``root`` in their declared order."""
    completed = subprocess.run(
        ["node", "--input-type=module", "-e", NODE_SCRIPT, str(Path(root).resolve())],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if completed.returncode != 0:
        raise SystemExit("node_failed: " + completed.stderr.strip()[-400:])
    return json.loads(completed.stdout)


class ReadyTools:
    """Chat tools stand-in: every creation command reports ready; nothing ever runs."""

    def creation_ready(self, name):
        return True

    async def run(self, owner, call, run_id):
        raise AssertionError("golden capture never runs a tool")


REQUESTED = (
    ("none", None),
    ("empty", ()),
    ("docx", ("doc.create_docx",)),
    ("xlsx", ("sheet.create_xlsx",)),
    ("md", ("file.create_md",)),
    ("csv", ("file.create_csv",)),
    ("image", ("image.generate",)),
    ("pdf", ("doc.create_pdf",)),
    ("pptx", ("deck.create_pptx",)),
    ("pdf+pptx", ("doc.create_pdf", "deck.create_pptx")),
    ("music", ("music.generate",)),
    ("docx+music", ("doc.create_docx", "music.generate")),
    (
        "all",
        (
            "doc.create_docx",
            "sheet.create_xlsx",
            "file.create_md",
            "file.create_csv",
            "image.generate",
            "doc.create_pdf",
            "deck.create_pptx",
        ),
    ),
)
# The owner's flags of each setting: documents, image, music.
CREATION = (
    ("off", False, False, False),
    ("docs", True, False, False),
    ("docs+image", True, True, False),
    ("docs+image+music", True, True, True),
)
CODE = ("off", "on", "inputs")
FILES = ("store+retrieval", "store", "retrieval", "none")


def matrix():
    """Yield (key, settings) for every catalog input combination of ADR-210 §8.4."""
    for creation, documents, image, music in CREATION:
        for requested, kinds in REQUESTED if documents else REQUESTED[:1]:
            for memory, skill, code, rag, workspace, files in itertools.product(
                (False, True), (False, True), CODE, (False, True), (False, True), FILES
            ):
                key = (
                    f"c={creation};r={requested};m={int(memory)};s={int(skill)};"
                    f"k={code};g={int(rag)};w={int(workspace)};f={files}"
                )
                yield (
                    key,
                    dict(
                        documents=documents,
                        image=image,
                        music=music,
                        requested=None if kinds is None else frozenset(kinds),
                        memory=memory,
                        skill=skill,
                        code=code,
                        rag=rag,
                        workspace=workspace,
                        files=files,
                    ),
                )


def registry(m, settings):
    """Build one registry with only keywords the P4 base already accepts."""
    tr = m.tool_registry
    code_inputs = (
        (m.code_intent.CodeInput("inline-1", "data.csv", 12),)
        if settings["code"] == "inputs"
        else ()
    )
    files = settings["files"]
    return tr.ToolRegistry(
        ReadyTools(),
        OWNER,
        retrieval=SimpleNamespace() if "retrieval" in files else None,
        store=SimpleNamespace() if "store" in files else None,
        memory=SimpleNamespace(),
        skill_registry=SimpleNamespace() if settings["skill"] else None,
        installed_skill=(
            SimpleNamespace(
                manifest=SimpleNamespace(identifier="repo-review"),
                workspace_id=UUID(int=2),
            )
            if settings["skill"]
            else None
        ),
        creation=tr.CreationFlags(
            settings["documents"],
            settings["image"],
            settings["requested"],
            music=settings["music"],
        ),
        memory_requested=settings["memory"],
        code_runner=SimpleNamespace(ready=True) if settings["code"] != "off" else None,
        code_requested=settings["code"] != "off",
        code_inputs=code_inputs,
        rag_scope=(UUID(int=3),) if settings["rag"] else (),
        workspace_tools=SimpleNamespace() if settings["workspace"] else None,
    )


def catalogs(m):
    """Catalog digests for every matrix case, in matrix order, and each distinct catalog.

    A case is "<catalog digest> <code_seconds> <creation_seconds>"; ``distinct`` maps a
    catalog digest to its tool names and the digest of its action grammar.
    """
    keys, cases, distinct = [], [], {}
    for key, settings in matrix():
        built = registry(m, settings)
        catalog = list(built.catalog())
        identity = digest(catalog)
        distinct[identity] = dict(
            names=",".join(item["name"] for item in catalog),
            schema=digest(m.agent_loop.build_action_schema(catalog)),
        )
        keys.append(key)
        cases.append(f"{identity} {built.code_seconds()} {built.creation_seconds()}")
    return dict(
        matrix=digest(keys),
        cases=cases,
        distinct=dict(sorted(distinct.items())),
    )


def capture(root=ROOT):
    """Return the whole golden for the checkout at ``root``."""
    m = load(root)
    return dict(
        schema=SCHEMA,
        python=python_constants(m),
        js=js_lists(root),
        catalogs=catalogs(m),
    )


def dumps(golden):
    """The canonical bytes of one golden."""
    return json.dumps(golden, ensure_ascii=False, indent=1) + "\n"


def changed_keys(old, new):
    """Name every top-level constant, browser list and catalog case that differs."""
    keys = []
    for section in ("python", "js"):
        for key in sorted(set(old[section]) | set(new[section])):
            if old[section].get(key) != new[section].get(key):
                keys.append(f"{section}:{key}")
    keys_in_order = [key for key, _ in matrix()]
    old_cases, new_cases = old["catalogs"]["cases"], new["catalogs"]["cases"]
    if old["catalogs"]["matrix"] != new["catalogs"]["matrix"] or len(old_cases) != len(
        new_cases
    ):
        keys.append("catalog:matrix")
        return keys
    for key, before, after in zip(keys_in_order, old_cases, new_cases):
        if before != after:
            keys.append(f"catalog:{key}")
    return keys


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="checkout to capture")
    parser.add_argument("--output", type=Path, help="write the golden here")
    parser.add_argument(
        "--check", type=Path, help="compare with this golden and list changed keys"
    )
    args = parser.parse_args(argv)
    golden = capture(args.root)
    text = dumps(golden)
    if args.output is not None:
        args.output.write_text(text, encoding="utf-8")
    if args.check is not None:
        old = json.loads(args.check.read_text(encoding="utf-8"))
        keys = changed_keys(old, golden)
        print(json.dumps(dict(equal=not keys, changed=keys), indent=1))
        return 1 if keys else 0
    if args.output is None:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
