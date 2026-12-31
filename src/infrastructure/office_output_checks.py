"""Check generated or converted outputs before they leave the creation sandbox (ADR-202 D9).

Office packages: no macros, ActiveX, embeddings, external relationships, external links,
data connections or ``altChunk``; Word fields only from a fixed list; every workbook formula
passes the plan contract's allowlist. A copy of a user's file may also keep the links, chart
data, fields and formulas that file already had (``office_source_parts``, ADR-202 D13). PDFs:
no actions, scripts, forms, attachments or links.
Text: UTF-8 without control characters, and HTML/SVG only from fixed tag and attribute lists.
"""

import bisect
import csv
import html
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
from src.infrastructure.office_reading import (
    CHART_DATA,
    CHART_ROOTS,
    HYPERLINK_TYPES,
    PACKAGE_TYPES,
    link_target,
)
from src.infrastructure.office_source_parts import (
    ADDED_SLIDES,
    KEPT_ELEMENTS,
    NOTHING,
    chart_books,
    digest,
    field_kept,
    field_key,
    formula_kept,
    formula_key,
)

LOGGER = logging.getLogger(__name__)
MAX_PARTS = 1024
XML_PARTS = (".xml", ".rels")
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
CORE_PROPERTIES = "application/vnd.openxmlformats-package.core-properties+xml"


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


def read_package(data, *, chart_data=False):
    """Read a bounded ZIP package into {name: bytes}, refusing unsafe or duplicate members.

    ``chart_data`` lets a workbook in the chart data folder through; the caller checks it.
    """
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
                # Every check below finds a part by its lower-case ending.
                if key.endswith(XML_PARTS) and not name.endswith(XML_PARTS):
                    reject()
                if any(word in key for word in FORBIDDEN_MEMBERS) and not (
                    chart_data and CHART_DATA.fullmatch(name)
                ):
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


def chart_part(name, parts):
    """True when a relationships part belongs to a chart of the package."""
    folder, base = posixpath.split(name)
    owner = posixpath.join(posixpath.dirname(folder), base.removesuffix(".rels"))
    return owner in parts and parse_xml(parts[owner]).tag in CHART_ROOTS


def check_package(parts, main, main_type, *, absolute=False, source=NOTHING):
    """Check content types, the main part and every relationship of an OOXML package.

    ``absolute`` accepts internal targets written from the package root ("/xl/styles.xml",
    as openpyxl writes them) for files the host only verifies and never rewrites; they must
    still name a part of the package. ``source``: what the user's own file holds; its
    hyperlinks and the unchanged workbooks behind its charts pass, nothing else of that kind.
    """
    # A copy that gained a link or chart data is told so; a new file was refused before this.
    gained = "output_rejected" if source is NOTHING else "output_active_content"
    workbooks = {name for name in parts if CHART_DATA.fullmatch(name)}
    if any(digest(parts[name]) not in source.workbooks for name in workbooks):
        reject(gained)
    reached = set()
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
    check_part_names(parts, types)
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
            mode = relationship.attrib.get("TargetMode", "Internal")
            if (
                relationship.attrib.get("Type") in HYPERLINK_TYPES
                and target in source.links
                and (mode == "External" or (mode == "Internal" and target[:1] == "#"))
            ):
                continue
            if mode != "Internal":
                reject(gained)
            if relationship.attrib.get("Type") in PACKAGE_TYPES and chart_part(
                name, parts
            ):
                reached.add(target_part(name, target))
                if reached <= workbooks:
                    continue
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
    if officedocument != 1 or reached != workbooks:
        reject()
    return documents


def check_part_names(parts, types):
    """Refuse an XML part whose name hides it from the checks, which read by the ending.

    A picture may be XML too (SVG), and a .NET program names the file properties .psmdcp;
    no Office program reads content from a part of either type.
    """
    declared = {
        (row.attrib.get("PartName") or "." + row.attrib.get("Extension", ""))
        .lstrip("/")
        .casefold(): row.attrib.get("ContentType", "").strip().lower()
        for row in types
    }
    for name in parts:
        key = name.casefold()
        kind = declared.get(key) or declared.get("." + key.rsplit(".", 1)[-1], "")
        kind = kind.partition(";")[0].strip()
        if (
            kind.endswith("xml")
            and not kind.startswith("image/")
            and kind != CORE_PROPERTIES
            and not name.endswith(XML_PARTS)
        ):
            reject()


