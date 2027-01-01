"""What a chat turn of this owner could carry besides its text: tools, skills, instruction files.

The Context popover lists these by name with the size of the tool definitions. Everything is
read from the host's own catalogs: nothing is spawned, connected or run, and only names and
counts leave this module, never a description, an instruction text or a memory entry. Each
part is best effort: one that cannot be read is left out.
"""

import asyncio
import hashlib
import json
import logging
from dataclasses import replace

from apps.harness.routes import (
    agent_on,
    code_runner_of,
    connector_actions_ready,
    creation_flags,
    workspace_catalog,
)
from src.application.services import capabilities
from src.application.services.agent_loop import _tool_spec
from src.application.services.code_intent import CodeInput
from src.application.services.harness_instructions import read_workspace_instructions
from src.application.services.tool_registry import (
    CREATE_TOOLS,
    MAX_CREATE_ITEMS,
    ToolRegistry,
)

LOGGER = logging.getLogger(__name__)
# More names than this are counted but not listed.
MAX_NAMES = 200
# Kept sizes of tool lists, by the digest of their text.
MAX_SIZES = 64
# A measurement never waits longer than this for the sizes of the tools.
COUNT_SECONDS = 5
# The edit tool is offered only on a turn that holds a file; this one is never opened.
SAMPLE_FILE = CodeInput(id="inline-1", name="a.docx", size=1, content=b"a")

# What the chat template of CORE writes around a tool list, once in a request that has one
# (configs/chat_templates/core-non-thinking.jinja; a test compares them).
TOOL_FRAME = (
    "# Tools\n\nYou have access to the following functions:\n\n<tools>\n",
    "\n</tools>\n\nIf you choose to call a function ONLY reply in the following format with NO suffix:"
    "\n\n<tool_call>\n<function=example_function_name>\n<parameter=example_parameter_1>\n"
    "value_1\n</parameter>\n<parameter=example_parameter_2>\n"
    "This is the value for the second parameter\nthat can span\nmultiple lines\n"
    "</parameter>\n</function>\n</tool_call>\n\n<IMPORTANT>\nReminder:\n"
    "- Function calls MUST follow the specified format: an inner <function=...></function> "
    "block must be nested within <tool_call></tool_call> XML tags\n"
    "- Required parameters MUST be specified\n"
    "- You may provide optional reasoning for your function call in natural language BEFORE "
    "the function call, but NOT after\n"
    "- If there is no function call available, answer the question like normal with your "
    "current knowledge and do not tell the user about function calls\n</IMPORTANT>",
)


def stores(request, service):
    """What the built-in tools of every turn read."""
    state = request.app.state
    return dict(
        retrieval=getattr(service, "retrieval_service", None)
        or getattr(state, "retrieval_service", None),
        store=getattr(state, "artifact_store", None),
        memory=getattr(state, "memory_store", None),
    )


def always_tools(request, owner, service, body):
    """The built-in tools that the first step of an ordinary question sends, needed or not.

    That step also writes the answer when no tool is called, so they are part of every request.
    """
    return ToolRegistry(service.chat_tools, owner, **stores(request, service)).catalog()


def aevra_tools(request, owner, service, body):
    """Every built-in tool a turn of this owner can be offered, as its catalog entries."""
    options = dict(
        **stores(request, service),
        max_items=len(capabilities.READ_ORDER),
        code_runner=code_runner_of(request.app),
        code_requested=True,
        # Only its presence is read for the entries; no tool of this registry is ever run.
        workspace_tools=object() if owns_workspace(service, owner, body) else None,
    )
    with_file = dict(code_inputs=(SAMPLE_FILE,), file_code=True, file_edit=True)
    names, turns = list(CREATE_TOOLS), [with_file]
    # A turn offers only so many creation tools at once, so they are read in such groups.
    for start in range(0, len(names), MAX_CREATE_ITEMS):
        wanted = frozenset(names[start : start + MAX_CREATE_ITEMS])
        turns.append({"creation": replace(creation_flags(), requested=wanted)})
    entries = {}
    for turn in reversed(turns):
        for item in ToolRegistry(
            service.chat_tools, owner, **options, **turn
        ).catalog():
            entries.setdefault(item["name"], item)
    return list(entries.values())


def owns_workspace(service, owner, body):
    """Whether the request names a workspace of this owner that the workspace tools can read."""
    catalog = getattr(getattr(service, "workspace", None), "catalog", None)
    return body.workspace_id is not None and any(
        spec.owner_id == owner and spec.workspace_id == body.workspace_id
        for spec in getattr(catalog, "specifications", ())
    )


def mcp_tools(request, owner, service, body):
    """The tools of the configured MCP servers, which are bound to one owner (ADR-213 §7)."""
    registry = getattr(service, "mcp_registry", None)
    if registry is None:
        return []
    if getattr(getattr(registry, "adapter", None), "owner", owner) != owner:
        return []
    schemas = ToolRegistry(service.chat_tools, owner, mcp=registry)
    return [
        {
            "name": item.name,
            "description": item.description,
            "args": schemas._mcp_schema(item),
        }
        for item in registry.bindings.values()
    ]


