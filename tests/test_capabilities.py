"""The capability registry is the one source of every tool list (ADR-210 §8, agent C)."""

import ast
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from apps.cli import tools as cli_tools
from apps.harness import chat_tools, document_tools, inference, route_hints, routes
from src.application.ports.skill_source import SKILL_ERROR_CODES
from src.application.services import (
    agent_loop,
    capabilities,
    creation_intent,
    memory_policy,
    tool_registry,
)

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "src/application/services/capabilities.py"
AEVRA = ROOT / "apps/harness/static/aevra"
P5_ROWS = ("skill.read_file", "file.convert", "doc.edit_docx")


def test_each_id_and_command_appears_exactly_once():
    ids = [item.id for item in capabilities.CAPABILITIES if item.id]
    commands = [item.command for item in capabilities.CAPABILITIES if item.command]
    assert len(ids) == len(set(ids)) and len(commands) == len(set(commands))
    assert all(item.id or item.command for item in capabilities.CAPABILITIES)
    assert sorted(capabilities.COMMAND_ORDER) == sorted(commands)
    assert sorted(capabilities.STATUS_ORDER) == sorted(commands)
    assert len(set(capabilities.READ_ORDER)) == len(capabilities.READ_ORDER)
    assert set(capabilities.READ_ORDER) <= set(ids)
    assert capabilities.CREATE_ORDER == capabilities.names(
        slot="create", order=capabilities.CREATE_ORDER
    )
    assert set(capabilities.CREATE_ORDER) == set(capabilities.names(slot="create"))


def test_graph_names_known_tools_only():
    ids = set(capabilities.BY_ID)
    for item in capabilities.CAPABILITIES:
        assert set(item.follow_ups or ()) <= ids, item.id
        assert set(item.unlocks) <= ids, item.id
        assert item.after <= {"create", "code", "calc"}, item.id
        if item.slot == "create":
            assert item.effect == "A" and item.creation_kind and item.follow_ups == ()
        if item.id is not None:
            assert item.description and item.slot and item.effect, item.id


def test_p5_rows_follow_section_8_3():
    convert = capabilities.BY_ID["file.convert"]
    edit = capabilities.BY_ID["doc.edit_docx"]
    read_file = capabilities.BY_ID["skill.read_file"]
    assert (convert.command, convert.effect, convert.slot, convert.seconds) == (
        "convert",
        "A",
        "transform",
        100,
    )
    assert (edit.command, edit.effect, edit.slot, edit.seconds) == (
        "edit-docx",
        "A",
        "transform",
        240,
    )
    assert convert.follow_ups == () and edit.follow_ups == ()
    assert (convert.plan_budget, edit.plan_budget) == (False, True)
    assert (read_file.effect, read_file.slot, read_file.group) == (
        "R",
        "extra",
        "skill",
    )
    assert read_file.follow_ups is None and read_file.command is None
    assert capabilities.BY_ID["skill.load"].follow_ups is None
    assert capabilities.follow_up_unlocks() == {
        "skill.load": frozenset({"skill.read_file"})
    }
    for name in P5_ROWS:
        assert not capabilities.BY_ID[name].untainted_agent, name
    assert capabilities.names(slot="transform") == ("file.convert", "doc.edit_docx")
    assert (convert.ui.title, convert.ui.running) == (
        "Chuyển định dạng",
        "Đang chuyển định dạng…",
    )
    assert (edit.ui.title, edit.ui.running) == ("Sửa tệp Word", "Đang sửa tệp Word…")
    assert read_file.ui.title == "Đọc tệp của skill"


def test_p5_rows_stay_out_of_the_measured_lists():
    """The P5 rows are inert data: no measured order or count includes them."""
    for name in P5_ROWS:
        assert name not in capabilities.READ_ORDER
        assert name not in capabilities.CREATE_ORDER
        assert name not in tool_registry.EXTRA_ITEMS
        assert name not in tool_registry.PROMOTED_ITEMS
        assert name not in tool_registry.CREATE_TOOLS
    assert tool_registry.EXTRA_ITEMS == ("memory.remember", "skill.load")


