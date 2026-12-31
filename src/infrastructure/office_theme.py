"""The font of the Word files, slide decks and workbooks the host builds (ADR-203 §41)."""

from lxml import etree

FONT = "Times New Roman"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def name_theme_font(root):
    """Make FONT the heading and body font of a parsed theme."""
    for kind in ("majorFont", "minorFont"):
        group = root.find(f".//{A}fontScheme/{A}{kind}")
        group.find(f"{A}latin").set("typeface", FONT)
        for font in group.findall(f"{A}font"):
            if font.get("script") == "Viet":
                font.set("typeface", FONT)


def name_workbook_font(workbook):
    """Make FONT the font of a new workbook: its cells, its styles and its charts.

    A cell without a font of its own uses the first one of the list, and a chart the one of the
    theme (the owner asked for one font in every office file, 2026-12-31).
    """
    from openpyxl.styles import Font
    from openpyxl.utils.indexed_list import IndexedList
    from openpyxl.writer.theme import theme_xml

    workbook._fonts = IndexedList([Font(name=FONT, size=11, family=1)])
    workbook._named_styles["Normal"].font = Font(name=FONT, size=11, family=1)
    root = etree.fromstring((workbook.loaded_theme or theme_xml).encode())
    name_theme_font(root)
    workbook.loaded_theme = etree.tostring(root, encoding="unicode")


def edit_theme(owner, change):
    """Apply ``change`` to the theme of a part, which both libraries keep as plain bytes."""
    for relation in owner.rels.values():
        if relation.reltype.endswith("/theme"):
            part = relation.target_part
            root = etree.fromstring(part.blob)
            change(root)
            part._blob = etree.tostring(
                root, xml_declaration=True, encoding="UTF-8", standalone=True
            )
