"""Read DOCX body structure and rewrite selected plain runs while preserving package parts."""

import io
import logging
import uuid
import zipfile
from datetime import datetime, timezone
from itertools import takewhile

from lxml import etree

from src.application.services.docx_contract import (
    DOCX_VERSION,
    LINK_STYLES,
    MAX_OUTPUT_BYTES,
    validate_plan,
    validate_view,
)
from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure import office_hidden
from src.infrastructure.file_verifier import MAX_XML_BYTES
from src.infrastructure.ooxml_tree import parse_verified_xml, picture_count

logger = logging.getLogger(__name__)
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
W14 = "{http://schemas.microsoft.com/office/word/2010/wordml}"
OFF = ("0", "false", "off")


def hidden_fallback(node):
    """True for an mc:Fallback whose sibling mc:Choice already holds text (a repeated copy).

    A Fallback beside a text-free Choice (an emoji symbol, a picture) is the only readable
    form of that content and stays visible.
    """
    parent = node.getparent()
    return (
        node.tag == MC + "Fallback"
        and parent is not None
        and any(
            choice.find(".//" + W + "t") is not None
            for choice in parent.findall(MC + "Choice")
        )
    )


def twinned_choice(node):
    """True for an mc:Choice whose mc:Fallback repeats text for older readers."""
    holder = node.getparent()
    return (
        node.tag == MC + "Choice"
        and holder is not None
        and any(
            fallback.find(".//" + W + "t") is not None
            for fallback in holder.findall(MC + "Fallback")
        )
    )


def alternates(root):
    """The repeated mc:Fallback copies and the mc:Choice parts they repeat, under root.

    Computed once per document (each subtree is scanned once), so per-paragraph checks
    stay linear however large an alternate-content block is.
    """
    hidden = {node for node in root.iter(MC + "Fallback") if hidden_fallback(node)}
    twinned = {node for node in root.iter(MC + "Choice") if twinned_choice(node)}
    return hidden, twinned


def in_hidden_fallback(node, hidden=None):
    """True when the node lies inside a repeated mc:Fallback copy."""
    if hidden is None:
        return any(hidden_fallback(parent) for parent in node.iterancestors())
    return any(parent in hidden for parent in node.iterancestors())


def has_fallback_twin(node, twinned=None):
    """True for content inside an mc:Choice whose mc:Fallback repeats text for older readers.

    Editing only the Choice copy would leave the old text in the Fallback, which other
    readers still show, so such paragraphs are never edited.
    """
    if twinned is None:
        return any(twinned_choice(parent) for parent in node.iterancestors())
    return any(parent in twinned for parent in node.iterancestors())


def nested(item, node, hidden):
    """True when item is inside a text box or a repeated Fallback below node.

    A text box's paragraphs are body paragraphs of their own, and a repeated Fallback copies
    the Choice: neither belongs to the text of an enclosing paragraph.
    """
    return any(
        parent.tag == W + "txbxContent" or parent in hidden
        for parent in takewhile(lambda parent: parent is not node, item.iterancestors())
    )


def grid_value(node, path, low):
    """A grid count attribute clamped to [low, 10000]; a malformed value reads as low."""
    raw = value(node, path)
    try:
        number = int(raw) if raw is not None else low
    except ValueError:
        number = low
    return min(max(number, low), 10000)


XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
REVISION_AUTHOR = "Aevra"


def parse_xml(data):
    """Parse preverified XML; a part past the worker memory is a reader limit."""
    return parse_verified_xml(data, "docx_limits_exceeded")


def value(node, path):
    """Read an optional WordprocessingML value attribute without resolving style inheritance."""
    item = node.find(path)
    return None if item is None else item.get(W + "val")


