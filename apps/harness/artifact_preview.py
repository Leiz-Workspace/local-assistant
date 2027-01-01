"""Build bounded, sanitized previews of owned artifacts and kept uploads for the web preview panel (ADR-202 D11).

DOCX and PPTX become PDF in the existing LibreOffice sandbox; PDF pages and images become one PNG
per request through the existing sandboxed page renderer; XLSX is read by the sandboxed workbook
reader (formulas are shown as text, never recalculated); CSV, Markdown and plain text are decoded on
the host; SVG must pass the creation tools' element allowlist. The client renders every preview as
text, an escaped table, escaped Markdown or an image, never as markup. Logs carry ids, kinds, sizes,
codes and durations only, never file names or content.
"""

import asyncio
import base64
import codecs
import csv
import io
import logging
import re
import tempfile
import time
import unicodedata
from collections import OrderedDict
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from apps.api.services.files import file_io
from apps.harness.artifacts import NO_STORE, artifact_store, store_error
from apps.harness.routes import HarnessRoute, owner_service
from apps.harness.service import HarnessError
from src.application.services.file_storage_policy import (
    OFFICE_REFUSALS,
    PLAIN_TEXT_SUFFIXES,
    StoragePolicyError,
)
from src.infrastructure import office_create
from src.infrastructure.artifact_store import ArtifactStoreError
from src.infrastructure.office_create import OfficeWorkerError

LOGGER = logging.getLogger(__name__)
PREVIEW_ROWS = 50
PREVIEW_COLUMNS = 20
PREVIEW_SHEETS = 8
CELL_CHARS = 256
TEXT_BYTES = 128 * 1024
CSV_BYTES = 256 * 1024
SVG_BYTES = 1024 * 1024
MAX_PAGE = 1000
# Conversion (60 s) plus one page render (25 s) and the source check fit in this bound.
PREVIEW_SECONDS = 100
CACHE_BYTES = 64 * 1024 * 1024
CACHE_ITEMS = 48
VIEWS = {
    **dict.fromkeys(PLAIN_TEXT_SUFFIXES, "text"),
    "pdf": "pages",
    "docx": "pages",
    "pptx": "pages",
    "png": "image",
    "jpg": "image",
    "jpeg": "image",
    "webp": "image",
    "xlsx": "table",
    "csv": "table",
    "md": "markdown",
    "txt": "text",
    "svg": "svg",
}
STATUS = {
    "preview_unsupported": 415,
    "preview_page_invalid": 422,
    "preview_busy": 429,
    "preview_timeout": 504,
    "preview_unavailable": 503,
    "preview_failed": 502,
    "preview_refused": 415,
    "preview_too_large": 413,
    # The reason /read and /convert give for the same file.
    **dict.fromkeys(OFFICE_REFUSALS, 415),
}
REFUSED = frozenset(
    {
        "invalid_file_content",
        "invalid_pdf_content",
        "file_type_mismatch",
        "invalid_ocr_content",
        "invalid_filename",
    }
)
CELL = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})")
# Control characters other than tab and line breaks never reach the client.
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

router = APIRouter(prefix="/api/v1/harness", route_class=HarnessRoute)


class PreviewFailure(Exception):
    """Carry one finite preview code without names or content."""

    def __init__(self, code):
        """Keep the public code."""
        self.code = code if code in STATUS else "preview_failed"
        super().__init__(self.code)


class PreviewCache:
    """Keep recent previews and converted PDFs in process memory under an item and byte bound."""

    def __init__(self, limit_bytes=CACHE_BYTES, limit_items=CACHE_ITEMS):
        """Start empty with the given bounds."""
        self.limit_bytes, self.limit_items = limit_bytes, limit_items
        self.items = OrderedDict()
        self.bytes = 0

    def get(self, key):
        """Return a cached value and mark it recently used, or None."""
        entry = self.items.get(key)
        if entry is None:
            return None
        self.items.move_to_end(key)
        return entry[0]

    def put(self, key, value, size):
        """Keep one value unless it alone exceeds the byte bound; evict the oldest beyond the bounds."""
        if size > self.limit_bytes:
            return
        previous = self.items.pop(key, None)
        if previous is not None:
            self.bytes -= previous[1]
        self.items[key] = (value, size)
        self.bytes += size
        while self.bytes > self.limit_bytes or len(self.items) > self.limit_items:
            _, (_, dropped) = self.items.popitem(last=False)
            self.bytes -= dropped


def preview_cache(app):
    """Return the process-wide preview cache, created on first use."""
    cache = getattr(app.state, "preview_cache", None)
    if cache is None:
        cache = app.state.preview_cache = PreviewCache()
    return cache


