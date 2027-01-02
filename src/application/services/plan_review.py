"""Check a valid file plan against the user's words and its own table (ADR-203 §30).

A plan can pass every contract check and still be wrong. Live 2026-12-25 a new workbook
multiplied the quantity by an empty column, and a Word notice kept "[Giờ]" although the user
said "19 giờ thứ bảy"; both answers said the file was right. This module finds such faults, so
the host can mend the formula, ask once more, or tell the user.

Pure functions: no store, no logging, no I/O.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from src.application.services.creation_intent import creation_intent
from src.application.services.file_claim_guard import fold
from src.application.services.source_words import source_fold
from src.application.services.office_plan_contract import (
    TITLE_EXTENSION,
    OfficePlanError,
    column_letters,
    column_number,
    content_texts,
    formula_tokens,
)
from src.application.services.plan_wording import open_labels
from src.application.services.source_check import name_spans
from src.application.services.stated_details import SHOWN, flat, missing_details
from src.application.services.unaccented_request import is_unaccented, with_accents

LABEL_CHARS = 40

# ---------------------------------------------------------------------------------------------
# Formulas that read the wrong column.


@dataclass(frozen=True)
class FormulaFault:
    """One formula cell that cannot give a result: where it is and what it reads."""

    sheet: int
    row: int
    column: int
    reads: str
    why: str

    @property
    def cell(self):
        """The A1 name of the formula cell."""
        return f"{column_letters(self.column + 1)}{self.row + 1}"


def formula_of(cell):
    """The formula text of a checked cell, from either slot, or None."""
    if cell["formula"] is not None:
        return cell["formula"]
    value = cell["value"]
    return value if type(value) is str and value.startswith("=") else None


def label_of(cell):
    """The text of a cell that holds plain text, or an empty string."""
    value = cell["value"]
    if formula_of(cell) is not None or type(value) is not str:
        return ""
    return " ".join(value.split())


def is_blank(cell):
    """True for a cell without a formula and without content."""
    return formula_of(cell) is None and cell["value"] in (None, "")


def cell_at(rows, row, column):
    """The checked cell at 0-based coordinates, or None outside the planned rows."""
    if 0 <= row < len(rows) and 0 <= column < len(rows[row]):
        return rows[row][column]
    return None


def title_row(rows, row, column):
    """The nearest row above that holds a text in this column: the row of column titles."""
    for index in range(row - 1, -1, -1):
        cell = cell_at(rows, index, column)
        if cell is not None and label_of(cell):
            return rows[index]
    return None


PRICE = re.compile(r"^(?:don gia|gia(?: ban| tien| mua)?|unit price|price)\b")
QUANTITY = re.compile(r"^(?:(?:tong )?so (?:luong|suat|nguoi|ban)|sl|quantity|qty)\b")
LINE_TOTAL = re.compile(r"^(?:thanh tien|line total|amount)\b")
# With one of these columns the line total is not a plain product.
ADJUSTED = re.compile(
    r"\b(?:giam|chiet khau|khuyen mai|thue|vat|he so|phu thu|discount|tax|fee|"
    r"phi (?:ship|van chuyen|giao hang|dich vu|phat sinh))\b"
)


SUMMARY_ROW = re.compile(
    r"^(?:tong|cong|tam tinh|du phong|phat sinh|chi phi (?:du phong|phat sinh)|vat|thue)\b"
)


def product_columns(rows, row, column):
    """The price and quantity columns behind a line total cell, or None when unclear."""
    titles = title_row(rows, row, column)
    if titles is None:
        return None
    names = [fold(label_of(cell)) for cell in titles]
    if not LINE_TOTAL.search(names[column]):
        return None
    prices = [index for index, name in enumerate(names) if PRICE.search(name)]
    counts = [index for index, name in enumerate(names) if QUANTITY.search(name)]
    if len(prices) != 1 or len(counts) != 1:
        return None
    if any(ADJUSTED.search(name) for name in names):
        return None
    return prices[0], counts[0]


def reference_bounds(token):
    """0-based (row1, column1, row2, column2) of an A1 cell or range; None for A:A or 1:1."""
    parts = token.replace("$", "").upper().split(":")
    cells = [re.fullmatch(r"([A-Z]{1,3})([0-9]{1,7})", part) for part in parts]
    if None in cells:
        return None
    rows = sorted(int(cell[2]) - 1 for cell in cells)
    columns = sorted(column_number(cell[1]) - 1 for cell in cells)
    return rows[0], columns[0], rows[-1], columns[-1]


def formula_fault(sheets, names, sheet, row, column, formula):
    """The first fault of one formula as (reference, reason), or None."""
    try:
        tokens = [
            item
            for item in formula_tokens(formula.removeprefix("="))
            if item[0] != "space"
        ]
    except OfficePlanError:
        # Text that is no formula is reported by the text-formula note.
        return None
    own = sheets[sheet]["rows"]
    singles = set()
    for index, (kind, token) in enumerate(tokens):
        if kind != "range":
            continue
        rows, target = own, sheet
        if index and tokens[index - 1][0] == "sheet":
            name = tokens[index - 1][1][:-1].strip("'").replace("''", "'").casefold()
            target = names.get(name)
            if target is None:
                continue
            rows = sheets[target]["rows"]
        bounds = reference_bounds(token)
        if bounds is None:
            continue
        top, left, bottom, right = bounds
        if target == sheet and top <= row <= bottom and left <= column <= right:
            return token, "self"
        if not any(
            not is_blank(cell) for line in rows for cell in line[left : right + 1]
        ):
            return token, "empty"
        if target == sheet and top == bottom == row and left < right:
            line = [cell_at(rows, row, place) for place in range(left, right + 1)]
            if line[0] is not None and label_of(line[0]) and line[-1] is not None:
                if not label_of(line[-1]):
                    # AVERAGE(B2:D2) over a name and two of three marks (2026-12-27).
                    return token, "text"
        if (top, left) != (bottom, right):
            continue
        if top >= len(rows):
            return token, "outside"
        if target == sheet and top == row:
            singles.add(left)
        cell = cell_at(rows, top, left)
        before, after = index - 1, index + 1
        if [item[1].upper() for item in tokens[max(0, index - 2) : index]] in (
            ["VALUE", "("],
            ["VALUE("],
        ):
            # VALUE("Bàn") is an error that IFERROR turns into 0 (2026-12-27).
            before, after = index - 3, index + 2
        around = {
            tokens[place][1]
            for place in (before, after)
            if 0 <= place < len(tokens) and tokens[place][0] == "operator"
        }
        if cell is not None and label_of(cell) and around & set("*/+-^"):
            return token, "text"
    wanted = product_columns(own, row, column)
    if wanted and any(item == ("operator", "*") for item in tokens):
        if singles and not set(wanted) <= singles:
            return " × ".join(column_letters(c + 1) for c in sorted(singles)), "product"
    return None


def formula_faults(plan):
    """Every formula of a checked workbook plan that reads the wrong cells."""
    sheets = plan["sheets"]
    names = {sheet["name"].casefold(): index for index, sheet in enumerate(sheets)}
    faults = []
    for number, sheet in enumerate(sheets):
        for row, cells in enumerate(sheet["rows"]):
            for column, cell in enumerate(cells):
                formula = formula_of(cell)
                if formula is None:
                    continue
                found = formula_fault(sheets, names, number, row, column, formula)
                if found:
                    faults.append(FormulaFault(number, row, column, *found))
    return faults


def mend_products(decoded, plan, faults):
    """A copy of the decoded plan with each faulty line total as price times quantity.

    Only a cell whose column titles name exactly one price and one quantity is changed; the
    other faults are left for a new plan. Returns None when nothing can be mended.
    """
    mended = None
    for fault in faults:
        rows = plan["sheets"][fault.sheet]["rows"]
        wanted = product_columns(rows, fault.row, fault.column)
        if wanted is None or "SUM" in formula_of(rows[fault.row][fault.column]).upper():
            continue
        if all(is_blank(rows[fault.row][place]) for place in wanted) and any(
            SUMMARY_ROW.search(fold(label_of(cell))) for cell in rows[fault.row]
        ):
            # "Tổng cộng" under the prices is no price times a quantity.
            continue
        mended = copy.deepcopy(decoded) if mended is None else mended
        line = mended["sheets"][fault.sheet]["rows"][fault.row]
        cell = line[fault.column]
        style = dict(cell) if type(cell) is dict else {}
        style.pop("value", None)
        first, second = (f"{column_letters(c + 1)}{fault.row + 1}" for c in wanted)
        line[fault.column] = {**style, "formula": f"={first}*{second}"}
    return mended


RESULT = re.compile(
    r"^\W*(?:\d+[.)]? )?(?:tong|thanh tien|trung binh|binh quan|chenh lech|(?:so )?tien lai|"
    r"lai nhan|con (?:no|thieu|lai|phai (?:thu|tra|dong|nop))|thuc (?:linh|nhan)|ton cuoi)\b"
)
# "Tổng giám đốc" and "Tổng quan" are no sums.
NO_RESULT = re.compile(r"\btong (?:giam doc|quan|bien tap|cuc|cong ty|hop)\b")


def typed_results(plan):
    """Cells that hold a typed number where the row or the column names a calculated one.

    Measured 2026-12-27: an estimate summed five dishes of 5.000.000 đ to 5.000.000 đ, and
    5,4 % of 100 million came out as 15,4 million. Both were numbers the planner had typed.
    """
    found = []
    for number, sheet in enumerate(plan["sheets"]):
        rows = sheet["rows"]
        for row, cells in enumerate(rows):
            numbers = [
                place
                for place, cell in enumerate(cells)
                if formula_of(cell) is None and type(cell["value"]) in (int, float)
            ]
            for column in numbers:
                titles = title_row(rows, row, column) or []
                title = label_of(titles[column]) if column < len(titles) else ""
                left = [label_of(cell) for cell in cells[:column] if label_of(cell)]
                # A column needs something in its row to be calculated from.
                names = [title] if len(numbers) > 1 else []
                names += left[-1:]
                if any(
                    RESULT.search(fold(name)) and not NO_RESULT.search(fold(name))
                    for name in names
                ):
                    found.append(
                        f"{sheet['name']}!{column_letters(column + 1)}{row + 1}"
                    )
    return found


JOINED_NAME = re.compile(r"[A-Za-z]+(?:_[A-Za-z0-9]+)+")


def bare_titles(plan, request):
    """Names such as "Ten_thiet_bi" in a workbook for a reader of Vietnamese, each once.

    Measured 2026-12-27: a table of depreciation had every title and name typed that way. A
    request that has such names itself, or is not in Vietnamese, gets what it asked for.
    """
    plain = request.lower()
    if "_" in request or (is_unaccented(plain) and with_accents(plain) == plain):
        return []
    texts = [
        cell["value"].strip()
        for sheet in plan["sheets"]
        for row in sheet["rows"]
        for cell in row
        if type(cell["value"]) is str
    ]
    found = list(dict.fromkeys(t for t in texts if JOINED_NAME.fullmatch(t)))
    return found if len(found) >= 3 else []


BEFORE_OR_AFTER = re.compile(r"\b(?:truoc|sau|dau ky|ke tiep|so voi)\b")


def named_column(titles, column, label):
    """The column of the same family as ``column`` that ``label`` names, or None.

    "Kỳ hạn 12 tháng" and "Kỳ hạn 24 tháng" are one family: titles that differ in one number.
    """
    title = titles[column]
    if len(re.findall(r"\d+", title)) != 1:
        return None
    pattern = re.compile(
        r"\b"
        + r"(\d+)".join(re.escape(part) for part in re.split(r"\d+", title))
        + r"\b"
    )
    named = set(pattern.findall(label))
    if len(named) != 1 or BEFORE_OR_AFTER.search(label):
        return None
    number = named.pop()
    places = [
        index
        for index, other in enumerate(titles)
        if (found := pattern.fullmatch(other)) and found[1] == number
    ]
    return places[0] if len(places) == 1 else None


def column_named_by_label(sheets, names, sheet, row, column, formula):
    """The formula reading the column its row label names, or None when it is right or unclear.

    Measured 2026-12-27: "Lãi suất trung bình kỳ hạn 12 tháng" averaged the column of 3
    months, and the highest rate of 24 months was looked up among those of 12 months. Only
    a range of one column is changed, and only when the formula reads one column of the
    family: a sum of several months or a difference of two years is left alone.
    """
    try:
        tokens = formula_tokens(formula.removeprefix("="))
    except OfficePlanError:
        return None
    label = " ".join(
        fold(label_of(cell)) for cell in sheets[sheet]["rows"][row][:column]
    )
    read, swaps = set(), {}
    for index, (kind, token) in enumerate(tokens):
        if kind != "range":
            continue
        target = sheet
        if index and tokens[index - 1][0] == "sheet":
            name = tokens[index - 1][1][:-1].strip("'").replace("''", "'").casefold()
            target = names.get(name)
        bounds = reference_bounds(token)
        if target is None or bounds is None:
            continue
        top, left, bottom, right = bounds
        if not sheets[target]["header"] or not sheets[target]["rows"]:
            continue
        titles = [fold(label_of(cell)) for cell in sheets[target]["rows"][0]]
        if left >= len(titles):
            continue
        wanted = named_column(titles, left, label)
        if wanted is None:
            continue
        read.add((target, left))
        if left != right or top == bottom:
            return None
        if wanted != left:
            letters = column_letters(wanted + 1)
            swaps[index] = re.sub(r"[A-Za-z]+", letters, token)
    if len(read) != 1 or not swaps:
        return None
    return "=" + "".join(
        swaps.get(index, token) for index, (_, token) in enumerate(tokens)
    )


def mend_named_columns(decoded, plan):
    """A copy of the decoded plan whose formulas read the column their label names, or None."""
    sheets = plan["sheets"]
    names = {sheet["name"].casefold(): index for index, sheet in enumerate(sheets)}
    mended = None
    for number, sheet in enumerate(sheets):
        for row, cells in enumerate(sheet["rows"]):
            for column, cell in enumerate(cells):
                formula = formula_of(cell)
                right = formula and column_named_by_label(
                    sheets, names, number, row, column, formula
                )
                if not right:
                    continue
                mended = copy.deepcopy(decoded) if mended is None else mended
                line = mended["sheets"][number]["rows"][row]
                style = dict(line[column]) if type(line[column]) is dict else {}
                style.pop("value", None)
                line[column] = {**style, "formula": right}
    return mended


FAULT_REASONS = {
    "self": "reads its own cell",
    "empty": "reads a column that holds nothing",
    "text": "calculates with a text cell",
    "outside": "reads a row below the table",
    "product": "does not multiply the price by the quantity",
}
FAULT_REASONS_VI = {
    "self": "đọc chính ô đó",
    "empty": "đọc cột trống",
    "text": "tính với ô chữ",
    "outside": "đọc hàng nằm ngoài bảng",
    "product": "không nhân đơn giá với số lượng",
}


def fault_note(plan, faults):
    """What the planner is told about its faulty formulas."""
    lines = []
    for fault in faults[:SHOWN]:
        sheet = plan["sheets"][fault.sheet]
        lines.append(
            f"- {sheet['name']}!{fault.cell} = {formula_of(sheet['rows'][fault.row][fault.column])[:80]}: "
            f"{fault.reads} {FAULT_REASONS[fault.why]}"
        )
    return (
        "\n\nHost note: formulas of the previous plan read the wrong cells:\n"
        + "\n".join(lines)
        + "\nWrite the whole plan again with the same content and correct formulas. A formula "
        "may name a cell of its own row as [@Header], with the header text exactly as in the "
        "first row."
    )


# ---------------------------------------------------------------------------------------------
# Details the user gave that the file does not hold.


def missing_note(missing):
    """What the planner is told about the details it left out."""
    return (
        "\n\nHost note: the previous plan left out details the user gave: "
        + "; ".join(missing)
        + ". Write the whole plan again with the same content and put each of them where it "
        "belongs, instead of a placeholder."
    )


# Words of office papers that CORE misread without accents, or that have a near twin.
OFFICE_WORDS = tuple(
    (re.compile(rf"\b{pattern}\b"), words)
    for pattern, words in (
        ("hop to dan pho", "họp tổ dân phố"),
        ("noi quy phong", "nội quy phòng"),
        ("to dan pho", "tổ dân phố"),
        ("to truong", "tổ trưởng"),
        ("khu pho", "khu phố"),
        # "thu moi" is also "thư mới" and "giay moi" also "giày mới".
        (r"thu moi(?= (?:hop|du|tham|khach|phu huynh|hoi|cuoi|sinh))", "thư mời"),
        (r"giay moi(?= (?:hop|du|tham|khach|phu huynh|hoi|cuoi|sinh))", "giấy mời"),
        ("hop phu huynh", "họp phụ huynh"),
        ("hop dong", "hợp đồng"),
        ("bien ban", "biên bản"),
        ("nghi phep", "nghỉ phép"),
        ("cat dien", "cắt điện"),
        ("cat nuoc", "cắt nước"),
        ("ho gia dinh", "hộ gia đình"),
        ("uy ban nhan dan", "ủy ban nhân dân"),
        # Measured 2026-12-26 on 35 requests: "đơn vệ sinh", "tổ tư vấn", "đăng ký kết hôn",
        # "phong chay" (a fast), "tháng máy", "tổ chức Tết", "chế độ thuế", "quý lớp".
        ("tong ve sinh", "tổng vệ sinh"),
        ("don ve sinh", "dọn vệ sinh"),
        ("to tu quan", "tổ tự quản"),
        ("dam cuoi", "đám cưới"),
        ("tat nien", "tất niên"),
        ("cuong che", "cưỡng chế"),
        ("no thue", "nợ thuế"),
        ("phong chay chua chay", "phòng cháy chữa cháy"),
        ("phong chay", "phòng cháy"),
        ("trom cap", "trộm cắp"),
        ("bao tri thang may", "bảo trì thang máy"),
        ("hop mat", "họp mặt"),
        ("cuu hoc sinh", "cựu học sinh"),
        ("dong huong", "đồng hương"),
        ("thu ho tien", "thu hộ tiền"),
        ("tien rac", "tiền rác"),
        ("quy lop", "quỹ lớp"),
        ("ban kiem diem", "bản kiểm điểm"),
        ("di hoc muon", "đi học muộn"),
        ("hien mau nhan dao", "hiến máu nhân đạo"),
        ("uy quyen", "ủy quyền"),
        ("tuyen bao ve", "tuyển bảo vệ"),
        ("chi tieu noi bo", "chi tiêu nội bộ"),
        ("treo co", "treo cờ"),
        ("nha tro", "nhà trọ"),
    )
)


# Words with one reading in a request for a file. Another word may stand for them ("chi tiêu"
# for "chi phi"), so a wording without them is not a wrong one.
COMMON_WORDS = tuple(
    (re.compile(rf"\b{fold(words)}\b"), words)
    for words in (
        "thông báo|theo dõi|chi phí|danh sách|kế hoạch|báo cáo|quyết định|chung cư|"
        "đám cưới|đơn xin|đơn giá|số lượng|thành tiền|họ tên|tổng cộng|khách hàng|"
        "nhân viên|học sinh|sáng chủ nhật|chiều chủ nhật|tối chủ nhật|chủ nhật|vệ sinh|"
        "an ninh|quản lý|nội quy|giới thiệu|văn minh|trung thu|an toàn giao thông|"
        # "quan ca phe 4 slide co anh minh hoa" named the shop "Có Anh Minh Hoa".
        "ảnh minh họa|hình minh họa|hình ảnh|cà phê"
    ).split("|")
)
ROWS = re.compile(r"\b(\d+) dong\b", re.IGNORECASE)
# "quy 1" was read as "Quy định số 1" (measured 2026-12-27).
QUARTER = re.compile(r"\bquy ([1-4]|i{1,3}|iv)\b", re.IGNORECASE)
QUARTER_SHOWN = re.compile(r"(?<!\w)(q)uy (?=(?:[1-4]|i{1,3}|iv)(?!\w))", re.IGNORECASE)


# Words that ask for a file and say nothing about its content.
ASKING = frozenset(
    "tao soan viet lap lam giup cho toi minh em anh chi hay xin nho vui long mot file tep "
    "word docx excel xlsx pdf slide powerpoint pptx csv markdown van ban bang gom ve co la "
    "voi va cua luc vao tu den ra di nhe nha a".split()
)


FILE_TYPES = tuple(
    re.compile(rf"\b(?:{words})\b")
    for words in (
        "word|docx",
        "excel|xlsx|bang tinh",
        "pdf",
        "slides?|pptx|powerpoint|trinh chieu|thuyet trinh",
        "csv",
        "markdown|md",
    )
)


def names_one_file(request):
    """False when a request names two types of file, each with its own content."""
    line = fold(request)
    return sum(bool(pattern.search(line)) for pattern in FILE_TYPES) <= 1


def office_words(request):
    """The office words of a request typed without accents, as [(typed, with accents)]."""
    line = flat(request)
    if not is_unaccented(line):
        return []
    found = []
    for pattern, words in OFFICE_WORDS:
        match = pattern.search(line.lower())
        if match and not any(match[0] in typed for typed, _ in found):
            found.append((match[0], words))
    return found


# "tổ dân phố số 19" for "hop to dan pho luc 19 gio": the hour became the group's number.
UNIT_NUMBER = re.compile(
    r"\b(?:to dan pho|khu pho|to dan cu|phuong|quan|thon|ap)(?: so)? (\d+)\b(?! ?(?:gio|h|trang|slides?)\b)"
)


# "khu pho sang chu nhat": the part of the day stands right behind a place that can have a name.
PLACE = "khu phố|tổ dân phố|tổ dân cư|khu dân cư|chung cư|thôn|ấp|xóm|phường"
DAY_PARTS = {"sang": "sáng", "chieu": "chiều", "toi": "tối"}
DAY_PART = re.compile(
    rf"\b(?P<place>(?i:{fold(PLACE)})) (?P<part>sang|chieu|toi)"
    r"(?= (?i:chu nhat|thu (?:hai|ba|tu|nam|sau|bay)|mai|nay)\b| (?i:ngay) \d)"
)
# "khu phố Sáng", but not "khu phố Sáng Chủ nhật" of a title; "KHU PHỐ SÁNG" only at the end
# of a line, since "SÁNG - XANH - SẠCH" describes the place.
DAY_PART_NAME = re.compile(
    rf"(?<!\w)(?P<place>(?i:{PLACE})) (?:(?:Sáng|Sang|Chiều|Tối)(?!\w)"
    r"(?! (?i:chủ nhật|thứ (?:hai|ba|tư|năm|sáu|bảy)|mai|nay|ngày|hôm|sớm)(?!\w)"
    # "khu phố Sáng Tạo" is another name.
    r"| [A-ZĐ\u00c0-\u00dd\u1ea0-\u1ef8][a-zà-ỹđ])"
    r"|(?:SÁNG|CHIỀU|TỐI)(?=[ \t]*(?:$|[.;:)”\"\n])))",
    re.MULTILINE,
)


def day_part_is_a_name(request, text):
    """True when ``text`` calls a place "Sáng" that the user only wants something done at.

    Development runs of 2026-12-27 made a notice of the "Ban quản lý khu phố Sáng" from "don ve
    sinh khu pho sang chu nhat". A user who typed "khu pho Sang" gave a name.
    """
    line = flat(request)
    return (
        is_unaccented(line)
        and bool(DAY_PART.search(line))
        and bool(DAY_PART_NAME.search(text))
    )


# "khu pho tu thu hai": the day a work starts became the "khu phố Tự Thu Hai".
WEEKDAYS = {
    "hai": "hai",
    "ba": "ba",
    "tu": "tư",
    "nam": "năm",
    "sau": "sáu",
    "bay": "bảy",
}
# "dau tu thu hai" is a second investment and "phan tu thu hai" a second element.
FROM_WEEKDAY = re.compile(
    r"(?<!\bdau )(?<!\bphan )(?<!\bdien )(?<!\bthu )\btu"
    rf" (?i:thu (?P<day>{'|'.join(WEEKDAYS)}))\b"
)
FROM_TIME = re.compile(
    r"\btu(?= (?:(?:sang |chieu |toi )?(?:chu nhat|(?:ngay )?mai|hom nay|ngay \d)|\d{1,2} ?(?:gio|h))\b)"
)
FROM_WEEKDAY_SHOWN = re.compile(
    rf"(?:(?<!\w)(?P<place>{PLACE}) )?(?<!đầu )(?<!phần )(?<!điện )(?<!thứ )(?<!\w)"
    r"(?P<words>t[uùúủũụưừứửữự] th[uùúủũụưừứửữự] (?:hai|ba|t[uư]|n[aă]m|s[aá]u|b[aả]y))(?!\w)",
    re.IGNORECASE,
)

# "khu phố thứ hai" is a second block, "khu phố thứ Hai tuần tới" a day.
FROM_WEEKDAY_PLACE = re.compile(rf"\b(?i:{fold(PLACE)}) $")
COUNTED_PLACE = re.compile(
    rf"(?<!\w)(?P<place>{PLACE}) (?P<words>thứ (?:hai|ba|tư|năm|sáu|bảy))(?!\w)"
    r"(?!,? (?:tuần|tới|này|sau|ngày|\d))",
    re.IGNORECASE,
)


def right_weekdays(request, text):
    """``text`` with "từ thứ hai" where the user typed "tu thu hai" and it reads otherwise.

    A development run of 2026-12-27 made a notice of the "khu phố Tự Thu Hai" from "sua duong khu
    pho tu thu hai". Behind a place the capitals make it a name, which goes; other words get
    their accents. A user who typed "khu pho Tu" gave a name. Another run left out the "từ" and
    wrote about the "khu phố thứ hai", the second one.
    """
    line = flat(request)
    if not is_unaccented(line):
        return text
    days = {match["day"].lower() for match in FROM_WEEKDAY.finditer(line)}

    def mended(match):
        shown = match["words"].split()
        day = fold(shown[2]).lower()
        if day not in days:
            return match[0]
        place = match["place"]
        named = all(word[0].isupper() and not word.isupper() for word in shown)
        right = ["từ", "thứ", WEEKDAYS[day]]
        wrong = match["words"].lower() != " ".join(right)
        # "Sửa Đường Khu Phố Từ Thứ Hai" is a title in capitals, not a name.
        if place and named and (wrong or place.split()[-1].islower()):
            return place
        if not wrong:
            return match[0]
        return " ".join([*([place] if place else []), *same_case(right, shown)])

    def starting(match):
        shown = match["words"].split()
        if fold(shown[1]).lower() not in placed:
            return match[0]
        start = "TỪ" if match[0].isupper() else "từ"
        return f"{match['place']} {start} {match['words']}"

    placed = {
        match["day"].lower()
        for match in FROM_WEEKDAY.finditer(line)
        if FROM_WEEKDAY_PLACE.search(line[: match.start()])
    }
    if placed:
        text = COUNTED_PLACE.sub(starting, text)
    return FROM_WEEKDAY_SHOWN.sub(mended, text) if days else text


# "Báo cáo sửa đường" for "thong bao sua duong": another kind of paper.
PAPER_KINDS = ("thong bao", "bao cao", "giay moi", "quyet dinh", "ke hoach")


def reworded_wrongly(request, argument):
    """True when the model's wording of an unaccented request lost what the user typed.

    Live 2026-12-26 "thong bao hop to dan pho" reached the planner as "thông báo hợp tác" and
    as "HỌP TOÁN DAN PHỐ". An office word that is not there with its accents shows it, and so
    do two words in a row that the wording does not have at all.
    """
    line = flat(request)
    if not is_unaccented(line):
        return False
    said = flat(argument).lower().replace("uỷ", "ủy")
    if any(words not in said for _, words in office_words(line)):
        return True
    if day_part_is_a_name(line, argument):
        return True
    if right_weekdays(line, argument) != argument:
        return True
    asked = [kind for kind in PAPER_KINDS if re.search(rf"\b{kind}\b", line.lower())]
    if len(asked) == 1 and asked[0] not in fold(flat(argument)):
        return True
    if set(UNIT_NUMBER.findall(fold(argument))) - set(UNIT_NUMBER.findall(fold(line))):
        return True
    if with_accents(line.lower()) == line.lower():
        return False
    known = set(re.findall(r"\w+", fold(argument)))
    lost = 0
    for word in re.findall(r"\w+", line.lower()):
        if word in ASKING:
            continue
        lost = 0 if word in known else lost + 1
        if lost == 2:
            return True
    return False


DRAFT_LINES = 4


def misread_request(owner, argument, prose=False):
    """True when a file is planned from the user's own line, not from the model's wording.

    Only for a message that asks for one kind of file: with two, each call's wording rightly
    leaves out the other one. In a ``prose`` request a wording that is a whole draft is the
    model's own text: one had "dọn vệ sinh" right and still headed the notice "DỖN VỆNH SẠCH
    KẺ PHỐ" (2026-12-26). A workbook's lines are its columns, so they are kept.
    """
    if not owner or len(creation_intent(owner)) != 1 or not names_one_file(owner):
        return False
    lines = [line for line in argument.splitlines() if line.strip()]
    draft = prose and len(lines) >= DRAFT_LINES and bool(office_words(owner))
    return draft or reworded_wrongly(owner, argument)


def own_request(owner, read=False):
    """True when the user's own message says what one file is, and no source was read for it.

    A wording written after a search or a read also carries the facts that were found, and
    "làm đi" says nothing by itself: both keep the model's wording.
    """
    return (
        bool(owner)
        and len(creation_intent(owner)) == 1
        and names_one_file(owner)
        and not read
    )


SLIDE_COUNT = re.compile(
    r"[ ,(]*\b(?:(?:gồm|gom|có|co|khoảng|khoang|trong|dài|dai) )?(?P<count>\d{1,2}) "
    r"(?:trang|slides?)\b\)?",
    re.IGNORECASE,
)


def slide_count(request):
    """The number of slides a request names once, or None."""
    found = {int(match["count"]) for match in SLIDE_COUNT.finditer(request)}
    return found.pop() if len(found) == 1 else None


def deck_words(request):
    """``read_words`` without the number of slides, which the planner is told apart.

    Live 2026-12-26 "to dan pho van minh 3 trang" became a group named "Văn Minh 3 Tràng".
    """
    if slide_count(request):
        request = SLIDE_COUNT.sub("", request, count=1).strip() or request
    return read_words(request)


def read_words(request):
    """The user's own text with the accents of its office words, the rest as typed.

    "khu pho sang chu nhat" gets a "vào", so that the morning is not read as a name, and
    "khu pho tu thu hai" is "khu phố từ thứ hai".
    """
    if not is_unaccented(flat(request)):
        return request
    found = office_words(request)
    request = DAY_PART.sub(
        lambda m: f"{m['place']} vào {DAY_PARTS[m['part']]}", request
    )
    request = FROM_WEEKDAY.sub(
        lambda m: f"từ thứ {WEEKDAYS[m['day'].lower()]}", request
    )
    request = FROM_TIME.sub("từ", request)
    request = QUARTER.sub(lambda m: f"quý {m[1]}", request)
    for typed, words in found:
        request = re.sub(rf"\b{typed}\b", words, request, flags=re.IGNORECASE)
    for pattern, words in COMMON_WORDS:
        request = re.sub(pattern.pattern, words, request, flags=re.IGNORECASE)
    if re.search(r"\b(?:excel|xlsx|bang)\b", request, re.IGNORECASE):
        # "4 dong" of a table are rows, not money.
        request = ROWS.sub(r"\1 dòng", request)
    return request


def request_note(request, argument):
    """The user's own words for the planner when its request lost something, else "".

    The planner reads the model's wording of the request. That wording can drop a time or
    guess the accents of a request typed without them ("to dân phố" for "tổ dân phố").
    """
    line = flat(request)
    if not line or line == flat(argument):
        return ""
    note = ""
    lost = missing_details(line, [argument])
    if lost:
        note += (
            "\n\nDetails the user gave, to keep in the file: " + "; ".join(lost) + "."
        )
    if is_unaccented(line) and with_accents(line.lower()) != line.lower():
        known = office_words(line) or [("to dan pho", "tổ dân phố")]
        note += (
            f"\n\nThe user typed without Vietnamese accents: “{line[:400]}”. Read it by its "
            "meaning and write every word with its right accents, such as "
            + ", ".join(f"“{words}” for “{typed}”" for typed, words in known[:SHOWN])
            + "."
        )
    return note


# Words CORE writes when it guesses the accents of "to dan pho"; they mean nothing in Vietnamese.
MISREAD = re.compile(r"(?<!\w)(t)(?:o|ô|ơ|ờ|ổng|ổ) (d)[aâ]n phố(?!\w)", re.IGNORECASE)
# The same misreading in a file name without accents.
MISREAD_NAME = re.compile(
    r"(?<![^\W_])(t)ong(?=([ _-])dan\2pho(?![^\W_]))", re.IGNORECASE
)


# With "to dan pho" in the request these are the same misreading, live "HỌP TOÁN DAN PHỐ".
MISREAD_ASKED = re.compile(
    r"(?<!\w)(t)(?:oán|oàn|oan|oà|òa|ôn|on|óp|op) (d)[aâ]n phố(?!\w)", re.IGNORECASE
)
WORD = re.compile(r"[^\W\d_]+")


def same_case(words, shown):
    """``words`` in the case of the words they replace."""
    if "".join(shown).isupper() and len("".join(shown)) > 1:
        return [word.upper() for word in words]
    return [
        word.capitalize() if old[0].isupper() else word
        for word, old in zip(words, shown, strict=True)
    ]


def right_accents(text, request=""):
    """``text`` with "tổ dân phố" for its misreadings, their case kept.

    Live 2026-12-26 "hop to dan pho" became "họp tổng dân phố". A request that itself says
    "tổng dân phố" keeps its words. The office words of a request typed without accents get
    theirs wherever the text has the same letters: "Thư mới họp" is "Thư mời họp".
    """
    if re.search(r"\btong dan pho\b", fold(request)):
        return text
    patterns = [MISREAD]
    if re.search(r"\bto dan pho\b", fold(request)):
        patterns.append(MISREAD_ASKED)
    for pattern in patterns:
        text = pattern.sub(
            lambda m: "TỔ DÂN PHỐ" if m[0].isupper() else f"{m[1]}ổ {m[2]}ân phố", text
        )
    text = MISREAD_NAME.sub(lambda m: "TO" if m[0].isupper() else f"{m[1]}o", text)
    if text.isascii():
        # A file name without accents stays one.
        return text
    if day_part_is_a_name(request, text):
        text = DAY_PART_NAME.sub(lambda m: m["place"], text)
    text = right_weekdays(request, text)
    if is_unaccented(flat(request)) and QUARTER.search(request):
        text = QUARTER_SHOWN.sub(
            lambda m: "QUÝ " if m[0].isupper() else f"{m[1]}uý ", text
        )
    for typed, words in office_words(request):
        text = _accented(text, typed.split(), words.split())
    return text


def _accented(text, typed, words):
    """``text`` with ``words`` wherever it has the letters of ``typed``."""
    tokens = list(WORD.finditer(text))
    size, end, parts, at = len(typed), 0, [], 0
    while at + size <= len(tokens):
        window = tokens[at : at + size]
        start, stop = window[0].start(), window[-1].end()
        shown = [token[0] for token in window]
        if (
            text[start:stop].split(" ") == shown
            and [fold(word) for word in shown] == typed
        ):
            parts += [text[end:start], " ".join(same_case(words, shown))]
            end, at = stop, at + size
        else:
            at += 1
    return "".join([*parts, text[end:]])


TITLE_WORDS, TITLE_LENGTH = 3, 100
NAME_DATE = re.compile(r"[_ -]\d{1,2}[_ -]\d{1,2}[_ -]\d{4}$")


def sentence_case(heading, texts):
    """A heading in capitals as a sentence, with the names and short forms of ``texts``."""
    if not heading.isupper():
        return heading
    shown = heading.lower()
    for text in texts:
        if text.isupper():
            continue
        for name in [
            *(name for _, _, name in name_spans(text)),
            *re.findall(r"(?<!\w)[^\W\d_a-z]{2,6}(?!\w)", text),
        ]:
            if not name.islower() and (" " in name or name.isupper()):
                shown = re.sub(rf"(?<!\w){re.escape(name.lower())}(?!\w)", name, shown)
    return shown[0].upper() + shown[1:]


def in_words_of(title, texts):
    """A title without accents in the words of ``texts``, or None when they lack a part of it.

    Parts of two words or more are looked up, since "bao" alone is "báo" and "bảo". A number
    may stand alone.
    """
    wanted = re.findall(r"[a-z]+|\d+", title.lower())
    spelled = [re.findall(r"\w+", text) for text in texts]
    folded = [f" {' '.join(fold(word) for word in words)} " for words in spelled]
    found, start = [], 0
    while start < len(wanted):
        for end in range(len(wanted), start, -1):
            part = f" {' '.join(wanted[start:end])} "
            at = next((at for at, text in enumerate(folded) if part in text), None)
            if at is not None and (end - start > 1 or wanted[start].isdigit()):
                first = folded[at][: folded[at].index(part)].count(" ")
                found += spelled[at][first : first + end - start]
                start = end
                break
        else:
            return None
    shown = " ".join(found)
    return None if shown.isascii() else sentence_case(shown.upper(), texts)


def near_words_of(title, texts):
    """The words of ``texts`` that a mistyped title without accents stands for, or None.

    "Thong_bao_don_viet_sinh_khu_phot" is "thông báo dọn vệ sinh khu phố": two thirds of the
    words are the same, in the same order, and each other word is close to the one there.
    """
    wanted = re.findall(r"[a-z]+", title.lower())
    if len(wanted) <= TITLE_WORDS:
        return None
    for text in texts:
        spelled = re.findall(r"\w+", text)
        folded = [fold(word) for word in spelled]
        for at in range(len(folded) - len(wanted) + 1):
            if folded[at] != wanted[0]:
                continue
            pairs = list(zip(wanted, folded[at:]))
            wrong = [pair for pair in pairs if pair[0] != pair[1]]
            if len(wrong) * 3 <= len(wanted) and all(
                SequenceMatcher(None, *pair).ratio() > 0.6 for pair in wrong
            ):
                shown = " ".join(spelled[at : at + len(wanted)])
                return sentence_case(shown.upper(), texts)
    return None


def right_title(title, blocks, request):
    """The title of a document, which names its file, spelled as the document spells it.

    Live 2026-12-27 two right notices were stored as "Thống báo dọn vệ sinh khu phố" and as
    "Thong_bao_don_viet_sinh_khu_pho_27_12_2026". A name without accents is written in the
    words of the document, or gives way to the first heading that has most of its words. In a
    title with accents, a word that the document does not have takes the accents of the one
    word there with its letters.
    """
    texts = content_texts("docx", {"blocks": blocks})
    if title.casefold() in request.casefold():
        return title
    if title.isascii():
        # A request without accents shows no spelling.
        spelled = [text for text in [*texts, request] if not text.isascii()]
        # "Thong_bao_hop_28_12_2026.docx": the model wrote a file name.
        name = NAME_DATE.sub("", TITLE_EXTENSION.sub("", title))
        same = in_words_of(name, spelled) or near_words_of(name, spelled)
        if same:
            return same
        words = set(re.findall(r"[a-z]+", name.lower()))
        for block in blocks:
            text = block.get("text") or ""
            heads = block.get("type") == "heading" or text.isupper()
            if not heads or text.isascii():
                continue
            heading = " ".join(text.split())
            shared = words & set(fold(heading).split())
            if (
                len(shared) >= TITLE_WORDS
                and len(shared) * 3 >= len(words) * 2
                and len(heading) <= TITLE_LENGTH
            ):
                return sentence_case(heading, [*texts, request])
        return title
    known = {}
    spelling = texts if is_unaccented(request) else [*texts, request]
    for word in WORD.findall("\n".join(spelling).lower()):
        known.setdefault(fold(word), set()).add(word)

    def spelled(match):
        same = known.get(fold(match[0]), set())
        if match[0].isascii() or match[0].lower() in same or len(same) != 1:
            return match[0]
        [word] = same
        return match[0] if word.isascii() else same_case([word], [match[0]])[0]

    return WORD.sub(spelled, title)


# ---------------------------------------------------------------------------------------------
# Places left open, the document number and the planner's own closing remark.

PLACEHOLDER = re.compile(r"\[(?=[^\[\]\n]*[^\W\d_]{2})[^\[\]\n]{2,40}\](?!\()")
# "Các thông tin về ngày, giờ cần được điền trước khi in": a remark to the user, not content.
REMARK = re.compile(
    r"^(?=.*\b(?:thong tin|noi dung|cho trong|muc|phan)\b)"
    r".*\b(?:can|phai|vui long|hay)\b.*\b(?:dien|bo sung|thay|cap nhat|chinh sua)\b"
    r".*\btruoc khi (?:in|gui|phat hanh|ban hanh|su dung|dung|pho bien|nop|ky)\b"
)


# A document's own number line: "Số: 123/TB-TĐP", also with a year in between.
OWN_NUMBER = re.compile(
    r"^(?P<head>[ \t*_]*Số[ \t]*:[ \t*_]*)(?P<number>\d{0,6})"
    r"(?P<code>[ \t]*/[ \t]*(?:\d{4}[ \t]*/[ \t]*)?[^\W\d_][\w\-]*)",
    re.MULTILINE,
)
OPEN_NUMBER = re.compile(r"^[ \t*_]*(Số[ \t]*:[ \t*_]*…+/[^\s*]+)", re.MULTILINE)
# A law's number is a citation, whichever line it stands on.
LAW_CODE = re.compile(r"NĐ-CP|QH\d|UBTVQH|/\s*TT-|TTLT|QĐ-TTg|NQ-CP")


def without_invented_number(text, source):
    """The text with dots for a document number that is empty or that no source gives.

    Live 2026-12-26 a notice was numbered "123". The number must stand as a number in the source, after "số" or before its code: the
    day in "ngày 8/1" is not where "Số: 01/TB" comes from.
    """
    known = source_fold(flat(source))

    def mend(match):
        number = match["number"].lstrip("0") or "0"
        given = match["number"] and re.search(
            rf"\bso\b[^\d\n]{{0,25}}0*{number}\b"
            rf"|(?<![\d/])0*{number}\s*/\s*(?:\d{{4}}\s*/\s*)?[a-z]",
            known,
        )
        if given or LAW_CODE.search(match["code"]):
            return match[0]
        return f"{match['head']}……{match['code'].lstrip()}"

    return OWN_NUMBER.sub(mend, text)


# "bắt đầu lúc ………………": the words before an open place say what is missing there.
OPEN_PLACE = re.compile(r"(?:[^\s….;,]+[ \t]+){1,5}…{5,}")


def placeholders(texts):
    """The bracketed or dotted places and the open document number of a file, each once."""
    found = {}
    for text in texts:
        found |= dict.fromkeys(m[1] for m in OPEN_NUMBER.finditer(text))
        found |= dict.fromkeys(open_labels(text))
        found |= dict.fromkeys(m[0] for m in PLACEHOLDER.finditer(text))
        found |= dict.fromkeys(
            m[0].rstrip("…") + "……" for m in OPEN_PLACE.finditer(text)
        )
    return list(found)


# "Vui lòng kiểm tra lại ngày tháng trên thông báo gốc": the planner asks its user to check.
CHECK_REMARK = re.compile(
    r"\bkiem tra(?: lai)?\b.*(?:\b(?:thong bao|van ban|yeu cau|tai lieu|noi dung) goc\b"
    r"|\btruoc khi (?:in|phat hanh|ban hanh|su dung|pho bien|gui di|ky)\b)"
)


# "Vui lòng điền ngày và giờ vào các chỗ trống trên trước khi phát hành", on any line.
FILL_REMARK = re.compile(
    r"\bdien\b.*\b(?:cho|o|muc) (?:con )?trong\b.*\btruoc khi (?:in|phat hanh|ban hanh)\b"
)


def without_remark(decoded):
    """The decoded document without the remarks to its user, or None when it has none.

    That is a line that asks to fill in the open places before printing, and a last line about
    the open places of the file or one that asks to check it.
    """
    blocks = decoded.get("blocks") if type(decoded) is dict else None
    if type(blocks) is list:
        kept = [
            block
            for block in blocks
            if type(block) is not dict
            or block.get("type") != "paragraph"
            or not FILL_REMARK.search(fold(block.get("text", "")))
        ]
        if kept and len(kept) < len(blocks):
            decoded = {**decoded, "blocks": kept}
            return without_remark(decoded) or decoded
    if type(blocks) is not list or len(blocks) < 3:
        return None
    last = blocks[-1]
    if type(last) is not dict or last.get("type") != "paragraph":
        return None
    remark = fold(last.get("text", ""))
    if CHECK_REMARK.search(remark):
        return {**decoded, "blocks": blocks[:-1]}
    if not REMARK.search(remark):
        return None
    if not placeholders(content_texts("docx", {"blocks": blocks[:-1]})):
        return None
    return {**decoded, "blocks": blocks[:-1]}


# "1. ", "II. ", "a) " and "2.1. " in front of a heading.
HEADING_MARK = re.compile(r"^(?:\W*(?:\d+(?:\.\d+)*|[IVXivx]+|[a-zđ])[.)]\s+)?\W*")
OWN_HEADING = re.compile(r"\b(?:tieu de|de muc|title|heading)\b")


def _started(text):
    """``text`` with a capital at its start, behind its number; "iPhone" stays."""
    at = HEADING_MARK.match(text).end()
    word = re.match(r"[^\W\d_]+", text[at:])
    if not word or not word[0].islower():
        return text
    return text[:at] + text[at].upper() + text[at + 1 :]


def _right_heading(text, sources, known, pairs_said=()):
    """``text`` with the word a source has where the heading has a mistyped one.

    A measurement of 2026-12-27 had "BIÊN BẢN HOẰP TỔ DÂN PHỐ" over the minutes of a "họp". A
    word is mistyped when the document has it nowhere else, and a source has a close word with
    the same first letter between the same neighbours. One neighbour is not enough: "Giới thiệu
    chung về công ty" became "Giới thiệu công về công ty" in three of three files (2026-12-30).
    """
    words = list(WORD.finditer(text))
    plain = [word[0].lower() for word in words]
    for source in sources:
        # "BIÊN BẢN HOEP TO DAN PHO VE VIET SUA DUONG": the whole line lost its accents.
        pairs = list(zip(map(fold, plain), map(fold, source)))
        same = sum(said == meant for said, meant in pairs)
        if (
            len(plain) == len(source) > TITLE_WORDS
            and plain != source
            and same * 3 >= len(source) * 2
            and all(SequenceMatcher(None, *pair).ratio() > 0.6 for pair in pairs)
        ):
            for word, meant in reversed(list(zip(words, source))):
                shown = same_case([meant], [word[0]])[0]
                text = text[: word.start()] + shown + text[word.end() :]
            return text
    for source in sources:
        # "Thông báo cúp điện tòa THỜI" for "tòa B": right up to a last word that neither the
        # user nor the rest of the document puts there.
        at = len(plain) - 1
        if (
            5 <= at < len(source)
            and plain[:at] == source[:at]
            and plain[at] != source[at]
            and not any(plain[at] in other for other in sources)
            and (plain[at - 1], plain[at]) not in pairs_said
        ):
            shown = same_case([source[at]], [words[at][0]])[0]
            return text[: words[at].start()] + shown + text[words[at].end() :]
    for at in reversed(range(len(words))):
        said = plain[at]
        if said in known:
            continue
        near = {
            source[place]
            for source in sources
            for place in range(len(source))
            if source[place] != said
            and fold(source[place])[0] == fold(said)[0]
            and SequenceMatcher(None, fold(source[place]), fold(said)).ratio() > 0.6
            and len(plain) > 1
            and (not at or (place and source[place - 1] == plain[at - 1]))
            and (
                at + 1 == len(plain)
                or source[place + 1 : place + 2] == plain[at + 1 : at + 2]
            )
        }
        if len(near) == 1:
            start, end = words[at].span()
            text = text[:start] + same_case([*near], [text[start:end]])[0] + text[end:]
    return text


def _opens_page(blocks, title):
    """True when the first block is the document's own title, not one of several chapters."""
    first, *rest = blocks
    if first.get("type") != "heading":
        return False
    words = set(fold(first["text"]).split())
    shared = words & set(re.findall(r"\w+", fold(title).replace("_", " ")))
    return len(shared) * 2 >= len(words) or all(
        block.get("type") != "heading" or block["level"] > first["level"]
        for block in rest
    )


