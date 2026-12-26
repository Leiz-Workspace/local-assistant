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
from docx.shared import Pt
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