def target_part(name, target):
    """The package part an internal target of the relationships part ``name`` names."""
    if target.startswith("/"):
        return target[1:]
    return posixpath.normpath(posixpath.join(relationship_base(name), target))


def field_instructions(root):
    """The instruction of every Word field, joined where runs split it; refuse a broken field.

    Complex fields nest, so each open field keeps its own instruction buffer on a stack and is
    read at its own separate (or at its end when it has none).
    """
    stack, found = [], []
    for node in root.iter():
        name = local_name(node.tag)
        if name == "fldSimple":
            found.append(node.attrib.get(f"{{{W_NS}}}instr") or "")
        elif name == "fldChar":
            state = node.attrib.get(f"{{{W_NS}}}fldCharType")
            if state == "begin":
                stack.append(dict(instruction=[], read=False))
            elif state in ("separate", "end"):
                if not stack:
                    reject()
                field = stack[-1]
                if not field["read"]:
                    found.append("".join(field["instruction"]))
                    field["read"] = True
                if state == "end":
                    stack.pop()
            else:
                reject()
        elif name == "instrText":
            if not stack or stack[-1]["read"]:
                reject()
            stack[-1]["instruction"].append(node.text or "")
    if stack:
        reject()
    return found


def check_fields(root, source=NOTHING):
    """Allow Word fields only from FIELD_WORDS or as the user's own file has them."""
    for instruction in field_instructions(root):
        words = instruction.split()
        if words and words[0].upper() in FIELD_WORDS:
            continue
        if not field_kept(instruction) or field_key(instruction) not in source.fields:
            reject()


def content_parts(parts, folder, namespace, source=NOTHING):
    """(name, root) of the parts in the main folder, or anywhere else with its elements.

    A chart that names another workbook is refused, unless the user's own file has it.
    """
    for name, raw in parts.items():
        if name.endswith(".xml"):
            root = parse_xml(raw)
            if chart_books(root) - source.chart_books:
                reject()
            if name.startswith(folder) or root.tag.startswith(f"{{{namespace}}}"):
                yield name, root


def element_kept(node, source):
    """True for a link, media or font element the user's own file already uses."""
    name = local_name(node.tag)
    return (
        name in KEPT_ELEMENTS
        and name in source.elements
        and node.attrib.get("action", "") in source.actions
    )


def verify_docx_output(data, *, absolute=False, source=NOTHING):
    """Verify one DOCX: package rules, no active or external Word content, allowed fields only."""
    parts = read_package(data, chart_data=True)
    check_package(
        parts, "word/document.xml", WORD_TYPE, absolute=absolute, source=source
    )
    paragraphs = 0
    for name, root in content_parts(parts, "word/", W_NS, source):
        for node in root.iter():
            if local_name(node.tag) in WORD_FORBIDDEN and not element_kept(
                node, source
            ):
                reject()
            if name == "word/document.xml" and local_name(node.tag) == "p":
                paragraphs += 1
        check_fields(root, source)
    LOGGER.info("office_output_docx_checked parts=%d", len(parts))
    return dict(parts=len(parts), paragraphs=paragraphs)


def check_sheet_formula(formula, names, source):
    """Accept a formula on the allowlist, or one the user's own file has (its rows may move)."""
    try:
        check_formula("=" + formula, names)
    except OfficePlanError:
        if not formula_kept(formula) or formula_key(formula) not in source.formulas:
            raise


def verify_xlsx_output(data, *, absolute=False, source=NOTHING):
    """Verify one XLSX: package rules, no links or connections, every formula on the allowlist."""
    parts = read_package(data, chart_data=True)
    documents = check_package(
        parts, "xl/workbook.xml", SHEET_TYPE, absolute=absolute, source=source
    )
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
            check_sheet_formula((node.text or "").strip(), names, source)
            formulas += 1
        for name, root in content_parts(parts, "xl/", S_NS, source):
            for node in root.iter():
                element = local_name(node.tag)
                if element == "oleObjects":
                    reject()
                if element == "externalData" and not element_kept(node, source):
                    reject()
                if element == "hyperlinks" and not (source.links or source.places):
                    reject()
                if element == "hyperlink" and (
                    node.attrib.get("location", "") not in source.places
                ):
                    reject()
                if element in FORMULA_ELEMENTS and local_name(root.tag) in (
                    "worksheet",
                    "chartsheet",
                ):
                    body = (node.text or "").strip()
                    if body:
                        check_sheet_formula(body, names, source)
                        formulas += 1
    except OfficePlanError:
        reject("output_formula_refused")
    LOGGER.info(
        "office_output_xlsx_checked sheets=%d formulas=%d", len(names), formulas
    )
    return dict(parts=len(parts), sheets=len(names), formulas=formulas)


