"""Put the parts of a planned Word document in good order before it is drawn (ADR-233).

A reading of 50 files on 2026-12-27 found prose in a typewriter font because the planner put it
in a code block, headings with nothing below them, a last page that held only a page break,
numbers typed in front of numbered items and "[Họ và tên]" left in 9 files.

Pure functions over the decoded plan: no store, no logging, no I/O.
"""

from __future__ import annotations

import re

from src.application.services.file_claim_guard import fold

# A place for the user to fill in: at least two letters in square brackets, not a link.
SLOT = re.compile(r"\[(?=[^\[\]\n]*[^\W\d_]{2})[^\[\]\n]{2,120}\](?!\()")
OPEN = "……………"
# What such a place names, as the whole of it. "[WHO]", "[3, tr. 45]", "[Điệp khúc]", "[Ánh sáng
# mờ dần]" and "[Trần, 2020]" are content.
FIELD = re.compile(
    r"\[\W*(?:(?:điền|nhập|ghi) )?(?:họ (?:và |, )?tên|tên|chức (?:vụ|danh)|địa (?:chỉ|điểm)|"
    r"số (?:điện thoại|tiền|lượng|cccd|cmnd|tài khoản|quyết định|văn bản|hợp đồng)|điện thoại|"
    r"sđt|đơn vị|cơ quan|phòng ban|email|"
    r"người (?:phụ trách|liên hệ|nhận|ký|lập|đại diện)|"
    r"ho va ten|ten|chuc vu|dia (?:chi|diem)|so (?:dien thoai|tien)|don vi|thoi gian|"
    r"your|name|date|address|phone(?: number)?|title|company|insert|x{2,})"
    r"(?! \w+(?: \w+){4})(?: [^\W\d]+)*\W*\]|"
    # "[Ngày hội kết thúc]" is a stage direction.
    r"\[\W*(?:ngày(?:[ ,/]+tháng)?(?:[ ,/]+năm)?|giờ|thời (?:gian|hạn)|nội dung|lý do|chữ ký|ký tên)"
    r"(?: (?:cụ thể|họp|ký|lập|tổ chức|bắt đầu|kết thúc))?\W*\]|"
    # "[Link đăng ký tham gia/Website]", never the text of a real link.
    r"\[\W*(?:(?:điền|nhập|chèn|gắn) )?(?:(?:link|liên kết|đường dẫn|url|mã qr)"
    # "[Website Bộ Y tế]" is the name of a source.
    r"(?:[ /,]+[^\W\d]+){0,6}|website(?: (?:công ty|chính thức|đăng ký))?)\W*\](?!\()",
    re.IGNORECASE,
)
# "Bấm [Tên khách hàng]": a button or a column of a program.
ON_SCREEN = re.compile(
    r"\b(?:bấm|nhấn|ấn|gõ|điền|nhập|nút|chọn|click|nhấp|menu|thẻ|cột|ô|tab|phím|mục|trường|bam|nhan|nut|chon)"
    r"(?: vào| nút| mục| ô| cột)*(?: ?\[[^\[\]]*\](?:,| và| rồi| hoặc)?)*\s*$",
    re.IGNORECASE,
)
FILL_IN = re.compile(
    r"\b(?:can|chua|se|vui long|hay)(?: duoc| phai)? (?:dien|kiem tra|bo sung|xac (?:nhan|dinh)|cap nhat|"
    r"cung cap|nhap|ghi)\b|\bde trong\b|\bbo trong\b|\b(?:tu )?dien (?:vao|sau|them)\b"
)
# "(Để trống cho người dùng điền số tiền cụ thể)": a remark to the user, not content.
FILL_ASIDE = re.compile(
    r"\((?:để trống|bỏ trống|cần điền|cần bổ sung|điền|chưa điền|người dùng)(?!\w)[^()\n]{0,90}\)",
    re.IGNORECASE,
)
CODE_SIGN = re.compile(
    r"[{};=<>$\\]|\(\)|^\s*(?:def|class|import|from|SELECT|#include|curl|sudo|git|cd|pip|npm|docker|uv|apt|systemctl|mkdir|chmod|python3?)\b(?= \S)|</?\w+>",
    re.MULTILINE,
)
KEY_LINE = re.compile(r"^\s*(?:- )?[A-Za-z_][\w.-]*:(?:\s*$| \S)", re.MULTILINE)
NUMBER_MARK = re.compile(r"^\s*(?:\d{1,2}\s*[.)]|[a-zđ]\))\s+(?=\S)")
BULLET_MARK = re.compile(r"^\s*[-•*–+]\s+(?=\S)")
POINT = re.compile(r"^\s*(?:[a-zđ]\)|[-•–+])\s*(?=\S)")
CLAUSE_MARK = re.compile(r"^\s*\d{1,2}\s*[.)]\s+(?=\S)")
POINT_LETTERS = "abcdđeghiklmnopqrstuvxy"
POINT_CHARS = 160
# Bold and italics set off a line or a remark, not a whole paragraph of the text.
EMPHASIS_WORDS = 15