def test_registry_constants_are_derived():
    assert tool_registry.CREATE_TOOLS == capabilities.create_tools()
    assert list(tool_registry.CREATE_TOOLS) == list(capabilities.CREATE_ORDER)
    assert tool_registry.CREATE_DESCRIPTIONS == {
        name: capabilities.BY_ID[name].description for name in capabilities.CREATE_ORDER
    }
    for table in (
        tool_registry.FILE_DESCRIPTIONS,
        tool_registry.WORKSPACE_DESCRIPTIONS,
    ):
        for name, text in table.items():
            assert text == capabilities.BY_ID[name].description
    assert set(tool_registry.FILE_DESCRIPTIONS) == set(capabilities.names(group="file"))
    assert tool_registry.CODE_DESCRIPTION == capabilities.BY_ID["code.run"].description
    assert tool_registry.EXTRA_ITEMS == capabilities.names(
        slot="extra", order=capabilities.READ_ORDER
    )
    assert tool_registry.PROMOTED_ITEMS == capabilities.names(
        slot="promoted", order=capabilities.READ_ORDER
    )
    assert tool_registry.WORKSPACE_TOOLS == capabilities.names(
        group="workspace", order=capabilities.READ_ORDER
    )
    assert tool_registry.EXPLICIT_READS == {
        "time.now": "time",
        "calc": "calc",
        "web.search": "search",
        "web.fetch": "fetch",
    }


def test_inference_and_loop_constants_are_derived():
    assert inference.CREATE_TOOL_NAMES == frozenset(capabilities.CREATE_ORDER)
    assert inference.FORMAT_TOOL_NAMES == capabilities.format_rule_names()
    assert inference.FORMAT_TOOL_NAMES == {"doc.create_pdf", "deck.create_pptx"}
    assert inference.CODE_TOOL_NAMES == frozenset(capabilities.names(effect="C"))
    assert inference.CODE_TOOL_NAMES == {"code.run", "file.edit_plan"}
    assert agent_loop.FOLLOW_UPS == capabilities.follow_ups()
    assert agent_loop.CREATE_AFTER == capabilities.after("create")
    assert agent_loop.CODE_AFTER == capabilities.after("code")
    assert agent_loop.CALC_AFTER == capabilities.after("calc")
    assert agent_loop.CREATION_KINDS == capabilities.creation_kinds()
    assert set(agent_loop.CREATION_KINDS) == set(tool_registry.CREATE_TOOLS)
    # Tools without a follow-up entry keep the remaining catalog (MCP, skills).
    assert "skill.load" not in agent_loop.FOLLOW_UPS
    assert "skill.read_file" not in agent_loop.FOLLOW_UPS


def test_taint_lists_are_derived_and_d3_is_fixed():
    assert memory_policy.UNTAINTED_AGENT_TOOLS == capabilities.untainted_agent()
    assert memory_policy.UNTAINTED_EXPLICIT_TOOLS == capabilities.untainted_explicit()
    assert memory_policy.UNTAINTED_AGENT_TOOLS == {
        "time.now",
        "calc",
        "memory.remember",
        "skill.load",
        "doc.create_docx",
        "sheet.create_xlsx",
        "file.create_md",
        "file.create_csv",
        "image.generate",
        "doc.create_pdf",
        "deck.create_pptx",
        "music.generate",
    }
    assert memory_policy.UNTAINTED_EXPLICIT_TOOLS == {
        "time",
        "calc",
        "md",
        "csv",
        "docx",
        "xlsx",
        "image",
        "pdf",
        "pptx",
        "music",
    }
    # ADR-210 §19 question 3 (owner, 2026-12-10): PDF and PowerPoint carry the same flags
    # as Word and Excel.
    for name in (
        "doc.create_docx",
        "sheet.create_xlsx",
        "doc.create_pdf",
        "deck.create_pptx",
    ):
        item = capabilities.BY_ID[name]
        assert item.untainted_agent and item.untainted_explicit, name


def test_chat_tools_are_derived():
    assert list(chat_tools.TOOLS) == list(capabilities.COMMAND_ORDER)
    for name, spec in chat_tools.TOOLS.items():
        item = capabilities.BY_COMMAND[name]
        assert (spec.name, spec.effect, spec.seconds, spec.needs_argument) == (
            name,
            item.effect,
            item.seconds,
            item.needs_argument,
        )
    assert chat_tools.CREATION_TOOLS == ("docx", "xlsx", "md", "csv", "pdf", "pptx")
    assert chat_tools.IMAGE_TOOL_SECONDS == capabilities.IMAGE_TOOL_SECONDS
    assert chat_tools.TOOLS["image"].seconds == capabilities.IMAGE_TOOL_SECONDS


def test_status_order_is_pinned():
    class State:
        pass

    tools = chat_tools.ChatTools(
        type("App", (), {"state": State()})(), fetcher=object(), office=object()
    )
    # ADR-233: "music" is listed only while its flag is on, so /status stays as it was.
    assert tuple(tools.capabilities(False)["tools"]) == tuple(
        name for name in capabilities.STATUS_ORDER if name != "music"
    )
    for reason, listed in (("music_disabled", False), ("music_weights_missing", True)):
        tools.app.state.music_readiness = SimpleNamespace(ready=False, reason=reason)
        assert ("music" in tools.capabilities(True)["tools"]) is listed
    assert tuple(tools.capabilities(False)["tools"]) == capabilities.STATUS_ORDER


