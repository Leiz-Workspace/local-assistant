"""Expose owner-scoped artifact and kept-upload listing, download and deletion from the harness disk store (ADR-202)."""

import asyncio
import logging
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response

from apps.api.services.files import file_io
from apps.harness.page_jobs import pages_view
from apps.harness.routes import ClosingStreamingResponse, HarnessRoute, owner_service
from apps.harness.service import HarnessError
from src.application.services.file_storage_policy import (
    OFFICE_REFUSALS,
    StoragePolicyError,
)
from src.application.services.office_plan_contract import (
    CONVERT_PAIRS,
    DOWNLOAD_PAIRS,
    SHEETS,
)
from src.infrastructure import office_create
from src.infrastructure.artifact_store import CHUNK_BYTES, ArtifactStoreError
from src.infrastructure.office_create import OfficeWorkerError

LOGGER = logging.getLogger(__name__)
NO_STORE = {
    "Cache-Control": "private, no-store",
    "X-Content-Type-Options": "nosniff",
}
# A downloaded artifact never runs as a page, even if a browser were to render it.
CONTENT_POLICY = "default-src 'none'; sandbox"
TEXT_MEDIA = frozenset({"text/csv", "text/markdown", "text/plain", "text/html"})

router = APIRouter(prefix="/api/v1/harness", route_class=HarnessRoute)


def artifact_store(request):
    """Return the disk store, or a finite unavailable error when no state directory is configured."""
    store = getattr(request.app.state, "artifact_store", None)
    if store is None:
        raise HarnessError("artifact_store_unavailable", 503)
    return store


def store_error(error):
    """Map a store failure to the product error type the API boundary already renders."""
    return HarnessError(error.code, error.status)


def disposition(name):
    """Build an attachment disposition with an ASCII fallback and the exact UTF-8 name."""
    fallback = "".join(
        character if character.isascii() and character.isprintable() else "_"
        for character in name
    ).replace('"', "_")
    return (
        f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"
    )


async def chunks(stream):
    """Yield the verified content off the event loop and close the file however the response ends."""
    try:
        while chunk := await asyncio.to_thread(stream.read, CHUNK_BYTES):
            yield chunk
    finally:
        stream.close()


@router.get("/artifacts")
async def list_artifacts(request: Request):
    """List the caller's artifacts, newest first, with usage against the per-owner quota."""
    owner, _ = await owner_service(request)
    store = artifact_store(request)
    return JSONResponse(
        dict(items=store.list(owner), **store.summary(owner)), headers=NO_STORE
    )


@router.get("/artifacts/{identifier}")
async def show_artifact(identifier: UUID, request: Request):
    """Return one owned artifact manifest; absent and foreign identifiers look the same."""
    owner, _ = await owner_service(request)
    try:
        row = artifact_store(request).get(owner, identifier)
    except ArtifactStoreError as error:
        raise store_error(error) from None
    return JSONResponse(row, headers=NO_STORE)


FORMAT_MEDIA = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "csv": "text/csv; charset=utf-8",
    "zip": "application/zip",
}


async def converted(request, owner, identifier, target):
    """One artifact in another format, made for this download; nothing new is stored."""
    from apps.harness.document_tools import open_verified_source

    store = artifact_store(request)
    tools = getattr(request.app.state, "chat_tools", None)
    if tools is None or not office_create.ready("convert"):
        raise HarnessError("convert_unavailable", 503)
    try:
        row = store.get(owner, identifier)
        suffix = row["name"].rsplit(".", 1)[-1].lower()
        # Every sheet of a workbook, not only the first one.
        wanted = SHEETS if (suffix, target) == ("xlsx", "csv") else target
        if (suffix, wanted) not in {**CONVERT_PAIRS, **DOWNLOAD_PAIRS}:
            raise HarnessError("convert_pair_unsupported", 422)
        stream = await file_io(
            open_verified_source,
            store,
            owner,
            "artifacts",
            row,
            suffix,
            reading=True,
            close_result=True,
        )
    except ArtifactStoreError as error:
        raise store_error(error) from None
    except StoragePolicyError as error:
        if error.code in OFFICE_REFUSALS:
            raise HarnessError(error.code, 415) from None
        raise HarnessError("convert_failed", 502) from None
    try:
        content, checks = await tools.office.convert(stream, suffix, wanted)
    except OfficeWorkerError as error:
        raise HarnessError(error.code, error.status) from None
    finally:
        stream.close()
    kind = "zip" if checks.get("sheets", 1) > 1 else target
    name = f"{row['name'].rsplit('.', 1)[0]}.{kind}"
    LOGGER.info(
        "artifact_download_converted owner_id=%s artifact_id=%s source=%s target=%s bytes=%d",
        owner,
        identifier,
        suffix,
        kind,
        len(content),
    )
    return Response(
        content,
        media_type=FORMAT_MEDIA[kind],
        headers={
            **NO_STORE,
            "Content-Disposition": disposition(name),
            "Content-Security-Policy": CONTENT_POLICY,
        },
    )