def is_place(words, before=""):
    """True for "[Họ và tên]", a place to fill in, and not for a source or a part of a song.

    ``before`` is the text in front of it.
    """
    if FILL_IN.search(fold(words)):
        return True
    return bool(FIELD.fullmatch(words)) and not ON_SCREEN.search(before[-120:])


def open_slots(text, request=""):
    """``text`` with dots for "[Họ và tên]", unless the user writes brackets too."""
    if "[" in request:
        return text
    return FILL_ASIDE.sub(
        OPEN,
        SLOT.sub(lambda m: OPEN if is_place(m[0], text[: m.start()]) else m[0], text),
    )


def open_values(value, request=""):
    """The same for every text inside lists and objects."""
    if type(value) is str:
        return open_slots(value, request)
    if type(value) is list:
        return [open_values(item, request) for item in value]
    if type(value) is dict:
        return {key: open_values(item, request) for key, item in value.items()}
    return value


def is_prose(block):
    """True for a code block that holds ordinary text, such as a form or a list."""
    text = block.get("text", "")
    # The steps of a settings file stand in their indentation.
    if KEY_LINE.search(text) and re.search(r"^ {2,}\S", text, re.MULTILINE):
        return False
    if fold(str(block.get("language") or "")) not in ("", "text", "plaintext", "txt"):
        return False
    return not CODE_SIGN.search(text)


def prose_blocks(text):
    """The paragraphs and bullet lists that a prose code block stands for."""
    blocks = []
    for line in (line.strip() for line in text.splitlines()):
        if not line:
            continue
        if BULLET_MARK.match(line):
            item = BULLET_MARK.sub("", line)
            if blocks and blocks[-1]["type"] == "list":
                blocks[-1]["items"].append(item)
            else:
                blocks.append(dict(type="list", ordered=False, items=[item]))
        else:
            blocks.append(dict(type="paragraph", text=line))
    return blocks


def without_empty_ends(blocks):
    """The blocks without headings that have nothing below them and without idle page breaks."""
    kept = []
    for index, block in enumerate(blocks):
        following = blocks[index + 1 :]
        if block["type"] == "page_break":
            if not kept or kept[-1]["type"] == "page_break" or not following:
                continue
        if block["type"] == "heading" and index:
            after = next((b for b in following if b["type"] != "page_break"), None)
            if after is None or (
                after["type"] == "heading"
                and after.get("level", 1) <= block.get("level", 1)
            ):
                continue
        kept.append(block)
    while len(kept) > 1 and kept[-1]["type"] == "page_break":
        kept.pop()
    if len(kept) < len(blocks):
        # What was dropped may leave the heading or the break before it without content.
        return without_empty_ends(kept)
    return kept


def unmarked(items, ordered):
    """List items without the numbers or dashes the planner typed; the list draws its own."""
    mark = NUMBER_MARK if ordered else BULLET_MARK
    if not all(type(item) is str and mark.match(item) for item in items):
        return items
    return [mark.sub("", item) for item in items]


