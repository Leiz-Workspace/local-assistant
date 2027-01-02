"""Host checks of an edit plan against the file it edits (ADR-230 §18).

The planner names blocks, frames and cells by number, so a wrong number edits the wrong
place without any error. These checks compare the plan with the file and the user's own
words. They only ask the planner to look again, or refuse a rewrite of a place that does not
hold the text to be changed; they never edit a plan.
"""

import io
import json
import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from src.application.services.vietnamese_money import UNITS, amounts, plain_number
from src.application.services.file_claim_guard import fold
from src.application.services.file_turn_route import chart_into_file

HEADING_CHARS = 80
MAX_SECTIONS = 60
MAX_NOTES = 4
STYLE_LEVEL = re.compile(r"(?:heading|title)\s*(\d*)", re.IGNORECASE)
# A bold line in body style is a heading below every styled one.
BOLD_LEVEL = 10

_QUOTE = (
    r"(?:\"([^\"\n]{1,200})\"|“([^”\n]{1,200})”|‘([^’\n]{1,200})’|«([^»\n]{1,200})»)"
)
# "A" thành "B": the text to be changed and its replacement, both quoted.
CHANGE = re.compile(
    rf"{_QUOTE}\s*(?:\w+\s+){{0,3}}?(?:thành|bằng|sang|thanh|bang|to|into|with|by|→|->|=>)"
    rf"\s*:?\s*(?:\w+\s+){{0,2}}?{_QUOTE}",
    re.IGNORECASE,
)
QUOTED = re.compile(_QUOTE)
# The same, or straight single quotes around whole words.
ANY_QUOTED = re.compile(rf"{_QUOTE}|(?<!\w)'([^'\n]{{1,200}})'(?!\w)")
# A quote after one of these names where the text is, not the text: slide “Lịch mở vòm”.
PLACE_BEFORE = re.compile(
    r"\b(?:slide|sheet|trang|trang tính|mục|phần|cột|hàng|tệp|file|dưới|trên|sau|trước|"
    r"cạnh|tiêu đề|page|section|column|row|under|below|above|after|before|heading|titled?)"
    r"\s*$",
    re.IGNORECASE,
)
# "ngay phía trên dòng Tổng", "right above the total row", on folded words.
ABOVE_TOTAL = re.compile(
    r"\b(?:tren|truoc|above|before)\s+(?:the\s+)?(?:(?:dong|hang)\s+)?\W?(?:tong|total)"
)
# "ngay dưới dòng tiêu đề “A”", "right below the heading 'A'" on folded words. A section
# ("ngay dưới mục “A”") is left out: its own lines may well come first.
NEXT_TO_LINE = re.compile(
    r"\b(?:ngay|right|directly|immediately|just)\s+(?:(?:o|ben|phia|lien)\s+)*"
    r"(?P<side>duoi|sau|tren|truoc|below|under|after|above|before)\s+(?:the\s+)?"
    r"(?:dong tieu de|dong|doan|cau|tieu de|heading|line|paragraph|title)"
    r"(?:\s+(?:chu|co chu|ghi|la|that says))?\s*:?\s*[\"'“‘«]?$"
)
# "giữ lại dòng …", "keep the line …": what follows is to stay.
KEEP = re.compile(
    r"\b(?:giu|de lai|chua lai|keep|leave)\b(?: (?:lai|nguyen|the|only))*"
    r"(?: (?:dong|doan|cau|muc|phan|slide|trang|line|paragraph|section))?\b"
)
# The user asks for numbers the message does not hold.
COMPUTES = re.compile(
    r"\b(?:tinh|cong|tong|nhan|chia|phan tram|tuong ung|tang|giam|gap|dien|cap nhat lai"
    r"|compute|calculate|recalculate|sum|total|percent|increase|decrease|double"
    # Words that point at numbers given somewhere else.
    r"|nhu|da noi|da bao|vua noi|luc nay|o tren|as i said|same as|like)\b|%"
)
# "62 nghìn", "1,5 triệu" on folded words.
SCALED = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(nghin|ngan|k|trieu|tr|ty|ti|thousand|million)\b"
)
SCALES = {"nghin": 3, "ngan": 3, "k": 3, "thousand": 3, "ty": 9, "ti": 9}
# "dưới dòng Tổng": the user wants the row under the totals, on folded words.
BELOW_TOTAL = re.compile(
    r"\b(?:duoi|sau|below|under|after)\s+(?:the\s+)?(?:(?:dong|hang)\s+)?\W?(?:tong|total)"
)
# Where in the list a new row should go. Accents count when the message has them: "dầu" is
# not "đầu". "các hàng sau:" and "file ở trên" name no place in the list.
ROW_PLACE = re.compile(
    r"\b(?:trước|sau|trên|dưới|giữa|đầu|kề|cạnh|xen|thứ tự|vị trí|"
    r"(?:vào|trong|thuộc|của|ở) (?:nhóm|mục|phần|khu)|(?:hàng|dòng|row|line) (?:số |thứ )?\d+|"
    r"before|after|above|below|under|between|top|first|next|order|sorted|group|section)\b"
)
ROW_PLACE_PLAIN = re.compile(fold(ROW_PLACE.pattern))
NO_ROW_PLACE = re.compile(
    r"\bsau(?: (?:đây|day))?(?= *(?:[:,.]|$| (?:vào|vao)\b))|"
    r"\b(?:file|tệp|tep|bảng(?: tính)?|bang(?: tinh)?|excel|sheet) (?:(?:ở|o|bên|ben|phía|phia) )?"
    r"(?:trên|tren|trước|truoc)(?= *(?:[:,.;!?]|$))|"
    r"\b(?:trước|truoc) (?:đó|do)\b"
)
# Rows given by a neighbour or as "all the others", on folded words.
OTHER_ROWS = re.compile(
    r"\b(?:duoi|tren|sau|truoc|canh|ke|giua|khac|con lai|tru|giu|kia|moi (?:dong|hang)|"
    r"tat ca|toan bo|giong|bang|doi cho|hoan doi|below|above|after|before|next|other|"
    r"others|rest|except|keep|all|every|same|swap|between)\b"
)
TOTAL_WORD = re.compile(r"\b(?:tong|total|sum)\b")
ADD_WORD = re.compile(r"\b(?:them|chen|bo sung|add|insert|append)\b")
CHANGE_WORD = re.compile(
    r"\b(?:sua|doi|thay|chinh|cap nhat|xoa|bo(?! sung)|go|chuyen|giam|tang|thanh|dat lai|"
    r"edit|change|update|replace|correct|fix|set|delete|remove|move)\b"
)
# "bảng", or everything to the end: the tables are meant too.
TABLE_WORD = re.compile(
    r"\b(?:bang|table|het|toan bo|tat ca|den cuoi|everything|all|end)\b"
)
DELETE_WORD = re.compile(r"\b(?:xoa|bo|go|loai|cat|delete|remove|drop)\b")
SECTION_WORD = re.compile(r"\b(?:muc|phan|chuong|section|chapter)\b")
LINE_WORD = re.compile(r"\b(?:dong|tieu de|line|heading|title)\b")
# Any request besides a deletion, on folded words without the quoted texts.
OTHER_EDIT = re.compile(
    r"\b(?:them|chen|chuyen|doi|dua|dat|sao chep|chep|nhan doi|nhan ban|dao|thay|viet|ghi|"
    r"bo sung|gop|tach|sap xep|danh so|cap nhat|chinh|dien|sang|xuong|len|thanh|"
    r"add|insert|move|copy|duplicate|replace|put|swap|change|write|merge|split|update)\b"
)
ADDING = (
    "add_paragraph_like",
    "copy_block",
    "duplicate_slide",
    "append_row",
    "insert_row",
    "delete_row",
    "add_column",
)
# The quoted text is to be worked on, not copied.
REWORDS = re.compile(
    r"\b(?:dich|viet lai|sua lai|dien dat|rut gon|tom tat|y nhu|dai loai|tuong tu|kieu nhu|"
    r"translate|rewrite|reword|rephrase|shorten|summari[sz]e|something like|similar)\b"
)
# The user limits the change: "phần chữ tôi tự sửa sau", "giữ nguyên phần còn lại".
LIMITED = re.compile(
    r"\b(?:tu sua|giu nguyen|de nguyen|khong (?:sua|doi|dung|thay)|dung (?:sua|doi|dong)|"
    r"chi (?:sua|doi|thay)|only|leave|keep|do not|don t)\b"
)
BEFORE = re.compile(r"\b(?:truoc|tren|before|above)\b")
# "xóa slide “A”", "delete the slide 'A'" on folded words; a word of position in between
# ("the slide after “A”") makes the title an anchor, not the slide to delete.
DELETE_BEFORE = re.compile(
    r"\b(?:xoa|bo|go|loai|delete|remove|drop)\s+(?:(?!(?:sau|truoc|ke|canh|giua|tu|den|o|"
    r"trong|tren|duoi|after|before|next|between|from|in|on|under|above|below)\b)\w+\s+)"
    r"{0,4}[\"'“‘«]?$"
)
# Folded number words. "sau" (sáu, but also sau) and "tu" (tư, but also từ) count only after
# "thu", so "slide từ bản cũ" is not slide 4.
_DIGITS = {str(number): number for number in range(1, 21)}
_CARDINALS = {
    **dict(zip("mot hai ba bon nam".split(), range(1, 6))),
    **dict(zip("bay tam chin muoi".split(), range(7, 11))),
    **dict(
        zip("one two three four five six seven eight nine ten".split(), range(1, 11))
    ),
    "both": 2,
}
_ORDINALS = dict(zip("nhat hai ba tu nam sau bay tam chin muoi".split(), range(1, 11)))
_ENGLISH_ORDINALS = dict(
    zip(
        "first second third fourth fifth sixth seventh eighth ninth tenth".split(),
        range(1, 11),
    )
)


def _any(words):
    """A pattern of the given words, longest first."""
    return "|".join(sorted(words, key=len, reverse=True))


def _counted(noun):
    """Pattern of a noun the text counts out: "bullet thứ ba", "slide 2", "the third bullet"."""
    return re.compile(
        rf"\b{noun} (?:(?:thu|so) )?(?P<digits>{_any(_DIGITS)})\b"
        rf"|\b{noun} thu (?P<word>{_any(_ORDINALS)})\b|\b{noun} (?P<one>dau tien)\b"
        rf"|\b(?P<english>{_any(_ENGLISH_ORDINALS)}) {noun}\b"
    )


ORDINAL_ITEM = _counted(r"(?:bullet(?: point)?|gach dau dong|dau dong|list item)")
# A page of a deck is a slide to the user; a Word page is none of the places read here.
ORDINAL_SLIDE = _counted("(?:slide|trang|page)")
# "tiêu đề slide 4", "the title of slide 4": the title itself, not a slide to compare with.
SLIDE_TITLE = re.compile(
    r"(?<!giong )(?<!nhu )(?<!theo )(?<!as )\b(?:tieu de|title)(?: cua| of| cho| o| trang)* $"
)
# "cả hai dòng nội dung", "both lines under it": how many lines the named section holds.
CONTENT_LINES = re.compile(
    rf"\b({_any({**_DIGITS, **_CARDINALS})}) (?:(?:dong|doan|cau) (?:noi dung|ben duoi"
    r"|phia duoi|duoi do|duoi no|ben trong|trong do)|(?:content|body) lines"
    r"|(?:lines|paragraphs) (?:under|below|inside|in) (?:it|that))\b"
)


def counted_out(pattern, spoken):
    """Every position ``pattern`` finds in folded text, counted from 1."""
    found = set()
    for match in pattern.finditer(spoken):
        if match["digits"]:
            found.add(_DIGITS[match["digits"]])
        elif match["word"]:
            found.add(_ORDINALS[match["word"]])
        else:
            found.add(1 if match["one"] else _ENGLISH_ORDINALS[match["english"]])
    return found


TOTAL_ROW = re.compile(r"(?:tong|total|cong)\b")


@dataclass(frozen=True)
class FileFacts:
    """The texts a plan can overwrite, by place, and the Word sections of the file."""

    places: dict = field(default_factory=dict)
    # (heading block, last block or None for the last section, heading text)
    sections: tuple = ()
    # Word: the blocks that are tables.
    tables: tuple = ()
    # Word: the lines of each table block, as the outline shows them.
    table_lines: dict = field(default_factory=dict)
    # Word: the cells of each row of a table block.
    table_rows: dict = field(default_factory=dict)
    # Excel: the row of the last totals line of each sheet that has one.
    totals: dict = field(default_factory=dict)
    # Excel: the last row with a value, and every value by (sheet, cell).
    last_rows: dict = field(default_factory=dict)
    cells: dict = field(default_factory=dict)
    # Excel: how many columns the header row of each sheet fills, and that row.
    widths: dict = field(default_factory=dict)
    heads: dict = field(default_factory=dict)
    # Excel: the merged ranges of each sheet, as openpyxl reads them.
    merged: dict = field(default_factory=dict)
    # Word: the list items in order, when the file has exactly one unbroken list.
    items: tuple = ()
    # PowerPoint: the slides that hold a picture.
    pictured: frozenset = frozenset()


def plain(text):
    """NFC, one space, lower case: how two texts are compared."""
    return " ".join(unicodedata.normalize("NFC", str(text or "")).lower().split())


def heading_level(paragraph):
    """The heading level of a python-docx paragraph, or None for body text."""
    text = paragraph.text.strip()
    if not text or len(text) > HEADING_CHARS:
        return None
    style = paragraph.style.name if paragraph.style is not None else ""
    match = STYLE_LEVEL.fullmatch(style.strip())
    if match:
        return int(match.group(1) or 0)
    if "list" in style.lower() or text[-1] in ".;,":
        return None
    runs = [run for run in paragraph.runs if run.text.strip()]
    return BOLD_LEVEL if runs and all(run.bold for run in runs) else None


def is_list_item(paragraph):
    """Whether a python-docx paragraph is a bullet or a numbered item."""
    style = paragraph.style.name if paragraph.style is not None else ""
    properties = paragraph._p.pPr
    return style.lower().startswith("list") or (
        properties is not None and properties.numPr is not None
    )


def sections_of(levels):
    """(first, last, index) of each heading's section; the last block of the final one is None.

    ``levels`` is one entry per block. A section ends before the next heading of its own or
    a higher level. Loose lines may follow the final section, so its end is not stated.
    """
    heads = [(index, level) for index, level in enumerate(levels) if level is not None]
    found = []
    for position, (index, level) in enumerate(heads):
        after = [other for other, rank in heads[position + 1 :] if rank <= level]
        found.append((index, after[0] - 1 if after else None))
    return found


def slide_place(shape):
    """The label of a text shape, as the outline of the library writes it."""
    if shape.is_placeholder:
        return f"ph{shape.placeholder_format.idx}"
    return f"s{shape.shape_id}"


def read_facts(suffix, content):
    """Read the places and sections of one office file; {} and () for an unknown type."""
    if suffix == "docx":
        import aevra_office
        import docx

        blocks = aevra_office.blocks(docx.Document(io.BytesIO(content)))
        places, levels, table_lines, table_rows = {}, [], {}, {}
        for index, block in enumerate(blocks):
            if hasattr(block, "_tbl"):
                table_lines[index] = lines_of_table(block)
                table_rows[index] = tuple(
                    tuple(cell.text for cell in aevra_office.table_cells(block, number))
                    for number in range(len(block.rows))
                )
            is_text = hasattr(block, "_p")
            levels.append(heading_level(block) if is_text else None)
            if is_text:
                places[index] = block.text
        sections = tuple(
            (first, last, places[first]) for first, last in sections_of(levels)
        )
        items = [
            index
            for index, block in enumerate(blocks)
            if index in places and is_list_item(block)
        ]
        one_list = bool(items) and items == list(range(items[0], items[-1] + 1))
        return FileFacts(
            places,
            sections,
            tables=tuple(i for i in range(len(blocks)) if i not in places),
            table_lines=table_lines,
            table_rows=table_rows,
            items=tuple(items) if one_list else (),
        )
    if suffix == "pptx":
        import pptx

        slides = list(pptx.Presentation(io.BytesIO(content)).slides)
        return FileFacts(
            {
                (number, slide_place(shape)): shape.text_frame.text
                for number, slide in enumerate(slides)
                for shape in slide.shapes
                if shape.has_text_frame
            },
            pictured=frozenset(
                number
                for number, slide in enumerate(slides)
                if any(hasattr(shape, "image") for shape in slide.shapes)
            ),
        )
    if suffix == "xlsx":
        import openpyxl

        book = openpyxl.load_workbook(io.BytesIO(content))
        places, totals, last_rows, cells = {}, {}, {}, {}
        for sheet in book.worksheets:
            for row in sheet.iter_rows():
                for cell in row:
                    if cell.value is None:
                        continue
                    last_rows[sheet.title] = cell.row
                    cells[(sheet.title, cell.coordinate)] = cell.value
                texts = [
                    cell
                    for cell in row
                    if isinstance(cell.value, str) and not cell.value.startswith("=")
                ]
                for cell in texts:
                    places[(sheet.title, cell.coordinate)] = cell.value
                if texts and TOTAL_ROW.match(fold(texts[0].value)):
                    totals[sheet.title] = texts[0].row
        # The name of the table may stand over its column titles.
        heads = {sheet.title: head_row(sheet) for sheet in book.worksheets}
        widths = {
            sheet.title: table_width(sheet, heads[sheet.title])
            for sheet in book.worksheets
        }
        return FileFacts(
            places,
            totals=totals,
            last_rows=last_rows,
            cells=cells,
            widths=widths,
            heads=heads,
            merged={
                sheet.title: tuple(sheet.merged_cells.ranges)
                for sheet in book.worksheets
                if sheet.merged_cells.ranges
            },
        )
    return FileFacts()


def table_width(sheet, head=1):
    """How many columns row ``head`` fills, a merged title line above the table left out."""
    for row in sheet.iter_rows(min_row=head):
        filled = {cell.column for cell in row if cell.value is not None}
        wide = [
            area
            for area in sheet.merged_cells.ranges
            if area.min_row == row[0].row and area.min_col in filled
        ]
        covered = {c for a in wide for c in range(a.min_col, a.max_col + 1)}
        if len(filled) != 1 or len(covered) < 2:
            return len(filled | covered)
    return 1


def merged_places(ops, facts):
    """Cell writes inside a merged range, moved to the range's first cell.

    The range is one cell to the user, and only its first address holds the text. Beside a
    new row a number may mean the row after the insertion, so nothing is moved there.
    """
    grown = {
        op.get("sheet") for op in ops if op.get("op") in ("insert_row", "append_row")
    }
    moved = []
    for op in ops:
        place = cell_place(op) if op.get("op") == "set_cell" else None
        if place is not None and op.get("sheet") not in grown:
            column, row = place
            for area in facts.merged.get(op.get("sheet"), ()):
                if (
                    area.min_row <= row <= area.max_row
                    and area.min_col <= column <= area.max_col
                ):
                    op = {**op, "cell": area.coord.split(":")[0]}
        moved.append(op)
    return moved


def section_lines(facts):
    """The outline line that states which blocks each Word section holds, or ""."""
    if not 2 <= len(facts.sections) <= MAX_SECTIONS:
        return ""
    spans = [
        f"[{first}..{last}]" if last is not None else f"[{first}..]"
        for first, last, _ in facts.sections
    ]
    return (
        "\nCác mục do host xác định, mỗi mục là [dòng tiêu đề..dòng cuối của mục] "
        "(mục cuối không ghi dòng cuối vì sau nó có thể có dòng rời): "
        + ", ".join(spans)
    )


def plan_ops(raw):
    """The operations as the planner wrote them (outline numbers), or ()."""
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    ops = value.get("ops") if isinstance(value, dict) else None
    return tuple(op for op in ops or () if isinstance(op, dict))


def changes(words):
    """The quoted (old, new) pairs of the user's and the agent's words."""
    pairs = []
    words = unicodedata.normalize("NFC", words or "")
    for match in CHANGE.finditer(words):
        if PLACE_BEFORE.search(words[: match.start()]):
            continue
        groups = match.groups()
        old = next(text for text in groups[:4] if text)
        new = next(text for text in groups[4:] if text)
        pair = (plain(old), plain(new))
        if all(pair) and pair not in pairs:
            pairs.append(pair)
    return pairs


def quoted_texts(words):
    """Every quoted text of the words, as compared."""
    found = QUOTED.findall(unicodedata.normalize("NFC", words or ""))
    return {plain(text) for groups in found for text in groups if plain(text)}


def rewritten_place(op):
    """(place, new text) of an operation that overwrites one whole text, else None."""
    name = op.get("op")
    if name == "set_text" and isinstance(op.get("where"), dict):
        return op["where"].get("block"), op.get("text")
    if name == "set_shape_text":
        return (op.get("slide"), op.get("shape")), op.get("text")
    if name == "set_cell" and isinstance(op.get("value"), str):
        return (op.get("sheet"), str(op.get("cell", "")).upper()), op["value"]
    return None


def place_name(place):
    """How the outline names a place."""
    if isinstance(place, int):
        return f"khối [{place}]"
    first, second = place
    if isinstance(first, int):
        return f"slide [{first}] {second}"
    return f'sheet "{first}" ô {second}'


