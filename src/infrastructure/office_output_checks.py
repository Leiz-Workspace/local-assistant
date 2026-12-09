"""Check generated or converted outputs before they leave the creation sandbox (ADR-202 D9).

Office packages: no macros, ActiveX, embeddings, external relationships, external links,
data connections or ``altChunk``; Word fields only from a fixed list; every workbook formula
passes the plan contract's allowlist. PDFs: no actions, scripts, forms, attachments or links.
Text: UTF-8 without control characters, and HTML/SVG only from fixed tag and attribute lists.
"""

import bisect
import csv
import io
import json
import logging
import posixpath
import re
import zipfile
from html.parser import HTMLParser

from defusedxml import ElementTree

from src.application.services.office_plan_contract import (
    OfficePlanError,
    check_formula,
)

LOGGER = logging.getLogger(__name__)
MAX_PARTS = 1024
MAX_EXPANDED = 256 * 1024 * 1024
MAX_XML = 64 * 1024 * 1024
MAX_TEXT_OUTPUT = 16 * 1024 * 1024
MAX_PDF_PAGES = 2000
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
TYPE_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
S_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
WORD_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
)
SHEET_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
)
# Only a plain presentation: macro-enabled, slideshow and template main types are refused.
PRESENTATION_TYPE = (
    "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
)
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
MAX_PPTX_SLIDES = 60
# Active or external slide content: OLE objects, controls, click and hover actions (an action
# can launch a program or open a URL), sounds and linked media.
SLIDE_FORBIDDEN = {
    "oleObj",
    "control",
    "controls",
    "hlinkClick",
    "hlinkHover",
    "hlinkMouseOver",
    "snd",
    "sndTgt",
    "wavAudioFile",
    "audioFile",
    "videoFile",
    "quickTimeFile",
    "externalData",
    "embeddedFont",
}
FORBIDDEN_MEMBERS = (
    "vbaproject",
    "vbadata",
    "macrosheet",
    "activex",
    "embeddings/",
    "externallink",
    "connections.xml",
    "querytable",
    "customui",
    "attachedtoolbars",
)
FORBIDDEN_TYPES = ("macroenabled", "vba", "oleobject", "activex", "externallink")
FORBIDDEN_RELATIONS = (
    "/attachedtemplate",
    "/oleobject",
    "/package",
    "/afchunk",
    "/externallink",
    "/externallinkpath",
    "/vbaproject",
    "/control",
    "/subdocument",
    "/frame",
    "/connections",
    "/querytable",
    "/hyperlink",
)
WORD_FORBIDDEN = {
    "altChunk",
    "object",
    "control",
    "subDoc",
    "attachedTemplate",
    "embedRegular",
    "embedBold",
    "OLEObject",
}
FIELD_WORDS = {
    "PAGE",
    "NUMPAGES",
    "SECTIONPAGES",
    "TOC",
    "PAGEREF",
    "REF",
    "SEQ",
    "STYLEREF",
    "NOTEREF",
    "DATE",
    "TIME",
}
FORMULA_ELEMENTS = {"f", "formula", "formula1", "formula2"}


class OutputRejected(Exception):
    """Carry one finite output refusal code without document content."""

    def __init__(self, code="output_rejected"):
        """Keep the public code."""
        self.code = code
        super().__init__(code)


def reject(code="output_rejected"):
    """Raise the finite output refusal."""
    raise OutputRejected(code)


def local_name(tag):
    """Return the element name without its namespace."""
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def safe_part(name):
    """Accept only plain relative ZIP member names."""
    return bool(name) and not (
        name.startswith("/")
        or "\\" in name
        or ":" in name
        or "%" in name
        or any(part in {"", ".", ".."} for part in name.rstrip("/").split("/"))
        or any(ord(character) < 32 for character in name)
    )


def read_package(data):
    """Read a bounded ZIP package into {name: bytes}, refusing unsafe or duplicate members."""
    if type(data) is not bytes or not data.startswith(b"PK\x03\x04"):
        reject()
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            entries = package.infolist()
            if not entries or len(entries) > MAX_PARTS:
                reject("output_limits_exceeded")
            if sum(item.file_size for item in entries) > MAX_EXPANDED:
                reject("output_limits_exceeded")
            parts, seen = {}, set()
            for item in entries:
                name = item.filename
                if item.is_dir():
                    continue
                key = name.casefold()
                if not safe_part(name) or key in seen or item.flag_bits & 1:
                    reject()
                if any(word in key for word in FORBIDDEN_MEMBERS):
                    reject()
                seen.add(key)
                parts[name] = package.read(item)
    except OutputRejected:
        raise
    except (zipfile.BadZipFile, OSError, ValueError, RuntimeError, EOFError):
        reject()
    return parts


