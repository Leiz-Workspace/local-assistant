"""ADR-209 §7.4: promoted catalog entries beyond the measured cap, never displacing a tool."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness.inference import build_action_request
from src.application.services.agent_loop import build_action_schema
from src.application.services.tool_registry import (
    ARGS_SCHEMAS,
    CODE_DESCRIPTION,
    CODE_RUN_SECONDS,
    CREATE_TOOLS,
    MAX_ITEMS,
    PROMOTED_ITEMS,
    WORKSPACE_TOOLS,
    ToolRegistry,
    ToolSpec,
)
from tests.test_agent_create_tools import (
    READ_TOOLS,
    ReadyTools,
    Retrieval,
    full_registry,
)

READY = SimpleNamespace(ready=True)


def names(registry):
    return [item["name"] for item in registry.catalog()]


def creation_names(tools):
    """The creation entries a plain catalog offers with these tools (after the reads)."""
    return [name for name in names(full_registry(tools)) if name in CREATE_TOOLS]


def test_promoted_names_are_pinned():
    assert PROMOTED_ITEMS == (
        "file.search",
        "file.edit_plan",
        "code.run",
        "workspace.inventory",
        "workspace.search",
        "workspace.read",
    )
    assert WORKSPACE_TOOLS == PROMOTED_ITEMS[3:]
    assert CODE_RUN_SECONDS == 120


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"code_requested": True},
        {"code_runner": READY},
        {"code_runner": SimpleNamespace(ready=False), "code_requested": True},
        {"code_runner": SimpleNamespace(ready="yes"), "code_requested": True},
        {"code_runner": READY, "code_requested": "yes"},
        {"code_runner": READY, "code_requested": 1},
        {"rag_scope": ()},
    ],
    ids=[
        "none",
        "no-runner",
        "not-requested",
        "not-ready",
        "ready-not-bool",
        "str",
        "int",
        "empty-scope",
    ],
)
def test_without_promotion_the_catalog_is_unchanged(options):
    """No promoted entry ever appears unless its own condition holds exactly."""
    tools = ReadyTools(CREATE_TOOLS.values())
    plain = full_registry(tools)
    other = full_registry(tools, **options)
    assert other.catalog() == plain.catalog()
    assert names(plain) == READ_TOOLS + creation_names(tools)
    assert "doc.create_docx" in names(plain)
    assert not set(names(other)) & set(PROMOTED_ITEMS[1:])
    assert other.code_seconds() == 0


def test_code_run_takes_a_place_beyond_the_full_cap():
    tools = ReadyTools(CREATE_TOOLS.values())
    registry = full_registry(tools, code_runner=READY, code_requested=True)
    catalog = registry.catalog()
    assert names(registry) == READ_TOOLS + ["code.run"] + creation_names(tools)
    assert names(registry)[:MAX_ITEMS] == READ_TOOLS
    (entry,) = [item for item in catalog if item["name"] == "code.run"]
    assert entry["effect"] == "C"
    assert entry["description"] == CODE_DESCRIPTION
    assert entry["args"] == ARGS_SCHEMAS["code.run"]
    assert entry["args"]["required"] == ["code"]
    # A turn without data inputs: no files property, no inputs list (ADR-209 §7.1).
    assert set(entry["args"]["properties"]) == {"code"}
    assert "inputs" not in entry
    assert registry.code_seconds() == CODE_RUN_SECONDS


def test_code_run_follows_the_other_extras():
    tools = ReadyTools(CREATE_TOOLS.values())
    registry = full_registry(
        tools,
        code_runner=READY,
        code_requested=True,
        memory_requested=True,
        skill_registry=SimpleNamespace(),
        installed_skill=SimpleNamespace(
            manifest=SimpleNamespace(identifier="sheet-helper")
        ),
    )
    assert names(registry) == (
        READ_TOOLS
        + ["memory.remember", "skill.load", "code.run"]
        + creation_names(tools)
    )


def test_time_now_goes_before_the_first_promoted_entry():
    """Under the cap, time.now still precedes the extras and promoted entries."""
    registry = ToolRegistry(
        ReadyTools(),
        uuid4(),
        store=SimpleNamespace(),
        code_runner=READY,
        code_requested=True,
    )
    assert names(registry) == [
        "calc",
        "web.search",
        "web.fetch",
        "file.outline",
        "file.read_range",
        "file.grep",
        "time.now",
        "code.run",
    ]
    with_memory = ToolRegistry(
        ReadyTools(),
        uuid4(),
        store=SimpleNamespace(),
        memory=SimpleNamespace(),
        memory_requested=True,
        code_runner=READY,
        code_requested=True,
    )
    assert names(with_memory)[-3:] == ["time.now", "memory.remember", "code.run"]


def test_a_smaller_cap_keeps_its_reads_and_adds_only_code_run():
    registry = full_registry(
        ReadyTools(), max_items=3, code_runner=READY, code_requested=True
    )
    assert names(registry) == ["calc", "web.search", "time.now", "code.run"]


def test_code_run_needs_an_artifact_store():
    registry = ToolRegistry(
        ReadyTools(),
        uuid4(),
        retrieval=Retrieval(),
        code_runner=READY,
        code_requested=True,
    )
    assert "code.run" not in names(registry)
    assert registry.code_seconds() == 0


def test_rag_scope_promotes_file_search_beyond_the_cap():
    registry = full_registry(ReadyTools(), rag_scope=(str(uuid4()),))
    assert names(registry) == READ_TOOLS + ["file.search"]
    # A scope without retrieval promotes nothing.
    bare = ToolRegistry(
        ReadyTools(), uuid4(), store=SimpleNamespace(), rag_scope=(str(uuid4()),)
    )
    assert "file.search" not in names(bare)


def test_workspace_entries_need_their_builder(monkeypatch):
    monkeypatch.setattr(ToolRegistry, "_workspace_spec", lambda self, name: None)
    registry = full_registry(ReadyTools(), workspace_tools=SimpleNamespace())
    assert names(registry) == READ_TOOLS


def test_workspace_entries_take_places_beyond_the_cap(monkeypatch):
    def spec(self, name):
        return ToolSpec(name, "R", name, None, ARGS_SCHEMAS[name])

    monkeypatch.setattr(ToolRegistry, "_workspace_spec", spec)
    registry = full_registry(
        ReadyTools(),
        workspace_tools=SimpleNamespace(),
        code_runner=READY,
        code_requested=True,
    )
    assert names(registry) == READ_TOOLS + ["code.run", *WORKSPACE_TOOLS]
    assert names(full_registry(ReadyTools())) == READ_TOOLS
    under_cap = ToolRegistry(
        ReadyTools(),
        uuid4(),
        store=SimpleNamespace(),
        workspace_tools=SimpleNamespace(),
    )
    assert names(under_cap)[-4:] == ["time.now", *WORKSPACE_TOOLS]


def test_step_grammar_admits_the_code_run_call():
    registry = full_registry(ReadyTools(), code_runner=READY, code_requested=True)
    catalog = registry.catalog()
    content, schema, _ = build_action_request(
        [{"role": "user", "content": "Tính độ lệch chuẩn của 1, 2, 3, 4"}],
        catalog=catalog,
    )
    assert schema == build_action_schema(catalog)
    assert "code.run" in str(schema)
    assert "[Host: code]" in content[-1]["content"]