def wrong_places(ops, facts, words):
    """Rewrites that put the new text where the old text is not, as (place, holders).

    Only for a quoted change whose old text stands somewhere else in the file and that no
    operation applies there. A place that holds any text the words quote is the right one;
    an ambiguous or unquoted request gives nothing.
    """
    quoted = quoted_texts(words)
    writes = [found for found in map(rewritten_place, ops) if found is not None]
    wrong = []
    for old, new in changes(words):
        holders = [place for place, text in facts.places.items() if old in plain(text)]
        hits = [
            place
            for place, text in writes
            if place in facts.places and new in plain(text)
        ]
        if not holders or not hits or any(place in holders for place in hits):
            continue
        if any(op.get("op") == "find_replace" for op in ops):
            continue
        wrong += [
            (place, holders)
            for place in hits
            if not any(
                text != new and text in plain(facts.places[place]) for text in quoted
            )
        ]
    return wrong


def wrong_deletes(ops, facts, said):
    """(deleted, named) slides when the user names one to delete and the plan deletes another.

    ``said`` is the user's own message only: the agent's request is where the wrong slide
    comes from (r9 FL-03). A deleted slide whose title the user also wrote is not reported.
    """
    spoken = fold(said)
    titles = {
        place[0]: fold(text)
        for place, text in facts.places.items()
        if isinstance(place, tuple) and place[1] == "ph0" and fold(text)
    }
    deleted = {op.get("at") for op in ops if op.get("op") == "delete_slide"}
    if not deleted:
        return []
    named = [
        slide
        for slide, title in titles.items()
        if any(
            DELETE_BEFORE.search(spoken[: found.start()])
            for found in re.finditer(rf"(?<!\w){re.escape(title)}(?!\w)", spoken)
        )
    ]
    if not named or deleted & set(named):
        return []
    return [
        (slide, named[0])
        for slide in sorted(deleted & set(titles))
        if titles[slide] not in spoken
    ]


def kept_places(facts, said):
    """The ("block" or "slide", number) places the user says to keep.

    The user names a line by its first words ("giữ lại dòng giờ nghỉ yên"), so a line or a
    slide title counts when it alone starts with the words after the keep verb.
    """
    spoken = fold(said)
    if not KEEP.search(spoken):
        return []
    lines = {}
    for place, text in facts.places.items():
        if isinstance(place, int):
            lines[("block", place)] = re.findall(r"\w+", fold(text))
        elif place[1] == "ph0":
            lines[("slide", place[0])] = re.findall(r"\w+", fold(text))
    found = []
    for match in KEEP.finditer(spoken):
        # The named line ends with its clause or its closing quote.
        clause = re.split(r"[,.;:\n\"”’»]", spoken[match.end() :].lstrip(" \"'“‘«"))[0]
        named = re.findall(r"\w+", clause)[:3]
        if len(" ".join(named)) < 6:
            continue
        same = [key for key, words in lines.items() if words[: len(named)] == named]
        if len(same) == 1 and same[0] not in found:
            found.append(same[0])
    return found


def bounded_sections(facts, said):
    """The sections; a kept line after the last heading ends the last section."""
    kept = [number for kind, number in kept_places(facts, said) if kind == "block"]
    sections = []
    for first, last, heading in facts.sections:
        after = [number for number in kept if number > first]
        if last is None and after and min(after) - 1 > first:
            last = min(after) - 1
        sections.append((first, last, heading))
    return sections


def deleted_but_kept(ops, facts, said):
    """Places the plan deletes although the user says to keep them (r8 FD-07).

    So are the loose lines after a kept line that ends the last section, unless the message
    speaks of them. A kept line the plan deletes too may stand inside the section, so it
    ends nothing.
    """
    gone = {("block", index) for index in deleted_blocks(ops)}
    gone |= {("slide", op.get("at")) for op in ops if op.get("op") == "delete_slide"}
    if not gone:
        return []
    kept = kept_places(facts, said)
    found = [place for place in kept if place in gone]
    spoken = " ".join(re.findall(r"\w+", fold(said)))
    before = {first for first, last, _ in facts.sections if last is None}
    ends = [
        number
        for kind, number in kept
        if kind == "block"
        and before
        and number > min(before)
        and (kind, number) not in gone
    ]
    if ends:
        for kind, number in sorted(gone - set(kept), key=str):
            if kind != "block" or number <= min(ends):
                continue
            opening = re.findall(r"\w+", fold(facts.places.get(number, "")))[:2]
            if opening and " ".join(opening) not in spoken:
                found.append((kind, number))
    return found


def loose_tables(ops, facts, said):
    """Tables deleted along with the last section, when the message names no table.

    Nothing marks where the last section ends (r9 FU-03: the table after it went too), so
    the host keeps the table: an extra one is easy to see, a lost one is not.
    """
    if TABLE_WORD.search(fold(said)) or not said:
        return []
    gone = deleted_blocks(ops)
    # Only the last section itself, asked for by its name: several records with a table
    # each are another matter.
    last = [
        first
        for first, end, heading in facts.sections
        if end is None and first in gone and whole_section(heading, said)
    ]
    return [
        table for table in facts.tables if table in gone and last and table > max(last)
    ]


def unasked_cells(ops, said):
    """Cells the plan also fills with a number the user never wrote (r8 FU-02).

    Only beside a cell that holds a number of the message, and never when the user asks for
    something to be computed.
    """
    if COMPUTES.search(fold(said)):
        return []
    written = {
        re.sub(r"\D", "", number) for number in re.findall(r"\d[\d.,]*", said or "")
    }
    written |= {
        str(round(float(number.replace(",", ".")) * 10 ** SCALES.get(unit, 6)))
        for number, unit in SCALED.findall(fold(said))
    }
    cells = [
        (op.get("sheet"), str(op.get("cell", "")).upper(), op["value"])
        for op in ops
        if op.get("op") == "set_cell"
        and isinstance(op.get("value"), (int, float))
        and not isinstance(op.get("value"), bool)
    ]
    asked = [re.sub(r"\D", "", str(value)) in written for _, _, value in cells]
    if not any(asked) or all(asked):
        return []
    return [
        (sheet, cell)
        for (sheet, cell, _), known in zip(cells, asked)
        if not known and fold(cell) not in fold(said)
    ]


def lines_of(text):
    """The non-empty lines of a text."""
    return [line for line in map(plain, str(text or "").split("\n")) if line]


def writes_same_text(op, ops, facts):
    """Whether a text operation only writes what the place already holds (r10 FL-02).

    The planner duplicated a slide as asked, then wrote both slides again and put the
    title into the body. A slide the plan adds counts as the slide it copies.
    """
    name = op.get("op")
    if name == "set_text":
        where = op.get("where") if isinstance(op.get("where"), dict) else {}
        held = facts.places.get(where.get("block"))
        return bool(held) and held == op.get("text")
    if name == "set_cell":
        # "Khóa ô công thức" wrote each formula again without its spaces (2026-12-31).
        held = facts.cells.get((op.get("sheet"), str(op.get("cell", "")).upper()))
        new = op.get("formula", op.get("value"))
        return str(held)[:1] == "=" and re.sub(r"\s", "", str(held)) == re.sub(
            r"\s", "", str(new)
        )
    if name not in ("set_slide_text", "set_shape_text"):
        return False
    slides = [op.get("slide")]
    slides += [
        other.get("from")
        for other in ops
        if other.get("op") == "duplicate_slide"
        and isinstance(other.get("from"), int)
        and other["from"] + 1 == op.get("slide")
    ]
    if name == "set_shape_text":
        if len(slides) > 1:
            return False
        held = facts.places.get((slides[0], op.get("shape")))
        return bool(held) and lines_of(held) == lines_of(op.get("text"))
    lines = op.get("lines")
    if not isinstance(lines, list) or not lines:
        return False
    written = [line for text in lines for line in lines_of(text)]
    for slide in slides:
        title = lines_of(facts.places.get((slide, "ph0")))
        body = lines_of(facts.places.get((slide, "ph1")))
        if body and written in (body, title + body):
            return True
    return False


def with_ops(raw, ops):
    """The plan ``raw`` with other operations; a plan is never left empty."""
    if not ops or tuple(ops) == plan_ops(raw):
        return raw
    return json.dumps({**json.loads(raw), "ops": list(ops)}, ensure_ascii=False)


def cell_place(op):
    """(column number, row) of a ``set_cell``, or None."""
    match = re.fullmatch(r"([A-Z]{1,3})(\d+)", str(op.get("cell", "")).upper())
    if not match:
        return None
    column = 0
    for char in match[1]:
        column = column * 26 + ord(char) - 64
    return column, int(match[2])


def said_row(ops, said):
    """The plan with the amount the user gave in the one row it adds.

    "thêm tiền điện 300 nghìn" was planned as a name in row 6, the old 1.200.000 in B6 and
    300.000 in B7: the new cost was 1.200.000 (measured 2026-12-31).
    """
    new = [op for op in ops if op.get("op") in ("insert_row", "append_row")]
    wanted = {float(n) for n in amounts(said)}
    if len(new) != 1 or not wanted or not isinstance(new[0].get("at"), int):
        return ops
    row, held = new[0], new[0].get("values") or []
    if any(is_number(value) for value in held):
        return ops
    near = {}
    for op in ops:
        place = cell_place(op) if op.get("op") == "set_cell" else None
        if place and op.get("sheet") == row.get("sheet") and "formula" not in op:
            if row["at"] - 1 <= place[1] <= row["at"] + 1 and place[0] > len(held):
                near.setdefault(place[1], {})[place[0]] = op
    right = [
        cells
        for cells in near.values()
        if any(
            is_number(o.get("value")) and o["value"] in wanted for o in cells.values()
        )
    ]
    if len(right) != 1 or sorted(right[0]) != [
        len(held) + 1 + step for step in range(len(right[0]))
    ]:
        return ops
    values = [*held, *(right[0][column].get("value") for column in sorted(right[0]))]
    gone = [id(op) for cells in near.values() for op in cells.values()]
    return [
        {**op, "values": values} if op is row else op
        for op in ops
        if id(op) not in gone
    ]


def on_counted_slide(ops, facts, said):
    """The plan with "trang 4" on the fourth slide when it was written on number 4 itself."""
    counted = counted_out(ORDINAL_SLIDE, fold(said))
    if re.search(r"\b(?:tieu de|title)\b", fold(said)):
        return ops  # title_in_place
    writes = [op for op in ops if op.get("op") in ("set_shape_text", "set_slide_text")]
    if len(counted) != 1 or not writes or len(writes) != len(ops):
        return ops
    (number,) = counted
    if any(
        op.get("slide") != number
        or op["op"] == "set_shape_text"
        and (number - 1, op.get("shape")) not in facts.places
        for op in writes
    ):
        return ops
    return [{**op, "slide": number - 1} for op in ops]


def head_row(sheet):
    """The row of the column titles: the first one with two filled cells, else row 1.

    Under lines of a name and a value ("Giá điện một kWh | 3500") it is the first wider row of
    texts behind an empty one.
    """
    first, above = None, True
    for row in sheet.iter_rows():
        filled = [cell.value for cell in row if cell.value is not None]
        texts = all(isinstance(v, str) and not v.startswith("=") for v in filled)
        if first and not above and len(filled) > 2 and texts:
            return row[0].row
        if first is None and len(filled) > 1:
            first = row[0].row
            if len(filled) > 2:
                break
        above = bool(filled)
    return first or 1


def with_given_amount(ops, facts, said):
    """The one new row, planned with its name alone, with the one amount the user gave.

    "300 nghìn" is 300.000, and its unit is the word that the rows above it repeat.
    """
    new = [op for op in ops if op.get("op") in ("insert_row", "append_row")]
    wanted = sorted({float(n) for n in amounts(said)})
    if len(new) != 1 or len(wanted) != 1 or len(new[0].get("values") or ()) != 1:
        return ops
    row = new[0]
    sheet, start = (
        row.get("sheet"),
        row.get("at") or facts.last_rows.get(row.get("sheet")),
    )
    if not isinstance(start, int) or str(row["values"][0]).strip()[:1].isdigit():
        return ops
    above = [facts.cells.get((sheet, f"B{n}")) for n in (start - 1, start - 2)]
    if not all(is_number(value) for value in above):
        return ops
    figure = int(wanted[0]) if wanted[0].is_integer() else wanted[0]
    values = [*row["values"], figure]
    units = [facts.cells.get((sheet, f"C{n}")) for n in (start - 1, start - 2)]
    if isinstance(units[0], str) and units[0] == units[1] and len(units[0]) <= 12:
        values.append(units[0])
    return [{**op, "values": values} if op is row else op for op in ops]


def table_row_ops(ops, facts, said):
    """The plan with a new line of a table as a row of it, not as a paragraph under it.

    "thêm vào cuối bảng một dòng: 9h, dọn dẹp, cô Lan" put a loose line below the table
    (measured 2026-12-31). Only a text whose parts the marks give, one for each column.
    """
    changed = []
    for op in ops:
        op = styled_row(row_not_table(op, facts, said), facts, said)
        op = everywhere(asked_look(op, said), said)
        block = (
            (op.get("src") or {}).get("block") if type(op.get("src")) is dict else None
        )
        if op.get("op") in ("add_table_row", "set_table_row", "delete_table_row"):
            op = kept_cells(named_row(on_table(op, facts), facts, said), facts, said)
            # Several rows planned for the one the user named are one deletion.
            if op["op"] != "delete_table_row" or op not in changed:
                changed.append(op)
            continue
        if op.get("op") == "find_replace":
            changed.append(over_cells(op, facts))
            continue
        parts = re.split(r"\s*\|\s*", str(op.get("text") or "").strip(" |"))
        if (
            op.get("op") == "add_paragraph_like"
            and block in facts.table_lines
            and len(parts) > 1
        ):
            op = {"op": "add_table_row", "block": block, "values": parts}
        changed.append(op)
    return [op for op in changed if not same_row(op)] or changed


def kept_cells(op, facts, said):
    """The new values of a row with the cells the plan left out or empty as they were.

    "Tăng lên 3 triệu" took the numbers 3, 4 and 5 out of the first column; another plan left
    that column out, so every value stood one cell too far left (2026-12-31).
    """
    if op.get("op") != "set_table_row":
        return op
    wanted, values = plain(str(op.get("row") or "")), list(op.get("values") or ())
    rows = [
        row
        for row in facts.table_rows.get(op.get("block")) or ()
        if wanted and wanted in plain(" | ".join(row))
    ]
    if len(rows) > 1:
        # "TỔNG CỘNG" is a column and the last row: the values tell which row is meant.
        rows = [row for row in rows if plain(row[0]) == plain(str((values or [""])[0]))]
    if len(rows) > 1 or not rows:
        rows = [
            row
            for row in facts.table_rows.get(op.get("block")) or ()
            if values and len(row) > 1 and plain(row[1]) == plain(str(values[0]))
        ]
    if len(rows) != 1:
        return op
    (row,) = rows
    if len(values) == len(row) - 1 and plain(str(values[0])) == plain(row[1]):
        values = [row[0], *values]
    if len(values) != len(row):
        return op
    if not re.search(r"\b(?:xoa|bo|de trong|remove|delete|clear|empty)\b", fold(said)):
        values = [
            old if not str(new).strip() and old.strip() else new
            for new, old in zip(values, row)
        ]
    line = " | ".join(" ".join(cell.split()) for cell in row)
    return {**op, "row": line, "values": values}


def same_row(op):
    """Whether a row operation writes what the row says already."""
    return op.get("op") == "set_table_row" and plain(str(op.get("row"))) == plain(
        " | ".join(str(value) for value in op.get("values") or ())
    )


def over_cells(op, facts):
    """A replacement that spans several cells of a row, as new values of that row.

    The outline shows a row as "Trò chơi | 30 phút | …" and the planner replaced that whole
    line, which stands in no paragraph of the file (measured 2026-12-31).
    """
    old = [part.strip() for part in str(op.get("find") or "").split("|")]
    new = [part.strip() for part in str(op.get("replace") or "").split("|")]
    if len(old) < 2 or len(old) != len(new):
        return op
    flat = [" ".join(part.replace(" / ", " ").split()) for part in old]
    found = []
    for block, rows in facts.table_rows.items():
        for row in rows:
            cells = [" ".join(cell.split()) for cell in row]
            for first in range(len(cells) - len(flat) + 1):
                part = cells[first : first + len(flat)]
                if (
                    part[0].endswith(flat[0])
                    and part[-1].startswith(flat[-1])
                    and part[1:-1] == flat[1:-1]
                ):
                    found.append((block, row, first))
    if len(found) != 1:
        return op
    block, row, first = found[0]
    values = list(row)
    for number, (was, now) in enumerate(zip(old, new), start=first):
        if was != now:
            held = " ".join(values[number].split())
            values[number] = held.replace(flat[number - first], now)
    named = " | ".join(" ".join(cell.split()) for cell in row)
    return {"op": "set_table_row", "block": block, "row": named, "values": values}


def named_row(op, facts, said):
    """A deletion in a table on the one row whose name the user's words hold.

    "Xóa dòng trang trí trong bảng" was planned on the row above "Hoạt động trang trí và chuẩn
    bị" (measured 2026-12-31).
    """
    rows = facts.table_rows.get(op.get("block")) or ()
    if op.get("op") != "delete_table_row" or len(rows) < 3:
        return op
    heard = re.search(r"\b(?:dong|hang|muc|phan|khoan|row)\b(.*)", fold(said), re.S)
    words = re.findall(r"\w+", heard[1] if heard else "")

    def shared(row):
        """The longest run of words that the message and the name of a row have in common."""
        name = next((cell for cell in row if re.search(r"[^\W\d_]{2}", cell)), "")
        held = re.findall(r"\w+", fold(name))
        runs = [
            size
            for size in range(1, len(held) + 1)
            for start in range(len(held) - size + 1)
            for at in range(len(words) - size + 1)
            if held[start : start + size] == words[at : at + size]
        ]
        best = max(runs, default=0)
        return best if best > 1 or best == len(held) else 0

    marks = [shared(row) for row in rows[1:]]
    best = max(marks, default=0)
    own = fold(" ".join(re.findall(r"\w+", str(op.get("row")))))
    for row, mark in zip(rows[1:], marks):
        # "Xóa dòng A và dòng B": this deletion is already on a row the message names.
        if mark > 1 and own == fold(" ".join(re.findall(r"\w+", " ".join(row)))):
            return op
    if not best or marks.count(best) > 1:
        return op
    right = rows[1 + marks.index(best)]
    return {**op, "row": " | ".join(" ".join(cell.split()) for cell in right)}


def on_table(op, facts):
    """A row operation on the block of a table, with a row only when the table holds it.

    The planner gave the heading over the table as its block, and "bottom" or "true" as the
    row to follow (measured 2026-12-31).
    """
    block, row = op.get("block"), str(op.get("row") or "").strip()
    if block not in facts.table_lines and isinstance(block, int) and facts.table_lines:

        def fits(table):
            held = fold(" | ".join(facts.table_lines[table]))
            named = op["op"] != "add_table_row" and fold(row) in held
            # A heading stands over its table, so the next one is nearer than the last one.
            return not named, abs(table - block) + (0.5 if table < block else 0)

        op = {**op, "block": min(facts.table_lines, key=fits)}
    if op["op"] == "add_table_row" and row and lost_table_rows([op], facts):
        op = {key: value for key, value in op.items() if key != "row"}
    return op


def empty_deletions(ops, facts, said):
    """The plan's deletions that take away empty lines alone though the user named a text.

    "xóa dòng dọn dẹp trong bảng" deleted the empty line under the table, and the answer said
    that the row was gone (measured 2026-12-31).
    """
    if not facts.places or re.search(
        r"\b(?:dong|doan|trang) (?:trong|trang|thua)\b", fold(said)
    ):
        return []
    found = []
    for op in ops:
        start = op.get("start")
        if op.get("op") != "delete_block" or not isinstance(start, int):
            continue
        end = op["end"] if isinstance(op.get("end"), int) else start
        numbers = range(start, end + 1)
        if not any(n in facts.table_lines for n in numbers) and not any(
            str(facts.places.get(n, "")).strip() for n in numbers
        ):
            found.append(start)
    return found


def loose_rows(ops, facts, said):
    """Tables under which the plan writes a paragraph though the user asked for a row."""
    if not re.search(r"\bbang\b", fold(said)):
        return []
    return [
        op["src"]["block"]
        for op in ops
        if op.get("op") == "add_paragraph_like"
        and type(op.get("src")) is dict
        and op["src"].get("block") in facts.table_lines
    ]


def lost_table_rows(ops, facts):
    """(block, text) of table rows a plan names by a text that the table does not hold."""
    lost = []
    for op in ops:
        row = str(op.get("row") or "").strip()
        if (
            op.get("op") in ("add_table_row", "set_table_row", "delete_table_row")
            and row
        ):
            held = fold(" | ".join(facts.table_lines.get(op.get("block"), ())))
            if not all(fold(part.strip()) in held for part in row.split("|")):
                lost.append((op.get("block"), row))
    return lost


WRITTEN_IN = re.compile(r"\b(?:ghi(?! chu)|dien(?! thoai)|nhap|viet)\b")


def empty_new_column(ops, said):
    """Whether the plan only adds the column though the user also gave a text for it."""
    found = NEW_COLUMN.search(fold(said))
    return bool(
        found
        and WRITTEN_IN.search(fold(said)[found.end() :])
        and [op.get("op") for op in ops] == ["add_column"]
        and not ops[0].get("formula")
    )