def verify_pptx_output(data, *, absolute=False, source=NOTHING):
    """Verify one PPTX: plain presentation type, no macros, OLE, media, actions or external links.

    Returns the slide count; more than MAX_PPTX_SLIDES slides is refused as over the limits,
    or more than an edit adds to a user's longer deck.
    """
    parts = read_package(data, chart_data=True)
    check_package(
        parts,
        "ppt/presentation.xml",
        PRESENTATION_TYPE,
        absolute=absolute,
        source=source,
    )
    presentation = parse_xml(parts["ppt/presentation.xml"])
    if presentation.tag != f"{{{P_NS}}}presentation":
        reject()
    slides = sum(1 for _ in presentation.iter(f"{{{P_NS}}}sldId"))
    if slides > max(MAX_PPTX_SLIDES, source.slides + ADDED_SLIDES):
        reject("output_limits_exceeded")
    for _, root in content_parts(parts, "ppt/", P_NS, source):
        for node in root.iter():
            if local_name(node.tag) in SLIDE_FORBIDDEN and not element_kept(
                node, source
            ):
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


def link_action(value):
    """True for a PDF action that only names the address a hyperlink may keep."""
    target = value.get("/URI")
    if hasattr(target, "get_object"):
        target = target.get_object()
    return (
        pdf_name(value.get("/S")) == "/URI"
        and isinstance(target, str)
        and link_target(target)
        and not (PDF_FORBIDDEN - {"/URI"}).intersection(value)
    )


