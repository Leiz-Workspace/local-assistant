"""Take words meant for the author out of a finished file, whatever their wording (ADR-233).

Rules for one phrase each found the phrases of the files they were written for and missed the
next ones: in 20 new requests of 2026-12-27 a letter was signed "[Chức vụ, cần kiểm tra]", a
stocktake listed goods named "NEEDS_CHECK" and an official letter kept "(mô tả ngắn gọn ... nếu
không có thông tin cụ thể thì bỏ qua)". They share a shape: a bracket, a code word, or a request
to check, fill in or look up a piece of information. An open place takes their stead.

Pure functions: no store, no logging, no I/O.
"""

from __future__ import annotations

import re

from src.application.services.file_claim_guard import fold
from src.application.services.plan_shape import SLOT, is_place

OPEN = "………………"
# "NEEDS_CHECK", "TO_BE_FILLED": only words about filling in. "DATABASE_URL" is content.
FILL_IN = r"(?:NEEDS?|CHECK|FILL|FILLED|TODO|TBD|CONFIRM|VERIFY|PLACEHOLDER|INSERT|DIEN|KIEM|SUNG)"
CODE_WORD = re.compile(
    rf"(?<![\w/.-])(?=(?:[A-Z]+_)*{FILL_IN}(?![A-Z]))"
    rf"(?:{FILL_IN}|TO|BE|HERE|REQUIRED|MISSING|CAN|TRA|BO|CHUA)"
    rf"(?:_(?:{FILL_IN}|TO|BE|HERE|REQUIRED|MISSING|CAN|TRA|BO|CHUA))+"
    r"(?![\w/.-])"
)
ISO_DATE = re.compile(
    r"(?<![\w/.-])(20\d\d)-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?![\w/-])"
)
VERB = r"(?:kiem tra|xac dinh|xac nhan|xac minh|cap nhat|dien|bo sung|cung cap|tra cuu|nhap)"
INFORMATION = (
    r"(?:so lieu|thong tin|du lieu|gia tri|gia|ten|so dien thoai|dien thoai|email|dia chi|"
    r"ngay|gio|thoi gian|dia diem|muc|chi phi|kinh phi|so tien|so luong|lich|ly do|"
    r"nguoi phu trach|nguyen nhan|con so|cu the|chinh xac|chi tiet|thuc te)"
)
AUTHOR = re.compile(
    rf"^\W*(?:can|chua|vui long|hay)(?: duoc| phai)? {VERB}\b.*\b{INFORMATION}\b"
    rf"|^\W*{INFORMATION}\b[\w ]{{0,40}}\b(?:can|chua)(?: duoc| phai)? {VERB}\b"
    r"|\b(?:yeu cau )?(?:cua )?nguoi dung (?:chua|khong) (?:neu|cung cap|cho biet|noi)\b"
)
# Only an author has a user who did not say something.
NOT_GIVEN = re.compile(
    r"\b(?:yeu cau )?(?:cua )?nguoi dung (?:chua|khong) (?:neu|cung cap|cho biet|noi)\b"
)
# "(Cần điền)", "Cần kiểm tra và xác nhận", "Chưa cập nhật số liệu": nothing but the wish to
# fill in. "Chưa cập nhật giá nguyên liệu" names its own matter and stays.
BARE = re.compile(
    rf"^\W*(?:can|chua)(?: duoc| phai)? {VERB}"
    rf"(?:[ ,/]+(?:va|roi|hoac|lai|them|sau|cu the|{VERB}|{INFORMATION})\b)*\W*$"
)
PLAIN_TITLE = re.compile(
    r"\W*(?:(?:thong tin|noi dung|gia tri|chi tiet|mo ta|cu the)(?: (?:chi tiet|cu the))?)?\W*"
)
NAMES_GAP = re.compile(rf"\b(?:dien|{INFORMATION})\b")
STATE = re.compile(
    r"\b(?:tinh trang|trang thai|ket qua|tien do|cong viec|viec|hanh dong|bien phap|noi dung)\b"
)
# "Cần kiểm tra với Ban quản lý" and "cần xác nhận của công an" speak to the reader.
# So does a step: "Chưa xác minh thông tin thì gọi lại khách".
READER = re.compile(r"\bvoi\b|\bxac nhan cua\b|\bthi\b")
SHORT = 9
LABEL = re.compile(
    r"^(?P<label>[-–•*]?\s*[^:\n]{2,45}):[ \t]+(?P<value>[^\n]+)$", re.MULTILINE
)
# "Lưu ý: Cần kiểm tra ngày hết hạn" and "Bước 2: ..." are advice, not a fact to fill in.
FACT_LABEL = re.compile(
    r"^\W*(?:thoi gian|ngay|gio|dia diem|dia chi|noi|ten|so|chi phi|kinh phi|gia|muc(?! do)|nguoi|"
    r"ly do|don vi|email|dien thoai|hotline|lien he|phi|website|chuc vu|nguyen nhan)\b"
)
HOW_TO_WRITE = re.compile(
    r"\s*\([^()\n]*(?:nếu (?:không|chưa) có (?:thông tin|kết quả|số liệu)|nêu rõ (?:lý do|nội dung)|"
    r"mô tả (?:ngắn gọn|cụ thể|chi tiết)|ghi chung chung|thì (?:bỏ qua|ghi)|"
    r"người (?:dùng|soạn|viết) (?:có thể|cần|nên|tự|hãy|vui lòng)|"
    r"cần (?:được )?(?:xác định|xác nhận|kiểm tra|điền|bổ sung)(?: cụ thể| lại| thêm| sau)?(?=\))|"
    r"cần (?:kiểm tra|điền|bổ sung|xác nhận) (?:lại )?(?:số|ngày|giờ|tên|địa chỉ|email|thông tin))[^()\n]*\)",
    re.IGNORECASE,
)
ASKS_TO_CHECK = re.compile(r"\bkiem tra\b|\bchecklist\b|\bra soat\b")
SLOT_NAME = re.compile(
    r"[,;:]?\s*(?:cần (?:được )?(?:kiểm tra|điền|bổ sung|xác nhận|xác định)(?: cụ thể)?|"
    r"để trống)\s*$",
    re.IGNORECASE,
)