def whole_rows(ops):
    """Put the cells written after a new row into that row's own values.

    The planner often adds a row with its first value only and writes the others as cells
    of that row number. The host may move the row, and the cells would then land on another
    row's data, so the row carries all of its values. Formulas stay as they are, and so
    does a cell that could belong to two new rows.
    """
    result, new = [], []
    for op in ops:
        name, values = op.get("op"), op.get("values")
        if name == "insert_row" and isinstance(values, list):
            op = {**op, "values": list(values)}
            new.append(op)
        elif name == "set_cell":
            place, value = cell_place(op), op.get("value")
            rows = [
                row
                for row in new
                if row.get("sheet") == op.get("sheet")
                and place == (len(row["values"]) + 1, row.get("at"))
            ]
            if len(rows) == 1 and value is not None and not str(value).startswith("="):
                rows[0]["values"].append(value)
                continue
        result.append(op)
    return result


def missing_quotes(ops, facts, said):
    """Quoted texts for a new row that the plan writes nowhere.

    Under the same conditions as ``missing_numbers``. A quote found in one row of the file,
    a sheet name or a file name is a place, not data for the new row.
    """
    rows = [op for op in ops if op.get("op") in ("insert_row", "append_row")]
    if not only_adds(said) or not any(
        len(op.get("values") or ()) < facts.widths.get(op.get("sheet"), 0)
        for op in rows
    ):
        return []

    def tokens(text):
        return set(re.findall(r"\w+", fold(str(text))))

    held = {}
    for (sheet, cell), value in facts.cells.items():
        row = (sheet, re.sub(r"\D", "", cell))
        held[row] = held.get(row, set()) | tokens(value)
    places = [*held.values(), *(tokens(name) for name in facts.widths)]
    written = tokens(json.dumps(ops, ensure_ascii=False))
    lost = []
    for match in ANY_QUOTED.finditer(unicodedata.normalize("NFC", said)):
        quote = next(group for group in match.groups() if group).strip()
        wanted = tokens(quote)
        if not wanted or wanted <= written or any(wanted <= place for place in places):
            continue
        if not re.search(r"\.\w{2,4}$", quote):
            lost.append(quote)
    return lost


def is_said(value, said):
    """Whether the message holds this value; numbers match without their separators."""
    if isinstance(value, (int, float)) or re.fullmatch(r"\d+(?:[.,]\d+)*", str(value)):
        number = re.sub(r"[.,]", "", str(value))
        spoken = re.sub(r"(?<=\d)[.,](?=\d)", "", said)
        return number in re.findall(r"\d+", spoken)
    return fold(str(value)) in fold(said)


def is_copy(op, facts, news, said):
    """Whether a cell write only repeats the file around a new row.

    The planner likes to write the moved rows and the totals again, and often one row off.
    The executor moves the rows and extends a totals range by itself.
    """
    sheet, place = op.get("sheet"), cell_place(op)
    total, value = facts.totals.get(sheet), op.get("value", op.get("formula"))
    if place is None:
        return False
    column = re.sub(r"\d", "", str(op["cell"]).upper())
    held = facts.cells.get((sheet, f"{column}{place[1]}"))
    if held is not None and not str(held).startswith("="):
        return True
    if total is None or total != facts.last_rows.get(sheet):
        return False
    summed = ":" in str(facts.cells.get((sheet, f"{column}{total}"), ""))
    if str(value).startswith("="):
        own = any(row.get("at") == place[1] for row in news)
        return summed and (place[1] >= total or own and ":" in str(value))
    if held is not None:
        return True
    return place[1] > total and (
        not is_said(value, said)
        or any(
            facts.cells.get((sheet, f"{column}{row}")) == value
            for row in range(1, total + 1)
        )
    )


def outside_data(op, facts, said):
    """Whether a cell write lands on the totals row or under the data, unasked."""
    sheet, place = op.get("sheet"), cell_place(op)
    total = facts.totals.get(sheet)
    if place is None or TOTAL_WORD.search(fold(said)):
        return False
    return place[1] > facts.last_rows.get(sheet, 0) or (
        place[1] == total and str(held_value(op, facts)).startswith("=")
    )


def held_value(op, facts):
    """The value the file holds in the cell of a ``set_cell``, or None."""
    return facts.cells.get((op.get("sheet"), str(op.get("cell", "")).upper()))


def lost_totals(ops, facts, said):
    """(sheet, cell) of totals formulas a plain value would replace, unasked.

    Under new rows the totals row has moved, so a cell just below the data means it too.
    """
    if TOTAL_WORD.search(fold(said)):
        return []
    found = []
    for op in ops:
        place, sheet = cell_place(op), op.get("sheet")
        total = facts.totals.get(sheet)
        if op.get("op") != "set_cell" or place is None or total is None:
            continue
        if op.get("value") is None or str(op["value"]).startswith("="):
            continue
        added = sum(
            other.get("op") in ("insert_row", "append_row")
            and other.get("sheet") == sheet
            for other in ops
        )
        column = re.sub(r"\d", "", str(op["cell"]).upper())
        summed = ":" in str(facts.cells.get((sheet, f"{column}{total}"), ""))
        if summed and total <= place[1] <= total + added:
            found.append((sheet, f"{column}{place[1]}"))
    return found


def own_cells_only(ops, facts, said):
    """Beside a new row, cell writes fill that row or an empty place.

    With one new row in the sheet, a value from the message in the row's next column is the
    row's own, whatever row number the planner gave it. When the message also changes
    something, that holds only for a number that would land outside the data rows.
    """
    adds = only_adds(said)
    result = []
    news = {}
    for op in ops:
        if op.get("op") in ("insert_row", "append_row") and op.get("values"):
            op = {**op, "values": list(op["values"])}
            news.setdefault(op.get("sheet"), []).append(op)
        result.append(op)
    kept = []
    for op in result:
        rows = news.get(op.get("sheet"))
        if op.get("op") != "set_cell" or not rows:
            kept.append(op)
            continue
        place, value = cell_place(op), op.get("value")
        if (
            len(rows) == 1
            and place is not None
            and place[0] == len(rows[0]["values"]) + 1
            and place[0] <= facts.widths.get(op.get("sheet"), 0)
            and value is not None
            and not str(value).startswith("=")
            and is_said(value, said)
            and (adds or outside_data(op, facts, said))
        ):
            rows[0]["values"].append(value)
        elif not adds or not is_copy(op, facts, rows, said):
            kept.append(op)
    return kept


def numbers_only(ops):
    """Whether the plan does nothing but write numbers into cells."""
    return all(op.get("op") == "set_cell" and is_number(op.get("value")) for op in ops)


def row_of_all(shared, said):
    """The one row that holds every text the message names, as a set; empty when unclear.

    "Hạnh" and "Bếp" are each on two rows, and together on one (ADR-230 §22). A row number
    ("dòng 4") decides only between rows that hold all the texts.
    """
    rows = set.intersection(*shared)
    told = {
        int(number)
        for number in re.findall(r"\b(?:dong|hang|row)\s+(?:so )?(\d+)\b", fold(said))
    }
    if rows & told:
        rows &= told
    return rows if len(rows) == 1 else set()


def unnamed_rows(ops, facts, said):
    """(sheet, cell, named row) where the plan changes a row the user did not name.

    Only when the message names a row by one of its texts and the plan changes a value of
    another row while the named one stays. A place given by its neighbour, or everything
    but the named row, is the planner's to read.
    """
    if OTHER_ROWS.search(fold(said)):
        return []
    spoken = " ".join(re.findall(r"\w+", typed(said)))
    found = []
    for sheet in {op.get("sheet") for op in ops if op.get("op") == "set_cell"}:
        named, holders = set(), {}
        for (title, cell), value in facts.cells.items():
            row = int(re.sub(r"\D", "", cell))
            if title != sheet or row <= facts.heads.get(sheet, 1):
                continue
            if not isinstance(value, str):
                continue
            if value.startswith("=") or row == facts.totals.get(sheet):
                continue
            holders.setdefault(" ".join(re.findall(r"\w+", typed(value))), set()).add(
                row
            )
        shared = []
        for text, rows in holders.items():
            if len(text) > 1 and names_text(text, spoken):
                named |= rows if len(rows) == 1 else set()
                shared.append(rows)
        if not named and shared and numbers_only(ops):
            named = row_of_all(shared, said)
        changed = {}
        for op in ops:
            cell = str(op.get("cell", "")).upper()
            held = facts.cells.get((sheet, cell)) if op.get("sheet") == sheet else None
            if op.get("op") != "set_cell" or held is None or cell_place(op) is None:
                continue
            if not str(held).startswith("=") and fold(cell) not in fold(said):
                changed[cell] = cell_place(op)[1]
        left = named - set(changed.values())
        if left:
            found += [
                (sheet, cell, min(left))
                for cell, row in changed.items()
                if row not in named
            ]
    return found


def missing_numbers(ops, facts, said):
    """Numbers the user gave for new rows that the plan writes nowhere.

    Only when a new row is shorter than the sheet is wide. A number that counts the rows
    ("thêm 2 mặt hàng") is not one of them.
    """
    rows = [op for op in ops if op.get("op") in ("insert_row", "append_row")]
    if not only_adds(said) or not any(
        len(op.get("values") or ()) < facts.widths.get(op.get("sheet"), 0)
        for op in rows
    ):
        return []
    spoken = unicodedata.normalize("NFC", said)
    for name in facts.widths:
        spoken = spoken.replace(name, " ")
    # Whole numbers only: "A2" or "NC-5A" is a name, "dòng 6" a place.
    given = re.findall(
        r"(?<![\w.,-])(?<!dòng )(?<!hàng )(?<!dong )(?<!hang )(?<!row )\d+(?:[.,]\d+)*(?![\w-])",
        spoken,
    )
    written = re.sub(r"(?<=\d)[.,](?=\d)", "", json.dumps(ops, ensure_ascii=False))
    held = set(re.findall(r"\d+", written))
    lost = [number for number in given if re.sub(r"[.,]", "", number) not in held]
    if str(len(rows)) in lost:
        lost.remove(str(len(rows)))
    return lost


def blank_rows(ops, said):
    """New rows without any value that the user did not ask for.

    Seen for "add a column": the plan put an empty row under the header and moved every
    formula off its row.
    """
    plain_said = fold(said or "")
    column = NEW_COLUMN.search(plain_said)
    if not column and re.search(r"\b(?:dong|hang|rows?|lines?)\b", plain_said):
        return []
    return [
        op
        for op in ops
        if op.get("op") in ("insert_row", "append_row", "add_table_row")
        and not any(str(value or "").strip() for value in op.get("values") or ())
    ]


def translated_values(ops, said):
    """Vietnamese texts of a new row that the user described without any Vietnamese mark.

    "Gloves" became "Găng tay" in development: the agent's note had translated it. The
    message must give the row itself, so one of the row's numbers has to be in it. An
    unmarked Vietnamese message holds the same letters and is not a translation.
    """
    spoken = unicodedata.normalize("NFC", said or "")
    if not spoken.isascii() or not only_adds(spoken):
        return []
    letters = " ".join(re.findall(r"\w+", fold(spoken)))
    numbers = set(re.findall(r"\d+", spoken))
    found = []
    for op in ops:
        values = op.get("values") or ()
        if op.get("op") not in ("insert_row", "append_row") or not any(
            str(value) in numbers for value in values
        ):
            continue
        found += [
            value
            for value in values
            if isinstance(value, str)
            and not value.isascii()
            and " ".join(re.findall(r"\w+", fold(value))) not in letters
        ]
    return found


def above_total(op, facts, said):
    """A new row placed under the last totals row goes above it, unless asked for there."""
    total = facts.totals.get(op.get("sheet"))
    if (
        op.get("op") != "insert_row"
        or total is None
        or total != facts.last_rows.get(op.get("sheet"))
        or not isinstance(op.get("at"), int)
        or op["at"] <= total
        or BELOW_TOTAL.search(fold(said))
    ):
        return op
    return {"op": "append_row", "sheet": op["sheet"], "values": op.get("values")}


def row_places(said):
    """How many places in a list the message names for its new rows, outside quoted texts."""
    spoken = ANY_QUOTED.sub(" ", unicodedata.normalize("NFC", said or "")).casefold()
    spoken = NO_ROW_PLACE.sub(" ", " ".join(spoken.split()))
    pattern = ROW_PLACE_PLAIN if spoken.isascii() else ROW_PLACE
    return len(pattern.findall(spoken))


def one_plain_list(facts, sheet):
    """Whether the sheet is one list: no gap, group heading or note between its rows."""
    last, total = facts.last_rows.get(sheet, 0), facts.totals.get(sheet)
    if total is not None and total != last:
        return False
    filled = {
        row: cells for (name, row), cells in data_rows(facts).items() if name == sheet
    }
    end = last if total is None else total - 1
    return set(filled) == set(range(2, end + 1)) and all(
        len(cells) > 1 for cells in filled.values()
    )


NEW_ROW_SAID = re.compile(
    r"\b(?:them|chen|insert|add)\b(?: \w+){0,2} (?:dong|hang|row)\b"
)


ROW_NUMBER = re.compile(r"(?:stt|tt|so tt|so thu tu|no)\.?")


def open_row(facts, sheet):
    """The first row under the heads that holds formulas and its number alone, or None."""
    rows, head = {}, facts.heads.get(sheet)
    for (title, cell), value in facts.cells.items():
        if title == sheet and head:
            rows.setdefault(int(re.sub(r"\D", "", cell)), {})[
                re.sub(r"\d", "", cell)
            ] = value
    total = facts.totals.get(sheet) or max(rows, default=0) + 1
    for row in sorted(rows):
        texts = [
            value
            for column, value in rows[row].items()
            if str(value)[:1] != "="
            and not ROW_NUMBER.fullmatch(
                fold(str(facts.cells.get((sheet, f"{column}{head}"), ""))).strip()
            )
        ]
        if head and head < row < total and rows[row] and not texts:
            return row
    return None


def into_open_row(ops, facts, said):
    """The plan that fills the first empty row of a ready table where it put in a new one.

    "Ngày 1 nặng 62,5 kg" went into a row pushed in above 31 rows that wait for just that
    (measured 2026-12-31).
    """
    added = [op for op in ops if op.get("op") in ("insert_row", "append_row")]
    if len(added) != 1 or NEW_ROW_SAID.search(fold(said)):
        return ops
    (new,) = added
    sheet, row = new.get("sheet"), open_row(facts, new.get("sheet"))
    if row is None:
        return ops
    was = new.get("at") if new["op"] == "insert_row" else None
    cells = {}
    for number, value in enumerate(new.get("values") or (), 1):
        if value not in ("", None) and str(value)[:1] != "=":
            cells[column_name(number)] = {"value": value}
    left = []
    for op in ops:
        place = cell_place(op) if op.get("op") == "set_cell" else None
        if op is new:
            left.append(None)
        elif place and op.get("sheet") == sheet and place[1] in (was, row):
            kept = {key: op[key] for key in ("value", "formula") if key in op}
            written = str(kept.get("value", kept.get("formula", "")))
            if written and written[:1] != "=":
                cells[column_name(place[0])] = kept
        else:
            left.append(op)
    held = facts.cells
    made = [
        {"op": "set_cell", "sheet": sheet, "cell": f"{column}{row}", **value}
        for column, value in sorted(
            cells.items(), key=lambda one: (len(one[0]), one[0])
        )
        if (sheet, f"{column}{row}") not in held
    ]
    at = left.index(None)
    # A new column has to be there before its cell is written.
    rest = [op for op in left if op is not None]
    first = [op for op in rest if op.get("op") == "add_column"]
    after = [op for op in left[at + 1 :] if op not in first]
    return [*first, *(op for op in left[:at] if op not in first), *made, *after]


MONTH_OF = re.compile(r"\bthang (\d{1,2})(?: nam |\s*[-/.]\s*)(\d{4})\b")
BARE_DAY = re.compile(r"(?:ngay )?(\d{1,2})(?:/(\d{1,2}))?")


CAPITAL_LINE = 90


def kept_capitals(ops, facts, said):
    """The plan with a new title in capitals where the old one was, unless the user typed it.

    "BẾP QUẠT" became "Chuyến tàu cuối ngày" (measured 2026-12-31).
    """
    made = []
    for op in ops:
        kind, key = op.get("op"), {"set_text": "text", "find_replace": "replace"}
        new, old = op.get(key.get(kind, "-")), None
        if kind == "set_text":
            old = facts.places.get((op.get("where") or {}).get("block"))
        elif kind == "find_replace":
            old = op.get("find") if op.get("find") in facts.places.values() else None
        old = str(old or "").strip()
        if (
            isinstance(new, str)
            and old.isupper()
            and 4 < len(old) <= CAPITAL_LINE
            and 0 < len(new.strip()) <= CAPITAL_LINE
            and typed(new) not in typed(said)
        ):
            op = {**op, key[kind]: new.upper()}
        made.append(op)
    return made


SAID_DAY = re.compile(r"\bngay (?:mung |mong )?(\d{1,2})(?:/(\d{1,2})(?:/\d{4})?)?\b")
FULL_DATE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})")
DATE_MADE_UP = re.compile(r"/(?:1[0-8]\d\d|19[0-4]\d)$")
SMALL_NUMBER = re.compile(r"-?\d{1,3}[.,]\d{1,2}|-?[1-9]\d{0,8}")
VN_THOUSANDS = re.compile(r"[1-9]\d{0,2}(?:\.\d{3})+")


def head_words(facts, ops, sheet, column):
    """The words of the head of an Excel column, also of one the plan adds."""
    new = [op.get("header") for op in ops if op.get("op") == "add_column"]
    head, wide = facts.heads.get(sheet), facts.widths.get(sheet, 0)
    text = str(facts.cells.get((sheet, f"{column_name(column)}{head}"), ""))
    if 0 < column - wide <= len(new):
        text = str(new[column - wide - 1])
    return set(re.findall(r"[^\W\d]+", fold(text)))


ENTRY_OPS = {"set_cell", "insert_row", "append_row"}
SAID_NUMBER = re.compile(
    r"(?<![\w/.,:-])(\d{1,3}(?:\.\d{3})+|\d+(?:[.,]\d{1,2})?)(?![\w/:%]|[.,/-]\d)"
    r"(?!\s*(?:%|(?:nghin|ngan|trieu|ty|k|tr|dong|d|vnd)\b))"
)
NOT_A_VALUE = re.compile(
    r"\b(?:thu|so|dong|hang|cot|o|trang|sheet|ngay|thang|nam|quy|tuan|lop|khoi|phong|to|khu|"
    r"luc|top|row|column|day|week)\s*$"
)


def spoken_number(text):
    """ "10.500" as 10500 and "62,5" as 62.5, None for anything else."""
    if VN_THOUSANDS.fullmatch(text):
        return float(text.replace(".", ""))
    try:
        return float(text.replace(",", "."))
    except ValueError:
        return None


_UNIT = r"(?:tỷ|tỉ|triệu|trieu|tr|nghìn|nghin|ngàn|ngan)"
# "6 triệu", "1,5 tỷ", "250k", "5 triệu 420 nghìn", "4.500.000đ". A figure, a word for one or a
# slash behind it may give it another reading ("1tr2", "2 triệu lẻ 50 nghìn", "5 triệu/người").
CLEAR_AMOUNT = re.compile(
    rf"(?:(\d{{1,3}}(?:[.,]\d{{1,2}})?)\s*({_UNIT})(?:\s*(\d{{1,3}})\s*({_UNIT}|k))?"
    r"|(\d{2,3})(k)|(\d{1,3}(?:[.,]\d{3})+)\s*(?:đồng|đ|vnđ|vnd))"
    r"(?!\w|\s*[\d/-]|\s*(?:rưỡi|ruoi|một|mốt|hai|ba|bốn|tư|năm(?! \d)|sáu|bảy|tám|chín|mười"
    r"|trăm|không|lẻ|linh)\b|\s*và\s+\d)"
)


def amount_of(match):
    """The value of one ``CLEAR_AMOUNT``."""
    figure, unit, tail, small, short, k, full = match.groups()
    if full:
        return plain_number(full)
    value = float((figure or short).replace(",", ".")) * UNITS.get(unit or k, 1000)
    return round(value + int(tail or 0) * UNITS.get(small, 1000))


def lost_amounts(ops, facts, text):
    """The amounts said right behind the head of a column that gets nothing: ["5.420.000"].

    "Dự định 6 triệu, thực tế 5 triệu 420 nghìn" lost the second one (2026-12-31). The planner
    writes what is told here into the user's file, so an amount that is said in any other way
    (corrected, compared, explained) is left out.
    """
    if len({op.get("sheet") for op in ops}) != 1:
        return []
    sheet, filled, rows, found = ops[0].get("sheet"), set(), set(), []
    for op in ops:
        if at := cell_place(op):
            filled.add(at[0])
            rows.add(at[1])
        values = enumerate(op.get("values") or (), 1)
        filled |= {column for column, value in values if value not in (None, "")}
    for match in CLEAR_AMOUNT.finditer(text):
        before = re.sub(r"[\s:=]*(?:\bla\s*)?$", "", fold(text[: match.start()]))
        for column in range(1, facts.widths.get(sheet, 0) + 1):
            letters = column_name(column)
            head = str(facts.cells.get((sheet, f"{letters}{facts.heads[sheet]}")) or "")
            head = fold(re.sub(r"\(.*", "", head)).strip()
            if len(head) < 3 or not re.search(rf"(?<!\w){re.escape(head)}$", before):
                continue
            inside = {
                cell: value
                for (place, cell), value in facts.cells.items()
                if place == sheet and re.fullmatch(rf"{letters}\d+", cell)
            }
            if (
                column not in filled
                and not any(str(value)[:1] == "=" for value in inside.values())
                and all(inside.get(f"{letters}{row}") in (None, "") for row in rows)
            ):
                found.append(match)
    return [f"{amount_of(match):,}".replace(",", ".") for match in found]


