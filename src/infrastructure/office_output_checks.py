"""Check generated or converted outputs before they leave the creation sandbox (ADR-202 D9).

Office packages: no macros, ActiveX, embeddings, external relationships, external links,
data connections or ``altChunk``; Word fields only from a fixed list; every workbook formula
passes the plan contract's allowlist. PDFs: no actions, scripts, forms, attachments or links.
Text: UTF-8 without control characters, and HTML/SVG only from fixed tag and attribute lists.
"""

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


def check_package(parts, main, main_type):
    """Check content types, the main part and every relationship of an OOXML package."""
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
            if not target or target.startswith("/") or ":" in target or "\\" in target:
                reject()
            resolved = posixpath.normpath(posixpath.join(base, target))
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


def verify_docx_output(data):
    """Verify one DOCX: package rules, no active or external Word content, allowed fields only."""
    parts = read_package(data)
    check_package(parts, "word/document.xml", WORD_TYPE)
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


def verify_xlsx_output(data):
    """Verify one XLSX: package rules, no links or connections, every formula on the allowlist."""
    parts = read_package(data)
    documents = check_package(parts, "xl/workbook.xml", SHEET_TYPE)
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
}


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


FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
UNESCAPED_REFERENCE = re.compile(r"(?<!\\)\[[^\]]*\]:")


def verify_markdown_output(data):
    """Require Markdown with no raw HTML outside code fences and only http(s) link targets."""
    value = decode_text(data)
    fence = None
    prose = []
    for line in value.split("\n"):
        match = FENCE.match(line)
        if fence is None and match:
            fence = match[1]
            continue
        if fence is not None:
            if line.strip().startswith(
                fence[0] * len(fence)
            ) and not line.strip().strip(fence[0]):
                fence = None
            continue
        prose.append(line)
        if "<" in line:
            reject()
        for target in re.findall(r"\]\(([^)\s]*)", line):
            if not target.lower().startswith(("https://", "http://")):
                reject()
    if fence is not None:
        reject()
    # Link reference definitions (``[x]: target``, the label may span lines) are never written.
    if UNESCAPED_REFERENCE.search("\n".join(prose)):
        reject()
    return dict(lines=value.count("\n") + 1)


INJECTION_START = ("=", "+", "-", "@", "\t", "\r")


def numeric(cell):
    """Report whether a CSV cell is a plain number (so a leading minus is harmless)."""
    return (
        re.fullmatch(r"[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?", cell)
        is not None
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