def tidy_blocks(blocks, request):
    """The blocks of a document in good order; anything unexpected is left as it is."""
    if type(blocks) is not list or not all(
        type(block) is dict and type(block.get("type")) is str for block in blocks
    ):
        return blocks
    keeps_code = re.search(r"\b(?:code|ma nguon|lenh|script|json|sql)\b", fold(request))
    tidy = []
    for block in blocks:
        if block["type"] == "code" and not keeps_code and is_prose(block):
            tidy.extend(prose_blocks(block["text"]))
        elif block["type"] == "list" and type(block.get("items")) is list:
            items = unmarked(block["items"], block.get("ordered") is True)
            tidy.append({**block, "items": items})
        elif block["type"] == "paragraph":
            # A letter came out with every paragraph after the first in italics (2026-12-27).
            long = len(str(block.get("text", "")).split()) > EMPHASIS_WORDS
            off = {key: False for key in ("bold", "italic") if long and block.get(key)}
            tidy.append({**block, **off})
        else:
            tidy.append(block)
    return without_empty_ends(tidy) or blocks


def grouped_clauses(paragraphs):
    """The clauses of an article, each with its points on lines of their own.

    The planner writes "1. Bên A có quyền:", "a) …", "b) …" as separate clauses, and the page
    numbered them "1. 1.", "2. a)". A clause that ends in a colon takes the points after it.
    """
    lettered = any(POINT.match(item) for item in paragraphs)
    groups, open_list = [], False
    for item in paragraphs:
        first = item.split("\n", 1)[0]
        is_point = bool(POINT.match(first))
        if groups and (
            is_point
            or (
                open_list
                and not lettered
                and not first.rstrip().endswith(":")
                and "\n" not in item
                and len(item) <= POINT_CHARS
            )
        ):
            groups[-1].append(POINT.sub("", CLAUSE_MARK.sub("", item)))
            continue
        open_list = item.rstrip().endswith(":")
        groups.append([CLAUSE_MARK.sub("", item)])
    clauses = []
    for first, *points in groups:
        lines = [first]
        for index, point in enumerate(points):
            mark = POINT_LETTERS[index] + ")" if index < len(POINT_LETTERS) else "-"
            lines.append(f"{mark} {point}")
        clauses.append("\n".join(lines))
    return clauses


def named_once(parts):
    """Articles whose chapter is named only where it begins.

    A regulation of 2026-12-27 named the chapter on every article and got 16 chapters.
    """
    current, named = "", []
    for part in parts:
        chapter = part.get("chapter") or ""
        same = fold(chapter) == fold(current)
        named.append({**part, "chapter": ""} if chapter and same else part)
        current = chapter or current
    return named


ROMAN = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII")
MARKED = re.compile(r"^\s*([^\W\d_]{1,4})([.)]\s*)(?=\S)")


def with_right_numerals(blocks):
    """The blocks of a Word plan with a word in the place of a Roman numeral put right.

    Measured 2026-12-31: the headings of a plan went "IV.", "Và.", "VI.". Only a mark that is no
    numeral and stands between its two neighbours of the same level is changed.
    """
    heads = [
        (place, found)
        for place, block in enumerate(blocks)
        if block.get("type") == "heading"
        and (found := MARKED.match(str(block.get("text") or "")))
    ]
    fixed = list(blocks)
    for (_, before), (place, found), (_, after) in zip(heads, heads[1:], heads[2:]):
        if found[1] in ROMAN or before[1] not in ROMAN or after[1] not in ROMAN:
            continue
        number = ROMAN.index(before[1]) + 1
        if ROMAN.index(after[1]) != number + 1:
            continue
        rest = fixed[place]["text"][found.end() :]
        fixed[place] = {**fixed[place], "text": f"{ROMAN[number]}{found[2]}{rest}"}
    return fixed
