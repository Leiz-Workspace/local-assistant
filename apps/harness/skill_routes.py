"""SKILL.md skill routes (ADR-210 §7.1): list every scope, view one file, write user scope.

Only ``user`` skills (the owner's config folder) can be created, replaced or removed here;
``workspace`` and ``claude`` skills are read-only through Aevra. A skill grants nothing, and
the text returned by these routes never reaches the model from here.
"""

import json
import logging
import os
import re
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Request

from apps.harness.routes import HarnessRoute, owner_service
from apps.harness.service import HarnessError
from src.application.ports.skill_source import SCOPES, SkillLibraryError
from src.infrastructure.skill_library import name_digest

LOGGER = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/harness", route_class=HarnessRoute)
SHA256 = re.compile(r"[0-9a-f]{64}")
# HTTP status of each skill code on these routes; any other code answers 409. Chat uses
# chat_tools.STATUS instead, where an unresolvable selection is 409 for every code (ADR-210
# §6.5, §7.4 "HTTP status by surface"); clients read the code, never the status.
STATUS = {
    "skill_not_found": 404,
    "skill_exists": 409,
    "skill_conflict": 409,
    "skill_read_only": 403,
    "skill_invalid_frontmatter": 422,
    "skill_name_mismatch": 422,
    "skill_too_large": 413,
    "skill_legacy": 422,
    "skill_path_invalid": 422,
}
# The PUT body: exactly these keys (the text is the owner's own; never echoed on refusal).
PUT_KEYS = frozenset({"text", "sha256_base"})


def skill_failure(error):
    """Turn a SkillLibraryError into the finite HarnessError the API answers."""
    return HarnessError(error.code, STATUS.get(error.code, 409))


def library_of(service):
    library = getattr(service, "skill_library", None)
    if library is None:
        raise HarnessError("harness_unavailable", 503)
    return library


def checked_workspace(library, owner, workspace_id):
    """Refuse a workspace the owner does not have, like AEVRA.md does (personal_instructions)."""
    if workspace_id is None:
        return None
    if library.workspace_catalog is None:
        raise HarnessError("workspace_unavailable", 503)
    if not library.owns_workspace(owner, workspace_id):
        raise HarnessError("workspace_not_found", 404)
    return workspace_id


def home_hint(path):
    """Show a path under the home directory as ~/..., never as an absolute home path."""
    home = Path(os.path.expanduser("~"))
    try:
        return "~/" + str(Path(path).relative_to(home))
    except ValueError:
        return str(path)


def path_hint(library, record, label):
    """Where the owner finds the file, without an absolute home path (ADR-210 §7.1)."""
    entry = record.entry
    tail = f"{entry.name}/SKILL.md"
    if entry.root_kind == "config":
        if library.config_root is not None:
            relative = home_hint(library.config_root)
            if relative.startswith("~/"):
                return f"{relative}/{tail}"
        return f"$XDG_CONFIG_HOME/aevra/skills/{tail}"
    if entry.root_kind == "workspace_aevra":
        return f"{label or 'workspace'}/.aevra/skills/{tail}"
    if entry.root_kind == "workspace_claude":
        return f"{label or 'workspace'}/.claude/skills/{tail}"
    if record.bundle:
        return f"~/.claude/skills/…/{tail}"
    return f"~/.claude/skills/{tail}"


def skill_rows(library, records, labels):
    """Public rows of a scan, shadowed and refused entries included (the UI lists all)."""
    winners = {
        record.entry.name: record.entry.scope
        for record in records
        if record.entry.state != "shadowed"
    }
    rows = []
    for record in records:
        entry = record.entry
        label = labels.get(entry.workspace_id) if entry.workspace_id else None
        rows.append(
            dict(
                scope=entry.scope,
                name=entry.name,
                description=entry.description,
                tier=entry.tier,
                state=entry.state,
                shadowed_by=winners.get(entry.name)
                if entry.state == "shadowed"
                else None,
                bytes=entry.bytes,
                truncated=record.truncated,
                has_files=entry.has_files,
                editable=entry.scope == "user",
                path_hint=path_hint(library, record, label),
                ignored_keys=list(entry.ignored_keys),
                workspace_label=label,
                version=record.version,
            )
        )
    return rows


