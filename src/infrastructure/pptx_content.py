"""Read slide text from a preverified PPTX package in presentation order."""

import logging

from lxml import etree

from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.pptx_contract import (
    MAX_PARAGRAPHS,
    MAX_SLIDES,
    PPTX_VERSION,
    validate_view,
)
from src.infrastructure.file_content_verifier import resolve_target

logger = logging.getLogger(__name__)
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def reject():
    """Refuse an inconsistent presentation without echoing document-controlled text."""
    raise StoragePolicyError("invalid_pptx_content", 415)


def parse_xml(data):
    """Parse preverified XML without entities, DTD loading, network or huge-tree relaxation."""
    return etree.fromstring(
        data,
        parser=etree.XMLParser(
            resolve_entities=False, load_dtd=False, no_network=True, huge_tree=False
        ),
    )


def paragraph_text(paragraph):
    """Join DrawingML text runs and line breaks of one paragraph."""
    return "".join(
        (node.text or "")
        if node.tag == A + "t"
        else "\n"
        if node.tag == A + "br"
        else ""
        for node in paragraph.iter()
    )


MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
MERGED = {"1", "true"}


def hidden_fallback(node):
    """True for an mc:Fallback whose sibling mc:Choice already holds text (a repeated copy)."""
    parent = node.getparent()
    return (
        node.tag == MC + "Fallback"
        and parent is not None
        and any(
            choice.find(".//" + A + "t") is not None
            for choice in parent.findall(MC + "Choice")
        )
    )


def table_rows(table):
    """One pipe row per table row; empty and merged cells keep their column (audit 2026-12-04).

    A cell covered by a merge (hMerge or vMerge) is not shown on the slide, so any text it
    still holds is left out.
    """
    rows = []
    for row in table.findall(A + "tr"):
        cells = [
            " ".join(
                " ".join(paragraph_text(node).split()) for node in cell.iter(A + "p")
            )
            .strip()
            .replace("|", "\\|")
            if cell.get("hMerge") not in MERGED and cell.get("vMerge") not in MERGED
            else ""
            for cell in row.findall(A + "tc")
        ]
        if any(cells):
            rows.append("| " + " | ".join(cells) + " |")
    return rows


def slide_texts(slide):
    """Text paragraphs and table rows of one slide in document order.

    Content inside a repeated mc:Fallback copy is read once, from its mc:Choice.
    """
    texts = []
    # Each Fallback is checked once per slide, so the walk stays linear.
    hidden = {node for node in slide.iter(MC + "Fallback") if hidden_fallback(node)}
    for node in slide.iter(A + "tbl", A + "p"):
        if any(
            parent.tag == A + "tbl" or parent in hidden
            for parent in node.iterancestors()
        ):
            continue
        if node.tag == A + "tbl":
            texts.extend(table_rows(node))
        else:
            texts.append(paragraph_text(node))
    return texts


def slide_targets(package):
    """Map presentation relationship identifiers to slide part names."""
    try:
        relationships = parse_xml(package.read("ppt/_rels/presentation.xml.rels"))
    except KeyError:
        reject()
    targets = {}
    for item in relationships.findall(REL + "Relationship"):
        if item.get("Type", "").endswith("/slide"):
            # Same resolution as the upload verifier: relative to ppt/, or an absolute part
            # name ("/ppt/slides/slide1.xml") from the package root.
            target = resolve_target("ppt", item.get("Target", ""))
            if target is None or not target.startswith("ppt/"):
                reject()
            targets[item.get("Id")] = target
    return targets


def read_presentation(package):
    """Return the text paragraphs of every listed slide, in the order the deck shows them."""
    root = parse_xml(package.read("ppt/presentation.xml"))
    listed = root.find(P + "sldIdLst")
    items = [] if listed is None else listed.findall(P + "sldId")
    if len(items) > MAX_SLIDES:
        raise StoragePolicyError("pptx_limits_exceeded", 413)
    targets = slide_targets(package)
    slides, total = [], 0
    for number, item in enumerate(items, 1):
        target = targets.get(item.get(R + "id"))
        if target is None or target not in package.namelist():
            reject()
        slide = parse_xml(package.read(target))
        if slide.tag != P + "sld":
            reject()
        paragraphs = [text for text in slide_texts(slide) if text.strip()]
        total += len(paragraphs)
        if total > MAX_PARAGRAPHS:
            raise StoragePolicyError("pptx_limits_exceeded", 413)
        slides.append({"slide": number, "paragraphs": paragraphs})
    view = validate_view({"processor": PPTX_VERSION, "slides": slides})
    logger.info("pptx_content_inspected slides=%d paragraphs=%d", len(slides), total)
    return view
