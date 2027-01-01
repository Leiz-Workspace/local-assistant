"""Receive recordings, videos and large files in parts, straight to disk, and then read them.

A part that breaks off keeps what arrived: the client asks how much that was and goes on from
there. Reading a complete file is a job of its own, as shrinking a PDF takes longer than a tunnel
waits for one answer: the client asks for the result until it is there.
"""

import asyncio
import hashlib
import logging
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, ValidationError

from apps.api.core.deployment import vision_allowed
from apps.api.services.files import file_io
from apps.harness import attachments
from apps.harness.page_jobs import pages_view
from apps.harness.routes import ATTACHMENT_BYTES, owner_service
from apps.harness.service import HarnessError
from src.application.services.file_storage_policy import (
    StoragePolicyError,
    normalize_filename,
)
from src.application.services.page_text import SavedPages
from src.application.services.recording_text import recording_content
from src.infrastructure import media_prepare
from src.infrastructure.artifact_store import ArtifactStoreError
from src.infrastructure.media_mux import MediaMuxError, private_dir
from src.infrastructure.page_store import PageStoreError

LOGGER = logging.getLogger(__name__)
MAX_OPEN = 3
# An upload without a part for so long is forgotten; earlier when its owner needs the place.
IDLE_SECONDS, STALE_SECONDS = 6 * 3600, 600
# How long the outcome of a complete upload can still be asked for.
RESULT_SECONDS = 600
# How long one request waits for the outcome before it says that the work goes on.
FINISH_SECONDS = 25
MAX_WAITING_BYTES = 4 * 1024**3
# A clip needs 42 GiB (media_mux.DISK_FLOOR_BYTES); 3 GiB more for the sound and pictures taken out.
DISK_FLOOR_BYTES = 45 * 1024**3
REQUEST_BYTES = 4096
# The file is all right and the server was busy: the next request reads the same bytes again.
AGAIN = frozenset({"attachment_busy", "inference_busy", "core_paused"})
REFUSALS = {
    "media_unavailable": ("media_unavailable", 503),
    "media_keep_off": ("media_keep_off", 409),
    "media_too_long": ("media_too_long", 413),
    "media_unreadable": ("media_unreadable", 415),
    "media_empty": ("media_empty", 422),
    "media_disk_full": ("media_disk_full", 507),
    "media_sandbox_failed": ("attachments_unavailable", 503),
    "media_timeout": ("extraction_timeout", 413),
    "invalid_file_content": ("invalid_file_content", 415),
    "pdf_too_large": ("pdf_too_large", 413),
}


class UploadStart(BaseModel):
    """What the client says of a file before it sends the first part."""

    model_config = ConfigDict(extra="forbid")

    name: Annotated[StrictStr, Field(min_length=1, max_length=1024)]
    size: Annotated[StrictInt, Field(ge=0)]
    media: Annotated[StrictStr, Field(max_length=255)] = ""


@dataclass(eq=False)
class Upload:
    """One file on its way: what was declared, what arrived and who works on it."""

    owner: UUID
    name: str
    suffix: str
    media: str
    size: int
    path: Path
    file: object
    id: UUID = field(default_factory=uuid4)
    received: int = 0
    digest: object = field(default_factory=hashlib.sha256)
    touched: float = field(default_factory=time.monotonic)
    # The size a PDF was brought down to.
    shrunk: int | None = None
    # The task that writes a part, the one that reads the complete file, and the end of all this.
    writer: asyncio.Task | None = None
    work: asyncio.Task | None = None
    timer: asyncio.TimerHandle | None = None
    # Whether the bytes are still on disk.
    held: bool = True

    @property
    def recording(self):
        """Whether it was sent as a recording or video; its content decides later."""
        return self.suffix in media_prepare.MEDIA_SUFFIXES


def refusal(code):
    """The product error of a finite media code."""
    return HarnessError(*REFUSALS[code])


def media_name(value):
    """Validate the display name of a recording, which the document names do not know."""
    stem, _, suffix = value.rpartition(".")
    try:
        name = normalize_filename(f"{stem}.txt")
    except StoragePolicyError as error:
        raise attachments.policy_error(error) from None
    return name.removesuffix("txt") + suffix.lower()


def checked_start(app, service, start):
    """Refuse a file nobody could read before a byte of it is sent; return its Upload fields."""
    suffix = start.name.rpartition(".")[2].lower()
    if suffix in media_prepare.MEDIA_SUFFIXES:
        name, media, most = media_name(start.name), "", media_prepare.MAX_MEDIA_BYTES
        if (code := attachments.media_refusal(app)) is not None:
            raise refusal(code)
    else:
        name, suffix = attachments.checked_name(start.name)
        media = attachments.checked_media(start.media, suffix)
        if attachments.KINDS.get(suffix) == "image" and not vision_allowed(
            service.profile
        ):
            raise HarnessError("vision_unavailable", 503)
        most = attachments.MAX_UPLOAD_BYTES
        if suffix == "pdf":
            most = attachments.max_pdf_bytes(app)
    if start.size == 0:
        raise HarnessError("attachment_empty", 422)
    if start.size > most:
        raise HarnessError("attachment_upload_too_large", 413)
    return dict(name=name, suffix=suffix, media=media, size=start.size)


