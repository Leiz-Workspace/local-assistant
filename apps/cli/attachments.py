"""Give the CLI the web composer's file attachments: text files inline, PDFs, images and Office files via extraction.

Like the web composer, a text or code file over the per-file text limit goes to the extraction
route, which keeps it whole, sends back the first lines that fit and marks the file truncated. So
does a file of any kind that is not readable text here: the server decides whether it opens it.
"""

import json
import logging
import re
import unicodedata
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

from apps.cli.client import ClientError
from apps.cli.voice import read_bounded
from src.application.services.created_files import names_file
from src.application.services.earlier_files import equal_shares, small_first, start_of
from src.application.services.file_storage_policy import PLAIN_TEXT_SUFFIXES

LOGGER = logging.getLogger(__name__)
PREFIX = "/api/v1/harness"
# Limits mirror apps/harness/static/aevra/limits.js and the server's ChatInput.
MAX_ATTACHMENTS = 10
MAX_ATTACHMENT_BYTES = 65536
MAX_ATTACHMENTS_TOTAL = 196608
# Files of earlier turns sent again (ADR-252): as many, their blocks together, the least text a
# cut file keeps, what the messages keep of the server's request limit, and a margin under it.
MAX_EARLIER_FILES = 10
MAX_EARLIER_FILES_BYTES = 32768
MIN_EARLIER_FILE_BYTES = 2048
MAX_REQUEST_BYTES = 262144
MESSAGES_RESERVE = 40000
REQUEST_MARGIN = 512
MEDIA_COMMAND = re.compile(r"\s*/(?:image|music)\b")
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
# Text files are read locally; only those over the text limits go to the server.
SERVER_TEXT_MEDIA = {
    "txt": "text/plain",
    "md": "text/markdown",
    "csv": "text/csv",
    **dict.fromkeys(PLAIN_TEXT_SUFFIXES, "text/plain"),
}
UPLOAD_MEDIA = {**DOCUMENT_MEDIA, **SERVER_TEXT_MEDIA}
# The kinds the server converts before it reads them (file_formats.CONVERTED_SUFFIXES) are here as
# well: some are text that says little as it stands, such as RTF and SVG.
IMAGE_EXTENSIONS = frozenset(
    "png jpg jpeg webp gif bmp tif tiff avif heic heif "
    "svg emf wmf ico cur psd jp2 j2k jpx tga ppm pgm pbm pnm pcx icns dds".split()
)
OFFICE_EXTENSIONS = frozenset(
    "docx xlsx pptx doc dot docm dotx dotm odt ott rtf xls xlt xlsm xlsb xltx xltm ods ots "
    "ppt pot pps pptm potx potm ppsx ppsm odp otp".split()
)
CONTAINER_EXTENSIONS = frozenset("epub eml mht mhtml ipynb zip".split())
# After the last byte is sent: 60 s for the slot, 90 s to convert the file and up to 50 s for the
# other sandboxes; then up to four vision pages, each of which waits up to 120 s and reads up to
# 100 s, and 45 s for the descriptions of all pictures. The transfer itself is no silence.
EXTRACT_TIMEOUT_SECONDS = 1200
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
    """What the extraction route makes of this file name: "pdf", "image", "office", "text" for the
    words of a container, or None for a file that is read here when it is text."""
    extension = file_extension(Path(path).name)
    if extension == "pdf":
        return "pdf"
    if extension in OFFICE_EXTENSIONS:
        return "office"
    if extension in CONTAINER_EXTENSIONS:
        return "text"
    return "image" if extension in IMAGE_EXTENSIONS else None


