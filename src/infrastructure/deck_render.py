"""Draw a slide deck in one of the designs of the library (ADR-236).

The design's background, shapes and text boxes go into the layouts, so a slide the user adds
later looks the same. What belongs to one slide (cards, steps, numbers) is drawn on the slide as
plain shapes with their own text, which stay editable.
"""

import io
import math
import zlib

from lxml import etree
from pptx.oxml import parse_xml

from src.application.services import deck_icons
from src.application.services.deck_design import contrast, ink
from src.application.services.deck_forms import column_texts, deck_forms, deck_tones
from src.infrastructure import deck_style as style
from src.infrastructure.deck_style import A, NAMES, P, POINT
from src.infrastructure.office_theme import edit_theme, name_theme_font

COVER, PAGE, SPLIT, COLUMNS, STRONG, TITLE_ONLY, PHOTO = 0, 1, 2, 3, 4, 5, 8
# Font sizes in points, largest first.
COVER_SIZES = (54, 48, 44, 40, 36, 32, 28, 24, 20)
SPLIT_SIZES = (36, 32, 28, 24, 20, 18, 16)
TITLE_SIZES = (34, 30, 28, 24, 20, 18, 16)
# How round the corners of a card are, in hundred thousandths of its shorter side, and how far
# such a corner pushes the text in: (1 - cos 45°) of the radius.
ROUND = 7000
ROUND_INSET = ROUND / 100000 * 0.29289
CARD_SIZES = (26, 24, 22, 20, 18, 16, 15, 14, 13, 12, 11, 10, 9)
TABLE_SIZES = (22, 20, *style.TABLE_SIZES)
NUMBER_SIZES = (72, 66, 60, 54, 48, 40, 34, 28, 24, 20)
QUOTE_SIZES = (36, 32, 28, 26, 24, 22, 20, 18, 16)
GAP, PAD = 230000, 150000
# A low band keeps less room above and below its text, which then stays readable.
THIN = PAD // 2
ACCENTS = ("accent1", "accent3", "accent2", "accent4", "accent5", "accent6")


def emu(box):
    """A box in percent of the slide as EMU."""
    size = (style.SLIDE_WIDTH, style.SLIDE_HEIGHT) * 2
    return tuple(int(value * whole / 100) for value, whole in zip(box, size))


def paint(color, alpha=None):
    """The XML of a solid theme color."""
    inner = f'<a:alpha val="{int(alpha * 1000)}"/>' if alpha else ""
    return (
        f'<a:solidFill><a:schemeClr val="{color}">{inner}</a:schemeClr></a:solidFill>'
    )


def outline(identifier, name, shape, box, *, text=False):
    """One plain shape; without ``text`` it is decoration that belongs to the layout."""
    left, top, width, height = box
    turn = (
        f' rot="{int(shape["turn"] * 60000) % 21600000}"' if shape.get("turn") else ""
    )
    flip = f' flip{shape["flip"].upper()}="1"' if shape.get("flip") else ""
    guides = "".join(
        f'<a:gd name="{"adj" if len(shape["adjust"]) == 1 else f"adj{place}"}" '
        f'fmla="val {value}"/>'
        for place, value in enumerate(shape.get("adjust", ()), 1)
    )
    fill = (
        paint(shape["fill"], shape.get("alpha")) if shape.get("fill") else "<a:noFill/>"
    )
    line = "<a:ln><a:noFill/></a:ln>"
    if shape.get("line"):
        thick = int(shape.get("width", 1) * POINT)
        line = f'<a:ln w="{thick}">{paint(shape["line"], shape.get("alpha"))}</a:ln>'
    body = (
        '<p:txBody><a:bodyPr wrap="square" anchor="ctr"/><a:lstStyle/><a:p/></p:txBody>'
        if text
        else ""
    )
    return parse_xml(
        f'<p:sp {NAMES}><p:nvSpPr><p:cNvPr id="{identifier}" name="{name}"/><p:cNvSpPr/>'
        f"<p:nvPr{'' if text else ' userDrawn=' + chr(34) + '1' + chr(34)}/></p:nvSpPr>"
        f'<p:spPr><a:xfrm{turn}{flip}><a:off x="{left}" y="{top}"/>'
        f'<a:ext cx="{width}" cy="{height}"/></a:xfrm>'
        f'<a:prstGeom prst="{shape["shape"]}"><a:avLst>{guides}</a:avLst></a:prstGeom>'
        f"{fill}{line}</p:spPr>{body}</p:sp>"
    )


def next_identifier(tree):
    """A shape id that the tree does not use yet."""
    return max(map(int, tree.xpath(".//p:cNvPr/@id")), default=1) + 1


# ---------------------------------------------------------------------------------------------
# Layouts.


def backdrop(sheet, page):
    """The background and the shapes of a page, below its placeholders."""
    slide = sheet._element.cSld
    for old in slide.findall(f"{{{P}}}bg"):
        slide.remove(old)
    slide.insert(
        0,
        parse_xml(
            f"<p:bg {NAMES}><p:bgPr>{paint(page['background'])}<a:effectLst/></p:bgPr></p:bg>"
        ),
    )
    tree = sheet.shapes._spTree
    for place, shape in enumerate(page.get("shapes", ())):
        box = emu(shape["at"])
        tree.insert(2 + place, outline(next_identifier(tree), "Design", shape, box))