def parse_xml(raw):
    """Parse one package XML part without DTDs, entities or external references."""
    if len(raw) > MAX_XML:
        reject("output_limits_exceeded")
    try:
        return ElementTree.fromstring(
            raw, forbid_dtd=True, forbid_entities=True, forbid_external=True
        )
    except Exception:
        reject()


def relationship_base(name):
    """Return the directory a .rels part's relative targets resolve from."""
    if name == "_rels/.rels":
        return ""
    return posixpath.dirname(posixpath.dirname(name))


def normalize_targets(data):
    """Rewrite absolute package-relationship targets as relative ones (openpyxl writes ``/xl/...``).

    Only Target attributes change; every other byte of every member is copied unchanged.
    """
    parts = read_package(data)
    changed = False
    for name in list(parts):
        if not name.endswith(".rels"):
            continue
        root = parse_xml(parts[name])
        base = relationship_base(name)
        dirty = False
        for relationship in root:
            target = relationship.attrib.get("Target", "")
            if relationship.attrib.get("TargetMode", "Internal") != "Internal":
                continue
            if target.startswith("/"):
                relative = posixpath.relpath(target.lstrip("/"), base or ".")
                relationship.set("Target", relative)
                dirty = True
        if dirty:
            register_relationship_namespace()
            parts[name] = serialize(root)
            changed = True
    if not changed:
        return data
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as package:
        order = sorted(parts, key=lambda item: (item != "[Content_Types].xml", item))
        for name in order:
            package.writestr(name, parts[name])
    return output.getvalue()


def register_relationship_namespace():
    """Keep the default relationship namespace unprefixed when serializing."""
    import xml.etree.ElementTree as StandardTree

    StandardTree.register_namespace("", REL_NS)


def serialize(root):
    """Serialize one relationships element with an XML declaration."""
    import xml.etree.ElementTree as StandardTree

    return StandardTree.tostring(root, encoding="UTF-8", xml_declaration=True)


def check_package(parts, main, main_type, *, absolute=False):
    """Check content types, the main part and every relationship of an OOXML package.

    ``absolute`` accepts internal targets written from the package root ("/xl/styles.xml",
    as openpyxl writes them) for files the host only verifies and never rewrites; they must
    still name a part of the package.
    """
    if "[Content_Types].xml" not in parts or "_rels/.rels" not in parts:
        reject()
    if main not in parts:
        reject()
    types = parse_xml(parts["[Content_Types].xml"])
    if types.tag != f"{{{TYPE_NS}}}Types":
        reject()
    declared = []
    for row in types:
        content_type = row.attrib.get("ContentType", "").lower()
        if any(word in content_type for word in FORBIDDEN_TYPES):
            reject()
        if row.attrib.get("PartName") == "/" + main:
            declared.append(row.attrib.get("ContentType"))
    if declared != [main_type]:
        reject()
    documents = {}
    officedocument = 0
    for name, raw in parts.items():
        if not name.endswith(".rels"):
            continue
        root = parse_xml(raw)
        if root.tag != f"{{{REL_NS}}}Relationships":
            reject()
        base = relationship_base(name)
        for relationship in root:
            kind = relationship.attrib.get("Type", "").lower()
            target = relationship.attrib.get("Target", "")
            if relationship.attrib.get("TargetMode", "Internal") != "Internal":
                reject()
            if any(kind.endswith(word) for word in FORBIDDEN_RELATIONS):
                reject()
            rooted = absolute and target.startswith("/") and not target.startswith("//")
            if rooted:
                target = target[1:]
            if not target or target.startswith("/") or ":" in target or "\\" in target:
                reject()
            resolved = posixpath.normpath(
                posixpath.join("" if rooted else base, target)
            )
            if resolved.startswith("../") or resolved not in parts:
                reject()
            if name == "_rels/.rels" and kind.endswith("/officedocument"):
                if resolved != main:
                    reject()
                officedocument += 1
        documents[name] = root
    if officedocument != 1:
        reject()
    return documents


