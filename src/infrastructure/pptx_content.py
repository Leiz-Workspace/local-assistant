"""Read slide text from a preverified PPTX package in presentation order."""

import logging

from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure import office_hidden
from src.infrastructure.ooxml_tree import parse_verified_xml, picture_count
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
    """Parse preverified XML; a part past the worker memory is a reader limit."""
    return parse_verified_xml(data, "pptx_limits_exceeded")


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


TRUE = ("1", "true")
SHAPES = (P + "sp", P + "grpSp", P + "graphicFrame", P + "pic", P + "cxnSp")


def solid_color(node):
    """The srgbClr of a node's a:solidFill (with its alpha percent), or (None, None)."""
    color = None if node is None else node.find(A + "solidFill/" + A + "srgbClr")
    if color is None:
        return None, None
    alpha = color.find(A + "alpha")
    try:
        opacity = int(alpha.get("val")) / 1000 if alpha is not None else 100
    except (TypeError, ValueError):
        opacity = 100
    return color.get("val"), opacity


def slide_size(root):
    """(cx, cy) of the presentation's slides, or None when not declared."""
    size = root.find(P + "sldSz")
    try:
        return int(size.get("cx")), int(size.get("cy"))
    except (AttributeError, TypeError, ValueError):
        return None


def shape_hidden(shape, size):
    """vanish for a hidden shape (cNvPr hidden), zero_size for one wholly off the slide.

    Only top-level shapes are placed against the slide: a grouped shape's offsets are in
    its group's coordinates.
    """
    properties = next(
        (node for node in shape.iter() if node.tag.endswith("}cNvPr")), None
    )
    if properties is not None and properties.get("hidden") in TRUE:
        return "vanish"
    parent = shape.getparent()
    if size is None or parent is None or parent.tag != P + "spTree":
        return None
    frame = shape.find(P + "spPr/" + A + "xfrm")
    if frame is None:
        frame = shape.find(P + "xfrm")
    offset = None if frame is None else frame.find(A + "off")
    extent = None if frame is None else frame.find(A + "ext")
    try:
        x, y = int(offset.get("x")), int(offset.get("y"))
        cx, cy = int(extent.get("cx")), int(extent.get("cy"))
    except (AttributeError, TypeError, ValueError):
        return None
    if x >= size[0] or y >= size[1] or x + cx <= 0 or y + cy <= 0:
        return "zero_size"
    return None


def run_hidden(run, background):
    """Why a reader does not see a DrawingML run: low_contrast, tiny, or None."""
    properties = run.find(A + "rPr")
    if properties is None:
        return None
    color, opacity = solid_color(properties)
    if opacity is not None and opacity <= 100 - office_hidden.ALPHA_HIDDEN_PERCENT:
        return "low_contrast"
    if office_hidden.low_contrast(color, background):
        return "low_contrast"
    try:
        size = int(properties.get("sz")) if properties.get("sz") is not None else None
    except ValueError:
        size = None
    # sz is in hundredths of a point; at most 4 pt is hidden, as in Word.
    if size is not None and size * 2 <= office_hidden.SIZE_MAX_HALF_POINTS * 100:
        return "tiny"
    return None


def split_paragraph(paragraph, background):
    """(visible text, [(kind, hidden text)]) of one paragraph, joined run by run."""
    visible, segments, current = [], [], None
    for node in paragraph.iter(A + "t", A + "br"):
        text = "\n" if node.tag == A + "br" else node.text or ""
        run = node.getparent() if node.tag == A + "t" else None
        kind = run_hidden(run, background) if run is not None else None
        if kind is None:
            visible.append(text)
            if text:
                current = None
            continue
        if current is None:
            current = [kind, ""]
            segments.append(current)
        current[1] += text
    return "".join(visible), [tuple(item) for item in segments if item[1].strip()]


def marked_slide_texts(slide, size, page):
    """Visible texts and hidden (kind, text) items of one slide, in document order."""
    texts, hidden = [], []
    fallbacks = {node for node in slide.iter(MC + "Fallback") if hidden_fallback(node)}
    shapes = {}
    for node in slide.iter(A + "tbl", A + "p"):
        if any(
            parent.tag == A + "tbl" or parent in fallbacks
            for parent in node.iterancestors()
        ):
            continue
        kind, background = None, page
        for parent in node.iterancestors(*SHAPES):
            if parent not in shapes:
                fill, _ = solid_color(parent.find(P + "spPr"))
                shapes[parent] = (shape_hidden(parent, size), fill)
            own, fill = shapes[parent]
            kind = kind or own
            if fill is not None and background is page:
                background = fill
        if node.tag == A + "tbl":
            rows = table_rows(node)
            if kind is None:
                texts.extend(rows)
            else:
                hidden.extend((kind, row) for row in rows)
            continue
        if kind is not None:
            hidden.append((kind, paragraph_text(node)))
            continue
        text, segments = split_paragraph(node, background)
        texts.append(text)
        hidden.extend(segments)
    return texts, [item for item in hidden if item[1].strip()]


def slide_background(slide):
    """The slide's own solid background colour, or None (layouts and masters unresolved)."""
    color, _ = solid_color(slide.find(P + "cSld/" + P + "bg/" + P + "bgPr"))
    return color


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


def read_presentation(package, mark_hidden=False):
    """Return the text paragraphs of every listed slide, in the order the deck shows them.

    With ``mark_hidden`` (ADR-222 §12.6, reads a model sees) a slide also says whether it
    is hidden in the show and lists, apart from ``paragraphs``, the text of hidden shapes
    and runs, and the view counts the ``pictures`` on the slides; without it the view has
    none of these keys.
    """
    root = parse_xml(package.read("ppt/presentation.xml"))
    size = slide_size(root) if mark_hidden else None
    listed = root.find(P + "sldIdLst")
    items = [] if listed is None else listed.findall(P + "sldId")
    if len(items) > MAX_SLIDES:
        raise StoragePolicyError("pptx_limits_exceeded", 413)
    targets = slide_targets(package)
    slides, shown, total = [], [], 0
    for number, item in enumerate(items, 1):
        target = targets.get(item.get(R + "id"))
        if target is None or target not in package.namelist():
            reject()
        shown.append(target)
        slide = parse_xml(package.read(target))
        if slide.tag != P + "sld":
            reject()
        if mark_hidden:
            texts, hidden = marked_slide_texts(slide, size, slide_background(slide))
        else:
            texts, hidden = slide_texts(slide), ()
        paragraphs = [text for text in texts if text.strip()]
        total += len(paragraphs) + len(hidden)
        if total > MAX_PARAGRAPHS:
            raise StoragePolicyError("pptx_limits_exceeded", 413)
        item = {"slide": number, "paragraphs": paragraphs}
        if mark_hidden:
            item["hidden"] = "vanish" if slide.get("show") in ("0", "false") else None
            item["hidden_paragraphs"] = [
                {"kind": kind, "text": text} for kind, text in hidden
            ]
        slides.append(item)
    view = {"processor": PPTX_VERSION, "slides": slides}
    if mark_hidden:
        view["pictures"] = picture_count(package, shown, "pptx_limits_exceeded")
    view = validate_view(view)
    logger.info("pptx_content_inspected slides=%d paragraphs=%d", len(slides), total)
    return view
