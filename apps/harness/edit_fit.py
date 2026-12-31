"""Keep a rewritten slide box inside its frame (ADR-253).

2026-12-31: three sentences written into the small card "Địa chỉ" ran over the edge of the slide,
and the new line under a bold heading was bold too. The host measures the new text with the same
tables that lay out a new deck, lets the text shrink down to a size that can still be read, and
drops the last lines the plan added when even that does not fit.
"""

import io
import re
from difflib import SequenceMatcher

from src.application.services.file_claim_guard import fold
from src.infrastructure.deck_style import POINT, SIDE_INSET, TOP_INSET, text_height

# A card of a wide deck is set in 26 to 28 points; below 16 nobody in the room can read it.
SMALLEST, DEFAULT = 16.0, 18.0
FINE_PRINT = 12.0
TITLE_CHARS, TITLE_SMALLEST = 60, 22.0
# How many places of one font size the planner is told.
MOST_PLACES = 40
LEAST_GAP = 6.0
MARK = re.compile(r"^\s*[-–•*]\s+")
BLANK = re.compile(r"[.…_\s]*(?:…|\.{3}|___)[.…_\s]*")
BAND_SIZES, MARGIN = (20, 18, 16), 12 * POINT
SCALES = tuple(step / 20 for step in range(20, 6, -1))
SIZE = "a:lvl1pPr/a:defRPr/@sz"


def base_size(shape, slide):
    """The font size of a placeholder in points, looked up through its layout and master."""
    places = [shape._element.xpath(f".//a:lstStyle/{SIZE}")]
    if shape.is_placeholder:
        number = shape.placeholder_format.idx
        for held in slide.slide_layout.placeholders:
            if held.placeholder_format.idx == number:
                places.append(held._element.xpath(f".//a:lstStyle/{SIZE}"))
        style = "titleStyle" if number == 0 else "bodyStyle"
        master = slide.slide_layout.slide_master._element
        places.append(master.xpath(f".//p:txStyles/p:{style}/{SIZE}"))
    return next((int(found[0]) / 100 for found in places if found), DEFAULT)


def line_sizes(shape, base, lines):
    """(line, size, bold, kept) of each new line, in the format it takes over from the old ones."""
    old = [
        (
            paragraph.text,
            next((r.font.size.pt for r in paragraph.runs if r.font.size), base),
            any(r.font.bold for r in paragraph.runs),
        )
        for paragraph in shape.text_frame.paragraphs
    ]
    matcher = SequenceMatcher(None, [item[0] for item in old], lines, autojunk=False)
    told = []
    for kind, a, b, c, d in matcher.get_opcodes():
        for index in range(c, d):
            source = a + index - c if kind != "insert" and a + index - c < b else -1
            told.append((lines[index], *old[source][1:], kind == "equal"))
    return told


def height(items, width, scale):
    """The height in points of lines of several sizes, measured one by one."""
    # text_height adds the margins of a frame, which frame_of has already taken off.
    return sum(
        text_height([line or " "], size * scale, width + SIDE_INSET, bold=bold)
        - TOP_INSET
        for line, size, bold, _ in items
    )


def gap_of(shape):
    """The most space in points above one line of a shape; the tables of letters leave it out."""
    spaces = [paragraph.space_before for paragraph in shape.text_frame.paragraphs]
    return max([space.pt for space in spaces if hasattr(space, "pt")], default=0.0)


def gap_for(shape, base, text, scale):
    """The space above each line that still leaves the text in its box; None to keep the old.

    A line more in a list with wide gaps ran over the edge of the slide (2026-12-31).
    """
    old, lines = gap_of(shape), text.split("\n")
    if not old or len(lines) < 2:
        return None
    width, room = frame_of(shape)
    left = room * 0.9 - height(line_sizes(shape, base, lines), width, scale)
    gap = max(min(LEAST_GAP, old), left / (len(lines) - 1))
    return round(gap, 1) if gap < old else None


def frame_of(shape):
    """(width, height) in points that the text of a shape may take."""
    frame = shape.text_frame
    margins = (
        (frame.margin_left, frame.margin_right),
        (
            frame.margin_top,
            frame.margin_bottom,
        ),
    )
    return tuple(
        (side - sum(margin)) / POINT
        for side, margin in zip((shape.width, shape.height), margins)
    )