def google_tools(request, owner, service, body):
    """The tools of the connected Google account, those that need approval only when it can be given."""
    runtime = getattr(service, "connector_runtime", None)
    if (
        runtime is None
        or runtime.available() is not True
        or runtime.manifest.owner_id != owner
    ):
        return []
    ready = connector_actions_ready(request, runtime)
    schemas = ToolRegistry(service.chat_tools, owner)
    return [
        {
            "name": item.name,
            "description": item.description,
            "args": schemas._connector_schema(item),
        }
        for item in runtime.manifest.tools
        if ready or item.effect == "R"
    ]


def skill_names(request, owner, service, body):
    """The skills this owner can select now, by name."""
    library = getattr(service, "skill_library", None)
    if library is None:
        return []
    return [
        {"name": entry.name, "scope": entry.scope}
        for entry in library.entries(owner, body.workspace_id)
        if entry.state == "ok"
    ]


def instruction_files(request, owner, service, body):
    """The instruction files and the memory that are not empty: where they live, never their text."""
    state, rows = request.app.state, []
    store = getattr(state, "instructions_store", None)
    if store is not None:
        view = store.read(owner)
        if view.state == "ok" and view.text.strip():
            rows.append({"kind": "instructions", "scope": "user"})
    if body.workspace_id is not None:
        view = read_workspace_instructions(
            workspace_catalog(request), owner, body.workspace_id
        )
        if view.state == "ok" and view.text.strip():
            rows.append({"kind": "instructions", "scope": "workspace"})
    memory = getattr(state, "memory_store", None)
    if memory is not None:
        entries = len(memory.view(owner).entries)
        if entries:
            rows.append({"kind": "memory", "entries": entries})
    return rows


def definitions(entries):
    """The tool definitions as the model gets them, one on a line."""
    return "\n".join(
        json.dumps(_tool_spec(item), ensure_ascii=False) for item in entries
    )


async def sizes(request, service, texts):
    """The tokens of each text, kept by content; None for each when CORE cannot count them."""
    state = request.app.state
    known = getattr(state, "context_catalog_sizes", None)
    if known is None:
        known = state.context_catalog_sizes = {}
    keys = [
        hashlib.sha256(text.encode("utf-8", "replace")).hexdigest() for text in texts
    ]
    missing = {key: text for key, text in zip(keys, texts) if key not in known}
    if missing and callable(getattr(service.inference, "count_texts", None)):
        try:
            async with asyncio.timeout(COUNT_SECONDS):
                counted = await service.inference.count_texts(list(missing.values()))
        except Exception as error:
            LOGGER.warning(
                "context_catalog_count_failed error=%s", type(error).__name__
            )
        else:
            while len(known) + len(missing) > MAX_SIZES:
                known.pop(next(iter(known)))
            known.update(zip(missing, counted))
    return [known.get(key) for key in keys]


def part(name, read, *args):
    """One part of the catalog, or None when it cannot be read."""
    try:
        return read(*args)
    except Exception as error:
        LOGGER.warning(
            "context_catalog_part_failed part=%s error=%s", name, type(error).__name__
        )
        return None


async def context_catalog(request, owner, service, body):
    """{"tools": {group: {"count", "tokens", "names"}}, "skills", "files"} of one owner.

    Group "aevra" has "always" too: the count and tokens of its tools that every question sends.
    """
    args = (request, owner, service, body)
    groups, always = {}, ()
    if agent_on(service):
        for name, read in (
            ("aevra", aevra_tools),
            ("mcp", mcp_tools),
            ("google", google_tools),
        ):
            entries = part(name, read, *args)
            if entries:
                groups[name] = entries
        if "aevra" in groups:
            always = part("always", always_tools, *args) or ()
    texts = {name: definitions(entries) for name, entries in groups.items()}
    if always:
        sent = {item["name"] for item in always}
        others = [item for item in groups["aevra"] if item["name"] not in sent]
        # The frame goes with the tools of every question: it is there as soon as one tool is.
        texts["always"] = definitions(always).join(TOOL_FRAME)
        texts["aevra"] = definitions(others)
    counted = dict(zip(texts, await sizes(request, service, list(texts.values()))))
    if always and None not in (counted["aevra"], counted["always"]):
        counted["aevra"] += counted["always"]
    result = {
        "tools": {
            name: {
                "count": len(entries),
                "tokens": counted[name],
                "names": [item["name"] for item in entries[:MAX_NAMES]],
            }
            for name, entries in groups.items()
        }
    }
    if always:
        result["tools"]["aevra"]["always"] = {
            "count": len(always),
            "tokens": counted["always"],
        }
    for name, read in (("skills", skill_names), ("files", instruction_files)):
        rows = part(name, read, *args)
        if rows is not None:
            result[name] = rows[:MAX_NAMES]
    LOGGER.info(
        "context_catalog_read owner_id=%s groups=%d tools=%d skills=%d files=%d",
        owner,
        len(groups),
        sum(len(entries) for entries in groups.values()),
        len(result.get("skills", ())),
        len(result.get("files", ())),
    )
    return result