@router.get("/skills")
async def list_skills(request: Request, workspace_id: UUID | None = None):
    """List every SKILL.md skill the owner can see, by scope, with its state."""
    owner, service = await owner_service(request)
    library = library_of(service)
    workspace = checked_workspace(library, owner, workspace_id)
    records = library.records(owner, workspace)
    labels = dict(library.workspaces(owner))
    LOGGER.info("product_skills_listed owner_id=%s entries=%d", owner, len(records))
    return skill_rows(library, records, labels)


@router.get("/skills/workspaces")
async def skill_workspaces(request: Request):
    """The owner's workspaces by label, so the UI never asks for a UUID."""
    owner, service = await owner_service(request)
    library = library_of(service)
    return [
        {"workspace_id": str(identifier), "label": label}
        for identifier, label in library.workspaces(owner)
    ]


@router.get("/skills/{scope}/{name}")
async def show_skill(
    scope: str, name: str, request: Request, workspace_id: UUID | None = None
):
    """One skill's row plus its raw file for the viewer and editor."""
    owner, service = await owner_service(request)
    library = library_of(service)
    if scope not in SCOPES:
        raise HarnessError("skill_not_found", 404)
    workspace = checked_workspace(library, owner, workspace_id)
    try:
        record, text, sha256 = library.raw(owner, workspace, scope, name)
    except SkillLibraryError as error:
        raise skill_failure(error) from None
    labels = dict(library.workspaces(owner))
    records = library.records(owner, workspace)
    row = next(
        (
            item
            for item in skill_rows(library, records, labels)
            if item["scope"] == scope and item["name"] == name
        ),
        skill_rows(library, (record,), labels)[0],
    )
    LOGGER.info(
        "product_skill_viewed owner_id=%s scope=%s name_sha=%s",
        owner,
        scope,
        name_digest(name),
    )
    return {**row, "text": text, "sha256": sha256}


async def put_body(request):
    """Parse the PUT body by hand so a refusal never echoes the owner's skill text."""
    try:
        body = json.loads(await request.body())
    except (ValueError, UnicodeDecodeError):
        raise HarnessError("invalid_request", 422) from None
    if not isinstance(body, dict) or set(body) != PUT_KEYS:
        raise HarnessError("invalid_request", 422)
    text, base = body["text"], body["sha256_base"]
    if not isinstance(text, str):
        raise HarnessError("invalid_request", 422)
    if base is not None and (not isinstance(base, str) or not SHA256.fullmatch(base)):
        raise HarnessError("invalid_request", 422)
    return text, base


@router.put("/skills/user/{name}")
async def put_skill(name: str, request: Request):
    """Create (sha256_base null) or replace one user skill; the text must parse."""
    owner, service = await owner_service(request)
    library = library_of(service)
    text, base = await put_body(request)
    try:
        library.write_user(name, text, base)
        record, _, sha256 = library.raw(owner, None, "user", name)
    except SkillLibraryError as error:
        LOGGER.warning("product_skill_write_refused code=%s", error.code)
        raise skill_failure(error) from None
    LOGGER.info(
        "product_skill_written owner_id=%s name_sha=%s created=%s",
        owner,
        name_digest(name),
        base is None,
    )
    row = skill_rows(library, (record,), {})[0]
    return {**row, "sha256": sha256}


@router.put("/skills/{scope}/{name}")
async def put_read_only(scope: str, name: str, request: Request):
    """Workspace and claude skills are read-only through Aevra."""
    await owner_service(request)
    raise HarnessError("skill_read_only", 403)


@router.delete("/skills/user/{name}")
async def delete_skill(name: str, request: Request, sha256_base: str = ""):
    """Remove a user SKILL.md (the base must match); other files in its folder stay."""
    owner, service = await owner_service(request)
    library = library_of(service)
    if not SHA256.fullmatch(sha256_base):
        raise HarnessError("skill_conflict", 409)
    try:
        removed = library.remove_user(name, sha256_base)
    except SkillLibraryError as error:
        raise skill_failure(error) from None
    LOGGER.info(
        "product_skill_removed owner_id=%s name_sha=%s removed=%s",
        owner,
        name_digest(name),
        removed,
    )
    return {"removed": removed}


@router.delete("/skills/{scope}/{name}")
async def delete_read_only(scope: str, name: str, request: Request):
    """Workspace and claude skills are read-only through Aevra."""
    await owner_service(request)
    raise HarnessError("skill_read_only", 403)