def check_fields(root):
    """Allow Word fields only from FIELD_WORDS, joining instruction text split across runs.

    Complex fields nest, so each open field keeps its own instruction buffer on a stack and is
    checked at its own separate (or at its end when it has none).
    """
    stack = []
    for node in root.iter():
        name = local_name(node.tag)
        if name == "fldSimple":
            words = (node.attrib.get(f"{{{W_NS}}}instr") or "").split()
            if not words or words[0].upper() not in FIELD_WORDS:
                reject()
        elif name == "fldChar":
            state = node.attrib.get(f"{{{W_NS}}}fldCharType")
            if state == "begin":
                stack.append(dict(instruction=[], checked=False))
            elif state in ("separate", "end"):
                if not stack:
                    reject()
                field = stack[-1]
                if not field["checked"]:
                    words = "".join(field["instruction"]).split()
                    if not words or words[0].upper() not in FIELD_WORDS:
                        reject()
                    field["checked"] = True
                if state == "end":
                    stack.pop()
            else:
                reject()
        elif name == "instrText":
            if not stack or stack[-1]["checked"]:
                reject()
            stack[-1]["instruction"].append(node.text or "")
    if stack:
        reject()


def verify_docx_output(data, *, absolute=False):
    """Verify one DOCX: package rules, no active or external Word content, allowed fields only."""
    parts = read_package(data)
    check_package(parts, "word/document.xml", WORD_TYPE, absolute=absolute)
    paragraphs = 0
    for name, raw in parts.items():
        if not (name.startswith("word/") and name.endswith(".xml")):
            continue
        root = parse_xml(raw)
        for node in root.iter():
            if local_name(node.tag) in WORD_FORBIDDEN:
                reject()
            if name == "word/document.xml" and local_name(node.tag) == "p":
                paragraphs += 1
        check_fields(root)
    LOGGER.info("office_output_docx_checked parts=%d", len(parts))
    return dict(parts=len(parts), paragraphs=paragraphs)


def verify_xlsx_output(data, *, absolute=False):
    """Verify one XLSX: package rules, no links or connections, every formula on the allowlist."""
    parts = read_package(data)
    documents = check_package(parts, "xl/workbook.xml", SHEET_TYPE, absolute=absolute)
    book = parse_xml(parts["xl/workbook.xml"])
    names = [
        sheet.attrib.get("name", "")
        for sheet in book.iter(f"{{{S_NS}}}sheet")
        if sheet.attrib.get("name")
    ]
    if not names or "xl/_rels/workbook.xml.rels" not in documents:
        reject()
    formulas = 0
    try:
        for node in book.iter(f"{{{S_NS}}}definedName"):
            check_formula("=" + (node.text or "").strip(), names)
            formulas += 1
        for name, raw in parts.items():
            if not name.endswith(".xml") or not name.startswith("xl/"):
                continue
            root = parse_xml(raw) if name != "xl/workbook.xml" else book
            for node in root.iter():
                element = local_name(node.tag)
                if element in ("hyperlinks", "hyperlink", "externalData", "oleObjects"):
                    reject()
                if element in FORMULA_ELEMENTS and name.startswith(
                    ("xl/worksheets/", "xl/chartsheets/")
                ):
                    body = (node.text or "").strip()
                    if body:
                        check_formula("=" + body, names)
                        formulas += 1
    except OfficePlanError:
        reject("output_formula_refused")
    LOGGER.info(
        "office_output_xlsx_checked sheets=%d formulas=%d", len(names), formulas
    )
    return dict(parts=len(parts), sheets=len(names), formulas=formulas)


def verify_pptx_output(data, *, absolute=False):
    """Verify one PPTX: plain presentation type, no macros, OLE, media, actions or external links.

    Returns the slide count; more than MAX_PPTX_SLIDES slides is refused as over the limits.
    """
    parts = read_package(data)
    check_package(parts, "ppt/presentation.xml", PRESENTATION_TYPE, absolute=absolute)
    presentation = parse_xml(parts["ppt/presentation.xml"])
    if presentation.tag != f"{{{P_NS}}}presentation":
        reject()
    slides = sum(1 for _ in presentation.iter(f"{{{P_NS}}}sldId"))
    if slides > MAX_PPTX_SLIDES:
        reject("output_limits_exceeded")
    for name, raw in parts.items():
        if not (name.startswith("ppt/") and name.endswith(".xml")):
            continue
        root = presentation if name == "ppt/presentation.xml" else parse_xml(raw)
        for node in root.iter():
            if local_name(node.tag) in SLIDE_FORBIDDEN:
                reject()
    LOGGER.info("office_output_pptx_checked parts=%d slides=%d", len(parts), slides)
    return dict(parts=len(parts), slides=slides)


