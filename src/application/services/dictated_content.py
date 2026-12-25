"""Requests that dictate the whole content of a new document (ADR-203 §28).

"Tạo file word gồm đúng ba câu: A. B. C." fixes the text. Live 2026-12-25 CORE added an opening
sentence to such files, reworded them, or wrote a full page, and the answer still said "đúng ba
câu". The host reads the dictated lines from the user's own message and keeps the file to them.
When the message is not clear enough to read the lines, the planner only gets a reminder.

Pure functions: no store, no logging, no I/O.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from src.application.services.file_claim_guard import fold

NUMBERS = {
    "mot": 1,
    "hai": 2,
    "ba": 3,
    "bon": 4,
    "nam": 5,
    "sau": 6,
    "bay": 7,
    "tam": 8,
    "chin": 9,
    "muoi": 10,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}
# "câu hỏi", "dòng sản phẩm" are not lines of the file.
LINES = (
    r"cau(?! (?:hoi|chuyen|tra loi|lac bo))|dong(?! (?:tien|san pham|xe|ho|song))|"
    r"sentences?|lines?"
)
ITEMS = r"muc|mon|thu|viec|do|y|gach dau dong|items?|points?|things?|bullets?"
PARTS = r"doan|phan|trang|paragraphs?|sections?|pages?"
NUMBER = rf"(?P<number>\d{{1,2}}|{'|'.join(NUMBERS)})"
# "đúng ba câu", "chỉ ghi hai dòng", "gồm 4 mục", "exactly two sentences"; folded words.
COUNTED = re.compile(
    rf"\b(?P<lead>dung|chinh xac|chi|von ven|gom|co|ghi|viet|exactly|only|just|with|of)\s+"
    rf"(?:(?:co|gom|ghi|viet|dung|chinh xac|exactly|only|just|the)\s+){{0,3}}"
    rf"{NUMBER}\s+(?:(?P<lines>{LINES})|(?P<items>{ITEMS})|(?P<parts>{PARTS}))\b"
)
# "chỉ ghi: …" without a number. "chỉ có", "chỉ gồm" may open facts or sections to write.
ONLY = re.compile(
    r"\b(?:chi (?:can )?(?:ghi|viet)|(?:write|say|saying) only|only (?:write|says?)|"
    r"nguyen van|verbatim)\b"
)
ONLY_HOLDS = re.compile(r"\b(?:chi (?:can )?(?:gom|chua)|only (?:contains?|holds?))\b")
EXACT = re.compile(r"\b(?:dung|chinh xac|chi|von ven|exactly|only|just)\b")
NOTHING_ELSE = re.compile(
    r"[\s,.;(–-]*\b(?:(?:và|va) )?(?:không|khong|đừng|dung|do not|don't)\s+"
    r"(?:(?:được|duoc|cần|can)\s+)?(?:ghi |viết |viet )?(?:thêm|them|bổ sung|bo sung|add)\s+"
    r"(?:gì|gi|bất kỳ|bat ky|câu|cau|chữ|chu|nội dung|noi dung|lời|loi|phần|phan|anything|any|"
    r"more|other|extra)\b[^.;:\n]*[.)]?|[\s,.;(–-]*\b(?:and )?nothing (?:else|more)\b[.)]?",
    re.IGNORECASE,
)
# The message asks for a part of its own besides the dictated lines. Accented patterns: a
# message typed without accents is read with the folded form.
OWN_PART = (
    r"\b(?:mở đầu|lời chào|lời kết|kết luận|kết thúc|lời cảm ơn|chữ ký|ký tên|người ký|"
    r"quốc hiệu|tiêu ngữ|ngày tháng|bảng|hình|ảnh|ghi chú|lưu ý|giải thích|ví dụ|diễn giải|"
    r"intro\w*|opening|closing|greeting|conclusion|signature|table|images?|pictures?|notes?|"
    r"explanation|examples?)\b"
)
JOINED = r"\b(?:và|kèm|kèm theo|cùng|với|thêm|and|plus)\s*$"
# The text in the file is not the text in the message.
REWRITES = (
    r"\b(?:dịch|viết lại|diễn đạt|rút gọn|tóm tắt|sửa (?:lỗi|chính tả)|mở rộng|khai triển|"
    r"triển khai|phân tích|tiếng (?:anh|pháp|trung|nhật|hàn|đức|nga)|song ngữ|"
    r"translat\w*|rewrite|rephrase|summari\w*|expand|elaborate|bilingual|"
    r"in (?:english|french|chinese|japanese|korean|german|russian))\b"
)
SEVERAL_FILES = (
    r"\b(?:hai|ba|bốn|năm|sáu|bảy|tám|chín|mười|two|three|four|five|[2-9]|\d\d) "
    r"(?:file|tệp|văn bản|documents?)\b|"
    r"\b(?:mỗi|từng|each|every) (?:file|tệp|văn bản|document|câu|dòng|mục|đoạn|phần|sentence|"
    r"line|item|paragraph|section)\b"
)
# "câu 1 nói về …", "nêu lý do …": a description of a line, not the line.
DESCRIBES = (
    r"^(?:(?:một |a |one )?(?:câu|dòng|mục|ý|đoạn|sentence|line|item)\b|nói về|giới thiệu|"
    r"nêu |mô tả|trình bày|lời chào|about\b|describ|introduc|(?:mở|thân|kết) bài\b)"
)
LIST_WORD = r"\b(?:danh sách|liệt kê|checklist|list)\b"
TITLE_WORD = r"\b(?:tiêu đề|tựa đề|title|heading)\b"
SENTENCE_END = re.compile(r"(?<=[.!?…])[\"”’)]*\s+(?=[\"“‘(]?[^\W\d_])")
BULLET = re.compile(r"^\s*(?:[-*•+–]|\d{1,2}[.)])\s+")
MAX_LINES = 40


@dataclass(frozen=True)
class Dictated:
    """What the message fixes: the lines when they are clear, and whether a title may stay."""

    lines: tuple[str, ...] = ()
    title: bool = True
    listed: bool = False


def mentions(pattern, text):
    """Search an accented pattern; text typed without accents is read with the folded form."""
    text = " ".join(unicodedata.normalize("NFC", text).casefold().split())
    return re.search(fold(pattern) if text == fold(text) else pattern, text) is not None


def plain(text):
    """One text for comparison: NFC, one case, one space, no end mark or outer quotes."""
    text = " ".join(unicodedata.normalize("NFC", text).casefold().split())
    return text.strip(" .!;,\"'“”‘’…")


def numbered(text):
    """The text with "1. A 2. B" on one line written as one line per item."""
    expected = 1
    while True:
        mark = re.search(rf"(?:^|(?<=\s)){expected}[.)]\s+", text)
        if mark is None or (expected == 1 and text[: mark.start()].strip()):
            break
        text = text[: mark.start()] + "\n" + text[mark.end() :]
        expected += 1
    return text


def unquoted(line):
    """The line without its bullet and one pair of outer quotes."""
    line = BULLET.sub("", line).strip()
    for left, right in ('""', "“”", "''", "‘’", "«»"):
        inner = line[1:-1]
        if (
            len(line) > 2
            and line[0] == left
            and line[-1] == right
            and left not in inner
        ):
            return inner.strip()
    return line


def split(listing, count, items):
    """The dictated lines; with a count, the first way of splitting that gives it."""
    listing = unquoted(numbered(listing.strip()))
    ways = [listing.split("\n"), re.split(r"[;\n]", listing)]
    ways.append(SENTENCE_END.split(listing.replace("\n", " ")))
    if items:
        ways.append(re.split(r"[,;\n]", listing))
        ways.append(re.split(r"[,;\n]|\s+(?:và|and)\s+", listing))
    for way in ways if count else ways[:1]:
        lines = [line for line in map(unquoted, way) if line]
        if lines and (count is None or len(lines) == count):
            return tuple(lines)
    return ()


def folded_same_length(text):
    """``fold`` keeping every position, so a match points into ``text``."""
    out = []
    for char in text:
        folded = fold(char)
        out.append(folded if len(folded) == 1 else " ")
    return "".join(out)


def dictated(said):
    """What ``said`` dictates, or None when it leaves the content to the writer."""
    said = unicodedata.normalize("NFC", said or "").strip()
    closed = NOTHING_ELSE.search(said) is not None
    text = NOTHING_ELSE.sub(" ", said)
    words = folded_same_length(text)
    colon = re.search(r":(?=\s|[\"“‘]|$)", words)
    head = words[: colon.start()] if colon else words
    typed = text[: len(head)]
    counted = None
    for match in COUNTED.finditer(head):
        counted = match
    only = ONLY.search(head)
    signal = counted or only
    if signal is None:
        return Dictated() if closed or ONLY_HOLDS.search(head) else None
    exact = closed or only is not None or EXACT.search(signal.group()) is not None
    reminder = Dictated() if exact else None
    if colon is None or colon.start() - signal.end() > 80:
        return reminder
    if (
        mentions(OWN_PART, typed)
        or mentions(JOINED, typed[: signal.start()])
        or mentions(REWRITES, typed)
        or mentions(SEVERAL_FILES, typed)
    ):
        return reminder
    count, listed = None, False
    if counted:
        number = counted["number"]
        count = NUMBERS.get(number) or int(number)
        listed = counted["items"] is not None
        # "báo cáo gồm 3 mục: Doanh thu; Chi phí" names sections to write; a list is its items.
        if counted["parts"] or (listed and not mentions(LIST_WORD, typed)):
            return reminder
    lines = split(text[colon.end() :], count, listed)
    if (
        not lines
        or len(lines) > MAX_LINES
        or any(mentions(DESCRIBES, line) for line in lines)
    ):
        return reminder
    strict = closed or re.search(r"\b(?:chi|only|just|von ven)\b", head) is not None
    return Dictated(lines, not strict or mentions(TITLE_WORD, typed), listed)


def kept_to(plan, content):
    """The decoded document plan holding the dictated lines and nothing else.

    The planner's blocks stay where they hold exactly these lines in this order; otherwise
    the host writes the lines itself. The first heading stays as the title when allowed.
    """
    blocks = plan.get("blocks") if type(plan) is dict else None
    if not content.lines or type(blocks) is not list:
        return plan
    wanted = {plain(line): line for line in content.lines}
    title, body, seen = [], [], []
    for block in blocks:
        kind = block.get("type") if type(block) is dict else None
        if kind == "heading":
            if content.title and not title and not body:
                title = [block]
        elif kind == "paragraph" and plain(str(block.get("text"))) in wanted:
            line = wanted[plain(block["text"])]
            seen.append(line)
            body.append({**block, "text": line})
        elif kind == "list" and type(block.get("items")) is list:
            items = [
                wanted[plain(str(item))]
                for item in block["items"]
                if plain(str(item)) in wanted
            ]
            if items:
                seen += items
                body.append({**block, "items": items})
    if tuple(seen) != content.lines:
        body = (
            [{"type": "list", "ordered": False, "items": list(content.lines)}]
            if content.listed
            else [{"type": "paragraph", "text": line} for line in content.lines]
        )
    return {**plan, "blocks": title + body}


def reminder(said):
    """The planner's note when the message fixes the content."""
    return (
        "\n\nHost note: the user fixed what the file holds. Their own message (it wins over "
        f"the request above): {said}\nWrite exactly the content it gives, word for word, and "
        "the number of sentences or items it states. Add no introduction, explanation, "
        "closing, note or extra section it does not ask for."
    )
