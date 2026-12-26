"""The font of the Word files and slide decks the host builds (ADR-203 §41)."""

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