def text_style(placeholder, size, color, *, bold=None, align=None, plain=False):
    """The first-level style of a layout's placeholder, replacing the template's own."""
    styles = placeholder._element.txBody.find(f"{{{A}}}lstStyle")
    for old in list(styles):
        styles.remove(old)
    level = etree.SubElement(styles, f"{{{A}}}lvl1pPr")
    if align:
        level.set("algn", align)
    if plain:
        level.set("marL", "0")
        level.set("indent", "0")
        etree.SubElement(level, f"{{{A}}}buNone")
    properties = etree.SubElement(level, f"{{{A}}}defRPr", sz=str(size * 100))
    if bold is not None:
        properties.set("b", "1" if bold else "0")
    properties.append(parse_xml(paint(color).replace(">", f" {NAMES}>", 1)))


def lay_out(layout, page, second, sizes, name):
    """Give one layout of the template the look and the boxes of a design's page."""
    layout.name = name
    backdrop(layout, page)
    title = layout.placeholders[0]
    style.place(title, *emu(page["title"]))
    align = page.get("align", "l")
    text_style(title, sizes[0], page["title_color"], bold=True, align=align)
    title.text_frame._txBody.bodyPr.set(
        "anchor", "b" if second == "subtitle" else "ctr"
    )
    if second == "subtitle":
        subtitle = layout.placeholders[1]
        style.place(subtitle, *emu(page["subtitle"]))
        color = page["text_color"]
        text_style(subtitle, style.SUBTITLE_SIZES[0], color, align=align, plain=True)
        subtitle.text_frame._txBody.bodyPr.set("anchor", "t")


def halves(box):
    """The left and right half of a box, with a gap between them."""
    left, top, width, height = box
    half = (width - 2 * GAP) // 2
    return (left, top, half, height), (left + half + 2 * GAP, top, half, height)


def variant(design, count):
    """One of ``count`` variants, always the same one for a design."""
    return zlib.crc32(design["id"].encode()) % count


def hides_with_ground(page):
    """Whether a shape in the color of the page covers a part of another one at the edge.

    On a tinted ground such a shape shows as a white block (the rainbow, 2026-12-29).
    """
    return any(
        shape.get("fill") == page["background"]
        and shape["shape"] == "rect"
        and shape["at"][0] + shape["at"][2] >= 100
        for shape in page.get("shapes", ())
    )


def soft_shape(design, color, alpha, left, top, size):
    """A decoration as wide as tall; ``size`` is its height in percent of the slide."""
    wide = size * style.SLIDE_HEIGHT / style.SLIDE_WIDTH
    kind = ("ellipse", "hexagon", "diamond")[variant(design, 3)]
    return dict(shape=kind, at=[left, top, wide, size], fill=color, alpha=alpha)


def strong_page(design):
    """The page that stands out: the dark color of the design with a few soft shapes."""
    light = ink(design["colors"], "dk2")
    return dict(
        design["page"],
        background="dk2",
        title_color=light,
        text_color=light,
        shapes=[
            soft_shape(design, "accent2", 28, -9, 74, 46),
            soft_shape(design, "accent3", 30, 92, 12, 26),
            soft_shape(design, "accent1", 45, 84, -22, 44),
        ],
    )


def photo_on_left(design):
    """Whether the picture of the cover stands on its left side."""
    return variant(design, 2) == 1


def photo_cover(design):
    """A cover with room for a picture on one half."""
    ground = design["cover"]["background"] if design.get("dark") else "dk2"
    light = ink(design["colors"], ground)
    x = 53 if photo_on_left(design) else 6
    return dict(
        background=ground,
        title=[x, 20, 41, 38],
        subtitle=[x, 63, 41, 18],
        title_color=light,
        text_color=light,
        shapes=[
            soft_shape(design, "accent2", 32, x + 32, -18, 36),
            soft_shape(design, "accent1", 40, x - 18, 62, 62),
            dict(shape="rect", at=[x + 0.8, 60, 11, 0.9], fill="accent2"),
        ],
    )