def text_of(node, hidden=None, skip=None):
    """Read effective native text, excluding deleted revisions and retaining inserted text.

    Text boxes and repeated alternate-content fallbacks inside the node are left out.
    ``hidden`` is the document's set of repeated Fallback copies (``alternates``); ``skip``
    is a set of runs whose text is left out (the hidden runs of a marked read).
    """
    if hidden is None:
        hidden = {item for item in node.iter(MC + "Fallback") if hidden_fallback(item)}
    parts = []
    for item in node.iter():
        if item.tag == W + "del":
            continue
        if any(parent.tag == W + "del" for parent in item.iterancestors()):
            continue
        if item.tag in (W + "t", W + "delText", W + "tab", W + "br") and nested(
            item, node, hidden
        ):
            continue
        if (
            skip
            and item.tag in (W + "t", W + "delText", W + "tab", W + "br")
            and next(item.iterancestors(W + "r"), None) in skip
        ):
            continue
        if item.tag in (W + "t", W + "delText"):
            parts.append(item.text or "")
        elif item.tag == W + "tab":
            parts.append("\t")
        elif item.tag == W + "br":
            parts.append("\n")
    return "".join(parts)


def effective_runs(paragraph):
    """Return direct, linked and inserted runs, excluding deleted revision content."""
    runs = []
    for child in paragraph:
        if child.tag == W + "r":
            runs.append(child)
        elif child.tag == W + "ins":
            runs.extend(child.findall(W + "r"))
        elif child.tag == W + "hyperlink":
            runs.extend(effective_runs(child))
    return runs


def in_link(run):
    """True for a run whose text is the text of a link."""
    return any(node.tag == W + "hyperlink" for node in run.iterancestors())


def direct_flag(run, name):
    """Keep tri-state direct formatting so absence never falsely means inherited false."""
    node = run.find(W + "rPr/" + W + name)
    return (
        None
        if node is None
        else node.get(W + "val", "true") not in ("0", "false", "off")
    )


# Marks Word leaves in ordinary text; a change of the text beside them is safe.
PLAIN_MARKS = (W + "proofErr", W + "bookmarkStart", W + "bookmarkEnd")


def editable(paragraph, sets=None):
    """Refuse mutation when a paragraph contains structures beyond plain and linked runs.

    A repeated Fallback copy, or a Choice paragraph whose Fallback repeats it, is never
    edited: the two copies would disagree.
    """
    hidden, twinned = sets if sets is not None else (None, None)
    if in_hidden_fallback(paragraph, hidden) or has_fallback_twin(paragraph, twinned):
        return False
    runs = effective_runs(paragraph)
    return (
        bool(runs)
        and all(
            child.tag in (W + "pPr", W + "r", W + "hyperlink", *PLAIN_MARKS)
            for child in paragraph
        )
        and all(
            child.tag in (W + "r", *PLAIN_MARKS)
            for link in paragraph.findall(W + "hyperlink")
            for child in link
        )
        and all(
            child.tag
            in (W + "rPr", W + "t", W + "tab", W + "br", W + "lastRenderedPageBreak")
            for run in runs
            for child in run
        )
        and not any(
            node.tag in (W + "rPrChange", W + "pPrChange", W + "ins", W + "del")
            for node in paragraph.iter()
        )
        and all(
            node.get(W + "type", "textWrapping") == "textWrapping"
            for node in paragraph.iter(W + "br")
        )
    )


