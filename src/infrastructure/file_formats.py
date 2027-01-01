"""Turn a common file the readers do not open into one they do, in the credential-free sandbox.

Old Office, OpenDocument, macro and template files become DOCX, XLSX or PPTX, drawings and rare
pictures become PNG, a TIFF of several pages becomes a PDF, and a PDF that the strict check refuses
becomes a clean copy of itself. E-books, mails, notebooks and archives become text. A text file in
an older encoding is only decoded, which needs no sandbox. Nothing inside a file is ever run.
"""

import asyncio
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
import unicodedata
from dataclasses import dataclass

from src.application.services.file_storage_policy import (
    CONVERTIBLE_IMAGE_MEDIA,
    MEDIA_BY_EXTENSION,
    PLAIN_TEXT_SUFFIXES,
    StoragePolicyError,
)
from src.application.services.web_fetch_tasks import finish_owned, spawn_owned
from src.infrastructure.file_verifier import MAX_WORKER_SOURCE_BYTES
from src.infrastructure.image_normalizer import read_reply
from src.infrastructure.office_create import worker_command
from src.infrastructure.sandbox_process import Sandbox

logger = logging.getLogger(__name__)
WORKER = "src.infrastructure.file_formats_worker"
FORMAT_WALL_SECONDS = 90
# What a converted file may weigh: as much as the largest upload.
MAX_RESULT_BYTES = 50 * 1024**2
OFFICE_TARGETS = {
    **dict.fromkeys("doc dot docm dotx dotm odt ott rtf".split(), "docx"),
    **dict.fromkeys("xls xlt xlsm xlsb xltx xltm ods ots".split(), "xlsx"),
    **dict.fromkeys("ppt pot pps pptm potx potm ppsx ppsm odp otp".split(), "pptx"),
}
DRAWINGS = frozenset({"svg", "emf", "wmf"})
PICTURES = frozenset("ico cur psd jp2 j2k jpx tga ppm pgm pbm pnm pcx icns dds".split())
DOCUMENTS = {
    "pdf": "pdf",
    "tif": "tiff",
    "tiff": "tiff",
    "epub": "epub",
    "eml": "mail",
    "mht": "mail",
    "mhtml": "mail",
    "ipynb": "notebook",
    "zip": "zip",
}
# The kinds of upload that are sent through the sandbox, for the lists of the page and the route.
CONVERTED_SUFFIXES = frozenset({*OFFICE_TARGETS, *DRAWINGS, *PICTURES, *DOCUMENTS})
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
# How Office files start; the last ones are Word and Excel from before the OLE container.
OFFICE_STARTS = (
    OLE_MAGIC,
    b"PK\x03\x04",
    b"{\\rtf",
    *(b"\xdb\xa5", b"\x31\xbe", b"\x09\x00", b"\x09\x02", b"\x09\x04", b"\x09\x08"),
)
# Text formats of spreadsheets that LibreOffice opens as they say: web pages and XML, SYLK, DIF.
SHEET_START = re.compile(r"<|id;p|table\s+0,1\s")
# A picture or PDF whose name says nothing (a file without a suffix, .jfif).
NAMED_BY_CONTENT = (
    (b"%PDF-", "pdf"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpg"),
    (b"GIF8", "gif"),
)
ERRORS = {
    "file_password_needed": 415,
    "file_damaged": 415,
    "document_too_large": 413,
    "unsupported_file_type": 415,
}
RESULT_SUFFIXES = frozenset({"docx", "xlsx", "pptx", "pdf", "png", "jpg", "txt"})
# What the worker may say about a file, and what the reader is told.
NOTES = {
    "office": "Tệp gốc .{suffix} đã được chuyển sang .{target} để đọc; macro trong tệp, nếu có, không được chạy.",
    "office_pdf": "Tệp gốc .{suffix} đã được chuyển sang PDF để đọc, vì trong tệp có đối tượng nhúng hoặc liên kết ngoài; Aevra không mở các phần đó.",
    "table_text": "Tệp gốc .{suffix} thật ra là tệp văn bản nên Aevra giữ nguyên từng chữ, từng số và đọc như tệp .{target}.",
    "picture": "Ảnh gốc .{suffix} đã được chuyển sang .{target} để đọc.",
    "pages": "Tệp TIFF có nhiều trang nên đã được chuyển sang PDF để đọc từng trang.",
    "pdf_repaired": "Tệp PDF bị hỏng một phần. Aevra đọc một bản đã sửa, nội dung có thể thiếu.",
    "pdf_attachments": "Trong tệp PDF có tệp khác đính kèm; Aevra không mở các tệp đó.",
    "text": "Aevra đọc phần chữ lấy ra từ tệp .{suffix}.",
    "zip": "Aevra đọc danh sách tệp trong tệp nén và phần chữ của các tệp văn bản bên trong.",
    "part": "Nội dung dài nên Aevra chỉ lấy phần đầu.",
}


@dataclass(frozen=True)
class Converted:
    """A file the readers open: its bytes, its display name and what the reader should be told."""

    content: bytes
    name: str
    note: str = ""


def refused(code):
    """The error of one finite refusal."""
    return StoragePolicyError(
        code, ERRORS[code], "reader" if code == "document_too_large" else None
    )


def suffix_of(name):
    """The lower-case suffix of a display name, or "" without one."""
    stem, dot, suffix = name.rpartition(".")
    return suffix.lower() if dot and stem else ""


def renamed(name, suffix, replace=True):
    """The display name with a new suffix, in place of its own or after it, within 255 bytes."""
    stem = name.rpartition(".")[0] if replace and suffix_of(name) else name
    while len(f"{stem}.{suffix}".encode("utf-8")) > 255:
        stem = stem[:-1]
    return f"{stem.rstrip(' .') or 'tep'}.{suffix}"


def kept_names(name):
    """The names a file sent as ``name`` may be kept under when it was converted."""
    suffix = suffix_of(name)
    targets = ()
    if suffix in OFFICE_TARGETS:
        targets = (OFFICE_TARGETS[suffix], "pdf")
        if targets[0] == "xlsx":
            targets += ("csv", "tsv")
    elif suffix in DRAWINGS | PICTURES or suffix in CONVERTIBLE_IMAGE_MEDIA:
        targets = ("png", "jpg", "pdf")
    # Books, mails, archives and recordings keep their own suffix before the new one.
    return [renamed(name, target) for target in targets] + [f"{name}.txt"]


# ---------------------------------------------------------------------------------------------
# Text in an older encoding.

# TCVN 5712 (ABC fonts): the letters of the bytes that are not Latin-1 there.
TCVN3 = dict(
    zip(
        bytes.fromhex(
            "a1a2a3a4a5a6a7a8a9aaabacadae"
            "b5b6b7b8b9bbbcbdbec6c7c8c9cacb"
            "cccecfd0d1d2d3d4d5d6d7d8dcddde"
            "dfe1e2e3e4e5e6e7e8e9eaebecedee"
            "eff1f2f3f4f5f6f7f8f9fafbfcfdfe"
        ),
        "ĂÂÊÔƠƯĐăâêôơưđàảãáạằẳẵắặầẩẫấậèẻẽéẹềểễếệìỉĩíịòỏõóọồổỗốộờởỡớợùủũúụừửữứựỳỷỹýỵ",
    )
)
TCVN3_TABLE = "".join(TCVN3.get(byte, chr(byte)) for byte in range(256))
WORD = re.compile(r"[^\W\d_]+")
SYLLABLE = re.compile(
    r"(?:ngh|ng|nh|ch|gh|gi|kh|ph|qu|th|tr|[bcdđghklmnpqrstvx])?"
    r"[aăâeêioôơuưy]{1,3}(?:ch|ng|nh|[cmnpt])?"
)
TONES = dict.fromkeys(map(ord, "\u0300\u0301\u0303\u0309\u0323"))
MARKUP = (
    ("#!", "sh"),
    ("<?xml", "xml"),
    ("<svg", "xml"),
    ("<!doctype html", "html"),
    ("<html", "html"),
    ("<script", "html"),
)
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
# Control bytes no text holds; form feed and escape (terminal colours) do occur.
BINARY = re.compile(rb"[\x00-\x08\x0e-\x1a\x1c-\x1f]")
ENCODING_NOTE = "Tệp văn bản không ở mã UTF-8 nên đã được đổi từ {name} sang UTF-8."
ASSUMED_NOTE = (
    "Tệp văn bản không ghi mã chữ; Aevra đọc theo mã {name}. Nếu chữ có dấu bị sai, hãy lưu lại "
    "tệp ở mã UTF-8 rồi gửi lại."
)
DAMAGED_NOTE = "Tệp văn bản có vài chỗ không đúng mã UTF-8; các chỗ đó hiện là dấu �."


def vietnamese_share(text):
    """How many of the words with a letter beyond ASCII are possible Vietnamese syllables, 0 to 1."""
    words = [word for word in WORD.findall(text) if not word.isascii()][:2000]
    good = 0
    for word in words:
        marks = unicodedata.normalize("NFD", word.lower())
        base = unicodedata.normalize("NFC", marks.translate(TONES))
        tones = [mark for mark in marks if ord(mark) in TONES]
        # A syllable that ends in a stop only takes the acute or the dot below.
        stop = base.endswith(("c", "ch", "p", "t"))
        good += (
            len(tones) <= 1
            and SYLLABLE.fullmatch(base) is not None
            and (not stop or tones in (["\u0301"], ["\u0323"]))
        )
    return good / len(words) if words else 0.0


def decode_wide(source):
    """(text, name) of UTF-16 text without a mark, or None: one byte of most pairs is zero."""
    sample = source[:65536]
    zeros = sample[0::2].count(0), sample[1::2].count(0)
    pairs = max(1, len(sample) // 2)
    codec = "utf-16-le" if zeros[1] > zeros[0] else "utf-16-be"
    if len(source) % 2 or max(zeros) < pairs * 0.3 or min(zeros) > pairs * 0.01:
        return None
    try:
        text = source.decode(codec)
    except UnicodeDecodeError:
        return None
    return None if BINARY.search(text.encode("utf-8")) else (text, "UTF-16")


def without_end(source):
    """The bytes without the Ctrl-Z that DOS programs write behind the last line of a text."""
    return source if b"\x00" in source else source.rstrip(b"\x1a")


def decode_text(source):
    """(text, note) of a text file in any of the known encodings, or None for a binary file.

    Valid UTF-8 always stays what it is. ``note`` names the encoding, and says so when it is only
    the likely one.
    """
    source = without_end(source)
    marks = (
        (b"\xff\xfe\x00\x00", "utf-32", "UTF-32"),
        (b"\x00\x00\xfe\xff", "utf-32", "UTF-32"),
        (b"\xff\xfe", "utf-16", "UTF-16"),
        (b"\xfe\xff", "utf-16", "UTF-16"),
    )
    for mark, codec, name in marks:
        if source.startswith(mark):
            try:
                text = source.decode(codec)
            except UnicodeDecodeError:
                return None
            if BINARY.search(text.encode("utf-8", "replace")):
                return None
            return text, ENCODING_NOTE.format(name=name)
    if b"\x00" in source:
        wide = decode_wide(source)
        return wide and (wide[0], ASSUMED_NOTE.format(name=wide[1]))
    try:
        return source.decode("utf-8"), ""
    except UnicodeDecodeError:
        pass
    if BINARY.search(source):
        return None
    repaired = source.decode("utf-8", "replace")
    lost = repaired.count("\ufffd")
    if sum(character > "\x7f" for character in repaired) > 10 * lost:
        # UTF-8 with a few broken places, such as a log cut in the middle of a letter.
        return repaired, DAMAGED_NOTE
    readings = [
        (
            unicodedata.normalize("NFC", source.decode("cp1258", "replace")),
            "Windows-1258",
        ),
        (source.decode("latin-1").translate(TCVN3_TABLE), "TCVN3 (ABC)"),
    ]
    share, reading = max(
        ((vietnamese_share(text), (text, name)) for text, name in readings),
        key=lambda item: item[0],
    )
    if share < 0.6:
        try:
            reading = source.decode("cp1252"), "Windows-1252"
        except UnicodeDecodeError:
            return None
    return reading[0], ASSUMED_NOTE.format(name=reading[1])


def as_text(source, name):
    """The file as UTF-8 text under a suffix the text reader takes, or None when it is so already."""
    decoded = decode_text(source)
    if decoded is None:
        raise refused("unsupported_file_type")
    text, note = decoded
    kept = without_end(source)
    same = not note and kept == source
    suffix = suffix_of(name)
    start = text[:256].lstrip("\ufeff \t\r\n").lower()
    plain = suffix in PLAIN_TEXT_SUFFIXES
    if not plain:
        # The checks take a tag, a script line or a control character only under such a suffix.
        markup = next((kind for mark, kind in MARKUP if start.startswith(mark)), None)
        kind = markup or ("log" if CONTROL.search(text) else "txt")
        if suffix not in ("txt", "md", "csv") or kind != "txt":
            name = renamed(name, kind, replace=False)
        elif same:
            return None
    elif same:
        return None
    return Converted(kept if not note else text.encode("utf-8"), name, note)


def table_text(source, name):
    """A text table under a spreadsheet's name as the text it is: no digit of it is read anew."""
    text, _ = decode_text(source)
    target = "tsv" if "\t" in text[:4096] else "csv"
    told = NOTES["table_text"].format(suffix=suffix_of(name), target=target)
    name = renamed(name, target)
    known = as_text(source, name) or Converted(source, name)
    return Converted(known.content, known.name, f"{told} {known.note}".strip())


# ---------------------------------------------------------------------------------------------
# Files that need a parser: the sandbox.


def format_command(arguments):
    """The Office worker's command (no network, private /tmp, fonts) for this module's worker."""
    command = worker_command(arguments)
    command[command.index("src.infrastructure.office_create_worker")] = WORKER
    return command


def run_worker(arguments, source, seconds=FORMAT_WALL_SECONDS, stop=None):
    """Run the worker on an open file until its namespace is gone; return (header, bytes).

    ``stop`` (an event) ends it early for a caller that was cancelled.
    """
    stop = stop or threading.Event()
    deadline = time.monotonic() + seconds
    source.seek(0, os.SEEK_END)
    source.seek(0)
    with tempfile.TemporaryFile() as output:
        status, code = "abort", None
        try:
            sandbox = Sandbox(
                format_command(arguments),
                stdin=source,
                stdout=output,
                stderr=subprocess.DEVNULL,
                env={},
                close_fds=True,
                start_new_session=True,
            )
        except OSError:
            raise StoragePolicyError("extraction_unavailable", 503) from None
        try:
            while code is None and not stop.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    status = "timeout"
                    raise StoragePolicyError("extraction_timeout", 413)
                try:
                    code = sandbox.process.wait(timeout=min(0.05, remaining))
                    status = "exit"
                except subprocess.TimeoutExpired:
                    continue
        finally:
            retired = sandbox.retire(status)
            source.seek(0, os.SEEK_END)
            source.seek(0)
        if code != 0 or not retired:
            raise StoragePolicyError("extraction_unavailable", 503)
        try:
            header, size = read_reply(output)
        except StoragePolicyError:
            raise StoragePolicyError("extraction_unavailable", 503) from None
        if set(header) == {"error"} and header["error"] in ERRORS:
            raise refused(header["error"])
        if "error" in header or size > MAX_RESULT_BYTES:
            raise StoragePolicyError("extraction_unavailable", 503)
        output.seek(0)
        return header, output.read(size)


def convert(kind, source, name, stop):
    """Send one file through the worker; None when the readers open it as it is."""
    suffix = suffix_of(name)
    with tempfile.TemporaryFile() as held:
        held.write(source)
        header, content = run_worker([kind, suffix], held, stop=stop)
    if header == {"keep": True} and not content:
        return None
    target, facts = header.get("suffix"), header.get("facts")
    if (
        set(header) != {"suffix", "facts"}
        or target not in RESULT_SUFFIXES
        or not isinstance(facts, list)
        or any(fact not in NOTES for fact in facts)
        or not content
    ):
        raise StoragePolicyError("extraction_unavailable", 503)
    note = " ".join(NOTES[fact].format(suffix=suffix, target=target) for fact in facts)
    logger.info(
        "file_format_converted kind=%s target=%s facts=%s bytes=%d of=%d",
        kind,
        target,
        ",".join(facts) or "-",
        len(content),
        len(source),
    )
    # The name of an archive or a mail still says what it was.
    return Converted(content, renamed(name, target, replace=target != "txt"), note)


def worker_kind(source, suffix):
    """What the sandbox has to do with a file, or None when it needs none."""
    if suffix in OFFICE_TARGETS:
        return "office"
    if suffix in OFFICE_TARGETS.values() and source.startswith(OLE_MAGIC):
        # An old file under a new name, or one behind a password.
        return "office"
    if suffix in DRAWINGS:
        return "drawing"
    if suffix in PICTURES:
        return "picture"
    return DOCUMENTS.get(suffix)


async def to_known(source: bytes, name: str) -> Converted | None:
    """The file as one the readers open, or None when it already is.

    ``name`` is a display name with any suffix or none. Raises StoragePolicyError with
    file_password_needed, file_damaged, document_too_large or unsupported_file_type, or that the
    sandbox failed. A cancelled caller stops the worker and waits until it is gone.
    """
    if not without_end(source):
        raise refused("file_damaged")
    if len(source) > MAX_WORKER_SOURCE_BYTES:
        raise refused("document_too_large")
    suffix = suffix_of(name)
    known = suffix in MEDIA_BY_EXTENSION or suffix in CONVERTIBLE_IMAGE_MEDIA
    kind, given = worker_kind(source, suffix), name
    if kind is None and not known and suffix not in PLAIN_TEXT_SUFFIXES:
        real = next(
            (s for magic, s in NAMED_BY_CONTENT if source.startswith(magic)), None
        )
        if real is not None:
            name = renamed(name, real, replace=suffix == "jfif")
            kind = DOCUMENTS.get(real)
            known = True
    if kind is None:
        if known and suffix_of(name) not in ("txt", "md", "csv"):
            return Converted(source, name) if name != given else None
        return await asyncio.to_thread(as_text, source, name)
    if kind == "office" and not source.startswith(OFFICE_STARTS):
        # LibreOffice opens anything as text, and web pages and tables are often named .xls.
        decoded = await asyncio.to_thread(decode_text, source)
        if decoded is None:
            raise refused("file_damaged")
        start = decoded[0][:4096].lstrip("\ufeff \t\r\n").lower()
        if OFFICE_TARGETS.get(suffix) == "xlsx" and not (
            SHEET_START.match(start) or "<table" in start
        ):
            return await asyncio.to_thread(table_text, source, name)
    stop = threading.Event()
    task = spawn_owned(asyncio.to_thread(convert, kind, source, name, stop))
    try:
        converted = await asyncio.shield(task)
    except asyncio.CancelledError:
        stop.set()
        try:
            await finish_owned(task)
        except Exception:
            logger.info("file_format_cancelled_joined")
        raise
    if converted is None and name != given:
        return Converted(source, name)
    return converted
