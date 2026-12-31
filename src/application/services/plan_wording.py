"""Wording a file plan must not hold: notes to the user and deadlines nobody gave (ADR-203 §32).

Live 2026-12-26 a notice said "(Người dùng cần điền ngày cụ thể)" next to its open date, and two
notices asked for opinions "trước 17 giờ" although the user gave no such time. The host drops
the note, writes dots for the deadline of a notice, and names the deadline of any other file.

Pure functions: no store, no logging, no I/O.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, timedelta
from functools import lru_cache

from src.application.services.file_claim_guard import fold
from src.application.services.plan_shape import is_place
from src.application.services.source_check import folded, name_spans
from src.application.services.source_words import SOURCES, source_fold
from src.application.services.stated_details import (
    DAYS,
    dates,
    money,
    same_time,
    times,
    weekdays,
)
from src.application.services.vietnamese_money import amounts

# A table for the author names itself so: "Nội dung cần kiểm tra", "Thông tin cần bổ sung".
TO_DO_TITLE = re.compile(
    r"\bcan (?:duoc )?(?:kiem tra|bo sung|dien|xac nhan|xac minh|cap nhat)\b"
)
TO_DO_CELL = re.compile(
    r"^can (?:duoc )?(?:kiem tra|bo sung|dien|xac nhan|xac minh|cap nhat)\b(?!.*\bvoi\b)"
)
MONEY_UNIT = re.compile(r"\d ?(?:đ|đồng|vnđ|vnd|nghìn|ngàn|triệu)(?!\w)", re.IGNORECASE)
OPEN = re.compile(r"…|\.{3}|_{3}|\[[^\[\]\n]{2,40}\]")


def without_repeated_lines(lines, source):
    """The lines without those written before in the same list, unless the user wrote it twice.

    Seven lines of the plan of a birthday stood twice in one list (2026-12-30). A dotted line
    and a line of one or two words may come back.
    """
    kept, seen, said = [], set(), fold(source)
    for line in lines:
        words = re.findall(r"\w+", fold(line)) if isinstance(line, str) else []
        key = " ".join(words)
        if len(words) > 2 and key in seen and said.count(fold(line).strip(" .;")) < 2:
            continue
        seen.add(key)
        kept.append(line)
    return kept


ASIDE = re.compile(r"[ \t]*\((?P<note>[^()\n]{4,160})\)")
FILL = r"\b(?:dien|bo sung|cap nhat|chinh sua|thay|xac nhan|kiem tra)\b"
# "(Người dùng cần điền ngày cụ thể)" speaks to the author, never to the reader of the file.
TO_AUTHOR = re.compile(rf"^(?:nguoi (?:dung|soan(?: thao)?)|user)\b.*{FILL}")
# "(bạn cần điền đủ 12 số)" may guide the reader of a form, so these need one more cue.
MAYBE_AUTHOR = re.compile(
    rf"^(?:ban|can|vui long|hay|se)\b.*{FILL}.*"
    r"\b(?:cu the|sau|truoc khi|cho trong|vao day|cho nay|thuc te)\b"
)
# "(cụ thể ngày tháng cần xác nhận lại)": the planner is not sure of its own detail.
DETAIL = (
    r"\b(?:ngay|gio|thoi gian|dia diem|dia chi|so dien thoai|so tai khoan|thong tin)\b"
)
CHECK = r"\bcan (?:duoc )?(?:kiem tra|xac nhan|xac minh|doi chieu)\b"
UNSURE = re.compile(
    rf"^(?:hoac )?(?:cu the )?{DETAIL}.{{0,40}}?"
    rf"(?:{CHECK}|\bcan (?:duoc )?(?:dien|bo sung)\b)(?!.*\bvoi\b)"
)
# "ngày tháng cụ thể cần được kiểm tra lại để đảm bảo chính xác trước khi gửi thông báo".
UNSURE_SENTENCE = re.compile(
    rf"{DETAIL}.{{0,60}}?{CHECK} lai\b(?=.*(?:\bchinh xac\b|"
    r"\btruoc khi (?:gui|phat hanh|ban hanh|in|thong bao)\b))"
)
# "vì dữ liệu này chưa được cung cấp trong yêu cầu": only the author knows the request.
NOT_IN_REQUEST = re.compile(
    r"\b(?:chua|khong) (?:duoc |co )?(?:cung cap|neu|de cap|ghi ro|co)\b.{0,20}"
    r"\b(?:trong|o) (?:noi dung )?yeu cau(?=\W*$|[.,;)]| (?:va|nen|cua (?:ban|nguoi dung))\b)"
    r"|^(?!.*\b(?:khi|se|phai|bi|neu nguoi)\b).*\bnguoi dung chua (?:cung cap|neu)\b"
)
# "Các thông tin về số điện thoại trong bảng dưới đây cần được kiểm tra ... trước khi in ấn".
UNSURE_PLACE = re.compile(
    rf"{DETAIL}.{{0,60}}?\b(?:trong|o) (?:cac )?(?:bang|van ban|thong bao|tai lieu|tep|file)\b"
    rf".{{0,30}}?{CHECK}(?=.*\btruoc khi (?:gui|phat hanh|ban hanh|in|su dung)\b)"
)
# A whole table cell: "Cần kiểm tra số điện thoại cụ thể của Ban Quản lý", "Cần kiểm tra tên đơn
# vị thi công", "Cần kiểm tra theo tiến độ thực tế".
UNSURE_CELL = re.compile(
    r"^can (?:kiem tra|bo sung|dien|xac nhan|cap nhat) (?:lai )?"
    rf"(?:{DETAIL}|\bten\b|theo (?:\w+ ){{0,3}}thuc te\b).{{0,60}}$"
)

LEAD = (
    r"(?<!\w)(?P<lead>(?:trước|chậm nhất|muộn nhất|"
    r"hạn (?:chót|cuối|nộp|góp ý|đăng ký|phản hồi|trả lời))"
    r"(?: ?:)?(?: (?:là|vào|lúc|đến|hết|khi))* )"
)
CLOCK = (
    r"(?:[01]?\d|2[0-3])(?: ?giờ(?: [0-5]\d(?![\d/])(?: phút)?)?|h(?:[0-5]\d)?(?!\w)"
    r"|:[0-5]\d(?!\d))(?: (?:sáng|trưa|chiều|tối|đêm)(?!\w| nay| mai))?"
)
DAY = (
    r"[0-3]?\d(?: tháng |[/-])(?:1[0-2]|0?[1-9])(?!\d)"
    r"(?:(?: năm |[/-])(?P<year>\d{4})(?!\d))?(?![/\d])"
)
BY_TIME = re.compile(
    rf"{LEAD}(?P<said>{CLOCK})(?! (?:làm việc|đồng hồ))", re.IGNORECASE
)
BY_DAY = re.compile(
    rf"{LEAD}(?P<between>(?:(?:{CLOCK}|…… giờ)[^.;\n\d]{{0,30}}?)?(?:ngày )?)(?P<said>{DAY})",
    re.IGNORECASE,
)
OPEN_DEADLINE = re.compile(
    r"(?<!\w)(?:trước|chậm nhất|muộn nhất|hạn)(?: [^\W\d_]+| ?:){0,4} (?:…… giờ|……/……)",
    re.IGNORECASE,
)
# A date this close before today is a deadline worked out wrong, not a fact about the past.
RECENT = timedelta(days=366)
# "báo trước 5 giờ" is a length unless a day follows.
NOTICE_LENGTH = re.compile(r"\bbáo $", re.IGNORECASE)
ON_A_DAY = re.compile(r",? (?:cùng ngày|ngày|thứ|chủ nhật|hôm)\b", re.IGNORECASE)
# The user asks for a deadline counted from something else: "có mặt trước 15 phút".
COUNTED = re.compile(
    r"\b(?:\d+|mot|hai|ba|nua) ?(?:phut|tieng|gio|ngay|tuan|h|p)\b.{0,12}\btruoc\b"
    r"|\btruoc\b.{0,20}\b(?:\d+|mot|hai|ba|nua) ?(?:phut|tieng|ngay|tuan)\b"
)
# A day said without its date: the planner works the date out.
RELATIVE = re.compile(
    r"\b(?:ngay mai|ngay kia|ngay mot|hom nay|hom sau|cuoi (?:tuan|thang|nam)|"
    r"dau (?:tuan|thang|nam)|(?:tuan|thang) (?:nay|sau|toi)|trong vong|\d+ ngay)\b"
)
NOTICE = re.compile(r"\b(?:thong bao|giay moi|thu moi|cong van|thu ngo)\b")
# These files are made of times the planner is asked to propose.
SCHEDULE = re.compile(
    r"\b(?:noi quy|quy dinh|quy che|quy trinh|ke hoach|(?<!du )(?<!thanh )lich(?! su\b)|chuong trinh|tien do|lo trinh|"
    r"thoi gian bieu|thoi khoa bieu)\b"
)

# "(cần xác nhận ngày chính xác)", "(cần kiểm tra danh sách chi tiết)": what is written before
# it is not sure. "(cần xác nhận của công an phường)" tells the reader what to bring.
AUTHOR_DAY = re.compile(
    r"^can (?:duoc )?(?:kiem tra|xac nhan|xac minh) (?:lai )?(?:ngay|gio|thoi gian)\b"
    r"(?!.*\bvoi\b)[^,;]{0,40}$"
)
AUTHOR_CHECK = re.compile(
    r"^can (?:duoc )?(?:kiem tra|xac nhan|xac minh|bo sung|cap nhat)\b(?!.*\bvoi\b)"
    r"[^,;]{0,60}\b(?:chinh xac|cu the|chi tiet)$"
    r"|^can (?:duoc )?(?:kiem tra|xac nhan|xac minh) (?:lai )?"
    r"(?:dia diem|dia chi|so dien thoai|danh sach)\b(?!.*\bvoi\b)[^,;]{0,40}$"
)
FIGURE_END = re.compile(r"(?:\d|%|\dđ| đồng)$")


def without_asides(text, request):
    """``text`` without a bracketed note that asks its author to fill something in.

    Dots take the note's place when nothing else in the text shows the open place. A user who
    writes about "người dùng" may want such a sentence, so then nothing is dropped. A note to
    check a figure stays behind it: it is the only sign that the figure is a guess.
    """
    if re.search(r"\bnguoi (?:dung|soan)\b", fold(request)):
        return text

    asked = re.search(CHECK, fold(request))

    def drop(match):
        note = re.sub(r"^(?:luu y|ghi chu|chu y)\W*", "", fold(match["note"]))
        unsure = not asked and (
            AUTHOR_DAY.search(note)
            or AUTHOR_CHECK.search(note)
            and not FIGURE_END.search(text[: match.start()].rstrip())
        )
        if not unsure and not any(
            pattern.search(note) for pattern in (TO_AUTHOR, MAYBE_AUTHOR, UNSURE)
        ):
            return match[0]
        rest = text[: match.start()] + text[match.end() :]
        return "" if OPEN.search(rest) else " ……"

    shown = ASIDE.sub(drop, text)
    # "*(Lưu ý: ... cần được điền vào đây).*" leaves only its marks.
    return shown if shown == text or re.search(r"\w", shown) else "………………"


# "Người dùng cần điền các thông tin này dựa trên chương trình thực tế" ended 3 of 17 files
# (measured 2026-12-27). A rule may tell users of a room what to do, so it needs a cue.
TELLS_AUTHOR = re.compile(
    # "Lưu ý: Tất cả các con số cụ thể ... đều cần được điền chính xác từ sổ sách" ended a
    # report, and "Lưu ý rằng các chi tiết cụ thể ... cần được điền thêm" opened a plan.
    r"^luu y\b.{0,160}\bcan (?:duoc |phai )?(?:dien|bo sung|cap nhat|nhap)\b"
    r"|^(?:tat ca )?(?:cac |nhung )(?:con so|so lieu|chi tiet)\b.{0,160}\bcan (?:duoc |phai )?"
    r"(?:dien|bo sung|nhap)\b|"
    rf"^(?:luu y:? ?)?(?:rang )?(?:nguoi (?:dung|soan)|vui long|hay|ban)(?: (?:can|vui long|nen|hay))?\b"
    rf".{{0,40}}{FILL}.*\b(?:(?:cac )?thong tin (?:nay|tren|con thieu|con trong)|"
    r"(?:muc|o|cho|dong|phan) (?:con )?trong|bang tren|(?:tep|tai lieu|ke hoach|mau) nay)\b"
    r"|\bnguoi (?:dung|soan) (?:can|vui long|nen) (?:dien|bo sung|nhap)\b"
    r"|\bcan (?:duoc )?(?:kiem tra va )?(?:dien|bo sung)\b.{0,20}\b(?:vao|o) (?:cac )?"
    r"(?:phan|muc|o|cho|dong) (?:trong|tuong ung|con trong)\b"
    r"|\bcan (?:duoc )?(?:kiem tra|xac minh|xac nhan)\b.*\btruoc khi (?:dua vao|hoan thien) "
    r"(?:bao cao|tai lieu|van ban|ke hoach)\b"
    r"|\b(?:bang|muc|phan) tren (?:deu |dang )?(?:de trong|con trong|chua duoc xac dinh)\b"
    # "Phần này cần được cập nhật với các con số thực tế", "Các ô trống trong bảng trên cần
    # được điền đầy đủ", "Hãy điền đầy đủ thông tin vào các phần ……".
    r"|^(?:luu y:? ?|chu thich:? ?)?(?:cac |nhung )?(?:o|cho|dong|muc|phan|gia tri|con so|so lieu)"
    r"(?: (?:trong|nay|tren|cu the|con trong|du kien))+\b.{0,30}\bcan (?:duoc |phai )?"
    r"(?:dien|bo sung|cap nhat|kiem tra|nhap|thay)\b"
    # "Các thông tin về họ tên và chữ ký cần được điền đầy đủ khi hoàn thiện văn bản".
    r"|^(?:luu y:? ?|chu thich:? ?)?(?:cac |nhung )?thong tin\b.{0,80}\bcan (?:duoc |phai )?"
    r"(?:dien|bo sung|cap nhat)\b.*\b(?:van ban|tai lieu|tep|truoc khi|hoan thien)\b"
    r"|^(?:luu y:? ?|chu thich:? ?)?(?:hay|vui long|can) dien (?:day du )?(?:cac )?thong tin\b"
    r".{0,20}\b(?:vao|o) cac (?:phan|muc|o|cho|dong)\b"
    # "Các con số trên được tính toán dựa trên dữ liệu cung cấp trong yêu cầu. Vui lòng kiểm tra
    # lại số liệu thực tế trước khi in ấn và phát hành chính thức."
    r"|^(?:luu y:? ?)?(?:cac )?(?:con so|so lieu|du lieu|thong tin)\b.*"
    r"\b(?:cung cap|neu|dua ra) trong yeu cau\b"
    r"(?=\W*$|[.,;)]| cua (?:ban|nguoi dung)\b)"
    r"|^(?:luu y:? ?)?vui long kiem tra lai (?:cac )?(?:so lieu|du lieu|con so)\b.{0,60}\btruoc khi (?:in an|phat hanh|ban hanh)\b"
)


# These tell their reader to fill things in: that is what they are for.
GUIDE = re.compile(
    r"\b(?:huong dan|quy trinh|cach (?:dung|lam|dien|nhap|su dung)|bieu mau|so tay|noi quy|"
    r"quy (?:dinh|che)|phan mem|ung dung|dao tao|tap huan|cac buoc)\b"
)


# "[Năm Hiện Tại]" stood on the cover of a yearly report, and the harness knows the year.
THIS_YEAR = re.compile(
    r"\[\s*(năm )?(?:hiện tại|hiện hành|nay|này)\s*\]", re.IGNORECASE
)


# "Năm [Năm]" does not say which one: the place stays open, without the brackets.
OPEN_YEAR = re.compile(r"\b(năm)\s*\[\s*năm[^\]\d]{0,20}\]", re.IGNORECASE)


def with_this_year(text, today):
    """``text`` with the current year where the planner left a place for it."""

    def year(match):
        said = re.search(r"\bnăm\s*$", match.string[: match.start()], re.IGNORECASE)
        if not match[1] and not said:
            return match[0]
        return str(today.year) if said else f"năm {today.year}"

    return OPEN_YEAR.sub(r"\1 ……", THIS_YEAR.sub(year, text))


# "Lưu ý: Các thông tin về giá cả, tỷ giá ... cần được cập nhật từ nguồn dữ liệu chính thức"
# stood in the steps for taking goods into a store, which give no price.
LIVE_FIGURES = re.compile(
    r"^luu y\b.*\bcan (?:duoc )?(?:cap nhat|kiem tra|lay) (?:lai )?(?:tu|theo) (?:cac )?"
    r"nguon (?:du lieu |thong tin )?chinh (?:thuc|thong)\b"
)


# "Vì yêu cầu bảo mật ..., các chi tiết như địa chỉ cụ thể ... không được đưa vào văn bản này."
LEFT_OUT = re.compile(
    r"\b(?:chi tiet|thong tin|dia chi|so dien thoai)\b.*\b(?:khong|chua) duoc "
    r"(?:dua|ghi|neu|the hien) (?:vao |trong |o )(?:van ban|tai lieu|tep|file|ban) nay\b"
)


def without_doubts(text, request):
    """``text`` without the sentences that say a detail of the file must be checked again.

    Live 2026-12-26 a notice told the residents that its date "cần được kiểm tra lại ... trước
    khi gửi thông báo chính thức". Empty when the text holds nothing else.
    """
    if re.search(CHECK, fold(request)) or NOT_IN_REQUEST.search(fold(request)):
        return text
    if UNSURE_CELL.search(fold(text.strip())):
        return "………………"
    parts = re.split(r"(?<=[.!?])([ \t]+|\n+)", text)
    patterns = [
        UNSURE_SENTENCE,
        UNSURE_PLACE,
        NOT_IN_REQUEST,
        LIVE_FIGURES,
        LEFT_OUT,
    ]
    if not GUIDE.search(fold(request)):
        patterns.append(TELLS_AUTHOR)
    kept = [
        part + gap
        for part, gap in zip(parts[::2], [*parts[1::2], ""], strict=True)
        if not any(pattern.search(fold(part)) for pattern in patterns)
    ]
    return text if len(kept) == len(parts[::2]) else "".join(kept).strip()


TO_CHECK = r"cần (?:được )?(?:kiểm tra|bổ sung|điền|cập nhật|xác nhận|xác minh)[^()\[\]\n]{0,60}"
CHECK_SLOT = re.compile(rf"\[{TO_CHECK}\]", re.IGNORECASE)
CHECK_ASIDE = re.compile(rf"[ \t]*\({TO_CHECK}\)", re.IGNORECASE)
CHECK_LINE = re.compile(
    rf"^(?P<head>[^:\d\n]{{2,60}}?)[ \t]*\({TO_CHECK}\)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)


def without_check_marks(text, request):
    """``text`` with dots for "[Cần kiểm tra]", and without "(cần kiểm tra)" after a name.

    Live 2026-12-27 two notices for print had such marks in place of telephone numbers. A mark
    behind a figure stays: it is the only sign that the figure is a guess.
    """
    if re.search(CHECK, fold(request)):
        return text

    def fill(match):
        before = match.string[: match.start()].rstrip()
        return match[0] if FIGURE_END.search(before) else "………………"

    def end(match):
        head = match["head"]
        return f"{head}: ………………" if re.match(rf"\W*{DETAIL}", fold(head)) else head

    return CHECK_LINE.sub(end, CHECK_SLOT.sub(fill, text))


def without_marked_titles(blocks, request):
    """The blocks with no "(cần kiểm tra)" in a heading or a column title."""
    if re.search(CHECK, fold(request)):
        return blocks

    def clean(title):
        if type(title) is dict and type(title.get("value")) is str:
            return {**title, "value": clean(title["value"])}
        return (CHECK_ASIDE.sub("", title) or title) if type(title) is str else title

    return [
        {**block, "text": clean(block.get("text"))}
        if block.get("type") == "heading"
        else {**block, "header": [clean(title) for title in block["header"]]}
        if block.get("type") == "table" and block.get("header")
        else block
        for block in blocks
    ]


def without_author_blocks(blocks, request):
    """The blocks without a paragraph of doubts and without a table of things left to do.

    Live 2026-12-26 a notice ended with a table "Nội dung cần kiểm tra", each row marked "Cần
    xác nhận lại" or "Cần điền vào". The heading that introduces such a table goes with it.
    A table that does not call itself one stays: the risk table of a fire safety plan, with
    "Cần kiểm tra số lượng bình chữa cháy" in its remarks, was lost with its whole section.
    """
    if re.search(r"\bkiem tra\b|\bchecklist\b|\bcan (?:bo sung|dien)\b", fold(request)):
        return blocks
    kept = []
    for block in blocks:
        if block.get("type") == "paragraph":
            if not without_doubts(block["text"], request):
                continue
        elif block.get("type") == "table":
            last = [
                fold(cell["value"] if type(cell) is dict else cell)
                for row in block.get("rows") or []
                for cell in row[-1:]
                if type(cell) is str
                or (type(cell) is dict and type(cell.get("value")) is str)
            ]
            heading = kept[-1] if kept and kept[-1].get("type") == "heading" else {}
            names = [heading.get("text", ""), *(block.get("header") or [])]
            marked = sum(bool(TO_DO_CELL.search(cell)) for cell in last)
            if marked * 2 > len(last) and any(
                TO_DO_TITLE.search(fold(str(name))) for name in names
            ):
                if heading:
                    kept.pop()
                continue
        kept.append(block)
    return kept or blocks


BOLD_MARK = re.compile(r"\*\*(?=\S)([^*\n]+?)(?<=\S)\*\*")
RULE_LINE = re.compile(r"\n[ \t]*(?:-{3,}|\*{3,}|_{3,})[ \t]*(?=\n)")


def without_markdown(text, request):
    """Word text without Markdown's "**" and "---", which a Word file shows as they are."""
    if "**" in request or "---" in request:
        return text
    return re.sub(r"\n{3,}", "\n\n", RULE_LINE.sub("", BOLD_MARK.sub(r"\1", text)))