def safe_upload_name(name):
    """Return a display name the server accepts, like the web client's safeUploadName."""
    base = UNSAFE_NAME.sub("_", unicodedata.normalize("NFC", str(name))).strip()
    extension = file_extension(base)
    if extension in UPLOAD_MEDIA or document_kind(base):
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
    """Upload one PDF, image, Office or text file as a raw body; return the extracted text attachment."""
    kind = document_kind(path) or "text"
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
            "Content-Type": UPLOAD_MEDIA.get(
                file_extension(name), "application/octet-stream"
            ),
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
    """Short owner notices for a document: conversion, OCR review, truncation and unread pages.

    ``pages`` is there when the server keeps the file and goes on reading its scanned pages, or
    the pictures of an Office file; a later turn then gets their text by the file's id.
    """
    notes = []
    if isinstance(result.get("note"), str):
        notes.append(result["note"].rstrip("."))
    if result.get("review_required"):
        notes.append("OCR · cần kiểm tra")
    if result.get("truncated"):
        notes.append("đã cắt bớt")
    pages, omitted = result.get("pages"), result.get("omitted_pages")
    if isinstance(pages, dict):
        scan = file_extension(result["name"]) == "pdf"
        unit = "trang quét" if scan else "hình"
        unread = pages["scanned"] - pages["read"] - pages["unreadable"]
        if unread and pages["state"] in {"reading", "waiting"}:
            notes.append(f"còn {unread} {unit} đang đọc tiếp")
        elif unread:
            full = pages["state"] == "storage_full"
            notes.append(f"{unread} {unit} chưa đọc" + " (hết chỗ lưu)" * full)
        if pages["unreadable"]:
            notes.append(f"{pages['unreadable']} {unit} không đọc được")
        if pages["over_limit"]:
            notes.append(f"{pages['over_limit']} {unit} vượt giới hạn nên không đọc")
    elif isinstance(omitted, list) and omitted:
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


def server_item(client, path, capabilities, notify=None):
    """The chat attachment of one file the server reads."""
    result = extract_document(client, path, capabilities)
    item = dict(name=result["name"], content=result["content"])
    kept = kept_file_id(result.get("file_id"))
    if kept is not None:
        # Tools open exactly this kept upload, never an older one with the same name.
        item["file_id"] = kept
    if result.get("truncated") is True:
        item["cut"] = True
    if evidence_bytes(item["name"], item["content"]) > MAX_ATTACHMENT_BYTES:
        raise ClientError("attachment_too_large", 2)
    notes = document_notes(result)
    if notes and notify is not None:
        notify(f"{item['name']}: " + ", ".join(notes))
    return item


def fit_together(client, paths, items, capabilities, notify=None):
    """Cut the longest files to equal shares when all of them are over the limit of a message.

    No file is left out: a cut one goes by the start of its text, and by its file id where the
    server keeps it, so that the tools open the rest. A text file read here is sent for that.
    """
    sizes = {n: evidence_bytes(i["name"], i["content"]) for n, i in enumerate(items)}
    for index, share in equal_shares(sizes, MAX_ATTACHMENTS_TOTAL).items():
        item = items[index]
        if share >= sizes[index]:
            continue
        if "file_id" not in item and document_kind(paths[index]) is None:
            capabilities = capabilities or attachment_capabilities(client)
            if capabilities.get("text") is True:
                item = server_item(client, paths[index], capabilities)
        content = start_of(item["content"], share - evidence_bytes(item["name"], ""))
        items[index] = {**item, "content": content, "cut": True}
        if notify is not None:
            told = "chỉ gửi kèm phần đầu vì các tệp cộng lại quá dài"
            if "file_id" in item:
                told += "; Aevra vẫn mở được phần còn lại khi cần"
            notify(f"{item['name']}: {told}")


def collect(client, paths, notify=None):
    """Turn up to ten files into chat attachments within the web composer's limits.

    Text files are read first, so a local refusal never follows a slow document extraction. One
    that is too long or not UTF-8 goes to the server when /status allows text extraction, as in
    the web composer; otherwise it is refused.
    """
    if len(paths) > MAX_ATTACHMENTS:
        raise ClientError("too_many_attachments", 2)
    items, refused = [], {}
    for index, path in enumerate(paths):
        if document_kind(path) is not None:
            items.append(None)
            continue
        try:
            items.append(text_attachment(path))
        except ClientError as error:
            if error.code not in {"attachment_too_large", "attachment_not_text"}:
                raise
            items.append(None)
            refused[index] = error
    capabilities = None
    if None in items:
        capabilities = attachment_capabilities(client)
        if refused and capabilities.get("text") is not True:
            raise next(iter(refused.values()))
    for index, path in enumerate(paths):
        if items[index] is None:
            items[index] = server_item(client, path, capabilities, notify)
    fit_together(client, paths, items, capabilities, notify)
    LOGGER.info(
        "cli_attachments_collected count=%d cut=%d",
        len(items),
        sum("cut" in item for item in items),
    )
    return items


