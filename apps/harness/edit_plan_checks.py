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

from src.application.services.file_claim_guard import fold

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
ORDINAL_SLIDE = _counted("slide")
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
    # Excel: the row of the last totals line of each sheet that has one.
    totals: dict = field(default_factory=dict)
    # Excel: the last row with a value, and every value by (sheet, cell).
    last_rows: dict = field(default_factory=dict)
    cells: dict = field(default_factory=dict)
    # Excel: how many columns the header row of each sheet fills.
    widths: dict = field(default_factory=dict)
    # Excel: the merged ranges of each sheet, as openpyxl reads them.
    merged: dict = field(default_factory=dict)
    # Word: the list items in order, when the file has exactly one unbroken list.
    items: tuple = ()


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


def read_facts(suffix, content):
    """Read the places and sections of one office file; {} and () for an unknown type."""
    if suffix == "docx":
        import aevra_office
        import docx

        blocks = aevra_office.blocks(docx.Document(io.BytesIO(content)))
        places, levels = {}, []
        for index, block in enumerate(blocks):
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
            items=tuple(items) if one_list else (),
        )
    if suffix == "pptx":
        import pptx

        return FileFacts(
            {
                (number, f"ph{shape.placeholder_format.idx}"): shape.text_frame.text
                for number, slide in enumerate(
                    pptx.Presentation(io.BytesIO(content)).slides
                )
                for shape in slide.placeholders
                if shape.has_text_frame
            }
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
        widths = {sheet.title: table_width(sheet) for sheet in book.worksheets}
        return FileFacts(
            places,
            totals=totals,
            last_rows=last_rows,
            cells=cells,
            widths=widths,
            merged={
                sheet.title: tuple(sheet.merged_cells.ranges)
                for sheet in book.worksheets
                if sheet.merged_cells.ranges
            },
        )
    return FileFacts()


def table_width(sheet):
    """How many columns the first row fills, a merged title line above the table left out."""
    for row in sheet.iter_rows():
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
            if title != sheet or row == 1 or not isinstance(value, str):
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
    if re.search(r"\b(?:dong|hang|rows?|lines?)\b", fold(said or "")):
        return []
    return [
        op
        for op in ops
        if op.get("op") in ("insert_row", "append_row")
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
        if row != "1" and int(row) != facts.totals.get(sheet):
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
        if title != sheet or re.sub(r"\D", "", place) != "1":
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


def tidied(raw, facts, said):
    """The plan without what the host can settle alone, or ``raw`` when it is fine.

    Texts written over themselves go; a change the message spells out is written where it
    belongs, before any row is added; a new row carries its own values, goes to the end of
    the list unless the message names a place and stays above the totals row; and the part of a request that only adds never writes over a value.
    """
    ops = slide_order(merged_places(plan_ops(raw), facts), facts, said)
    ops = title_in_place(ops, facts, said)
    left = [op for op in ops if not writes_same_text(op, ops, facts)]
    changes, rest = asked_changes(facts, said)
    if changes:
        left = apart_from(left, changes)
    left = [above_total(op, facts, said) for op in whole_rows(left)]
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
    if len(counted) == 1 and used and slides and isinstance(min(slides, key=str), int):
        number = counted.pop()
        if number - 1 in slides and number - 1 not in used:
            found.append(("slide", number, number - 1, min(used)))
    return found


def plan_notes(ops, facts, words, said=""):
    """What the planner should look at again, one line each; places only, never file text."""
    notes = [
        f"- {place_name(place)} KHÔNG chứa chữ cần đổi; chữ đó nằm ở "
        + ", ".join(place_name(holder) for holder in holders[:3])
        for place, holders in wrong_places(ops, facts, words)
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
    if blank_rows(ops, said):
        notes.append(
            "- kế hoạch chèn dòng trống mà người dùng không yêu cầu: bỏ thao tác đó; thêm "
            "cột thì dùng add_column với công thức theo {row}"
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