def prepare(deck, design):
    """Turn python-pptx's default template into the design."""
    deck.slide_width, deck.slide_height = style.SLIDE_WIDTH, style.SLIDE_HEIGHT
    master, layouts = deck.slide_master, deck.slide_layouts
    for sheet in (master, *layouts):
        for box in sheet._element.iter(f"{{{A}}}xfrm"):
            offset, extent = box.find(f"{{{A}}}off"), box.find(f"{{{A}}}ext")
            for node, name in ((offset, "x"), (extent, "cx")):
                value = int(node.get(name)) * style.SLIDE_WIDTH
                node.set(name, str(value // style.TEMPLATE_WIDTH))

    def color(root):
        for name, value in design["colors"].items():
            entry = root.find(f".//{{{A}}}clrScheme/{{{A}}}{name}")
            for child in list(entry):
                entry.remove(child)
            etree.SubElement(entry, f"{{{A}}}srgbClr", val=value)
        name_theme_font(root)

    edit_theme(master.part, color)
    style.style_master(master)
    page, split = design["page"], design["split"]
    style.place(master.placeholders[0], *emu(page["title"]))
    style.place(master.placeholders[1], *emu(page["body"]))
    lay_out(layouts[COVER], design["cover"], "subtitle", COVER_SIZES, "Trang bìa")
    lay_out(layouts[PAGE], page, "body", TITLE_SIZES, "Trang nội dung")
    lay_out(layouts[COLUMNS], page, "body", TITLE_SIZES, "Hai cột")
    lay_out(layouts[TITLE_ONLY], page, "body", TITLE_SIZES, "Chỉ tiêu đề")
    lay_out(layouts[SPLIT], split, "body", SPLIT_SIZES, "Tiêu đề bên cạnh")
    strong, photo = strong_page(design), photo_cover(design)
    for index, kept in ((STRONG, 0), (PHOTO, 1)):
        # These two keep the title and, on the cover, the text under it.
        spare = [
            shape
            for shape in layouts[index].placeholders
            if 0 < shape.placeholder_format.idx < 10
        ]
        for shape in spare[: len(spare) - kept]:
            shape.element.getparent().remove(shape.element)
    lay_out(layouts[STRONG], strong, "body", TITLE_SIZES, "Trang nền đậm")
    lay_out(layouts[PHOTO], photo, "subtitle", COVER_SIZES, "Trang bìa có ảnh")
    for index, boxes in (
        (PAGE, [emu(page["body"])]),
        (SPLIT, [emu(split["body"])]),
        (COLUMNS, halves(emu(page["body"]))),
    ):
        source = split if index == SPLIT else page
        for placeholder, box in zip(list(layouts[index].placeholders)[1:], boxes):
            style.place(placeholder, *box)
            text_style(placeholder, style.BODY_SIZES[0], source["text_color"])
            anchor = "ctr" if index == SPLIT else "t"
            placeholder.text_frame._txBody.bodyPr.set("anchor", anchor)


# ---------------------------------------------------------------------------------------------
# Slides.


class Page:
    """One slide while it is drawn."""

    def __init__(self, deck, design, layout, title, sizes, tone="plain", icons=()):
        self.design, self.colors, self.icons = design, design["colors"], icons
        # A dark design has no darker page to change to.
        strong = tone == "strong" and not design.get("dark") and layout == TITLE_ONLY
        layout = STRONG if strong else layout
        self.slide = deck.slides.add_slide(deck.slide_layouts[layout])
        self.tree = self.slide.shapes._spTree
        name = {COVER: "cover", SPLIT: "split"}.get(layout, "page")
        self.page = photo_cover(design) if layout == PHOTO else design[name]
        self.body = emu(self.page.get("body", self.page["title"]))
        self.head = self.slide.shapes.title
        self.head.text = title
        self.fit_title(emu(self.page["title"]), sizes)
        self.card, self.strong = design["card"]["fill"], "dk2"
        if strong:
            self.card, self.strong = "lt1", ink(self.colors, "dk2")
        elif tone != "plain":
            self.soften()

    def soften(self):
        """Tint the ground of this one slide when its texts stay readable on it."""
        page, tint = self.page, self.colors["lt2"]
        if page["background"] != "lt1" or self.card != "lt2":
            return
        if contrast(self.colors[page["title_color"]], tint) < 4.5:
            return
        if hides_with_ground(page):
            return
        slide = self.slide._element.cSld
        slide.insert(
            0,
            parse_xml(
                f"<p:bg {NAMES}><p:bgPr>{paint('lt2')}<a:effectLst/></p:bgPr></p:bg>"
            ),
        )
        self.card = "lt1"

    def strong_line(self):
        """The color of the lines of a diagram on the ground of this slide."""
        return "dk2" if self.strong == "dk2" else self.strong

    def icon(self, place, box, color):
        """The icon of one point as lines inside a square box; None: parts of one whole."""
        left, top, size, _ = box
        name = "layers" if place is None else self.icons[place]
        body, field = deck_icons.outline(name), deck_icons.FIELD
        self.tree.append(
            parse_xml(
                f'<p:sp {NAMES}><p:nvSpPr><p:cNvPr id="{next_identifier(self.tree)}" '
                f'name="Icon {name}"/><p:cNvSpPr/><p:nvPr userDrawn="1"/></p:nvSpPr><p:spPr>'
                f'<a:xfrm><a:off x="{left}" y="{top}"/><a:ext cx="{size}" cy="{size}"/>'
                f"</a:xfrm><a:custGeom><a:avLst/><a:gdLst/><a:ahLst/><a:cxnLst/>"
                f'<a:rect l="0" t="0" r="r" b="b"/><a:pathLst><a:path w="{field}" h="{field}" '
                f'fill="none">{body}</a:path></a:pathLst></a:custGeom><a:noFill/>'
                f'<a:ln w="{max(size // 13, 12700)}" cap="rnd">{paint(color)}<a:round/></a:ln>'
                "</p:spPr></p:sp>"
            )
        )

    def badge(self, place, box, accent):
        """A colored disc with the icon of a point, or with its number when it has none."""
        left, top, size, _ = box
        if place < len(self.icons):
            self.shape("ellipse", box, accent)
            edge = size * 22 // 100
            inner = (left + edge, top + edge, size - 2 * edge, size - 2 * edge)
            self.icon(place, inner, ink(self.colors, accent))
            return
        label = [(str(place + 1), 16, True, ink(self.colors, accent))]
        self.write(
            box, label, fill=accent, kind="ellipse", anchor="ctr", align="ctr", pad=0
        )

    def fit_title(self, box, sizes):
        """Size the title for its box; the layout's own size stays unwritten."""
        size = style.fitting_size([self.head.text], sizes, box[2], box[3], bold=True)
        if size != sizes[0]:
            style.set_size(self.head.text_frame, size)

    def shape(self, kind, box, fill, *, line=None, text=False, behind=False, **extras):
        """Draw one shape and return it, or its text frame when it holds text."""
        look = dict(shape=kind, fill=fill, line=line, **extras)
        element = outline(next_identifier(self.tree), "Shape", look, box, text=text)
        if behind:
            self.tree.insert(2, element)
        else:
            self.tree.append(element)
        return self.slide.shapes[-1] if not behind else None

    def write(
        self,
        box,
        parts,
        *,
        fill=None,
        anchor="t",
        align="l",
        pad=PAD,
        kind=None,
        thin=False,
    ):
        """Draw a text box; ``parts`` are (text, size, bold, color) paragraphs."""
        from pptx.util import Pt

        look = kind or ("rect" if fill is None else self.design["card"]["shape"])
        extras = {"adjust": [ROUND]} if look == "roundRect" else {}
        line = self.design["card"]["line"] if fill and not kind else None
        frame = self.shape(look, box, fill, line=line, text=True, **extras).text_frame
        properties = frame._txBody.bodyPr
        properties.set("anchor", anchor)
        # A rounded box keeps its text off its corners by itself, on top of the insets: a
        # line that was measured to fit went over the edge of its card (2026-12-30).
        corner = int(min(box[2:]) * ROUND_INSET) if look == "roundRect" else 0
        for side in ("lIns", "rIns", "tIns", "bIns"):
            edge = THIN // 2 if thin else pad // 2
            edge = pad if side in ("lIns", "rIns") else edge
            properties.set(side, str(max(0, edge - corner)))
        for place, (text, size, bold, color) in enumerate(parts):
            paragraph = frame.paragraphs[0] if place == 0 else frame.add_paragraph()
            run = paragraph.add_run()
            run.text = text
            run.font.size, run.font.bold = Pt(size), bold
            run._r.get_or_add_rPr().insert(
                0, parse_xml(paint(color).replace(">", f" {NAMES}>", 1))
            )
            paragraph._p.get_or_add_pPr().set("algn", align)
            if place:
                paragraph.space_before = Pt(size * 0.3)
        return frame

    def pair(self, box, head, text, size, **options):
        """Draw a heading with its text under it."""
        color = ink(self.colors, options["fill"]) if options.get("fill") else "dk1"
        strong = options.pop("strong", color)
        parts = [(head, size + 2, True, strong)] if head else []
        self.write(box, parts + [(text, size, False, color)], **options)


def push(frame, side, more):
    """Move the text of a box further from one of its sides."""
    properties = frame._txBody.bodyPr
    properties.set(side, str(int(properties.get(side)) + more))


def pair_height(pair, size, width, pad=PAD):
    """Points of height that a heading and its text need in a box of this width."""
    head, text = pair
    room = (width - 2 * pad) / POINT + style.SIDE_INSET
    tall = style.text_height([text], size, room)
    if head:
        tall += style.text_height([head], size + 2, room, bold=True) - style.TOP_INSET
        tall += size * 0.3
    return tall + pad / POINT - style.TOP_INSET / 2


def heading_width(heads, size, most):
    """The width that the longest of these short headings needs on one line, up to ``most``."""
    longest = max(style.text_width(head) for head in heads) * style.BOLD_WIDTH * size
    return min(most, int((longest + style.SIDE_INSET + 2) * POINT) + 2 * PAD)


def pair_size(pairs, width, height, pad=PAD, sizes=CARD_SIZES):
    """The largest size at which every heading with its text fits one box."""
    for size in sizes:
        if all(pair_height(pair, size, width, pad) <= height / POINT for pair in pairs):
            break
    return size


def band_size(pairs, width, height):
    """``pair_size`` for a low band, whose text stands in its middle."""
    for size in CARD_SIZES:
        if all(
            pair_height(pair, size, width) - (PAD - THIN) / POINT <= height / POINT
            for pair in pairs
        ):
            break
    return size


def grid(count, box, longest):
    """The boxes of ``count`` cards inside a box, row by row."""
    left, top, width, height = box
    across = count if count < 4 else 3
    if count == 4:
        across = 4 if longest <= 34 else 2
    down = -(-count // across)
    wide = (width - GAP * (across - 1)) // across
    tall = (height - GAP * (down - 1)) // down
    return [
        (left + (place % across) * (wide + GAP), top + (place // across) * (tall + GAP))
        + (wide, tall)
        for place in range(count)
    ]


def draw_cards(page, pairs):
    """Cards side by side: each has a mark, a heading and its text."""
    card, count = page.design["card"], len(pairs)
    boxes = grid(count, page.body, max(len(head) + len(text) for head, text in pairs))
    mark = "number" if page.icons else card["mark"]
    disc = 560000 if page.icons else 400000
    above = {"number": disc + 160000, "bar": 90000}.get(mark, 0)
    aside = 90000 if mark == "side" else 0
    wide, tall = boxes[0][2] - aside, boxes[0][3] - above
    size = pair_size(pairs, wide, tall)
    need = max(pair_height(pair, size, wide) for pair in pairs) * POINT + above
    rows = len({box[1] for box in boxes})
    # A short text in a tall card leaves a hole; the card shrinks, and the group moves down.
    height = int(min(boxes[0][3], max(need * 1.15, boxes[0][3] * 0.62)))
    down = int((boxes[0][3] - height) * rows * 0.42)
    order = sorted({box[1] for box in boxes})
    for place, ((left, top, width, _), (head, text)) in enumerate(zip(boxes, pairs)):
        row = order.index(top)
        top = page.body[1] + down + row * (height + GAP)
        accent = ACCENTS[place % 4]
        fill = page.card
        color = ink(page.colors, fill)
        parts = [(head, size + 2, True, color)] if head else []
        frame = page.write(
            (left, top, width, height), [*parts, (text, size, False, color)], fill=fill
        )
        if above:
            push(frame, "tIns", above)
        if aside:
            push(frame, "lIns", aside)
        if mark == "bar":
            page.shape("rect", (left, top, width, 80000), accent)
        elif mark == "side":
            page.shape("rect", (left, top, 80000, height), accent)
        elif mark == "number":
            page.badge(place, (left + PAD, top + PAD, disc, disc), accent)


def draw_rows(page, pairs):
    """One band for each point: the heading on a colored field, the text beside it."""
    left, top, width, height = page.body
    count, first = len(pairs), width * 3 // 10
    tall = min((height - GAP // 2 * (count - 1)) // count, 1000000)
    down = (height - count * tall - (count - 1) * GAP // 2) // 3
    disc = min(440000, tall * 6 // 10)
    aside = disc if page.icons else 0
    heads = pair_size([("", head) for head, _ in pairs], first - aside, tall)
    texts = pair_size([("", text) for _, text in pairs], width - first, tall)
    fill = page.card
    for place, (head, text) in enumerate(pairs):
        y = top + down + place * (tall + GAP // 2)
        accent = ACCENTS[place % 2]
        color, light = ink(page.colors, fill), ink(page.colors, accent)
        frame = page.write(
            (left, y, first, tall),
            [(head, min(heads, 20), True, light)],
            fill=accent,
            kind="rect",
            anchor="ctr",
        )
        if aside:
            push(frame, "lIns", aside)
            spot = (left + PAD * 2 // 3, y + (tall - disc) // 2, disc, disc)
            page.icon(place, spot, light)
        page.write(
            (left + first, y, width - first, tall),
            [(text, texts, False, color)],
            fill=fill,
            kind="rect",
            anchor="ctr",
        )


def draw_steps(page, pairs):
    """A time line: across for a few short steps, down for more or longer ones."""
    left, top, width, height = page.body
    count = len(pairs)
    longest = max(len(text) for _, text in pairs)
    dot = 540000 if page.icons else 420000

    def mark(place, x, y):
        page.badge(place, (x, y, dot, dot), ACCENTS[place % 4])

    if count <= 5 and longest <= 110:
        wide = (width - GAP * (count - 1)) // count
        start = top + (height // 6)
        under = start + dot + PAD
        room = top + height - under
        size = pair_size(pairs, wide, room, PAD // 2)
        tall = int(
            max(pair_height(pair, size, wide, PAD // 2) for pair in pairs) * POINT
        )
        tall = min(room, int(tall * 1.15) + PAD)
        fill = page.card
        # The line and its cards stand together near the middle, not at the top.
        down = max(0, (room - tall) * 2 // 5 - height // 12)
        start, under = start + down, under + down
        page.shape(
            "rect", (left, start + dot // 2 - 19050, width, 38100), page.strong_line()
        )
        for place, (head, text) in enumerate(pairs):
            x = left + place * (wide + GAP)
            mark(place, x + PAD // 2, start)
            page.pair((x, under, wide, tall), head, text, size, fill=fill, pad=PAD // 2)
        return
    tall = min((height - GAP // 3 * (count - 1)) // count, 1000000)
    x, room = left + dot + PAD, width - dot - PAD
    # The headings stand beside their texts, which leaves both a readable size.
    first = heading_width([head for head, _ in pairs], 20, room * 22 // 100)
    first = first if any(head for head, _ in pairs) else 0
    size = band_size([("", text) for _, text in pairs], room - first, tall)
    heads = pair_size([("", head) for head, _ in pairs], first or room, tall)
    fill = page.card
    color = ink(page.colors, fill)
    page.shape(
        "rect",
        (
            left + dot // 2 - 19050,
            top + tall // 2,
            38100,
            (count - 1) * (tall + GAP // 3),
        ),
        "accent1",
    )
    for place, (head, text) in enumerate(pairs):
        y = top + place * (tall + GAP // 3)
        mark(place, left, y + (tall - dot) // 2)
        page.shape("rect", (x, y, room, tall), fill)
        if head:
            parts = [(head, min(heads, 20), True, color)]
            page.write((x, y, first, tall), parts, anchor="ctr")
        page.write(
            (x + first, y, room - first, tall),
            [(text, size, False, color)],
            anchor="ctr",
            thin=True,
        )


def draw_numbers(page, pairs):
    """Two to four figures, each large above what it counts."""
    count = len(pairs)
    left, top, width, height = page.body
    wide = (width - GAP * (count - 1)) // count
    tall = min(height, 2900000)
    top += (height - tall) // 3
    sizes = [
        next(
            (
                size
                for size in NUMBER_SIZES
                if style.text_width(number) * size * style.BOLD_WIDTH
                <= (wide - 2 * PAD) / POINT - 4
            ),
            NUMBER_SIZES[-1],
        )
        for number, _ in pairs
    ]
    big = min(sizes)
    small = pair_size(
        [("", label) for _, label in pairs], wide, tall - int(big * 1.6 * POINT)
    )
    fill = page.card
    for place, (number, label) in enumerate(pairs):
        box = (left + place * (wide + GAP), top, wide, tall)
        color = ink(page.colors, fill)
        page.write(
            box,
            [(number, big, True, "dk2"), (label, small, False, color)],
            fill=fill,
            anchor="ctr",
            align="ctr",
        )
        page.shape("rect", (box[0], top, wide, 80000), ACCENTS[place % 4])


def draw_quote(page, pairs):
    """A quotation in large italics, with who said it under it."""
    from pptx.util import Pt

    by, words = pairs[0]
    left, top, width, height = page.body
    page.shape("rect", (left, top + height // 8, 90000, height * 5 // 8), "accent1")
    box = (left + 2 * PAD, top + height // 8, width - 2 * PAD, height * 5 // 8)
    size = pair_size([("", words)], box[2], box[3], sizes=QUOTE_SIZES)
    parts = [(words, size, False, page.strong)]
    frame = page.write(box, parts, anchor="ctr", pad=2 * PAD)
    frame.paragraphs[0].runs[0].font.italic = True
    if by:
        line = frame.add_paragraph()
        run = line.add_run()
        run.text, run.font.size = by, Pt(max(size * 2 // 3, 14))
        color = "dk1" if page.strong == "dk2" else page.strong
        run._r.get_or_add_rPr().insert(
            0, parse_xml(paint(color).replace(">", f" {NAMES}>", 1))
        )
        line.space_before = Pt(size * 0.6)


def draw_checks(page, pairs):
    """Five to eight points in two columns of narrow bands."""
    left, top, width, height = page.body
    rows = (len(pairs) + 1) // 2
    wide = (width - GAP) // 2
    tall = min((height - GAP // 2 * (rows - 1)) // rows, 1150000)
    down = (height - rows * tall - (rows - 1) * GAP // 2) // 3
    disc = min(460000, tall * 7 // 10)
    aside = disc + PAD // 3 if page.icons else 0
    size = pair_size(pairs, wide - 90000 - aside, tall)
    fill = page.card
    for place, (_, text) in enumerate(pairs):
        x = left + (place % 2) * (wide + GAP)
        y = top + down + (place // 2) * (tall + GAP // 2)
        color = ink(page.colors, fill)
        frame = page.write(
            (x, y, wide, tall),
            [(text, size, False, color)],
            fill=fill,
            kind="rect",
            anchor="ctr",
        )
        page.shape("rect", (x, y, 80000, tall), ACCENTS[place // 2 % 4])
        push(frame, "lIns", 80000 + aside)
        if aside:
            spot = (x + 80000 + PAD * 2 // 3, y + (tall - disc) // 2, disc, disc)
            page.badge(place, spot, ACCENTS[place // 2 % 4])


def draw_cycle(page, pairs):
    """Stages that lead back to the first: a ring in the middle, the texts on both sides."""
    left, top, width, height = page.body
    count = len(pairs)
    right = (count + 1) // 2
    ring = min(height * 82 // 100, width * 34 // 100)
    x, y = left + (width - ring) // 2, top + (height - ring) // 2
    page.shape("ellipse", (x, y, ring, ring), None, line=page.strong_line(), width=3.5)
    disc = min(760000, ring * 27 // 100)
    # Clockwise: down the right side, then up the left one.
    sides = [(place, 1, place, right) for place in range(right)]
    sides += [
        (place, -1, count - 1 - place, count - right) for place in range(right, count)
    ]
    wide = (width - ring) // 2 - disc // 2 - GAP
    tall = min((height - GAP * (right - 1)) // right, 1500000)
    size = pair_size(pairs, wide, tall)
    centers = {}
    for place, side, row, rows in sides:
        middle = top + height * (2 * row + 1) // (2 * rows)
        rise = (middle - y - ring / 2) / (ring / 2)
        # A disc near the top or the bottom would leave the ring to reach its text.
        rise = max(-0.86, min(0.86, rise))
        reach = math.sqrt(1 - rise * rise) * ring / 2
        centers[place] = (x + ring / 2 + side * reach, y + ring / 2 + rise * ring / 2)
        need = int(pair_height(pairs[place], size, wide) * POINT * 1.1)
        deep = min(tall, max(need, disc))
        box_left = left + width - wide if side > 0 else left
        box_top = min(max(middle - deep // 2, top), top + height - deep)
        page.pair(
            (box_left, box_top, wide, deep),
            *pairs[place],
            size,
            fill=page.card,
            anchor="ctr",
        )
        page.shape(
            "rect",
            (box_left if side > 0 else box_left + wide - 80000, box_top, 80000, deep),
            ACCENTS[place % 4],
        )
    for place in range(count):
        turn_arrow(page, centers[place], centers[(place + 1) % count], (x, y, ring))
    for place, (across, down) in centers.items():
        box = (int(across) - disc // 2, int(down) - disc // 2, disc, disc)
        page.badge(place, box, ACCENTS[place % 4])


def turn_arrow(page, start, end, ring):
    """A small arrow head half-way between two stages, along the ring."""
    x, y, size = ring
    middle = (x + size / 2, y + size / 2)
    first, last = (
        math.atan2(point[1] - middle[1], point[0] - middle[0]) for point in (start, end)
    )
    angle = first + ((last - first) % (2 * math.pi)) / 2
    head = 230000
    spot = (
        int(middle[0] + math.cos(angle) * size / 2) - head // 2,
        int(middle[1] + math.sin(angle) * size / 2) - head // 2,
    )
    # The triangle points up; along the ring, clockwise, it is turned half a right angle more.
    page.shape(
        "triangle",
        (*spot, head, head),
        page.strong_line(),
        turn=math.degrees(angle) + 180,
    )


def draw_branches(page, pairs):
    """Parts of one whole: a large disc on the left, a line to every part."""
    left, top, width, height = page.body
    count = len(pairs)
    hub = min(height * 46 // 100, 2100000)
    middle = top + height // 2
    stem = left + hub + GAP * 3
    x = stem + GAP * 2
    tall = min((height - GAP // 2 * (count - 1)) // count, 1150000)
    start = top + (height - count * tall - (count - 1) * GAP // 2) // 2
    disc = min(520000, tall * 72 // 100)
    room = left + width - x - disc // 2
    size = band_size(pairs, room - disc // 2 - PAD, tall)
    line, thick = page.strong_line(), 28000
    first, last = start + tall // 2, start + (count - 1) * (tall + GAP // 2) + tall // 2
    page.shape(
        "rect", (left + hub, middle - thick // 2, stem - left - hub, thick), line
    )
    page.shape("rect", (stem - thick // 2, first, thick, last - first), line)
    page.shape("ellipse", (left, middle - hub // 2, hub, hub), "accent1", alpha=25)
    edge = hub // 9
    inner = (left + edge, middle - hub // 2 + edge, hub - 2 * edge, hub - 2 * edge)
    page.shape("ellipse", inner, "accent1")
    if page.icons:
        half = hub * 40 // 100
        spot = (left + (hub - half) // 2, middle - half // 2, half, half)
        page.icon(None, spot, ink(page.colors, "accent1"))
    for place, pair in enumerate(pairs):
        y = start + place * (tall + GAP // 2)
        page.shape("rect", (stem, y + tall // 2 - thick // 2, x - stem, thick), line)
        frame = page.write(
            (x + disc // 2, y, room, tall),
            pair_parts(page, pair, size),
            fill=page.card,
            anchor="ctr",
            thin=True,
        )
        push(frame, "lIns", disc // 2)
        page.badge(
            place, (x, y + (tall - disc) // 2, disc, disc), ACCENTS[(place + 1) % 4]
        )


def pair_parts(page, pair, size):
    """The paragraphs of a heading with its text on a card."""
    head, text = pair
    color = ink(page.colors, page.card)
    heading = [(head, size + 2, True, color)] if head else []
    return [*heading, (text, size, False, color)]


def fill_side(page, data, part, on_left):
    """Cover one side of a slide with a picture; the longer way is cut, not stretched."""
    from pptx.util import Emu

    from src.infrastructure.office_create_worker import png_bytes

    wide, tall = style.SLIDE_WIDTH, style.SLIDE_HEIGHT
    data, across, down = png_bytes(data)
    picture = page.slide.shapes.add_picture(
        io.BytesIO(data), Emu(0 if on_left else wide - part), 0, Emu(part), Emu(tall)
    )
    ratio = (across / max(down, 1)) / (part / tall)
    if ratio > 1:
        picture.crop_left = picture.crop_right = (1 - 1 / ratio) / 2
    else:
        picture.crop_top = picture.crop_bottom = (1 - ratio) / 2


def draw_picture_cover(deck, design, item, images):
    """A cover with a picture on its right half and the title on a ground of the design."""
    page = Page(deck, design, PHOTO, item["title"], COVER_SIZES)
    wide, tall = style.SLIDE_WIDTH, style.SLIDE_HEIGHT
    part = wide * 47 // 100
    on_left = photo_on_left(design)
    fill_side(page, images[item["image"]], part, on_left)
    edge = part if on_left else wide - part - 70000
    page.shape("rect", (edge, 0, 70000, tall), "accent1")
    write_subtitle(page.slide.placeholders[2], item["subtitle"], page.page)
    if item["notes"]:
        page.slide.notes_slide.notes_text_frame.text = item["notes"]


def write_subtitle(placeholder, text, page):
    """The lines under the title of a cover, or no box at all."""
    if not text:
        placeholder.element.getparent().remove(placeholder.element)
        return
    placeholder.text = text
    box, sizes = emu(page["subtitle"]), style.SUBTITLE_SIZES
    size = style.fitting_size(text.split("\n"), sizes, box[2], box[3])
    if size != sizes[0]:
        style.set_size(placeholder.text_frame, size)


def fill_list(placeholder, items, box, sizes=style.BODY_SIZES, size=None):
    """Write a list into a placeholder; a short one is spread over its box."""
    from pptx.util import Pt

    from src.infrastructure.office_create_worker import slide_text

    frame, indent = placeholder.text_frame, style.BULLET_INDENT
    slide_text(frame, items)
    size = size or style.fitting_size(items, sizes, box[2], box[3], indent=indent)
    if size != sizes[0]:
        style.set_size(frame, size)
    left = box[3] / POINT - style.text_height(
        items, size, box[2] / POINT, indent=indent
    )
    gap = min(size * 0.9, left * 0.8 / len(items)) if left > 0 else 0
    for paragraph in frame.paragraphs[1:]:
        if gap > size * 0.25:
            paragraph.space_before = Pt(round(gap))


def draw_columns(page, item):
    """Two lists, each on its own panel with a colored edge."""
    item = item | {key: column_texts(item, key) for key in ("left", "right")}
    sides = halves(page.body)
    sizes = [
        style.fitting_size(
            item[key],
            style.BODY_SIZES[2:],
            box[2] - 2 * PAD,
            box[3] - 2 * PAD,
            indent=style.BULLET_INDENT,
        )
        for key, box in zip(("left", "right"), sides)
    ]
    # Panels as tall as the longer list needs, not empty down to the edge of the slide.
    size, room = min(sizes), (sides[0][2] - 2 * PAD) / POINT
    need = max(
        style.text_height(item[key], size, room, indent=style.BULLET_INDENT)
        + size * 0.9 * len(item[key])
        for key in ("left", "right")
        if item[key]
    )
    tall = min(page.body[3], max(int(need * POINT) + 3 * PAD, page.body[3] * 55 // 100))
    down = (page.body[3] - tall) // 3
    sides = [(box[0], box[1] + down, box[2], tall) for box in sides]
    for place, (key, box) in enumerate(zip(("left", "right"), sides)):
        placeholder = page.slide.placeholders[place + 1]
        if not item[key]:
            placeholder.element.getparent().remove(placeholder.element)
            continue
        fill = page.card
        left, top, width, height = box
        inner = (left + PAD, top + PAD, width - 2 * PAD, height - 2 * PAD)
        style.place(placeholder, *inner)
        fill_list(placeholder, item[key], inner, size=size)
        if "heads" in item:
            style.head_first(placeholder.text_frame)
        for kind, where, color in (
            ("rect", (left, top, width, 80000), ACCENTS[place]),
            ("rect", box, fill),
        ):
            page.shape(kind, where, color, behind=True)


def draw_picture(page, item, images, form):
    """A picture beside the points: one drawn for the slide fills its side to the edge."""
    from src.infrastructure.office_create_worker import place_picture

    wide = style.SLIDE_WIDTH
    body = page.slide.placeholders[1]
    title, room = emu(page.page["title"]), page.body
    margin = title[0]
    part = wide * 39 // 100
    on_left = form == "picture_left"
    x = part + 420000 if on_left else margin
    width = wide - part - 420000 - margin
    if not item.get("fill_image"):
        x, width = room[0], room[2] * 55 // 100
        place_picture(
            page.slide,
            images[item["image"]],
            (x + width + GAP, room[1]),
            (room[2] - width - GAP, room[3]),
        )
    else:
        fill_side(page, images[item["image"]], part, on_left)
        head = (x, title[1], width, title[3])
        style.place(page.head, *head)
        page.fit_title(head, TITLE_SIZES)
    box = (x, room[1], width, room[3])
    style.place(body, *box)
    fill_list(body, item["bullets"], box)


def column_widths(rows, width):
    """The widths of the columns: a column of numbers gets less room than one of sentences."""
    count = max(len(row) for row in rows)
    needs = []
    for column in range(count):
        cells = [row[column] for row in rows if column < len(row)]
        words = max(
            (style.text_width(word) for cell in cells for word in cell.split()),
            default=1,
        )
        longest = max(style.text_width(cell) for cell in cells)
        needs.append(max(words, min(longest, 14), 2.5) + 1)
    return [int(width * need / sum(needs)) for need in needs]


def table_size(rows, widths, height):
    """The largest font size at which the table fits, and the height of each row."""
    for size in TABLE_SIZES:
        heights = [
            max(
                style.text_height([cell], size, room / POINT, bold=number == 0)
                for cell, room in zip(row, widths)
            )
            for number, row in enumerate(rows)
        ]
        if sum(heights) <= height / POINT:
            break
    return size, [int(value * POINT) for value in heights]


def draw_table(page, rows):
    """A table in the colors of the design; the first row is its heading."""
    left, top, width, height = page.body
    widths = column_widths(rows, width)
    size, heights = table_size(rows, widths, height)
    count = len(widths)
    # A small table gets taller rows instead of an empty slide under it.
    spare = min(max(height - sum(heights), 0) // len(rows), 330000)
    heights = [value + spare for value in heights]
    from pptx.util import Emu

    table = page.slide.shapes.add_table(
        len(rows), count, left, top, width, Emu(sum(heights))
    ).table
    for column, room in enumerate(widths):
        table.columns[column].width = Emu(room)
    colors, soft = page.colors, page.design["card"]["fill"]
    for number, row in enumerate(rows):
        table.rows[number].height = Emu(heights[number])
        fill = "accent1" if number == 0 else soft if number % 2 else "lt1"
        for column in range(count):
            cell = table.cell(number, column)
            cell.text = row[column] if column < len(row) else ""
            style.set_size(cell.text_frame, size)
            properties = cell._tc.get_or_add_tcPr()
            properties.set("anchor", "ctr")
            properties.append(parse_xml(paint(fill).replace(">", f" {NAMES}>", 1)))
            for paragraph in cell.text_frame.paragraphs:
                for run in paragraph.runs:
                    run.font.bold = number == 0
                    color = paint(ink(colors, fill)).replace(">", f" {NAMES}>", 1)
                    run._r.get_or_add_rPr().insert(0, parse_xml(color))


def draw_chart_page(page, item):
    """The chart of a slide, with its few points in a panel beside it."""
    from src.infrastructure.deck_charts import draw_chart, with_points

    box = tuple(map(int, page.body))
    if item["points"]:
        box, side = with_points(box, GAP)
        size = style.fitting_size(
            item["points"], CARD_SIZES, side[2] - 2 * PAD, side[3] - 2 * PAD
        )
        fill = page.card
        color = ink(page.colors, fill) if fill else "dk1"
        page.write(
            side,
            [(point, size, False, color) for point in item["points"]],
            fill=fill,
            anchor="ctr",
        )
    draw_chart(page.slide, item["chart"], box, colors=page.colors)


DRAWN = {
    "cards": draw_cards,
    "tiles": draw_cards,
    "rows": draw_rows,
    "steps": draw_steps,
    "numbers": draw_numbers,
    "quote": draw_quote,
    "checks": draw_checks,
    "cycle": draw_cycle,
    "branches": draw_branches,
}


def draw_deck(deck, plan, images):
    """Draw every slide of a plan that names a design."""
    from src.infrastructure.office_create_worker import place_picture

    design, slides = plan["design"], plan["slides"]
    prepare(deck, design)
    forms = deck_forms(slides)
    for item, (form, pairs), tone in zip(slides, forms, deck_tones(slides, forms)):
        if form == "title" and "image" in item:
            draw_picture_cover(deck, design, item, images)
            continue
        if form == "title":
            page = Page(deck, design, COVER, item["title"], COVER_SIZES)
            write_subtitle(page.slide.placeholders[1], item["subtitle"], page.page)
        elif form == "split":
            page = Page(deck, design, SPLIT, item["title"], SPLIT_SIZES)
            fill_list(page.slide.placeholders[1], item["bullets"], page.body)
        elif form == "list" or form.startswith("picture"):
            page = Page(deck, design, PAGE, item["title"], TITLE_SIZES)
            if form == "list":
                fill_list(page.slide.placeholders[1], item["bullets"], page.body)
            else:
                draw_picture(page, item, images, form)
        elif form == "two_column":
            page = Page(deck, design, COLUMNS, item["title"], TITLE_SIZES)
            draw_columns(page, item)
        else:
            icons = item.get("icons", ())
            page = Page(
                deck, design, TITLE_ONLY, item["title"], TITLE_SIZES, tone, icons
            )
            if form == "table":
                draw_table(page, item["table"])
            elif form == "chart":
                draw_chart_page(page, item)
            elif form == "image":
                left, top, width, height = page.body
                place_picture(
                    page.slide, images[item["image"]], (left, top), (width, height)
                )
            else:
                DRAWN[form](page, pairs)
        if item["notes"]:
            page.slide.notes_slide.notes_text_frame.text = item["notes"]
