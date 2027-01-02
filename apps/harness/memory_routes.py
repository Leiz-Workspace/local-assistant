"""Owner memory and AEVRA.md custom-instruction routes (ADR-207 §6.1).

Every route resolves the owner from the browser session or bearer principal; writes go
through the CSRF-checked browser boundary or a bearer token. Errors are finite codes and
audit logs never carry memory or instruction text.
"""

import logging
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import Field, StrictBool, model_validator

from apps.harness.routes import Contract, HarnessRoute, owner_service
from apps.harness.service import HarnessError
from src.application.services.harness_instructions import (
    InstructionsError,
    read_workspace_instructions,
)
from src.application.services.harness_memory import (
    MAX_ENTRIES,
    MAX_ENTRIES_BYTES,
    SCHEMA_VERSION,
    MemoryError,
)
from src.application.services.main_profiles import main_profile
from src.application.services.memory_policy import (
    KINDS,
    MAX_ENTRY_CHARS,
    MAX_NOTE_CHARS,
)
from src.application.services.memory_prompt import render_memory

LOGGER = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/harness", route_class=HarnessRoute)
Kind = Literal[KINDS]


class MemoryEntryInput(Contract):
    """One entry the owner adds in the panel; the store normalizes and checks the text."""

    text: str = Field(min_length=1, max_length=4000)
    kind: Kind
    body: str = Field(default="", max_length=8000)
    scope_id: str = Field(default="global", max_length=64)


class MemoryEntryPatch(Contract):
    """A text, kind and/or note change, bound to the entry revision the owner edited."""

    text: str | None = Field(default=None, min_length=1, max_length=4000)
    kind: Kind | None = None
    body: str | None = Field(default=None, max_length=8000)
    rev: int = Field(ge=1)

    @model_validator(mode="after")
    def require_change(self):
        if self.text is None and self.kind is None and self.body is None:
            raise ValueError("empty_patch")
        return self


class MemorySettingsInput(Contract):
    use_memory: StrictBool
    auto_save: StrictBool


class MemoryResetInput(Contract):
    confirm: str = Field(default="", max_length=16)


class InstructionsInput(Contract):
    """The whole new global AEVRA.md; sha256_base guards against an edit made elsewhere."""

    text: str = Field(max_length=65536)
    sha256_base: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class MigrationInput(Contract):
    text: str = Field(min_length=1, max_length=65536)


def memory_store(request):
    return getattr(request.app.state, "memory_store", None)


def memory_jobs(request):
    return getattr(request.app.state, "memory_jobs", None)


def auto_save_available(request, service) -> bool:
    """The extractor runs only on a main profile with memory jobs composed."""
    return main_profile(service.profile) and memory_jobs(request) is not None


def require_store(request):
    store = memory_store(request)
    if store is None:
        raise HarnessError("memory_unavailable", 503)
    return store


def memory_call(function, *arguments, **options):
    try:
        return function(*arguments, **options)
    except MemoryError as error:
        raise HarnessError(error.code, error.status) from None


def memory_body(request, service, owner, view) -> dict:
    """The GET /memory body for one view."""
    jobs = memory_jobs(request)
    selection = render_memory(view, query="")
    summary = dict(view.summary)
    summary["stale"] = view.stale
    summary["state"] = jobs.summary_state(owner) if jobs is not None else "idle"
    return {
        "enabled": True,
        "schema_version": SCHEMA_VERSION,
        "revision": view.revision,
        "settings": dict(view.settings),
        "auto_save_available": auto_save_available(request, service),
        "entries": list(view.entries),
        "summary": summary,
        # Whether notes of saved entries may still be on their way.
        "writing": jobs is not None and jobs.writing(owner),
        "proposals": list(view.proposals),
        "limits": {
            "max_entries": MAX_ENTRIES,
            "max_entry_chars": MAX_ENTRY_CHARS,
            "max_note_chars": MAX_NOTE_CHARS,
            "max_total_bytes": MAX_ENTRIES_BYTES,
        },
        "usage": dict(view.usage),
        "prompt": {
            "chars": selection.chars,
            "entries_included": len(selection.entries),
            "summary_included": selection.summary_used,
        },
        "evidence_only": True,
    }


@router.get("/memory")
async def memory_state(request: Request):
    """Return the owner's entries, summary, settings and pending proposals."""
    owner, service = await owner_service(request)
    store = memory_store(request)
    if store is None:
        return {"enabled": False}
    view = memory_call(store.view, owner)
    return memory_body(request, service, owner, view)