def clean_text(value, limit=None):
    """Drop control characters (keeping tab and line breaks) and cut to at most limit characters."""
    text = CONTROL.sub("", unicodedata.normalize("NFC", value))
    if limit is not None and len(text) > limit:
        return text[: limit - 1] + "…", True
    return text, False


def decode_prefix(stream, limit):
    """Decode at most limit bytes of UTF-8 text; report whether bytes remained after them."""
    raw = stream.read(limit + 1)
    more = len(raw) > limit
    decoder = codecs.getincrementaldecoder("utf-8-sig")("replace")
    text = decoder.decode(raw[:limit], final=not more)
    return text.replace("\r\n", "\n").replace("\r", "\n"), more


def column_name(index):
    """Return the spreadsheet column letters of a 1-based index."""
    name = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        name = chr(65 + remainder) + name
    return name


def column_index(letters):
    """Return the 1-based index of spreadsheet column letters."""
    value = 0
    for letter in letters:
        value = value * 26 + ord(letter) - 64
    return value


def grid(rows, total_rows, total_columns, name=None):
    """Shape one bounded sheet: numbered rows of cell texts and the cut flags."""
    width = min(total_columns, PREVIEW_COLUMNS)
    return dict(
        name=name,
        columns=[column_name(index) for index in range(1, width + 1)],
        rows=[
            dict(number=number, cells=(cells + [""] * width)[:width])
            for number, cells in rows
        ],
        total_rows=total_rows,
        total_columns=total_columns,
        truncated=total_rows > len(rows) or total_columns > width,
    )


def xlsx_table(stream):
    """Read the first rows of each worksheet through the sandboxed workbook reader."""
    from apps.harness import office_text
    from apps.harness.attachments import READS
    from src.infrastructure.xlsx_processor import process_xlsx

    # "display" adds the same formatted dates the chat attachment shows; it accepts the same
    # workbooks as "read" and falls back to the lexical view past its own budget.
    view = process_xlsx(stream, "display", **READS)
    sheets = []
    for sheet in view["sheets"][:PREVIEW_SHEETS]:
        cells, numbers, widest = {}, set(), 0
        for cell in sheet["cells"]:
            match = CELL.fullmatch(cell["cell"])
            text = office_text.cell_text(cell)
            if match is None or not text.strip():
                continue
            row, column = int(match[2]), column_index(match[1])
            numbers.add(row)
            widest = max(widest, column)
            if column <= PREVIEW_COLUMNS:
                cells[(row, column)] = clean_text(text, CELL_CHARS)[0]
        kept = sorted(numbers)[:PREVIEW_ROWS]
        rows = [
            (
                number,
                [
                    cells.get((number, column), "")
                    for column in range(1, min(widest, PREVIEW_COLUMNS) + 1)
                ],
            )
            for number in kept
        ]
        name = clean_text(sheet["name"], 128)[0]
        sheets.append(grid(rows, len(numbers), widest, name))
    return dict(
        sheets=sheets,
        total_sheets=len(view["sheets"]),
        truncated=len(view["sheets"]) > PREVIEW_SHEETS
        or any(item["truncated"] for item in sheets),
        formulas="text",
    )


def csv_table(stream):
    """Parse the first rows of a UTF-8 CSV prefix; cells stay text and nothing is evaluated."""
    text, more = decode_prefix(stream, CSV_BYTES)
    reader = csv.reader(io.StringIO(text, newline=""))
    rows, widest, count = [], 0, 0
    try:
        for record in reader:
            if not any(value.strip() for value in record):
                continue
            count += 1
            widest = max(widest, len(record))
            if len(rows) < PREVIEW_ROWS:
                rows.append(
                    (
                        reader.line_num,
                        [
                            clean_text(value, CELL_CHARS)[0]
                            for value in record[:PREVIEW_COLUMNS]
                        ],
                    )
                )
    except csv.Error:
        raise PreviewFailure("preview_failed") from None
    sheet = grid(rows, count, widest)
    sheet["truncated"] = sheet["truncated"] or more
    # Rows are counted in the decoded prefix only, so a cut file reports a lower bound.
    sheet["rows_partial"] = more
    return dict(sheets=[sheet], total_sheets=1, truncated=sheet["truncated"])


def text_body(stream):
    """Decode a bounded text prefix for escaped display."""
    text, more = decode_prefix(stream, TEXT_BYTES)
    return dict(text=clean_text(text)[0], truncated=more)