PDF_FORBIDDEN = {
    "/OpenAction",
    "/AA",
    "/JavaScript",
    "/JS",
    "/Launch",
    "/EmbeddedFiles",
    "/RichMedia",
    "/XFA",
    "/AcroForm",
    "/SubmitForm",
    "/ImportData",
    "/GoToR",
    "/GoToE",
    "/URI",
    "/EF",
    "/FS",
    "/RichMediaContent",
}
# Action types (the value of /S) that leave the document, run code, play media or change forms.
PDF_FORBIDDEN_ACTIONS = {
    "/Launch",
    "/GoToR",
    "/GoToE",
    "/SubmitForm",
    "/ImportData",
    "/JavaScript",
    "/URI",
    "/Rendition",
    "/Movie",
    "/Sound",
    "/Hide",
    "/ResetForm",
    "/RichMediaExecute",
}
PDF_FORBIDDEN_SUBTYPES = {
    "/FileAttachment",
    "/Screen",
    "/Movie",
    "/Sound",
    "/RichMedia",
    "/3D",
}
PDF_ACTION_KEYS = ("/A", "/PA", "/Next")


def pdf_name(value):
    """Return a resolved PDF name as a string, or None for any other value."""
    if hasattr(value, "get_object"):
        value = value.get_object()
    return str(value) if isinstance(value, str) else None


def check_pdf_actions(value):
    """Refuse any action under /A, /PA or /Next that is not a GoTo inside the document.

    A structure element also uses /A, for its attributes, so it is skipped here; the generic
    /S walk still refuses a forbidden action type anywhere in the file.
    """
    if pdf_name(value.get("/Type")) == "/StructElem" or (
        "/K" in value and "/P" in value
    ):
        return
    for key in PDF_ACTION_KEYS:
        if key not in value:
            continue
        action = value[key]
        if hasattr(action, "get_object"):
            action = action.get_object()
        actions = action if isinstance(action, (list, tuple)) else [action]
        for item in actions:
            if hasattr(item, "get_object"):
                item = item.get_object()
            if not isinstance(item, dict) or pdf_name(item.get("/S")) != "/GoTo":
                reject()


def verify_pdf_output(data):
    """Verify one PDF: unencrypted, bounded pages, no actions, scripts, forms, files or links."""
    from pypdf import PdfReader

    if type(data) is not bytes or not data.startswith(b"%PDF-"):
        reject()
    try:
        reader = PdfReader(io.BytesIO(data), strict=True)
        if reader.is_encrypted or not 1 <= len(reader.pages) <= MAX_PDF_PAGES:
            reject()
        seen, stack = set(), [(reader.trailer, 0)]
        while stack:
            value, depth = stack.pop()
            if depth > 64 or len(seen) > 200_000:
                reject("output_limits_exceeded")
            if hasattr(value, "get_object"):
                value = value.get_object()
            identity = id(value)
            if identity in seen:
                continue
            seen.add(identity)
            if isinstance(value, dict):
                if PDF_FORBIDDEN.intersection(value):
                    reject()
                if pdf_name(value.get("/S")) in PDF_FORBIDDEN_ACTIONS:
                    reject()
                if pdf_name(value.get("/Subtype")) in PDF_FORBIDDEN_SUBTYPES:
                    reject()
                check_pdf_actions(value)
                stack.extend((item, depth + 1) for item in value.values())
            elif isinstance(value, (list, tuple)):
                stack.extend((item, depth + 1) for item in value)
        pages = len(reader.pages)
    except OutputRejected:
        raise
    except Exception:
        reject()
    LOGGER.info("office_output_pdf_checked pages=%d", pages)
    return dict(pages=pages)


