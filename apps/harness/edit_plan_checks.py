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
# "xóa slide “A”", "delete the slide 'A'" on folded words; a word of position in between
# ("the slide after “A”") makes the title an anchor, not the slide to delete.
DELETE_BEFORE = re.compile(
    r"\b(?:xoa|bo|go|loai|delete|remove|drop)\s+(?:(?!(?:sau|truoc|ke|canh|giua|tu|den|o|"
    r"trong|tren|duoi|after|before|next|between|from|in|on|under|above|below)\b)\w+\s+)"
    r"{0,4}[\"'“‘«]?$"
)
TOTAL_ROW = re.compile(r"(?:tong|total|cong)\b")


@dataclass(frozen=True)
class FileFacts:
    """The texts a plan can overwrite, by place, and the Word sections of the file."""

    places: dict = field(default_factory=dict)
    # (heading block, last block or None for the last section, heading text)
    sections: tuple = ()
    # Excel: the row of the last totals line of each sheet that has one.
    totals: dict = field(default_factory=dict)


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
        return FileFacts(places, sections)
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
        places, totals = {}, {}
        for sheet in book.worksheets:
            for row in sheet.iter_rows():
                texts = [
                    cell
                    for cell in row
                    if isinstance(cell.value, str) and not cell.value.startswith("=")
                ]
                for cell in texts:
                    places[(sheet.title, cell.coordinate)] = cell.value
                if texts and TOTAL_ROW.match(fold(texts[0].value)):
                    totals[sheet.title] = texts[0].row
        return FileFacts(places, totals=totals)
    return FileFacts()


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


def refused(ops, facts, words, said):
    """Whether a plan would still overwrite or delete the wrong place."""
    return bool(wrong_places(ops, facts, words) or wrong_deletes(ops, facts, said))


def short_sections(ops, facts, words):
    """Sections the user named whose deletion stops before their last line.

    Each is (first, last, left): the blocks the plan leaves behind. A left line the user
    mentions is a line they may want to keep, so that section is not reported.
    """
    deleted = set()
    for op in ops:
        if op.get("op") == "delete_block" and isinstance(op.get("start"), int):
            end = op.get("end")
            end = end if isinstance(end, int) else op["start"]
            deleted.update(range(op["start"], min(end, op["start"] + 2000) + 1))
    spoken = fold(words)
    found = []
    for first, last, heading in facts.sections:
        if last is None or first not in deleted or fold(heading) not in spoken:
            continue
        left = [index for index in range(first, last + 1) if index not in deleted]
        if not left or left != list(range(left[0], last + 1)):
            continue
        if any(
            fold(facts.places.get(index, "")).rstrip(".") in spoken
            for index in left
            if str(facts.places.get(index, "")).strip()
        ):
            continue
        found.append((first, last, left))
    return found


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
        for first, last, left in short_sections(ops, facts, words)
    ]
    notes += [
        f"- dòng tổng là row {total}; insert_row at {row} không nằm ngay trên dòng tổng: "
        f"dùng append_row, hoặc at = {total}"
        for _, row, total in misplaced_rows(ops, facts, words)
    ]
    return notes[:MAX_NOTES]
