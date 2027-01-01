"""Convert one untrusted file inside the sandbox and reply its bytes plus a JSON trailer.

LibreOffice opens the Office files and drawings with a new profile that runs no macro and follows
no link; Pillow, pypdf, Ghostscript and the standard library do the rest.
"""

import errno
import html
import io
import json
import logging
import os
import re
import resource
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

logger = logging.getLogger(__name__)
LIBREOFFICE_SECONDS = 50
CHILD_SECONDS = 60
ROOT = Path("/tmp")
FILTERS = {
    "docx": "docx:MS Word 2007 XML",
    "xlsx": "xlsx:Calc MS Excel 2007 XML",
    "pptx": "pptx:Impress MS PowerPoint 2007 XML",
    "pdf": "pdf",
}
PROFILE = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry">
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop></item>
</oor:items>
"""
# Text taken out of a container: what one member gives, all of them, and how many are named.
MAX_MEMBER_TEXT = 256 * 1024
MAX_TEXT = 1024 * 1024
MAX_LISTED = 500
MAX_MEMBERS = 10_000
MAX_CHAPTERS = 2_000
MAX_TIFF_PAGES = 1000
SPACES = re.compile(r"[ \t\r\f\v\u00a0]+")
BLOCKS = frozenset(
    "p div br li tr h1 h2 h3 h4 h5 h6 section article blockquote pre table title dt dd".split()
)
SILENT = frozenset({"script", "style", "head", "template"})
# Terminal colours, and the control characters no text file may hold.
CONTROLS = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b\x0c\x0e-\x1f]")
# A web page under a spreadsheet's name; the XML that Excel writes itself says what is a number.
SHEET_PAGE = re.compile(rb"<(?:html|table)[\s>]", re.IGNORECASE)
SHEET_XML = b"schemas-microsoft-com:office:spreadsheet"
# What LibreOffice draws anew each time: the ids of slide fields and chart axes, the dates of a PDF.
RANDOM_PARTS = re.compile(r"ppt/|xl/charts/|word/charts/")
RANDOM_ID = re.compile(
    rb'(<a:fld id="\{|<c:(?:axId|crossAx) val=")([0-9A-Fa-f-]+)(\}?")'
)
FIELD_ID = b"%08X-0000-4000-8000-000000000000"
PDF_STAMP = re.compile(
    rb"(?<=Date>)[0-9TZ:+-]{20,25}(?=</xmp:)|(?<=Date\(D:)[0-9]{14}"
    rb"|(?<=/ID \[ <)[0-9A-F]{32}>\s<[0-9A-F]{32}|(?<=/DocChecksum /)[0-9A-F]{32}"
)
CELL = re.compile(
    r"(<t[dh](?=[\s>])[^<>]*)>(.*?)(?=</?t[dhr][\s>]|</?table[\s>]|\Z)",
    re.IGNORECASE | re.DOTALL,
)


def failure(code):
    """Build a finite refusal without parser text."""
    from src.application.services.file_storage_policy import StoragePolicyError

    return StoragePolicyError(code, 413 if code == "document_too_large" else 415)


def child(command, seconds=CHILD_SECONDS):
    """Run one converter without input; return (exit code, start of what it printed)."""
    with open(ROOT / "child.log", "w+b") as log:
        try:
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=seconds,
                check=False,
                close_fds=True,
            )
        except subprocess.TimeoutExpired:
            raise failure("document_too_large") from None
        log.seek(0)
        return result.returncode, log.read(65536)


# ---------------------------------------------------------------------------------------------
# Office files and drawings.


def biff_locked(sector):
    """Whether the workbook records that start in this sector say that the file is encrypted."""
    at = 0
    for _ in range(8):
        if at + 4 > len(sector):
            return False
        record, length = struct.unpack_from("<HH", sector, at)
        if record == 0x2F:
            return True
        at += 4 + length
    return False


def needs_password(data):
    """Whether an Office file is encrypted; LibreOffice only says that it could not load it."""
    if data.startswith(b"PK\x03\x04"):
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            try:
                with package.open("META-INF/manifest.xml") as manifest:
                    return b"encryption-data" in manifest.read(MAX_TEXT)
            except KeyError:
                return any(item.flag_bits & 1 for item in package.infolist())
    if not data.startswith(b"\xd0\xcf\x11\xe0"):
        return False
    if any(
        name.encode("utf-16-le") in data
        for name in ("EncryptedPackage", "EncryptedSummary")
    ):
        return True
    for start in range(512, len(data), 512):
        head = data[start : start + 12]
        if head[:2] == b"\xec\xa5" and len(head) == 12 and head[11] & 1:
            # Word: the "encrypted" bit of the file information block.
            return True
        if head[:4] in (b"\x09\x08\x10\x00", b"\x09\x08\x08\x00"):
            if biff_locked(data[start : start + 512]):
                return True
    return False


def written_number(group, point):
    """(any number, one that can only be read this way) with these two separators."""
    group, point = re.escape(group), re.escape(point)
    grouped = rf"[+-]?[1-9]\d{{0,2}}(?:{group}\d{{3}})+"
    # Three digits behind one to three others are a thousand, not a fraction.
    broken = (
        rf"[+-]?(?:(?:0|[1-9]\d{{3,}}){point}\d+|[1-9]\d{{0,2}}{point}(?!\d{{3}}$)\d+)"
    )
    return (
        re.compile(rf"{grouped}(?:{point}\d+)?|{broken}"),
        re.compile(rf"{grouped}(?:{group}\d{{3}}|{point}\d+)"),
    )


WHOLE = re.compile(r"-?(?:0|[1-9]\d{0,10})")
VIETNAMESE, ENGLISH = written_number(".", ","), written_number(",", ".")


def exact_page(raw):
    """(a web page whose cells LibreOffice cannot misread, the options to open it with).

    LibreOffice takes "12.500" for 12.5 by English rules and drops the zero of "0912345678". The
    numbers of the page say which rules it follows; every cell that is no certain number by them
    is marked as text.
    """
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        raw = raw.decode("utf-16", "replace").encode("utf-8-sig")
    # Only ASCII is looked at, and every other byte stays what it is.
    page = raw.decode("latin-1")

    def shown(content):
        """The words of one cell."""
        return html.unescape(re.sub(r"<[^>]*>", "", content)).strip()

    values = {shown(match[2]) for match in CELL.finditer(page)}
    rules = None
    # What can only be read one way counts before what is merely likely, such as "12.500".
    for certain in (1, 0):
        found = [
            kind
            for kind in (VIETNAMESE, ENGLISH)
            if any(kind[certain].fullmatch(value) for value in values)
        ]
        if found:
            rules = found[0][0] if len(found) == 1 else None
            break

    def marked(match):
        """The cell, as text unless it is a certain number."""
        value = shown(match[2])
        number = WHOLE.fullmatch(value) or (
            rules is not None
            and rules.fullmatch(value)
            and sum(letter.isdigit() for letter in value) <= 15
        )
        if number or "sdnum" in match[1].lower():
            return match[0]
        return f'{match[1]} sdnum="1033;0;@">{match[2]}'

    language = 1033 if rules is ENGLISH[0] else 1066
    page = CELL.sub(marked, page).encode("latin-1")
    return page, [f"--infilter=HTML (StarCalc):{language}"]


def steady(data):
    """The Office package without the times and random ids LibreOffice writes into it.

    The same file sent twice then gives the same bytes and is kept once.
    """
    output, numbers = io.BytesIO(), {}

    def counted(match):
        """A slide field or chart axis with a counted id, the same wherever it was the same."""
        number = numbers.setdefault(match[2], len(numbers) + 1)
        short = match[2].isdigit()
        return match[1] + (b"%d" if short else FIELD_ID) % number + match[3]

    with (
        zipfile.ZipFile(io.BytesIO(data)) as old,
        zipfile.ZipFile(output, "w") as new,
    ):
        for item in old.infolist():
            part = old.read(item)
            if RANDOM_PARTS.match(item.filename):
                part = RANDOM_ID.sub(counted, part)
            # A new entry is dated 1980.
            new.writestr(zipfile.ZipInfo(item.filename), part, item.compress_type)
    return output.getvalue()


def steady_pdf(data):
    """A PDF of LibreOffice without the time it was made; every byte keeps its place."""
    return PDF_STAMP.sub(lambda match: re.sub(rb"[0-9A-F]", b"0", match[0]), data)


def soffice(path, target, options=()):
    """Convert ``path`` with a private profile; return the bytes or None when it cannot be."""
    profile = ROOT / "profile" / "user"
    if not profile.exists():
        profile.mkdir(parents=True)
        (profile / "registrymodifications.xcu").write_text(PROFILE)
    outbox = ROOT / f"out-{target}"
    outbox.mkdir()
    child(
        [
            "/usr/bin/libreoffice",
            "-env:UserInstallation=" + profile.parent.as_uri(),
            "--headless",
            "--nologo",
            "--nodefault",
            "--nofirststartwizard",
            "--norestore",
            "--nolockcheck",
            "--unaccept=all",
            *options,
            "--convert-to",
            FILTERS[target],
            "--outdir",
            str(outbox),
            str(path),
        ],
        LIBREOFFICE_SECONDS,
    )
    produced = outbox / f"{path.stem}.{target}"
    return produced.read_bytes() if produced.is_file() else None


def office_checked(data, target):
    """Whether the converted file passes the check every Office file the user gives passes."""
    from src.application.services.file_storage_policy import (
        DEFAULT_POLICY,
        StoragePolicyError,
    )
    from src.infrastructure.file_content_verifier import verify_ooxml

    checked = ROOT / "checked"
    checked.write_bytes(data)
    try:
        with checked.open("rb") as source:
            verify_ooxml(source, target, DEFAULT_POLICY, True)
    except StoragePolicyError as error:
        # One that is only too large is read in part by the reader of long files.
        return error.code == "document_too_large"
    return True


def office(path, suffix):
    """An Office file as DOCX, XLSX or PPTX, or as PDF when it holds embedded or outside parts."""
    from src.infrastructure.file_formats import OFFICE_STARTS, OFFICE_TARGETS

    raw = path.read_bytes()
    if needs_password(raw):
        raise failure("file_password_needed")
    target, options = OFFICE_TARGETS.get(suffix, suffix), ()
    # Without the zeros between the letters of UTF-16.
    head = raw[:65536].replace(b"\0", b"")
    if (
        target == "xlsx"
        and not raw.startswith(OFFICE_STARTS)
        and SHEET_PAGE.search(head)
        and SHEET_XML not in head
    ):
        page, options = exact_page(raw)
        path.write_bytes(page)
    data = soffice(path, target, options)
    if data is None:
        raise failure("file_damaged")
    if office_checked(data, target):
        return target, steady(data), ["office"]
    data = soffice(path, "pdf", options)
    if data is None:
        raise failure("file_damaged")
    data = steady_pdf(data)
    path.write_bytes(data)
    cleaned = pdf(path, "pdf")
    return "pdf", cleaned[1] if cleaned else data, ["office_pdf"]


def drawing(path, suffix):
    """A vector drawing as one PNG of at most 2000 pixels a side."""
    data = soffice(path, "pdf")
    if data is None:
        raise failure("file_damaged")
    page = ROOT / "drawing.pdf"
    page.write_bytes(data)
    code, _ = child(
        "/usr/bin/pdftoppm -f 1 -l 1 -singlefile -scale-to 2000 -png".split()
        + [str(page), str(ROOT / "drawing")]
    )
    if code or not (ROOT / "drawing.png").is_file():
        raise failure("file_damaged")
    return "png", (ROOT / "drawing.png").read_bytes(), ["picture"]


# ---------------------------------------------------------------------------------------------
# Pictures.


def open_picture(path, formats):
    """Open a picture with the named Pillow plugins and refuse one too large to decode."""
    from PIL import Image

    from src.infrastructure.image_normalizer import (
        MAX_DECLARED_PIXELS,
    )

    Image.MAX_IMAGE_PIXELS = MAX_DECLARED_PIXELS
    try:
        return Image.open(path, formats=formats)
    except Image.DecompressionBombError:
        raise failure("document_too_large") from None


def frame_of(image):
    """The decoded frame as an RGB, RGBA, L or 1-bit picture within the stored pixel bound."""
    from PIL import Image

    from src.infrastructure.file_verifier import MAX_IMAGE_PIXELS
    from src.infrastructure.image_normalizer import MAX_DECODE_PIXELS
    from src.infrastructure.image_normalizer_worker import GRAY_MODES, gray

    width, height = image.size
    if width * height > MAX_DECODE_PIXELS:
        raise failure("document_too_large")
    image.load()
    if image.mode in GRAY_MODES:
        frame = gray(image)
    elif image.mode in ("1", "L", "RGB") and "transparency" not in image.info:
        frame = image
    else:
        clear = image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info
        frame = image.convert("RGBA" if clear else "RGB")
    if width * height > MAX_IMAGE_PIXELS:
        scale = (MAX_IMAGE_PIXELS / (width * height)) ** 0.5
        size = int(width * scale), int(height * scale)
        frame = frame.resize(size, Image.Resampling.LANCZOS)
    return frame


def picture(path, suffix):
    """A picture only Pillow opens as PNG, or as JPEG when the PNG would be too heavy."""
    from src.infrastructure.image_normalizer import MAX_STORED_IMAGE_BYTES
    from src.infrastructure.image_normalizer_worker import OPEN_FORMATS, encode

    formats = "ICO CUR PSD JPEG2000 PPM PCX ICNS DDS".split()
    # A TGA has no signature: only its suffix can say that it is one.
    formats += [*OPEN_FORMATS, *(["TGA"] if suffix == "tga" else [])]
    with open_picture(path, formats) as image:
        frame = frame_of(image)
    data = encode(frame, "png")
    if len(data) <= MAX_STORED_IMAGE_BYTES:
        return "png", data, ["picture"]
    return "jpg", encode(frame, "jpg"), ["picture"]


def tiff(path, suffix):
    """A TIFF of several pages as a PDF; None for one picture, which the image reader takes."""
    from pypdf import PdfWriter

    writer, pages, used = PdfWriter(), 0, 0
    with open_picture(path, ["TIFF"]) as image:
        for number in range(min(getattr(image, "n_frames", 1), MAX_TIFF_PAGES + 1)):
            image.seek(number)
            # A small copy of the picture before it is not a page.
            if image.tag_v2.get(254, 0) & 1:
                continue
            pages += 1
            if pages > MAX_TIFF_PAGES:
                raise failure("document_too_large")
            dots = image.info.get("dpi", (200, 200))
            frame = frame_of(image)
            if frame.mode == "RGBA":
                frame = frame.convert("RGB")
            page = io.BytesIO()
            frame.save(page, "PDF", resolution=max(50.0, float(dots[0] or 200)))
            used += page.tell()
            if used > resource.getrlimit(resource.RLIMIT_FSIZE)[0]:
                raise failure("document_too_large")
            writer.append(page, import_outline=False)
    if pages < 2:
        return None
    output = io.BytesIO()
    writer.write(output)
    return "pdf", output.getvalue(), ["pages"]


# ---------------------------------------------------------------------------------------------
# PDF.


def strict_pdf(path):
    """Whether the readers take this PDF; one over a size bound is refused at once."""
    from src.application.services.file_storage_policy import (
        DEFAULT_POLICY,
        StoragePolicyError,
    )
    from src.infrastructure.file_content_verifier import verify_pdf

    try:
        with path.open("rb") as source:
            verify_pdf(source, DEFAULT_POLICY)
    except StoragePolicyError as error:
        if error.code == "document_too_large":
            raise
        return False
    except MemoryError:
        raise
    except Exception:
        return False
    return True


def filled_form(reader):
    """Whether a form holds an answer; the text reader does not see it unless it is drawn."""
    fields = reader.get_fields() or {} if "/AcroForm" in reader.root_object else {}
    return any(
        value.get("/FT") in ("/Tx", "/Ch") and value.get("/V")
        for value in fields.values()
    )


def rewritten(reader, path):
    """Write the pages again without actions, scripts, attached files or a password."""
    from pypdf import PdfWriter

    from src.infrastructure.file_content_verifier import ACTIVE_PDF_KEYS

    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    stack, seen = [writer._root_object], set()
    while stack:
        value = stack.pop()
        value = value.get_object() if hasattr(value, "get_object") else value
        if not isinstance(value, (dict, list)) or id(value) in seen:
            continue
        seen.add(id(value))
        if isinstance(value, dict):
            for key in ACTIVE_PDF_KEYS.intersection(value):
                del value[key]
            stack.extend(value.values())
        else:
            stack.extend(value)
    with path.open("wb") as output:
        writer.write(output)


def ghostscript(path, output):
    """Draw every page again; this repairs a damaged file and draws the answers of a form."""
    code, log = child(
        [
            "/usr/bin/gs",
            "-q",
            "-dSAFER",
            "-dBATCH",
            "-dNOPAUSE",
            "-sDEVICE=pdfwrite",
            "-dPreserveAnnots=false",
            "-dAutoRotatePages=/None",
            "-dDownsampleColorImages=false",
            "-dDownsampleGrayImages=false",
            "-dDownsampleMonoImages=false",
            "-sOutputFile=" + str(output),
            str(path),
        ]
    )
    if b"password" in log.lower():
        raise failure("file_password_needed")
    # Of a file without any page left it writes one empty page and reports success.
    empty = b"No pages will be processed" in log
    return code == 0 and not empty and output.is_file()


# What pypdf raises on a document that is not built as it says.
MALFORMED = (ValueError, KeyError, IndexError, TypeError, AttributeError)


def pdf(path, suffix):
    """A copy of the PDF the strict readers take, or None when they take the file itself."""
    from pypdf import PdfReader
    from pypdf.errors import DependencyError, PyPdfError

    accepted = strict_pdf(path)
    facts, form, reader = [], False, None
    try:
        reader = PdfReader(path, strict=not accepted)
        if reader.is_encrypted and not reader.decrypt(""):
            raise failure("file_password_needed")
        form = filled_form(reader)
        if any(True for _ in reader.attachment_list):
            facts.append("pdf_attachments")
        damaged = False
    except DependencyError:
        # AES, which Ghostscript opens.
        reader, damaged = None, False
    except Exception as error:
        if getattr(error, "code", "") == "file_password_needed":
            raise
        reader, damaged = None, True
    if accepted and not form:
        return None
    if damaged:
        facts.append("pdf_repaired")
    clean, drawn = ROOT / "clean.pdf", ROOT / "drawn.pdf"
    for by_ghostscript in (False, True):
        # Ghostscript draws a form and repairs, but writes pages and links anew.
        if not by_ghostscript and (reader is None or form):
            continue
        try:
            if by_ghostscript:
                if not ghostscript(path, drawn):
                    break
                reader = PdfReader(drawn)
            rewritten(reader, clean)
        except (
            PyPdfError,
            DependencyError,
            RecursionError,
            *MALFORMED,
        ) as error:
            logger.info("pdf_rewrite_failed error=%s", type(error).__name__)
            continue
        if strict_pdf(clean):
            return "pdf", clean.read_bytes(), facts
    if accepted:
        return None
    raise failure("file_damaged")


# ---------------------------------------------------------------------------------------------
# Containers that hold text.


class TextOut:
    """Text collected up to a byte bound; ``full`` says that something was left out."""

    def __init__(self, limit=MAX_TEXT):
        """Start empty."""
        self.parts, self.left, self.full = [], limit, False

    def add(self, text):
        """Add a text and a line break, or its start when it does not fit."""
        raw = (text + "\n").encode("utf-8", "replace")
        if len(raw) > self.left:
            self.full = True
            raw = raw[: self.left]
        self.left -= len(raw)
        self.parts.append(raw.decode("utf-8", "ignore"))

    def result(self, fact):
        """The reply of a text conversion."""
        text = CONTROLS.sub("", "".join(self.parts))
        if not text.strip():
            raise failure("file_damaged")
        facts = [fact, "part"] if self.full else [fact]
        return "txt", text.encode("utf-8"), facts


def plain_html(markup):
    """The words of an HTML page, one line for each block."""
    from html.parser import HTMLParser

    parts, silent = [], []

    class Words(HTMLParser):
        """Collect the text outside scripts, styles and the page head."""

        def handle_starttag(self, tag, attrs):
            """Break the line at a block and enter a silent element."""
            if tag in SILENT:
                silent.append(tag)
            elif tag in BLOCKS:
                parts.append("\n")
            elif tag in ("td", "th"):
                parts.append(" | ")

        def handle_endtag(self, tag):
            """Leave a silent element or break the line after a block."""
            if silent and tag == silent[-1]:
                silent.pop()
            elif tag in BLOCKS:
                parts.append("\n")

        def handle_data(self, data):
            """Keep text a reader sees."""
            if not silent:
                parts.append(re.sub(r"\s+", " ", data))

    words = Words(convert_charrefs=True)
    words.feed(markup)
    words.close()
    lines = (SPACES.sub(" ", line).strip() for line in "".join(parts).split("\n"))
    return "\n".join(line for line in lines if line)


def member_bytes(package, item, limit=MAX_MEMBER_TEXT):
    """The start of one archive member: a bomb is never unpacked past the bound."""
    with package.open(item) as member:
        return member.read(limit)


def decoded(raw, cut=False):
    """Member bytes as text by the rules for an uploaded text file, or None for a binary one."""
    from src.infrastructure.file_formats import decode_text

    # A cut may fall inside a letter; at most three bytes of UTF-8 are lost then.
    for drop in range(4 if cut else 1):
        try:
            return (
                raw[: len(raw) - drop].decode("utf-8") if b"\x00" not in raw else None
            )
        except UnicodeDecodeError:
            continue
    found = decode_text(raw)
    return None if found is None else found[0]


def epub(path, suffix):
    """The text of an e-book in its reading order."""
    import posixpath
    from urllib.parse import unquote

    from src.infrastructure.ooxml_tree import parse_verified_xml

    out = TextOut()
    with zipfile.ZipFile(path) as package:

        def tree(name):
            """Parse one small XML member."""
            raw = member_bytes(package, name, 2 * MAX_TEXT)
            return parse_verified_xml(raw, "document_too_large")

        container = tree("META-INF/container.xml")
        book = next(
            node.get("full-path")
            for node in container.iter("{*}rootfile")
            if node.get("full-path")
        )
        root, names = tree(book), set(package.namelist())
        titles = [node.text for node in root.iter("{*}title") if node.text]
        if titles:
            out.add(titles[0])
        files = {node.get("id"): node.get("href", "") for node in root.iter("{*}item")}
        for number, node in enumerate(root.iter("{*}itemref")):
            href = unquote(files.get(node.get("idref"), "").partition("#")[0])
            name = posixpath.normpath(posixpath.join(posixpath.dirname(book), href))
            if name not in names:
                continue
            if out.full or number >= MAX_CHAPTERS:
                out.full = True
                break
            raw = member_bytes(package, name, 4 * MAX_TEXT)
            words = plain_html(decoded(raw, cut=True) or "")
            if words:
                out.add(words + "\n")
    return out.result("text")


def mail(path, suffix):
    """The headers and words of a mail or a saved web page, and the names of what is attached."""
    from email import policy
    from email.parser import BytesParser

    with path.open("rb") as source:
        message = BytesParser(policy=policy.default).parse(source)
    if not message.keys():
        raise failure("file_damaged")
    out = TextOut()
    for label, key in (
        ("Từ", "from"),
        ("Đến", "to"),
        ("Đồng gửi", "cc"),
        ("Ngày", "date"),
        ("Tiêu đề", "subject"),
    ):
        if message.get(key):
            out.add(f"{label}: {message[key]}")
    body = message.get_body(("plain", "html"))
    if body is not None:
        try:
            text = body.get_content()
        except (LookupError, ValueError):
            text = decoded(body.get_payload(decode=True) or b"") or ""
        html = body.get_content_type() == "text/html"
        out.add("\n" + (plain_html(text) if html else text))
    # The pictures of a saved web page are parts too; only what has a name is worth naming.
    names = [part.get_filename() for part in message.walk() if part.get_filename()]
    if names:
        out.add("Tệp đính kèm trong thư (Aevra chưa đọc các tệp này):")
        for name in names[:MAX_LISTED]:
            out.add("- " + " ".join(str(name).split()))
    return out.result("text")


def notebook(path, suffix):
    """The cells of a Jupyter notebook with the text they printed."""
    book, out = json.loads(path.read_bytes()), TextOut()
    cells = book.get("cells")
    if cells is None:
        cells = [cell for sheet in book["worksheets"] for cell in sheet["cells"]]

    def joined(value):
        """A notebook keeps text as one string or as a list of lines."""
        return "".join(value) if isinstance(value, list) else str(value or "")

    for number, cell in enumerate(cells, 1):
        code = cell.get("cell_type") == "code"
        out.add(f"[Ô {number}: {'mã lệnh' if code else 'chữ'}]")
        out.add(joined(cell.get("source", cell.get("input"))) + "\n")
        for item in cell.get("outputs") or () if code else ():
            data = item.get("data") or {}
            shown = joined(item.get("text") or data.get("text/plain") or "")
            if item.get("output_type") in ("error", "pyerr"):
                shown = f"{item.get('ename')}: {item.get('evalue')}"
            if shown.strip():
                out.add(f"[Kết quả ô {number}]\n{shown}\n")
    return out.result("text")


def member_name(item):
    """The name of an archive member; Windows tools often write UTF-8 without saying so."""
    name = item.filename
    if not item.flag_bits & 0x800:
        try:
            name = name.encode("cp437").decode("utf-8")
        except UnicodeError:
            pass
    return "".join(c if c.isprintable() else "?" for c in name)


def archive(path, suffix):
    """What a ZIP holds, then the text files in it; nothing is unpacked to disk."""
    out = TextOut()
    with zipfile.ZipFile(path) as package:
        items = [item for item in package.infolist() if not item.is_dir()]
        if len(items) > MAX_MEMBERS:
            raise failure("document_too_large")
        locked = [item for item in items if item.flag_bits & 1]
        if items and len(locked) == len(items):
            raise failure("file_password_needed")
        out.add(f"Tệp nén có {len(items)} tệp:")
        for item in items[:MAX_LISTED]:
            mark = ", có mật khẩu" if item.flag_bits & 1 else ""
            out.add(f"- {member_name(item)} ({item.file_size:,} byte{mark})")
        if len(items) > MAX_LISTED:
            out.add(f"- và {len(items) - MAX_LISTED} tệp nữa")
        for item in items:
            if item.flag_bits & 1 or not item.file_size:
                continue
            if out.left < 1024:
                out.full = True
                break
            try:
                raw = member_bytes(package, item)
            except (NotImplementedError, zipfile.BadZipFile, OSError, EOFError):
                continue
            cut = len(raw) < item.file_size
            text = decoded(raw, cut)
            if text is None or not text.strip():
                continue
            out.full = out.full or cut
            out.add(f"\n=== {member_name(item)}{' (chỉ phần đầu)' if cut else ''} ===")
            out.add(text)
    return out.result("zip")


# ---------------------------------------------------------------------------------------------

KINDS = {
    "office": office,
    "drawing": drawing,
    "picture": picture,
    "tiff": tiff,
    "pdf": pdf,
    "epub": epub,
    "mail": mail,
    "notebook": notebook,
    "zip": archive,
}


def reply(kind, suffix):
    """Do one conversion; return (header, bytes) with a finite error for anything that fails."""
    from src.application.services.file_storage_policy import StoragePolicyError
    from src.infrastructure.file_formats import ERRORS

    try:
        path = ROOT / f"source.{suffix}"
        with os.fdopen(os.dup(0), "rb") as source:
            path.write_bytes(source.read())
        result = KINDS[kind](path, suffix)
        if result is None:
            return {"keep": True}, b""
        target, data, facts = result
        return {"suffix": target, "facts": facts}, data
    except StoragePolicyError as error:
        code = error.code if error.code in ERRORS else "file_damaged"
    except MemoryError:
        code = "document_too_large"
    except OSError as error:
        # Pillow reports a broken picture as an OSError without a number.
        full = error.errno in (errno.ENOSPC, errno.EFBIG)
        code = "document_too_large" if full else "file_damaged"
    except Exception as error:
        logger.warning("file_formats_failed error=%s", type(error).__name__)
        code = "file_damaged"
    return {"error": code}, b""


def main():
    """Set kernel limits, convert the payload and write bytes, trailer and trailer length."""
    from src.infrastructure.file_formats import MAX_RESULT_BYTES

    resource.setrlimit(resource.RLIMIT_AS, (3 * 1024**3, 3 * 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (90, 91))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_RESULT_BYTES * 2,) * 2)
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    if sys.argv[1] == "first":
        from src.infrastructure.office_first_part import worker_reply

        header, data = worker_reply(sys.argv[2])
    else:
        header, data = reply(*sys.argv[1:3])
    if len(data) > MAX_RESULT_BYTES:
        header, data = {"error": "document_too_large"}, b""
    trailer = json.dumps(header, separators=(",", ":")).encode("ascii")
    with os.fdopen(os.dup(1), "r+b") as output:
        output.write(data)
        output.write(trailer)
        output.write(struct.pack(">Q", len(trailer)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