def open_uploads(state_dir):
    """The Uploads beside the state directory; None without one, or when it cannot be used.

    Call it once the state directory is locked by this process: what an earlier one left is
    removed.
    """
    if state_dir is None:
        return None
    path = Path(state_dir)
    root = path.with_name(path.name + "-media")
    try:
        return Uploads(root / "uploads")
    except (MediaMuxError, OSError) as error:
        LOGGER.error("product_uploads_disabled error=%s", type(error).__name__)
        return None


class Uploads:
    """The files on their way and, for a while, the outcome of those that were read."""

    def __init__(self, root):
        """Create the private directory and remove what an earlier process left there."""
        self.root, self.items = Path(root), {}
        for folder in (self.root.parent, self.root):
            os.close(private_dir(folder))
        for left in self.root.iterdir():
            if left.is_dir() and not left.is_symlink():
                shutil.rmtree(left)
            else:
                left.unlink()

    async def close(self):
        """End every transfer and every work and remove the files."""
        for upload in list(self.items.values()):
            await self.forget(upload)

    def get(self, owner, identifier):
        """The upload of this owner; somebody else's is as unknown as none."""
        upload = self.items.get(identifier)
        if upload is None or upload.owner != owner:
            raise HarnessError("upload_not_found", 404)
        return upload

    def on_disk(self, owner=None):
        """The uploads whose bytes are on disk, of one person or of all."""
        return [
            upload
            for upload in self.items.values()
            if upload.held and owner in (None, upload.owner)
        ]

    async def begin(self, app, owner, fields):
        """Open one upload, or refuse it for want of room."""
        large = (
            fields["suffix"] in media_prepare.MEDIA_SUFFIXES
            or fields["size"] > attachments.MAX_UPLOAD_BYTES
        )
        waiting = 0
        if fields["suffix"] in media_prepare.MEDIA_SUFFIXES:
            waiting = await file_io(app.state.recording_jobs.queued_bytes, owner)
        own = self.on_disk(owner)
        if len(own) >= MAX_OPEN:
            # Mostly a tab that was closed: nobody will send the rest.
            stale = [
                upload
                for upload in own
                if upload.writer is None
                and (upload.work is None or upload.work.done())
                and time.monotonic() - upload.touched >= STALE_SECONDS
            ]
            if not stale:
                raise HarnessError("attachment_busy", 429)
            oldest = min(stale, key=lambda upload: upload.touched)
            own.remove(oldest)
            self.remove(oldest)
        waiting += sum(upload.size for upload in own if upload.recording)
        if fields["suffix"] in media_prepare.MEDIA_SUFFIXES and (
            waiting + fields["size"] > MAX_WAITING_BYTES
        ):
            raise HarnessError("media_queue_full", 429)
        coming = sum(upload.size - upload.received for upload in self.on_disk())
        free = attachments.free_bytes(self.root) - coming - fields["size"]
        # A document of the usual size may use the room it always could.
        if free < (DISK_FLOOR_BYTES if large else attachments.SPOOL_RESERVE_BYTES):
            LOGGER.warning("product_upload_disk_full free_mib=%d", free // 1024**2)
            raise HarnessError("media_disk_full", 507)
        identifier = uuid4()
        path = self.root / str(identifier)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        file = os.fdopen(os.open(path, flags, 0o600), "wb")
        upload = Upload(owner=owner, id=identifier, path=path, file=file, **fields)
        self.items[upload.id] = upload
        self.keep_for(upload, IDLE_SECONDS)
        return upload

    def keep_for(self, upload, seconds):
        """Forget the upload after so long unless something happens before."""
        if upload.timer is not None:
            upload.timer.cancel()
        upload.timer, upload.touched = None, time.monotonic()
        if self.items.get(upload.id) is upload:
            loop = asyncio.get_running_loop()
            upload.timer = loop.call_later(seconds, self.remove, upload)

    def drop_bytes(self, upload):
        """Delete the file of an upload whose content is not needed any more."""
        upload.held = False
        try:
            upload.file.close()
        except OSError:
            # The rest could not be written; it goes anyway.
            LOGGER.warning("product_upload_close_failed owner_id=%s", upload.owner)
        upload.path.unlink(missing_ok=True)

    def remove(self, upload):
        """Take an upload nobody works on out of the list, with its file."""
        self.items.pop(upload.id, None)
        if upload.timer is not None:
            upload.timer.cancel()
        self.drop_bytes(upload)

    async def forget(self, upload):
        """End what is going on with an upload and remove it."""
        self.items.pop(upload.id, None)
        tasks = [task for task in (upload.writer, upload.work) if task is not None]
        for task in tasks:
            task.cancel()
        try:
            if tasks:
                await attachments.join(*tasks)
        finally:
            self.remove(upload)

    async def end_writer(self, upload):
        """End a part that still hangs, mostly on a connection that is gone."""
        while (writer := upload.writer) is not None:
            writer.cancel()
            await asyncio.wait({writer})
            if upload.writer is writer:
                upload.writer = None
                self.keep_for(upload, IDLE_SECONDS)

    async def write(self, request, upload):
        """Append one body, counting every piece as it arrives."""
        part = 0
        async for chunk in attachments.body_chunks(request):
            part += len(chunk)
            if (
                part > attachments.PART_BYTES
                or upload.received + len(chunk) > upload.size
            ):
                LOGGER.warning(
                    "product_upload_bytes_rejected owner_id=%s", upload.owner
                )
                raise HarnessError("attachment_upload_too_large", 413)
            upload.file.write(chunk)
            upload.digest.update(chunk)
            upload.received += len(chunk)

    async def receive(self, request, upload, offset):
        """Take one part that begins at ``offset``; return how much is there now."""
        await self.end_writer(upload)
        if self.items.get(upload.id) is not upload:
            raise HarnessError("upload_not_found", 404)
        if offset != upload.received or upload.work is not None:
            raise HarnessError("upload_offset_invalid", 409)
        if upload.timer is not None:
            upload.timer.cancel()
        writer = upload.writer = asyncio.create_task(self.write(request, upload))
        try:
            await asyncio.wait({writer})
        finally:
            writer.cancel()
            await attachments.join(writer)
            if upload.writer is writer:
                upload.writer = None
                self.keep_for(upload, IDLE_SECONDS)
        if writer.cancelled():
            raise HarnessError("client_disconnected", 499)
        if isinstance(writer.exception(), OSError):
            # What the file holds is unknown now.
            LOGGER.error("product_upload_storage_failed owner_id=%s", upload.owner)
            await self.forget(upload)
            raise HarnessError("media_disk_full", 507)
        writer.result()
        return upload.received

    async def finish(self, request, owner, service, upload):
        """The outcome of a complete upload, or None while the work goes on."""
        if upload.received != upload.size:
            raise HarnessError("upload_offset_invalid", 409)
        await self.end_writer(upload)
        work = upload.work
        if (
            work is not None
            and work.done()
            and not work.cancelled()
            and getattr(work.exception(), "code", None) in AGAIN
        ):
            work = None
        if work is None:
            if self.items.get(upload.id) is not upload:
                raise HarnessError("upload_not_found", 404)
            if upload.timer is not None:
                upload.timer.cancel()
            work = asyncio.create_task(self.read(request, owner, service, upload))
            # Nobody may ask for the outcome any more.
            work.add_done_callback(lambda task: task.cancelled() or task.exception())
            upload.work = work
        await asyncio.wait({work}, timeout=FINISH_SECONDS)
        if not work.done():
            return None
        if work.cancelled():
            raise HarnessError("upload_not_found", 404)
        return work.result()

    async def read(self, request, owner, service, upload):
        """Read the complete file, keep the bytes only for another try, and keep the outcome."""
        try:
            await file_io(upload.file.close)
            read = read_recording if upload.recording else read_document
            answer = await read(request, owner, service, upload)
        except Exception as error:
            if isinstance(error, media_prepare.MediaError):
                error = refusal(error.code)
            elif not isinstance(error, HarnessError):
                LOGGER.error(
                    "product_upload_read_failed owner_id=%s error=%s",
                    owner,
                    type(error).__name__,
                )
                error = HarnessError("attachments_unavailable", 503)
            if error.code in AGAIN:
                self.keep_for(upload, IDLE_SECONDS)
            else:
                self.drop_bytes(upload)
                self.keep_for(upload, RESULT_SECONDS)
            raise error from None
        self.drop_bytes(upload)
        self.keep_for(upload, RESULT_SECONDS)
        return answer


def path_sha256(path):
    """The digest of a file on disk."""
    with open(path, "rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


async def read_document(request, owner, service, upload):
    """Read a document as the extraction route does, a very large PDF after making it smaller."""
    digest = upload.digest.hexdigest()
    if upload.size > attachments.MAX_UPLOAD_BYTES and upload.shrunk is None:
        upload.shrunk = await media_prepare.shrink_pdf(
            upload.path, upload.path, attachments.MAX_UPLOAD_BYTES
        )
    if upload.shrunk is not None:
        digest = await file_io(path_sha256, upload.path)
    with open(upload.path, "rb") as source:
        answer = await attachments.extract_source(
            request,
            owner,
            service,
            source,
            upload.name,
            upload.suffix,
            upload.media,
            upload.shrunk or upload.size,
            digest,
            spool="parts",
            watch=False,
        )
    return dict(answer, upload_bytes=upload.size, shrunk_bytes=upload.shrunk)


async def read_recording(request, owner, service, upload):
    """Hand a recording to the one who hears it; answer with its transcript as far as it goes."""
    app = request.app
    # The owner may have changed the settings since the first part.
    if (code := attachments.media_refusal(app)) is not None:
        raise refusal(code)
    found = await media_prepare.probe(upload.path)
    jobs, store = app.state.recording_jobs, app.state.artifact_store
    digest = upload.digest.hexdigest()
    try:
        row = await file_io(jobs.accept, owner, upload.path, upload.name, digest, found)
    except ArtifactStoreError as error:
        raise HarnessError(error.code, error.status) from None
    except PageStoreError as error:
        raise HarnessError(error.code, 507) from None
    saved = await file_io(SavedPages.of, store, owner, row["sha256"])
    if saved is None:
        raise HarnessError("attachments_unavailable", 503)
    content, info = recording_content(row["name"], saved, (), ATTACHMENT_BYTES)
    pages = await file_io(
        pages_view, store, getattr(app.state, "page_jobs", None), owner, row, jobs
    )
    LOGGER.info(
        "product_recording_accepted owner_id=%s kind=%s seconds=%d upload_bytes=%d",
        owner,
        found["kind"],
        found["seconds"],
        upload.size,
    )
    return dict(
        name=row["name"],
        content=content,
        size=len(content.encode("utf-8")),
        media_type=row["media_type"],
        upload_bytes=upload.size,
        kept_size=row["size"],
        sha256=digest,
        page_count=saved.record["total"],
        unit="minute",
        included_pages=info["included_pages"],
        vlm_pages=[],
        omitted_pages=info["omitted_pages"],
        truncated=info["truncated"],
        # The head of the transcript says what to doubt.
        review_required=False,
        content_trust="untrusted",
        file_id=row["id"],
        pages=pages,
        # The transcript is indexed when all of it is there.
        index_state=None,
        image=None,
        note=None,
        shrunk_bytes=None,
    )


router = APIRouter(
    prefix="/api/v1/harness/uploads", route_class=attachments.AttachmentRoute
)


async def owned(request):
    """The owner, the product coordinator and the uploads of this process."""
    owner, service = await owner_service(request)
    uploads = getattr(request.app.state, "uploads", None)
    if uploads is None or not attachments.sandbox_ready():
        raise HarnessError("attachments_unavailable", 503)
    return owner, service, uploads


@router.post("")
async def start_upload(request: Request):
    """Announce one file: its name, type and size are judged before any byte is sent."""
    owner, service, uploads = await owned(request)
    body = b""
    async for chunk in attachments.body_chunks(request):
        body += chunk
        if len(body) > REQUEST_BYTES:
            raise HarnessError("request_limit", 413)
    try:
        start = UploadStart.model_validate_json(body)
    except ValidationError:
        # The default answer would repeat the name of the file.
        raise HarnessError("upload_request_invalid", 422) from None
    fields = checked_start(request.app, service, start)
    upload = await uploads.begin(request.app, owner, fields)
    LOGGER.info(
        "product_upload_started owner_id=%s suffix=%s bytes=%d",
        owner,
        upload.suffix,
        upload.size,
    )
    return dict(id=str(upload.id), part_bytes=attachments.PART_BYTES)


@router.post("/{identifier}/finish")
async def finish_upload(identifier: UUID, request: Request):
    """Read the complete file and answer as the extraction route does, or 202 while that goes on."""
    owner, service, uploads = await owned(request)
    answer = await uploads.finish(
        request, owner, service, uploads.get(owner, identifier)
    )
    return JSONResponse({"state": "working"}, 202) if answer is None else answer


@router.post("/{identifier}/{offset}")
async def receive_part(identifier: UUID, offset: int, request: Request):
    """Take the raw bytes that begin at ``offset`` of the file."""
    owner, _, uploads = await owned(request)
    upload = uploads.get(owner, identifier)
    attachments.identity_encoded(request)
    return dict(received=await uploads.receive(request, upload, offset))


@router.get("/{identifier}")
async def upload_progress(identifier: UUID, request: Request):
    """How much of the file is here."""
    owner, _, uploads = await owned(request)
    return dict(received=uploads.get(owner, identifier).received)


@router.delete("/{identifier}")
async def cancel_upload(identifier: UUID, request: Request):
    """Forget one file, whether it is still arriving or already being read."""
    owner, _, uploads = await owned(request)
    await uploads.forget(uploads.get(owner, identifier))
    return dict(removed=True)