# "0901.234.567", and "0909.xxx.xxx" of a planner that has no number.
DIGITS = r"\+?\d(?:[ .-]?[\dx]){5,18}(?![\dx])"
# A number people pay to or call: a wrong one does harm, so it is never left invented.
CONTACT_NUMBER = re.compile(
    r"(?P<head>(?<!\w)(?:số tài khoản|số tk|stk|tài khoản số|tài khoản|số điện thoại|"
    r"điện thoại|sđt|đt|hotline|zalo)(?:[ \t]*:|[ \t]+(?:là|số))?[ \t]*)"
    rf"(?P<number>{DIGITS})",
    re.IGNORECASE,
)


# "số điện thoại tổng đài: 0909.567.890"; "phí điện thoại mỗi tháng: 500.000" is money.
CALL_NUMBER = re.compile(
    r"(?P<head>(?<!\w)(?:điện thoại|sđt|hotline|zalo)(?:[ \t]+[^\W\d_]+){1,5}[ \t]*:?[ \t]*)"
    rf"(?P<number>(?=0|\+|1[89]00){DIGITS})",
    re.IGNORECASE,
)


def is_known_number(number, source):
    """True when a source gives this number, however it is spaced."""
    if "x" in number.lower():
        return number in source
    known = re.sub(r"(?<=\d)[ .-](?=\d)", "", source)
    digits = re.sub(r"\D", "", number)
    # "+84 912345678" is "0912345678".
    home = "0" + digits[2:] if number.startswith("+84") else digits
    return digits in known or home in known or f"+84{digits[1:]}" in known