def check_pdf_actions(value, links=False):
    """Refuse any action under /A, /PA or /Next that is not a GoTo inside the document.

    With ``links`` an action that only names a hyperlink's address passes too.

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
            if isinstance(item, dict) and links and link_action(item):
                continue
            if not isinstance(item, dict) or pdf_name(item.get("/S")) != "/GoTo":
                reject()


def verify_pdf_output(data, links=False):
    """Verify one PDF: unencrypted, bounded pages, no actions, scripts, forms, files or links.

    ``links`` keeps the hyperlinks of an Office file converted to PDF (ADR-202 D13).
    """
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
                if not (links and link_action(value)):
                    if PDF_FORBIDDEN.intersection(value):
                        reject()
                    if pdf_name(value.get("/S")) in PDF_FORBIDDEN_ACTIONS:
                        reject()
                if pdf_name(value.get("/Subtype")) in PDF_FORBIDDEN_SUBTYPES:
                    reject()
                check_pdf_actions(value, links)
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


def decode_text(data, known=""):
    """Decode bounded UTF-8 text with no control characters but tab, line breaks and ``known``."""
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
    control = {character for character in set(value) if ord(character) < 32}
    if control - set("\t\n\r") - (set(known) - {"\0"}):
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
    if csv_formulas(value):
        reject()
    return dict(rows=len(rows))


# What a formula needs to leave its sheet or to run something: text, another file or sheet, DDE.
FORMULA_REACH = re.compile(r"[\"'|!\[\]{}\\]|//|\S@")
FORMULA_CALL = re.compile(r"([A-Za-z_][\w.]*)\s*\(")
# "- đã nộp" and "+84 912 345 678" are words; a call, DDE or another sheet makes a formula.
SIGNED_FORMULA = re.compile(
    r"(?<!\w)[A-Za-z_][A-Za-z0-9_.]*(?:\(|\s+\([^()]*[\"&])"
    r"|\|[^|]*!|\S!\$?[A-Za-z]{1,3}\$?[0-9]"
)
# Which of these splits a row depends on the region of the spreadsheet that opens the file.
CSV_DELIMITERS = ",;\t"


def formula_text(cell):
    """The formula a spreadsheet reads from one cell, or ""; text after its end is cut off."""
    cell = cell.strip()
    if cell[:1] not in ("=", "+", "-", "@") or numeric(cell) or not cell.strip("=-+"):
        return ""
    if cell[0] != "=" and not SIGNED_FORMULA.search(cell):
        return ""
    depth, quoted = 0, False
    for index, character in enumerate(cell):
        if character == '"':
            quoted = not quoted
        elif quoted:
            continue
        elif character in "({":
            depth += 1
        elif character in ")}":
            depth -= 1
        elif depth <= 0 and character in CSV_DELIMITERS:
            return cell[:index]
    return cell


def csv_formulas(value):
    """The formulas of a CSV or TSV text, however a spreadsheet may split its rows."""
    found = set()
    for delimiter in CSV_DELIMITERS:
        try:
            rows = list(csv.reader(io.StringIO(value, newline=""), delimiter=delimiter))
        except csv.Error:
            rows = [line.split(delimiter) for line in value.splitlines()]
        found |= {formula_text(cell) for row in rows for cell in row}
    return found - {""}


def reaches_out(formula):
    """True for a formula that may read or send outside its sheet, or run something."""
    from src.application.services.office_plan_contract import FORMULA_FUNCTIONS

    return bool(FORMULA_REACH.search(formula[1:])) or any(
        name.upper() not in FORMULA_FUNCTIONS for name in FORMULA_CALL.findall(formula)
    )


# These run or load what follows them, so the whole element is the part to compare.
MARKUP_ELEMENT = re.compile(
    r"<(script|style|iframe|object|embed|svg|math|form|template|noscript)\b", re.I
)
AUTOLINK = re.compile(r"<([a-z][a-z0-9+.-]+:[^\s<>]*)>", re.I)
LINK_TARGET = re.compile(r"(?:\]\(|(?<!\\)\[[^\[\]]*\]:)\s*<?([^\s<>)]*)")
LINK_SCHEME = re.compile(r"([a-z][a-z0-9+.-]*):(?=.)", re.I)
LIST_ITEM = re.compile(r" *(?:[-*+]|[0-9]{1,9}[.)]) {1,4}(?=\S)")


def risky_target(target):
    """True for a link that opens something else than a web page, a mail or a nearby file."""
    target = re.sub(r"[\\\x00-\x20]", "", html.unescape(target))
    scheme = LINK_SCHEME.match(target)
    return bool(scheme) and scheme[1].lower() not in ("http", "https", "mailto")


def markdown_prose(value):
    """The lines of a Markdown text with every line of a code fence left empty.

    A fence inside a list item is indented with the item and ends with it.
    """
    prose, fence, inside, indent = [], None, 0, 0
    for line in MARKDOWN_LINE_END.split(value):
        lead, before = len(line) - len(line.lstrip(" ")), inside
        if line.strip() and lead < inside:
            inside, fence = 0, None if indent else fence
        if fence is None:
            item = LIST_ITEM.match(line)
            if item and lead <= before + 3:
                inside = lead = item.end()
        body = line[min(lead, inside) :]
        if fence is None:
            match = FENCE.match(body)
            if match:
                fence, indent, body = match[1], inside, ""
        else:
            close = FENCE_CLOSE.fullmatch(body)
            if close and close[1][0] == fence[0] and len(close[1]) >= len(fence):
                fence = None
            body = ""
        prose.append(line if body else "")
    return prose


def markdown_risks(value):
    """The raw HTML of a Markdown text and its links that could run something."""
    prose = markdown_prose(value)
    text, found, start, region = "\n".join(prose), set(), 0, []

    def read_region():
        trusted = markdown_region_trusted([line for _, line in region])
        for offset, line in region:
            for place in markdown_unsafe_less_than(line, trusted):
                part = text[offset + place :]
                link = AUTOLINK.match(part)
                if link and not risky_target(link[1]):
                    continue
                element = MARKUP_ELEMENT.match(part)
                closing = f"</{element[1].lower()}" if element else ">"
                end = part.lower().find(closing)
                found.add(" ".join((part if end < 0 else part[:end]).split()))
        region.clear()

    for line in prose:
        if line.strip(" \t"):
            region.append((start, line))
        else:
            read_region()
        start += len(line) + 1
    read_region()
    return found | set(filter(risky_target, LINK_TARGET.findall(text)))


def verify_no_new_risk(data, source, suffix):
    """Require that a copy adds nothing that could run beyond what the user's file holds.

    One HTML tag or formula of that file must not open the door to a new script or to a cell
    that sends the sheet to an address; where it has formulas, a plain one ("=SUM(B2:B9)")
    may be new. Terminal colours and form feeds the file has may stay. Returns the length.
    """
    before = source.decode("utf-8-sig", "replace")
    value = decode_text(data, before)
    if suffix in ("csv", "tsv"):
        known = csv_formulas(before)
        if any(not known or reaches_out(item) for item in csv_formulas(value) - known):
            reject()
    elif suffix in ("md", "markdown") and markdown_risks(value) - markdown_risks(
        before
    ):
        reject()
    return len(value)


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
