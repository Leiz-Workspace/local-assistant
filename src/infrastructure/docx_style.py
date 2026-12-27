"""Font, size and color of the ordinary Word files the host builds (ADR-203 §41).

python-docx's default template writes 11 point Cambria with blue Calibri headings. Vietnamese
documents are written in black Times New Roman, 13 or 14 points (Decree 30/2020). The styles
are changed, not the single texts, so text the user adds later looks the same.
"""

import io

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt
from docx.text.paragraph import Paragraph

from src.infrastructure.office_theme import FONT, edit_theme, name_theme_font

BODY_SIZE = 13
TITLE_SIZE = 16
# Below a table and below the title.
GAP = 10
HEADING_SIZES = {"Heading 1": 14, "Heading 2": 13, "Heading 3": 13}
# The parts of a font setting that Latin text, Vietnamese included, is drawn with.
SCRIPTS = ("ascii", "hAnsi", "cs")
THEME = {"ascii": "asciiTheme", "hAnsi": "hAnsiTheme", "cs": "cstheme"}


def set_font(fonts):
    """Name the font in one ``w:rFonts`` in place of the theme's font."""
    for script in SCRIPTS:
        fonts.attrib.pop(qn(f"w:{THEME[script]}"), None)
        fonts.set(qn(f"w:{script}"), FONT)


def restyle_text(data):
    """A Word file that LibreOffice made from plain text, in the same font and size.

    LibreOffice sets such a text in a fixed-width font of 10 points.
    """
    document = Document(io.BytesIO(data))
    for root in (document.styles.element, document.element):
        for fonts in root.iter(qn("w:rFonts")):
            set_font(fonts)
        for name in ("w:sz", "w:szCs"):
            for size in root.iter(qn(name)):
                size.set(qn("w:val"), str(BODY_SIZE * 2))
    document.styles["Normal"].font.name = FONT
    document.styles["Normal"].font.size = Pt(BODY_SIZE)
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def title_index(plan):
    """The index of the block that is the document's own title, or None.

    It is the first heading: at the top with no other heading of its level or above, or with
    the words of the file's title.
    """
    blocks = plan["blocks"]
    headings = [i for i, block in enumerate(blocks) if block["type"] == "heading"]
    if not headings:
        return None
    first, *rest = headings
    if " ".join(blocks[first]["text"].split()).casefold() == (
        " ".join(plan["title"].split()).casefold()
    ):
        return first
    alone = all(blocks[i]["level"] > blocks[first]["level"] for i in rest)
    return first if first == 0 and alone else None


def style_title(paragraph):
    """Center the document's title and make it larger than the headings below it."""
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    paragraph.paragraph_format.space_after = Pt(GAP)
    for run in paragraph.runs:
        run.font.size = Pt(TITLE_SIZE)


def space_tables(document):
    """Leave a gap below every table; Word would join two tables that touch."""
    for table in document.element.body.findall(qn("w:tbl")):
        following = table.getnext()
        if following.tag == qn("w:tbl"):
            table.addnext(OxmlElement("w:p"))
        elif following.tag == qn("w:p"):
            paragraph = Paragraph(following, document)
            # A heading has its own space above.
            if not paragraph.style.name.startswith("Heading"):
                paragraph.paragraph_format.space_before = Pt(GAP)


def style_document(document):
    """Give every style black Times New Roman; code keeps the font its text names."""
    styles = document.styles
    for fonts in styles.element.iter(qn("w:rFonts")):
        if any(fonts.get(qn(f"w:{THEME[script]}")) for script in SCRIPTS):
            set_font(fonts)
    # A paragraph or character style in a theme color, such as a heading or a caption.
    for style in styles.element.findall(qn("w:style")):
        if style.get(qn("w:type")) == "table":
            continue
        for color in list(style.iter(qn("w:color"))):
            color.getparent().remove(color)
    # Word offers the theme's font as the font of headings and body.
    edit_theme(document.part, name_theme_font)
    normal = styles["Normal"]
    normal.font.name = FONT
    normal.font.size = Pt(BODY_SIZE)
    for name, size in HEADING_SIZES.items():
        styles[name].font.size = Pt(size)
        styles[name].font.bold = True
    styles["Heading 3"].font.italic = True


COUNT_HEADS = frozenset({"stt", "tt", "số tt", "số thứ tự", "#", "no", "no."})
LEAST_CM, MOST_SHARE, COUNT_CM = 1.8, 0.5, 1.5


def column_widths(rows, room):
    """Widths in cm for the columns of a table, by how much text each one holds.

    Word gave every column the same width, so "STT" took as much room as the description.
    A counting column gets just enough for "STT"; the rest share what is left by the square root of their
    longest texts, so one long remark does not starve the other columns.
    """
    count = max(len(row) for row in rows)
    columns = [[row[i] if i < len(row) else "" for row in rows] for i in range(count)]
    narrow = [
        cells[0].strip().lower() in COUNT_HEADS
        and all(len(cell.strip()) <= 4 for cell in cells[1:])
        for cells in columns
    ]
    if count < 2 or all(narrow):
        return [room / count] * count
    left = room - COUNT_CM * sum(narrow)
    weights = [
        0 if thin else max(4, *(min(len(cell), 160) for cell in cells)) ** 0.5
        for cells, thin in zip(columns, narrow)
    ]
    wide = narrow.count(False)
    least = min(LEAST_CM, left / wide)
    most = max(left * MOST_SHARE, left / wide)
    shares = [min(most, max(least, left * weight / sum(weights))) for weight in weights]
    # What the bounds took or gave is spread over the columns between them.
    scale = left / sum(s for s, thin in zip(shares, narrow) if not thin)
    return [COUNT_CM if thin else share * scale for share, thin in zip(shares, narrow)]


def short_dots(value, columns):
    """An open place short enough to stay on one line in a table of many columns."""
    return "………" if columns > 4 and value and not value.strip("….") else value


def set_columns(table, rows, room):
    """Give a table fixed column widths that follow its text."""
    widths = [Cm(width) for width in column_widths(rows, room)]
    table.autofit = False
    for column, width in zip(table.columns, widths):
        column.width = width
    for row in table.rows:
        for cell, width in zip(row.cells, widths):
            cell.width = width


def own_numbering(document, items, numbering=None):
    """Number ``items`` from 1, or go on with ``numbering``; return the numbering used.

    Every "List Number" paragraph shares one numbering, so the second list of a file went on
    with 6 after the first one's 5 (measured 2026-12-27).
    """
    part = document.part.numbering_part.numbering_definitions._numbering
    if numbering is None:
        style = document.styles["List Number"].element
        shared = style.find(f".//{qn('w:numId')}")
        if shared is None:
            return None
        base = part.num_having_numId(int(shared.get(qn("w:val"))))
        added = part.add_num(base.abstractNumId.val)
        added.add_lvlOverride(ilvl=0).add_startOverride(1)
        numbering = added.numId
    for item in items:
        properties = item._p.get_or_add_pPr().get_or_add_numPr()
        properties.get_or_add_ilvl().val = 0
        properties.get_or_add_numId().val = numbering
    return numbering