def given(line, heard):
    """Whether most words of a line are the user's own; such a line is never dropped."""
    words = re.findall(r"\w+", fold(line))
    said = set(re.findall(r"\w+", fold(" ".join(heard))))
    return bool(words) and 2 * sum(word in said for word in words) > len(words)


def free_band(slide, text, taken=()):
    """((left, top, width, height), size) of an empty strip of the slide for ``text``, or None.

    The strip right under the title comes first: an introduction reads best there.
    """
    title = slide.shapes.title
    if title is None or not title.width:
        return None
    left, right = title.left, title.left + title.width
    deck = slide.part.package.presentation_part.presentation
    used = [
        (shape.top, shape.top + shape.height)
        for shape in slide.shapes
        if shape.height and shape.left < right and shape.left + shape.width > left
    ] + [(top, top + height) for _, top, _, height in taken]
    end = title.top + title.height
    bottom = deck.slide_height - MARGIN
    lines = text.split("\n")
    for top, under in sorted([*used, (bottom, bottom)]):
        if top - end > MARGIN and end >= title.top + title.height:
            room = (top - end - MARGIN) / POINT
            for size in BAND_SIZES:
                need = text_height(lines, size, title.width / POINT) * 1.1
                if need <= room:
                    place = end + (MARGIN // 2 if room > need else 0)
                    return (left, place, title.width, int(need * POINT)), size
        end = max(end, under)
    return None


def shrunk(shape, slide, text, smallest):
    """The scale at which a box holds the whole text in letters of this size, or None."""
    base, lines = base_size(shape, slide), str(text).split("\n")
    width, room = frame_of(shape)
    items = line_sizes(shape, base, lines)
    least = min(size for _, size, _, _ in items)
    for scale in SCALES:
        if scale < 1 and least * scale < min(smallest, least):
            return None
        if height(items, width, scale) <= room * 0.95:
            return scale
    return None


def filled(shape, text):
    """The new text of a box without the open "……" line that its new lines have filled."""
    old = [line.strip() for line in shape.text_frame.text.split("\n")]
    lines = str(text).split("\n")
    if shape.is_placeholder and not any(MARK.match(line) for line in old):
        # The box draws a bullet for each line itself: "• - Mua 2 tặng 1" had two.
        lines = [MARK.sub("", line) for line in lines]
    if all(old):
        # Empty lines between the points became bullets without a text.
        lines = [line for line in lines if line.strip()] or lines
    if not any(BLANK.fullmatch(line) for line in old):
        # An open line where there was none says nothing.
        kept = [line for line in lines if not BLANK.fullmatch(line.strip())]
        lines = kept or lines
    # "Địa chỉ: 12 Lê Lợi" over the open line is the bold heading with the answer in it: the
    # answer belongs on the open line, in the plain letters of that line.
    for heading, under in zip(old, old[1:]):
        for number, line in enumerate(lines):
            rest = line.strip()[len(heading) :]
            if not heading or BLANK.fullmatch(heading) or not BLANK.fullmatch(under):
                continue
            if line.strip().startswith(heading) and re.match(r"\s*[:–-]\s*\w", rest):
                below = lines[number + 1 : number + 2]
                step = 2 if below and BLANK.fullmatch(below[0].strip()) else 1
                lines[number : number + step] = [heading, rest.strip(" :–-")]
                break
    text = "\n".join(lines)
    open_lines = [n for n, line in enumerate(lines) if BLANK.fullmatch(line.strip())]
    words = " ".join(line for line in old if not BLANK.fullmatch(line))
    new = " ".join(line for n, line in enumerate(lines) if n not in open_lines)
    held, told = re.findall(r"\w+", words), re.findall(r"\w+", new)
    more = len(told) - len(held)
    if (
        not open_lines
        or more < 1
        or any(word not in told for word in held)
        or len(open_lines) < sum(bool(BLANK.fullmatch(line)) for line in old)
    ):
        return str(text)
    # One line for one blank; a text put behind the heading fills one as well.
    count = max(1, len(lines) - len(old))
    gone = set(open_lines[:count])
    return "\n".join(line for n, line in enumerate(lines) if n not in gone)


def without_title(shape, slide, text, titles=()):
    """The text of a body without the new lines that only say the title of the page again.

    "Chương trình khuyến mãi tháng 1" stood over the list and as its first point, also after
    an edit that only added a telephone number (measured 2026-12-31).
    """
    title = slide.shapes.title
    if title is None or shape == title or not shape.is_placeholder:
        return text

    def bare(line):
        return " ".join(re.findall(r"\w+", fold(line)))

    whole = [*titles] or [title.text_frame.text]
    said = {bare(name) for name in whole}
    said |= {bare(part) for name in whole for part in re.split(r"[:–]", name)}
    held = {bare(paragraph.text) for paragraph in shape.text_frame.paragraphs}
    lines = str(text).split("\n")
    kept = [line for line in lines if bare(line) not in said - held or not bare(line)]
    return "\n".join(kept) if any(bare(line) for line in kept) else text


def one_title(shape, slide, text):
    """The text of a title on one line: "Khuyến mãi tháng 1: Mua 2 tặng 1".

    Two lines in the frame of a title came out in letters half as large (2026-12-31).
    """
    lines = [line.strip() for line in str(text).split("\n") if line.strip()]
    if shape != slide.shapes.title or len(lines) <= len(shape.text_frame.paragraphs):
        return text
    whole = ": ".join(lines)
    if len(whole) > TITLE_CHARS or any(
        line.endswith((":", ".", "!")) for line in lines
    ):
        return text
    return whole


def free_right(shape, slide):
    """Where the frame of a title ends, or where a mark in the corner of the slide begins."""
    left, top = shape.left, shape.top
    right, under = left + shape.width, top + shape.height
    for other in (*slide.shapes, *slide.slide_layout.shapes):
        if (
            other.is_placeholder
            or other.left is None
            or other.shape_id == shape.shape_id
        ):
            continue
        if other.top < under and other.top + other.height > top:
            if left + shape.width // 2 < other.left < right:
                right = other.left
    return right


def beside_mark(op, slides):
    """A title set to the middle or the right, in a frame that ends before a mark.

    A centred title ran up to the disc in the corner of its slide (measured 2026-12-31).
    """
    number = op.get("slide")
    if op.get("align") not in ("center", "right") or number >= len(slides):
        return op
    shape = shape_of(slides[number], op["shape"])
    if shape is None or shape != slides[number].shapes.title:
        return op
    free = free_right(shape, slides[number]) - shape.left
    return {**op, "wide": free} if free < shape.width else op


def title_scale(shape, slide, text):
    """(scale, width or None) with which a new title stands left of a mark in its frame.

    "Chương trình khuyến mãi tháng 1" ran into the ring in the corner and left a "1" alone on
    its second line (measured 2026-12-31). One line comes first, then two in a narrower box.
    """
    old = shape.text_frame.text.replace("\v", " ")
    left, right = shape.left, free_right(shape, slide)
    base = base_size(shape, slide)
    items = line_sizes(shape, base, [text])
    # The tables of letters are a little too narrow for bold ones.
    room = ((right - left) / POINT - SIDE_INSET) * 0.93
    if right == left + shape.width:
        # Without a mark a title may take as many lines as the one it replaces.
        before = height(line_sizes(shape, base, [old]), room, 1.0)
        if height(items, room, 1.0) <= before * 1.05:
            return 1.0, None
    for scale in SCALES:
        if items[0][1] * scale < TITLE_SMALLEST:
            break
        if height(items, room, scale) < items[0][1] * scale * 1.9:
            return scale, None
    if right < left + shape.width:
        for scale in SCALES:
            size = items[0][1] * scale
            if size < TITLE_SMALLEST - 2:
                break
            need = height(items, room, scale)
            if need < size * 3 and need <= frame_of(shape)[1] * 0.95:
                return scale, right - left
    return 1.0, None


def row_of(shape, slide):
    """The boxes with text that stand in one row with ``shape`` and are as high: its cards."""
    if shape.is_placeholder:
        return []
    near = POINT * 3
    return [
        other
        for other in slide.shapes
        if other.has_text_frame
        and not other.is_placeholder
        and other.text_frame.text.strip()
        and abs(other.top - shape.top) < near
        and abs(other.height - shape.height) < near
        and abs(other.width - shape.width) < near
    ]


def room_below(cards, slide):
    """How far, in EMU, a row of cards can grow before it meets another shape or the edge."""
    deck = slide.part.package.presentation_part.presentation
    bottom = max(card.top + card.height for card in cards)
    left = min(card.left for card in cards)
    right = max(card.left + card.width for card in cards)
    own = {card.shape_id for card in cards}
    tops = [
        shape.top
        for shape in slide.shapes
        if shape.shape_id not in own
        and shape.top >= bottom - POINT
        and shape.left < right
        and shape.left + shape.width > left
    ]
    return max(0, min([deck.slide_height - 2 * MARGIN, *tops]) - MARGIN - bottom)


def grown_rows(ops, slides, page_of):
    """{number of an op: {"fit", "grow", ...}}: one size of letters for a whole row of cards.

    Three cards of a row came out in 26, 13 and 12 points, and the text of the fourth stood
    outside its card (measured 2026-12-31). The row gets higher and shares one size.
    """
    rows = {}
    for number, op in enumerate(ops):
        page = page_of(op)
        shape = shape_of(slides[page], op["shape"]) if page is not None else None
        cards = row_of(shape, slides[page]) if shape is not None else []
        if len(cards) > 1:
            key = page, op["slide"], min(card.shape_id for card in cards)
            rows.setdefault(key, (cards, {}))[1][shape.shape_id] = number
    found = {}
    for (page, _, _), (cards, wanted) in rows.items():
        slide = slides[page]
        texts = {
            card.shape_id: ops[wanted[card.shape_id]]["text"]
            if card.shape_id in wanted
            else card.text_frame.text
            for card in cards
        }
        more = room_below(cards, slide) / POINT
        made = [
            (
                line_sizes(
                    card, base_size(card, slide), texts[card.shape_id].split("\n")
                ),
                card,
            )
            for card in cards
        ]
        least = min(size for items, _ in made for _, size, _, _ in items)
        for scale in SCALES:
            if scale < 1 and least * scale < min(FINE_PRINT, least):
                break
            need = max(
                height(items, frame_of(card)[0], scale) * 1.2 - frame_of(card)[1]
                for items, card in made
            )
            if need <= more:
                add = int(min(more, need + 12) * POINT) if need > 0 else 0
                sizes = {card.shape_id: card.height + add for card in cards}
                same = [c.shape_id for c in cards if c.shape_id not in wanted]
                for place in wanted.values():
                    found[place] = {"scale": scale}
                # The first of them also resizes the cards and the letters of the others.
                if add or scale < 1:
                    first = min(wanted.values())
                    found[first] |= {"grow": sizes, "same": same}
                break
    return found


def fitted_text(shape, slide, text, heard=(), spill=False):
    """(text, scale, base size) with which a box holds ``text``; (None, 1, base) when it can not.

    With ``spill`` every new line may leave, because it goes elsewhere on the slide.
    """
    base, lines = base_size(shape, slide), str(text).split("\n")
    width, room = frame_of(shape)
    held = [paragraph.text for paragraph in shape.text_frame.paragraphs]
    # A line may carry some space above it, which no table here knows.
    room *= 0.9
    # A frame that was too full, or grows with its text, sets no limit of its own.
    room = max(room, height(line_sizes(shape, base, held), width, 1.0))
    least_gap = min(LEAST_GAP, gap_of(shape))
    while lines:
        items = line_sizes(shape, base, lines)
        smallest = min(size for _, size, _, _ in items)
        for scale in SCALES:
            if scale < 1 and smallest * scale < min(SMALLEST, smallest):
                break
            if height(items, width, scale) + least_gap * (len(lines) - 1) <= room:
                return "\n".join(lines), scale, base
        added = [
            index
            for index, item in enumerate(items)
            if not item[3] and not given(item[0], heard)
        ]
        # At least one new line stays: without any the box would be as it was.
        if not added or not spill and sum(not item[3] for item in items) < 2:
            return None, 1.0, base
        del lines[added[-1]]
    return None, 1.0, base


def word_size(paragraph, document):
    """The font size of a Word paragraph in points: its runs, its styles, then the default."""
    held = [run.font.size for run in paragraph.runs if run.font.size]
    style = paragraph.style
    while not held and style is not None:
        held = [style.font.size] if style.font.size else []
        style = style.base_style
    if held:
        return held[0].pt
    half = document.styles.element.xpath("w:docDefaults/w:rPrDefault/w:rPr/w:sz/@w:val")
    return int(half[0]) / 2 if half else 10.0


def sizes_of(suffix, content):
    """{place: font size} of a file; a place is (slide, label), a block or (sheet, row)."""
    stream, held = io.BytesIO(content), {}
    if suffix == "pptx":
        from pptx import Presentation

        for number, slide in enumerate(Presentation(stream).slides):
            for shape in slide.shapes:
                if shape.has_text_frame and shape.text_frame.text.strip():
                    kind = (
                        f"ph{shape.placeholder_format.idx}"
                        if shape.is_placeholder
                        else ""
                    )
                    lines = shape.text_frame.text.split("\n")
                    sizes = line_sizes(shape, base_size(shape, slide), lines)
                    size = max(item[1] for item in sizes)
                    held[(number, kind or f"s{shape.shape_id}")] = size
    elif suffix == "docx":
        import aevra_office
        from docx import Document

        document = Document(stream)
        for number, block in enumerate(aevra_office.blocks(document)):
            lines = [block] if hasattr(block, "_p") else []
            if not lines:
                rows = range(len(block.rows))
                cells = [c for n in rows for c in aevra_office.table_cells(block, n)]
                lines = [line for cell in cells for line in cell.paragraphs]
            line = next((line for line in lines if line.text.strip()), None)
            if line is not None:
                held[number] = word_size(line, document)
    elif suffix == "xlsx":
        import openpyxl

        for sheet in openpyxl.load_workbook(stream).worksheets:
            for row in sheet.iter_rows():
                sizes = [cell.font.sz for cell in row if cell.value is not None]
                if sizes and sizes[0]:
                    held[(sheet.title, row[0].row)] = float(sizes[0])
    return held


def size_note(suffix, content):
    """The font sizes that a file has now, for a request that names no number.

    "Cho chữ to lên" needs the size it is to grow from, which the outline does not show.
    """
    held, lines = {}, []
    for place, size in sizes_of(suffix, content).items():
        if suffix == "pptx":
            shown = f"[{place[0]}] {place[1]}"
        else:
            shown = f"[{place}]" if suffix == "docx" else f"{place[0]}!{place[1]}"
        held.setdefault(size, []).append(shown)
    for size, places in sorted(held.items()):
        shown = ", ".join(places[:MOST_PLACES])
        shown += ", …" if len(places) > MOST_PLACES else ""
        lines.append(f"- cỡ {size:g}: {shown}")
    return (
        "Cỡ chữ hiện nay (pt), chỉ để tham khảo:\n" + "\n".join(lines) if lines else ""
    )


LARGER = re.compile(
    r"\b(?:(?:to|lon) (?:\w+ ){0,2}(?:len|hon|ra)|(?:nho|be) qua|phong to|tang|larger|bigger)\b"
)
SMALLER = re.compile(
    r"\b(?:(?:nho|be) (?:\w+ ){0,2}(?:lai|hon|di|xuong)|(?:to|lon) qua|thu nho|giam|smaller)\b"
)


def as_asked(ops, suffix, content, said):
    """The plan with sizes that really go up or down when the user named no number.

    "Chữ trang 3 nhỏ quá, cho to lên" was planned with the size it already had, and the
    answer said that it had been changed (measured 2026-12-31).
    """
    plain = fold(said)
    up, down = bool(LARGER.search(plain)), bool(SMALLER.search(plain))
    if up == down or not any("size" in op for op in ops):
        return ops
    held, made = sizes_of(suffix, content), []
    if len(ops) == 1 and "end" in ops[0]:
        # The whole text: its lines grow by the same step, seen from the size most of them have.
        counts = [size for size in held.values()]
        body = max(set(counts), key=counts.count)
        size, asked = ops[0]["size"], re.findall(r"\d+", plain)
        if f"{size:g}" not in asked:
            size = min(size, body + 3) if size > body else body + 2
            if down:
                size = max(8, body - 2 if ops[0]["size"] >= body else ops[0]["size"])
            if re.search(r"\b(?:chut|it|hoi|slightly|little)\b", plain):
                size = min(max(size, body - 2), body + 2)
        return [{**ops[0], "size": size, "step": size - body}]
    for op in ops:
        place = (op.get("slide"), op.get("shape"))
        if op.get("op") == "style_block":
            place = op["block"]
        elif op.get("op") == "style_cells":
            rows = re.findall(r"\d+", op["area"])
            place = (op["sheet"], int(rows[0]))
        now = held.get(place) if "size" in op else None
        if now and str(f"{op['size']:g}") not in re.findall(r"\d+", plain):
            if up and op["size"] <= now:
                op = {**op, "size": max(round(now * 1.2), now + 2)}
            elif down and op["size"] >= now:
                op = {**op, "size": max(round(now * 0.85), 8)}
        made.append(op)
    return made


def held_size(op, slides):
    """A new size for a whole box, no larger than what its frame can take."""
    number = op.get("slide")
    shape = shape_of(slides[number], op["shape"]) if number < len(slides) else None
    if shape is None or op.get("text") or not shape.text_frame.text.strip():
        return op
    base, lines = base_size(shape, slides[number]), shape.text_frame.text.split("\n")
    items, (width, room) = line_sizes(shape, base, lines), frame_of(shape)
    now = max(size for _, size, _, _ in items)
    gaps = gap_of(shape) * (len(lines) - 1)
    size = op["size"]
    while size > now:
        grown = [(line, size, bold, kept) for line, _, bold, kept in items]
        if height(grown, width, 1.0) + gaps <= room:
            break
        size = max(size - 1, now)
    if size == op["size"]:
        return op
    # ``stuck``: no larger size fits, so nothing would change on the slide.
    return {**op, "size": size, "wanted": op["size"], "stuck": size == now}


def fitted(ops, content, heard=()):
    """(ops, [too full (slide, first line)]) with every rewritten box inside its frame."""
    from pptx import Presentation

    looks = any(op.get("op") == "style_shape" for op in ops)
    if not looks and not any(op.get("op") == "set_shape_text" for op in ops):
        return ops, []
    slides = list(Presentation(io.BytesIO(content)).slides)
    if looks and all(op.get("op") == "style_shape" for op in ops):
        ops = [beside_mark(op, slides) for op in ops]
        return [held_size(op, slides) if "size" in op else op for op in ops], []
    moved = [
        op
        for op in ops
        if op.get("op") in ("delete_slide", "move_slide", "swap_slides")
    ]
    kinds = [op.get("op") for op in ops]
    if "set_shape_text" in kinds and all(
        ops.index(op) > len(kinds) - 1 - kinds[::-1].index("set_shape_text")
        for op in moved
    ):
        # Pages that go only after the last text was written leave its number as it is.
        moved = []
    copies = sorted(op["from"] for op in ops if op.get("op") == "duplicate_slide")
    kept, full, bands = [], [], []

    def page_of(op):
        if op.get("op") != "set_shape_text" or moved:
            return None
        # A page that the plan adds holds the boxes of the page it copies.
        number = op["slide"] - sum(op["slide"] > start for start in copies)
        return number if 0 <= number < len(slides) else None

    def emptied(op):
        page = page_of(op)
        shape = shape_of(slides[page], op["shape"]) if page is not None else None
        if shape is None:
            return op
        titles = [
            other["text"]
            for other in ops
            if other.get("op") == "set_shape_text"
            and (other["slide"], other["shape"]) == (op["slide"], "ph0")
        ]
        text = filled(shape, op["text"])
        text = without_title(shape, slides[page], text, titles)
        text = one_title(shape, slides[page], text)
        return {**op, "text": text}

    ops = [emptied(op) for op in ops]
    rows = grown_rows(ops, slides, page_of)
    for place, op in enumerate(ops):
        number = page_of(op)
        shape = shape_of(slides[number], op["shape"]) if number is not None else None
        if shape is None:
            kept.append(op)
            continue
        if place in rows:
            scale = rows[place]["scale"]
            if rows[place].get("grow"):
                sizes = {str(key): size for key, size in rows[place]["grow"].items()}
                op = {**op, "grow": sizes, "same": rows[place]["same"]}
            if scale < 1:
                op["fit"] = {"scale": scale, "base": base_size(shape, slides[number])}
            kept.append(op)
            continue
        wanted = str(op["text"]).split("\n")
        if shape == slides[number].shapes.title and len(wanted) == 1:
            scale, wide = title_scale(shape, slides[number], wanted[0])
            if scale < 1 or wide:
                fit = {"scale": scale, "base": base_size(shape, slides[number])}
                if wide:
                    fit["wide"] = wide
                kept.append({**op, "fit": fit})
                continue
        text, scale, base = fitted_text(shape, slides[number], op["text"], heard)
        lines = (text or "").split("\n")
        band = None
        # A title is one line: a paragraph under it goes on the slide, not into small print.
        titled = shape == slides[number].shapes.title and len(wanted) > len(
            shape.text_frame.paragraphs
        )
        if titled or text is None or any(line not in lines for line in wanted):
            spilt = fitted_text(shape, slides[number], op["text"], heard, spill=True)
            if titled:
                spilt = wanted[0], 1.0, base
            lines = (spilt[0] or "").split("\n")
            lost = "\n".join(line for line in wanted if line not in lines)
            own = [box for page, box in bands if page == op["slide"]]
            band = free_band(slides[number], lost, own) if spilt[0] and lost else None
        if band:
            text, scale, base = spilt
            bands.append((op["slide"], band[0]))
            op = {**op, "band": {"text": lost, "box": band[0], "size": band[1]}}
        small = None
        if not band and (text is None or any(line not in lines for line in wanted)):
            # All of the text in small print is better than a part of it, or than none.
            small = shrunk(shape, slides[number], op["text"], FINE_PRINT)
            if small:
                text, scale, lines = str(op["text"]), small, wanted
        if text is None:
            full.append((op["slide"] + 1, shape.text_frame.text.split("\n")[0]))
            kept.append(op)
            continue
        lines = text.split("\n")
        lost = [line for line in wanted if line not in lines]
        if lost and not band:
            op = {**op, "left_out": lost}
        op = {**op, "text": text}
        gap = gap_for(shape, base, text, scale)
        if scale < 1 or gap is not None:
            op["fit"] = {"scale": scale, "base": base}
        if gap is not None:
            op["fit"]["gap"] = gap
        kept.append(op)
    return kept, full


def tight_boxes(ops, content, heard=()):
    """Notes for the planner on boxes too small for the text it wrote into them."""
    from pptx import Presentation

    fits, full = fitted(ops, content, heard)
    tight = [op for op in fits if op.get("left_out")]
    if not tight and not full:
        return []
    slides = list(Presentation(io.BytesIO(content)).slides)
    places = {(op["slide"], op["shape"]) for op in tight}
    places |= {
        (op["slide"], op["shape"])
        for op in fits
        if op.get("op") == "set_shape_text"
        and any(page == op["slide"] + 1 for page, _ in full)
    }
    notes = []
    for number, label in sorted(places):
        shape = shape_of(slides[number], label) if number < len(slides) else None
        if shape is None:
            continue
        width, room = frame_of(shape)
        # About half the font size for one letter, and a fifth more than it for one line.
        letters = int(width / (SMALLEST * 0.5)) * int(room / (SMALLEST * 1.4))
        notes.append(
            f"- khung {label} ở slide {number} chỉ chứa khoảng {letters} chữ cái, kể cả tiêu đề "
            "của khung: viết ngắn lại cho vừa, mỗi khung đúng việc của nó; đoạn dài thì ghi vào "
            "khung còn “……” hoặc khung khác rộng hơn ở slide đó"
        )
    return notes


def shape_of(slide, label):
    """The shape a plan names: ``ph1`` a placeholder, ``s7`` a box; None when there is none."""
    number = int(label.lstrip("phs"))
    for shape in slide.shapes:
        if label.startswith("ph"):
            if shape.is_placeholder and shape.placeholder_format.idx == number:
                return shape if shape.has_text_frame else None
        elif shape.shape_id == number:
            return shape if shape.has_text_frame else None
    return None