class DocxStyles:
    """Run properties through the character, paragraph and document-default style chains.

    Only what the hidden-content detector reads; numbering, table styles and themes are not
    resolved (ADR-222 §12.13 names these holes).
    """

    def __init__(self, package):
        self.styles, self.default_paragraph, self.defaults = {}, None, None
        if "word/styles.xml" not in package.namelist():
            return
        root = parse_xml(package.read("word/styles.xml"))
        for node in root.findall(W + "style"):
            identifier = node.get(W + "styleId")
            if identifier:
                self.styles.setdefault(identifier, node)
            if (
                node.get(W + "type") == "paragraph"
                and node.get(W + "default") in ("1", "true", "on")
                and self.default_paragraph is None
            ):
                self.default_paragraph = identifier
        self.defaults = root.find(W + "docDefaults/" + W + "rPrDefault/" + W + "rPr")

    def chain(self, identifier, path):
        """The ``path`` elements of a style and the styles it is based on, nearest first."""
        seen = set()
        while identifier and identifier not in seen and len(seen) < 32:
            seen.add(identifier)
            node = self.styles.get(identifier)
            if node is None:
                return
            item = node.find(path)
            if item is not None:
                yield item
            identifier = value(node, W + "basedOn")

    def run_properties(self, run, paragraph):
        """Every rPr that applies to a run, nearest first."""
        direct = run.find(W + "rPr")
        if direct is not None:
            yield direct
        yield from self.chain(value(run, W + "rPr/" + W + "rStyle"), W + "rPr")
        style = value(paragraph, W + "pPr/" + W + "pStyle")
        yield from self.chain(style or self.default_paragraph, W + "rPr")
        if self.defaults is not None:
            yield self.defaults

    def paragraph_shading(self, paragraph):
        """The paragraph's own or styled w:shd, or None."""
        direct = paragraph.find(W + "pPr/" + W + "shd")
        if direct is not None:
            return direct
        style = value(paragraph, W + "pPr/" + W + "pStyle")
        for properties in self.chain(style or self.default_paragraph, W + "pPr"):
            item = properties.find(W + "shd")
            if item is not None:
                return item
        return None


def shading_color(node):
    """The colour a w:shd paints: its fill, or its pattern colour when solid; None for none."""
    if node is None or node.get(W + "val") == "nil":
        return None
    if node.get(W + "val") == "solid":
        return office_hidden.hex_color(node.get(W + "color")) or "000000"
    return office_hidden.hex_color(node.get(W + "fill"))


def effective_background(properties, paragraph, styles, page):
    """The run's background: run shading, highlight, paragraph or cell shading, page, white."""

    def first(name):
        for item in properties:
            node = item.find(W + name)
            if node is not None:
                return node
        return None

    highlight = first("highlight")
    cell = next(paragraph.iterancestors(W + "tc"), None)
    for color in (
        shading_color(first("shd")),
        None
        if highlight is None
        else office_hidden.HIGHLIGHTS.get(highlight.get(W + "val")),
        shading_color(styles.paragraph_shading(paragraph)),
        None if cell is None else shading_color(cell.find(W + "tcPr/" + W + "shd")),
        page,
    ):
        if color is not None:
            return color
    return office_hidden.DEFAULT_BACKGROUND


def number(node, name):
    """An integer attribute (a trailing % allowed), or None when absent or malformed."""
    raw = None if node is None else node.get(W + name)
    try:
        return int(raw.rstrip("%")) if raw is not None else None
    except ValueError:
        return None


def run_hidden(run, paragraph, styles, page=None):
    """Why a reader does not see a run: vanish, low_contrast, tiny, or None (ADR-222 §12.6).

    vanish/specVanish directly or through the style chain; a text colour (or w14 fill)
    with contrast under 1.5 against the effective background; a w14 fill at least 90%
    transparent; a horizontal scale of at most 20%; a size of at most 8 half-points.
    """
    properties = list(styles.run_properties(run, paragraph))

    def first(name, namespace=W):
        for item in properties:
            node = item.find(namespace + name)
            if node is not None:
                return node
        return None

    for name in ("vanish", "specVanish"):
        node = first(name)
        if node is not None and node.get(W + "val", "true") not in OFF:
            return "vanish"
    fill = first("textFill", W14)
    color = None
    if fill is not None:
        for alpha in fill.iter(W14 + "alpha"):
            try:
                transparent = int(alpha.get(W14 + "val", "0")) / 1000
            except ValueError:
                continue
            if transparent >= office_hidden.ALPHA_HIDDEN_PERCENT:
                return "low_contrast"
        solid = fill.find(W14 + "solidFill/" + W14 + "srgbClr")
        if solid is not None:
            color = solid.get(W14 + "val")
    if color is None:
        node = first("color")
        color = None if node is None else node.get(W + "val")
    if office_hidden.low_contrast(
        color, effective_background(properties, paragraph, styles, page)
    ):
        return "low_contrast"
    scale = number(first("w"), "val")
    if scale is not None and scale <= office_hidden.SCALE_MAX_PERCENT:
        return "tiny"
    size = number(first("sz"), "val")
    if size is not None and size <= office_hidden.SIZE_MAX_HALF_POINTS:
        return "tiny"
    return None


