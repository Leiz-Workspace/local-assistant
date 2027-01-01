"""Inspect untrusted text, image, PDF and OOXML bytes inside the isolated verifier only."""

import codecs
import logging
import os
import posixpath
import re
import stat
import struct
import warnings
import zipfile
from pathlib import PurePosixPath
from typing import BinaryIO

from xml.etree.ElementTree import TreeBuilder

from defusedxml.ElementTree import DefusedXMLParser
from PIL import Image
from pypdf import PdfReader
from pypdf.errors import DependencyError, LimitReachedError

from src.application.services.file_storage_policy import (
    MEDIA_BY_EXTENSION,
    PLAIN_TEXT_SUFFIXES,
    StoragePolicy,
    StoragePolicyError,
    document_too_large,
)
from src.infrastructure.file_verifier import (
    MAX_IMAGE_PIXELS,
    MAX_PDF_IMAGE_BYTES,
    MAX_PDF_IMAGE_PIXELS,
    MAX_PDF_IMAGE_SIDE,
    MAX_PDF_OBJECTS,
    MAX_PDF_PAGES,
    MAX_XML_BYTES,
    MAX_XML_RATIO,
    MAX_XML_TREE_BYTES,
)
from src.infrastructure.office_reading import (
    CHART_DATA,
    CHART_ROOTS,
    HYPERLINK_TYPES,
    PACKAGE_TYPES,
    link_target,
)

logger = logging.getLogger(__name__)
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
TYPE_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
WORD_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
)
SHEET_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
)
SLIDES_TYPE = (
    "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
)
# Main part, its declared content type and its root element for each accepted OOXML suffix.
OOXML_MAIN = {
    "docx": (
        "word/document.xml",
        WORD_TYPE,
        "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}document",
    ),
    "xlsx": (
        "xl/workbook.xml",
        SHEET_TYPE,
        "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}workbook",
    ),
    "pptx": (
        "ppt/presentation.xml",
        SLIDES_TYPE,
        "{http://schemas.openxmlformats.org/presentationml/2006/main}presentation",
    ),
}


def reject() -> None:
    """Reject unsafe or malformed structures without returning document-controlled text."""
    raise StoragePolicyError("invalid_file_content", 415)


def refuse_office(kind: str) -> None:
    """Refuse an Office file and name what was found: macro, embedded_object or external_link."""
    raise StoragePolicyError(f"office_{kind}", 415)


def unsupported_encoding() -> None:
    """Refuse well-formed text in a legacy or UTF-16/32 encoding with its own finite code.

    Every stored-text reader decodes UTF-8 only, so accepting other encodings here would turn
    a refusal into mojibake; the dedicated code lets the client ask for a UTF-8 re-save.
    """
    raise StoragePolicyError("text_encoding_unsupported", 415)


TEXT_REFUSED = re.compile(
    r"(?:#!|%pdf-|<\?xml|<!doctype\s+html|<html\b|<svg\b|<script\b)"
)
PLAIN_REFUSED = re.compile(r"%pdf-")
TEXT_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
PLAIN_CONTROL = re.compile(r"\x00")


def verify_text(source: BinaryIO, policy: StoragePolicy, plain: bool = False) -> str:
    """Validate incremental UTF-8 text and reject binary/control/active-markup disguises.

    ``plain`` is for a code, markup or log suffix, where a shebang, a tag or a terminal colour
    code is the normal content: only a PDF signature and NUL are refused then.
    """
    refused = PLAIN_REFUSED if plain else TEXT_REFUSED
    control = PLAIN_CONTROL if plain else TEXT_CONTROL
    decoder = codecs.getincrementaldecoder("utf-8-sig")("strict")
    prefix = ""
    first = True
    while chunk := source.read(policy.chunk_bytes):
        if first:
            first = False
            # The UTF-16 LE mark is also the start of the UTF-32 LE mark.
            if chunk.startswith(
                (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE, codecs.BOM_UTF32_BE)
            ):
                unsupported_encoding()
        try:
            decoded = decoder.decode(chunk)
        except UnicodeDecodeError:
            unsupported_encoding()
        if len(prefix) < 256:
            prefix = (prefix + decoded).lstrip().lower()[:256]
            if refused.match(prefix):
                reject()
        if control.search(decoded):
            reject()
    try:
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        unsupported_encoding()
    return "text/plain"