def decode_text(data):
    """Decode bounded UTF-8 text with no control characters but tab and line breaks."""
    if type(data) is not bytes or not 1 <= len(data) <= MAX_TEXT_OUTPUT:
        reject(
            "output_limits_exceeded"
            if type(data) is bytes and data
            else "output_rejected"
        )
    try:
        value = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        reject()
    if any(ord(character) < 32 and character not in "\t\n\r" for character in value):
        reject()
    return value


# A backtick fence's info string never holds a backtick (CommonMark), so "```a```" is prose.
FENCE = re.compile(r"^ {0,3}(`{3,}(?!.*`)|~{3,})")
FENCE_CLOSE = re.compile(r" {0,3}(`{3,}|~{3,})[ \t]*")
UNESCAPED_REFERENCE = re.compile(r"(?<!\\)\[[^\]]*\]:")
MARKDOWN_LINE_END = re.compile(r"\r\n?|\n")
ASCII_PUNCTUATION = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")
BACKTICK_RUN = re.compile(r"`+")
ESCAPE_OR_BACKTICK = re.compile(r"[\\`]")
LESS_THAN = re.compile("<")
LINK_OPEN = re.compile(r"\]\(")
# A destination with no backtick, quote, space, bracket or backslash ends at its first ")".
PLAIN_LINK_REST = re.compile(r"[^\s()<>`\"'\\]*\)")


def markdown_code_spans(line):
    """Scan one prose line the way CommonMark reads backslash escapes and code spans.

    Returns (spans, loose): spans are (start, end) content ranges and loose lists the
    (start, end) backtick runs left unpaired on this line. A run right after an escaped
    backtick counts as loose too, since parsers disagree on whether it may open a span.
    """
    runs = {}
    for match in BACKTICK_RUN.finditer(line):
        runs.setdefault(match.end() - match.start(), []).append(match.start())
    taken = dict.fromkeys(runs, 0)
    spans, loose = [], []
    index = 0
    while True:
        match = ESCAPE_OR_BACKTICK.search(line, index)
        if match is None:
            break
        index = match.start()
        if line[index] == "\\":
            if index + 1 < len(line) and line[index + 1] in ASCII_PUNCTUATION:
                if line.startswith("``", index + 1):
                    end = BACKTICK_RUN.match(line, index + 2).end()
                    loose.append((index + 2, end))
                    index = end
                else:
                    index += 2
            else:
                index += 1
            continue
        end = BACKTICK_RUN.match(line, index).end()
        starts = runs[end - index]
        position = taken[end - index]
        while position < len(starts) and starts[position] < end:
            position += 1
        taken[end - index] = position
        if position == len(starts):
            loose.append((index, end))
            index = end
            continue
        closer = starts[position]
        taken[end - index] = position + 1
        spans.append((end, closer))
        index = closer + end - index
    return spans, loose


def markdown_line_spans(line):
    """Return markdown_code_spans for one prose line, read per table cell if it has a pipe.

    A GFM table row is split at its pipes before code spans are read (parsers differ on
    escaped pipes and pipes inside spans), so the line is split at every pipe. When no
    piece is left with a loose run, the whole line pairs its runs the same way.
    """
    if "|" not in line:
        return markdown_code_spans(line)
    spans, loose, offset = [], [], 0
    for piece in line.split("|"):
        piece_spans, piece_loose = markdown_code_spans(piece)
        spans += [(start + offset, end + offset) for start, end in piece_spans]
        loose += [(start + offset, end + offset) for start, end in piece_loose]
        offset += len(piece) + 1
    return spans, loose


def markdown_plain_links(line):
    """Report whether every "](" in a line ends at its first ")" with nothing that hides it.

    The link render_markdown keeps, ``[text](https://host/path)``, passes; a destination
    or title that could swallow a backtick (spaces, quotes, "<", brackets, escapes or a
    line break) does not.
    """
    return all(
        PLAIN_LINK_REST.match(line, match.end()) for match in LINK_OPEN.finditer(line)
    )


def markdown_region_trusted(region):
    """Report whether code spans in one run of non-blank prose lines may hold a raw "<".

    A blank line ends every inline construct, so a region is checked whole: an unpaired
    backtick run anywhere (or in any table cell) may pair across lines or cells, or upset a
    parser's scan cache, and a link destination or title may swallow a backtick, so either
    stops the trust.
    """
    return all(
        markdown_plain_links(line) and not markdown_line_spans(line)[1]
        for line in region
    )