def page_background(root):
    """The document background colour (w:background), or None."""
    node = root.find(W + "background")
    return None if node is None else office_hidden.hex_color(node.get(W + "color"))


def own_runs(node, fallbacks):
    """The runs of one paragraph, in order: not in a text box, Fallback copy or deletion."""
    return [
        run
        for run in node.iter(W + "r")
        if not nested(run, node, fallbacks)
        and not any(
            parent.tag == W + "del"
            for parent in takewhile(
                lambda parent: parent is not node, run.iterancestors()
            )
        )
    ]


def hidden_segments(runs, found, fallbacks):
    """Consecutive hidden runs joined into ``{"kind", "text"}`` segments (first run's kind)."""
    segments, current = [], None
    for run in runs:
        text = text_of(run, fallbacks)
        if run in found:
            if current is None:
                current = {"kind": found[run], "text": ""}
                segments.append(current)
            current["text"] += text
        elif text:
            current = None
    return [segment for segment in segments if segment["text"].strip()]


def inspect_document(package, root, mark_hidden=False):
    """Map body paragraphs, runs, tables, merges and style references into bounded structured text.

    With ``mark_hidden`` (ADR-222 §12.6, reads a model sees) a paragraph's ``text`` keeps
    only what a reader sees, its hidden text goes to ``hidden`` segments and every run says
    whether it is hidden; without it the view has no ``hidden`` key at all. Such a read also
    says how many pictures the body shows (``pictures``).
    """
    body = root.find(W + "body")
    if body is None:
        raise StoragePolicyError("invalid_docx_content", 415)
    nodes = list(body.iter(W + "p"))
    if len(nodes) > 10000 or sum(len(effective_runs(node)) for node in nodes) > 20000:
        raise StoragePolicyError("docx_limits_exceeded", 413)
    paragraphs = []
    sets = alternates(body)
    ids = {node: number for number, node in enumerate(nodes, 1)}
    styles = DocxStyles(package) if mark_hidden else None
    page = page_background(root) if mark_hidden else None
    for number, node in enumerate(nodes, 1):
        # A paragraph inside a repeated mc:Fallback keeps its number (edit plans address
        # paragraphs by position) but shows no text or runs and is never edited.
        fallback = in_hidden_fallback(node, sets[0])
        found, ordered = {}, ()
        if mark_hidden and not fallback:
            ordered = own_runs(node, sets[0])
            for run in ordered:
                kind = run_hidden(run, node, styles, page)
                if kind is not None:
                    found[run] = kind
        runs = [
            {
                "run_index": index,
                "text": text_of(run, sets[0]),
                "style_id": value(run, W + "rPr/" + W + "rStyle"),
                "bold": direct_flag(run, "b"),
                "italic": direct_flag(run, "i"),
                "underline": value(run, W + "rPr/" + W + "u"),
                **({"hidden": found.get(run)} if mark_hidden else {}),
                **({"link": True} if in_link(run) else {}),
            }
            for index, run in enumerate(effective_runs(node), 1)
            if not fallback
        ]
        paragraph = {
            "paragraph_id": number,
            "text": "" if fallback else text_of(node, sets[0], set(found)),
            "style_id": value(node, W + "pPr/" + W + "pStyle"),
            "editable": editable(node, sets),
            "runs": runs,
        }
        if mark_hidden:
            paragraph["hidden"] = hidden_segments(ordered, found, sets[0])
        paragraphs.append(paragraph)
    tables = []
    # A table inside a repeated Fallback copy is the same table again.
    visible = [
        table
        for table in body.iter(W + "tbl")
        if not in_hidden_fallback(table, sets[0])
    ]
    for number, table in enumerate(visible, 1):
        cells = []
        for row_number, row in enumerate(table.findall(W + "tr"), 1):
            # Grid columns skipped before the row's first cell (w:gridBefore).
            before = grid_value(row, W + "trPr/" + W + "gridBefore", 0)
            for column, cell in enumerate(row.findall(W + "tc"), 1):
                merge = cell.find(W + "tcPr/" + W + "vMerge")
                cells.append(
                    {
                        "row": row_number,
                        "column": column,
                        "paragraph_ids": [ids[p] for p in cell.iter(W + "p")],
                        "grid_span": grid_value(cell, W + "tcPr/" + W + "gridSpan", 1),
                        "grid_before": before if column == 1 else 0,
                        "vertical_merge": None
                        if merge is None
                        else merge.get(W + "val", "continue"),
                    }
                )
        tables.append(
            {
                "table_id": number,
                "style_id": value(table, W + "tblPr/" + W + "tblStyle"),
                "cells": cells,
            }
        )
    styles = []
    if "word/styles.xml" in package.namelist():
        for node in parse_xml(package.read("word/styles.xml")).findall(W + "style"):
            styles.append(
                {
                    "style_id": node.get(W + "styleId", ""),
                    "kind": node.get(W + "type"),
                    "name": value(node, W + "name"),
                    "based_on": value(node, W + "basedOn"),
                }
            )
    if len(styles) > 1000 or sum(len(table["cells"]) for table in tables) > 10000:
        raise StoragePolicyError("docx_limits_exceeded", 413)
    result = validate_view(
        {
            "processor": DOCX_VERSION,
            "paragraphs": paragraphs,
            "tables": tables,
            "styles": styles,
            **(
                {
                    "pictures": picture_count(
                        package, ["word/document.xml"], "docx_limits_exceeded"
                    )
                }
                if mark_hidden
                else {}
            ),
        }
    )
    logger.info(
        "docx_content_inspected paragraphs=%d tables=%d", len(paragraphs), len(tables)
    )
    return result