def image_too_large() -> StoragePolicyError:
    """Build the refusal for a raster past the decoded pixel bound."""
    return StoragePolicyError("image_too_large", 413)


def verify_image(source: BinaryIO, suffix: str) -> str:
    """Verify the complete permitted raster container with bounded decoded pixel count."""
    expected = {"png": "PNG", "jpg": "JPEG", "jpeg": "JPEG", "webp": "WEBP"}[suffix]
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            opened = Image.open(source)
        except (Image.DecompressionBombWarning, Image.DecompressionBombError):
            raise image_too_large() from None
        with opened as image:
            if image.format != expected:
                # Another readable raster under this suffix is a mislabel; anything else
                # (GIF, TIFF, multi-picture JPEG) is a format this check does not keep.
                if image.format in {"PNG", "JPEG", "WEBP"}:
                    raise StoragePolicyError("file_type_mismatch", 415)
                raise StoragePolicyError("image_format_unsupported", 415)
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise image_too_large()
            if getattr(image, "n_frames", 1) != 1:
                raise StoragePolicyError("image_format_unsupported", 415)
            image.verify()
        source.seek(0)
        with Image.open(source) as image:
            image.load()
    return next(iter(MEDIA_BY_EXTENSION[suffix]))


# Colour components per image colour space name; unknown spaces count as four.
COMPONENTS = {
    "/DeviceGray": 1,
    "/CalGray": 1,
    "/G": 1,
    "/Indexed": 1,
    "/I": 1,
    "/Separation": 1,
    "/DeviceRGB": 3,
    "/RGB": 3,
    "/CalRGB": 3,
    "/Lab": 3,
    "/DeviceCMYK": 4,
    "/CMYK": 4,
}


# Roles of a value in the PDF walk: a /XObject resource dictionary, a stream used as a
# raster image (its entry or an image's mask), or anything else.
XOBJECTS, RASTER, OTHER = "xobjects", "raster", "other"


def resolved(value):
    """Follow one indirect reference, if any."""
    return value.get_object() if hasattr(value, "get_object") else value


def integer(value) -> bool:
    """True for a PDF integer (pypdf NumberObject subclasses int), never a boolean."""
    return isinstance(value, int) and not isinstance(value, bool)


def components(space) -> int:
    """Count the colour components an image colour space declares, bounded to 32."""
    space = resolved(space)
    if isinstance(space, list) and space:
        name = resolved(space[0])
        if name == "/ICCBased" and len(space) > 1:
            count = resolved(resolved(space[1]).get("/N", 4))
            return count if integer(count) and 1 <= count <= 32 else 4
        if name == "/DeviceN" and len(space) > 1:
            names = resolved(space[1])
            return min(len(names), 32) if isinstance(names, list) and names else 4
        return COMPONENTS.get(name, 4)
    return COMPONENTS.get(space, 4)


def check_pdf_image(stream) -> None:
    """Bound an image XObject by its declared raster instead of decoding it.

    Images are decoded only when a page is rasterized for the vision model, in its own
    sandbox; here an absurd declaration is refused and an ordinary scan costs nothing.
    """
    width = resolved(stream.get("/Width"))
    height = resolved(stream.get("/Height"))
    flag = resolved(stream.get("/ImageMask", False))
    mask = getattr(flag, "value", flag) is True
    bits = resolved(stream.get("/BitsPerComponent", 1 if mask else 8))
    if not (integer(width) and integer(height) and integer(bits)):
        reject()
    if width <= 0 or height <= 0 or bits not in {1, 2, 4, 8, 16}:
        reject()
    count = 1 if mask else components(stream.get("/ColorSpace", "/DeviceCMYK"))
    if (
        max(width, height) > MAX_PDF_IMAGE_SIDE
        or width * height > MAX_PDF_IMAGE_PIXELS
        or width * height * count * bits // 8 > MAX_PDF_IMAGE_BYTES
    ):
        raise document_too_large("pdf_image")