def is_author_phrase(text, words=SHORT):
    """True for a few words that only say a piece of information is still to be found."""
    plain = fold(text)
    return (
        0 < len(re.findall(r"\w+", plain)) <= words
        and bool(AUTHOR.search(plain))
        and not READER.search(plain)
    )


def _slot(match, text):
    """An open place for a bracket; alone on its line it keeps its name as the label."""
    if not is_place(match[0], text[: match.start()]):
        return match[0]
    start, end = match.span()
    alone = text[:start].rpartition("\n")[2].strip(" -–•") == "" and (
        text[end:].partition("\n")[0].strip() == ""
    )
    name = SLOT_NAME.sub("", match[0][1:-1]).strip()
    if alone and 2 <= len(name) <= 40 and name[0].isupper():
        return f"{name}: {OPEN}"
    return OPEN


OPEN_WORDS = re.compile(rf"\b(?:can|chua)(?: duoc| phai)? {VERB}\b")


def is_said(text, request):
    """True when the user's own message says it: "chưa xác định nguyên nhân" is then a fact."""
    found = OPEN_WORDS.search(fold(text))
    return bool(found) and found[0] in fold(request)


def table_cells(blocks):
    """The words of every table cell; ``without_author_cells`` judges them by their column."""
    cells = set()
    for block in blocks:
        if type(block) is not dict or type(block.get("rows")) is not list:
            continue
        for row in block["rows"]:
            for cell in row if type(row) is list else ():
                value = cell.get("value") if type(cell) is dict else cell
                if type(value) is str:
                    cells.add(value)
    return cells


