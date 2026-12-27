"""Give the CLI the web composer's file attachments: text files inline, PDFs, images and Office files via extraction.

Like the web composer, a Markdown or CSV file over the per-file text limit goes to the extraction
route, which keeps the first lines that fit and marks the file truncated.
"""

import logging
import re
import unicodedata
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

from apps.cli.client import ClientError
from apps.cli.voice import read_bounded

LOGGER = logging.getLogger(__name__)
PREFIX = "/api/v1/harness"
# Limits mirror apps/harness/static/aevra/limits.js and the server's ChatInput.
MAX_ATTACHMENTS = 4
MAX_ATTACHMENT_BYTES = 65536
MAX_ATTACHMENTS_TOTAL = 196608
MAX_DOCUMENT_UPLOAD_BYTES = 50 * 1024 * 1024  # QW5: matches the harness spool limit
DOCUMENT_MEDIA = {
    "pdf": "application/pdf",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    # Converted to PNG or JPEG in the server sandbox (ADR-019 amendment 2026-12-17).
    "gif": "image/gif",
    "bmp": "image/bmp",
    "tif": "image/tiff",
    "tiff": "image/tiff",
    "avif": "image/avif",
    "heic": "image/heic",
    "heif": "image/heif",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
# Markdown and CSV are read locally; only files over the per-file text limit go to the server.
SERVER_TEXT_MEDIA = {"md": "text/markdown", "csv": "text/csv"}
UPLOAD_MEDIA = {**DOCUMENT_MEDIA, **SERVER_TEXT_MEDIA}
IMAGE_EXTENSIONS = frozenset(
    {"png", "jpg", "jpeg", "webp", "gif", "bmp", "tif", "tiff", "avif", "heic", "heif"}
)
OFFICE_EXTENSIONS = frozenset({"docx", "xlsx", "pptx"})
# Upload 60 s and slot 15 s, then up to four vision pages: each waits up to 120 s and reads up
# to 100 s, and the descriptions of all pictures share 45 s.
EXTRACT_TIMEOUT_SECONDS = 1020
RESERVED_NAMES = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])$", re.IGNORECASE)
UNSAFE_NAME = re.compile(r'[/\\:%*?"<>|\x00-\x1f\x7f-\x9f]')
# encodeURIComponent leaves these unescaped; the server percent-decodes the header.
URI_COMPONENT_SAFE = "-_.!~*'()"


def evidence_bytes(name, text):
    """Size of one attachment as the server counts it: header line plus text."""
    return len(f"Attached file: {name}\n\n{text}".encode("utf-8"))


def file_extension(name):
    """Lower-case extension after the last dot, or empty for none or a dotfile."""
    dot = name.rfind(".")
    return name[dot + 1 :].lower() if dot > 0 else ""


def document_kind(path):
    """Return "pdf", "image", "office" or None: what the extraction route would make of this file name."""
    extension = file_extension(Path(path).name)
    if extension == "pdf":
        return "pdf"
    if extension in OFFICE_EXTENSIONS:
        return "office"
    return "image" if extension in IMAGE_EXTENSIONS else None


def server_text_file(path):
    """Whether a text file too long to send inline may still be cut by the server (md, csv)."""
    return file_extension(Path(path).name) in SERVER_TEXT_MEDIA


def upload_kind(path):
    """What the extraction route makes of this file: a document kind, "text" or None."""
    return document_kind(path) or ("text" if server_text_file(path) else None)


def safe_upload_name(name):
    """Return a display name the server accepts, like the web client's safeUploadName."""
    base = UNSAFE_NAME.sub("_", unicodedata.normalize("NFC", str(name))).strip()
    extension = file_extension(base)
    if extension in UPLOAD_MEDIA:
        base = base[: -(len(extension) + 1)]
    else:
        extension = ""
    base = re.sub(r"^[\s.]+|[\s.]+$", "", base)
    if not base:
        base = "tai-lieu" if extension == "pdf" else "anh"
    if RESERVED_NAMES.match(base.split(".")[0]):
        base = "_" + base
    suffix = f".{extension}" if extension else ""
    while len((base + suffix).encode("utf-8")) > 255 or len(base + suffix) > 256:
        base = base[:-1]
    return (re.sub(r"[\s.]+$", "", base) or "tep") + suffix


def attachment_capabilities(client):
    """Return the /status attachment block and profile."""
    status = client.request("GET", PREFIX + "/status")
    block = status.get("attachments") if isinstance(status, dict) else None
    if not isinstance(block, dict):
        raise ClientError("invalid_server_response", 6)
    return block


def require_kind(kind, capabilities):
    """Refuse locally what the server would refuse: no sandbox, or an image on a profile without vision."""
    if kind in {"office", "text"}:
        if capabilities.get(kind) is not True:
            raise ClientError("attachments_unavailable", 6)
        return
    if capabilities.get("pdf") is not True:
        raise ClientError("attachments_unavailable", 6)
    if kind == "image" and capabilities.get("image") is not True:
        raise ClientError("vision_unavailable", 6)


