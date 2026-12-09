"""ADR-210 step 0: the shared P5 interfaces exist and every new ToolRegistry input is inert."""

import dataclasses
import json
from uuid import uuid4

import pytest

from src.application.ports.skill_source import (
    EMPTY_SKILL_VIEW,
    MAX_CATALOG_BYTES,
    MAX_CATALOG_DESCRIPTION_BYTES,
    MAX_LOADED_SKILLS,
    MAX_SKILL_BODY_BYTES,
    ROOT_KINDS,
    SCOPE_TIER,
    SCOPES,
    SKILL_ERROR_CODES,
    STATES,
    SkillCatalogRow,
    SkillDoc,
    SkillEntry,
    SkillFileChunk,
    SkillLibraryError,
    SkillView,
    tier_of,
)
from src.application.services.capability_router import (
    NO_ROUTE,
    ROUTE_DOCUMENT_PREFIX,
    ROUTE_GROUPS,
    ROUTE_SKILL_PREFIX,
    ROUTER_OUTCOMES,
    ROUTER_SECONDS,
    Route,
)
from src.application.services.tool_registry import CREATE_TOOLS, CreationFlags
from tests.test_agent_create_tools import ALL_ON, ReadyTools, full_registry


def entry(name="formal-email-vi", scope="user", **changes):
    values = dict(
        scope=scope,
        name=name,
        description="Viết email trang trọng.",
        tier=tier_of(scope),
        state="ok",
        root_kind="config",
        bytes=120,
        raw_sha256="0" * 64,
        has_files=False,
        ignored_keys=(),
    )
    values.update(changes)
    return SkillEntry(**values)


# --- skill_source port -------------------------------------------------------------------------


def test_scopes_tiers_and_states_follow_the_adr():
    assert SCOPES == ("user", "workspace", "claude")
    assert ROOT_KINDS == ("config", "workspace_aevra", "workspace_claude", "claude")
    assert SCOPE_TIER == {
        "user": "owner",
        "workspace": "third_party",
        "claude": "third_party",
    }
    assert STATES[0] == "ok" and "shadowed" in STATES and "scan_limit" in STATES
    assert (MAX_CATALOG_BYTES, MAX_CATALOG_DESCRIPTION_BYTES) == (2400, 120)
    assert (MAX_SKILL_BODY_BYTES, MAX_LOADED_SKILLS) == (12000, 2)
    with pytest.raises(ValueError, match="skill_scope_invalid"):
        tier_of("project")


def test_skill_doc_is_duck_compatible_with_skill_manifest():
    doc = SkillDoc(entry(), "Use a formal tone.", "a" * 64, False)
    assert doc.instructions == "Use a formal tone." and doc.raw_sha256 == "a" * 64
    assert doc.entry.tier == "owner" and doc.entry.workspace_id is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        doc.instructions = "other"


def test_skill_library_error_accepts_only_finite_codes():
    error = SkillLibraryError("skill_not_found")
    assert error.code == "skill_not_found" and str(error) == "skill_not_found"
    assert "skill_load_limit" in SKILL_ERROR_CODES
    with pytest.raises(ValueError, match="skill_error_code_invalid"):
        SkillLibraryError("free text from a skill")


def test_file_chunk_and_catalog_row_shapes():
    chunk = SkillFileChunk("user", "x", "references/a.md", 0, "text", None, 4)
    assert chunk.next_offset is None and chunk.file_bytes == 4
    row = SkillCatalogRow("x", "desc")
    assert json.dumps([row.as_json()], separators=(",", ":")) == (
        '[{"name":"x","description":"desc"}]'
    )


def test_empty_view_is_the_default_and_resolves_nothing():
    assert EMPTY_SKILL_VIEW == SkillView()
    assert EMPTY_SKILL_VIEW.empty and EMPTY_SKILL_VIEW.entry("x") is None
    view = SkillView(
        catalog=(SkillCatalogRow("a", "d"), SkillCatalogRow("", "+1 more skills")),
        names=("a",),
        entries=(entry("a", "claude", root_kind="claude"),),
    )
    assert not view.empty
    assert view.entry("a").tier == "third_party" and view.entry("") is None


# --- capability_router names ------------------------------------------------------------------


def test_router_names_and_route_parts():
    assert ROUTE_GROUPS == (
        "none",
        "image",
        "compute",
        "memory",
        "convert",
        "edit_docx",
    )
    assert "web" not in ROUTE_GROUPS and "file" not in ROUTE_GROUPS
    assert (ROUTE_DOCUMENT_PREFIX, ROUTE_SKILL_PREFIX) == ("document:", "skill:")
    assert ROUTER_SECONDS == 3 and ROUTER_OUTCOMES[0] == "ok"
    assert NO_ROUTE == Route("none", False)
    assert Route("document:pdf").document_kind == "pdf"
    assert Route("document:pdf").skill_name is None
    assert Route("skill:formal-email-vi").skill_name == "formal-email-vi"
    assert Route("document:").document_kind is None
    assert Route("image", True).deliberate is True


# --- ToolRegistry keywords accepted and inert --------------------------------------------------


def snapshot(registry):
    return (
        json.dumps(registry.catalog(), ensure_ascii=False, sort_keys=False),
        registry.creation_seconds(),
        registry.code_seconds(),
    )


@pytest.mark.parametrize("creation", [CreationFlags(), ALL_ON])
def test_p5_keywords_do_not_change_the_catalog(creation):
    tools = ReadyTools(CREATE_TOOLS.values())
    base = full_registry(tools, creation=creation)
    view = SkillView(
        catalog=(SkillCatalogRow("a", "d"),),
        names=("a",),
        entries=(entry("a"),),
    )
    loaded = full_registry(
        tools,
        creation=creation,
        skill_view=view,
        transform_tools=object(),
        transform_sources=({"id": str(uuid4()), "name": "a.docx", "suffix": "docx"},),
        transform_intent=object(),
        attachments=("a.docx",),
        attachment_ids=(str(uuid4()),),
        route=Route("image", True),
    )
    assert snapshot(loaded) == snapshot(base)
    assert loaded.skill_view is view and loaded.route == Route("image", True)
    assert loaded.attachments == ("a.docx",) and len(loaded.transform_sources) == 1


def test_p5_keywords_default_to_empty_values():
    registry = full_registry(ReadyTools())
    assert registry.skill_view is None and registry.route is None
    assert registry.transform_tools is None and registry.transform_intent is None
    assert registry.transform_sources == ()
    assert registry.attachments == () and registry.attachment_ids == ()