def test_route_hints_tool_literal_is_built_from_the_commands():
    assert set(route_hints.Tool.__args__) == set(capabilities.COMMAND_ORDER)
    for name in capabilities.COMMAND_ORDER:
        hint = route_hints.RouteHint(event="sent", tools=[name], chosen=name)
        assert hint.chosen == name
    with pytest.raises(ValueError):
        route_hints.RouteHint(event="sent", tools=["skill.load"])


def test_tool_stub_names_cover_every_id_and_command():
    """D4: skill.load history stubs are kept now (R13)."""
    assert routes.TOOL_STUB_NAMES == frozenset(capabilities.BY_ID) | frozenset(
        capabilities.BY_COMMAND
    )
    assert {"skill.load", "skill.read_file", "file.convert", "doc.edit_docx"} <= (
        routes.TOOL_STUB_NAMES
    )
    assert frozenset(tool_registry.ARGS_SCHEMAS) <= routes.TOOL_STUB_NAMES


def test_args_schemas_name_known_ids():
    assert set(tool_registry.ARGS_SCHEMAS) <= set(capabilities.BY_ID)
    # Every id except the skill tools (whose grammar is built per turn) has a static schema.
    assert set(capabilities.BY_ID) - set(tool_registry.ARGS_SCHEMAS) <= {
        "skill.load",
        "skill.read_file",
    }


def test_document_kinds_are_creation_ids():
    assert set(creation_intent.DOCUMENT_KINDS) <= set(capabilities.names(slot="create"))


def test_document_tools_names_keep_the_artifact_label():
    """D8: stored artifact rows say file.create_text for /md and /csv; everything else is the id."""
    for command, label in document_tools.TOOL_NAMES.items():
        item = capabilities.BY_COMMAND[command]
        if command in {"md", "csv"}:
            assert label == "file.create_text"
            assert item.id == f"file.create_{command}"
        else:
            assert label == item.id, command


def test_cli_tables_are_derived():
    assert cli_tools.TOOL_SECONDS == {
        name: chat_tools.TOOLS[name].seconds for name in capabilities.COMMAND_ORDER
    }
    assert cli_tools.CHAT_TOOL_SECONDS == cli_tools.TOOL_SECONDS
    assert cli_tools.NEEDS_ARGUMENT == {
        name for name, spec in chat_tools.TOOLS.items() if spec.needs_argument
    }
    assert cli_tools.CREATION_TOOLS == tuple(
        tool_registry.CREATE_TOOLS[name] for name in capabilities.CREATE_ORDER
    )
    assert set(cli_tools.TOOL_HELP) == {"kb", "image"}


def error_codes(path, start):
    """Keys of one exported JavaScript object literal."""
    source = path.read_text(encoding="utf-8")
    body = source[source.index(start) :]
    body = body[: body.index("\n};") if "\n};" in body else body.index("\n});")]
    return set(re.findall(r'^\s+"?([a-z][a-z0-9_]*)"?:', body, re.MULTILINE))


def test_every_status_code_has_a_browser_text():
    """D10: each finite /chat tool code has Vietnamese text in api.js ERRORS or codes.js."""
    texts = error_codes(AEVRA / "api.js", "export const ERRORS = {")
    # SKILL_ERRORS is spread into api.js ERRORS (ADR-210 §5.6).
    assert "  ...SKILL_ERRORS," in (AEVRA / "api.js").read_text(encoding="utf-8")
    for table in ("AGENT_STEP_ERRORS", "PANEL_ERRORS", "SKILL_ERRORS"):
        texts |= error_codes(
            AEVRA / "codes.js", f"export const {table} = Object.freeze({{"
        )
    assert sorted(set(chat_tools.STATUS) - texts) == []


def test_status_covers_the_skill_and_transform_codes():
    assert SKILL_ERROR_CODES <= set(chat_tools.STATUS)
    assert chat_tools.STATUS["transform_source_invalid"] == 422
    assert chat_tools.STATUS["skill_legacy"] == 422
    # §6.5: an unresolvable explicit selection answers 409 before any inference.
    for code in ("skill_not_found", "skill_unsafe_permissions"):
        assert chat_tools.STATUS[code] == 409


def test_module_is_a_leaf():
    """Standard library imports only; never apps.*, the registry, inference or the loop."""
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            roots.add(node.module.split(".")[0])
    assert roots <= set(sys.stdlib_module_names) | {"__future__"}, roots