def without_invented_contact(text, source):
    """``text`` with dots for an account or telephone number that no source gives.

    Live 2026-12-26 a notice of a fee told people to pay into account "123456789012".
    """

    def mend(match):
        known = is_known_number(match["number"], source)
        return match[0] if known else f"{match['head']}………………"

    return CALL_NUMBER.sub(mend, CONTACT_NUMBER.sub(mend, text))


# What a deck says to reach a place: a label and its value.
CONTACT_LABEL = re.compile(
    r"^(?P<head>\W*(?:địa chỉ|website|trang web|e-?mail|facebook|fanpage|instagram|zalo|tiktok|"
    r"hotline|điện thoại|số điện thoại|sđt|giờ mở cửa|giờ hoạt động|giờ làm việc)"
    # "Giờ mở cửa 7:00-22:00" has no colon after its label but one inside its value.
    r"(?:[^:\d\n]{0,30}:\s*|[^:\d\n]{0,30}[ \t]+(?=\d)|[^:\n]{0,30}:\s*))"
    r"(?P<said>[^\n]*[^\W_][^\n]*)$",
    re.IGNORECASE | re.MULTILINE,
)
# "Liên hệ: 0909.xxx.xxx", but not "Liên hệ: Ban quản lý tổ dân phố".
REACH_LABEL = re.compile(
    r"^(?P<head>\W*liên hệ[^:\n]{0,30}:\s*)(?P<said>[^\n]*[\d@][^\n]*)$",
    re.IGNORECASE | re.MULTILINE,
)
ONLINE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+|(?:https?://|www\.)[^\s,;)]+")
# Words of an address that show nothing about whose it is.
ADDRESS_WORDS = frozenset(
    "so duong pho quan phuong xa huyen tinh thanh tp hcm www com vn http https cua va tu "
    "den hang ngay sang toi chieu".split()
)
BLANK = "……"
# "[Điền số tiền]", "…… (Nhập địa chỉ của quán)": a form of its own in every plan.
SLOT = re.compile(r"\[[^\[\]\n]{2,80}\]")
# "Giải thưởng (cần kiểm tra)", "Hotline liên hệ cần điền số điện thoại".
OPEN_ASIDE = re.compile(
    r":?[ \t]*\(cần (?:được )?(?:kiểm tra|bổ sung|điền|xác minh|xác nhận|cập nhật)[^()\n]{0,60}\)",
    re.IGNORECASE,
)
OPEN_TAIL = re.compile(
    r"^(?P<head>[^:\n]{2,60}?)(?::[ \t]*|[ \t]+)cần (?:được )?(?:điền|xác minh)\b[^\n]*$",
    re.IGNORECASE | re.MULTILINE,
)
SLOT_ASIDE = re.compile(r"(…{2,}|\.{4,})[ \t]*\([^()\n]{2,120}\)")


@lru_cache(maxsize=SOURCES)
def _source_words(source):
    """Every word a source has."""
    return frozenset(re.findall(r"\w+", source_fold(source)))


def with_open_contacts(text, source):
    """``text`` with dots for a contact detail no source gives, and for a "[slot]".

    Live 2026-12-26 a deck about a café the user had only named "sáng tạo" gave an address, a
    telephone number, a web page and opening hours, all made up.
    """
    words = _source_words(source)

    def mend(match):
        said = [
            word
            for word in re.findall(r"\w+", fold(match["said"]))
            if word not in ADDRESS_WORDS
        ]
        given = 2 * sum(word in words for word in said) >= len(said)
        return match[0] if said and given else f"{match['head']}{BLANK}"

    text = SLOT.sub(
        lambda m: BLANK if m[0] not in source and is_place(m[0]) else m[0], text
    )
    if not re.search(CHECK, source_fold(source)):
        text = OPEN_ASIDE.sub(f": {BLANK}", text)
        text = OPEN_TAIL.sub(rf"\g<head>: {BLANK}", text)
    text = CONTACT_LABEL.sub(mend, SLOT_ASIDE.sub(r"\1", text))
    text = REACH_LABEL.sub(mend, text)
    return ONLINE.sub(lambda match: match[0] if match[0] in source else BLANK, text)


EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def without_invented_email(text, source):
    """``text`` with dots for an e-mail address that no source gives.

    A development run of 2026-12-27 told residents to write to "banquanly@khuopho.edu.vn". An
    address of the domains kept for examples stays.
    """
    known = source.casefold()

    def mend(match):
        address = match[0].casefold()
        example = re.search(r"[@.]example(?:\.\w+)?$", address)
        return match[0] if example or address in known else "………………"

    return EMAIL.sub(mend, text)


# "1900 124" on a slide was no line at all (measured 2026-12-29), so short ones count too.
# A line of nine to eleven digits that starts like a Vietnamese one, or a 1800 or 1900 line.
PHONE = re.compile(
    r"(?<![\w.,/+-])(?:(?:\+84|\(?0\d{1,3}\)?)(?:[ .-]?\d){6,9}|1[89]00(?![ .-]?(?:19|20)\d\d(?!\d))(?:[ .-]?\d){3,6})(?![\w/]|[.,]\d)"
)


@lru_cache(maxsize=SOURCES)
def _source_phones(source):
    """The telephone numbers of a source, digits only."""
    return frozenset(re.sub(r"\D", "", found) for found in PHONE.findall(source))


def without_invented_phone(text, source):
    """``text`` with dots for a telephone number that no source gives."""
    known = _source_phones(source)

    def mend(match):
        number = re.sub(r"\D", "", match[0])
        return match[0] if number in known else BLANK

    return PHONE.sub(mend, text)


FIGURE = re.compile(
    r"(?<![\w.,/:])(?P<number>\d(?:[\d.,]*\d)?) ?(?:%|(?:hộ(?: dân| gia đình)?|nhân khẩu|người|cư dân|"
    r"khách(?: hàng)?|thành viên|vụ(?: án| việc)?|căn(?: hộ)?|buổi|giải(?: thưởng)?|chi nhánh|"
    r"dự án|năm kinh nghiệm)(?!\w))",
    re.IGNORECASE,
)


# A report or an introduction says what is so; rules and plans say what should be.
FACTUAL = re.compile(
    r"\b(?:bao cao|gioi thieu|tong ket|so ket|thanh tich|ho so nang luc)\b"
)


def states_facts(request):
    """True for a report or an introduction, whose figures its reader takes as facts."""
    return bool(FACTUAL.search(fold(request))) and not names_made_up_people(request)


def invented_figures(texts, source):
    """Percentages and counts of a file that no source gives, each once.

    Live 2026-12-26 a deck on a residents' group said "Giảm 30% tỷ lệ vi phạm" and "Hỗ trợ 15
    hộ gia đình khó khăn", and the answer repeated both as facts.
    """
    known = set(re.findall(r"\d+(?:[.,]\d+)*", source))
    return list(
        dict.fromkeys(
            match[0]
            for text in texts
            for match in FIGURE.finditer(text)
            if match["number"].rstrip(".,") not in known
        )
    )


# A residents' group, a village or a block has no people's committee: only a commune, a ward
# or a province has one.
COMMITTEE = (
    r"(?:đảng ủy|đảng uỷ|hội đồng nhân dân|hđnd|ủy ban nhân dân|uỷ ban nhân dân|ubnd)"
)
NO_COMMITTEE = re.compile(
    rf"(?<!\w){COMMITTEE}(?:(?:,| và| -| –)? {COMMITTEE})* "
    r"(?P<unit>(?:tổ dân phố|khu phố|tổ dân cư|thôn|ấp|buôn|chung cư)(?!\w))",
    re.IGNORECASE,
)


def without_false_committee(text, request):
    """``text`` with the unit itself where it names a committee such a unit cannot have.

    Live 2026-12-26 a notice was issued by "Ủy ban nhân dân tổ dân phố". A user who wrote it
    that way keeps it.
    """
    if NO_COMMITTEE.search(request) or re.search(
        r"\b(?:uy ban nhan dan|ubnd) (?:to dan pho|khu pho|to dan cu|thon|ap|buon|chung cu)\b",
        source_fold(request),
    ):
        return text

    def unit(match):
        name = match["unit"]
        return name[0].upper() + name[1:] if match[0][0].isupper() else name

    return NO_COMMITTEE.sub(unit, text)


def is_notice(subject):
    """True for a notice, an invitation or a letter, whose deadline is a fact of the user."""
    words = fold(subject)
    return bool(NOTICE.search(words)) and not SCHEDULE.search(words)


def tells_when(subject):
    """True for a notice also when it holds a timetable, whose times the answer must own.

    A development run of 2026-12-27 asked for a notice "có bảng lịch từng tòa": the hours were
    left in it, as they should be, and the answer did not say that they were made up.
    """
    return bool(NOTICE.search(fold(subject)))


@lru_cache(maxsize=SOURCES)
def _source_times(source):
    """(says a count of days, says a day from today, times, dates, weekdays) of a source."""
    words = source_fold(source)
    # The user's unaccented line stays readable beside accented text: live 2026-12-26 "chu
    # nhat" was lost when read together with it, and the Sunday's date was called invented.
    lines = [source, *source.splitlines()]
    given = [time for line in lines for time in times(line)]
    days = [day for line in lines for day in dates(line)]
    named = frozenset(day for line in lines for day in weekdays(line))
    counted, relative = COUNTED.search(words), RELATIVE.search(words)
    return counted is not None, relative is not None, given, days, named


def _invented(source, today):
    """Return the two tests for a deadline's time and for its date."""
    counted, relative, given, days, named = _source_times(source)

    def by_time(match):
        before, after = match.string[: match.start()], match.string[match.end() :]
        if NOTICE_LENGTH.search(before) and not ON_A_DAY.match(after):
            return False
        shown = times(match["said"])
        return not counted and not any(
            same_time(one, time) for one in given for time in shown
        )

    def by_day(match):
        found = list(dates(match["said"]))
        if counted or relative or not found or found[0] in days:
            return False
        day, month = found[0]
        try:
            moment = date(int(match["year"] or today.year), month, day)
            if not match["year"] and moment < today:
                moment = date(today.year + 1, month, day)
        except ValueError:
            return False
        # An old date is a fact about the past: "xây trước ngày 15/10/1993". Live 2026-12-27
        # "liên hệ ... trước ngày 20/12/2026" was a Sunday too, but not the one the user meant.
        old = moment < today - RECENT and fold(match["lead"]).startswith("truoc")
        given = moment >= today and moment.weekday() + 2 in named
        return not old and not given

    return by_time, by_day


def open_deadlines(text, source, today):
    """``text`` with dots for each deadline that no source gives."""
    by_time, by_day = _invented(source, today)
    text = BY_TIME.sub(
        lambda m: f"{m['lead']}…… giờ" if by_time(m) else m[0],
        text,
    )
    return BY_DAY.sub(
        lambda m: (
            f"{m['lead']}{m['between']}……/……" + (f"/{m['year']}" if m["year"] else "")
            if by_day(m)
            else m[0]
        ),
        text,
    )


def invented_deadlines(texts, source, today):
    """The deadlines of a file that no source gives, each once."""
    by_time, by_day = _invented(source, today)
    found = {}
    for text in texts:
        for pattern, test in ((BY_TIME, by_time), (BY_DAY, by_day)):
            found |= {
                m[0].strip().lower(): None for m in pattern.finditer(text) if test(m)
            }
    return list(found)


EVENT_TIME = re.compile(rf"(?<![\d:/.,])(?P<said>{CLOCK})", re.IGNORECASE)
EVENT_DAY = re.compile(rf"(?<![\d/])(?P<lead>(?:ngày )?)(?P<said>{DAY})", re.IGNORECASE)
EVENT_LABEL = re.compile(r"^\W*(?:thoi gian|dia diem|ngay gio)\b[^:\n]{0,40}:\s*\S")
EVENT_LINES, EVENT_CHARS = 3, 200


def event_facts(texts, source, today):
    """When and where a notice says things happen, for the answer: (lines, made up).

    The answer reads the headings and tables of a file, not its paragraphs. Live 2026-12-26 it
    said twice that the time was "chưa điền" while the file said "từ 7 giờ 00 đến 10 giờ 00",
    a time the user had not given. ``made up`` names each time and date no source gives.
    """
    by_time, by_day = _invented(source, today)
    lines, made_up, seen = {}, [], []
    for text in texts:
        for line in text.splitlines():
            clocks = times(line, stated=True)
            # An open place is named by the note about what is left to fill.
            if not clocks and (OPEN.search(line) or not EVENT_LABEL.search(fold(line))):
                continue
            lines[" ".join(line.split())[:EVENT_CHARS]] = None
            for match in EVENT_TIME.finditer(line):
                said = times(match["said"])
                if said and said[0] in clocks and by_time(match):
                    if not any(same_time(said[0], one) for one in seen):
                        made_up.append(match["said"].strip())
                    seen.append(said[0])
            for match in EVENT_DAY.finditer(line):
                if by_day(match) and match[0].strip() not in made_up:
                    made_up.append(match[0].strip())
    return list(lines)[:EVENT_LINES], made_up


NAMED_DAY = r"(?:thu (?:hai|ba|tu|nam|sau|bay|[2-7])|chu nhat)"
DAY_SPAN = re.compile(
    rf"\b({NAMED_DAY})(?: ?(?:-|–|—|den|toi) ?(?:het )?({NAMED_DAY}))?\b"
)
# "lần thứ hai" and "người thứ ba" count; a day stands first or behind one of these words.
DAY_LEAD = re.compile(
    r"(?:^|[^\w\s]|\b(?:tu|den|toi|vao|sang|trua|chieu|dem|va|cac|hang|moi|het|la|hom))\s*$"
)
DATE_AFTER = re.compile(r"^,? ?\(?(?:ngay )?\d{1,2}(?:[/-]| thang )\d")
DATE_BEFORE = re.compile(r"\d(?:[/-]| nam | thang )\d{1,4},? ?\(?$")
# The user's days follow from these words, one after the other or every day.
MANY_DAYS = re.compile(
    r"\b(?:trong vong|\d+ ngay|(?:hang|moi) ngay|ca tuan|hom sau|ngay hom sau)\b"
)
NEAR_DAYS = (("hom nay", 0), ("ngay mai", 1), ("ngay kia", 2), ("ngay mot", 2))


def _day_number(name):
    word = name.split()[-1]
    return 8 if word == "nhat" else int(word) if word.isdigit() else DAYS[word]


def _span_days(first, last):
    """The numbers from one day of the week to another, "thứ sáu đến thứ hai" included."""
    start = _day_number(first)
    end = _day_number(last) if last else start
    return {2 + (start - 2 + step) % 7 for step in range((end - start) % 7 + 1)}


@lru_cache(maxsize=SOURCES)
def _given_days(source, today):
    """The days of the week a source names or says otherwise, None when it can be any."""
    words = source_fold(source)
    if MANY_DAYS.search(words):
        return None
    given = set()
    # Also "tu thu hai" of a line typed without accents, which may be read as other words.
    for match in DAY_SPAN.finditer(words):
        given |= _span_days(*match.groups())
    for name, later in NEAR_DAYS:
        if name in words or (
            later == 1 and re.search(r"\b(?:sang|chieu|toi) mai\b", words)
        ):
            given.add((today + timedelta(days=later)).weekday() + 2)
    if "cuoi tuan" in words:
        given |= {7, 8}
    if "dau tuan" in words:
        given.add(2)
    for line in source.splitlines():
        for day, month in dates(line):
            for year in (today.year, today.year + 1):
                try:
                    given.add(date(year, month, day).weekday() + 2)
                except ValueError:
                    continue
    return frozenset(given)


def proposed_weekdays(texts, source, today):
    """The days of the week in a notice that no source gives, as the file has them, each once.

    Live 2026-12-27 a table shared the work out to "Thứ Năm - Thứ Bảy" when the user had only
    said that it starts on Monday, and the answer did not say so. A day beside a date is named
    with the date.
    """
    given = _given_days(source, today)
    if given is None or any("thu nhat" in fold(text) for text in texts):
        return []
    found = {}
    for text in texts:
        for line in text.splitlines():
            line = " ".join(line.split())
            words = fold(line)
            if len(words) != len(line):
                continue
            for match in DAY_SPAN.finditer(words):
                before, after = words[: match.start()], words[match.end() :]
                ends = {_day_number(name) for name in match.groups() if name}
                if (
                    not DAY_LEAD.search(before)
                    or DATE_AFTER.search(after)
                    or DATE_BEFORE.search(before)
                    or ends <= given
                ):
                    continue
                shown = line[match.start() : match.end()]
                found.setdefault(shown.lower(), shown)
    return list(found.values())


# Said by the user, the event does come back.
REPEATED = re.compile(
    r"\b(?:dinh ky|thuong xuyen|thuong ky|lap lai|(?:hang|moi|cac) (?:ngay|tuan|thang|quy|nam|thu|chu nhat))\b"
)
EVERY_WEEK = re.compile(r",? (?:hang|moi) tuan\b")
REGULAR = re.compile(r"\b(\w+ \w+) dinh ky\b")


def without_repeat(text, source, today):
    """``text`` without "hàng tuần" and "định kỳ" for an event the user named once.

    Live 2026-12-27 "cắt nước chung cư từ thứ tư đến thứ sáu" became a cut "định kỳ ... vào các
    ngày thứ Tư, thứ Năm và thứ Sáu hàng tuần". Other days, such as office hours from Monday to
    Friday, keep theirs, and so does work the user did not name ("bảo trì định kỳ").
    """
    words, given = source_fold(source), _given_days(source, today)
    if not given or REPEATED.search(words):
        return text
    return "\n".join(_said_once(line, words, given) for line in text.split("\n"))


def _said_once(line, words, given):
    plain, cuts = fold(line), []
    if len(plain) != len(line):
        return line
    for match in EVERY_WEEK.finditer(plain):
        # The days said right before it, up to the start of its sentence or cell.
        start = max(plain.rfind(mark, 0, match.start()) for mark in ".;:(") + 1
        days = list(DAY_SPAN.finditer(plain, start, match.start()))
        said = set().union(*(_span_days(*day.groups()) for day in days))
        if days and days[-1].end() == match.start() and said <= given:
            cuts.append(match.span())
    for match in REGULAR.finditer(plain):
        if re.search(rf"\b{re.escape(match[1])}\b", words):
            cuts.append((match.end(1), match.end()))
    for start, end in sorted(cuts, reverse=True):
        line = line[:start] + line[end:]
    return line


PLACE_LABEL = re.compile(
    r"^\W*(?:địa điểm|nơi)(?: (?:tập trung|tập kết|tổ chức|thực hiện|họp|diễn ra))?[\s*_]*:"
    r"[\s*_]*(?P<said>.+)$",
    re.IGNORECASE,
)
# "tại …" counts only in a line that also states a time: that line says where people meet.
PLACE_AT = re.compile(r"\btại (?P<said>[^\n]+)", re.IGNORECASE)
PLACE_END = re.compile(
    r"[.,;:()\[\]*“”\"]| (?:lúc|từ|vào|để|đến|trước|sau|nhằm|và sẽ)\b| - ",
    re.IGNORECASE,
)
# The whole area the user named, or a word that names no place.
NO_PLACE = re.compile(
    r"^(?:toan|khap|tat ca|cac|moi|trong|day|cho|noi|dia diem|diem|nha rieng|muc|phan|thoi diem)\b"
)
NUMBERED_PLACE = re.compile(
    r"(?<!\w)(?:hẻm|ngõ|ngách|tòa|tầng|phòng|lô|block)(?: số)? \d+\w*", re.IGNORECASE
)
STREET = re.compile(
    r"(?<!\w)(?P<label>(?i:đường|đại lộ|(?<!khu )(?<!dân )phố)) (?=(?P<said>\w+(?: \w+){0,3}))"
)
PLACE_CHARS = 80


def streets(line):
    """The streets a line names, "đường Nguyễn Văn Linh"; a line in capitals names none."""
    if line.isupper():
        return []
    found = []
    for match in STREET.finditer(line):
        words = match["said"].split()
        count = next(
            (at for at, word in enumerate(words) if not word[0].isupper()), len(words)
        )
        if count:
            found.append(" ".join([match["label"], *words[:count]]))
    return found


def proposed_places(texts, source):
    """The places of a notice that no source gives, each once.

    Live 2026-12-26 a notice met at "sân tập thể dục khu phố" and listed "hẻm 1, hẻm 3"; the
    user had named neither. A place is given when at least half of its words are, a street
    when a source has its name: live 2026-12-27 a table shared out "Đường Nguyễn Văn Linh".
    """
    known = fold(source)
    words = set(re.findall(r"\w+", known))
    found = {}
    for text in texts:
        for line in text.splitlines():
            label = PLACE_LABEL.search(line)
            named = (
                [label]
                if label
                else PLACE_AT.finditer(line)
                if times(line, stated=True)
                else ()
            )
            for match in named:
                said = PLACE_END.split(match["said"], maxsplit=1)[0].strip()
                parts = re.findall(r"\w+", fold(said))
                if (
                    parts
                    and not OPEN.search(match["said"])
                    and not NO_PLACE.search(fold(said))
                    and 2 * sum(part in words for part in parts) < len(parts)
                ):
                    found.setdefault(fold(said), said[:PLACE_CHARS])
            for match in NUMBERED_PLACE.finditer(line):
                name = fold(match[0])
                if not re.search(rf"\b{re.escape(name)}\b", known):
                    found.setdefault(name, match[0])
            for street in streets(line):
                name = fold(street).split(
                    " ", 2 if fold(street)[:6] == "dai lo" else 1
                )[-1]
                if not re.search(rf"\b{re.escape(name)}\b", known):
                    found.setdefault(fold(street), street)
    return list(found.values())


# A line that is only a place and a date: the date of issue above or below the text.
DATE_LINE = re.compile(
    r"(?m)^(?P<head>[ \t*_(]*(?:[^\W\d_][^\d:;.!?\n]{0,60}, ?)?ngày )(?P<day>[0-3]?\d)"
    r"(?P<one> tháng |[/-])(?P<month>1[0-2]|0?[1-9])(?P<two> năm |[/-])"
    r"(?P<year>\d{4})(?P<tail>[ \t*_).]*)$",
    re.IGNORECASE,
)


def open_past_date(blocks, source, today):
    """The blocks with dots for a date of issue before today that no source gives.

    Live 2026-12-26 a notice was dated six days back. Two such lines are a chronicle, not a
    date of issue, and a line with a day of the week is the date of an event.
    """
    lines = [
        match
        for block in blocks
        if block.get("type") == "paragraph" and type(block.get("text")) is str
        for match in DATE_LINE.finditer(block["text"])
    ]
    if len(lines) != 1 or weekdays(lines[0][0]):
        return blocks
    (line,) = lines
    day, month = int(line["day"]), int(line["month"])
    try:
        past = date(int(line["year"]), month, day) < today
    except ValueError:
        return blocks
    if not past or (day, month) in dates(source):
        return blocks
    shown = (
        f"{line['head']}……{line['one']}……{line['two']}"
        f"{max(int(line['year']), today.year)}{line['tail']}"
    )
    return [
        {**block, "text": block["text"].replace(line[0], shown)}
        if block.get("type") == "paragraph" and line[0] in str(block.get("text"))
        else block
        for block in blocks
    ]


OPEN_CONTACT = re.compile(
    r"(?<!\w)(?:số tài khoản|số tk|stk|tài khoản|số điện thoại|điện thoại|sđt|đt|hotline|zalo|e-?mail|"
    r"liên hệ|phụ trách|người ký|họ tên|họ và tên)"
    r"[^…\n.;,]{0,6}………………",
    re.IGNORECASE,
)


def open_labels(text):
    """The open deadlines and numbers a text shows, for the answer: "trước …… giờ"."""
    return [
        match[0]
        for pattern in (OPEN_DEADLINE, OPEN_CONTACT)
        for match in pattern.finditer(text)
    ]


def worked_out(given):
    """What the amounts of a source come to: sums of neighbours, and what is left of them.

    Measured 2026-12-29: the right total of three months of sales was called made up.
    """
    if not 2 <= len(given) <= 24:
        return set()
    sums = {
        sum(given[start:end])
        for start in range(len(given))
        for end in range(start + 2, len(given) + 1)
    }
    return sums | {abs(whole - part) for whole in {*sums, *given} for part in given}


def invented_amounts(texts, source):
    """Amounts of money of a file that no source gives, as labels."""

    def spaced(text):
        # "15.000đ/hộ" is read as an amount only with its unit apart.
        return MONEY_UNIT.sub(
            lambda match: f"{match[0][0]} {match[0][1:].strip()} ", text
        )

    known = amounts(spaced(source)) | amounts(source)
    known |= worked_out(list(money(spaced(source))))
    return list(
        dict.fromkeys(
            label
            for text in texts
            if MONEY_UNIT.search(text)
            for value, label in money(spaced(text)).items()
            if value not in known
        )
    )


# "Nguyễn Văn A", "Anh B": a stand-in for a name, in a file that will be printed as it is.
TITLES = r"(?:ông|bà|anh|chị|cô|chú|bác)\.?"
TITLE_OF = rf"(?:{TITLES} )"
STAND_IN = re.compile(
    rf"(?<!\w)(?:{TITLE_OF}?(?:nguyễn|trần|lê|phạm|hoàng|huỳnh|phan|vũ|võ|đặng|bùi|đỗ|hồ|ngô|"
    rf"dương|lý|đinh)(?: (?:văn|thị))?|{TITLES}) (?-i:[A-Z])(?!\w|\.\w)",
    re.IGNORECASE,
)
PERSON_TITLE = re.compile(
    r"(?:(?<!\w)(?:(?:ông|bà|anh|chị|cô|chú)\.?|ông/bà|anh/chị|"
    r"(?:liên hệ|phụ trách|người ký|họ (?:và )?tên)[ \t]*:?)[ \t]+)+$",
    re.IGNORECASE,
)
# These requests are about made-up people.
MADE_UP = re.compile(
    r"\b(?:ví dụ|tình huống|bài tập|câu chuyện|truyện|kịch bản|minh h[oọ][aạ]|đề thi|tiểu luận|"
    r"dữ liệu mẫu|giả lập|giả sử|giả định|tự đặt|tự nghĩ)\b"
)
# The same words in a request typed without marks.
MADE_UP_PLAIN = re.compile(
    r"\b(?:(?<!don )vi du|tinh huong|bai tap|cau chuyen|(?<!tuyen )(?<!di )(?<!gia )truyen"
    r"(?! (?:thong|hinh|thanh|dat|mau|nhiem|tai|nghe))|kich ban|minh hoa|de thi|tieu luan|"
    r"du lieu mau|gia lap|gia su|tu dat|tu nghi)\b"
)
# "có ảnh minh họa" asks for a picture, not for an example.
PICTURED = re.compile(
    r"\b(?:ảnh|hình|hình vẽ|tranh|đồ|sơ đồ|video|clip|anh|hinh|hinh ve|tranh|do|so do)"
    r"(?: (?:để|de|dùng|dung))? minh h(?:[oọ][aạ])\b|"
    r"\bminh h[oọ][aạ] (?:bằng|bang) (?:\w+ )?(?:ảnh|hình|tranh|đồ|anh|hinh|tranh|do)\b|"
    r"\b(?:có|co|kèm|kem|thêm|them) minh h[oọ][aạ]\b"
)
OPEN_NAME = "………………"


@lru_cache(maxsize=SOURCES)
def _source_names(source):
    """A source as names are looked up in it."""
    return f" {folded(source)} "


def _people(text, source):
    """The (start, end) of names nobody gave that stand where a person is named.

    That is a stand-in such as "Nguyễn Văn A" anywhere, and a whole name after a title or
    alone in its cell or line; a name in running text may be a street or a public figure.
    """
    known = _source_names(source)
    spans = [
        (match.start(), match.end())
        for match in STAND_IN.finditer(text)
        if f" {folded(match[0])} " not in known
        and f" {folded(re.sub(rf'^{TITLE_OF}', '', match[0], flags=re.IGNORECASE))} "
        not in known
    ]
    for start, end, name in name_spans(text):
        title = PERSON_TITLE.search(text[:start])
        alone = not text[:start].strip() and not text[end:].strip()
        if (title or alone) and f" {folded(name)} " not in known:
            lead = re.search(rf"{TITLE_OF}+$", text[:start], re.IGNORECASE)
            spans.append((lead.start() if lead else start, end))
    return sorted(spans)


def names_made_up_people(request):
    """True for a request whose people are examples, such as an exercise or a story.

    Read with its marks. Without them "truyền thông" and "tuyên truyền" were a story, "gia sư"
    was "giả sử", and "có ảnh minh họa" made a deck an example, so no check looked at what was
    made up in it (2026-12-30).
    """
    text = PICTURED.sub(" ", unicodedata.normalize("NFC", request).lower())
    if text.isascii():
        return bool(MADE_UP_PLAIN.search(text))
    return bool(MADE_UP.search(text))


# A turn that read sources mostly writes about real people, so fewer words ask for made-up ones
# than in MADE_UP, and with their marks: "đơn vị dự thầu" holds no "ví dụ".
EXAMPLES = re.compile(
    r"\b(?:ví dụ|tình huống|bài tập|dữ liệu (?:mẫu|minh h[oọ][aạ])|giả lập|giả sử|giả định|"
    r"tự đặt|tự nghĩ)\b"
)
# "Viết một truyện ngắn" makes people up; "viết bài phân tích truyện Kiều" does not.
WRITES_TALE = re.compile(
    r"\b(?:viet|ke|sang tac|soan)"
    r"(?: (?:cho|toi|minh|em|be|con|giup|ho|lai|tiep|them|mot|cac|nhung|cau|mau|\d+))*"
    r" (?:truyen|chuyen|kich ban)\b"
)


def wants_made_up_people(request):
    """``names_made_up_people`` for a turn that read something."""
    text = unicodedata.normalize("NFC", request).lower()
    plain = fold(request)
    if text.isascii():
        return bool(
            names_made_up_people(request) and not re.search(r"\btruyen\b", plain)
        ) or bool(WRITES_TALE.search(plain))
    return bool(EXAMPLES.search(text) or WRITES_TALE.search(plain))


def without_invented_people(text, source, notice):
    """``text`` with dots for the people nobody gave.

    Live 2026-12-26 a notice put "Anh Nguyễn Văn A" and "Chị Trần Thị B" in charge. A real
    looking name goes only from a notice; in another file the answer names it.
    """
    parts, end = [], 0
    for start, stop in _people(text, source):
        if start < end or not (notice or STAND_IN.fullmatch(text[start:stop])):
            continue
        parts += [text[end:start], OPEN_NAME]
        end = stop
    return "".join([*parts, text[end:]])


def invented_people(texts, source):
    """The names of a file that nobody gave, each once."""
    return list(
        dict.fromkeys(
            text[start:stop] for text in texts for start, stop in _people(text, source)
        )
    )


PERSON_COLUMN = re.compile(
    r"\b(?:nguoi|ho (?:va )?ten|phu trach|lien he|dai dien|dien thoai|sdt|dia chi|e-?mail)\b"
)
# "Tình trạng liên hệ": there "Cần kiểm tra" is a state, as in the remarks of a table.
STATE_COLUMN = re.compile(r"\b(?:tinh trang|trang thai|ket qua|ghi chu|tien do)\b")
NUMBER_COLUMN = re.compile(r"\b(?:dien thoai|sdt|hotline|zalo|lien he|tai khoan|stk)\b")
# "1 | Số điện thoại | 0912345678": the label stands in the cell before the number.
NUMBER_LABEL = re.compile(
    r"^\W*(?:so )?(?:dien thoai|sdt|hotline|zalo|tai khoan|stk)(?: \w+){0,4}\W*$"
)
CELL_NUMBER = re.compile(rf"(?<![\w./-]){DIGITS}", re.IGNORECASE)
CHECK_CELL = re.compile(
    r"^\W*(?:can|chua) (?:duoc )?(?:kiem tra|bo sung|dien|cap nhat|xac nhan|xac minh|xac dinh|"
    r"tinh toan|tinh|uoc tinh|nhap)"
    r"(?: (?:lai|them|sau|vao))*\W*$"
)

# "Cần kiểm tra và điền tên đường cụ thể tại đây": for the author, in whichever column.
FILL_CELL = re.compile(
    r"^\W*(?:can |vui long |hay |xin )*(?:(?:kiem tra|xac nhan) (?:va|roi|de) )?"
    r"(?:dien|bo sung|nhap|ghi)\b[^.;\n]{0,80}\b(?:tai|vao|o) (?:day|o nay|cho nay)\W*$"
    r"|^\W*can (?:kiem tra|xac nhan) (?:va|roi|de) (?:dien|bo sung|cap nhat)\b[^.;\n]{0,80}$"
)
# A date, a place or a sum is a fact to fill in: there "Cần kiểm tra" says nothing else.
FACT_COLUMN = re.compile(
    r"^(?:ngay|gio|thoi gian|dia diem|loai|doi tuong|muc(?! do)|so tien|so luong|don gia|gia|don vi|"
    r"tong|thanh tien|chi phi|kinh phi|du toan|"
    r"ten|lop|phong)\b"
)
# "Thông tin chi tiết" says nothing about a cell; the label before it does.
PLAIN_COLUMN = re.compile(r"^(?:thong tin|chi tiet|noi dung|gia tri)\b")


def with_open_cells(blocks, request, source):
    """The blocks with dots where a table names or reaches a person and nobody gave the detail.

    Live 2026-12-27 the column "Người liên hệ" of a notice held a bare "Cần kiểm tra" in all
    five rows, and in a development run a telephone column held "0901.234.567" and the like.
    The place is known by the title of its column, by the label of a row of two cells, or for
    a number by a label in the cell before it. In any other column the words or the number may
    be what the table has to say. A cell that tells the author to fill it in is open in every
    column. Without a ``source`` the numbers stay: the user asked for
    made-up people.
    """
    checks = re.search(CHECK, fold(request))

    def words(cell):
        cell = cell.get("value") if type(cell) is dict else cell
        return fold(cell) if type(cell) is str else ""

    def is_place(title):
        return PERSON_COLUMN.search(title) and not STATE_COLUMN.search(title)

    def mended(cell, names, empty=False):
        """``empty``: every cell of the row only says that it is to be checked."""
        names = names or [""]
        if type(cell) is dict:
            text = cell.get("value")
            if type(text) is not str:
                return cell
            return {**cell, "value": mended(text, names, empty)}
        if type(cell) is not str:
            return cell
        if not checks and FILL_CELL.search(fold(cell)):
            return OPEN_NAME
        if (
            not checks
            and CHECK_CELL.search(fold(cell))
            and (empty or any(map(is_place, names)) or FACT_COLUMN.search(names[0]))
        ):
            return OPEN_NAME
        if source is not None and any(map(NUMBER_COLUMN.search, names)):
            return CELL_NUMBER.sub(
                lambda m: m[0] if is_known_number(m[0], source) else OPEN_NAME, cell
            )
        return cell

    def labels(row, column):
        """What the cells of a row say about the one at ``column``."""
        if len(row) == 2:
            return [words(row[0])] if column == 1 else []
        before = words(row[column - 1]) if column else ""
        return [before] if NUMBER_LABEL.search(before) else []

    def filled(block):
        rows = block.get("rows") or []
        # Without a header the first row holds the titles, if anything does.
        titles = [words(cell) for cell in block.get("header") or (rows or [[]])[0]]
        # A column with nothing but "Cần kiểm tra", or with nothing, is one to fill in.
        blank = {
            column
            for column, title in enumerate(titles)
            if block.get("header")
            and len(rows) > 1
            and not STATE_COLUMN.search(title)
            and all(
                column >= len(row)
                or not words(row[column]).strip()
                or (not checks and CHECK_CELL.search(words(row[column])))
                for row in rows
            )
        }
        return {
            **block,
            "rows": [
                [
                    OPEN_NAME
                    if column in blank and type(cell) is not dict
                    else mended(
                        cell,
                        [
                            *titles[column : column + 1],
                            *labels(row, column),
                        ],
                        len(row) > 1 and all(CHECK_CELL.search(words(c)) for c in row),
                    )
                    for column, cell in enumerate(row)
                ]
                for row in rows
            ],
        }

    return [
        filled(block) if block.get("type") == "table" else block for block in blocks
    ]


def open_people(blocks):
    """The table columns and labelled rows that are left open, for the answer."""
    found = {}
    for block in blocks:
        if type(block) is not dict or block.get("type") != "table":
            continue
        for column, title in enumerate(block.get("header") or []):
            title = title["value"] if type(title) is dict else title
            if PERSON_COLUMN.search(fold(str(title))) and any(
                column < len(row) and row[column] == OPEN_NAME
                for row in block.get("rows") or []
            ):
                found[f"cột {title}"] = None
            elif column and PLAIN_COLUMN.search(fold(str(title))):
                for row in block.get("rows") or []:
                    label = row[column - 1] if column < len(row) else None
                    if (
                        type(label) is str
                        and re.search(r"[^\W\d_]", label)
                        and row[column] == OPEN_NAME
                    ):
                        found[f"dòng {label}"] = None
        for row in block.get("rows") or []:
            cells = [cell for cell in row if type(cell) is str]
            label = next((cell for cell in cells if re.search(r"[^\W\d_]", cell)), "")
            # "Từ thứ Hai tuần tới ……": an open place behind words.
            if any(
                cell not in (label, OPEN_NAME) and re.search(r"\w.* ……\W*$", cell)
                for cell in cells
            ):
                found[f"dòng {label}"] = None
    return list(found)


# "Người phụ trách", not "Công việc phụ trách" or "Thời gian thực hiện".
DUTY_COLUMN = re.compile(
    r"^(?!(?:cong viec|nhiem vu|noi dung|khu vuc|thoi gian|ngay|so)\b).*"
    r"\b(?:phu trach|chiu trach nhiem|(?:nguoi|don vi|bo phan|to|nhom) (?:thuc hien|lam))\b"
)
# Everybody: no choice of who does the work.
EVERYBODY = re.compile(r"^(?:toan the|tat ca|moi|cac ho|ca |nguoi dan|cu dan)\b")


def proposed_duties(blocks, source):
    """Who does the work in the tables of a file when no source names them, each once.

    Live 2026-12-26 a notice gave the drains to "Nhóm tình nguyện viên"; the user had named
    nobody. A cell is given when at least half of its words are, like a place.
    """
    words = set(re.findall(r"\w+", fold(source)))
    found = {}
    for block in blocks:
        if type(block) is not dict or block.get("type") != "table":
            continue
        for column, title in enumerate(block.get("header") or []):
            title = title["value"] if type(title) is dict else title
            if not DUTY_COLUMN.search(fold(str(title)).strip()):
                continue
            for row in block.get("rows") or []:
                cell = row[column] if column < len(row) else ""
                said = " ".join(cell.split()) if type(cell) is str else ""
                name = fold(said)
                parts = re.findall(r"\w+", name)
                if (
                    parts
                    and not OPEN.search(said)
                    and not EVERYBODY.search(name)
                    and 2 * sum(part in words for part in parts) < len(parts)
                ):
                    # "; " parts the items in the note for the answer.
                    found.setdefault(name, said.replace(";", ",")[:PLACE_CHARS])
    return list(found.values())


COUNTED_TITLE = re.compile(
    r"^(?P<count>\d{1,2}) (?!(?:ngày|tháng|năm|giờ|phút|giây|tuần|đêm|triệu|tỷ|nghìn|người|"
    r"lớp|quý)\b)(?P<rest>[^\W\d_].*)$",
    re.IGNORECASE,
)


def with_right_count(title, points):
    """A slide title without a number its points do not come to.

    A slide has room for six points: "8 Tác hại chính cần biết" stood over six of them.
    """
    match = COUNTED_TITLE.match(title.strip())
    if not match or len(points) < 2 or int(match["count"]) == len(points):
        return title
    return match["rest"][0].upper() + match["rest"][1:]


def rewrite(value, change):
    """``value`` with ``change`` applied to every text of its lists and mappings."""
    if type(value) is str:
        return change(value)
    if type(value) is list:
        return [rewrite(item, change) for item in value]
    if type(value) is dict:
        return {key: rewrite(item, change) for key, item in value.items()}
    return value


def all_texts(value):
    """Every text inside a value, in order."""
    found = []
    rewrite(value, lambda text: found.append(text) or text)
    return found
