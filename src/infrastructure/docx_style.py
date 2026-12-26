"""Font, size and color of the ordinary Word files the host builds (ADR-203 §41).

python-docx's default template writes 11 point Cambria with blue Calibri headings. Vietnamese
documents are written in black Times New Roman, 13 or 14 points (Decree 30/2020). The styles
are changed, not the single texts, so text the user adds later looks the same.
"""

from docx.oxml.ns import qn
from docx.shared import Pt
from lxml import etree

FONT = "Times New Roman"
BODY_SIZE = 13
HEADING_SIZES = {"Heading 1": 14, "Heading 2": 13, "Heading 3": 13}
# The parts of a font setting that Latin text, Vietnamese included, is drawn with.
SCRIPTS = ("ascii", "hAnsi", "cs")
THEME = {"ascii": "asciiTheme", "hAnsi": "hAnsiTheme", "cs": "cstheme"}
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def set_font(fonts):
    """Name the font in one ``w:rFonts`` in place of the theme's font."""
    for script in SCRIPTS:
        fonts.attrib.pop(qn(f"w:{THEME[script]}"), None)
        fonts.set(qn(f"w:{script}"), FONT)


def set_theme_font(document):
    """Make it the theme's font too, which Word offers as the font of headings and body."""
    for relation in document.part.rels.values():
        if not relation.reltype.endswith("/theme"):
            continue
        part = relation.target_part
        root = etree.fromstring(part.blob)
        for kind in ("majorFont", "minorFont"):
            group = root.find(f".//{A}fontScheme/{A}{kind}")
            group.find(f"{A}latin").set("typeface", FONT)
            for font in group.findall(f"{A}font"):
                if font.get("script") == "Viet":
                    font.set("typeface", FONT)
        part._blob = etree.tostring(
            root, xml_declaration=True, encoding="UTF-8", standalone=True
        )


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
    set_theme_font(document)
    normal = styles["Normal"]
    normal.font.name = FONT
    normal.font.size = Pt(BODY_SIZE)
    for name, size in HEADING_SIZES.items():
        styles[name].font.size = Pt(size)
        styles[name].font.bold = True
    styles["Heading 3"].font.italic = True