def svg_body(stream):
    """Return SVG text only when it passes the creation tools' element and attribute allowlist."""
    from src.infrastructure.office_output_checks import (
        OutputRejected,
        verify_svg_output,
    )

    data = stream.read(SVG_BYTES + 1)
    if len(data) > SVG_BYTES:
        raise PreviewFailure("preview_too_large")
    try:
        verify_svg_output(data)
    except OutputRejected:
        raise PreviewFailure("preview_refused") from None
    return dict(svg=data.decode("utf-8"))


def render_page(source, suffix, page):
    """Render one PDF page or image to a sanitized PNG in the existing page sandbox."""
    from apps.harness.attachments import SOURCE_POLICY
    from src.infrastructure.page_ocr import prepare_page

    result = prepare_page(
        source, suffix, page, "vlm", max_file_bytes=SOURCE_POLICY.max_file_bytes
    )
    image = result.get("image_base64")
    if not isinstance(image, str) or not image:
        raise PreviewFailure("preview_failed")
    base64.b64decode(image, validate=True)
    return dict(
        page=result["page_number"],
        page_count=result["page_count"],
        width=result["width"],
        height=result["height"],
        image=image,
    )


def render_bytes(content, page):
    """Render one page of in-memory PDF bytes through an anonymous file."""
    with tempfile.TemporaryFile() as source:
        source.write(content)
        source.seek(0)
        return render_page(source, "pdf", page)


def open_stored(store, owner, kind, row):
    """Open stored bytes after the store's size and digest check.

    ``row`` then says the size and the digest of what was opened: of a recording that is its
    transcript, which grows while it is being heard (ADR-257).
    """
    opened, stream = store.open(owner, UUID(row["id"]), kind)
    row.update(size=opened["size"], sha256=opened["sha256"])
    return stream


def read_stored(store, owner, kind, row, reader):
    """Open stored bytes, apply one reader and close the file however it ends."""
    with open_stored(store, owner, kind, row) as stream:
        return reader(stream)


def checked_office(store, owner, kind, row, suffix, reader=None):
    """Open stored bytes and pass them through the shared sandboxed verifier before reading."""
    from apps.harness.attachments import SOURCE_POLICY
    from src.infrastructure.file_verifier import verify_file

    stream = open_stored(store, owner, kind, row)
    try:
        verify_file(stream, f"source.{suffix}", policy=SOURCE_POLICY, reading=True)
        stream.seek(0)
        if reader is None:
            return stream
        with stream:
            return reader(stream)
    except BaseException:
        stream.close()
        raise


class SandboxSlot:
    """Take the single extraction slot; one still held after a short wait answers busy."""

    def __init__(self, app):
        """Bind the process-wide extraction slot."""
        from apps.harness.attachments import upload_slot

        self.slot = upload_slot(app)

    async def __aenter__(self):
        """Refuse when another extraction, /read or edit holds the sandbox."""
        from apps.harness.chat_tools import take_slot

        if not await take_slot(self.slot):
            raise PreviewFailure("preview_busy")

    async def __aexit__(self, *exc):
        """Release the slot."""
        self.slot.release()


async def converted_pdf(app, store, owner, kind, row, suffix, cache):
    """Return the PDF form of a stored DOCX or PPTX, converting it once per content digest."""
    key = (owner, kind, row["id"], row["sha256"], "pdf")
    cached = cache.get(key)
    if cached is not None:
        return cached
    tools = getattr(app.state, "chat_tools", None)
    if tools is None or not office_create.ready("convert"):
        raise PreviewFailure("preview_unavailable")
    # A chat tool would wait for the worker; an interactive preview answers busy at once.
    slot = getattr(tools.office, "slot", None)
    if slot is not None and slot.locked():
        raise PreviewFailure("preview_busy")
    async with SandboxSlot(app):
        stream = await file_io(
            checked_office, store, owner, kind, row, suffix, close_result=True
        )
    try:
        content, _ = await tools.office.convert(stream, suffix, "pdf")
    except OfficeWorkerError as error:
        raise PreviewFailure(
            "preview_busy"
            if error.code == "create_busy"
            else "preview_timeout"
            if error.code.endswith("_timeout")
            else "preview_unavailable"
            if error.code.endswith("_unavailable")
            else "preview_failed"
        ) from None
    finally:
        stream.close()
    cache.put(key, content, len(content))
    return content


async def page_preview(app, store, owner, kind, row, suffix, page, cache):
    """Render one page of a PDF, DOCX or PPTX, or the single page of an image."""
    from apps.harness.attachments import sandbox_ready

    if not sandbox_ready():
        raise PreviewFailure("preview_unavailable")
    if suffix in ("docx", "pptx"):
        content = await converted_pdf(app, store, owner, kind, row, suffix, cache)
        async with SandboxSlot(app):
            return await file_io(render_bytes, content, page)
    async with SandboxSlot(app):
        return await file_io(
            read_stored,
            store,
            owner,
            kind,
            row,
            lambda stream: render_page(stream, suffix, page),
        )