def left_numbers(ops, facts, said):
    """The numbers a message gives for a table that no cell of the plan gets.

    "Người thứ nhất là Lan làm 180 giờ" wrote the name alone and told nothing about the
    hours, and "dự định 6 triệu, thực tế 5 triệu 420 nghìn" lost its second amount
    (measured 2026-12-31).
    """
    if not ops or not facts.heads or {op.get("op") for op in ops} - ENTRY_OPS:
        return []
    plain, written = fold(unicodedata.normalize("NFC", said)), set()
    values = [op.get(key) for op in ops for key in ("value", "formula")]
    values += [value for op in ops for value in op.get("values") or ()]
    for value in (*values, *facts.cells.values()):
        if is_number(value):
            written.add(float(value))
        else:
            for text in re.findall(r"\d[\d.,]*", str(value or "")):
                written.add(spoken_number(text.rstrip(".,")))
    return list(
        dict.fromkeys(
            match[1]
            for match in SAID_NUMBER.finditer(plain)
            if not NOT_A_VALUE.search(plain[: match.start()])
            and spoken_number(match[1]) not in written
        )
    ) + lost_amounts(ops, facts, typed(said))


def real_numbers(ops, facts):
    """The plan with "62.5" and "8.000" as numbers: no formula counts with a text."""
    made = []
    for op in ops:
        text, place = (
            op.get("value"),
            (op.get("sheet"), str(op.get("cell", "")).upper()),
        )
        if (
            op.get("op") == "set_cell"
            and isinstance(text, str)
            and not isinstance(facts.cells.get(place), str)
        ):
            words, spot = set(re.findall(r"[^\W\d]+", fold(text))), cell_place(op)
            digits = re.findall(r"\d+(?:[.,]\d+)*", text)
            if spot and words and len(digits) == 1:
                # "Đi 8000 bước" under "Số bước đi": a number with the words of its head.
                if words <= head_words(facts, ops, op.get("sheet"), spot[0]):
                    text = digits[0]
            if VN_THOUSANDS.fullmatch(text.strip()):
                op = {**op, "value": int(text.replace(".", ""))}
            elif SMALL_NUMBER.fullmatch(text.strip()):
                number = float(text.replace(",", "."))
                op = {**op, "value": int(number) if number.is_integer() else number}
        made.append(op)
    return made


def full_days(ops, facts, name, said=""):
    """The plan with "Ngày 1" as a date of the month the file is for, in a column of days.

    The day is the one the user says: "ngày 2" was planned as the tenth, the number of its
    row (measured 2026-12-31).
    """
    spoken = set(SAID_DAY.findall(fold(unicodedata.normalize("NFC", said))))
    texts = [str(v) for v in facts.cells.values() if isinstance(v, str)]
    found = {
        (int(month), int(year))
        for text in (name, *texts)
        for month, year in MONTH_OF.findall(fold(unicodedata.normalize("NFC", text)))
    }
    ((month, year),) = found if len(found) == 1 else ((0, 0),)
    made = []
    for op in ops:
        place = cell_place(op) if op.get("op") == "set_cell" else None
        head = place and facts.cells.get(
            (op["sheet"], f"{column_name(place[0])}{facts.heads.get(op['sheet'])}")
        )
        text = fold(str(op.get("value", ""))).strip()
        day = BARE_DAY.fullmatch(text) or FULL_DATE.fullmatch(text)
        if day and re.match(r"ngay\b", fold(str(head or ""))):
            number = int(day[1])
            if len(spoken) == 1:
                ((only, at),) = spoken
                if int(at or month) == month:
                    number = int(only)
            if not month:
                # No month is known: "Ngày 1", not the first of January 1900.
                if DATE_MADE_UP.search(text) and text not in said:
                    op = {**op, "value": f"Ngày {number}"}
            elif 1 <= number <= 31 and int(day[2] or month) == month:
                op = {**op, "value": f"{number:02d}/{month:02d}/{year}"}
        made.append(op)
    return made


def rows_in_place(ops, facts, said):
    """The plan with its new rows at the end of the list, or together, as the message asks.

    Live 2026-12-25: "Thêm hàng Cà phê 70" went above the last row in one run, and two new
    rows numbered 4 and 5 under a list that ends at row 3 left row 5 empty: the numbers are
    rows of the file before the change. A place the message names is kept.
    """
    added = [op for op in ops if op.get("op") in ("insert_row", "append_row")]
    inserts = [op for op in added if op.get("op") == "insert_row"]
    sheets = {op.get("sheet") for op in added}
    if not inserts or len(sheets) != 1:
        return ops
    (sheet,) = sheets
    spots = [op.get("at") for op in inserts]
    if sheet not in facts.last_rows or not all(isinstance(at, int) for at in spots):
        return ops
    places, total = row_places(said), facts.totals.get(sheet)
    # Another change in the sheet may count its rows from the planned place.
    alone = all(
        op in added or str(op.get("value", op.get("formula", ""))).startswith("=")
        for op in ops
        if op.get("sheet") == sheet
    )
    past = total is None and min(spots) > facts.last_rows[sheet]
    if past or (not places and alone and one_plain_list(facts, sheet)):
        return [
            {"op": "append_row", "sheet": sheet, "values": op.get("values")}
            if op in inserts
            else op
            for op in ops
        ]
    first = spots[0]
    if places == 1 and alone and spots == list(range(first, first + len(spots))):
        return [{**op, "at": first} if op in inserts else op for op in ops]
    return ops


def only_adds(said):
    """Whether the message asks for new content and for no change of what is there."""
    spoken = fold(ANY_QUOTED.sub(" ", unicodedata.normalize("NFC", said or "")))
    # "lưu bản sửa" names the copy to save, not an edit.
    spoken = re.sub(r"\bban (?:da )?sua\b", " ", spoken)
    return bool(ADD_WORD.search(spoken)) and not CHANGE_WORD.search(spoken)


def data_rows(facts):
    """The filled cells of each data row, by (sheet, row): no header, no totals row."""
    rows = {}
    for (sheet, cell), value in facts.cells.items():
        column, row = re.fullmatch(r"([A-Z]+)(\d+)", cell).groups()
        if int(row) > facts.heads.get(sheet, 1) and int(row) != facts.totals.get(sheet):
            rows.setdefault((sheet, int(row)), {})[column] = value
    return rows