def markdown_unsafe_less_than(line, trusted):
    """List the positions of each "<" in a prose line that could start raw HTML or an autolink.

    A "<" is safe before a space, tab or line end, after an odd run of backslashes (escaped
    outside a span, literal inside one), or inside a code span of a trusted region (read per
    table cell, see markdown_line_spans).
    """
    if "<" not in line:
        return []
    spans = markdown_line_spans(line)[0] if trusted else []
    starts = [start for start, _ in spans]
    unsafe = []
    for match in LESS_THAN.finditer(line):
        position = match.start()
        if position + 1 == len(line) or line[position + 1] in " \t":
            continue
        run = position
        while run > 0 and line[run - 1] == "\\":
            run -= 1
        if (position - run) % 2:
            continue
        index = bisect.bisect_right(starts, position) - 1
        if index < 0 or position >= spans[index][1]:
            unsafe.append(position)
    return unsafe


def verify_markdown_output(data):
    """Require Markdown with no raw HTML outside code fences and only http(s) link targets.

    A prose "<" must be backslash-escaped, followed by whitespace, or sit inside a code span
    that CommonMark is sure to read as one (see markdown_region_trusted).
    """
    value = decode_text(data)
    fence = None
    prose = []
    region = []

    def check_region():
        trusted = markdown_region_trusted(region)
        if any(markdown_unsafe_less_than(line, trusted) for line in region):
            reject()
        region.clear()

    for line in MARKDOWN_LINE_END.split(value):
        match = FENCE.match(line)
        if fence is None and match:
            # An indented fence may belong to a list item that ends before its closing
            # fence; render_markdown writes fences at column 0 only.
            if line[0] == " ":
                reject()
            fence = match[1]
            continue
        if fence is not None:
            # The CommonMark closer: up to three spaces, a long enough run of the same mark.
            close = FENCE_CLOSE.fullmatch(line)
            if close and close[1][0] == fence[0] and len(close[1]) >= len(fence):
                fence = None
            continue
        prose.append(line)
        if line.strip(" \t"):
            region.append(line)
        else:
            check_region()
        for target in re.findall(r"\]\(([^)\s]*)", line):
            if not target.lower().startswith(("https://", "http://")):
                reject()
    check_region()
    if fence is not None:
        reject()
    # Link reference definitions (``[x]: target``, the label may span lines) are never written.
    if UNESCAPED_REFERENCE.search("\n".join(prose)):
        reject()
    return dict(lines=value.count("\n") + 1)


INJECTION_START = ("=", "+", "-", "@", "\t", "\r")


CURRENCY = "$€£¥₩₹₫"
# A number as a spreadsheet shows it: thousands separators, a currency sign or a percent.
# The Vietnamese "đ" suffix (as in '#,##0 "đ"') is one letter that names no cell or function.
FORMATTED_NUMBER = re.compile(
    rf"[-+]?(?:[{CURRENCY}][ \u00a0\u202f]?)?"
    r"(?:[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]*)?|[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
    rf"(?:[ \u00a0\u202f]?(?:%|[{CURRENCY}đ]))?"
)


def numeric(cell):
    """Report whether a CSV cell is a number (so a leading minus is harmless).

    Besides plain numbers this accepts the shown form of formatted numeric cells, such as
    "-1,234,567", "-5%", "-1,500 ₫" or "-1,500 đ": digits, separators and one sign carry
    no formula.
    """
    return (
        re.fullmatch(r"[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?", cell)
        is not None
        or FORMATTED_NUMBER.fullmatch(cell) is not None
    )


def verify_csv_output(data):
    """Require parseable UTF-8 CSV whose cells cannot start a spreadsheet formula."""
    value = decode_text(data)
    try:
        rows = list(csv.reader(io.StringIO(value, newline=""), strict=True))
    except csv.Error:
        reject()
    for row in rows:
        for cell in row:
            if cell.startswith(INJECTION_START) and not numeric(cell):
                reject()
    return dict(rows=len(rows))


def verify_json_output(data):
    """Require strict JSON text."""
    from src.application.services.office_plan_contract import (
        reject_constant,
        unique_pairs,
    )

    value = decode_text(data)
    try:
        json.loads(
            value, object_pairs_hook=unique_pairs, parse_constant=reject_constant
        )
    except (ValueError, RecursionError):
        reject()
    return dict(bytes=len(data))


