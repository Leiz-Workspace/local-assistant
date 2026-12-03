"""Expose owner-scoped artifact and kept-upload listing, download and deletion from the harness disk store (ADR-202)."""

import asyncio
import logging
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from apps.api.services.files import file_io
from apps.harness.routes import ClosingStreamingResponse, HarnessRoute, owner_service
from apps.harness.service import HarnessError
from src.infrastructure.artifact_store import CHUNK_BYTES, ArtifactStoreError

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


@router.get("/artifacts/{identifier}/content")
async def artifact_content(identifier: UUID, request: Request):
    """Download verified artifact bytes as an attachment that is never cached or sniffed."""
    owner, _ = await owner_service(request)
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


@router.delete("/files/{identifier}")
async def remove_file(identifier: UUID, request: Request):
    """Delete one kept upload and its manifest."""
    owner, _ = await owner_service(request)
    try:
        return await file_io(artifact_store(request).remove, owner, identifier, "files")
    except ArtifactStoreError as error:
        raise store_error(error) from None
