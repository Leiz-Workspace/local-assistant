"""Size, colors and text fit of the slide decks the host builds (ADR-203 §40).

python-pptx's default template is a white 4:3 deck. ``style_deck`` turns it into a 16:9 deck
with one color theme by changing its master and layouts, so a slide the user adds later looks
the same. ``fitting_size`` picks a font size at which a text stays inside its box: PowerPoint
and LibreOffice shrink a text themselves only after someone edits it.
"""

import re
import unicodedata

from lxml import etree

from src.infrastructure.office_theme import edit_theme, name_theme_font

# 16:9 slides, in EMU (13.333 x 7.5 inches).
SLIDE_WIDTH, SLIDE_HEIGHT = 12192000, 6858000
TEMPLATE_WIDTH = 9144000
POINT = 12700
MARGIN = 609600
# Space between the edge of a text box and its text.
INSET = 91440
CONTENT_WIDTH = SLIDE_WIDTH - 2 * MARGIN
TITLE_TOP, TITLE_HEIGHT = 304800, 1066800
BODY_TOP = 1600200
BODY_HEIGHT = SLIDE_HEIGHT - BODY_TOP - 381000
COLUMN_GAP = 406400
COLUMN_WIDTH = (CONTENT_WIDTH - COLUMN_GAP) // 2
# A drawn picture beside the points of a slide; a square one fills its height.
PICTURE_WIDTH = CONTENT_WIDTH * 2 // 5
COVER_TOP, COVER_HEIGHT = 1828800, 1600200
SUBTITLE_TOP, SUBTITLE_HEIGHT = 3733800, 1524000
THEME_COLORS = {
    "dk2": "1F3864",
    "lt2": "EAF1FA",
    "accent1": "2E75B6",
    "accent2": "F2A33A",
    "accent3": "5B9A8B",
    "accent4": "7A6BB0",
    "accent5": "4BACC6",
    "accent6": "C55A5A",
}
# Font sizes in points, largest first.
TITLE_SIZES = (32, 28, 24, 20)
COVER_SIZES = (44, 40, 36, 32, 28, 24)
SUBTITLE_SIZES = (24, 20, 18, 16, 14)
BODY_SIZES = (28, 26, 24, 22, 20, 18, 16, 14, 12, 11, 10, 9)
TABLE_SIZES = (18, 16, 14, 12, 11, 10, 9, 8)
# Insets of a text box and of a table cell, both sides together, in points.
SIDE_INSET, TOP_INSET = 14.4, 7.2
BULLET_INDENT = 27
LINE_HEIGHT, PARAGRAPH_GAP = 1.17, 0.2
BOLD_WIDTH = 1.09
# Hundredths of the font size taken by the characters from space to "~" in Times New Roman.
WIDTHS = (
    25, 33, 41, 50, 50, 83, 78, 18, 33, 33, 50, 56, 25, 33, 25, 28, 50, 50, 50, 50, 50, 50,
    50, 50, 50, 50, 28, 28, 56, 56, 56, 44, 92, 72, 67, 67, 72, 61, 56, 72, 72, 33, 39, 72,
    61, 89, 72, 72, 56, 72, 67, 56, 61, 72, 72, 94, 72, 72, 61, 33, 28, 33, 47, 50, 33, 44,
    50, 44, 50, 44, 33, 50, 50, 28, 28, 50, 28, 78, 50, 50, 50, 50, 33, 39, 28, 50, 50, 72,
    50, 50, 44, 48, 20, 48, 54,
)  # fmt: skip
OTHER_WIDTHS = {"đ": 50, "Đ": 72, "ơ": 53, "ư": 54, "Ơ": 72, "Ư": 78, "–": 50}
WIDE = 100

A = "http://schemas.openxmlformats.org/drawingml/2006/main"
P = "http://schemas.openxmlformats.org/presentationml/2006/main"
NAMES = f'xmlns:a="{A}" xmlns:p="{P}"'


def character_width(character):
    """Width of one character in hundredths of the font size."""
    for form in (character, unicodedata.normalize("NFD", character)[0]):
        if form in OTHER_WIDTHS:
            return OTHER_WIDTHS[form]
        if " " <= form <= "~":
            return WIDTHS[ord(form) - 32]
    return WIDE


def text_width(text):
    """Width of a text at font size 1."""
    text = unicodedata.normalize("NFC", text)
    return sum(character_width(character) for character in text) / 100