def replace_run(run, text):
    """Replace text tokens only, retaining original run properties and Unicode whitespace."""
    for child in list(run):
        if child.tag != W + "rPr":
            run.remove(child)
    buffer = []
    for character in text + "\0":
        if character in ("\t", "\n", "\0"):
            if buffer:
                node = etree.SubElement(run, W + "t")
                node.set(XML_SPACE, "preserve")
                node.text = "".join(buffer)
                buffer.clear()
            if character != "\0":
                etree.SubElement(run, W + ("tab" if character == "\t" else "br"))
        else:
            buffer.append(character)


def revision_attrs():
    """Return deterministic, auditable Word revision metadata for this output."""
    return {
        W + "id": str(uuid.uuid4().int % 2147483647),
        W + "author": REVISION_AUTHOR,
        W + "date": datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z"),
    }


def revision_run(run, text, tag):
    """Clone direct formatting into an insertion/deletion revision containing replacement text."""
    revision = etree.Element(W + tag, nsmap=run.nsmap)
    revision.attrib.update(revision_attrs())
    replacement = etree.SubElement(revision, W + "r")
    properties = run.find(W + "rPr")
    if properties is not None:
        replacement.append(etree.fromstring(etree.tostring(properties)))
    buffer = []
    for character in text + "\0":
        if character in ("\t", "\n", "\0"):
            if buffer:
                node = etree.SubElement(
                    replacement, W + "delText" if tag == "del" else W + "t"
                )
                node.set(XML_SPACE, "preserve")
                node.text = "".join(buffer)
                buffer.clear()
            if character != "\0":
                etree.SubElement(
                    replacement,
                    W
                    + (
                        "delText"
                        if tag == "del"
                        else "tab"
                        if character == "\t"
                        else "br"
                    ),
                )
        else:
            buffer.append(character)
    return revision


