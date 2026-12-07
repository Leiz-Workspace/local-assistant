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
    MAX_OUTPUT_BYTES,
    validate_plan,
    validate_view,
)
from src.application.services.file_storage_policy import StoragePolicyError

logger = logging.getLogger(__name__)
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"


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
    """Parse preverified XML without entities, DTD loading, network or huge-tree relaxation."""
    return etree.fromstring(
        data,
        parser=etree.XMLParser(
            resolve_entities=False, load_dtd=False, no_network=True, huge_tree=False
        ),
    )


def value(node, path):
    """Read an optional WordprocessingML value attribute without resolving style inheritance."""
    item = node.find(path)
    return None if item is None else item.get(W + "val")


def text_of(node, hidden=None):
    """Read effective native text, excluding deleted revisions and retaining inserted text.

    Text boxes and repeated alternate-content fallbacks inside the node are left out.
    ``hidden`` is the document's set of repeated Fallback copies (``alternates``).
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
        if item.tag in (W + "t", W + "delText"):
            parts.append(item.text or "")
        elif item.tag == W + "tab":
            parts.append("\t")
        elif item.tag == W + "br":
            parts.append("\n")
    return "".join(parts)


def effective_runs(paragraph):
    """Return direct runs and inserted runs, excluding deleted revision content."""
    runs = []
    for child in paragraph:
        if child.tag == W + "r":
            runs.append(child)
        elif child.tag == W + "ins":
            runs.extend(child.findall(W + "r"))
    return runs


def direct_flag(run, name):
    """Keep tri-state direct formatting so absence never falsely means inherited false."""
    node = run.find(W + "rPr/" + W + name)
    return (
        None
        if node is None
        else node.get(W + "val", "true") not in ("0", "false", "off")
    )


def editable(paragraph, sets=None):
    """Refuse mutation when a paragraph contains structures beyond plain direct runs.

    A repeated Fallback copy, or a Choice paragraph whose Fallback repeats it, is never
    edited: the two copies would disagree.
    """
    hidden, twinned = sets if sets is not None else (None, None)
    if in_hidden_fallback(paragraph, hidden) or has_fallback_twin(paragraph, twinned):
        return False
    return (
        bool(paragraph.findall(W + "r"))
        and all(child.tag in (W + "pPr", W + "r") for child in paragraph)
        and all(
            child.tag in (W + "rPr", W + "t", W + "tab", W + "br")
            for run in paragraph.findall(W + "r")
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


def inspect_document(package, root):
    """Map body paragraphs, runs, tables, merges and style references into bounded structured text."""
    body = root.find(W + "body")
    if body is None:
        raise StoragePolicyError("invalid_docx_content", 415)
    nodes = list(body.iter(W + "p"))
    if len(nodes) > 10000 or sum(len(effective_runs(node)) for node in nodes) > 20000:
        raise StoragePolicyError("docx_limits_exceeded", 413)
    paragraphs = []
    sets = alternates(body)
    ids = {node: number for number, node in enumerate(nodes, 1)}
    for number, node in enumerate(nodes, 1):
        # A paragraph inside a repeated mc:Fallback keeps its number (edit plans address
        # paragraphs by position) but shows no text or runs and is never edited.
        fallback = in_hidden_fallback(node, sets[0])
        runs = [
            {
                "run_index": index,
                "text": text_of(run, sets[0]),
                "style_id": value(run, W + "rPr/" + W + "rStyle"),
                "bold": direct_flag(run, "b"),
                "italic": direct_flag(run, "i"),
                "underline": value(run, W + "rPr/" + W + "u"),
            }
            for index, run in enumerate(effective_runs(node), 1)
            if not fallback
        ]
        paragraphs.append(
            {
                "paragraph_id": number,
                "text": "" if fallback else text_of(node, sets[0]),
                "style_id": value(node, W + "pPr/" + W + "pStyle"),
                "editable": editable(node, sets),
                "runs": runs,
            }
        )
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


def rewrite_document(package, root, payload):
    """Change only requested supported runs and preserve every unrelated decompressed ZIP member."""
    plan = validate_plan(payload)
    if any(name.lower().startswith("_xmlsignatures/") for name in package.namelist()):
        raise StoragePolicyError("unsupported_docx_edit", 422)
    paragraphs = list(root.find(W + "body").iter(W + "p"))
    sets = alternates(root.find(W + "body"))
    validated = set()
    for edit in plan.edits:
        if edit.paragraph_id > len(paragraphs):
            raise StoragePolicyError("docx_edit_not_found", 422)
        paragraph = paragraphs[edit.paragraph_id - 1]
        if edit.paragraph_id not in validated:
            if not editable(paragraph, sets):
                raise StoragePolicyError("unsupported_docx_edit", 422)
            validated.add(edit.paragraph_id)
        runs = effective_runs(paragraph)
        if edit.run_index > len(runs):
            raise StoragePolicyError("docx_edit_not_found", 422)
        if plan.tracked_changes:
            rewrite_tracked_run(runs[edit.run_index - 1], edit.text)
        else:
            replace_run(runs[edit.run_index - 1], edit.text)
    inspect_document(package, root)
    xml = etree.tostring(root, encoding="UTF-8", xml_declaration=True, standalone=True)
    if len(xml) > 2 * 1024 * 1024:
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
    if len(data) > MAX_OUTPUT_BYTES:
        raise StoragePolicyError("docx_limits_exceeded", 413)
    logger.info(
        "docx_content_rewritten edits=%d output_bytes=%d", len(plan.edits), len(data)
    )
    return data