HTML_TAGS = {
    "html": {"lang"},
    "head": set(),
    "meta": {"charset", "name", "content", "http-equiv"},
    "title": set(),
    "style": set(),
    "body": set(),
    "main": set(),
    "h1": set(),
    "h2": set(),
    "h3": set(),
    "p": set(),
    "blockquote": set(),
    "ul": set(),
    "ol": set(),
    "li": set(),
    "table": set(),
    "thead": set(),
    "tbody": set(),
    "tr": set(),
    "th": set(),
    "td": set(),
    "pre": set(),
    "code": set(),
    "strong": set(),
    "em": set(),
    "hr": set(),
    "br": set(),
}


class AllowlistParser(HTMLParser):
    """Refuse any tag or attribute outside HTML_TAGS, and anything but one fixed style block."""

    def __init__(self, style):
        """Keep the only style text that may appear."""
        super().__init__(convert_charrefs=True)
        self.style, self.inside_style, self.styles = style, False, 0

    def handle_starttag(self, tag, attrs):
        """Check one opening tag."""
        if tag not in HTML_TAGS or any(name not in HTML_TAGS[tag] for name, _ in attrs):
            reject()
        if tag == "meta" and any(
            name == "content"
            and value
            and ("url" in value.lower() or "refresh" in value.lower())
            for name, value in attrs
        ):
            reject()
        if tag == "style":
            self.inside_style = True
            self.styles += 1

    def handle_startendtag(self, tag, attrs):
        """Check one self-closing tag."""
        self.handle_starttag(tag, attrs)
        if tag == "style":
            self.inside_style = False

    def handle_endtag(self, tag):
        """Leave a style block."""
        if tag not in HTML_TAGS:
            reject()
        if tag == "style":
            self.inside_style = False

    def handle_data(self, data):
        """Allow only the fixed stylesheet inside style."""
        if self.inside_style and data.strip() != self.style.strip():
            reject()

    def handle_comment(self, data):
        """Refuse comments (conditional comments can carry markup)."""
        reject()

    def handle_pi(self, data):
        """Refuse processing instructions."""
        reject()

    def unknown_decl(self, data):
        """Refuse CDATA and other declarations."""
        reject()


def verify_html_output(data, style):
    """Require HTML built only from allowlisted tags and attributes, with one fixed stylesheet."""
    value = decode_text(data)
    if not value.startswith("<!DOCTYPE html>"):
        reject()
    parser = AllowlistParser(style)
    parser.feed(value[len("<!DOCTYPE html>") :])
    parser.close()
    if parser.styles > 1:
        reject()
    return dict(bytes=len(data))


SVG_NS = "http://www.w3.org/2000/svg"
SVG_TAGS = {
    "svg": {"width", "height", "viewBox", "role", "aria-label"},
    "title": set(),
    "rect": {"x", "y", "width", "height", "rx", "fill", "stroke", "stroke-width"},
    "circle": {"cx", "cy", "r", "fill", "stroke", "stroke-width"},
    "ellipse": {"cx", "cy", "rx", "ry", "fill", "stroke", "stroke-width"},
    "line": {"x1", "y1", "x2", "y2", "fill", "stroke", "stroke-width"},
    "polyline": {"points", "fill", "stroke", "stroke-width"},
    "polygon": {"points", "fill", "stroke", "stroke-width"},
    "text": {
        "x",
        "y",
        "font-size",
        "text-anchor",
        "font-family",
        "fill",
        "stroke",
        "stroke-width",
    },
}


def verify_svg_output(data):
    """Require SVG built only from allowlisted elements and attributes, with no links or styles."""
    value = decode_text(data)
    root = parse_xml(value.encode("utf-8"))
    if root.tag != f"{{{SVG_NS}}}svg":
        reject()
    for node in root.iter():
        if not isinstance(node.tag, str) or not node.tag.startswith(f"{{{SVG_NS}}}"):
            reject()
        name = local_name(node.tag)
        if name not in SVG_TAGS or any(
            attribute.startswith("{") or attribute not in SVG_TAGS[name]
            for attribute in node.attrib
        ):
            reject()
        if name not in ("text", "title") and (node.text or "").strip():
            reject()
    return dict(bytes=len(data))