def extract_document(client, path, capabilities=None):
    """Upload one PDF, image, Office, Markdown or CSV file as a raw body; return the extracted text attachment."""
    kind = upload_kind(path)
    if kind is None:
        raise ClientError("attachment_type_unsupported", 2)
    capabilities = capabilities or attachment_capabilities(client)
    require_kind(kind, capabilities)
    limit = capabilities.get("max_upload_bytes")
    limit = (
        min(limit, MAX_DOCUMENT_UPLOAD_BYTES)
        if type(limit) is int and limit > 0
        else MAX_DOCUMENT_UPLOAD_BYTES
    )
    body = read_bounded(path, limit, "attachment_upload_too_large")
    if not body:
        raise ClientError("attachment_empty", 2)
    name = safe_upload_name(Path(path).name)
    result = client.request(
        "POST",
        PREFIX + "/attachments/extract",
        content=body,
        headers={
            "Content-Type": UPLOAD_MEDIA[file_extension(name)],
            "X-Aevra-Filename": quote(name, safe=URI_COMPONENT_SAFE),
        },
        timeout=EXTRACT_TIMEOUT_SECONDS,
    )
    if (
        not isinstance(result, dict)
        or not isinstance(result.get("name"), str)
        or not isinstance(result.get("content"), str)
        or not result["content"]
    ):
        raise ClientError("invalid_server_response", 6)
    LOGGER.info(
        "cli_attachment_extracted kind=%s upload_bytes=%d text_bytes=%d",
        kind,
        len(body),
        len(result["content"].encode("utf-8")),
    )
    return result


def text_attachment(path):
    """Read one UTF-8 text or code file as an inline attachment within the per-file limit."""
    raw = read_bounded(path, MAX_ATTACHMENT_BYTES, "attachment_too_large")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ClientError("attachment_not_text", 2) from None
    if "\x00" in text:
        raise ClientError("attachment_not_text", 2)
    if not text.strip():
        raise ClientError("attachment_empty", 2)
    name = Path(path).name[:256]
    if evidence_bytes(name, text) > MAX_ATTACHMENT_BYTES:
        raise ClientError("attachment_too_large", 2)
    return dict(name=name, content=text)


def document_notes(result):
    """Short owner notices for an extracted document: OCR review, truncation and unread pages."""
    notes = []
    if result.get("review_required"):
        notes.append("OCR · cần kiểm tra")
    if result.get("truncated"):
        notes.append("đã cắt bớt")
    omitted = result.get("omitted_pages")
    if isinstance(omitted, list) and omitted:
        notes.append(f"{len(omitted)} trang quét chưa đọc")
    return notes


def kept_file_id(value):
    """Return the canonical kept-upload UUID the extraction route returned, or None."""
    if not isinstance(value, str):
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None


def collect(client, paths, notify=None):
    """Turn up to four files into chat attachments, enforcing the web composer's count and byte limits.

    Text files are read first, so a local refusal never follows a slow document extraction. A
    Markdown or CSV file over the per-file limit is cut by the server when /status allows text
    extraction, as in the web composer; otherwise it is refused as too large.
    """
    if len(paths) > MAX_ATTACHMENTS:
        raise ClientError("too_many_attachments", 2)
    items, server_text = [], set()
    for index, path in enumerate(paths):
        if document_kind(path) is not None:
            items.append(None)
            continue
        try:
            items.append(text_attachment(path))
        except ClientError as error:
            if error.code != "attachment_too_large" or not server_text_file(path):
                raise
            items.append(None)
            server_text.add(index)
    total = sum(evidence_bytes(i["name"], i["content"]) for i in items if i)
    if total > MAX_ATTACHMENTS_TOTAL:
        raise ClientError("attachment_too_large", 2)
    capabilities = None
    for index, path in enumerate(paths):
        if items[index] is not None:
            continue
        capabilities = capabilities or attachment_capabilities(client)
        if index in server_text and capabilities.get("text") is not True:
            raise ClientError("attachment_too_large", 2)
        result = extract_document(client, path, capabilities)
        item = dict(name=result["name"], content=result["content"])
        kept = kept_file_id(result.get("file_id"))
        if kept is not None:
            # Tools open exactly this kept upload, never an older one with the same name.
            item["file_id"] = kept
        size = evidence_bytes(item["name"], item["content"])
        if size > MAX_ATTACHMENT_BYTES or total + size > MAX_ATTACHMENTS_TOTAL:
            raise ClientError("attachment_too_large", 2)
        total += size
        items[index] = item
        notes = document_notes(result)
        if notes and notify is not None:
            notify(f"{item['name']}: " + ", ".join(notes))
    LOGGER.info("cli_attachments_collected count=%d bytes=%d", len(items), total)
    return items