def is_number(value):
    """Whether a cell or plan value is a plain number."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def typed(text):
    """A text as typed, lower case, one space apart. ``fold`` of it has the same length."""
    return " ".join(unicodedata.normalize("NFC", str(text or "")).casefold().split())


def misread(label, said):
    """The spans of ``said`` that equal ``label`` only once the marks are gone.

    "tổ Phục vụ" does not name the row "Phúc". A message typed without marks has none.
    """
    said, label = typed(said), typed(label)
    plain_said = fold(said)
    if said == plain_said or len(said) != len(plain_said):
        return []
    return [
        found.span()
        for found in re.finditer(rf"(?<!\w){re.escape(fold(label))}(?!\w)", plain_said)
        if said[found.start() : found.end()] != label
    ]


def names_text(label, said):
    """Whether the message holds this whole text of the file, marks included."""
    found = re.findall(
        rf"(?<!\w){re.escape(fold(typed(label)))}(?!\w)", fold(typed(said))
    )
    return len(found) > len(misread(label, said))


def other_row_named(label, place, rows, text):
    """Whether ``text`` also names a row other than ``place``, apart from ``label``.

    ``text`` is typed as the user did; which of the two rows is meant is not settled here.
    """
    text = re.sub(rf"(?<!\w){re.escape(typed(label))}(?!\w)", " ", typed(text))
    holders = {}
    for row, cells in rows.items():
        for value in cells.values():
            if isinstance(value, str) and len(value.strip()) > 1 and value[0] != "=":
                holders.setdefault(value.strip(), set()).add(row)
    return any(
        place not in where and names_text(value, text)
        for value, where in holders.items()
    )


def asked_changes(facts, said):
    """The changes the message spells out, and the message without them.

    "đổi Phân bón thành 25" names one row of the file and its new number. Each change is a
    ``set_cell``; it needs a row found once, and one numeric column or a named header.
    """
    spoken = typed(said)
    text = fold(spoken)
    if len(text) != len(spoken):
        return [], said
    labels, rows, written = {}, data_rows(facts), {}
    for place, cells in rows.items():
        for value in cells.values():
            if isinstance(value, str) and not value.startswith("="):
                labels.setdefault(fold(value).strip(), set()).add(place)
                written[fold(value).strip()] = value.strip()
    changes = []
    # Longest first, so "xeng nho" is not read as "xeng".
    for label in sorted(labels, key=len, reverse=True):
        if len(label) < 2 or len(labels[label]) != 1:
            continue
        ((sheet, row),) = labels[label]
        heard = text
        for start, end in misread(written[label], spoken):
            heard = f"{heard[:start]}{'_' * (end - start)}{heard[end:]}"
        found = re.search(
            r"(?:\b(?P<verb>sua|doi|thay|chinh|cap nhat|dat lai|tang|giam|change|update|set|"
            r"edit)\b(?P<what>(?:(?!\bva\b|\broi\b|\bthem\b|[,;.\n]).){0,40}?))?"
            rf"(?<!\w)[“\"']?{re.escape(label)}[”\"']?(?!\w)"
            r"(?:(?!\bva\b|\broi\b|\bthem\b|[,;\n]).){0,30}?"
            r"\b(?:thanh|con|len|xuong|to)\s+(?P<number>\d{1,3}(?:[.,]\d{3})+|\d+)"
            # "5,5" is one number, and not 5.
            r"(?=\s*(?:$|[,.;\n](?!\d)|(?:va|roi|trong|o|nhe|nha|giup|cho|luu|and|then|in)\b))",
            heard,
        )
        if not found or re.search(r"\b(?:ten|chu|name)\b", found["what"] or ""):
            continue
        part = slice(*found.span())
        if other_row_named(written[label], (sheet, row), rows, spoken[part]):
            continue
        numeric = [c for c, v in rows[(sheet, row)].items() if is_number(v)]
        named = [
            column
            for column in numeric
            if (header := fold(str(facts.cells.get((sheet, f"{column}1"), ""))).strip())
            and header in text[part]
        ]
        columns = named if len(named) == 1 else numeric
        if len(columns) != 1:
            continue
        number = int(re.sub(r"[.,]", "", found["number"]))
        changes.append(
            {
                "op": "set_cell",
                "sheet": sheet,
                "cell": f"{columns[0]}{row}",
                "value": number,
            }
        )
        # Both stay one space apart, so a place in one is the same place in the other.
        text, spoken = (
            " ".join(f"{words[: found.start()]} {words[found.end() :]}".split())
            for words in (text, spoken)
        )
    return changes, text if changes else said


# "Xuống 5" is the new value itself; these words make it a step, a share or a sum.
STEPS = re.compile(
    r"\b(?:them|bot|moi|gap|lan|tong|nua|cong|tru|nhan|chia|phan tram|by|more|less|each|"
    r"total|times|percent)\b|%"
)


def stated_value(said):
    """The one new number the message states ("xuống 5", "thành 9"), or None.

    A place ("dòng 2", "ô C4") and an old value ("từ 7") are not new numbers. Any other
    number, or a word that asks for a calculation, leaves the value to the planner.
    """
    # The two messages of a joined request stay two clauses.
    text = fold(re.sub(r"\s*\n\s*", " ; ", unicodedata.normalize("NFC", said or "")))
    text = re.sub(
        r"\b(?:dong|hang|row|line|o|cell|cot|column)\s+(?:so |thu )?[a-z]{0,2}\d+\b|"
        r"\b(?:tu|from)\s+\d+(?:[.,]\d+)*(?=\s)",
        " ",
        text,
    )
    found = re.findall(
        r"\b(?:thanh|con|len|xuong|to)\s+(\d{1,3}(?:[.,]\d{3})+|\d+)"
        r"(?=\s*(?:$|[,.;](?!\d)|(?:o|cho|nhe|nha|a|giup|trong|roi|luu|in|for|please)\b))",
        text,
    )
    if len(found) != 1 or STEPS.search(text):
        return None
    if len(re.findall(r"\d+(?:[.,]\d+)*", text)) != 1:
        return None
    return int(re.sub(r"[.,]", "", found[0]))


def with_stated_value(ops, facts, said):
    """The plan with the number the user stated in the cells it changes.

    "Giảm lương xuống 5" was once planned as 7 - 5 = 2 (ADR-230 §22). Only a plan that is
    nothing but numbers over plain numbers is corrected.
    """
    value = stated_value(said)
    if value is None or not ops:
        return list(ops)
    for op in ops:
        place = (op.get("sheet"), str(op.get("cell", "")).upper())
        if op.get("op") != "set_cell" or op.get("formula"):
            return list(ops)
        if not is_number(op.get("value")) or not is_number(facts.cells.get(place)):
            return list(ops)
    ops = [op if op["value"] == value else {**op, "value": value} for op in ops]
    return on_named_column(on_named_row(ops, facts, said), facts, said)


def on_named_column(ops, facts, said):
    """The single stated number, moved to the one column the message names.

    Development: "Hạ lương của Hạnh" was planned in the column "Ca làm". A column whose
    header shares a word with the message, or a cell the user gave, stays as planned.
    """
    if len(ops) != 1:
        return ops
    sheet, cell = ops[0].get("sheet"), str(ops[0].get("cell", "")).upper()
    row = re.sub(r"\D", "", cell)
    words = re.findall(r"\w+", typed(said))
    if not row or fold(cell) in re.findall(r"\w+", fold(said)):
        return ops
    named = set()
    for (title, place), header in facts.cells.items():
        if title != sheet or re.sub(r"\D", "", place) != str(facts.heads.get(sheet, 1)):
            continue
        if not isinstance(header, str):
            continue
        heading = re.findall(r"\w+", typed(header))
        column = re.sub(r"\d", "", place)
        if column + row == cell and set(heading) & set(words):
            return ops
        if heading and names_text(" ".join(heading), " ".join(words)):
            if is_number(facts.cells.get((sheet, column + row))):
                named.add(column)
    return [{**ops[0], "cell": named.pop() + row}] if len(named) == 1 else ops


def on_named_row(ops, facts, said):
    """The single stated number, moved to the one row the message names.

    Live after #319 the planner kept row 4 for "Hạnh", "tổ Bếp" even when told row 2, so the
    edit was refused. Only one cell moves, within its column and onto a plain number.
    """
    wrong = unnamed_rows(ops, facts, said) if len(ops) == 1 else []
    if len(wrong) != 1:
        return ops
    sheet, cell, row = wrong[0]
    target = re.sub(r"\d+", "", cell) + str(row)
    if not is_number(facts.cells.get((sheet, target))):
        return ops
    return [{**ops[0], "cell": target}]


def apart_from(ops, changes):
    """The plan without its own attempt at each spelled-out change, wherever it put it."""
    left = list(ops)
    for change in changes:
        column, row = cell_place(change)

        def attempt(op):
            place = cell_place(op) if op.get("op") == "set_cell" else None
            if place is None or op.get("sheet") != change["sheet"]:
                return None
            if place == (column, row):
                return 0
            if str(op.get("value")) != str(change["value"]):
                return None
            return 1 if place[1] == row else 2 if place[0] == column else None

        tries = [
            (rank, i) for i, op in enumerate(left) if (rank := attempt(op)) is not None
        ]
        exact = [i for rank, i in tries if rank == 0]
        drop = set(exact or [i for _, i in sorted(tries)[:1]])
        left = [op for i, op in enumerate(left) if i not in drop]
    return left


def numeric_column(facts, sheet, column):
    """Whether the data rows hold plain numbers in this 1-based column, and only those."""
    letter = chr(64 + column) if column <= 26 else ""
    held = [
        cells.get(letter)
        for (name, _), cells in data_rows(facts).items()
        if name == sheet
    ]
    held = [value for value in held if value is not None]
    return bool(held) and all(is_number(value) for value in held)


def with_own_number(op, facts, said):
    """A new row whose number the planner left out or put into the name gets it back.

    "Thêm Kéo 4" became the name "Kéo 4" with an empty or invented amount. Not when the
    text is quoted, or when names of the file end in numbers too.
    """
    values, sheet = op["values"], op.get("sheet")
    spoken = re.sub(r"(?<=\d)[.,](?=\d{3})", "", said)
    for index, value in enumerate(values):
        match = isinstance(value, str) and re.fullmatch(
            r"(.*[^\W\d].*?)\s+(\d+)", value
        )
        if not match or not numeric_column(facts, sheet, index + 2):
            continue
        after = values[index + 1] if index + 1 < len(values) else None
        if after is not None and is_said(after, said) and str(after) != match[2]:
            continue
        letter = chr(65 + index)
        alike = any(
            re.search(r"\s\d+$", str(cells.get(letter, "")))
            for (name, _), cells in data_rows(facts).items()
            if name == sheet
        )
        quoted = any(
            fold(value) in fold(found[0]) for found in ANY_QUOTED.finditer(said)
        )
        if alike or quoted or re.findall(r"\d+", spoken).count(match[2]) != 1:
            continue
        values = [*values[:index], match[1], int(match[2]), *values[index + 2 :]]
        break
    return {**op, "values": values}


def with_numbers(ops, facts, said):
    """The new rows with the numbers the message leaves no doubt about."""
    if not only_adds(said):
        return ops
    ops = [
        with_own_number(op, facts, said)
        if op.get("op") in ("insert_row", "append_row") and op.get("values")
        else op
        for op in ops
    ]
    rows = [op for op in ops if op.get("op") in ("insert_row", "append_row")]
    lost = missing_numbers(ops, facts, said)
    if len(rows) != 1 or len(lost) != 1 or not rows[0].get("values"):
        return ops
    (row,), number = rows, re.sub(r"[.,]", "", lost[0])
    place = len(row["values"]) + 1
    if place > facts.widths.get(row.get("sheet"), 0) or not numeric_column(
        facts, row.get("sheet"), place
    ):
        return ops
    filled = {**row, "values": [*row["values"], int(number)]}
    return [filled if op is row else op for op in ops]


def only_replaced(ops):
    """The plan without replacements that only add the new words of another one.

    "Tên tiệm là Hoa Ban chứ không phải Hoa Mai" also made "Lịch sử hình thành" into "Lịch sử
    hình thành Hoa Ban" (measured 2026-12-30).
    """
    pairs = [
        (op, str(op.get("find", "")), str(op.get("replace") or ""))
        for op in ops
        if op.get("op") == "find_replace"
    ]
    swapped = [new for _, old, new in pairs if old and old not in new]

    def only_adds(op):
        if op.get("op") != "find_replace":
            return False
        old, new = str(op.get("find", "")), str(op.get("replace") or "")
        if not old or old not in new or old == new:
            return False
        added = " ".join(new.replace(old, " ", 1).split())
        return any(added in other for other in swapped)

    return [op for op in ops if not only_adds(op)]


def as_the_file_spells(op, facts):
    """A replacement whose text stands in the file in other capitals, on the file's spelling.

    The planner took "Tiệm Bánh Mì Hoa Mai" from the name of the file; the page has "Tiệm bánh
    mì Hoa Mai", so nothing matched and the edit failed (measured 2026-12-30).
    """
    if op.get("op") != "find_replace" or not str(op.get("find") or "").strip():
        return op
    find, texts = str(op["find"]), [str(text) for text in facts.places.values()]
    if any(find in text for text in texts):
        return op
    loose = re.compile(r"\s+".join(map(re.escape, find.split())), re.IGNORECASE)
    spelled = {match[0] for text in texts for match in loose.finditer(text)}
    if len(spelled) != 1:
        return op
    spelled = spelled.pop()
    words = dict(zip(find.split(), spelled.split()))
    new = re.sub(
        r"\S+", lambda word: words.get(word[0], word[0]), str(op.get("replace") or "")
    )
    return {**op, "find": spelled, "replace": new}


def lines_of_table(table):
    """Every line of a Word table, cell by cell; a merged cell counts once."""
    seen, lines = [], []
    for row in table.rows:
        for cell in row.cells:
            if not any(cell._tc is one for one in seen):
                seen.append(cell._tc)
                lines += cell.text.split("\n")
    return tuple(lines)


def table_changes(op, facts):
    """A text written over a whole Word table, as changes of the lines that differ.

    The outline shows a table as one block, so the planner wrote the block; no such write
    exists, and the program failed (measured 2026-12-30). ``op`` itself when the lines can not
    be matched one to one; ``whole_tables`` then tells the planner.
    """
    where = op.get("where") if isinstance(op.get("where"), dict) else {}
    held = facts.table_lines.get(where.get("block"))
    if op.get("op") != "set_text" or not held:
        return [op]
    new = [part.strip() for part in re.split(r"\n| \| ", str(op.get("text") or ""))]
    if len(new) != len(held):
        return [op]
    every = [
        *facts.places.values(),
        *(x for y in facts.table_lines.values() for x in y),
    ]
    pairs = [(old, text) for old, text in zip(held, new) if old.strip() != text]
    if any(not old.strip() or sum(old in x for x in every) != 1 for old, _ in pairs):
        return [op]
    return [{"op": "find_replace", "find": old, "replace": text} for old, text in pairs]


SAME_CELL = re.compile(r"=\s*\$?[A-Za-z]{1,3}\$?\{row\}\s*")
COPIED = re.compile(r"\b(?:sao chep|chep|giong|bang|copy|same|equal|lay tu)\b|=")


def plain_column(op, said):
    """A new column without a formula that only repeats another column.

    "thêm cột ghi chú" filled the notes with "=D4", "=D5"… (measured 2026-12-31).
    """
    formula = op.get("formula")
    if (
        op.get("op") == "add_column"
        and isinstance(formula, str)
        and SAME_CELL.fullmatch(formula)
        and not COPIED.search(fold(said))
    ):
        return {name: value for name, value in op.items() if name != "formula"}
    return op


APART = re.compile(r"\b(?:khong|dung|chua|khoi) (?:\w+ ){0,2}(?:tinh|cong|gop)\b")
CHART_HEADER = re.compile(r"(?:bieu do|do thi|chart|graph)\b")
# Not "vẽ thêm biểu đồ cột": a column chart is no new column, and the plan was told to add one
# and left the chart out (live 2027-01-02).
NEW_COLUMN = re.compile(
    r"\b(?:them|chen|tao|bo sung) (?:\w+ ){0,2}(?<!\bbieu do )(?<!\bdo thi )cot\b"
)


def counts_apart(said):
    """Whether the user wants the new row left out of the totals."""
    return bool(APART.search(fold(said)))


def column_name(number):
    """The letters of a column counted from 1."""
    letters = ""
    while number:
        number, rest = divmod(number - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def in_new_column(ops, facts, said):
    """The plan with a text meant for its new column there, not over the last old column.

    "thêm cột ghi chú rồi ghi … là đã trả tiền" wrote over "Số liệu đã cho" (2026-12-31).
    """
    made = [op for op in ops if op.get("op") == "add_column"]
    if len(made) != 1:
        return ops
    sheet = made[0].get("sheet")
    wide = facts.widths.get(sheet, 0)
    head = f"{column_name(max(wide, 1))}{facts.heads.get(sheet)}"
    last_name = fold(str(facts.cells.get((sheet, head)) or "-"))
    moved = []
    for op in ops:
        place = cell_place(op) if op.get("op") == "set_cell" else None
        held = facts.cells.get((sheet, str(op.get("cell", "")).upper()))
        if (
            place
            and op.get("sheet") == sheet
            and place[0] == wide
            and (
                isinstance(held, str)
                and not names_text(fold(held), fold(said))
                or held is None
                and is_number(op.get("value"))
                and not names_text(last_name, fold(said))
            )
            and fold(str(op.get("cell"))) not in fold(said)
        ):
            op = {**op, "cell": f"{column_name(wide + 1)}{place[1]}"}
        moved.append(op)
    return moved


def row_label(facts, sheet, row):
    """The first text of an Excel row."""
    cells = sorted(
        (len(place), place, value)
        for (title, cell), value in facts.cells.items()
        if title == sheet
        and isinstance(value, str)
        and value[:1] != "="
        and (place := cell.rstrip("0123456789")) + str(row) == cell
    )
    return cells[0][2] if cells else ""


def unasked_deletions(ops, facts, said):
    """(row, label) of each Excel row a plan deletes although no word of it was said."""
    words = set(re.findall(r"\w+", fold(said)))
    return [
        (op["at"], label)
        for op in ops
        if op.get("op") == "delete_row"
        and (label := row_label(facts, op.get("sheet"), op.get("at")))
        and not {str(op["at"]), *re.findall(r"\w+", fold(label))} & words
    ]


def rows_in_use(ops, facts):
    """(label of the row, label of the user) for each deleted row that a product needs.

    A formula that adds the row up can do without it; any other one would show #REF!.
    """
    import aevra_office

    found = []
    for op in ops:
        if op.get("op") != "delete_row":
            continue
        sheet, at = op.get("sheet"), op.get("at")
        gone = {
            (o.get("sheet"), o.get("at")) for o in ops if o.get("op") == "delete_row"
        }
        for (title, cell), value in facts.cells.items():
            row = int(re.sub(r"\D", "", cell) or 0)
            if (title, row) in gone or str(value)[:1] != "=":
                continue
            if aevra_office._without_row(str(value), at, sheet, title) is None:
                named = row_label(facts, title, row) or cell
                found.append((row_label(facts, sheet, at) or f"dòng {at}", named))
                break
    return found


def whole_line(op, facts, said):
    """``op`` without its limit when that would change half of the only line it is found in.

    "20 phần bánh kem hoặc cắt thành 15 phần" kept the second 15 (measured 2026-12-30).
    """
    if op.get("op") != "find_replace" or not op.get("limit") or not op.get("find"):
        return op
    if LIMITED.search(" ".join(re.findall(r"\w+", fold(said)))):
        return op
    texts = [
        *facts.places.values(),
        *(x for y in facts.table_lines.values() for x in y),
    ]
    held = [str(text) for text in texts if op["find"] in str(text)]
    if len(held) != 1 or held[0].count(op["find"]) <= op["limit"]:
        return op
    return {name: value for name, value in op.items() if name != "limit"}


DATE = re.compile(r"\b\d{1,2}\s?[/-]\s?\d{1,2}(?:\s?[/-]\s?\d{2,4})?\b")
CLOCK = re.compile(r"\b\d{1,2}\s?(?:h|giờ|:)\s?\d{0,2}", re.IGNORECASE)


def lost_dates(changes, said):
    """The dates that a new hour takes the place of, although the message names no date.

    "đổi giờ thành 7h30" wrote "Thời gian: 7h30" over "Thời gian: 10/1" (measured 2026-12-30).
    """
    if DATE.search(said) or not CLOCK.search(said):
        return []
    return [
        DATE.search(old)[0]
        for old, new in changes
        if DATE.search(old) and not DATE.search(new) and CLOCK.search(new)
    ]


def whole_tables(ops, facts):
    """The Word tables that a plan writes over as if they were paragraphs."""
    blocks = [
        op["where"].get("block")
        for op in ops
        if op.get("op") == "set_text" and isinstance(op.get("where"), dict)
    ]
    return [block for block in blocks if block in facts.table_lines]


def tidied(raw, facts, said):
    """The plan without what the host can settle alone, or ``raw`` when it is fine.

    Texts written over themselves go; a change the message spells out is written where it
    belongs, before any row is added; a new row carries its own values, goes to the end of
    the list unless the message names a place and stays above the totals row; and the part of a request that only adds never writes over a value.
    """
    pages = [place[0] for place in facts.places if isinstance(place, tuple)]
    count = max((page for page in pages if isinstance(page, int)), default=-1) + 1
    ops = one_move(
        own_paragraphs(merged_places(plan_ops(raw), facts), facts), said, count
    )
    ops = whole_text_look(page_colored(ops, said, count), facts, said)
    ops = into_open_row(one_column(ops, said), facts, said)
    ops = on_numbered_row(ops, facts, said)
    ops = whole_moves(split_page(merged_pages(ops, facts, said), facts, said), said)
    ops = [like_a_paragraph(op, facts) for op in new_signer(ops, facts, said)]
    ops = new_table_column(moved_section(ops, facts, said), facts)
    ops = named_column(row_not_whole_table(ops, facts, said), facts, said)
    ops = sorted_in_place(ops, said)
    ops = [column_not_row(op, facts, said) for op in ops]
    ops = after_section(renumbered(ops, facts), facts)
    ops = new_page(slide_order(ops, facts, said), facts, said)
    ops = real_thanks(in_said_place(list(ops), facts, said)) if count else ops
    ops = title_in_place(ops, facts, said)
    ops = [
        as_the_file_spells(one, facts) for op in ops for one in table_changes(op, facts)
    ]
    ops = [plain_column(whole_line(op, facts, said), said) for op in ops]
    ops = said_row(in_new_column(ops, facts, said), said)
    ops = table_row_ops(ops, facts, said)
    ops = on_counted_slide(ops, facts, said)
    left = [op for op in only_replaced(ops) if not writes_same_text(op, ops, facts)]
    changes, rest = asked_changes(facts, said)
    if changes:
        left = apart_from(left, changes)
    left = with_given_amount(whole_rows(left), facts, said)
    left = [above_total(op, facts, said) for op in left]
    left = own_cells_only(left, facts, rest)
    left = rows_in_place(left, facts, said)
    if not changes:
        left = with_stated_value(left, facts, said)
    return with_ops(raw, changes + with_numbers(left, facts, rest))


def title_in_place(ops, facts, said):
    """The plan with its one new title on the slide the user counted out.

    Told that slide 4 is [3], the planner still wrote the new title on [4], and the answer said
    that slide 4 was changed (2026-12-31).
    """
    spoken = fold(said)
    counted = counted_out(ORDINAL_SLIDE, spoken)
    titles = [
        op
        for op in ops
        if op.get("op") == "set_shape_text" and op.get("shape") == "ph0"
    ]
    if len(counted) != 1 or len(titles) != 1:
        return ops
    right = min(counted) - 1
    named = any(
        SLIDE_TITLE.search(spoken[: match.start()])
        for match in ORDINAL_SLIDE.finditer(spoken)
    )
    if (
        not named
        or titles[0].get("slide") == right
        or (right, "ph0") not in facts.places
    ):
        return ops
    return tuple({**op, "slide": right} if op is titles[0] else op for op in ops)


def settled(raw, facts, words, said):
    """The plan with the host's own answer to points the planner got wrong twice.

    Only what the file and the message settle (ADR-230 §19): deletions of lines and slides
    to keep, numbers in cells beside the asked one and content added by a plan that should
    only delete are dropped; a row asked for right above the total goes there; the rest of a
    section to delete goes too; a limited change stays as wide as asked; a quoted new line
    and a quoted column name are written as quoted. A deletion that holds a kept line in its middle stays, and
    is refused.
    """
    ops = plan_ops(raw)
    kept = set(deleted_but_kept(ops, facts, said))
    kept |= {("block", table) for table in loose_tables(ops, facts, said)}
    cells = set(unasked_cells(ops, said))
    rows = {
        (sheet, at): total for sheet, at, total in misplaced_rows(ops, facts, words)
    }
    totals = {(sheet, total) for (sheet, _), total in rows.items()}
    added = added_beside_delete(ops, said)
    wanted = untrue_text(ops, facts, said)
    limited = bool(LIMITED.search(" ".join(re.findall(r"\w+", fold(said)))))
    left = []
    for op in ops:
        name = op.get("op")
        if op in added:
            continue
        header = longer_header(op, said) or reused_header(op, facts, said)
        if header is not None:
            op = {**op, "header": header}
        if wanted is not None and name == "add_paragraph_like":
            op = {**op, "text": wanted}
        asked = wider_change(op, facts, said) if limited else None
        if asked is not None:
            op = {**op, "replace" if name == "find_replace" else "text": asked}
        if name == "insert_row" and (op.get("sheet"), op.get("at")) in rows:
            op = {key: op[key] for key in ("sheet", "values") if key in op}
            op = {"op": "append_row", **op}
        if name == "set_cell" and totals:
            # The total grows with the new row by itself; this one was counted from the
            # wrong place.
            number = re.sub(r"\D", "", str(op.get("cell", "")))
            if number and (op.get("sheet"), int(number)) in totals:
                continue
        if name == "set_cell":
            if (op.get("sheet"), str(op.get("cell", "")).upper()) in cells:
                continue
        elif name == "delete_slide":
            if ("slide", op.get("at")) in kept:
                continue
        elif name == "delete_block":
            blocks = sorted(deleted_blocks([op]))
            while blocks and ("block", blocks[-1]) in kept:
                blocks.pop()
            while blocks and ("block", blocks[0]) in kept:
                blocks.pop(0)
            if not blocks:
                continue
            if len(blocks) != len(deleted_blocks([op])):
                op = {**op, "start": blocks[0], "end": blocks[-1]}
        left.append(op)
    headings = {first: heading for first, _, heading in facts.sections}
    for first, last, rest in short_sections(left, facts, words, said):
        if whole_section(headings[first], said):
            left.append({"op": "delete_block", "start": rest[0], "end": last})
    return with_ops(raw, left)


def refused(ops, facts, words, said):
    """Whether a plan would still overwrite or delete what the user did not ask for."""
    return bool(
        wrong_places(ops, facts, words)
        or wrong_deletes(ops, facts, said)
        or deleted_but_kept(ops, facts, said)
        or misplaced_lines(ops, facts, said)
        or added_beside_delete(ops, said)
        or missing_numbers(ops, facts, asked_changes(facts, said)[1])
        or missing_quotes(ops, facts, said)
        or blank_rows(ops, said)
        or repeated_rows(ops, facts, said)
        or lost_totals(ops, facts, said)
        or unnamed_rows(ops, facts, said)
        or any(
            last > stated for _, stated, last in miscounted_sections(ops, facts, said)
        )
    )


def short_sections(ops, facts, words, said=""):
    """Sections the user named whose deletion stops before their last line.

    Each is (first, last, left): the blocks the plan leaves behind. A left line the user
    mentions is a line they may want to keep, so that section is not reported; the agent's
    own request often lists every line, so it does not count when the user's words are known.
    """
    deleted = deleted_blocks(ops)
    spoken, own = fold(words), fold(said or words)
    found = []
    for first, last, heading in bounded_sections(facts, said):
        if last is None or first not in deleted or fold(heading) not in spoken:
            continue
        left = [index for index in range(first, last + 1) if index not in deleted]
        if not left or left != list(range(left[0], last + 1)):
            continue
        if any(
            fold(facts.places.get(index, "")).rstrip(".") in own
            for index in left
            if str(facts.places.get(index, "")).strip()
        ):
            continue
        found.append((first, last, left))
    return found


def whole_section(heading, said):
    """Whether the user asks to delete the section, not only its heading line."""
    spoken = fold(said)
    at = spoken.find(fold(heading))
    verbs = list(DELETE_WORD.finditer(spoken, 0, max(at, 0)))
    if at < 0 or not verbs:
        return False
    between = spoken[verbs[-1].end() : at]
    return bool(SECTION_WORD.search(between)) and not LINE_WORD.search(between)


def only_deletes(said):
    """Whether the message asks for nothing but a deletion."""
    spoken = fold(ANY_QUOTED.sub(" ", unicodedata.normalize("NFC", said or "")))
    return bool(DELETE_WORD.search(spoken)) and not OTHER_EDIT.search(spoken)


def added_beside_delete(ops, said):
    """Operations that add content in a plan for a message that only deletes (r8 FU-03)."""
    if not any(op.get("op") in ("delete_block", "delete_slide") for op in ops):
        return []
    if not only_deletes(said):
        return []
    return [op for op in ops if op.get("op") in ADDING]


def wider_change(op, facts, said):
    """The text ``op`` should write when it changes more than the asked “A” to “B”.

    r9 FU-05: the amount was asked for and the amount in words beside it changed too. Only
    for a message with one such pair; None when the operation does just that.
    """
    words = unicodedata.normalize("NFC", said or "")
    if len(changes(words)) != 1 or len(QUOTED.findall(words)) != 2:
        return None
    # As typed: the host writes this text, so its case must stay.
    old, new = (
        next(group for group in groups if group).strip()
        for groups in QUOTED.findall(words)
    )
    name = op.get("op")
    if name == "find_replace":
        held, written = op.get("find"), op.get("replace")
    elif name == "set_text":
        where = op.get("where") if isinstance(op.get("where"), dict) else {}
        held, written = facts.places.get(where.get("block")), op.get("text")
    else:
        return None
    if not isinstance(held, str) or not isinstance(written, str):
        return None
    if held.count(old) != 1 or new not in written:
        return None
    asked = held.replace(old, new)
    return asked if plain(asked) != plain(written) else None


def untrue_text(ops, facts, said):
    """The user's quoted text when the one new Word line does not carry it, or None.

    r10 FL-08: a sentence to add was quoted in English and written in Vietnamese. Only when
    it is the message's one quoted text, and the file does not hold it (then it names a place).
    """
    added = [op for op in ops if op.get("op") == "add_paragraph_like"]
    quotes = [
        next(group for group in match.groups() if group).strip()
        for match in ANY_QUOTED.finditer(unicodedata.normalize("NFC", said or ""))
    ]
    if len(added) != 1 or len(ops) != 1 or len(quotes) != 1 or " " not in quotes[0]:
        return None
    if REWORDS.search(fold(said)):
        return None
    key = fold(plain(quotes[0]))
    held = any(key in fold(plain(text)) for text in facts.places.values())
    named = NEXT_TO_LINE.search(fold(said[: said.find(quotes[0])]))
    if held or named or key.rstrip(".") in fold(plain(added[0].get("text"))):
        return None
    return quotes[0]


MOVES = re.compile(r"\b(?:chuyen|dua|dem|doi|keo|day|dat|move|put|bring)\b")
SWAPS = re.compile(r"\b(?:hoan doi|doi cho|doi vi tri|trao doi|swap)\b")
COPIES = re.compile(
    r"\b(?:nhan doi|nhan ban|sao chep|duplicate|ban sao cua slide|copy of (?:the )?slide|"
    r"slide (?:moi )?(?:giong het|y het))\b"
)
# "Add a slide just like X, right after it" asks for a copy and nothing else.
COPY_PLACE = re.compile(
    r"\bthem (?:mot |1 )?(?=slide\b|ban sao\b)|\badd (?:a |one )?(?=slide\b|copy\b)|"
    r"\b(?:(?:dat|chen|nam|de) (?:no |ban sao )?)?ngay (?:phia )?sau\b|\bright after\b"
)
ELSEWHERE = re.compile(
    r"\b(?:truoc|sau|cuoi|dau|vi tri|len|xuong|sang|thu|before|after|end|first|last|"
    r"position)\b"
)
# "bộ slide" and "bản sửa" are no edits, also typed without marks.
SLIDE_EDITS = re.compile(
    r"(?<!trong )\bbo\b(?! slide dinh kem)|(?<!ban )\bsua\b|\b(?:doi|thay|xoa|them|chen|viet|ghi|dat|chuyen|doi|"
    r"cap nhat|tieu de|noi dung|chu|ten|edit|change|delete|remove|add|insert|write|rename|"
    r"title|text|move|replace)\b"
)


def whole_changes(ops, facts):
    """(old, new) text of every place of the file that all replacements together change."""
    # (old words, new words, how many places are left to change; -1 for all of them)
    swaps = [
        [str(op["find"]), str(op.get("replace") or ""), int(op.get("limit") or 0) or -1]
        for op in ops
        if op.get("op") == "find_replace" and op.get("find")
    ]
    changed = []
    for text in facts.places.values():
        new = str(text)
        for swap in swaps:
            old_words, words, left = swap
            if left > 0:
                swap[2] = max(left - new.count(old_words), 0)
            new = new.replace(old_words, words, left)
        if new != str(text):
            changed.append((str(text), new))
    return changed


def own_paragraphs(ops, facts):
    """The plan with each new line under a paragraph of a Word file as a paragraph of its own.

    "Thêm mục ngân sách" was written into the paragraph above, behind a line break
    (measured 2026-12-31).
    """
    made = []
    for op in ops:
        block = (
            (op.get("where") or {}).get("block") if op.get("op") == "set_text" else None
        )
        old = str(facts.places.get(block) or "") if isinstance(block, int) else ""
        lines = [line for line in str(op.get("text") or "").split("\n") if line.strip()]
        same = SequenceMatcher(None, old, lines[0]).ratio() if lines else 0
        if not old or "\n" in old or len(lines) < 2 or same < 0.6:
            made.append(op)
            continue
        if lines[0].strip() != old.strip():
            made.append({**op, "text": lines[0]})
        for line in lines[1:]:
            made.append(
                {
                    "op": "add_paragraph_like",
                    "src": {"block": block},
                    "text": line.strip(),
                    "after": block,
                }
            )
    return made


ASKS_ROW = re.compile(
    r"\b(?:xoa|bo|delete|remove|cat|loai)\b(?: \w+){0,2} (?:dong|hang|row)\b"
)


def row_not_table(op, facts, said):
    """A deletion of a whole table as that of the one row the user named.

    "Xóa dòng trang trí trong bảng" took away the table at the top of the page, with the name
    of the unit and the date in it (measured 2026-12-31).
    """
    start = op.get("start")
    if op.get("op") != "delete_block" or start not in facts.table_lines:
        return op
    if op.get("end", start) != start or not ASKS_ROW.search(fold(said)):
        return op
    for block in facts.table_rows:
        row = {"op": "delete_table_row", "block": block, "row": ""}
        if (found := named_row(row, facts, said)) is not row:
            return found
    # No table holds such a row: the call ends with a question, not with a table less.
    heard = " ".join(re.findall(r"\w+", said))[-60:]
    return {"op": "delete_table_row", "block": start, "row": heard or "?"}


LOOK_WORDS = {
    "bold": r"dam|bold",
    "italic": r"nghieng|italic",
    "underline": r"gach|underline",
    "align": r"can|giua|align|center|le",
}


COLOR_NAMED = re.compile(
    r"\b(?:màu|mau|color|xanh|đỏ|vàng|trắng|đen|tím|cam|hồng|nâu|xám|red|blue|green|"
    r"yellow|white|black)\b|#[0-9a-f]{6}",
    re.I,
)


def asked_look(op, said):
    """A look with only what the message names, when it names any of it.

    "In nghiêng dòng trò chơi" also centred the row, as the message before had asked for
    another one (measured 2026-12-31).
    """
    plain = fold(said)
    if op.get("op") == "style_shape" and "color" in op and not COLOR_NAMED.search(said):
        # "Nổi bật hơn" put blue letters on a dark green page: the colors of the design
        # stay unless the user names one (measured 2026-12-31).
        left = {key: value for key, value in op.items() if key != "color"}
        op = left if {"bold", "italic", "underline", "size", "align"} & {*left} else op
    held = [key for key in LOOK_WORDS if key in op]
    named = [key for key in held if re.search(rf"\b(?:{LOOK_WORDS[key]})\b", plain)]
    if not str(op.get("op")).startswith("style_") or not named:
        return op
    return {key: value for key, value in op.items() if key not in held or key in named}


def page_colored(ops, said, count=0):
    """A plan with the color of the pages when the message names their background only.

    "Đổi màu nền sang hồng nhạt" made the seven titles pink (measured 2026-12-31).
    """
    plain = fold(said)
    pages = {op.get("slide") for op in ops if op.get("op") == "page_color"}
    if len(ops) > 1 and len(pages) == len(ops) == count:
        if len({op.get("color") for op in ops}) == 1:
            return [{"op": "page_color", "color": ops[0].get("color")}]
    colors = {op.get("color") for op in ops if op.get("op") == "style_shape"}
    if (
        len(colors) != 1
        or None in colors
        or any(op.get("op") != "style_shape" for op in ops)
        or not re.search(r"\b(?:nen|background)\b", plain)
        or re.search(r"\b(?:chu|tieu de|text|title|font)\b", plain)
    ):
        return ops
    pages = {op["slide"] for op in ops}
    op = {"op": "page_color", "color": colors.pop()}
    return [{**op, "slide": pages.pop()} if len(pages) == 1 else op]


PART_NAMED = re.compile(
    r"\b(?:dong|tieu de|doan|muc|phan|bang|cau|o|cot|hang|title|heading|line|table|row|chu ky|"
    r"quoc hieu|tu)\b"
)
WHOLE_TEXT = re.compile(
    r"\b(?:ca|toan bo|het|tat ca|moi|trong|cua|whole|all|entire) (?:\w+ ){0,2}?(?:bai|tep|file|"
    r"van ban|tai lieu|don|bien ban|truyen|chu|document|text)\b"
    r"|\bchu (?:\w+ ){0,2}?(?:to|nho|lon|be)\b"
)


def whole_text_look(ops, facts, said):
    """One look for a whole Word file when the message names no part of it.

    "Chữ trong bài to hơn chút" was planned line by line up to the most operations a plan may
    have: twelve of 44 blocks grew, and the title no more than the text (2026-12-31).
    """
    looks = [
        {key: value for key, value in op.items() if key != "block"}
        for op in ops
        if op.get("op") == "style_block" and not op.get("row") and not op.get("text")
    ]
    last = max((n for n in facts.places if isinstance(n, int)), default=0)
    last = max(last, *facts.tables, 0)
    plain = fold(said)
    if (
        not looks
        or len(looks) != len(ops)
        or any(look != looks[0] for look in looks)
        or PART_NAMED.search(plain)
        or not WHOLE_TEXT.search(plain)
        or "border" in looks[0]
    ):
        return ops
    return [{**looks[0], "block": 0, "end": last}]


# '=""' and "=B9+0" stand for "nothing yet".
EMPTY_FORMULA = re.compile(r'=""|=\$?[A-Z]+\$?\d+[+*][01]')
CONSTANT = re.compile(r"=\s*(\d+(?:\.\d+)?)\s*")
COLUMNS_ASKED = re.compile(
    r"\b(?:(?:hai|ba|bon|nam|cac|nhung|may|\d+) cot|va cot|cot .*\bcot)\b"
)


def one_column(ops, said):
    """The plan with one new column for "thêm cột internet 220k mỗi tháng".

    It was planned as six, copies of the columns for electricity (measured 2026-12-31). A
    column with the same amount in every row holds it as a number that the totals take in.
    """
    if any(op.get("op") == "add_chart" for op in ops):
        # "Vẽ thêm biểu đồ cột vào tệp đó" also got a column "Biểu đồ" (live 2027-01-02).
        ops = [
            op
            for op in ops
            if op.get("op") != "add_column"
            or not CHART_HEADER.match(fold(str(op.get("header"))).strip())
        ]
    found = NEW_COLUMN.search(fold(said))
    made = [op for op in ops if op.get("op") == "add_column"]
    if not found or not made:
        return ops
    if len(made) > 1 and not COLUMNS_ASKED.search(fold(said)):
        rest = set(re.findall(r"\w+", fold(said)[found.end() :]))

        def named(op):
            words = re.findall(r"\w+", fold(str(op.get("header"))))
            return sum(word in rest for word in words) / max(1, len(words))

        best = max(made, key=named)
        ops = [op for op in ops if op.get("op") != "add_column" or op is best]
    changed = []
    for op in ops:
        if op.get("op") == "add_column" and EMPTY_FORMULA.fullmatch(
            str(op.get("formula", "")).replace(" ", "")
        ):
            op = {key: value for key, value in op.items() if key != "formula"}
        same = CONSTANT.fullmatch(str(op.get("formula", "")))
        if op.get("op") == "add_column" and same:
            amount = float(same[1])
            op = {**op, "amount": int(amount) if amount.is_integer() else amount}
            op["counted"] = not counts_apart(said)
        changed.append(op)
    return changed


LOOKS_NAMED = re.compile(
    r"\b(?:mau|nen|to|nho|co|font|chu|vien|ke|khung|color|size|border|"
    + "|".join(LOOK_WORDS.values())
    + r")\b"
)


def look_in_place(ops, said):
    """Whether a plan gives only looks although the message names none."""
    return (
        bool(ops)
        and all(str(op.get("op")).startswith("style_") for op in ops)
        and not LOOKS_NAMED.search(fold(said))
    )


def styled_row(op, facts, said):
    """A look for the row the user named, not for the whole table or the name above it.

    "Tô đậm dòng tiêu đề của bảng" was planned for the whole table, "dòng tiêu đề cột" for the
    title of the sheet (measured 2026-12-31).
    """
    plain = fold(said)
    if op.get("op") == "style_cells":
        head = facts.heads.get(op.get("sheet"))
        rows = set(re.findall(r"\d+", str(op.get("area"))))
        titles = re.search(r"\b(?:tieu de|ten|dau) (?:\w+ )?cot\b", plain)
        if titles and head and rows == {"1"} and head != 1:
            return {**op, "area": re.sub(r"\d+", str(head), op["area"])}
        wide = facts.widths.get(op.get("sheet"), 0)
        cells = set(re.findall(r"[A-Z]+\d+", str(op.get("area")).upper()))
        if (
            len(cells) == 1
            and head
            and wide > 1
            and int(min(rows)) >= head
            and re.search(r"\b(?:dong|hang|row)\b", plain)
            and not re.search(r"\b(?:o|cell)\b", plain)
        ):
            # "Tô nền vàng dòng Bảo An" colored the name alone (measured 2026-12-31).
            at = min(rows)
            return {**op, "area": f"A{at}:{column_name(wide)}{at}"}
        return op
    rows = facts.table_rows.get(op.get("block")) or ()
    named = str(op.get("row") or op.get("text") or "").strip()
    if op.get("op") != "style_block" or not rows or named:
        return op
    if not re.search(r"\b(?:dong|hang|row)\b", plain):
        return op
    row = None
    if re.search(r"\b(?:tieu de|dau|header|first)\b", plain):
        row = rows[0]
    elif re.search(r"\b(?:cuoi|last)\b", plain):
        row = rows[-1]
    if row:
        return {**op, "row": " | ".join(" ".join(cell.split()) for cell in row)}
    asked = {"op": "delete_table_row", "block": op["block"], "row": ""}
    found = named_row(asked, facts, said)["row"]
    return {**op, "row": found} if found else op


NUMBERED_ROW = _counted(
    r"(?:em|hoc sinh|hs|sinh vien|ban|nguoi|ho|khoan|mon|muc|stt|nhan vien|khach|be|chau)"
)
NUMBER_TITLES = {"stt", "tt", "so tt", "so thu tu", "no", "no."}


def numbered_row(facts, sheet, number):
    """The Excel row that the user counts as ``number``, or None when the sheet has none."""
    head = facts.heads.get(sheet)
    if not head:
        return None
    column = next(
        (
            cell.rstrip("0123456789")
            for (title, cell), value in facts.cells.items()
            if title == sheet
            and cell.endswith(str(head))
            and cell.rstrip("0123456789") + str(head) == cell
            and fold(str(value)).strip() in NUMBER_TITLES
        ),
        None,
    )
    if column is None:
        return None
    rows = [
        int(cell[len(column) :])
        for (title, cell), value in facts.cells.items()
        if title == sheet
        and cell.rstrip("0123456789") == column
        and int(cell[len(column) :]) > head
        and str(value).strip() in (str(number), f"{number}.0")
    ]
    return rows[0] if len(rows) == 1 else None


def numbered_row_note(facts, said):
    """Which row "em thứ 2" is, when the sheet has it already; "" otherwise.

    "Em thứ 2 tên Bảo An đã đóng 600 nghìn" put two new rows above the list (2026-12-31).
    """
    plain = fold(said)
    counted = counted_out(NUMBERED_ROW, plain)
    if len(counted) != 1 or re.search(r"\b(?:them|chen|add|insert)\b", plain):
        return ""
    number = next(iter(counted))
    rows = {sheet: numbered_row(facts, sheet, number) for sheet in facts.heads}
    rows = {sheet: row for sheet, row in rows.items() if row}
    if len(rows) != 1:
        return ""
    ((sheet, row),) = rows.items()
    names = [
        (column_name(column), str(facts.cells.get((sheet, cell), "")).strip())
        for column in range(1, facts.widths.get(sheet, 0) + 1)
        for cell in (f"{column_name(column)}{facts.heads[sheet]}",)
    ]
    # Sixteen lessons are named "1" to "16": the columns with words are the ones to choose from.
    names = [
        f"{letter}{row} = {name}"
        for letter, name in names
        if re.search(r"[^\W\d]", name)
    ]
    return (
        f"Người thứ {number} là row {row} của sheet “{sheet}”, dòng này đã có sẵn: ghi vào đúng "
        f"ô của row {row} bằng set_cell theo tên cột, không chèn dòng mới, không xóa dòng nào, "
        "và chỉ ghi những điều người dùng nói."
        + (f" Tên cột của các ô: {'; '.join(names)}." if names else "")
    )


def unwritten_amounts(ops, facts, said):
    """The amounts a message gives for the row it counts out that no cell of the plan gets."""
    if not numbered_row_note(facts, said):
        return []
    written = {
        float(op["value"])
        for op in ops
        if op.get("op") == "set_cell" and is_number(op.get("value"))
    }
    return [
        n for n in dict.fromkeys(float(n) for n in amounts(said)) if n not in written
    ]


def on_numbered_row(ops, facts, said):
    """The plan on the row whose number the user says, when it is all on another one.

    "Em thứ 6 nghỉ rồi, xóa đi" deleted the first pupil, and the second one's payment was
    written into the row of the first (measured 2026-12-31).
    """
    counted = counted_out(NUMBERED_ROW, fold(said))
    if len(counted) != 1 or not facts.heads:
        return ops
    kinds = {op.get("op") for op in ops}
    if not kinds <= {"set_cell", "delete_row", "style_cells"}:
        return ops
    sheets = {op.get("sheet") for op in ops}
    rows = {
        str(op.get("at"))
        if op["op"] == "delete_row"
        else tuple(set(re.findall(r"\d+", str(op.get("cell") or op.get("area")))))
        for op in ops
    }
    rows = {row[0] if isinstance(row, tuple) and len(row) == 1 else row for row in rows}
    if len(sheets) != 1 or len(rows) != 1 or not isinstance(next(iter(rows)), str):
        return ops
    (sheet,), (was,) = sheets, rows
    right = numbered_row(facts, sheet, next(iter(counted)))
    if right is None or int(was) == right or int(was) <= facts.heads[sheet]:
        return ops
    moved = []
    for op in ops:
        if op["op"] == "delete_row":
            moved.append({**op, "at": right})
            continue
        key = "cell" if op["op"] == "set_cell" else "area"
        moved.append({**op, key: re.sub(r"\d+", str(right), str(op[key]))})
    return moved


def everywhere(op, said):
    """A replacement without its limit when the user's whole message is "đổi A thành B".

    "Đổi mùng 5 thành mùng 6" was planned for the first of two places (measured 2026-12-31).
    """
    found = re.fullmatch(
        r"\W*(?:hay |hãy |giup |giúp |toi |tôi )*(?:doi|sua|thay|change) (.{1,60}?) "
        r"(?:thanh|bang|sang|to|into) (.{1,60}?)(?: (?:di|nhe|giup toi|nha))?\W*",
        fold(said).strip(),
    )
    if op.get("op") != "find_replace" or not op.get("limit") or not found:
        return op
    if found[1] not in fold(str(op.get("find"))) or re.search(
        r"\b(?:o|cua|trong|dau|cuoi|chi|first|last|in|of)\b", found[1]
    ):
        return op
    return {key: value for key, value in op.items() if key != "limit"}


def whole_moves(ops, said):
    """A part that is copied and then deleted in its old place, copied as a whole.

    "Chuyển mục lưu ý lên trước" copied the heading alone and deleted the section with its
    four lines (measured 2026-12-31).
    """
    copies = [op for op in ops if op.get("op") == "copy_block"]
    gone = [op for op in ops if op.get("op") == "delete_block"]
    if len(copies) != 1 or len(gone) != 1 or not MOVES.search(fold(said)):
        return ops
    (copy,), (cut,) = copies, gone
    start, last = cut.get("start"), cut.get("end", cut.get("start"))
    after = copy.get("after")
    if copy.get("start") != start or not all(isinstance(n, int) for n in (last, start)):
        return ops
    if (
        copy.get("end", start) == last
        or isinstance(after, int)
        and start <= after <= last
    ):
        return ops
    return [{**op, "end": last} if op is copy else op for op in ops]


ROMAN = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII")
NUMBERED = re.compile(
    r"^\s*(?P<mark>[IVX]+|\d{1,2})(?P<rest>[.)]\s*)(?P<name>.+)$", re.S
)


def _numbered_again(order, facts):
    """set_text operations that count the headings on in their new order, or none.

    ``order`` is the heading blocks of the numbered sections as they are to stand.
    """
    marks = [NUMBERED.match(str(facts.places[block])) for block in order]
    roman = all(mark and mark["mark"] in ROMAN for mark in marks)
    wanted = [ROMAN[n] if roman else str(n + 1) for n in range(len(order[:12]))]
    if len(order) > 12 or not all(marks):
        return []
    if sorted(mark["mark"] for mark in marks) != sorted(wanted):
        return []
    return [
        {
            "op": "set_text",
            "where": {"block": block},
            "text": f"{number}{mark['rest']}{mark['name']}",
        }
        for block, number, mark in zip(order, wanted, marks)
        if mark["mark"] != number
    ]


def moved_section(ops, facts, said):
    """The plan for "chuyển mục A lên trước mục B" from the sections of the file itself.

    The planner moved a heading without its lines, and put it under the heading of the other
    section (measured 2026-12-31).
    """
    spoken = " ".join(re.findall(r"\w+", fold(said)))
    kinds = {op.get("op") for op in ops}
    if (
        not kinds <= {"copy_block", "delete_block", "set_text"}
        or "copy_block" not in kinds
    ):
        return ops
    found = re.search(
        r"\b(?:chuyen|dua|dem|doi|keo|move|put)\b(.*?)\b(truoc|sau|before|after)\b(.*)",
        spoken,
    )
    if not found:
        return ops

    def named(words):
        """The one section whose heading, without its number, stands in ``words``.

        Else the one whose heading holds all the words: "phần kinh phí" is "V. DỰ TRÙ KINH PHÍ".
        """
        held, partly = [], []
        short = re.sub(r"^(?:(?:cac|phan|muc|section|the)\s+)+", "", words.strip())
        short = set(re.sub(r"(?:\s+(?:len|xuong|ra|ve|nhe|di))+$", "", short).split())
        for first, last, heading in facts.sections:
            mark = NUMBERED.match(str(heading))
            name = " ".join(re.findall(r"\w+", fold(mark["name"] if mark else heading)))
            if name and re.search(rf"\b{re.escape(name)}\b", words):
                held.append((first, max(facts.places) if last is None else last))
            elif short and short <= set(name.split()):
                partly.append((first, max(facts.places) if last is None else last))
        held = held or partly
        return held[0] if len(held) == 1 else None

    part, goal = named(found[1]), named(found[3])
    if (
        not part
        or not goal
        or part[0] <= goal[0] <= part[1]
        or goal[0] <= part[0] <= goal[1]
    ):
        return ops
    before = found[2] in ("truoc", "before")
    after = goal[0] - 1 if before else goal[1]
    if after < 0:
        return ops
    order = [
        s[0] for s in facts.sections if NUMBERED.match(str(s[2])) and s[0] != part[0]
    ]
    if goal[0] in order and NUMBERED.match(str(facts.places[part[0]])):
        order.insert(order.index(goal[0]) + (not before), part[0])
    return [
        *(_numbered_again(order, facts) if order else []),
        {"op": "copy_block", "start": part[0], "end": part[1], "after": after},
        {"op": "delete_block", "start": part[0], "end": part[1]},
    ]


SIGNS = re.compile(r"\((?:ky|da ky)\b")
SIGNER = re.compile(
    r"\b(?:them|bo sung|add)\b.{0,20}\b(?:ky|chu ky)\b(?: (?:ten|duyet|xac nhan|nhan))* "
    r"(?:cua|cho) (?P<who>[^,.;:?!]{2,60}?)(?: (?:nua|di|nhe|nha|vao|giup \w+))*[ .!]*$"
)


def new_signer(ops, facts, said):
    """The plan for one more place to sign: one more column in the table of signatures.

    "Thêm chỗ ký của trưởng phòng" was a paragraph made like that table, which no program can
    do (measured 2026-12-31).
    """
    spoken = unicodedata.normalize("NFC", said).strip()
    found = SIGNER.search(fold(spoken))
    tables = [
        block
        for block, rows in facts.table_rows.items()
        if any(SIGNS.search(fold(cell)) for row in rows for cell in row)
    ]
    if not found or len(tables) != 1 or len(fold(spoken)) != len(spoken):
        return ops
    title = " ".join(spoken[slice(*found.span("who"))].split()).upper()
    if fold(title) in fold(" ".join(" ".join(r) for r in facts.table_rows[tables[0]])):
        return ops
    return [
        {
            "op": "add_table_column",
            "block": tables[0],
            "header": title,
            "values": [],
            "signer": True,
        }
    ]


def like_a_paragraph(op, facts):
    """An added paragraph that looks like the nearest one with text when a table was named."""
    block = (
        (op.get("src") or {}).get("block") if op["op"] == "add_paragraph_like" else None
    )
    if block is None or block not in facts.tables:
        return op
    texts = [
        n for n, text in facts.places.items() if isinstance(n, int) and text.strip()
    ]
    if not texts:
        return op
    near = min(texts, key=lambda n: (n > block, abs(n - block)))
    after = op.get("after")
    after = block if after is None or after < 0 else after
    return {**op, "src": {"block": near}, "after": after}


def new_table_column(ops, facts):
    """A new column of a Word table with the values that belong into it.

    "Thêm cột người phụ trách" wrote the title of the column into every row, and once more
    with a rewrite of each row (measured 2026-12-31).
    """
    adds = [op for op in ops if op.get("op") == "add_table_column"]
    if len(adds) != 1 or adds[0].get("block") not in facts.table_rows:
        return ops
    (add,) = adds
    if add.get("signer"):
        return ops
    rows, title = facts.table_rows[add["block"]], plain(str(add.get("header")))
    values = [str(value) for value in add.get("values") or ()]
    if values and len(values) == len(rows) and plain(values[0]) == title:
        values.pop(0)
    values = [
        "" if plain(value) == title else value for value in values[: len(rows) - 1]
    ]
    values += [""] * (len(rows) - 1 - len(values))
    # The planner filled the new column with the text of the column beside it.
    values = [
        "" if plain(value) in {plain(cell) for cell in row} else value
        for value, row in zip(values, rows[1:])
    ]
    left = []
    for op in ops:
        if op.get("op") != "set_table_row" or op.get("block") != add["block"]:
            left.append(op)
            continue
        wide, given = len(rows[0]), [str(value) for value in op.get("values") or ()]
        number = next(
            (
                n
                for n, row in enumerate(rows)
                if given and plain(row[0]) == plain(given[0])
            ),
            None,
        )
        if number and len(given) > wide and plain(given[wide]) != title:
            values[number - 1] = given[wide]
        same = number is not None and [plain(v) for v in given[:wide]] == [
            plain(cell) for cell in rows[number]
        ]
        if not same and number != 0:
            left.append({**op, "values": given[:wide]})
    return [{**op, "values": values} if op is add else op for op in left]


MERGES = re.compile(
    r"\b(?:gop|ghep|nhap|merge|join|combine)\b.*?\b(?:trang|slide|slides|pages?)\b(?: so)? "
    r"(\d{1,2})\D{1,20}?(\d{1,2})\b"
)


def merged_pages(ops, facts, said):
    """The plan that puts the list of one page under that of another and drops the page.

    "Gộp trang 2 và 3" deleted two pages and wrote over a third (measured 2026-12-31).
    """
    found = MERGES.search(fold(said))
    if not found or any(op.get("op") == "style_shape" for op in ops):
        return ops
    first, second = sorted(int(number) - 1 for number in found.groups())
    texts = [facts.places.get((page, "ph1")) for page in (first, second)]
    if first == second or not all(texts):
        return ops
    title = str(facts.places.get((second, "ph0")) or "").strip()
    lines = [texts[0].rstrip(), *([f"{title}:"] if title else []), texts[1].strip()]
    return [
        {
            "op": "set_shape_text",
            "slide": first,
            "shape": "ph1",
            "text": "\n".join(lines),
        },
        {"op": "delete_slide", "at": second},
    ]


def sorted_in_place(ops, said):
    """Rows sorted where they stand, not in a copy of them on a new sheet.

    "Sắp xếp các khoản chi phí" was planned as a new sheet of links that no sort may touch
    (measured 2026-12-31).
    """
    kinds = [op.get("op") for op in ops]
    if sorted(kinds) != ["add_sheet", "sort_rows"]:
        return ops
    if re.search(r"\b(?:sheet|trang tinh|bang moi|ban sao|copy)\b", fold(said)):
        return ops
    new, sort = sorted(ops, key=lambda op: op["op"])
    if sort.get("sheet") != new.get("name"):
        return ops
    links = [
        re.fullmatch(
            r"=\s*(?:'([^']+)'|(\w+))!\$?([A-Z]{1,3})\$?(\d+)", str(value).strip()
        )
        for row in new.get("rows") or ()
        for value in row
        if str(value).strip()[:1] == "="
    ]
    places = {(link[1] or link[2], link[3]) for link in links if link}
    rows = sorted(int(link[4]) for link in links if link)
    if not all(links) or len(places) != 1 or len(rows) < 2:
        return ops
    if rows != list(range(rows[0], rows[-1] + 1)):
        return ops
    ((sheet, column),) = places
    return [
        {**sort, "sheet": sheet, "column": column, "first": rows[0], "last": rows[-1]}
    ]


def row_not_whole_table(ops, facts, said):
    """The one row the message names, where the plan deletes the table that holds it.

    "Xóa hoạt động trao quà" took the heading and all five rows (measured 2026-12-31).
    """
    spoken = " ".join(re.findall(r"\w+", fold(said)))
    found = re.search(r"\b(?:bo|xoa|cat|go|delete|remove)\b (.+)", spoken)
    if not found or re.search(r"\b(?:bang|muc|phan|table|section|cot)\b", found[1]):
        return ops
    words = set(found[1].split()) - {
        "di",
        "dong",
        "hang",
        "giup",
        "toi",
        "cho",
        "nhe",
        "row",
    }
    whole = [
        {"op": "delete_table_row", "block": block, "row": str(row[0])}
        for block, rows in facts.table_rows.items()
        for row in rows[1:]
        if row
        and len(words) > 1
        and words <= set(re.findall(r"\w+", fold(str(row[0]))))
    ]
    kinds = {op.get("op") for op in ops}
    if len(whole) == 1 and kinds == {"delete_block"}:
        # Its name says which row; lines elsewhere that also speak of gifts stay.
        return whole
    changed = []
    for op in ops:
        first = op.get("start")
        tables = [
            block
            for block in facts.table_rows
            if op.get("op") == "delete_block"
            and type(first) is int
            and first <= block <= op.get("end", first)
        ]
        rows = [
            (block, str(row[0]))
            for block in tables
            for row in facts.table_rows[block][1:]
            if row
            and len(words) > 1
            and words <= set(re.findall(r"\w+", fold(str(row[0]))))
        ]
        if len(tables) == 1 and len(rows) == 1:
            block, name = rows[0]
            op = {"op": "delete_table_row", "block": block, "row": name}
        changed.append(op)
    return changed


def named_column(ops, facts, said):
    """The plan that deletes the one column of a Word table which the message names.

    "Bỏ cột Sản phẩm, kết quả" was planned as deleting every row by its cell in that column
    (measured 2026-12-31).
    """
    kinds = {op.get("op") for op in ops}
    if not kinds or not kinds <= {"delete_table_row", "set_table_row"}:
        return ops
    spoken = " ".join(re.findall(r"\w+", fold(said)))
    if not re.search(
        r"\b(?:bo|xoa|cat|go|delete|remove)\b.*\b(?:cot|column)\b", spoken
    ):
        return ops
    blocks = {op.get("block") for op in ops}
    found = [
        (block, str(title))
        for block in blocks
        for title in (facts.table_rows.get(block) or [()])[0]
        if (name := " ".join(re.findall(r"\w+", fold(str(title)))))
        and re.search(rf"\b(?:cot|column)\b.*\b{re.escape(name)}\b", spoken)
    ]
    if len(found) != 1:
        return ops
    return [{"op": "delete_table_column", "block": found[0][0], "header": found[0][1]}]


def renumbered(ops, facts):
    """Headings with one number each: "1. I. MỤC TIÊU" loses the old one (2026-12-31).

    The titles over them, which had no number, get none.
    """
    double, plain_ones = {}, []
    for number, op in enumerate(ops):
        where = op.get("where") if type(op.get("where")) is dict else {}
        held = str(facts.places.get(where.get("block")) or "")
        new = NUMBERED.match(str(op.get("text") or ""))
        if op.get("op") != "set_text" or not held or not new:
            continue
        if new["name"].strip() != held.strip():
            continue
        old = NUMBERED.match(held)
        if old:
            double[number] = f"{new['mark']}{new['rest']}{old['name']}"
        else:
            plain_ones.append(number)
    if not double:
        return ops
    return [
        {**op, "text": double[number]} if number in double else op
        for number, op in enumerate(ops)
        if number not in plain_ones
    ]


def after_section(ops, facts):
    """A new numbered heading goes behind the lines of the section before it.

    "Thêm mục VI. Kinh phí" put it right under the heading of V, whose own lines then stood
    under VI (measured 2026-12-31).
    """
    ends = {
        first: max(facts.places) if last is None else last
        for first, last, heading in facts.sections
        if NUMBERED.match(str(heading))
    }
    ways = {}
    for op in ops:
        if op.get("op") != "add_paragraph_like":
            continue
        at = op.get("after")
        if type(at) is not int or at < 0:
            at = (
                (op.get("src") or {}).get("block")
                if type(op.get("src")) is dict
                else None
            )
        if at in ends and NUMBERED.match(str(op.get("text") or "")):
            mark = NUMBERED.match(str(facts.places[at]))["mark"]
            same = (mark in ROMAN) == (NUMBERED.match(op["text"])["mark"] in ROMAN)
            if same:
                ways[at] = ends[at]
    return [
        {**op, "after": ways[op["after"]]}
        if op.get("op") == "add_paragraph_like" and op.get("after") in ways
        else op
        for op in ops
    ]


def one_unit(op, facts):
    """A chart of the cells from the first one on that share its unit.

    The chart of the costs also held kilograms, a price and a percentage (2026-12-31).
    """
    if op.get("op") == "sort_rows":
        # The costs were sorted among kilograms, a price and a percentage (2026-12-31).
        area = {key: f"{op['column']}{op[key]}" for key in ("first", "last")}
        as_chart = {**op, "op": "add_chart", "values": ":".join(area.values())}
        kept = one_unit({**as_chart, "labels": as_chart["values"]}, facts)["values"]
        return {**op, "last": int(re.search(r"\d+$", kept)[0])}
    if op.get("op") != "add_chart":
        return op
    cells = {
        address: value
        for (sheet, address), value in facts.cells.items()
        if sheet == op["sheet"]
    }
    units = [
        re.match(r"[A-Z]+", address)[0]
        for address, value in cells.items()
        if isinstance(value, str) and fold(value).strip() in ("don vi", "dvt", "unit")
    ]
    first, last = op["values"].split(":")
    column, start = re.match(r"([A-Z]+)(\d+)", first).groups()
    end = re.search(r"\d+", last)[0]
    if len(units) != 1 or not last.startswith(column) or start == end:
        return op
    unit = cells.get(f"{units[0]}{start}")
    stop = int(start)
    while stop < int(end) and cells.get(f"{units[0]}{stop + 1}") == unit:
        stop += 1
    if unit is None or stop == int(start):
        return op
    return {
        **op,
        **{key: re.sub(r"\d+$", str(stop), op[key]) for key in ("labels", "values")},
    }


def column_not_row(op, facts, said):
    """A column to delete, planned as the row with the title of that column."""
    if op.get("op") != "delete_table_row" or not re.search(
        r"\b(?:cot|column)\b", fold(said)
    ):
        return op
    rows = facts.table_rows.get(op.get("block")) or ()
    titles = [str(cell) for cell in rows[0]] if rows else []
    named = [title for title in titles if plain(title) == plain(str(op.get("row")))]
    if len(named) != 1:
        return op
    return {"op": "delete_table_column", "block": op["block"], "header": named[0]}


SPLITS = re.compile(
    r"\b(?:tach|chia|split)\b(?: \w+){0,3}? (?:trang|slide|page)(?: so)? (\d{1,2})"
    r"(?: \w+){0,3}? (?:hai|2|two)\b"
)


def split_page(ops, facts, said):
    """The plan that shares the list of one page between it and a new page behind it.

    The planner wrote the second half on a new page and left it on the first page as well
    (measured 2026-12-31).
    """
    found = SPLITS.search(fold(said))
    page = int(found[1]) - 1 if found else None
    lines = str(facts.places.get((page, "ph1")) or "").split("\n")
    lines = [line for line in lines if line.strip()]
    if not found or len(lines) < 2:
        return ops
    new = {
        op.get("shape"): str(op.get("text") or "")
        for op in ops
        if op.get("op") == "set_shape_text" and op.get("slide") == page + 1
    }
    title = str(facts.places.get((page, "ph0")) or "").strip()
    named = new.get("ph0", "").strip() or f"{title} (tiếp)"
    taken = {plain(line) for line in new.get("ph1", "").split("\n") if line.strip()}
    moved = [line for line in lines if plain(line) in taken]
    stays = [
        line
        for line in lines
        if line not in moved and plain(line.rstrip(": ")) != plain(named.rstrip(": "))
    ]
    if not moved or not stays:
        half = (len(lines) + 1) // 2
        stays, moved, named = lines[:half], lines[half:], f"{title} (tiếp)"

    def write(slide, shape, text):
        """One text of a page."""
        return {"op": "set_shape_text", "slide": slide, "shape": shape, "text": text}

    return [
        {"op": "duplicate_slide", "from": page},
        write(page, "ph1", "\n".join(stays)),
        *([write(page + 1, "ph0", named)] if title else []),
        write(page + 1, "ph1", "\n".join(moved)),
    ]


def repeated_rows(ops, facts, said):
    """New rows that repeat rows the sheet already has, two or more of them.

    "Sắp xếp các khoản chi phí" put every row in a second time (measured 2026-12-31).
    """
    if re.search(r"\b(?:sao chep|chep|nhan doi|lap lai|copy|repeat)\b", fold(said)):
        return []
    names = {
        (sheet, plain(value))
        for (sheet, cell), value in facts.cells.items()
        if isinstance(value, str) and re.fullmatch(r"[A-B]\d+", cell)
    }
    found = []
    for op in ops:
        values = [v for v in op.get("values") or () if re.search(r"[^\W\d]", str(v))]
        if op.get("op") in ("insert_row", "append_row") and values:
            if (op.get("sheet"), plain(str(values[0]))) in names:
                found.append(op)
    return found if len(found) > 1 else []


def said_places(op, said, count):
    """The one move of a page with the places the message itself gives.

    "Lên đầu" was planned as the second page: the planner kept the cover first (2026-12-31).
    """
    plain = fold(said)
    if re.search(r"\b(?:bia|sau|truoc|after|before)\b", plain):
        return op
    page = re.search(
        r"\b(?:trang|slide) (?:so )?(\d{1,2}|cuoi(?: cung)?|dau(?: tien)?)\b", plain
    )
    goal = re.search(
        r"\b(?:len|ve|ra|xuong|toi|to) (?:the |tan )?(dau|tren cung|cuoi|duoi cung|first|last)\b",
        plain,
    )
    if not page or not goal:
        return op
    last = count - 1
    first = goal[1] in ("dau", "tren cung", "first")
    start = {"c": last, "d": 0}.get(page[1][0])
    start = int(page[1]) - 1 if start is None else start
    if not 0 <= start <= last:
        return op
    return {**op, "from": start, "to": 0 if first else last}


def one_move(ops, said, count=0):
    """The plan without the moves by which the planner made room for the one the user asked for.

    "Chuyển trang cuối lên đầu" was planned as 5 to 1, then 4 to 5, 3 to 4 and 2 to 3: the
    other pages move by themselves, and page 4 came first (measured 2026-12-31).
    """
    if not ops or any(op.get("op") != "move_slide" for op in ops):
        return ops
    if len(ops) == 1:
        return [said_places(ops[0], said, count)] if count else ops
    plain = fold(said)
    if len(MOVES.findall(plain)) > 1 or re.search(
        r"(?:,|;| va | con )\s*(?:trang|slide)", plain
    ):
        return ops
    places = [(op.get("from"), op.get("to")) for op in ops]
    if any(not isinstance(number, int) for place in places for number in place):
        return ops
    (start, end), rest = places[0], places[1:]
    low, high = min(start, end), max(start, end)
    step = 1 if end < start else -1
    if all(
        a == b or b - a == step and low <= a <= high and low <= b <= high
        for a, b in rest
    ):
        return one_move(ops[:1], said, count)
    return ops


def slide_order(ops, facts, said):
    """The slide operations the message settles by itself (ADR-230 §22).

    "Hoán đổi" of two named slides is one swap: two moves in a row shift each other. A
    request that only copies a slide neither rewrites, deletes nor moves one.
    """
    titles = {}
    for place, text in facts.places.items():
        if isinstance(place, tuple) and place[1] == "ph0" and typed(text).strip():
            titles.setdefault(typed(text).strip(), []).append(place[0])
    named = [title for title in titles if names_text(title, said)]
    rest = fold(typed(said))
    for title in sorted(named, key=len, reverse=True):
        rest = rest.replace(fold(title), " ")
    kinds = {op.get("op") for op in ops}
    if SWAPS.search(rest) and kinds and kinds <= {"move_slide", "swap_slides"}:
        slides = sorted(slide for title in named for slide in titles[title])
        beside = re.search(r"\b(?:truoc|sau|len|xuong|before|after|cuoi|dau)\b", rest)
        if len(named) == 2 and len(slides) == 2 and not beside:
            return ({"op": "swap_slides", "first": slides[0], "second": slides[1]},)
    if "duplicate_slide" in kinds and COPIES.search(rest):
        left = COPIES.sub(" ", COPY_PLACE.sub(" ", " ".join(rest.split())))
        moved = "move_slide" in kinds and (len(named) > 1 or ELSEWHERE.search(left))
        if not moved and not SLIDE_EDITS.search(left):
            return tuple(op for op in ops if op.get("op") == "duplicate_slide")
    return ops


def reused_header(op, facts, said):
    """The one quoted name the file lacks when a new column repeats an old name, or None."""
    header, sheet = typed(op.get("header")).strip(), op.get("sheet")
    old = {
        typed(value).strip()
        for (title, cell), value in facts.cells.items()
        if title == sheet and re.fullmatch(r"[A-Z]+1", cell)
    }
    if op.get("op") != "add_column" or not header or header not in old:
        return None
    held = {typed(value).strip() for value in facts.cells.values()}
    held |= {typed(title).strip() for title, _ in facts.cells}
    quotes = [
        next(group for group in groups if group).strip()
        for groups in QUOTED.findall(unicodedata.normalize("NFC", said or ""))
    ]
    new = [quote for quote in quotes if typed(quote) not in held]
    return new[0] if len(new) == 1 else None


def longer_header(op, said):
    """The quoted column name when the plan adds a unit to it (r9 FX-02), or None."""
    header = op.get("header")
    if op.get("op") != "add_column" or not isinstance(header, str):
        return None
    header = unicodedata.normalize("NFC", header).strip()
    words = unicodedata.normalize("NFC", said or "")
    for groups in QUOTED.findall(words):
        quote = next(group for group in groups if group).strip()
        unit = re.fullmatch(r"\s*\(([^()]*)\)", header[len(quote) :])
        if header.casefold().startswith(quote.casefold()) and unit:
            # Accents count: "dòng" in the message is not the unit "đồng".
            asked = re.search(
                rf"\b{re.escape(unit[1].strip().casefold())}\b", words.casefold()
            )
            return None if asked else quote
    return None


def misplaced_rows(ops, facts, words):
    """(sheet, row, total row) of rows asked for right above the total but put elsewhere.

    Only for a plan that adds one row: several rows may each have their own place.
    """
    added = [op for op in ops if op.get("op") in ("insert_row", "append_row")]
    if len(added) != 1 or not ABOVE_TOTAL.search(fold(words)):
        return []
    (op,) = added
    total = facts.totals.get(op.get("sheet"))
    if op["op"] != "insert_row" or total is None or op.get("at") == total:
        return []
    return [(op["sheet"], op.get("at"), total)]


def misplaced_lines(ops, facts, said):
    """(side, block) when a new Word line is asked right by a quoted line but put elsewhere.

    r10 FD-05: "ngay dưới dòng tiêu đề “Dọn dẹp”" became the end of that section. Only for
    one such place in the message, a line the file holds exactly once.
    """
    spots = []
    for op in ops:
        if op.get("op") not in ("add_paragraph_like", "copy_block"):
            continue
        source = op.get("src") if isinstance(op.get("src"), dict) else {}
        spots.append(op.get("after", source.get("block")))
    if not spots or not all(isinstance(spot, int) for spot in spots):
        return []
    asked = []
    for match in ANY_QUOTED.finditer(said or ""):
        side = NEXT_TO_LINE.search(fold(said[: match.start()]))
        if side:
            text = next(group for group in match.groups() if group)
            asked.append((bool(BEFORE.search(side["side"])), fold(plain(text))))
    if len(asked) != 1:
        return []
    ((above, text),) = asked
    lines = {
        place: fold(plain(value))
        for place, value in facts.places.items()
        if isinstance(place, int)
    }
    found = [place for place, value in lines.items() if value == text]
    if len(found) != 1:
        return []
    # Blank lines between the anchor and the new line change nothing the user can name.
    step = -1 if above else 1
    first = found[0] - 1 if above else found[0]
    allowed, place = {first}, first if above else first + 1
    while lines.get(place) == "":
        allowed.add(place + step if above else place)
        place += step
    return [] if allowed & set(spots) else [("trên" if above else "dưới", found[0])]


def deleted_blocks(ops):
    """The outline numbers of every Word block the plan deletes."""
    deleted = set()
    for op in ops:
        if op.get("op") == "delete_block" and isinstance(op.get("start"), int):
            end = op.get("end")
            end = end if isinstance(end, int) else op["start"]
            deleted.update(range(op["start"], min(end, op["start"] + 2000) + 1))
    return deleted


def miscounted_sections(ops, facts, said):
    """(first, stated last, deleted last) when the user said how many lines a section holds.

    Only for one named section whose heading the plan deletes, with one stated number. The
    number is what separates the last section from the loose lines after it (r8 FD-03).
    """
    spoken = fold(said)
    counts = {
        {**_DIGITS, **_CARDINALS}[found.group(1)]
        for found in CONTENT_LINES.finditer(spoken)
    }
    deleted = deleted_blocks(ops)
    named = [
        first
        for first, _, heading in facts.sections
        if first in deleted and fold(heading) in spoken
    ]
    if len(counts) != 1 or len(named) != 1:
        return []
    (first,), stated = named, named[0] + counts.pop()
    last = first
    while last + 1 in deleted:
        last += 1
    if last == stated or stated not in facts.places:
        return []
    return [(first, stated, last)]


def misnumbered(ops, facts, said):
    """(kind, number, right place, used place) of a position the user counted out.

    Bullets only when the file has one unbroken list; slides because the user counts them
    from 1 and the plan from 0. Nothing is reported once any operation uses the right one.
    """
    spoken = fold(said)
    found = []
    counted = counted_out(ORDINAL_ITEM, spoken)
    if len(counted) == 1 and max(counted) <= len(facts.items):
        number = counted.pop()
        right = facts.items[number - 1]
        allowed = {right}
        used = set()
        for op in ops:
            where = op.get("where")
            if op.get("op") == "set_text" and isinstance(where, dict):
                used.add(where.get("block"))
            elif op.get("op") == "add_paragraph_like":
                used.add(op.get("after"))
                # "before the third bullet" is after the second.
                allowed.add(right - 1 if BEFORE.search(spoken) else right)
        used |= deleted_blocks(ops)
        used &= set(facts.items) | {facts.items[0] - 1}
        if used and not used & allowed:
            found.append(("bullet", number, right, min(used)))
    slides = {place[0] for place in facts.places if isinstance(place, tuple)}
    counted = counted_out(ORDINAL_SLIDE, spoken)
    used = {
        op.get("slide") if op.get("op") == "set_shape_text" else op.get("at")
        for op in ops
        if op.get("op") in ("set_shape_text", "delete_slide")
    }
    used |= {
        place[0]
        for op in ops
        if op.get("op") == "find_replace" and op.get("find")
        for place, text in facts.places.items()
        if isinstance(place, tuple) and str(op["find"]) in str(text)
    }
    if len(counted) == 1 and used and slides and isinstance(min(slides, key=str), int):
        number = counted.pop()
        if number - 1 in slides and number - 1 not in used:
            found.append(("slide", number, number - 1, min(used)))
    return found


def in_one_list(ops, copy, facts):
    """The new page as a title and one list when it does not fill the cards it copied.

    A page of thanks copied the page of contacts: the letter went into one small card and
    the hotline and the address stood there once more (measured 2026-12-31).
    """
    source = copy["from"]
    cards = {
        label: text
        for (page, label), text in facts.places.items()
        if page == source and label.startswith("s") and str(text).strip()
    }
    written = {
        op.get("shape"): str(op.get("text") or "")
        for op in ops
        if op.get("op") == "set_shape_text" and op.get("slide") == source + 1
    }
    new = {
        label: text
        for label, text in written.items()
        if label in cards and text.strip() and plain(text) != plain(cards[label])
    }
    lists = {page for page, label in facts.places if label == "ph1"}
    if len(cards) < 2 or not 0 < len(new) < len(cards) or source in lists or not lists:
        return ops
    body = {"op": "set_shape_text", "slide": source + 1, "shape": "ph1"}
    body["text"] = "\n".join(new[label] for label in cards if label in new)
    made = []
    for op in ops:
        if op.get("slide") != source + 1 or op.get("shape") not in cards:
            made.append(op)
        elif body is not None and op.get("shape") in new:
            made.append(body)
            body = None
    return made


def on_page_that_fits(ops, copy, facts):
    """A new page copied from the nearest page that has the boxes the plan writes into.

    "Thêm trang câu hỏi thường gặp" copied a page of cards and wrote into a list that this
    page has not, so the program failed (measured 2026-12-31). The new page still goes where
    the plan put it, and it repeats no picture when another page will do.
    """
    source = copy["from"]
    labels = {
        op.get("shape")
        for op in ops
        if op.get("op") == "set_shape_text"
        and op.get("slide") == source + 1
        and str(op.get("text") or "").strip()
    }
    moves = [op for op in ops if op.get("op") == "move_slide"]
    others = {op.get("op") for op in ops}
    others -= {"duplicate_slide", "set_shape_text", "move_slide"}
    if others or all((source, label) in facts.places for label in labels):
        return ops
    if moves and (moves != [ops[-1]] or moves[0].get("from") != source + 1):
        return ops
    pages = {place[0] for place in facts.places if isinstance(place, tuple)}
    fits = [
        page for page in pages if all((page, label) in facts.places for label in labels)
    ]
    if not fits:
        return ops
    page = min(
        fits,
        key=lambda n: (n in facts.pictured, n == 0, abs(n - source), -n),
    )
    made = []
    for op in ops:
        if op in moves:
            continue
        if op is copy:
            op = {**op, "from": page}
        elif op.get("slide") == source + 1:
            if (page, op.get("shape")) not in facts.places:
                # The plan emptied a box that only the page it had copied has.
                continue
            op = {**op, "slide": page + 1}
        elif isinstance(op.get("slide"), int):
            # Pages after the new one count one more.
            was = op["slide"] - (op["slide"] > source + 1)
            op = {**op, "slide": was + (was > page)}
        made.append(op)
    place = moves[0]["to"] if moves else source + 1
    if place != page + 1:
        made.append({"op": "move_slide", "from": page + 1, "to": place})
    return made


THANKS = re.compile(r"\b(?:cam on|cam ta|thank|thanks|hoi dap|q ?& ?a)\b")


def closing_page(ops, copy, facts, said):
    """The plan for a last page of thanks, made like the cover; None for any other page.

    "Thêm trang cuối cảm ơn" copied the page of contacts, whose second card stood there once
    more (measured 2026-12-31).
    """
    others = {op.get("op") for op in ops}
    others -= {"duplicate_slide", "set_shape_text", "move_slide", "set_slide_text"}
    count = 1 + max(place[0] for place in facts.places if isinstance(place, tuple))
    cover = {label for page, label in facts.places if page == 0}
    small = sorted(cover - {"ph0"})
    if others or not THANKS.search(fold(said)) or "ph0" not in cover or count < 2:
        return None
    if len(small) != 1 or not small[0].startswith("ph"):
        return None
    made = next(op for op in ops if op.get("op") == "duplicate_slide")["from"] + 1
    old = {
        fold(line).strip(" -•*:.")
        for text in facts.places.values()
        for line in str(text).split("\n")
    }
    title, lines = "Cảm ơn", []
    for op in ops:
        if op.get("slide") != made or op.get("op") == "move_slide":
            continue
        text = str(op.get("text") or "").split("\n") + list(op.get("lines") or ())
        text = [line.strip(" -•*") for line in text if str(line).strip()]
        if op.get("shape") == "ph0" and text:
            title = text[0]
        else:
            lines += [
                line
                for line in text
                if fold(line).strip(" :.") not in old
                and not re.search(r"…|\.{4}", line)
            ]
    lines = [line for line in dict.fromkeys(lines) if fold(line) != fold(title)]
    # A letter of thanks needs a list, not the small lines of a cover.
    if not THANKS.search(fold(title)) or len(lines) > 2 or len(" ".join(lines)) > 160:
        return None
    last = re.search(r"\b(?:cuoi|last|end|ket)\b", fold(said))
    moves = [op["to"] for op in ops if op.get("op") == "move_slide"]
    place = count if last or not moves else moves[-1]
    page = {"op": "set_shape_text", "slide": 1}
    plan = [
        {"op": "duplicate_slide", "from": 0},
        {**page, "shape": "ph0", "text": title},
        {**page, "shape": small[0], "text": "\n".join(lines)},
    ]
    return plan + ([{"op": "move_slide", "from": 1, "to": place}] if place != 1 else [])


def without_left_boxes(ops, source, facts):
    """The plan of a new page with the boxes emptied that it only took over from its model."""
    kinds = [op.get("op") for op in ops]
    written = {op.get("shape") for op in ops if op.get("slide") == source + 1}
    if "set_slide_text" in kinds or len(written - {"ph0"}) != 1:
        return ops
    left = [
        label
        for page, label in facts.places
        if page == source and label != "ph0" and label not in written
    ]
    # Cards belong together (in_one_list); here it is the other column of a page of two.
    left = [label for label in left if label.startswith("ph")]
    if not left or not any(str(label).startswith("ph") for label in written - {"ph0"}):
        return ops
    singles = [
        page
        for page, label in facts.places
        if label == "ph1"
        and page
        and not any(
            n == page and other not in ("ph0", "ph1") for n, other in facts.places
        )
    ]
    if singles and written - {"ph0"} == {"ph1"}:
        page = min(singles, key=lambda n: (n in facts.pictured, abs(n - source)))
        return from_page(ops, source, page)
    at = max(n for n, op in enumerate(ops) if op.get("slide") == source + 1) + 1
    empty = [
        {"op": "set_shape_text", "slide": source + 1, "shape": label, "text": ""}
        for label in left
    ]
    return [*ops[:at], *empty, *ops[at:]]


def from_page(ops, source, page):
    """A plan that copies ``source``, with its new page copied from ``page`` instead."""
    made, place = [], source + 1
    for op in ops:
        if op.get("op") == "move_slide" and op.get("from") == source + 1:
            place = op["to"]
            continue
        if op.get("op") == "duplicate_slide":
            op = {**op, "from": page}
        elif op.get("slide") == source + 1:
            op = {**op, "slide": page + 1}
        made.append(op)
    if place != page + 1:
        made.append({"op": "move_slide", "from": page + 1, "to": place})
    return made


NEW_PAGE = re.compile(
    r"\b(?:them|chen|bo sung|tao|add|insert)\b (?:(?!(?:vao|o|cho|cua|trong|to|on|in)\b)\w+ ){0,3}?"
    r"(?:trang|slide|page)\b"
)
TAKES_AWAY = re.compile(r"\b(?:xoa|bo(?! sung)|thay|doi|go|delete|remove|replace)\b")
PAGE_PLACE = re.compile(
    r"\b(?P<side>truoc|sau|before|after) (?:the )?(?:trang|slide|page)(?: so| thu)? ?"
    r"(?P<page>\d{1,2}|cuoi|dau|last|first)\b"
)


def beside_its_model(ops, said):
    """A plan that adds a page without the deletion of the page it copied.

    "Thêm 1 trang câu hỏi ôn tập trước trang cuối" copied the last page, deleted it and wrote
    over the copy: the old last page was lost (measured 2026-12-31).
    """
    plain = fold(said)
    copies = [op for op in ops if op.get("op") == "duplicate_slide"]
    gone = [op for op in ops if op.get("op") == "delete_slide"]
    if len(copies) != 1 or len(gone) != 1 or not NEW_PAGE.search(plain):
        return ops
    source = copies[0].get("from")
    if TAKES_AWAY.search(plain) or gone[0].get("at") not in (source, source + 1):
        return ops
    made = []
    for op in ops:
        if op is gone[0]:
            continue
        if op.get("slide") == source and op.get("op") != "delete_slide":
            op = {**op, "slide": source + 1}
        made.append(op)
    return made


def in_said_place(ops, facts, said):
    """The new page before or after the page the message names; elsewhere as planned."""
    plain, found = fold(said), None
    copies = [op for op in ops if op.get("op") == "duplicate_slide"]
    if len(copies) == 1 and NEW_PAGE.search(plain) and not COPIES.search(plain):
        found = PAGE_PLACE.search(plain)
    if not found:
        return ops
    pages = [place[0] for place in facts.places if isinstance(place, tuple)]
    count, source = max(pages, default=0) + 1, copies[0]["from"]
    named = {"cuoi": count, "last": count, "dau": 1, "first": 1}
    page = named.get(found["page"]) or int(found["page"])
    moves = [op for op in ops if op.get("op") == "move_slide"]
    others = {op.get("op") for op in ops} - {"set_shape_text", "set_slide_text"}
    if not 1 <= page <= count or others - {"duplicate_slide", "move_slide"}:
        return ops
    if len(moves) > 1 or moves and moves[0].get("from") != source + 1:
        return ops
    if moves and any(op is not moves[0] for op in ops[ops.index(moves[0]) + 1 :]):
        return ops
    place = page if found["side"] in ("sau", "after") else page - 1
    kept = [op for op in ops if op not in moves]
    if place == source + 1:
        return kept
    return [*kept, {"op": "move_slide", "from": source + 1, "to": place}]


SAID_THANKS = re.compile(r"^\W*(?:lời|câu) cảm ơn\W*$", re.IGNORECASE)


def real_thanks(ops):
    """Words of thanks where the plan wrote what the user calls them: "Lời cảm ơn"."""
    made = []
    for op in ops:
        for key in ("text", "replace"):
            if isinstance(op.get(key), str):
                lines = [
                    "Cảm ơn mọi người đã lắng nghe!"
                    if SAID_THANKS.match(line)
                    else line
                    for line in op[key].split("\n")
                ]
                op = {**op, key: "\n".join(lines)}
        made.append(op)
    return made


def new_page(ops, facts, said):
    """The plan for a page the user asked for, without what it took over from its model page.

    The copy kept the old title, or had the new title once more as its first point, and the
    old points stood under the new ones (measured 2026-12-31).
    """
    ops = beside_its_model(ops, said)
    copies = [op for op in ops if op.get("op") == "duplicate_slide"]
    if len(copies) != 1 or COPIES.search(fold(said)):
        return ops
    source = copies[0].get("from")
    if not isinstance(source, int):
        return ops
    ops = in_one_list(list(ops), copies[0], facts)
    ops = on_page_that_fits(ops, copies[0], facts)
    if (closing := closing_page(ops, copies[0], facts, said)) is not None:
        return closing
    source = next(op for op in ops if op.get("op") == "duplicate_slide")["from"]
    ops = without_left_boxes(ops, source, facts)
    source = next(op for op in ops if op.get("op") == "duplicate_slide")["from"]
    if (source, "ph1") not in facts.places:
        return ops
    page = [op for op in ops if op.get("slide") == source + 1]
    titles = [op for op in page if op.get("shape") == "ph0"]
    bodies = [op for op in page if op.get("shape") == "ph1"]
    lines = [op for op in page if op.get("op") == "set_slide_text"]
    if len(titles) > 1 or len(bodies) > 1 or len(lines) > 1 or not bodies + lines:
        return ops
    body = (bodies or lines)[0]
    if body in lines:
        text = [str(line) for line in body.get("lines") or ()]
    else:
        text = str(body.get("text") or "").split("\n")

    def bare(line):
        return fold(str(line)).strip(" -•*:.")

    old = {bare(line) for line in str(facts.places[(source, "ph1")]).split("\n")}
    old |= {bare(facts.places.get((source, "ph0"), ""))}
    old |= {bare(op.get("text")) for op in titles}
    own = [line for line in text if line.strip() and bare(line) not in old]
    made = []
    if not titles and len(own) > 1 and len(own[0]) <= 60:
        title = own.pop(0).strip(" -•*:")
        made = [
            {"op": "set_shape_text", "slide": source + 1, "shape": "ph0", "text": title}
        ]
    if not own:
        return ops
    made.append(
        {
            "op": "set_shape_text",
            "slide": source + 1,
            "shape": "ph1",
            "text": "\n".join(own),
        }
    )
    left = []
    for op in ops:
        if op is body:
            left += made
        elif op not in lines:
            left.append(op)
    return left


def bare_copies(ops, said):
    """Slides copied without a word of their own although the user asked for no copy.

    "tạo thêm slide về giá bánh" only copied the page of the menu (measured 2026-12-30).
    """
    if COPIES.search(fold(said)):
        return []
    written = {op.get("slide") for op in ops}
    return [
        op["from"]
        for op in ops
        if op.get("op") == "duplicate_slide"
        and isinstance(op.get("from"), int)
        and op["from"] + 1 not in written
    ]


def plan_notes(ops, facts, words, said=""):
    """What the planner should look at again, one line each; places only, never file text."""
    notes = [
        f"- {place_name(place)} KHÔNG chứa chữ cần đổi; chữ đó nằm ở "
        + ", ".join(place_name(holder) for holder in holders[:3])
        for place, holders in wrong_places(ops, facts, words)
    ]
    if NEW_COLUMN.search(fold(said)) and facts.widths:
        if not any(op.get("op") == "add_column" for op in ops):
            sheet, wide = next(iter(facts.widths.items()))
            notes.append(
                "- người dùng xin THÊM MỘT CỘT mới: kế hoạch phải có add_column; ô của cột mới "
                f"là cột {column_name(wide + 1)} (sheet “{sheet}”), không ghi đè cột cũ"
            )
    if (
        facts.widths
        and chart_into_file(said)
        and not any(op.get("op") == "add_chart" for op in ops)
    ):
        notes.append(
            "- người dùng xin VẼ BIỂU ĐỒ trong tệp: kế hoạch phải có add_chart với đúng ô tên "
            "và ô số của bảng"
        )
    notes += [
        f"- số {amount:,.0f}".replace(",", ".")
        + " người dùng nêu chưa được ghi vào ô nào: ghi vào ô có tên cột đúng nghĩa của nó"
        for amount in unwritten_amounts(ops, facts, said)
    ]
    notes += [
        f"- số {number} người dùng nêu chưa được ghi vào ô nào: thêm set_cell ghi số đó vào "
        "đúng dòng, dưới tên cột đúng nghĩa của nó"
        for number in left_numbers(ops, facts, said)
    ]
    if empty_new_column(ops, said):
        sheet = ops[0].get("sheet")
        letters = column_name(facts.widths.get(sheet, 0) + 1)
        notes.append(
            "- người dùng còn cho chữ để GHI vào cột mới: giữ add_column và thêm set_cell cho "
            f"đúng dòng được nêu; cột mới là cột {letters}, ví dụ cell “{letters}<row n>”"
        )
    notes += [
        f"- khối [{block}] là BẢNG và người dùng xin thêm một dòng của bảng: dùng "
        "add_table_row với values theo thứ tự các cột, không dùng add_paragraph_like"
        for block in loose_rows(ops, facts, said)
    ]
    notes += [
        f"- khối [{start}] là một dòng TRỐNG, xóa nó không bỏ được gì: xóa đúng khối có chữ "
        "người dùng nêu; nếu đó là một dòng của BẢNG thì dùng delete_table_row"
        for start in empty_deletions(ops, facts, said)
    ]
    notes += [
        f"- bảng ở khối [{block}] không có dòng nào chứa “{row}”: ghi đúng chữ của dòng đó"
        for block, row in lost_table_rows(ops, facts)
    ]
    notes += [
        f"- delete_row ở row {row} xóa dòng “{label}”, dòng này người dùng không nhắc tới: "
        "xem lại đúng dòng cần xóa"
        for row, label in unasked_deletions(ops, facts, said)
    ]
    notes += [
        f"- khối [{block}] là BẢNG, set_text không ghi được vào bảng: dùng find_replace với "
        "đúng chữ của một ô"
        for block in whole_tables(ops, facts)
    ]
    notes += [
        f"- kế hoạch xóa slide [{slide}] nhưng người dùng nêu tên slide [{named}] để xóa"
        for slide, named in wrong_deletes(ops, facts, said)
    ]
    notes += [
        f"- mục bắt đầu ở khối [{first}] kéo dài đến khối [{last}], nhưng kế hoạch chưa xóa "
        + ", ".join(f"[{index}]" for index in left[:6])
        + ": xóa cả mục thì gồm các khối này; chỉ để lại nếu người dùng bảo giữ"
        for first, last, left in short_sections(ops, facts, words, said)
    ]
    notes += [
        f"- dòng tổng là row {total}; insert_row at {row} không nằm ngay trên dòng tổng: "
        f"dùng append_row, hoặc at = {total}"
        for _, row, total in misplaced_rows(ops, facts, words)
    ]
    notes += [
        f"- người dùng nói mục ở khối [{first}] có {stated - first} dòng nội dung, tức là "
        f"[{first}..{stated}], nhưng kế hoạch xóa đến [{last}]"
        for first, stated, last in miscounted_sections(ops, facts, said)
    ]
    notes += [
        f"- {kind} thứ {number} mà người dùng nói là [{right}], nhưng kế hoạch dùng [{used}]"
        for kind, number, right, used in misnumbered(ops, facts, said)
    ]
    notes += [
        f"- người dùng bảo giữ {'slide' if kind == 'slide' else 'khối'} [{number}], nhưng "
        "kế hoạch xóa nó"
        for kind, number in deleted_but_kept(ops, facts, said)
    ]
    notes += [
        f'- ô {cell} của sheet "{sheet}": người dùng không yêu cầu sửa ô này; bỏ thao tác '
        "đó trừ khi lời người dùng nêu rõ"
        for sheet, cell in unasked_cells(ops, said)
    ]
    notes += [
        f"- người dùng bảo đặt dòng mới ngay {side} dòng ở khối [{block}], tức là after = "
        f"{block - 1 if side == 'trên' else block}, nhưng kế hoạch đặt ở chỗ khác"
        for side, block in misplaced_lines(ops, facts, said)
    ]
    notes += [
        f"- kế hoạch chỉ nhân đôi slide [{number}]: người dùng muốn một trang MỚI, nên thêm "
        f"set_shape_text cho slide [{number + 1}] (bản sao): ph0 là tiêu đề mới, mỗi khung "
        "thân là nội dung mới; chỗ thiếu thông tin thì ghi “……”"
        for number in bare_copies(ops, said)
    ]
    if blank_rows(ops, said):
        notes.append(
            "- kế hoạch chèn dòng trống mà người dùng không yêu cầu: bỏ thao tác đó; thêm "
            "cột thì dùng add_column với công thức theo {row}, hoặc add_table_column ở bảng Word"
        )
    if repeated_rows(ops, facts, said):
        notes.append(
            "- kế hoạch chèn lại các dòng đã có sẵn trong sheet: bỏ các thao tác đó; muốn đổi "
            "thứ tự dòng thì dùng sort_rows"
        )
    if added_beside_delete(ops, said):
        notes.append(
            "- người dùng chỉ yêu cầu xóa: bỏ mọi thao tác thêm hay sao chép nội dung"
        )
    notes += [
        f"- khối [{table}] là bảng nằm sau mục cuối; người dùng không nhắc tới bảng, đừng xóa"
        for table in loose_tables(ops, facts, said)
    ]
    notes += [
        f'- ô {cell} của sheet "{sheet}" không thuộc dòng người dùng nêu tên; dòng đó là '
        f"row {row} theo dàn ý gốc (số dòng gốc, không cộng dòng mới thêm)"
        for sheet, cell, row in unnamed_rows(ops, facts, said)
    ]
    foreign = translated_values(ops, said)
    if foreign:
        notes.append(
            f"- {', '.join(foreign[:4])}: người dùng không viết như vậy; giữ nguyên chữ của "
            "người dùng trong values, không dịch"
        )
    lost = missing_numbers(ops, facts, asked_changes(facts, said)[1])
    if lost:
        notes.append(
            f"- dòng mới thiếu số người dùng nêu: {', '.join(lost[:6])}; values phải gồm đủ "
            "các cột của dòng, theo thứ tự từ cột A"
        )
    notes += [
        f'- ô {cell} của sheet "{sheet}" là công thức tổng (đã dời theo dòng mới); đừng ghi '
        "số lên đó: số của dòng mới phải nằm trong values của dòng đó"
        for sheet, cell in lost_totals(ops, facts, said)
    ]
    lost = missing_quotes(ops, facts, said)
    if lost:
        notes.append(
            f"- dòng mới thiếu chữ người dùng đặt trong ngoặc kép: {', '.join(lost[:4])}; "
            "ghi đúng chữ đó vào cột của nó trong values"
        )
    if untrue_text(ops, facts, said) is not None:
        notes.append(
            "- text của dòng mới phải là NGUYÊN VĂN chữ người dùng đặt trong dấu ngoặc kép, "
            "không dịch, không viết lại"
        )
    if any(longer_header(op, said) or reused_header(op, facts, said) for op in ops):
        notes.append("- tên cột mới phải đúng như người dùng viết, không thêm đơn vị")
    if any(wider_change(op, facts, said) is not None for op in ops):
        notes.append(
            "- kế hoạch đổi nhiều chữ hơn cặp chữ người dùng nêu trong dấu ngoặc: chỉ đổi đúng "
            "cặp đó, giữ nguyên các chữ khác, trừ khi lời người dùng yêu cầu đổi thêm"
        )
    return notes[:MAX_NOTES]