def with_heading_case(decoded, request, capitals):
    """The document with a capital at the start of its headings and its main one in capitals.

    The planner writes headings in small letters, since it misspells Vietnamese capitals: live
    2026-12-27 "THÔNG BÁO VỀ VIỆC SỬ ĐƯỜNG KHU PHỐ". A heading the user gave stays as typed.
    ``capitals`` is for Word, where the title stands large at the top of the page.
    """
    own = flat(request) if OWN_HEADING.search(fold(request)) else ""
    sources = [
        [word.lower() for word in WORD.findall(text)]
        for text in (decoded["title"], read_words(request))
        if not text.isascii()
    ]
    rest = content_texts(
        "docx",
        {"blocks": [b for b in decoded["blocks"] if b.get("type") != "heading"]},
    )
    known = {word for source in sources for word in source}
    body = WORD.findall("\n".join(rest).lower())
    known |= set(body)
    pairs_said = set(zip(body, body[1:]))
    blocks = [
        {
            **block,
            "text": _started(_right_heading(block["text"], sources, known, pairs_said)),
        }
        if block.get("type") == "heading" and flat(block["text"]) not in own
        else block
        for block in decoded["blocks"]
    ]
    if capitals and blocks and _opens_page(blocks, decoded["title"]):
        text = blocks[0]["text"]
        # An English title keeps its small letters.
        if flat(text) not in own and not text.isascii():
            blocks[0] = {**blocks[0], "text": text.upper()}
    return {**decoded, "title": _started(decoded["title"]), "blocks": blocks}