def line_count(text, width):
    """Lines that a text takes in a box ``width`` font sizes wide, broken between words."""
    lines, used = 1, 0.0
    for word in re.findall(r"\S+\s*", text):
        size, bare = text_width(word), text_width(word.rstrip())
        if used and used + bare > width:
            lines, used = lines + 1, 0.0
        if bare > width:
            # A word longer than the line is broken inside; a URL is broken at its slashes,
            # which leaves its lines partly empty.
            extra = int(bare // width)
            lines, size = lines + extra, size - extra * width
            if re.search(r"\w[/-]\w", word):
                lines, size = lines + 1, width
        used += size
    return lines


def text_height(items, size, width, *, indent=0, bold=False):
    """Height in points of these paragraphs at a font size, in a box ``width`` points wide."""
    room = max(width - SIDE_INSET - indent, size) / size
    if bold:
        room /= BOLD_WIDTH
    lines = sum(line_count(item, room) for item in items)
    return TOP_INSET + size * (LINE_HEIGHT * lines + PARAGRAPH_GAP * len(items))


def fitting_size(items, sizes, width, height, **options):
    """The largest of ``sizes`` at which the paragraphs fit a box given in EMU, or the last."""
    for size in sizes:
        if text_height(items, size, width / POINT, **options) <= height / POINT:
            return size
    return sizes[-1]


def table_rows(rows, width, height):
    """The font size of a table and the height in EMU of each of its rows."""
    columns = max(len(row) for row in rows)
    column = width / POINT / columns
    for size in TABLE_SIZES:
        heights = [
            max(text_height([cell], size, column, bold=index == 0) for cell in row)
            for index, row in enumerate(rows)
        ]
        if sum(heights) <= height / POINT:
            break
    return size, [int(value * POINT) for value in heights]


def set_size(frame, size):
    """Give every run of a text frame this font size."""
    from pptx.util import Pt

    for paragraph in frame.paragraphs:
        for run in paragraph.runs:
            run.font.size = Pt(size)


def head_first(frame):
    """Show the first line of a list as the heading of its column: bold, without a bullet."""
    first = frame.paragraphs[0]
    for run in first.runs:
        run.font.bold = True
    shape = first._p.get_or_add_pPr()
    shape.set("marL", "0")
    shape.set("indent", "0")
    shape.insert(0, etree.fromstring(f"<a:buNone {NAMES}/>"))


def place(shape, left, top, width, height):
    """Set the four values at once: a placeholder with only some of them is broken."""
    shape.left, shape.top, shape.width, shape.height = left, top, width, height


def bar(identifier, left, top, width, height, color):
    """A plain colored rectangle for a layout; it holds no text."""
    return etree.fromstring(
        f'<p:sp {NAMES}><p:nvSpPr><p:cNvPr id="{identifier}" name="Accent bar"/>'
        '<p:cNvSpPr/><p:nvPr userDrawn="1"/></p:nvSpPr><p:spPr><a:xfrm>'
        f'<a:off x="{left}" y="{top}"/><a:ext cx="{width}" cy="{height}"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:solidFill>'
        f'<a:schemeClr val="{color}"/></a:solidFill><a:ln><a:noFill/></a:ln></p:spPr></p:sp>'
    )


def add_bar(layout, *values):
    """Draw a bar on a layout, below its placeholders."""
    tree = layout.shapes._spTree
    identifiers = [int(value) for value in tree.xpath(".//p:cNvPr/@id")]
    tree.insert(2, bar(max(identifiers) + 1, *values))


def fill(color, *changes):
    """A solid theme color, with changes such as ("lumMod", 75000)."""
    inner = "".join(f'<a:{name} val="{value}"/>' for name, value in changes)
    return etree.fromstring(
        f'<a:solidFill {NAMES}><a:schemeClr val="{color}">{inner}</a:schemeClr></a:solidFill>'
    )


def recolor(properties, color, *changes):
    """Replace the text color of one ``defRPr``."""
    for old in properties.findall(f"{{{A}}}solidFill"):
        properties.remove(old)
    properties.insert(0, fill(color, *changes))


def color_theme(root):
    """Put the deck's colors and font in a parsed theme."""
    for name, value in THEME_COLORS.items():
        entry = root.find(f".//{{{A}}}clrScheme/{{{A}}}{name}")
        for child in list(entry):
            entry.remove(child)
        etree.SubElement(entry, f"{{{A}}}srgbClr", val=value)
    name_theme_font(root)


def style_master(master):
    """Left-aligned bold titles in the dark theme color, grey text and colored bullets."""
    styles = master._element.find(f"{{{P}}}txStyles")
    title = styles.find(f"{{{P}}}titleStyle/{{{A}}}lvl1pPr")
    title.set("algn", "l")
    properties = title.find(f"{{{A}}}defRPr")
    properties.set("sz", str(TITLE_SIZES[0] * 100))
    properties.set("b", "1")
    recolor(properties, "tx2")
    for level in styles.find(f"{{{P}}}bodyStyle"):
        properties = level.find(f"{{{A}}}defRPr")
        if properties is None:
            continue
        properties.set("sz", str(min(int(properties.get("sz")), BODY_SIZES[0] * 100)))
        recolor(properties, "tx1", ("lumMod", 75000), ("lumOff", 25000))
        font = level.find(f"{{{A}}}buFont")
        if font is not None:
            color = etree.fromstring(
                f'<a:buClr {NAMES}><a:schemeClr val="accent1"/></a:buClr>'
            )
            font.addprevious(color)


def style_cover(layout):
    """A dark cover with a white title, a light subtitle and one bar between them."""
    layout._element.cSld.insert(
        0,
        etree.fromstring(
            f'<p:bg {NAMES}><p:bgPr><a:solidFill><a:schemeClr val="tx2"/></a:solidFill>'
            "<a:effectLst/></p:bgPr></p:bg>"
        ),
    )
    title, subtitle = layout.placeholders[0], layout.placeholders[1]
    place(title, MARGIN, COVER_TOP, CONTENT_WIDTH, COVER_HEIGHT)
    place(subtitle, MARGIN, SUBTITLE_TOP, CONTENT_WIDTH, SUBTITLE_HEIGHT)
    title.text_frame._txBody.bodyPr.set("anchor", "b")
    styles = title._element.txBody.find(f"{{{A}}}lstStyle")
    level = etree.SubElement(styles, f"{{{A}}}lvl1pPr")
    properties = etree.SubElement(level, f"{{{A}}}defRPr", sz=str(COVER_SIZES[0] * 100))
    recolor(properties, "bg1")
    for level in subtitle._element.txBody.find(f"{{{A}}}lstStyle"):
        level.set("algn", "l")
        properties = level.find(f"{{{A}}}defRPr")
        properties.set("sz", str(SUBTITLE_SIZES[0] * 100))
        recolor(properties, "bg2")
    add_bar(layout, MARGIN + INSET, 3543300, 1371600, 57150, "accent2")


def style_deck(deck):
    """Make python-pptx's default template a colored 16:9 deck."""
    deck.slide_width, deck.slide_height = SLIDE_WIDTH, SLIDE_HEIGHT
    master, layouts = deck.slide_master, deck.slide_layouts
    for sheet in (master, *layouts):
        for box in sheet._element.iter(f"{{{A}}}xfrm"):
            offset, extent = box.find(f"{{{A}}}off"), box.find(f"{{{A}}}ext")
            for node, name in ((offset, "x"), (extent, "cx")):
                value = int(node.get(name))
                node.set(name, str(value * SLIDE_WIDTH // TEMPLATE_WIDTH))
    edit_theme(master.part, color_theme)
    style_master(master)
    title, body = master.placeholders[0], master.placeholders[1]
    place(title, MARGIN, TITLE_TOP, CONTENT_WIDTH, TITLE_HEIGHT)
    title.text_frame._txBody.bodyPr.set("anchor", "b")
    place(body, MARGIN, BODY_TOP, CONTENT_WIDTH, BODY_HEIGHT)
    style_cover(layouts[0])
    left, right = layouts[3].placeholders[1], layouts[3].placeholders[2]
    place(left, MARGIN, BODY_TOP, COLUMN_WIDTH, BODY_HEIGHT)
    second = MARGIN + COLUMN_WIDTH + COLUMN_GAP
    place(right, second, BODY_TOP, COLUMN_WIDTH, BODY_HEIGHT)
    for side in (left, right):
        first = side._element.txBody.find(
            f"{{{A}}}lstStyle/{{{A}}}lvl1pPr/{{{A}}}defRPr"
        )
        if first is not None:
            first.set("sz", str(BODY_SIZES[0] * 100))
    for index in (1, 3, 5):
        # A band at the edge and a short bar under the title.
        add_bar(layouts[index], 0, 0, 152400, SLIDE_HEIGHT, "tx2")
        add_bar(layouts[index], MARGIN + INSET, 1409700, 914400, 45720, "accent2")