def without_author_words(text, request, cells=()):
    """``text`` with open places where the planner wrote a note to the author.

    ``cells`` are the table cells of the file: "Chưa xác nhận" is a state in many of them.
    """
    is_cell = text in cells
    if "[" not in request:
        text = SLOT.sub(lambda match: _slot(match, text), text)
    text = CODE_WORD.sub(lambda m: m[0] if m[0] in request else OPEN, text)
    if not ISO_DATE.search(request) and not re.search(
        r"\b(?:dinh dang|cu phap|format)\b", fold(text)
    ):
        text = ISO_DATE.sub(lambda m: f"{int(m[3])}/{int(m[2])}/{m[1]}", text)

    def labelled(match):
        if is_said(match["value"], request):
            return match[0]
        value, label = fold(match["value"]), fold(match["label"])
        fact = FACT_LABEL.search(label)
        # "Trang chủ: Chưa cập nhật" is a state; "Giáo viên: Cần điền" is a gap.
        gap = BARE.match(value) and not re.match(r"\W*chua\b", value)
        if (gap and not STATE.search(label)) or (
            fact and (BARE.match(value) or is_author_phrase(match["value"], 16))
        ):
            return f"{match['label']}: {OPEN}"
        return match[0]

    text = LABEL.sub(labelled, text)
    # A free line such as "Cần xác định mục tiêu cụ thể" is advice or a finding, not a gap.
    plain = fold(text)
    if (BARE.match(plain) and not is_cell) or (
        is_author_phrase(text) and NOT_GIVEN.search(plain)
    ):
        return text if is_said(text, request) else OPEN
    return HOW_TO_WRITE.sub("", text)


def without_author_cells(blocks, request):
    """Tables whose cells say only what is still to be checked: open, or empty in a remark."""
    if ASKS_TO_CHECK.search(fold(request)):
        return blocks

    def cleaned(cell, title, first=""):
        if type(cell) is dict and type(cell.get("value")) is str:
            return {**cell, "value": cleaned(cell["value"], title, first)}
        if type(cell) is not str:
            return cell
        if cell not in request and (CODE_WORD.fullmatch(cell.strip())):
            return OPEN
        if is_said(cell, request):
            return cell
        # "Địa điểm | Chưa xác định" is a list of facts; "Sổ sách | Lan | Chưa cập nhật" is not.
        fact = FACT_LABEL.search(fold(title)) or (
            PLAIN_TITLE.fullmatch(fold(title)) and FACT_LABEL.search(fold(str(first)))
        )
        # "Chưa kiểm tra" is a state under most titles, so only a column of facts, "Cần điền"
        # and "Chưa cập nhật số liệu" are gaps.
        bare = (
            BARE.match(fold(cell))
            and not STATE.search(fold(f"{title} {first}"))
            and (fact or NAMES_GAP.search(fold(cell)))
        )
        phrase = is_author_phrase(cell) and (fact or NOT_GIVEN.search(fold(cell)))
        if not bare and not phrase:
            return cell
        return "" if re.search(r"\b(?:ghi chu|luu y)\b", fold(title)) else OPEN

    def title_of(block, column):
        header = block.get("header") or []
        title = header[column] if column < len(header) else ""
        return str(title.get("value") if type(title) is dict else title)

    return [
        {
            **block,
            "rows": [
                [
                    cleaned(cell, title_of(block, column), row[0] if column else "")
                    for column, cell in enumerate(row)
                ]
                for row in block.get("rows") or []
            ],
        }
        if block.get("type") == "table"
        else block
        for block in blocks
    ]


CLOSING = re.compile(r"^(?:tran trong|kinh thu|than ai|than men|kinh chao)\b")
DOTS_ONLY = re.compile(r"^[\s….]+$")


def without_leftovers(blocks, outline=""):
    """The blocks without an outline repeated behind the signature and without rows of dots.

    A letter of 2026-12-27 went on below "Trân trọng" with the list "Lời cảm ơn chân thành,
    Tóm tắt thành tựu chung, Lời chúc năm mới": the plan it had been written from.
    """
    outline, kept, closed = fold(outline), [], False
    for block in blocks:
        kind = block.get("type")
        if (
            closed
            and kind == "list"
            and outline
            and all(
                type(item) is str and fold(item).strip(" .:") in outline
                for item in block.get("items") or [""]
            )
        ):
            continue
        if kind == "paragraph":
            text = block.get("text", "")
            closed = closed or bool(CLOSING.search(fold(text)))
            if (
                DOTS_ONLY.match(text)
                and kept
                and kept[-1].get("type") == "paragraph"
                and DOTS_ONLY.match(kept[-1]["text"])
            ):
                continue
        kept.append(block)
    return kept