# Features of a PDF that act on their own or carry another file.
ACTIVE_PDF_KEYS = frozenset(
    {
        "/OpenAction",
        "/AA",
        "/JavaScript",
        "/JS",
        "/Launch",
        "/EmbeddedFiles",
        "/RichMedia",
        "/XFA",
    }
)


def verify_pdf(source: BinaryIO, policy: StoragePolicy, reading: bool = False) -> str:
    """Parse PDF structure and bound pages/decoded streams while rejecting active features.

    With ``reading`` (a file the user gave) the active features are passed over, never opened,
    and small damage and an empty password are accepted. The readers themselves stay strict:
    they get the clean copy file_formats writes.
    """
    head = source.read(1024 if reading else 8)
    if not (b"%PDF-" in head if reading else head.startswith(b"%PDF-")):
        reject()
    size = os.fstat(source.fileno()).st_size
    source.seek(max(0, size - 1024))
    if not reading and b"%%EOF" not in source.read(1024):
        reject()
    source.seek(0)
    try:
        reader = PdfReader(source, strict=not reading)
        if reader.is_encrypted:
            if not reading:
                reject()
            if not reader.decrypt(""):
                raise StoragePolicyError("file_password_needed", 415)
            if any(
                resolved(item).get("/CFM") in ("/AESV2", "/AESV3")
                for item in resolved(
                    resolved(reader.trailer["/Encrypt"]).get("/CF", {})
                ).values()
            ):
                raise DependencyError()
    except DependencyError:
        if not reading:
            raise
        # AES, which only Ghostscript opens here: the clean copy is what gets checked.
        return "application/pdf"
    if not 1 <= len(reader.pages) <= MAX_PDF_PAGES:
        if len(reader.pages) > MAX_PDF_PAGES:
            raise document_too_large("pages")
        reject()
    expanded = 0
    decoded = set()

    def decode(stream):
        """Decode one stream once and keep the decoded total under the expansion bound."""
        nonlocal expanded
        if id(stream) in decoded:
            return
        decoded.add(id(stream))
        try:
            expanded += len(stream.get_data())
        except LimitReachedError:
            # pypdf's own per-stream decompression cap (75 MB) is the same bound, reached early.
            raise document_too_large("decoded_streams") from None
        if expanded > policy.max_archive_bytes:
            raise document_too_large("decoded_streams")

    # Page content is what the text extractor decodes, whatever its dictionary claims.
    for page in reader.pages:
        contents = resolved(page.get("/Contents"))
        for stream in contents if isinstance(contents, list) else [contents]:
            stream = resolved(stream)
            if hasattr(stream, "get_data"):
                decode(stream)
    # An explicit stack, not recursion: outline /Next chains and structure trees are long
    # linked lists in ordinary documents, so nesting depth is no measure of hostility.
    # Each entry carries the role it was reached in: only a stream reached as an entry of a
    # /XObject resource dictionary or as an image's /SMask or /Mask is used as a raster, so
    # only there may /Subtype /Image skip decoding. The same stream reached through any
    # other key (a font's /ToUnicode, say) is decoded and counted like page content.
    seen = set()
    objects = set()
    stack = [(reader.trailer, OTHER)]
    while stack:
        value, role = stack.pop()
        value = resolved(value)
        if not isinstance(value, (dict, list, tuple)):
            continue
        identity = id(value)
        if (identity, role) in seen:
            continue
        seen.add((identity, role))
        objects.add(identity)
        if len(objects) > MAX_PDF_OBJECTS:
            raise document_too_large("objects")
        if isinstance(value, dict):
            if not reading and ACTIVE_PDF_KEYS.intersection(value):
                reject()
            image = resolved(value.get("/Subtype")) == "/Image"
            if hasattr(value, "get_data"):
                if image and role == RASTER:
                    check_pdf_image(value)
                else:
                    decode(value)
            for key, child in value.items():
                if reading and (key in ACTIVE_PDF_KEYS or key == "/EF"):
                    continue
                if role == XOBJECTS or (
                    image and role == RASTER and key in ("/SMask", "/Mask")
                ):
                    stack.append((child, RASTER))
                elif key == "/XObject":
                    stack.append((child, XOBJECTS))
                else:
                    stack.append((child, OTHER))
        else:
            stack.extend((child, OTHER) for child in value)
    return "application/pdf"


