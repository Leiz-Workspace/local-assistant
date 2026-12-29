"""ADR-210 §5.1: the SKILL.md port, its scopes, tiers and finite error codes."""

import dataclasses

import pytest

from src.application.ports.skill_source import (
    MAX_SKILL_BODY_BYTES,
    ROOT_KINDS,
    SCOPE_TIER,
    SCOPES,
    SKILL_ERROR_CODES,
    STATES,
    SkillDoc,
    SkillEntry,
    SkillLibraryError,
    tier_of,
)
from tests.test_agent_create_tools import ReadyTools, full_registry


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


def test_scopes_tiers_and_states_follow_the_adr():
    assert SCOPES == ("user", "workspace")
    assert ROOT_KINDS == ("config", "workspace_aevra", "workspace_claude")
    assert SCOPE_TIER == {"user": "owner", "workspace": "third_party"}
    assert STATES[0] == "ok" and "shadowed" in STATES and "scan_limit" in STATES
    assert MAX_SKILL_BODY_BYTES == 12000
    for scope in ("project", "claude"):
        with pytest.raises(ValueError, match="skill_scope_invalid"):
            tier_of(scope)


def test_skill_doc_is_duck_compatible_with_skill_manifest():
    doc = SkillDoc(entry(), "Use a formal tone.", "a" * 64, False)
    assert doc.instructions == "Use a formal tone." and doc.raw_sha256 == "a" * 64
    assert doc.entry.tier == "owner" and doc.entry.workspace_id is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        doc.instructions = "other"


def test_skill_library_error_accepts_only_finite_codes():
    error = SkillLibraryError("skill_not_found")
    assert error.code == "skill_not_found" and str(error) == "skill_not_found"
    assert "skill_conflict" in SKILL_ERROR_CODES
    with pytest.raises(ValueError, match="skill_error_code_invalid"):
        SkillLibraryError("free text from a skill")


def test_attachment_names_and_ids_default_to_empty():
    registry = full_registry(ReadyTools())
    assert registry.attachments == () and registry.attachment_ids == ()