@router.post("/memory/entries")
async def add_memory_entry(body: MemoryEntryInput, request: Request):
    """Add one owner entry (origin owner_edit)."""
    owner, _ = await owner_service(request)
    store = require_store(request)
    entry, _ = memory_call(
        store.add,
        owner,
        body.text,
        body.kind,
        origin="owner_edit",
        scope_id=body.scope_id,
        body=body.body,
    )
    view = memory_call(store.view, owner)
    return JSONResponse({"entry": entry, "revision": view.revision}, status_code=201)


@router.patch("/memory/entries/{entry_id}")
async def update_memory_entry(entry_id: UUID, body: MemoryEntryPatch, request: Request):
    """Edit one entry's text, kind and/or note if it is still at the edited revision."""
    owner, _ = await owner_service(request)
    store = require_store(request)
    entry, _ = memory_call(
        store.update,
        owner,
        entry_id,
        text=body.text,
        kind=body.kind,
        body=body.body,
        rev=body.rev,
    )
    view = memory_call(store.view, owner)
    return {"entry": entry, "revision": view.revision}


@router.delete("/memory/entries/{entry_id}")
async def delete_memory_entry(entry_id: UUID, request: Request):
    owner, _ = await owner_service(request)
    store = require_store(request)
    memory_call(store.delete, owner, entry_id)
    view = memory_call(store.view, owner)
    return {"deleted": True, "revision": view.revision}


@router.put("/memory/settings")
async def set_memory_settings(body: MemorySettingsInput, request: Request):
    """Turn reading memory in chats and auto-save on or off for this owner."""
    owner, _ = await owner_service(request)
    store = require_store(request)
    settings = memory_call(
        store.set_settings, owner, use_memory=body.use_memory, auto_save=body.auto_save
    )
    view = memory_call(store.view, owner)
    return {"settings": settings, "revision": view.revision}


@router.post("/memory/reset")
async def reset_memory(body: MemoryResetInput, request: Request):
    """Delete every entry, the summary, the journal and proposals; settings stay."""
    owner, _ = await owner_service(request)
    if body.confirm != "reset":
        raise HarnessError("memory_reset_confirm_required", 422)
    store = require_store(request)
    deleted = memory_call(store.reset, owner)
    view = memory_call(store.view, owner)
    return {"deleted": deleted, "revision": view.revision}


@router.post("/memory/reviews")
async def retired_memory_review(request: Request):
    """Retired with the whole-file memory (ADR-207 §6.1)."""
    await owner_service(request)
    raise HarnessError("memory_endpoint_retired", 410)


@router.post("/memory/remember")
async def retired_memory_remember(request: Request):
    """Retired with the whole-file memory (ADR-207 §6.1)."""
    await owner_service(request)
    raise HarnessError("memory_endpoint_retired", 410)


def instructions_store(request):
    store = getattr(request.app.state, "instructions_store", None)
    if store is None:
        raise HarnessError("instructions_unavailable", 503)
    return store


def instructions_call(function, *arguments, **options):
    try:
        return function(*arguments, **options)
    except InstructionsError as error:
        raise HarnessError(error.code, error.status) from None


def workspace_catalog(request):
    workspace = getattr(request.app.state, "workspace_service", None)
    return getattr(workspace, "catalog", None)


@router.get("/instructions")
async def get_instructions(request: Request, workspace_id: UUID | None = None):
    """Return the global AEVRA.md and, when asked, the workspace AEVRA.md preview."""
    owner, _ = await owner_service(request)
    store = instructions_store(request)
    view = instructions_call(store.read, owner)
    workspace = None
    if workspace_id is not None:
        catalog = workspace_catalog(request)
        if catalog is None:
            # Chat refuses a workspace_id on this stack, so the preview must refuse it too.
            raise HarnessError("workspace_unavailable", 503)
        workspace = instructions_call(
            read_workspace_instructions, catalog, owner, workspace_id
        ).public()
    return {
        "global": view.public(),
        "workspace": workspace,
        "migrated_from_browser": store.migrated(owner),
    }


@router.put("/instructions")
async def put_instructions(body: InstructionsInput, request: Request):
    """Replace the global AEVRA.md; an empty text removes it."""
    owner, _ = await owner_service(request)
    store = instructions_store(request)
    view = instructions_call(
        store.write, owner, body.text, sha256_base=body.sha256_base
    )
    return view.public()


@router.post("/instructions/migrate")
async def migrate_instructions(body: MigrationInput, request: Request):
    """Move the browser's old default system message into an empty global AEVRA.md once."""
    owner, _ = await owner_service(request)
    store = instructions_store(request)
    migrated, reason = instructions_call(store.migrate, owner, body.text)
    if migrated:
        return {"migrated": True}
    return {"migrated": False, "reason": reason}