@router.get("/artifacts/{identifier}/content")
async def artifact_content(
    identifier: UUID,
    request: Request,
    # Annotated: the generation route calls this function itself, without a format.
    target: Annotated[
        Literal["pdf", "docx", "xlsx", "csv"] | None, Query(alias="format")
    ] = None,
):
    """Download verified artifact bytes as an attachment that is never cached or sniffed."""
    owner, _ = await owner_service(request)
    if target:
        return await converted(request, owner, identifier, target)
    store = artifact_store(request)
    try:
        row, stream = await asyncio.to_thread(store.open, owner, identifier)
    except ArtifactStoreError as error:
        raise store_error(error) from None
    media = row["media_type"]
    if media in TEXT_MEDIA:
        media += "; charset=utf-8"
    return ClosingStreamingResponse(
        chunks(stream),
        media_type=media,
        headers={
            **NO_STORE,
            "Content-Disposition": disposition(row["name"]),
            "Content-Length": str(row["size"]),
            "Content-Security-Policy": CONTENT_POLICY,
        },
    )


@router.delete("/artifacts/{identifier}")
async def remove_artifact(identifier: UUID, request: Request):
    """Delete one owned artifact and its manifest."""
    owner, _ = await owner_service(request)
    try:
        return await file_io(artifact_store(request).remove, owner, identifier)
    except ArtifactStoreError as error:
        raise store_error(error) from None


@router.get("/files")
async def list_files(request: Request):
    """List the caller's kept uploads (the files /read can open), newest first, with quota usage."""
    owner, _ = await owner_service(request)
    store = artifact_store(request)
    return JSONResponse(
        dict(items=store.list(owner, "files"), **store.summary(owner)),
        headers=NO_STORE,
    )


@router.get("/files/{identifier}")
async def show_file(identifier: UUID, request: Request):
    """Return one kept upload's manifest; absent and foreign identifiers look the same."""
    owner, _ = await owner_service(request)
    try:
        row = artifact_store(request).get(owner, identifier, "files")
    except ArtifactStoreError as error:
        raise store_error(error) from None
    return JSONResponse(row, headers=NO_STORE)


# What is known of a file that is still to be examined for the first time.
NO_PAGES = dict(total=0, scanned=0, read=0, unreadable=0, over_limit=0)


@router.get("/files/{identifier}/pages")
async def file_pages(identifier: UUID, request: Request):
    """Count what is read so far of one kept upload: scanned pages, pictures or a recording."""
    owner, _ = await owner_service(request)
    store = artifact_store(request)
    try:
        row = store.get(owner, identifier, "files")
    except ArtifactStoreError as error:
        raise store_error(error) from None
    jobs = getattr(request.app.state, "page_jobs", None)
    recordings = getattr(request.app.state, "recording_jobs", None)
    # Asked before the record is looked for: the worker may add it in between.
    wanted = jobs is not None and jobs.wanted(owner, row["id"])
    view = await file_io(pages_view, store, jobs, owner, row, recordings)
    if view is None and wanted:
        view = dict(NO_PAGES, state="waiting")
    if view is None:
        raise HarnessError("file_pages_not_found", 404)
    return JSONResponse(view, headers=NO_STORE)


@router.delete("/files/{identifier}")
async def remove_file(identifier: UUID, request: Request):
    """Delete one kept upload and its manifest."""
    owner, _ = await owner_service(request)
    try:
        return await file_io(artifact_store(request).remove, owner, identifier, "files")
    except ArtifactStoreError as error:
        raise store_error(error) from None