FILE_ORDER = re.compile(
    r"^(?:(?:hãy|giúp (?:tôi|mình)|cho (?:tôi|mình))\s+)*(?:tạo|lập|làm|viết|xuất|soạn)\s+"
    r"(?:(?:cho|giúp) (?:tôi|mình)\s+)?(?:(?:một|1)\s+)?(?:(?:file|tệp|bảng tính)\s+)?"
    r"(?:excel|xlsx)?\s*",
    re.IGNORECASE,
)
TITLE_CHARS = 70
# "Bảng so sánh doanh thu với các cột sau" (live 2026-12-28) leads to a list, not to a name.
LEADS_TO_LIST = re.compile(
    r"\s+(?:(?:với|gồm|có|theo)(?:\s+các)?|các)\s+(?:cột|mục|phần|nội dung|thông tin)"
    r"\s+(?:sau(?: đây)?|như sau|dưới đây)\s*:?$",
    re.IGNORECASE,
)
# "Với các cột" (live 2027-01-01): only the words between a name and its list.
ONLY_LEADS = re.compile(
    r"(?:(?:với|gồm|có|theo)(?:\s+các)?|các)\s+(?:cột|mục|phần|nội dung|thông tin)"
    r"(?:\s+(?:sau(?: đây)?|như sau|dưới đây))?\s*:?",
    re.IGNORECASE,
)