def json_bytes(value):
    """The bytes a value takes in a request body, as httpx writes it."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return len(text.encode("utf-8"))


def earlier_file_bytes(item):
    """What an earlier file takes: as the server counts it or in the body, the larger one."""
    return max(evidence_bytes(item["name"], item["content"]), json_bytes(item) + 1)


def earlier_files(sent, attachments, text, used=0, told=()):
    """The files of earlier turns that go with a turn again, newest first and each once.

    ``sent`` holds the attachments of the turns before, oldest first; pictures are left out. A
    file that does not fit is sent by its start, or by its name alone, with ``cut`` (ADR-252),
    and small files go whole before a long one takes the rest, as the web page does. Of more
    than MAX_EARLIER_FILES the ones the message names stay. ``used`` is the size of the request
    without them; ``told`` the names a note under an answer already gave.
    """
    if MEDIA_COMMAND.match(text):
        return []

    def key(item):
        """What makes two attachments the same file."""
        return item.get("file_id") or (item["name"], item["content"])

    seen, found = {key(item) for item in attachments}, []
    for item in reversed(sent):
        if file_extension(item["name"]) in IMAGE_EXTENSIONS:
            continue
        if key(item) not in seen:
            seen.add(key(item))
            found.append({**item, "told": True} if item["name"] in told else item)
    if len(found) > MAX_EARLIER_FILES:
        first = sorted(found, key=lambda item: not names_file(text, item["name"]))
        chosen = first[:MAX_EARLIER_FILES]
        found = [item for item in found if item in chosen]
    size = sum(evidence_bytes(item["name"], item["content"]) for item in attachments)
    free = MAX_REQUEST_BYTES - REQUEST_MARGIN
    # Every name goes, the newest first when not even all names fit; text takes what the
    # messages leave.
    left = names = min(MAX_EARLIER_FILES_BYTES, free - max(size, used))
    texts = min(MAX_EARLIER_FILES_BYTES, free - max(size + MESSAGES_RESERVE, used))
    rows = []
    for item in found:
        row = {**item, "content": "", "cut": True}
        if earlier_file_bytes(row) > left:
            break
        left -= earlier_file_bytes(row)
        rows.append(row)
    left -= names - texts
    more = [
        max(earlier_file_bytes(item) - earlier_file_bytes(row), 0)
        for item, row in zip(found, rows)
    ]
    for index in small_first(dict(enumerate(more)), left):
        item, name = found[index], rows[index]
        named = earlier_file_bytes(name)
        if more[index] <= left:
            rows[index] = item
        elif left >= MIN_EARLIER_FILE_BYTES:
            free = room = left
            row = {**name, "content": start_of(item["content"], room)}
            while (length := earlier_file_bytes(row) - named) > free and row["content"]:
                # Line breaks and quotes take more in the body than in the file.
                room = room * free // length
                row = {**row, "content": start_of(item["content"], room)}
            rows[index] = row
        left -= earlier_file_bytes(rows[index]) - named
    if rows:
        LOGGER.info(
            "cli_earlier_files_sent count=%d cut=%d",
            len(rows),
            sum("cut" in row for row in rows),
        )
    return rows


def unread_note(context, files, told):
    """The line about the earlier ``files`` an answer did not read, or None (ADR-252).

    The server lists the ones worth telling; ``told`` gets their names, so the next turns say
    that they were told.
    """
    rows = context.get("earlier_unread") if isinstance(context, dict) else None
    parts = {"none": [], "part": []}
    kept, gone = [], []
    for row in rows if isinstance(rows, list) else []:
        index, shown = row.get("index"), row.get("shown")
        if shown not in parts or type(index) is not int or not 0 <= index < len(files):
            continue
        name = files[index]["name"]
        parts[shown].append(name)
        (kept if row.get("kept") is True else gone).append(name)
        told.add(name)
    words = {"none": "chưa đọc", "part": "chỉ đọc phần đầu của"}
    said = [f"{words[key]} {', '.join(names)}" for key, names in parts.items() if names]
    if not said:
        return None
    hint = "Muốn hỏi về tệp nào, hãy đính kèm lại tệp đó."
    if kept:
        # The tools can open a kept file, so it need not be sent again.
        hint = (
            "Nếu cần phần chưa đọc, bạn hỏi rõ điều muốn tìm để Aevra tìm trong cả tệp."
        )
        if gone:
            hint += f" Riêng {', '.join(gone)} thì cần đính kèm lại."
    return (
        f"Lưu ý: trong các tệp gửi ở tin nhắn trước, lượt này {'; '.join(said)}. {hint}"
    )
