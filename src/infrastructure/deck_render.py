"""Draw a slide deck in one of the designs of the library (ADR-236).

The design's background, shapes and text boxes go into the layouts, so a slide the user adds
later looks the same. What belongs to one slide (cards, steps, numbers) is drawn on the slide as
plain shapes with their own text, which stay editable.
"""

import io

from lxml import etree
from pptx.oxml import parse_xml

from src.application.services.deck_design import ink
from src.application.services.deck_forms import deck_forms
from src.infrastructure import deck_style as style
from src.infrastructure.deck_style import A, NAMES, P, POINT
from src.infrastructure.office_theme import edit_theme, name_theme_font

COVER, PAGE, SPLIT, COLUMNS, TITLE_ONLY = 0, 1, 2, 3, 5
# Font sizes in points, largest first.
COVER_SIZES = (54, 48, 44, 40, 36, 32, 28, 24, 20)
SPLIT_SIZES = (36, 32, 28, 24, 20, 18, 16)
TITLE_SIZES = (34, 30, 28, 24, 20, 18, 16)
CARD_SIZES = (26, 24, 22, 20, 18, 16, 15, 14, 13, 12, 11, 10, 9)
TABLE_SIZES = (22, 20, *style.TABLE_SIZES)
NUMBER_SIZES = (72, 66, 60, 54, 48, 40, 34, 28, 24, 20)
QUOTE_SIZES = (36, 32, 28, 26, 24, 22, 20, 18, 16)
GAP, PAD = 230000, 150000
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

    def __init__(self, deck, design, layout, title, sizes):
        self.design, self.colors = design, design["colors"]
        self.slide = deck.slides.add_slide(deck.slide_layouts[layout])
        self.tree = self.slide.shapes._spTree
        page = {COVER: "cover", SPLIT: "split"}.get(layout, "page")
        self.page = design[page]
        self.body = emu(self.page.get("body", self.page["title"]))
        self.head = self.slide.shapes.title
        self.head.text = title
        self.fit_title(emu(self.page["title"]), sizes)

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
        self, box, parts, *, fill=None, anchor="t", align="l", pad=PAD, kind=None
    ):
        """Draw a text box; ``parts`` are (text, size, bold, color) paragraphs."""
        from pptx.util import Pt

        look = kind or ("rect" if fill is None else self.design["card"]["shape"])
        extras = {"adjust": [7000]} if look == "roundRect" else {}
        line = self.design["card"]["line"] if fill and not kind else None
        frame = self.shape(look, box, fill, line=line, text=True, **extras).text_frame
        properties = frame._txBody.bodyPr
        properties.set("anchor", anchor)
        for side in ("lIns", "rIns", "tIns", "bIns"):
            properties.set(side, str(pad if side in ("lIns", "rIns") else pad // 2))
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


def pair_height(pair, size, width, pad=PAD):
    """Points of height that a heading and its text need in a box of this width."""
    head, text = pair
    room = (width - 2 * pad) / POINT + style.SIDE_INSET
    tall = style.text_height([text], size, room)
    if head:
        tall += style.text_height([head], size + 2, room, bold=True) - style.TOP_INSET
        tall += size * 0.3
    return tall + pad / POINT - style.TOP_INSET / 2


def pair_size(pairs, width, height, pad=PAD, sizes=CARD_SIZES):
    """The largest size at which every heading with its text fits one box."""
    for size in sizes:
        if all(pair_height(pair, size, width, pad) <= height / POINT for pair in pairs):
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
    mark = card["mark"]
    above = {"number": 560000, "bar": 90000}.get(mark, 0)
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
        fill = card["fill"]
        color = ink(page.colors, fill)
        parts = [(head, size + 2, True, color)] if head else []
        frame = page.write(
            (left, top, width, height), [*parts, (text, size, False, color)], fill=fill
        )
        if above:
            frame._txBody.bodyPr.set("tIns", str(above + PAD // 2))
        if aside:
            frame._txBody.bodyPr.set("lIns", str(aside + PAD))
        if mark == "bar":
            page.shape("rect", (left, top, width, 80000), accent)
        elif mark == "side":
            page.shape("rect", (left, top, 80000, height), accent)
        elif mark == "number":
            spot = (left + PAD, top + PAD, 400000, 400000)
            label = [(str(place + 1), 16, True, ink(page.colors, accent))]
            page.write(
                spot,
                label,
                fill=accent,
                kind="ellipse",
                anchor="ctr",
                align="ctr",
                pad=0,
            )


def draw_rows(page, pairs):
    """One band for each point: the heading on a colored field, the text beside it."""
    left, top, width, height = page.body
    count, first = len(pairs), width * 3 // 10
    tall = min((height - GAP // 2 * (count - 1)) // count, 1000000)
    down = (height - count * tall - (count - 1) * GAP // 2) // 3
    heads = pair_size([("", head) for head, _ in pairs], first, tall)
    texts = pair_size([("", text) for _, text in pairs], width - first, tall)
    fill = page.design["card"]["fill"]
    for place, (head, text) in enumerate(pairs):
        y = top + down + place * (tall + GAP // 2)
        accent = ACCENTS[place % 2]
        color, light = ink(page.colors, fill), ink(page.colors, accent)
        page.write(
            (left, y, first, tall),
            [(head, min(heads, 20), True, light)],
            fill=accent,
            kind="rect",
            anchor="ctr",
        )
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
    dot = 420000

    def mark(place, x, y):
        accent = ACCENTS[place % 4]
        label = [(str(place + 1), 16, True, ink(page.colors, accent))]
        page.write(
            (x, y, dot, dot),
            label,
            fill=accent,
            kind="ellipse",
            anchor="ctr",
            align="ctr",
            pad=0,
        )

    if count <= 5 and longest <= 110:
        wide = (width - GAP * (count - 1)) // count
        start = top + (height // 6)
        page.shape("rect", (left, start + dot // 2 - 19050, width, 38100), "accent1")
        under = start + dot + PAD
        room = top + height - under
        size = pair_size(pairs, wide, room, PAD // 2)
        tall = int(
            max(pair_height(pair, size, wide, PAD // 2) for pair in pairs) * POINT
        )
        tall = min(room, int(tall * 1.15) + PAD)
        fill = page.design["card"]["fill"]
        for place, (head, text) in enumerate(pairs):
            x = left + place * (wide + GAP)
            mark(place, x + PAD // 2, start)
            page.pair((x, under, wide, tall), head, text, size, fill=fill, pad=PAD // 2)
        return
    tall = min((height - GAP // 3 * (count - 1)) // count, 1000000)
    x, room = left + dot + PAD, width - dot - PAD
    # The headings stand beside their texts, which leaves both a readable size.
    first = room * 22 // 100 if any(head for head, _ in pairs) else 0
    size = pair_size([("", text) for _, text in pairs], room - first, tall)
    heads = pair_size([("", head) for head, _ in pairs], first or room, tall)
    fill = page.design["card"]["fill"]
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
    fill = page.design["card"]["fill"]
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
    parts = [(words, size, False, "dk2")]
    frame = page.write(box, parts, anchor="ctr", pad=2 * PAD)
    frame.paragraphs[0].runs[0].font.italic = True
    if by:
        line = frame.add_paragraph()
        run = line.add_run()
        run.text, run.font.size = by, Pt(max(size * 2 // 3, 14))
        run._r.get_or_add_rPr().insert(
            0, parse_xml(paint("dk1").replace(">", f" {NAMES}>", 1))
        )
        line.space_before = Pt(size * 0.6)


def draw_checks(page, pairs):
    """Five to eight points in two columns of narrow bands."""
    left, top, width, height = page.body
    rows = (len(pairs) + 1) // 2
    wide = (width - GAP) // 2
    tall = min((height - GAP // 2 * (rows - 1)) // rows, 1150000)
    down = (height - rows * tall - (rows - 1) * GAP // 2) // 3
    size = pair_size(pairs, wide - 90000, tall)
    fill = page.design["card"]["fill"]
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
        frame._txBody.bodyPr.set("lIns", str(PAD + 80000))
        page.shape("rect", (x, y, 80000, tall), ACCENTS[place // 2 % 4])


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
        fill = page.design["card"]["fill"]
        left, top, width, height = box
        inner = (left + PAD, top + PAD, width - 2 * PAD, height - 2 * PAD)
        style.place(placeholder, *inner)
        fill_list(placeholder, item[key], inner, size=size)
        for kind, where, color in (
            ("rect", (left, top, width, 80000), ACCENTS[place]),
            ("rect", box, fill),
        ):
            page.shape(kind, where, color, behind=True)


def draw_picture(page, item, images, form):
    """A picture beside the points: one drawn for the slide fills its side to the edge."""
    from pptx.util import Emu

    from src.infrastructure.office_create_worker import place_picture, png_bytes

    wide, tall = style.SLIDE_WIDTH, style.SLIDE_HEIGHT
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
        data, across, down = png_bytes(images[item["image"]])
        picture = page.slide.shapes.add_picture(
            io.BytesIO(data),
            Emu(0 if on_left else wide - part),
            0,
            Emu(part),
            Emu(tall),
        )
        # Cut the longer side, so the picture is not stretched.
        ratio = (across / max(down, 1)) / (part / tall)
        if ratio > 1:
            picture.crop_left = picture.crop_right = (1 - 1 / ratio) / 2
        else:
            picture.crop_top = picture.crop_bottom = (1 - ratio) / 2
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
        fill = page.design["card"]["fill"]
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
}


def draw_deck(deck, plan, images):
    """Draw every slide of a plan that names a design."""
    from src.infrastructure.office_create_worker import place_picture

    design, slides = plan["design"], plan["slides"]
    prepare(deck, design)
    for item, (form, pairs) in zip(slides, deck_forms(slides)):
        if form == "title":
            page = Page(deck, design, COVER, item["title"], COVER_SIZES)
            subtitle = page.slide.placeholders[1]
            if item["subtitle"]:
                subtitle.text = item["subtitle"]
                box = emu(design["cover"]["subtitle"])
                sizes, lines = style.SUBTITLE_SIZES, item["subtitle"].split("\n")
                size = style.fitting_size(lines, sizes, box[2], box[3])
                if size != sizes[0]:
                    style.set_size(subtitle.text_frame, size)
            else:
                subtitle.element.getparent().remove(subtitle.element)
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
            page = Page(deck, design, TITLE_ONLY, item["title"], TITLE_SIZES)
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