def archive_preflight(source: BinaryIO, policy: StoragePolicy) -> None:
    """Bound ordinary ZIP directory declarations before ZipFile allocates entry objects."""
    size = os.fstat(source.fileno()).st_size
    source.seek(max(0, size - 65557))
    tail = source.read(65557)
    marker = tail.rfind(b"PK\x05\x06")
    if marker < 0 or len(tail) - marker < 22:
        reject()
    (
        _,
        disk,
        directory_disk,
        on_disk,
        total,
        directory_size,
        directory_offset,
        comment,
    ) = struct.unpack_from("<4s4H2LH", tail, marker)
    if disk or directory_disk or on_disk != total or total == 65535:
        reject()
    if (
        marker + 22 + comment != len(tail)
        or directory_offset + directory_size != size - len(tail) + marker
    ):
        reject()
    if total > policy.max_archive_entries:
        raise document_too_large("entries")
    source.seek(0)


def safe_member(name: str) -> bool:
    """Accept only unambiguous relative ZIP paths without traversal or URI syntax."""
    return bool(name) and not (
        name.startswith("/")
        or "\\" in name
        or ":" in name
        or "%" in name
        or any(part in {"", ".", ".."} for part in name.rstrip("/").split("/"))
        or any(ord(character) < 32 for character in name)
    )


def resolve_target(base: str, target: str) -> str | None:
    """Resolve an internal relationship target to a package member name, or None when unsafe.

    A target starting with "/" is an absolute part name (openpyxl writes them) and resolves
    against the package root; any other target resolves against the source part's folder.
    Traversal out of the package, URI syntax, backslashes and empty targets stay refused.
    """
    if not target or "\\" in target or ":" in target or "%" in target:
        return None
    if target.startswith("/"):
        if target.startswith("//"):
            return None
        joined = target[1:]
    else:
        joined = posixpath.join(base, target)
    resolved = posixpath.normpath(joined)
    if (
        not resolved
        or resolved in {".", ".."}
        or resolved.startswith(("../", "/"))
        or not safe_member(resolved)
    ):
        return None
    return resolved


class PartShape:
    """Stream one XML part: record its root and direct child tags, building a tree only when asked.

    Only package metadata (content types, relationships, the workbook) is read as a tree; a
    large main part (a long Word body, a big worksheet) is checked for well-formedness and its
    root without holding its elements, so its size costs no memory.
    """

    def __init__(self, keep_tree: bool):
        """Start empty; keep_tree builds the full element tree too."""
        self.depth = 0
        self.tag = None
        self.children = set()
        self.builder = TreeBuilder() if keep_tree else None

    def start(self, tag, attrib):
        """Record the root and the first direct child tags."""
        if self.depth == 0:
            self.tag = tag
        elif self.depth == 1 and len(self.children) < 64:
            self.children.add(tag)
        self.depth += 1
        if self.builder is not None:
            self.builder.start(tag, attrib)

    def end(self, tag):
        """Close one element."""
        self.depth -= 1
        if self.builder is not None:
            self.builder.end(tag)

    def data(self, text):
        """Character data matters only to a kept tree."""
        if self.builder is not None:
            self.builder.data(text)

    def close(self):
        """Return the kept tree root, or None for a streamed-only part."""
        return self.builder.close() if self.builder is not None else None


def tree_part(name: str) -> bool:
    """Package metadata parts whose elements the checks below read."""
    return name.lower().endswith(".rels") or name in {
        "[Content_Types].xml",
        "xl/workbook.xml",
    }


def expansion_bounds(entries: int, expanded: int, allowance: int, policy) -> None:
    """Refuse an archive past its entry count, total expansion or compression ratio."""
    if entries > policy.max_archive_entries:
        raise document_too_large("entries")
    if expanded > policy.max_archive_bytes:
        raise document_too_large("expanded")
    if expanded > allowance:
        raise document_too_large("ratio")