async def table_preview(app, store, owner, kind, row, suffix):
    """Read the first rows of a workbook (sandboxed) or a CSV (host, as text)."""
    if suffix == "csv":
        return await file_io(read_stored, store, owner, kind, row, csv_table)
    from apps.harness.attachments import sandbox_ready

    if not sandbox_ready():
        raise PreviewFailure("preview_unavailable")
    async with SandboxSlot(app):
        return await file_io(
            checked_office, store, owner, kind, row, suffix, xlsx_table
        )


async def build(app, store, owner, kind, row, suffix, view, page, cache):
    """Dispatch one preview kind; every branch returns plain JSON data."""
    if view in ("pages", "image"):
        return await page_preview(app, store, owner, kind, row, suffix, page, cache)
    if view == "table":
        return await table_preview(app, store, owner, kind, row, suffix)
    if view == "svg":
        return await file_io(read_stored, store, owner, kind, row, svg_body)
    return await file_io(read_stored, store, owner, kind, row, text_body)


def failure_code(error):
    """Map a sandbox or storage failure to one finite preview code."""
    code = getattr(error, "code", "")
    if code == "ocr_page_not_found":
        return "preview_page_invalid"
    if code in OFFICE_REFUSALS:
        return code
    if code in REFUSED:
        return "preview_refused"
    if code.endswith("_timeout"):
        return "preview_timeout"
    if code.endswith("_limits_exceeded"):
        return "preview_too_large"
    if code.endswith("_unavailable"):
        return "preview_unavailable"
    return "preview_failed"


async def preview(request, identifier, kind, page):
    """Return one owned item's preview as JSON; absent and foreign identifiers look the same."""
    owner, _ = await owner_service(request)
    store = artifact_store(request)
    try:
        row = store.get(owner, identifier, kind)
    except ArtifactStoreError as error:
        raise store_error(error) from None
    suffix = row["name"].rsplit(".", 1)[-1].lower()
    view = VIEWS.get(suffix)
    if view is None:
        raise HarnessError("preview_unsupported", STATUS["preview_unsupported"])
    if view not in ("pages", "image") and page != 1:
        raise HarnessError("preview_page_invalid", STATUS["preview_page_invalid"])
    cache = preview_cache(request.app)
    key = (owner, kind, row["id"], row["sha256"], view, page)
    body = cache.get(key)
    started = time.monotonic()
    if body is None:
        try:
            async with asyncio.timeout(PREVIEW_SECONDS):
                content = await build(
                    request.app, store, owner, kind, row, suffix, view, page, cache
                )
        except PreviewFailure as error:
            code = error.code
        except TimeoutError:
            code = "preview_timeout"
        except ArtifactStoreError as error:
            raise store_error(error) from None
        except (StoragePolicyError, OSError, ValueError, KeyError) as error:
            code = failure_code(error)
        except Exception:
            code = "preview_failed"
        else:
            code = None
        if code is not None:
            LOGGER.warning(
                "artifact_preview_failed kind=%s item_id=%s owner_id=%s view=%s code=%s",
                kind,
                row["id"],
                owner,
                view,
                code,
            )
            raise HarnessError(code, STATUS[code])
        body = dict(
            id=row["id"],
            name=row["name"],
            media_type=row["media_type"],
            size=row["size"],
            kind=view,
            **content,
        )
        if row["sha256"] == key[3]:
            cache.put(key, body, sum(len(str(value)) for value in body.values()))
    LOGGER.info(
        "artifact_preview_served kind=%s item_id=%s owner_id=%s view=%s page=%d ms=%d",
        kind,
        row["id"],
        owner,
        view,
        page,
        int((time.monotonic() - started) * 1000),
    )
    return JSONResponse(body, headers=NO_STORE)


@router.get("/artifacts/{identifier}/preview")
async def artifact_preview(
    identifier: UUID, request: Request, page: int = Query(1, ge=1, le=MAX_PAGE)
):
    """Preview one owned artifact: a page image, the first rows, or sanitized text."""
    return await preview(request, identifier, "artifacts", page)


@router.get("/files/{identifier}/preview")
async def file_preview(
    identifier: UUID, request: Request, page: int = Query(1, ge=1, le=MAX_PAGE)
):
    """Preview one owned kept upload the same way as an artifact."""
    return await preview(request, identifier, "files", page)