def _lost_accents(title, wordings):
    """True for "Bao cao khau hao thiet bi": words of the request without their accents.

    "Marketing Plan 2027" and a name the user typed that way are no such title.
    """
    words = re.findall(r"[a-z]+", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", title).lower())
    source = " ".join(wordings)
    if title.casefold() in source.casefold() or len(words) < 3:
        return False
    accented = {fold(w) for w in re.findall(r"\w+", source.lower()) if not w.isascii()}
    said = {fold(w) for w in re.findall(r"\w+", source.lower())}
    return any(w in accented for w in words) and sum(w in said for w in words) >= 2


def readable_title(title, *wordings):
    """A workbook title in words; the planner writes some as a file name without accents.

    Measured 2026-12-27: "Dự toán tiệc tất niên" was saved as "Duy_an_tiet_tat_nien_2026". The
    first accented line of the request takes its place, without "Tạo file Excel".
    """
    title = LEADS_TO_LIST.sub("", title) or title
    nameless = ONLY_LEADS.fullmatch(title.strip()) is not None
    if not nameless and (
        not title.isascii() or not ("_" in title or _lost_accents(title, wordings))
    ):
        return title
    for wording in wordings:
        line = next((line for line in wording.splitlines() if line.strip()), "")
        line = FILE_ORDER.sub("", " ".join(line.split()))
        line = re.split(
            r"[.:;,(]| - | gồm | có (?:cột|bảng)| và (?:viết|tạo|làm)", line
        )[0]
        line = LEADS_TO_LIST.sub("", line.strip())
        words = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", title).lower()
        shared = set(re.findall(r"[a-z]+", words)) & set(fold(line).split())
        if len(shared) < 2 and "_" not in title and not nameless:
            # "Chào bạn, mình cần theo dõi công nợ" starts with a greeting.
            continue
        if re.match(
            r"(?:(?:bảng|tệp|file|trang)(?: tính| excel)? )?(?:với|gồm|bao gồm|có)\b",
            line.lower(),
        ):
            # "Tạo tệp Excel với các trang tính sau: …" names no subject (live 2027-01-02).
            continue
        if re.match(
            r"(?:từ|theo|dựa|với|cho) (?:\w+ ){1,4}?(?:đó|trên|này|vừa rồi)(?!\w)",
            line.lower(),
        ):
            # "Làm tệp Excel từ kết quả đó kèm biểu đồ" (measured 2027-01-02).
            continue
        if 2 <= len(line.split()) and len(line) <= TITLE_CHARS and not line.isascii():
            return _started(line)
    return title.replace("_", " ")


# Words of a letter, a petition or a notice, never of a table.
LETTER_WORDS = re.compile(
    r"\bkinh (?:gui|moi|trinh)\b|\btran trong\b|\bcong hoa xa hoi chu nghia\b"
)


def _is_letter(sheet):
    """True for a sheet that is only the text of a letter: no number, one row or one column."""
    rows = [
        [
            cell
            for cell in (c.get("value") if type(c) is dict else c for c in row)
            if cell not in (None, "")
        ]
        if not any(type(c) is dict and c.get("formula") for c in row)
        else [0]
        for row in sheet["rows"]
    ]
    rows = [row for row in rows if row]
    cells = [cell for row in rows for cell in row]
    return (
        len(cells) >= 3
        and all(type(cell) is str for cell in cells)
        and (len(rows) == 1 or all(len(row) == 1 for row in rows))
        and len(LETTER_WORDS.findall(fold("\n".join(cells)))) >= 1
    )


def without_letter_sheets(plan):
    """The workbook without a sheet that repeats the document the user gets as another file.

    Measured 2026-12-28: "tờ trình … và file Excel dự toán" gave a workbook whose first sheet
    was the petition, squeezed into one row, although the planner was told to leave it out.
    """
    sheets = plan["sheets"]
    kept = [sheet for sheet in sheets if not _is_letter(sheet)]
    if len(kept) == len(sheets) or not any(
        max(map(len, sheet["rows"]), default=0) > 1 for sheet in kept
    ):
        return plan
    gone = [sheet["name"] for sheet in sheets if sheet not in kept]
    formulas = str(kept)
    if any(f"{name}!" in formulas or f"{name}'!" in formulas for name in gone):
        return plan
    return {**plan, "sheets": kept}


def _joined(value):
    """A text on one line; any other value is left for the plan check."""
    return " ".join(value.split()) if type(value) is str and "\n" in value else value


def one_line_titles(decoded):
    """The decoded plan with each title, heading and table header on one line.

    CORE wrote the heading "THÔNG BÁO SỐ 45/TB-TDP\\nHỌP TỔ DÂN PHỐ", and that line break alone
    refused the whole file in 5 of 22 runs (2026-12-26).
    """
    mended = {**decoded, "title": _joined(decoded.get("title"))}
    for name, field in (("blocks", "text"), ("slides", "title")):
        if type(decoded.get(name)) is not list:
            continue
        mended[name] = [
            {**item, field: _joined(item.get(field))}
            if type(item) is dict
            and (name == "slides" or item.get("type") == "heading")
            and field in item
            else {**item, "header": [_joined(cell) for cell in item["header"]]}
            if type(item) is dict and type(item.get("header")) is list
            else item
            for item in decoded[name]
        ]
    if "title" not in decoded:
        del mended["title"]
    return mended


PROPOSED = "Trong đó, phần này do bạn tự đề xuất, người dùng chưa cho: "
PROPOSED_END = ". Hãy nói rõ để người dùng kiểm tra lại trước khi dùng."
PROPOSED_PLACES = "Địa điểm do bạn tự đề xuất, người dùng chưa cho: "
PROPOSED_DUTIES = "Người, đơn vị phụ trách do bạn tự đề xuất, người dùng chưa cho: "
PROPOSED_WEEKDAYS = "Thứ trong tuần do bạn tự đề xuất, người dùng chưa cho: "
PROPOSED_FIGURES = "Số liệu do bạn tự đặt, không có nguồn: "
PROPOSED_DETAILS = "Chi tiết khác do bạn tự đặt, người dùng chưa cho: "


# Shown to the user as it stands (knowledge.with_notes), whoever words the answer.
UNSOURCED_PEOPLE = "Tên người chưa thấy trong nguồn đã đọc ở lượt này, "


def unsourced_lines(names):
    """What the user is told about person names no source of the turn gives (ADR-203 §23)."""
    if not names:
        return []
    shown = "; ".join(f"“{name}”" for name in names[: SHOWN * 2])
    more = len(names) - SHOWN * 2
    return [
        f"{UNSOURCED_PEOPLE}bạn kiểm tra lại: {shown}"
        + (f" và {more} tên khác." if more > 0 else ".")
    ]


def proposed_in(observation, lead=PROPOSED):
    """What the ``event_lines`` of an observation call proposed under ``lead``, in order."""
    found = re.findall(
        rf"^{re.escape(lead)}(.+){re.escape(PROPOSED_END)}$", observation, re.MULTILINE
    )
    return list(dict.fromkeys(item for line in found for item in line.split("; ")))


def figure_lines(figures):
    """What the answer is told about the figures of a file that no source gives."""
    if not figures:
        return []
    return [PROPOSED_FIGURES + "; ".join(figures[:SHOWN]) + PROPOSED_END]


BORROWED = "Lấy từ trang web của nơi khác, người dùng chưa cho: "


def borrowed_lines(lines):
    """What the answer is told about the user's own affairs that a web page gave."""
    if not lines:
        return []
    shown = [line.replace("; ", ", ") for line in lines[: SHOWN * 2]]
    return [BORROWED + "; ".join(shown) + PROPOSED_END]


def detail_lines(details):
    """What the answer is told about the details the shared check found (ADR-233)."""
    if not details:
        return []
    shown = [detail.replace("; ", ", ") for detail in details[: SHOWN * 2]]
    return [PROPOSED_DETAILS + "; ".join(shown) + PROPOSED_END]


def weekday_lines(days):
    """What the answer is told about the days of the week that no source names."""
    if not days:
        return []
    return [PROPOSED_WEEKDAYS + "; ".join(days[:SHOWN]) + PROPOSED_END]


def duty_lines(duties):
    """What the answer is told about the people in charge that no source names."""
    if not duties:
        return []
    return [PROPOSED_DUTIES + "; ".join(duties[:SHOWN]) + PROPOSED_END]


def event_lines(lines, made_up, places=()):
    """What the answer is told about the time and place a notice gives."""
    named = (
        [PROPOSED_PLACES + "; ".join(places[:SHOWN]) + PROPOSED_END] if places else []
    )
    if not lines:
        return named
    told = [
        "Tệp ĐÃ ghi thời gian, địa điểm: "
        + "; ".join(f"“{line}”" for line in lines)
        + ". Nếu nhắc đến thì nêu đúng như vậy; không nói là chưa điền."
    ]
    if made_up:
        told.append(PROPOSED + "; ".join(made_up[:SHOWN]) + PROPOSED_END)
    return told + named


def review_lines(
    plan, faults=(), missing=(), open_places=(), deadlines=(), sums=(), people=()
):
    """What the answer is told about the faults that stay in the stored file."""
    lines = []
    if faults:
        shown = "; ".join(
            f"{plan['sheets'][fault.sheet]['name']}!{fault.cell} "
            f"({fault.reads} {FAULT_REASONS_VI[fault.why]})"
            for fault in faults[:SHOWN]
        )
        more = f" và {len(faults) - SHOWN} ô khác" if len(faults) > SHOWN else ""
        lines.append(
            f"CẢNH BÁO: {len(faults)} công thức có thể cho kết quả sai: {shown}{more}. Hãy "
            "nói rõ điều này; không nói công thức đã đúng."
        )
    if missing:
        lines.append(
            "Chi tiết người dùng đã cho nhưng tệp chưa có: "
            + "; ".join(missing)
            + ". Hãy nói rõ là chưa có; không nói tệp đã ghi các chi tiết này."
        )
    if sums:
        lines.append(
            "Số tiền trong tệp do bạn tự đặt, người dùng chưa cho: "
            + "; ".join(sums[:SHOWN])
            + ". Hãy nói rõ để người dùng sửa lại trước khi dùng."
        )
    if people:
        lines.append(
            "Tên người trong tệp do bạn tự đặt, người dùng chưa cho: "
            + "; ".join(people[:SHOWN])
            + ". Hãy nói rõ để người dùng thay bằng tên thật."
        )
    if deadlines:
        lines.append(
            "Thời hạn trong tệp do bạn tự đặt, người dùng chưa cho: "
            + "; ".join(deadlines[:SHOWN])
            + ". Hãy nói rõ để người dùng kiểm tra lại."
        )
    if open_places:
        shown = "; ".join(place[:LABEL_CHARS] for place in open_places[: SHOWN * 2])
        more = len(open_places) - SHOWN * 2
        lines.append(
            f"Chỗ còn để trống trong tệp: {shown}"
            + (f" và {more} chỗ khác" if more > 0 else "")
            + ". Hãy nêu ngắn gọn để người dùng điền."
        )
    return lines


def repeated_points(plan):
    """The titles of slides with the same point twice, a letter or number before it aside.

    Measured 2026-12-29: two questions of a quiz had "Cá heo" for all four choices.
    """
    titles = []
    for slide in plan["slides"]:
        points = [
            fold(re.sub(r"^\s*(?:[A-Ha-h]|\d{1,2})[.):]\s*", "", point))
            for point in slide.get("bullets") or ()
        ]
        # Lines left open for the user, "1. ……" and "2. ……", are no repetition: they had a whole
        # deck planned twice, in 112 seconds.
        points = [point for point in points if re.search(r"\w", point)]
        if len(set(points)) < len(points):
            titles.append(slide["title"])
    return titles