def chart_source(rels: str, shapes: dict) -> bool:
    """True when a relationships part belongs to a chart part of the package."""
    path = PurePosixPath(rels)
    shape = shapes.get(str(path.parent.parent / path.stem))
    return (
        path.parent.name == "_rels" and shape is not None and shape.tag in CHART_ROOTS
    )


def verify_ooxml(
    source: BinaryIO, suffix: str, policy: StoragePolicy, reading: bool = False
) -> str:
    """Validate bounded actual ZIP expansion, XML, package types and local relationships.

    With ``reading`` (a file the user gave, ADR-202 D13) a hyperlink may point anywhere but to
    a script, and a chart may carry its .xlsx data: bounded like any other member, never
    opened. Without it both are refused like every other external or embedded part.
    """
    archive_preflight(source, policy)
    documents = {}
    shapes = {}
    members = set()
    actual_members = set()
    chart_data = set()
    if suffix not in OOXML_MAIN:
        reject()
    main, expected_type, expected_root = OOXML_MAIN[suffix]
    expanded = allowance = 0
    with zipfile.ZipFile(source) as package:
        entries = package.infolist()
        expansion_bounds(len(entries), 0, 0, policy)
        for item in entries:
            name = item.filename
            key = name.casefold()
            mode = stat.S_IFMT(item.external_attr >> 16)
            if (
                not safe_member(name)
                or key in members
                or item.flag_bits & 1
                or mode not in {0, stat.S_IFREG, stat.S_IFDIR}
                or item.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
            ):
                reject()
            if "vbaproject" in key or "macrosheet" in key:
                refuse_office("macro")
            if "activex" in key or "embeddings/" in key:
                if not (reading and CHART_DATA.fullmatch(name)):
                    refuse_office("embedded_object")
                chart_data.add(name)
            members.add(key)
            actual_members.add(name)
            is_xml = name.lower().endswith((".xml", ".rels"))
            keep_tree = is_xml and tree_part(name)
            part_cap = MAX_XML_TREE_BYTES if keep_tree else MAX_XML_BYTES
            part_reason = "xml_metadata" if keep_tree else "xml_part"
            # XML compresses far better than media; its absolute caps bound a bomb.
            ratio = MAX_XML_RATIO if is_xml else policy.max_archive_ratio
            entry_allowance = max(item.compress_size, 1) * ratio
            allowance += entry_allowance
            if is_xml and item.file_size > part_cap:
                raise document_too_large(part_reason)
            if item.file_size > entry_allowance:
                raise document_too_large("ratio")
            expansion_bounds(len(entries), expanded + item.file_size, allowance, policy)
            shape = PartShape(keep_tree) if is_xml else None
            parser = (
                DefusedXMLParser(
                    target=shape,
                    forbid_dtd=True,
                    forbid_entities=True,
                    forbid_external=True,
                )
                if is_xml
                else None
            )
            observed = 0
            with package.open(item) as member:
                prefix = b""
                while chunk := member.read(policy.chunk_bytes):
                    observed += len(chunk)
                    expanded += len(chunk)
                    if is_xml and observed > part_cap:
                        raise document_too_large(part_reason)
                    if observed > entry_allowance:
                        raise document_too_large("ratio")
                    expansion_bounds(len(entries), expanded, allowance, policy)
                    prefix = (prefix + chunk)[:8]
                    if name not in chart_data and prefix.startswith(
                        (b"PK\x03\x04", b"\xd0\xcf\x11\xe0")
                    ):
                        reject()
                    if parser is not None:
                        parser.feed(chunk)
            if observed != item.file_size:
                reject()
            if name in chart_data and not prefix.startswith(b"PK\x03\x04"):
                refuse_office("embedded_object")
            if parser is not None:
                tree = parser.close()
                if shape.tag is None:
                    reject()
                shapes[name] = shape
                if keep_tree:
                    documents[name] = tree
        expansion_bounds(len(entries), expanded, allowance, policy)
    types = documents.get("[Content_Types].xml")
    relationships = documents.get("_rels/.rels")
    if types is None or relationships is None or main not in shapes:
        reject()
    if (
        types.tag != f"{{{TYPE_NS}}}Types"
        or relationships.tag != f"{{{REL_NS}}}Relationships"
    ):
        reject()
    main_types = [
        part.attrib.get("ContentType")
        for part in types
        if part.attrib.get("PartName") == "/" + main
    ]
    if main_types != [expected_type]:
        reject()
    for part in types:
        content_type = part.attrib.get("ContentType", "").lower()
        if "macroenabled" in content_type or "vba" in content_type:
            refuse_office("macro")
        if "oleobject" in content_type or "activex" in content_type:
            refuse_office("embedded_object")
    main_rel = 0
    reached = set()
    for name, root in documents.items():
        if not name.lower().endswith(".rels"):
            continue
        if root.tag != f"{{{REL_NS}}}Relationships":
            reject()
        ids = set()
        for relationship in root:
            target = relationship.attrib.get("Target", "")
            identifier = relationship.attrib.get("Id", "")
            kind = relationship.attrib.get("Type", "")
            mode = relationship.attrib.get("TargetMode", "Internal")
            if not identifier or identifier in ids:
                reject()
            ids.add(identifier)
            if reading and kind in HYPERLINK_TYPES and link_target(target):
                # Excel writes a place in the same workbook ("#Sheet2!A1") without a mode.
                if mode == "External" or (mode == "Internal" and target[:1] == "#"):
                    continue
            if mode != "Internal":
                refuse_office("external_link")
            base = (
                "" if name == "_rels/.rels" else str(PurePosixPath(name).parent.parent)
            )
            resolved = resolve_target(base, target)
            if resolved is None or resolved not in actual_members:
                reject()
            if resolved in chart_data:
                if kind not in PACKAGE_TYPES or not chart_source(name, shapes):
                    refuse_office("embedded_object")
                reached.add(resolved)
            if name == "_rels/.rels" and kind.endswith("/officeDocument"):
                if resolved != main:
                    reject()
                main_rel += 1
    if reached != chart_data:
        refuse_office("embedded_object")
    if main_rel != 1 or shapes[main].tag != expected_root:
        reject()
    if suffix == "xlsx":
        namespace = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        relationships_ns = (
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        )
        book_rels = documents.get("xl/_rels/workbook.xml.rels")
        sheets = documents[main].findall(f"{{{namespace}}}sheets/{{{namespace}}}sheet")
        if book_rels is None or not sheets:
            reject()
        for sheet in sheets:
            matches = [
                rel
                for rel in book_rels
                if rel.attrib.get("Id") == sheet.attrib.get(f"{{{relationships_ns}}}id")
                and rel.attrib.get("Type", "").endswith(("/worksheet", "/chartsheet"))
            ]
            if len(matches) != 1:
                reject()
            target = resolve_target("xl", matches[0].attrib["Target"])
            found = shapes.get(target) if target is not None else None
            # A chart moved to a sheet of its own has no cells.
            kind = matches[0].attrib["Type"].rpartition("/")[2]
            if (
                found is None
                or found.tag != f"{{{namespace}}}{kind}"
                or (
                    kind == "worksheet"
                    and f"{{{namespace}}}sheetData" not in found.children
                )
            ):
                reject()
    return next(iter(MEDIA_BY_EXTENSION[suffix]))


def detect_content(
    source: BinaryIO, suffix: str, policy: StoragePolicy, reading: bool = False
) -> str:
    """Dispatch only policy-approved formats after verifying actual FD size bounds."""
    info = os.fstat(source.fileno())
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= policy.max_file_bytes:
        reject()
    source.seek(0)
    if suffix in {"txt", "md", "csv"}:
        media = verify_text(source, policy)
    elif reading and suffix in PLAIN_TEXT_SUFFIXES:
        media = verify_text(source, policy, plain=True)
    elif suffix in {"png", "jpg", "jpeg", "webp"}:
        media = verify_image(source, suffix)
    elif suffix == "pdf":
        media = verify_pdf(source, policy, reading)
    elif suffix in OOXML_MAIN:
        media = verify_ooxml(source, suffix, policy, reading)
    else:
        reject()
    logger.info("file_structure_checked media_type=%s", media)
    return media