def rewrite_tracked_run(run, text):
    """Replace a run with adjacent deletion and insertion revisions while preserving its formatting."""
    parent = run.getparent()
    position = parent.index(run)
    old = text_of(run)
    parent.remove(run)
    if old:
        parent.insert(position, revision_run(run, old, "del"))
        position += 1
    if text:
        parent.insert(position, revision_run(run, text, "ins"))


def diff_document(before, after):
    """Return a bounded semantic diff of two inspected DOCX views without exposing package bytes."""
    if len(before["paragraphs"]) != len(after["paragraphs"]):
        raise StoragePolicyError("unsupported_docx_edit", 422)
    changes = []
    for old, new in zip(before["paragraphs"], after["paragraphs"]):
        if old["paragraph_id"] != new["paragraph_id"]:
            raise StoragePolicyError("unsupported_docx_edit", 422)
        if old["text"] != new["text"]:
            changes.append(
                {
                    "paragraph_id": old["paragraph_id"],
                    "before": old["text"],
                    "after": new["text"],
                }
            )
    if len(changes) > 100:
        raise StoragePolicyError("docx_limits_exceeded", 413)
    return {"paragraphs": changes, "count": len(changes)}


def run_beside(paragraph, runs, after):
    """Add an empty run before or after the link at one end of a paragraph, or return None.

    It keeps the format of the link's text without the look of a link.
    """
    neighbour = runs[-1 if after else 0]
    if not in_link(neighbour):
        return None
    link = neighbour
    while link.getparent() is not paragraph:
        link = link.getparent()
    run = etree.Element(W + "r", nsmap=neighbour.nsmap)
    properties = neighbour.find(W + "rPr")
    if properties is not None:
        run.append(etree.fromstring(etree.tostring(properties)))
        style = run.find(W + "rPr/" + W + "rStyle")
        if style is not None and style.get(W + "val") in LINK_STYLES:
            style.getparent().remove(style)
    (link.addnext if after else link.addprevious)(run)
    return run


def rewrite_document(package, root, payload, max_bytes=MAX_OUTPUT_BYTES):
    """Change only requested supported runs and preserve every unrelated decompressed ZIP member."""
    plan = validate_plan(payload)
    if any(name.lower().startswith("_xmlsignatures/") for name in package.namelist()):
        raise StoragePolicyError("unsupported_docx_edit", 422)
    paragraphs = list(root.find(W + "body").iter(W + "p"))
    sets = alternates(root.find(W + "body"))
    # The runs before any change: a new or removed run may not move the others' numbers.
    found = {}
    for edit in plan.edits:
        if edit.paragraph_id > len(paragraphs):
            raise StoragePolicyError("docx_edit_not_found", 422)
        paragraph = paragraphs[edit.paragraph_id - 1]
        if edit.paragraph_id not in found:
            if not editable(paragraph, sets):
                raise StoragePolicyError("unsupported_docx_edit", 422)
            found[edit.paragraph_id] = effective_runs(paragraph)
        runs = found[edit.paragraph_id]
        if 1 <= edit.run_index <= len(runs):
            run = runs[edit.run_index - 1]
        elif edit.run_index in (0, len(runs) + 1):
            run = run_beside(paragraph, runs, after=edit.run_index > 0)
        else:
            run = None
        if run is None:
            raise StoragePolicyError("docx_edit_not_found", 422)
        if plan.tracked_changes:
            rewrite_tracked_run(run, edit.text)
        else:
            replace_run(run, edit.text)
    inspect_document(package, root)
    xml = etree.tostring(root, encoding="UTF-8", xml_declaration=True, standalone=True)
    if len(xml) > MAX_XML_BYTES:
        raise StoragePolicyError("docx_limits_exceeded", 413)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", allowZip64=False) as target:
        target.comment = package.comment
        for info in package.infolist():
            target.writestr(
                info,
                xml
                if info.filename == "word/document.xml"
                else package.read(info.filename),
            )
    data = output.getvalue()
    if len(data) > max_bytes:
        raise StoragePolicyError("docx_limits_exceeded", 413)
    logger.info(
        "docx_content_rewritten edits=%d output_bytes=%d", len(plan.edits), len(data)
    )
    return data
