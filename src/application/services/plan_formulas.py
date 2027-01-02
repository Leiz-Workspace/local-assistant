"""Repair workbook formulas from the shape of the table they stand in (ADR-233).

The planner names a cell better than it counts columns. Measured 2026-12-27: two of six
workbooks with calculations subtracted one deduction twice or kept a formula as text, because
"[@Số tiền gửi]" named a row and not a column.

Pure functions on the decoded plan, before it is checked: no store, no logging, no I/O.
"""

from __future__ import annotations

import copy
import re
import unicodedata

from src.application.services.file_claim_guard import fold
from src.application.services.vietnamese_money import amounts
from src.application.services.office_plan_contract import (
    TITLE_CHARS,
    OfficePlanError,
    check_formula,
    column_letters,
    column_number,
)

NOT_COUNTED = "Chưa tính được"
# The longest name of a sheet that Excel takes.
SHEET_CHARS = 31
# "[@Name]", "[@[Name (đ)]]", "[Name]", "Bảng1[Name]" and "Bảng1[@Name]". A number or a path in
# the brackets, or a "!" before them, may mean another workbook, so it is no name.
COLUMN_NAME = re.compile(
    r'(?P<string>"(?:[^"]|"")*")'
    r"|(?P<sheet>!)?(?<![\w.$'\]:])(?:[^\W\d]\w*)?"
    r"\[(?P<own>@?)\[?(?P<name>[^\[\]'@#|\\!]*[^\W\d][^\[\]'@#|\\!]*)\]{1,2}(?P<tail>\))?(?![\w'!])"
)
PAIR_IN_BRACKETS = re.compile(r"\[@\[([^\[\]]+)\]\s*([-+*/])\s*@\[([^\[\]]+)\]\]")
AT_OUTSIDE = re.compile(r"(?<![\[\w])@\[([^\[\]]+)\]")
# "[^Số dư]" is the cell of the row above. Without a way to write it, plans of 2026-12-27 made
# up "[@Số dư]-1]" and "OFFSET(CELL(ROW()-1,2),1,0)" and the user got no file.
ROW_ABOVE = re.compile(
    r"\[@?\[?\^\[{0,2}@?([^\[\]'@#|\\!^]+)\]{1,3}|\[@\[?([^\[\]'@#|\\!^]+)\]{1,2}-1\]"
    # "=^[[Số dư]]": no number stands before the "^", so it is no power.
    r"|(?<=[=(+*/,;-])\^\[{1,3}@?([^\[\]'@#|\\!^]+)\]{1,3}"
)
# "PREV([@Doanh số])" is no function of a workbook: the text stood in five cells (2026-12-30).
PREVIOUS = re.compile(
    r"\b(?:PREV|PREVIOUS|LAG|ABOVE|PRIOR|PREVROW)\(\s*(?:\[@\[?(?P<name>[^\[\]'@#|\\!^]+)\]{1,2}"
    r"|\$?(?P<column>[A-Z]{1,2})\$?(?P<row>\d{1,5}))\s*(?:[,;]\s*-?1\s*)?\)",
    re.IGNORECASE,
)
# A value that is meant as a formula, whatever is wrong with it.
UNREAD = re.compile(r"\s*=[^=]*(?:[A-Za-z_]+\d*\s*\(|\$?[A-Z]{1,2}\$?\d|\[)")
SELF_NAME = re.compile(r"(?<![\w.$'\]:])\[@\[?([^\[\]'@#|\\!^]+)\]{1,2}(?!\s*:|\])")
# Rows that add something up or take a percentage of it.
# Without accents "công nợ" starts like "cộng", "thuê" is "thuế" and "vật tư" holds "VAT".
SUMMARY_NAME = re.compile(
    r"^(?:tong|tam tinh)\b|^cong(?: (?:tien|chi phi|phan|muc|nhom)\b.*)?$|"
    r"^(?:chi phi |thue )?(?:du phong|phat sinh|vat(?! (?:tu|lieu|dung|pham))|gtgt|chiet khau|"
    r"giam gia)\b|^thue(?: \W*\d.*)?$|^phi (?:phuc vu|dich vu|quan ly)\b"
)
RATED_TITLE = re.compile(
    r"^(?:tiền )?(?:thuế|vat|gtgt|phí|chiết khấu|giảm giá|dự phòng|phát sinh|chi phí phát sinh|"
    r"bảo hiểm|bhxh|bhyt|bhtn)\b"
)
INSURANCE = re.compile(r"^(?:tien )?(?:bao hiem|bhxh|bhyt|bhtn)\b")
WAGE = re.compile(r"^(?:tong )?(?:luong|thu nhap|phu cap|hoa hong|thuong)\b")
NO_RATE = re.compile(r"\b(?:sau|truoc|gom|ty le|muc|toi da|toi thieu|tang|den|tu)\b")
NAME = r"\[@\[?[^\[\]'@#|\\!^]+\]{1,2}"
TWO_NAMES = re.compile(rf"={NAME}\*{NAME}")
PRODUCT = re.compile(rf"=(?:{NAME}|[A-Z]+\d+)\*(?:{NAME}|[A-Z]+\d+|[\d.]+%?)")
ONE_AND_RATE = re.compile(
    r"(?<![\w.])(?P<sign>1\s*[+-]\s*)\[@\[?(?P<name>[^\[\]'@#|\\!^]+)\]{1,2}"
)
INPUT = re.compile(r"^(?:don gia|gia(?: ban| tien| mua)?|so luong|sl)(?: \([^)]*\))?$")
# "[@Số tiền]" alone inside "Số tiền": the planner's way to leave a cell to the user.
OWN_INPUT = re.compile(r"=\s*>?\s*@?\[{1,2}@?\[?([^\[\]'@#|\\!^]+)\]{1,3}\s*")
# A balance or a running total goes on from the row above.
RUNNING = re.compile(r"\b(?:so du|du (?:no|dau|cuoi)|luy ke|tich luy|cong don|ton)\b")
INPUT_TITLE = re.compile(
    r"^(?:don gia|gia(?: ban| tien| mua)?|so (?:luong|tien)|sl|chi phi|kinh phi|du toan)\b"
)
ROW_RANGE = re.compile(
    r"\[@\[?([^\[\]'@#|\\!]+)\]{1,2}\s*:\s*\[@\[?([^\[\]'@#|\\!]+)\]{1,2}"
)
CELL = re.compile(r"\$?([A-Z]{1,2})\$?(\d{1,5})")
REMARK_TITLE = re.compile(r"\b(?:ghi chu|luu y|note)\b")
PLAIN_RESULT = re.compile(
    r"\W*(?:tong(?: cong)?|cong|trung binh(?: cong)?|binh quan)\W*"
)
COLUMN_RESULT = re.compile(
    r"=\s*(SUM|AVERAGE|MAX|MIN)\(\s*([A-Z]{1,2})(\d+)\s*:\s*([A-Z]{1,2})(\d+)\s*\)\s*"
)
SHARE = re.compile(
    r"=\s*(?P<part>[A-Z]{1,2})(?P<row>\d+)\s*/\s*SUM\(\s*\$?(?P<column>[A-Z]{1,2})\$?(?P<first>\d+)"
    r"\s*:\s*\$?(?P<other>[A-Z]{1,2})\$?(?P<last>\d+)\s*\)(?P<rest>(?:\s*\*\s*100)?)\s*"
)
DEFAULT_SHEET = re.compile(r"(?:sheet|trang)\s*(\d{1,2})", re.IGNORECASE)
# The ranges of these functions may hold text: "SUMIF([Phần],"Phần thô",[Thành tiền])".
OVER_ANY = re.compile(r"\b(?:SUMIFS?|COUNTIFS?|AVERAGEIFS?)\([^()]*$", re.IGNORECASE)
OVER_COLUMN = re.compile(r"\b(?:SUM|AVERAGE|MAX|MIN|COUNT|COUNTA)\(\s*$", re.IGNORECASE)

CHAIN = re.compile(r"=\s*[A-Z]{1,2}\d+(?:\s*[+-]\s*[A-Z]{1,2}\d+)+\s*")
SUM_OF = re.compile(r"=\s*SUM\(\s*([A-Z]{1,2})(\d+)\s*:\s*([A-Z]{1,2})(\d+)\s*\)\s*")
TERM = re.compile(r"([+-]?)\s*([A-Z]{1,2}\d+)")


def value_of(cell):
    """The plain value of a decoded cell."""
    return cell.get("value") if type(cell) is dict else cell


def formula_of(cell):
    """The formula text of a decoded cell from either slot, or None."""
    formula = cell.get("formula") if type(cell) is dict else None
    if type(formula) is str and formula.strip():
        return "=" + formula.strip().removeprefix("=")
    value = value_of(cell)
    return value.strip() if type(value) is str and value.strip()[:1] == "=" else None


def name_of(cell):
    """The folded text of a cell that holds a plain name, or an empty string."""
    value = value_of(cell)
    if type(value) is not str or formula_of(cell) is not None:
        return ""
    return " ".join(fold(value).split())


def with_formula(cell, formula):
    """The cell with ``formula`` and its own style."""
    style = dict(cell) if type(cell) is dict else {}
    style.pop("value", None)
    return {**style, "formula": formula}


def bare(name):
    """A folded name without its unit and without punctuation."""
    short = re.sub(r"\([^)]*\)", " ", name)
    return " ".join(re.findall(r"\w+", short)) or " ".join(re.findall(r"\w+", name))


def same_name(names, wanted):
    """The one place in ``names`` that ``wanted`` means, or None.

    The planner drops a unit or a word of the header it names: "[@Giảm giá]" for
    "Giảm giá (%)". Each step needs exactly one match.
    """
    wanted = " ".join(fold(wanted).split())
    for close in (
        lambda name: name == wanted,
        lambda name: bare(name) == bare(wanted),
        lambda name: f" {bare(wanted)} " in f" {bare(name)} ",
        lambda name: f" {bare(name)} " in f" {bare(wanted)} ",
    ):
        places = [place for place, name in enumerate(names) if name and close(name)]
        if places:
            return places[0] if len(places) == 1 else None
    return None


def header_above(rows, row):
    """The index of the nearest row above ``row`` that holds two names or more and no number."""
    for above in range(min(row, len(rows)) - 1, -1, -1):
        cells = rows[above]
        if sum(1 for cell in cells if name_of(cell)) >= 2 and not any(
            is_number(cell) or formula_of(cell) for cell in cells
        ):
            return above
    return None


def row_name(cells, column):
    """The name of a row: its first cell, or for a summary row its first text before ``column``.

    Such a row often leaves the column of numbers blank: "", "VAT (8%)", ...
    """
    if not cells or name_of(cells[0]):
        return name_of(cells[0]) if cells else ""
    name = first_text(cells, column)
    return name if SUMMARY_NAME.search(name) else ""


def first_text(cells, column):
    """The first text of a row before ``column``."""
    return next((name_of(cell) for cell in cells[:column] if name_of(cell)), "")


def row_labelled(rows, row, column, name, any_text=False):
    """The cell of ``column`` in the one row above that is called exactly ``name``, or None.

    With ``any_text``, for a name that no column has, the first text of any row counts.
    """
    wanted = bare(" ".join(fold(name).split()))
    named = first_text if any_text else row_name
    places = [
        place
        for place, cells in enumerate(rows[:row])
        if column and bare(named(cells, column)) == wanted
    ]
    if len(places) != 1:
        return None
    cells = rows[places[0]]
    cell = cells[column] if column < len(cells) else None
    if (any_text or not name_of(cells[0])) and not (
        is_number(cell) or formula_of(cell)
    ):
        # A row of settings may hold its one number in another column.
        held = [
            other
            for other, value in enumerate(cells)
            if is_number(value) or formula_of(value)
        ]
        if not any_text or len(held) != 1:
            return None
        column = held[0]
    return f"{column_letters(column + 1)}{places[0] + 1}"


def named_cells(rows, row, column, name, own, over):
    """The A1 cell or range ``name`` means in the formula at ``row``, ``column``, or None."""
    header = header_above(rows, row)
    if header is not None:
        place = same_name([name_of(cell) for cell in rows[header]], name)
        if place is not None:
            letters = column_letters(place + 1)
            beside = rows[row][place] if place < len(rows[row]) else None
            here = place != column and (is_number(beside) or formula_of(beside))
            label = own and not here and row_labelled(rows, row, column, name)
            if label:
                return label
            if own and here:
                return f"{letters}{row + 1}"
            if over or not own:
                last = header
                while last + 1 < row and place < len(rows[last + 1]):
                    cell = rows[last + 1][place]
                    if not (is_number(cell) or formula_of(cell)):
                        break
                    last += 1
                if last > header:
                    return f"{letters}{header + 2}:{letters}{last + 1}"
            if place != column:
                return f"{letters}{row + 1}"
    # A table of one row further up: "Số tiền gửi | Kỳ hạn" over "100000000 | 12".
    while header is not None:
        first, header = header, header_above(rows, header)
        if header is None:
            break
        place = same_name([name_of(cell) for cell in rows[header]], name)
        values = [
            other
            for other in range(header + 1, first)
            if place is not None and place < len(rows[other])
            if is_number(rows[other][place]) or formula_of(rows[other][place])
        ]
        # A row with a cell left out holds its numbers under the wrong titles.
        if len(values) == 1 and len(rows[values[0]]) == len(rows[header]):
            return f"{column_letters(place + 1)}{values[0] + 1}"
    # The first cell of a row names the row: "Số tiền gửi | 100000000".
    labels = [
        row_name(cells, column) if other != row and len(cells) > column else ""
        for other, cells in enumerate(rows)
    ]
    place = same_name(labels, name) if column else None
    if place is None:
        return row_labelled(rows, row, column, name, any_text=True)
    return f"{column_letters(column + 1)}{place + 1}"


def column_above(rows, row, name):
    """The rows of the table above ``row`` in the column ``name``, up to its first total."""
    header = header_above(rows, row)
    if header is None:
        return None
    place = same_name([name_of(cell) for cell in rows[header]], name)
    last = header
    while last + 1 < row and not TOTAL_ROW.search(
        next((name_of(cell) for cell in rows[last + 1] if name_of(cell)), "")
    ):
        last += 1
    if place is None or last == header:
        return None
    letters = column_letters(place + 1)
    return f"{letters}{header + 2}:{letters}{last + 1}"


def with_quoted_criteria(formula):
    """A criterion in its quotes: "=SUMIF(D:D,<>)" is an error in Excel (live 2027-01-02)."""
    return re.sub(r",\s*((?:<>|[<>]=?)\s*\d*(?:\.\d+)?)\s*(?=[,)])", r',"\1"', formula)


def with_bare_titles(rows, row, formula, names):
    """ "=(Toán+Văn)/2" with each title as the cell of its row, "[@Toán]".

    Only for a formula that can not be read as it is: the averages of five pupils all said
    "Chưa tính được" (live 2027-01-02).
    """
    header = header_above(rows, row)
    if header is None or '"' in formula or "[" in formula:
        return formula
    try:
        check_formula(formula, names)
    except OfficePlanError:
        pass
    else:
        return formula
    titles = {str(value_of(cell) or "").strip() for cell in rows[header]}
    titles = {
        t for t in titles if re.fullmatch(r"[^\W\d_][^()+*/^&=<>,;:!\[\]{}@'-]+", t)
    }
    if not titles:
        return formula
    told = "|".join(map(re.escape, sorted(titles, key=len, reverse=True)))
    return re.sub(rf"(?<![\w.$!])({told})(?![\w.!]|\s*\()", r"[@\1]", formula)


def with_cell_before(row, formula):
    """ "=(B4-B2:B3)/B2:B3" with the cell right above: what the quarter before brought in.

    The plan named the column alone for it, and the growth of the third quarter was an error
    (live 2027-01-02).
    """
    formula = re.sub(r"\bLAG\(([^(),]+)\)", r"\1", formula)
    grown = re.search(
        rf"(?<![A-Z$:])([A-Z]{{1,3}}){row + 1}\s*[-/]\s*\(?(?:\1)\d+:(?:\1){row}\b",
        formula,
    )
    if not grown:
        return formula
    return re.sub(
        rf"(?<![A-Za-z]\()(?<![A-Z$]){grown[1]}\d+:{grown[1]}{row}\b",
        f"{grown[1]}{row}",
        formula,
    )


def without_first_growth(rows):
    """Empty the growth of the first row, which read the title above it: an error in Excel."""
    for row in range(1, len(rows)):
        for column, cell in enumerate(rows[row]):
            text = (formula_of(cell) or "").replace("$", "")
            for letters in set(
                re.findall(
                    rf"(?<![A-Z:])([A-Z]{{1,3}}){row + 1}\s*-\s*(?:\1){row}\b(?!:)",
                    text,
                )
            ):
                place = column_number(letters) - 1
                above = rows[row - 1][place] if place < len(rows[row - 1]) else None
                own = rows[row][place] if place < len(rows[row]) else None
                title = type(value_of(above)) is str and not formula_of(above)
                if (
                    title
                    and (is_number(own) or formula_of(own))
                    and "IF(ISTEXT" not in text
                ):
                    rows[row][column] = None


def repeats(formula, row, last):
    """The column a cell of the last column repeats or adds up so far, or None."""
    one = re.fullmatch(rf"=(?:SUM\()?([A-Z]{{1,3}}){row}\)?", formula)
    so_far = re.fullmatch(rf"=SUM\(([A-Z]{{1,3}})2:(?:\1)(?:{row})\)", formula)
    added = re.fullmatch(rf"={last}{row - 1}\+([A-Z]{{1,3}}){row}", formula)
    found = one or so_far or added
    return found[1] if found else None


def without_chart_columns(sheet):
    """Take out a column called “Biểu đồ …”: the chart is drawn, no cell can hold it.

    Measured 2027-01-02: such a column said the wages of all three beside each of them.
    """
    rows = sheet["rows"]
    for at in range(len(rows[0]) - 1 if rows else -1, 0, -1):
        title = fold(str(value_of(rows[0][at]) or "")).strip()
        body = [row[at] for row in rows[1:] if at < len(row)]
        if not re.match(r"(?:bieu do|chart)\b", title) or any(map(is_number, body)):
            continue
        rest = [
            formula_of(c) or "" for row in rows for c in (*row[:at], *row[at + 1 :])
        ]
        for chart in sheet.get("charts") or ():
            rest += [str(chart.get("data")), str(chart.get("categories"))]
        letters = re.findall(r"(?<![A-Za-z])\$?([A-Z]{1,3})(?=\$?\d|:)", " ".join(rest))
        if all(column_number(one) <= at for one in letters):
            for row in rows:
                del row[at : at + 1]


def read_from_afar(name, letters, height, others):
    """Whether another sheet reads this column of the sheet ``name``, or past its last row."""
    texts = [formula_of(c) or "" for s in others for row in s["rows"] for c in row]
    for chart in (c for s in others for c in s.get("charts") or ()):
        texts += [str(chart.get("data")), str(chart.get("categories"))]
    place = re.compile(
        # The planner may call the first sheet "Sheet1".
        rf"(?:{re.escape(name)}|(?:sheet|trang) ?\d+)'?!([A-Z]{{1,3}})(\d*)(?::([A-Z]{{1,3}})(\d*))?",
        re.IGNORECASE,
    )
    for text in texts:
        for first, start, last, end in place.findall(text.replace("$", "")):
            if letters in (first.upper(), last.upper()) or (last and not end):
                return True
            # "COUNTA('Bảng'!A2:A100)" would count a new row too.
            if int(end or start or 0) > height:
                return True
    return False


def with_named_sum(sheet):
    """A last row that is one sum in the column of the names gets a name, or goes.

    Measured 2027-01-02: "=SUM(D2:D6)" stood as the sixth pupil, and the chart drew it.
    """
    rows = sheet["rows"]
    if len(rows) < 4 or not rows[-1]:
        return
    cells, names = rows[-1], [row[0] if row else None for row in rows[:-1]]
    found = re.fullmatch(
        r"=SUM\(([A-Z]{1,3})(\d+):\1(\d+)\)",
        (formula_of(cells[0]) or "").replace("$", ""),
    )
    if (
        not found
        or any(formula_of(c) or value_of(c) not in (None, "") for c in cells[1:])
        or not all(
            type(value_of(name)) is str and not formula_of(name) for name in names
        )
        or int(found[3]) >= len(rows)
    ):
        return
    place = column_number(found[1]) - 1
    if not 0 < place < len(rows[0]):
        return
    title, height = fold(str(value_of(rows[0][place]) or "")), len(rows)
    for chart in sheet.get("charts") or ():
        for key in ("data", "categories"):
            # The chart ended with this row.
            if type(chart.get(key)) is str:
                ended = rf"(:\$?[A-Z]{{1,3}}\$?){height}$"
                chart[key] = re.sub(ended, rf"\g<1>{height - 1}", chart[key])
    if re.search(r"\b(?:trung binh|tb|diem|average|mean)\b", title):
        # Averages add up to nothing.
        rows.pop()
        return
    total = [None] * max(len(cells), place + 1)
    total[0], total[place] = "Tổng cộng", cells[0]
    rows[-1] = total


def without_zero_sums(decoded):
    """The plan without the zeros of a row “Tổng” under a count or the price of one.

    Measured twice 2027-01-02: 0 and 0 stood under the wages of a day and the days. Once the
    totals are counted, so that no sum is lost.
    """
    if type(decoded) is not dict or type(decoded.get("sheets")) is not list:
        return decoded
    decoded = copy.deepcopy(decoded)
    for sheet in decoded["sheets"]:
        rows = sheet.get("rows") if type(sheet) is dict else None
        if type(rows) is not list or len(rows) < 3 or not rows[-1]:
            continue
        if not all(type(row) is list for row in rows) or not TOTAL_ROW.search(
            name_of(rows[-1][0])
        ):
            continue
        texts = [(formula_of(cell) or "").replace("$", "") for cell in rows[-2]]
        products = [
            re.fullmatch(r"=([A-Z]{1,3})\d+\*([A-Z]{1,3})\d+", text) for text in texts
        ]
        for letters in {one for made in products if made for one in made.groups()}:
            at = column_number(letters) - 1
            if at and at < len(rows[-1]) and is_number(rows[-1][at]):
                if value_of(rows[-1][at]) == 0:
                    rows[-1][at] = None
    return decoded


def with_own_total(rows, row, column, formula):
    """A share divided by the last part itself where the whole is meant.

    Measured 2027-01-02: "=B2/$B$5" gave class D, the last of four, 100 %.
    """
    found = re.fullmatch(
        r"=([A-Z]{1,2})(\d+)/\$?([A-Z]{1,2})\$?(\d+)((?:\*100%?)?)",
        formula.replace(" ", ""),
    )
    if not found or found[1] != found[3]:
        return formula
    header = header_above(rows, row)
    title = title_of(rows, row, column)
    # "% giá vốn" names what each row is compared with.
    if not re.fullmatch(r"(?:ty trong|ty le|phan tram|co cau)?\W*", title) or not title:
        return formula
    part, last = column_number(found[1]) - 1, int(found[4])
    body = rows[header + 1 :] if header is not None else []
    if (
        int(found[2]) != row + 1
        or last != len(rows)
        or len(body) < 2
        or not all(part < len(cells) and is_number(cells[part]) for cells in body)
        # "=B6/B6" of the last row is this same mistake, and a last row "Tổng" is none.
        or any(TOTAL_ROW.search(name_of(cell)) for cell in rows[-1] if name_of(cell))
    ):
        return formula
    values = [value_of(cells[part]) for cells in body]
    if values[-1] >= max(values[:-1]):
        # "Sĩ số lớp" or "Doanh thu" may be the whole; what is less than a part is not.
        return formula
    area = f"{found[1]}${header + 2}:{found[1]}${last}"
    return f"={found[1]}{found[2]}/SUM({area}){found[5]}"


def without_copied_total(sheet):
    """Take out a last column “Tổng” that only says the column before it once more.

    Measured twice 2027-01-02: 25 | 25, 30 | 30, … beside the pupils of each class.
    """
    rows = sheet["rows"]
    last = len(rows[0]) - 1 if rows else 0
    if last < 2 or len(rows) < 3 or any(len(row) != last + 1 for row in rows):
        return
    title = fold(str(value_of(rows[0][last]) or "")).strip()
    before, own = column_letters(last), column_letters(last + 1)
    body = [(formula_of(row[last]) or "").replace("$", "") for row in rows[1:]]
    copied = [text == f"={before}{line}" for line, text in enumerate(body, 2)]
    # Without a last row that adds up the column before it, this is the only total.
    summed = (formula_of(rows[-1][last - 1]) or "").replace("$", "")
    if (
        title not in ("tong", "tong cong", "total")
        or not all(copied[:-1])
        or not re.fullmatch(rf"=SUM\({before}\d+:{before}\d+\)", summed)
    ):
        return
    if not copied[-1] and not re.fullmatch(rf"=SUM\({own}\d+:{own}\d+\)", body[-1]):
        return
    rest = [formula_of(cell) or "" for row in rows for cell in row[:last]]
    for chart in sheet.get("charts") or ():
        rest += [str(chart.get("data")), str(chart.get("categories"))]
    if not any(re.search(rf"(?<![A-Z]){own}\$?(?:\d|:)", text) for text in rest):
        for row in rows:
            row.pop()


def with_total_row(sheet, others=()):
    """Turn a last column "Tổng" that repeats or adds up one before it into a last row.

    Live 2027-01-02: six months had "=SUM(B2)", "=SUM(B3)", … or "=C2+B3", and no total row.
    ``others`` are the other sheets of the workbook.
    """
    rows = sheet["rows"]
    if len(rows) < 3 or len({len(row) for row in rows}) != 1 or len(rows[0]) < 3:
        return
    title = fold(str(value_of(rows[0][-1]) or "")).strip()
    if not re.match(r"(?:tong|total)\b", title) or re.search(
        r"\b(?:tich luy|luy ke|cong don|den nay|cumulative|running)\b", title
    ):
        return
    # The table has its last row already, in whichever cell it is named.
    if any(
        re.match(
            r"\W*(?:tong|cong|ca nam|ca ky|trung binh|binh quan|total|average)\b",
            fold(cell),
        )
        for cell in map(value_of, rows[-1])
        if type(cell) is str
    ) or any(re.match(r"=SUM\(", formula_of(c) or "") for c in rows[-1][:-1]):
        return
    last = column_letters(len(rows[0]))

    def read_by(row):
        """The formula of the last cell, without the name of this very sheet."""
        text = (formula_of(row[-1]) or "").replace("$", "")
        return text.replace(f"'{sheet['name']}'!", "").replace(f"{sheet['name']}!", "")

    found = [
        repeats(read_by(row), place, last) for place, row in enumerate(rows[1:], 2)
    ]
    same = {read_by(row) for row in rows[1:]}
    whole = re.fullmatch(
        rf"=SUM\(([A-Z]{{1,3}})2:(?:\1)(?:{len(rows)})\)", next(iter(same), "")
    )
    if len(same) == 1 and whole:
        # "Tổng quỹ lương" said the wages of all four beside each of them.
        found = [whole[1]] * (len(rows) - 1)
    if found[0] is None and is_number(rows[1][-1]):
        # The first month is typed once more.
        first = [c for c in range(1, len(rows[0]) - 1) if rows[1][c] == rows[1][-1]]
        found[0] = column_letters(first[0] + 1) if first else None
    if None in found or len(set(found)) != 1:
        return
    alone = all(
        re.fullmatch(r"=(?:SUM\()?[A-Z]{1,3}\d+\)?", text) for text in same if text
    )
    if not (whole and len(same) == 1) and not alone:
        # "Tổng số km đã chạy" may be meant as a running total.
        if not re.fullmatch(r"tong(?: cong)?|total", title):
            return
    column = column_number(found[0]) - 1
    read = [formula_of(cell) or "" for row in rows for cell in row[:-1]]
    for chart in sheet.get("charts") or ():
        read += [str(chart.get("data")), str(chart.get("categories"))]
    letters = re.escape(found[0])
    if (
        not 0 < column < len(rows[0]) - 1
        # A share of the whole column would count the new row too.
        or any(
            re.search(rf"\b{letters}:{letters}\b", text.replace("$", ""))
            for text in read
        )
        or any(re.search(rf"\b{last}\$?\d", text.replace("$", "")) for text in read)
        or read_from_afar(sheet["name"], last, len(rows), others)
    ):
        return
    for row in rows:
        row.pop()
    total = [None] * len(rows[0])
    total[0] = "Total" if title == "total" else "Tổng cộng"
    total[column] = {"formula": f"=SUM({found[0]}2:{found[0]}{len(rows)})"}
    rows.append(total)


def with_drawn_parts(sheet):
    """Point a chart of a column that repeats one total at the column that is added up.

    Live 2027-01-02: a pie of four classes showed four equal slices, "=SUM(B2:B5)" each.
    """
    rows = sheet["rows"]
    for chart in sheet.get("charts") or ():
        area = re.fullmatch(r"([A-Z]{1,3})(\d+):\1(\d+)", str(chart.get("data")))
        place = column_number(area[1]) - 1 if area else None
        if not area or int(area[3]) > len(rows):
            continue
        body = rows[int(area[2]) : int(area[3])]
        sums = {
            (formula_of(row[place]) or "").replace("$", "") if place < len(row) else ""
            for row in body
        }
        part = re.fullmatch(r"=SUM\(([A-Z]{1,3})\d+:\1\d+\)", next(iter(sums), ""))
        if len(body) < 2 or len(sums) != 1 or not part or part[1] == area[1]:
            continue
        own = column_number(part[1]) - 1
        if all(own < len(row) and is_number(row[own]) for row in body):
            chart["data"] = f"{part[1]}{area[2]}:{part[1]}{area[3]}"


def without_wordy_charts(sheet):
    """Leave out a chart whose figures are names: the host draws the one asked for.

    Live 2027-01-02: the wages of four people were drawn from the column of their names.
    """
    kept, rows = [], sheet["rows"]
    for chart in sheet.get("charts") or ():
        area = re.fullmatch(
            r"([A-Z]{1,3})(\d+):([A-Z]{1,3})(\d+)",
            str(chart.get("data")).replace("$", "") if type(chart) is dict else "",
        )
        if area:
            first, last = column_number(area[1]) - 1, column_number(area[3])
            cells = [
                cell
                for row in rows[int(area[2]) - 1 : int(area[4])]
                for cell in row[first:last]
            ]
            words = [c for c in cells if type(value_of(c)) is str and value_of(c)]
            if words and not any(is_number(c) or formula_of(c) for c in cells):
                continue
        kept.append(chart)
    if len(kept) < len(sheet.get("charts") or ()):
        sheet["charts"] = kept


def without_summed_growth(rows):
    """Empty the sum of a column of growth rates: 23% and -7% add up to nothing."""
    for place, cell in enumerate(rows[-1] if len(rows) > 2 else ()):
        title = (
            fold(str(value_of(rows[0][place]) or "")) if place < len(rows[0]) else ""
        )
        if re.search(r"\b(?:tang truong|toc do tang|growth)\b", title) and re.match(
            r"=SUM\(", formula_of(cell) or ""
        ):
            rows[-1][place] = None


def with_plain_brackets(formula):
    """ "[@[A]-@[B]]/@[C]" written as "([@[A]]-[@[B]])/[@[C]]" (2026-12-27: a lost file)."""
    if '"' in formula:
        return formula
    # "=(=B3-B2)/B2": a second "=" after a bracket or a sign means nothing.
    formula = re.sub(r"(?<=[(+*/,;-])\s*=(?!=)", "", formula)
    formula = PAIR_IN_BRACKETS.sub(r"([@[\1]]\2[@[\3]])", formula)
    formula = re.sub(r"\bAVG(?=\()", "AVERAGE", formula)
    return AT_OUTSIDE.sub(r"[@[\1]]", formula)


def with_row_above(rows, row, column, formula):
    """``formula`` with "[^Name]" written as the cell of the row above, 0 in the first row.

    A column cannot read its own cell, so "[@Số dư]" inside "Số dư" is the row above too.
    """
    header = header_above(rows, row)
    if header is None or '"' in formula or "!" in formula:
        return formula
    titles = [name_of(cell) for cell in rows[header]]
    first = next((name_of(cell) for cell in rows[row] if name_of(cell)), "")

    def above(name):
        # "[^Dự phòng (5%)]" names a row, though a title may hold the same words.
        # "[^Số dư]" under an opening row "Số dư" still means the row above.
        folded = " ".join(fold(name).split())
        if SUMMARY_NAME.search(folded) and bare(folded) not in map(bare, titles):
            label = row_labelled(rows, row, column, name)
            if label:
                return label
        place = same_name(titles, name)
        if place is None:
            return row_labelled(rows, row, column, name, any_text=True)
        return f"{column_letters(place + 1)}{row}" if row - 1 > header else "0"

    formula = PREVIOUS.sub(
        lambda m: (
            f"[^{m['name']}]"
            if m["name"]
            else f"{m['column'].upper()}{max(1, int(m['row']) - 1)}"
        ),
        formula,
    )
    formula = ROW_ABOVE.sub(lambda m: above(m[1] or m[2] or m[3]) or m[0], formula)
    if row - 1 == header and re.search(r"/\s*0(?![\d.])", formula):
        # The growth of the first month has nothing to compare with.
        formula = f'=IFERROR({formula.lstrip("= ")},"")'
    if TOTAL_ROW.search(first):
        return formula

    def own(match):
        name = match[1]
        if same_name(titles, name) != column or row_labelled(rows, row, column, name):
            return match[0]
        if OVER_COLUMN.search(formula[: match.start()]):
            return match[0]
        rate = title_rate(rows[header][column])
        if rate and TWO_NAMES.fullmatch(formula.replace(" ", "")):
            # "[@Giá]*[@VAT 10%]" inside "VAT 10%" means the rate its title gives.
            return rate
        return above(name) or match[0]

    return SELF_NAME.sub(own, formula)


def title_rate(title):
    """The one rate in the title of a tax, a fee or a discount, such as "10%", or None."""
    text = unicodedata.normalize("NFC", str(value_of(title))).lower().strip()
    rates = RATE.findall(text)
    rest = RATE.sub(" ", text)
    if len(rates) != 1 or not RATED_TITLE.search(rest) or NO_RATE.search(fold(rest)):
        return None
    if re.search(r"\(\s*\w", rest):
        # "(tối đa 10%)", "(tăng 5%/năm)" and "(đã gồm VAT 8%)" are remarks.
        return None
    return f"{rates[0].replace(',', '.')}%"


def with_title_rates(rows, row, column, formula):
    """``formula`` with "1+[@VAT 10%]" written as "1+10%" when that column holds amounts."""
    header = header_above(rows, row)
    if header is None or '"' in formula:
        return formula
    titles = [name_of(cell) for cell in rows[header]]

    def rate(match):
        place = same_name(titles, match["name"])
        beside = (
            rows[row][place] if place is not None and place < len(rows[row]) else None
        )
        amount = PRODUCT.fullmatch((formula_of(beside) or "").replace(" ", ""))
        found = title_rate(rows[header][place]) if amount else None
        return f"{match['sign']}{found}" if found else match[0]

    return ONE_AND_RATE.sub(rate, formula)


def with_missing_rate(rows, row, column, formula):
    """``formula`` of a column titled "Bảo hiểm (10,5%)" times that rate when it has none.

    Measured 2026-12-28: the insurance of each worker was the whole wage, so nothing was left
    to pay out. Only a sum of other amounts of the row is taken for the base.
    """
    header = header_above(rows, row)
    insured = INSURANCE.search(title_of(rows, row, column))
    rate = title_rate(rows[header][column]) if insured else None
    terms = formula.lstrip("= ").replace("$", "").split("+")
    cells = [re.fullmatch(r"\s*([A-Z]{1,2})(\d{1,5})\s*", term) for term in terms]
    if not rate or None in cells or any(int(cell[2]) != row + 1 for cell in cells):
        return formula
    if TOTAL_ROW.search(
        next((name_of(cell) for cell in rows[row] if name_of(cell)), "")
    ):
        return formula
    for cell in cells:
        base = title_of(rows, row, column_number(cell[1]) - 1)
        if not WAGE.search(base):
            return formula
    base = "+".join(cell[0].strip() for cell in cells)
    return f"=({base})*{rate}" if len(cells) > 1 else f"={base}*{rate}"


def with_counted_title(rows):
    """Move the A1 references one row down when the plan forgot the title line over its table.

    Measured 2026-12-28: under a title line the first row of numbers was "=SUM(B2:F2)", which
    is the row of column titles, and every formula below read one row too high. Only done when
    every formula of the sheet shows it: each row of numbers reads the row above it, and each
    summary ends one row short.
    """
    if len(rows) < 5 or sum(1 for cell in rows[0] if value_of(cell)) != 1:
        return
    if not name_of(rows[0][0]) or header_above(rows, 2) != 1:
        return
    items, summed = 0, None
    for row, cells in enumerate(rows[2:], 2):
        if summed is None and SUMMARY_NAME.search(first_text(cells, len(cells))):
            summed = row
        for cell in cells:
            formula = formula_of(cell)
            if not formula:
                continue
            plain = re.sub(r"\[[^\]]*\]+", "", formula)
            read = [int(number) - 1 for _, number in CELL.findall(plain)]
            if plain != formula and not read:
                # Names find their own row.
                continue
            if not read or re.search(r'[\["!]', formula):
                return
            if summed is None:
                if set(read) != {row - 1}:
                    return
                items += 1
            elif not COLUMN_RESULT.fullmatch(formula) or max(read) != summed - 2:
                return
    if items < 2 or not any(map(formula_of, rows[2])):
        return
    for cells in rows[2:]:
        for column, cell in enumerate(cells):
            formula = formula_of(cell)
            if formula and "[" not in formula:
                moved = CELL.sub(
                    lambda m: m[0][: -len(m[2])] + str(int(m[2]) + 1), formula
                )
                cells[column] = with_formula(cell, moved)


def without_own_inputs(rows):
    """Empty each price or quantity written as price times quantity: the user fills it in.

    Measured 2026-12-28: "[@Đơn giá]*[@Số lượng]" stood in all three columns of a form, so the
    two inputs read each other and every cell showed an error.
    """
    for row, cells in enumerate(rows):
        header = header_above(rows, row)
        if header is None:
            continue
        titles = [name_of(cell) for cell in rows[header]]
        for column, cell in enumerate(cells):
            formula = formula_of(cell)
            if not formula or column >= len(titles) or not INPUT.search(titles[column]):
                continue
            names = SELF_NAME.findall(formula)
            read = [same_name(titles, name) for name in names]
            product = not re.sub(r"[\s=*()]", "", SELF_NAME.sub("", formula))
            if product and column in read and None not in read and len(set(read)) > 1:
                if all(INPUT.search(titles[place]) for place in read):
                    style = dict(cell) if type(cell) is dict else {}
                    style.pop("formula", None)
                    cells[column] = {**style, "value": None}


def has_amount(cells, column):
    """True for an item with a formula or a number other than 0 in ``column``."""
    cell = cells[column] if column < len(cells) else None
    if SUMMARY_NAME.search(first_text(cells, len(cells))):
        return False
    return bool(formula_of(cell) or (is_number(cell) and value_of(cell)))


def with_open_inputs(rows):
    """Write 0 in each cell that names nothing but its own column: the user fills it in.

    A cell cannot read itself, so such a name was taken for the row above. Live 2026-12-28 the
    second cost read the first, the third the second, and one typed amount filled all eight;
    two of 138 saved plans had the same. A 0 keeps the totals right and is easy to see.
    Under a row with an amount of its own the name still repeats that amount.
    """
    for row, cells in enumerate(rows):
        header = header_above(rows, row)
        if header is None or SUMMARY_NAME.search(first_text(cells, len(cells))):
            continue
        titles = [name_of(cell) for cell in rows[header]]
        for column, cell in enumerate(cells):
            match = OWN_INPUT.fullmatch(formula_of(cell) or "")
            if (
                match
                and column < len(titles)
                and same_name(titles, match[1]) == column
                and not RUNNING.search(titles[column])
                and not row_labelled(rows, row, column, match[1])
                and not (row - 1 > header and has_amount(rows[row - 1], column))
            ):
                style = dict(cell) if type(cell) is dict else {}
                style.pop("formula", None)
                cells[column] = {**style, "value": 0}


def with_named_cells(rows, row, column, formula):
    """``formula`` with each column or row name that is clear written as its cells."""

    def replace(match):
        if match["string"] is not None or match["sheet"]:
            return match[0]
        header = header_above(rows, row)
        if not match["own"] and header is not None and row - header > 1:
            if OVER_ANY.search(formula[: match.start()]):
                place = same_name(
                    [name_of(cell) for cell in rows[header]], match["name"]
                )
                if place is not None:
                    letters = column_letters(place + 1)
                    tail, last = match["tail"] or "", row
                    if not SUMMARY_NAME.search(first_text(rows[row], len(rows[row]))):
                        # Inside the table a group takes in the rows below too.
                        while last < len(rows) and any(map(value_of, rows[last])):
                            if SUMMARY_NAME.search(
                                first_text(rows[last], len(rows[last]))
                            ):
                                break
                            last += 1
                    if place == column:
                        last = row
                    return f"{letters}{header + 2}:{letters}{last}{tail}"
        over = OVER_COLUMN.search(formula[: match.start()]) is not None
        over = over and bool(match["tail"])
        found = named_cells(rows, row, column, match["name"], bool(match["own"]), over)
        # "[@[Giảm giá (%]])" has its brackets crossed: the ")" belongs to the name.
        crossed = "(" in match["name"] and ")" not in match["name"]
        tail = "" if crossed else match["tail"] or ""
        return found + tail if found else match[0]

    def replace_range(match):
        if fold(match[1]).split() == fold(match[2]).split():
            if formula[: match.start()].rstrip()[-1:] not in tuple("(,;"):
                # "=[@Nguyên giá]:[@Nguyên giá]/[@Số năm]" of a row means its own cell.
                return f"[@{match[1]}]"
            # "SUM([@Vật liệu]:[@Vật liệu])" under a column means that column.
            whole = column_above(rows, row, match[1])
            if whole:
                return whole
        ends = [
            named_cells(rows, row, column, name, True, False) for name in match.groups()
        ]
        if None in ends or any(":" in end for end in ends):
            return match[0]
        return ":".join(ends)

    return COLUMN_NAME.sub(replace, ROW_RANGE.sub(replace_range, formula))


def with_header_cells(rows, row, column, formula):
    """``formula`` with "Q1:Q4" read as the columns titled Q1 to Q4, not as cells of column Q.

    Only when every such cell lies outside the table and is the exact title of one column.
    """
    header = header_above(rows, row)
    if header is None or '"' in formula or "!" in formula:
        return formula
    titles = [name_of(cell) for cell in rows[header]]
    width = max(len(cells) for cells in rows)

    def replace(match):
        name = f"{match[1]}{match[2]}".lower()
        if column_number(match[1]) <= width or titles.count(name) != 1:
            return match[0]
        return f"{column_letters(titles.index(name) + 1)}{row + 1}"

    return CELL.sub(replace, formula)


def of_own_column(rows, row, column, formula):
    """A result under a column of numbers, reading that column and not the one beside it.

    Measured 2026-12-27: the totals of four quarters each added up the column before theirs.
    """
    found = COLUMN_RESULT.fullmatch(formula)
    name = next((name_of(cell) for cell in rows[row] if name_of(cell)), "")
    if not found or not re.match(r"\W*(?:tong|cong|trung binh|binh quan)\b", name):
        return formula
    function, left, first, right, last = found.groups()
    first, last, own = int(first), int(last), column_letters(column + 1)
    if left != right or left == own or not first < last <= row:
        return formula
    # "Tổng số lượng" with its result under the prices reads the quantities on purpose: one
    # such cell is only moved when the row is a plain total, several in a row always are.
    shifted = [
        place
        for place, cell in enumerate(rows[row])
        if (other := COLUMN_RESULT.fullmatch(formula_of(cell) or ""))
        and other[2] == other[4] == column_letters(place)
    ]
    if len(shifted) < 2 and not PLAIN_RESULT.fullmatch(name):
        return formula
    above = [
        cells[column] if column < len(cells) else None
        for cells in rows[first - 1 : last]
    ]
    if not all(is_number(cell) or formula_of(cell) for cell in above):
        return formula
    return f"={function}({own}{first}:{own}{last})"


def with_known_sheets(formula, names):
    """``formula`` with "Sheet1!" written as the name of the first sheet, when none has it.

    A sheet of the plan whose name has a space gets its quotes: "=Bảng lương!D4" was refused
    twice and cost the whole file (live 2027-01-02).
    """
    spaced = sorted((n for n in names if re.search(r"\W", n)), key=len, reverse=True)
    if spaced and "!" in formula:
        known = {name.casefold(): name for name in spaced}
        named = "|".join(map(re.escape, spaced))
        # A text in quotes and a name that has its quotes stay as they are.
        formula = re.sub(
            rf"(\"[^\"]*\"|'(?:[^']|'')*'!)|(?<![\w\]'.])({named})!",
            lambda m: m[1] or "'" + known[m[2].casefold()].replace("'", "''") + "'!",
            formula,
            flags=re.IGNORECASE,
        )

    def replace(match):
        name = (match["quoted"] or match["bare"]).strip()
        number = DEFAULT_SHEET.fullmatch(name)
        if name.casefold() in {n.casefold() for n in names} or not number:
            return match[0]
        place = int(number[1])
        if not 1 <= place <= len(names):
            return match[0]
        return "'" + names[place - 1].replace("'", "''") + "'!"

    return re.sub(
        r"(?<![\w\]'])(?:'(?P<quoted>[^'\[\]]+)'|(?P<bare>[^\W\d]\w*))!",
        replace,
        formula,
    )


def as_share(rows, row, column, formula):
    """A share divided by the total of the column its own part stands in.

    Measured 2026-12-27: the share of a branch was its year over the total of one quarter.
    """
    found = SHARE.fullmatch(formula)
    title = title_of(rows, row, column)
    if not found or not re.match(r"ty (?:trong|le)\b", title):
        return formula
    part, over = found["part"], found["column"]
    if found["other"] != over or over == part:
        return formula
    first, last = int(found["first"]), int(found["last"])
    place = column_number(part) - 1
    whole = [
        cells[place] if place < len(cells) else None for cells in rows[first - 1 : last]
    ]
    if not first <= row + 1 <= last or not all(
        is_number(cell) or formula_of(cell) for cell in whole
    ):
        return formula
    # Only a part that is itself a sum over that column: "nữ so với toàn trường" divides one
    # typed column by another and is right.
    cell = f"{over}{found['row']}"
    if cell not in added_cells(formula_of(whole[row + 1 - first]) or ""):
        return formula
    return f"={part}{found['row']}/SUM({part}{first}:{part}{last}){found['rest']}"


def title_of(rows, row, column):
    """The folded title of ``column`` in the table that ``row`` stands in."""
    header = header_above(rows, row)
    if header is None or column >= len(rows[header]):
        return ""
    return name_of(rows[header][column])


def with_filled_cells(sheets, names, sheet, own_row, formula):
    """``formula`` with a blank cell read as the only value of its row.

    Measured 2026-12-27: "=C7/4" stood under a total in B7, and showed 0 đ for each person.
    """
    if '"' in formula or ":" in formula:
        return formula

    def replace(match):
        target = sheet
        if match["sheet"]:
            name = match["sheet"][:-1].strip("'").replace("''", "'").casefold()
            if name not in names:
                return match[0]
            target = names[name]
        rows = sheets[target]["rows"]
        row, column = int(match["row"]) - 1, column_number(match["letters"]) - 1
        if not 0 <= row < len(rows):
            return match[0]
        cells = rows[row]
        if column < len(cells) and (
            formula_of(cells[column]) or value_of(cells[column]) not in (None, "")
        ):
            return match[0]
        filled = [
            place
            for place, cell in enumerate(cells)
            if is_number(cell) or formula_of(cell)
        ]
        if len(filled) != 1 or (target == sheet and row == own_row):
            return match[0]
        # A blank cell of a titled column is still to be filled in ("Thực chi"), unless the row
        # holds one result worked out from other rows ("Tổng chi phí"). A formula that reads
        # the filled cell too compares the two on purpose.
        beside = f"{match['sheet'] or ''}{column_letters(filled[0] + 1)}{row + 1}"
        if re.search(rf"(?<![\w$.!']){re.escape(beside)}(?!\d)", formula):
            return match[0]
        title = title_of(rows, row, column)
        result = {
            number for _, number in CELL.findall(formula_of(cells[filled[0]]) or "")
        }
        if title and not REMARK_TITLE.search(title) and not result - {str(row + 1)}:
            return match[0]
        return f"{match['sheet'] or ''}{column_letters(filled[0] + 1)}{row + 1}"

    return re.sub(
        r"(?P<sheet>(?:'(?:[^']|'')+'|[^\W\d][\w.]*)!)?(?<![\w$.])(?P<letters>[A-Z]{1,2})(?P<row>\d{1,5})(?![\w(!])",
        replace,
        formula,
    )


def added_cells(formula):
    """The cells a plain sum adds up, or an empty set for any other formula."""
    found = SUM_OF.fullmatch(formula)
    if found:
        first, last = column_number(found[1]), column_number(found[3])
        rows = range(int(found[2]), int(found[4]) + 1)
        return {f"{column_letters(c)}{r}" for c in range(first, last + 1) for r in rows}
    if CHAIN.fullmatch(formula) and "-" not in formula:
        return {cell for _sign, cell in TERM.findall(formula)}
    return set()


def without_double_terms(rows, formula):
    """``formula`` without a term that another term of the same sign already holds.

    "=H2-I2-L2" with L2 = I2+J2+K2 takes the deduction of I2 twice.
    """
    if not CHAIN.fullmatch(formula):
        return formula
    terms = [(sign or "+", cell) for sign, cell in TERM.findall(formula)]
    held = {}
    for _sign, name in terms:
        letters, number = re.fullmatch(r"([A-Z]+)(\d+)", name).groups()
        row, column = int(number) - 1, column_number(letters) - 1
        if 0 <= row < len(rows) and column < len(rows[row]):
            held[name] = added_cells(formula_of(rows[row][column]) or "")
    kept = [
        (sign, name)
        for sign, name in terms
        if not any(
            other == sign and total != name and name in held.get(total, ())
            for other, total in terms
        )
    ]
    if len(kept) == len(terms) or not kept:
        return formula
    return "=" + "".join(sign + name for sign, name in kept).removeprefix("+")


def plain_formula(cell):
    """The cell with its formula slot in order: "=" before a formula, a number as a value."""
    if type(cell) is not dict or "formula" not in cell or cell["formula"] is None:
        return cell
    formula, rest = cell["formula"], {k: v for k, v in cell.items() if k != "formula"}
    if type(formula) in (int, float) or formula == "":
        return {**rest, "value": rest.get("value", formula or None)}
    if type(formula) is str and not formula.startswith("="):
        try:
            return {**rest, "value": float(formula)}
        except ValueError:
            return with_formula(cell, "=" + formula.strip())
    return cell


def only_a_name_is_wrong(formula, sheets):
    """True when a refused formula would be right if its column names were cells.

    A link to another workbook, a denied function and any other syntax stay refused.
    """
    if type(formula) is not str or not COLUMN_NAME.search(formula):
        return False
    cells = COLUMN_NAME.sub(
        lambda match: match[0] if match["string"] or match["sheet"] else "A1", formula
    )
    try:
        check_formula(cells, sheets)
    except OfficePlanError:
        return False
    return True


def only_misspelled(formula, error):
    """True for a formula that cannot be read, such as "=[@Tổng]-1]", and links to nothing."""
    return str(getattr(error, "check", "")).startswith(
        "formula_tokens"
    ) and not re.search(r"!|\.xl|[\\/]{2}|\[\d", formula)


def without_broken_formulas(decoded):
    """The plan with "Chưa tính được" for each formula that names a column nobody can find.

    Used on the second plan only: one wrong name must not cost the user the whole file.
    """
    names = [str(sheet.get("name")) for sheet in decoded["sheets"]]
    kept = copy.deepcopy(decoded)
    for sheet in kept["sheets"]:
        for cells in sheet["rows"]:
            for column, cell in enumerate(cells):
                formula = cell.get("formula") if type(cell) is dict else None
                if formula is None:
                    continue
                try:
                    check_formula(formula, names)
                except OfficePlanError as error:
                    if only_a_name_is_wrong(formula, names) or only_misspelled(
                        formula, error
                    ):
                        style = {k: v for k, v in cell.items() if k != "formula"}
                        cells[column] = {**style, "value": NOT_COUNTED}
    return kept


def unread(formula, names):
    """Whether a text meant as a formula stays text: the writer takes every one it can read."""
    if type(formula) is not str or not UNREAD.match(formula):
        return False
    try:
        check_formula(formula.strip(), names)
    except OfficePlanError:
        return True
    return False


def unknown_names(plan):
    """The cells of a checked plan kept as text because the formula in them can not be read."""
    names = [str(sheet["name"]) for sheet in plan["sheets"]]
    return [
        f"{sheet['name']}!{column_letters(column + 1)}{row + 1}"
        for sheet in plan["sheets"]
        for row, cells in enumerate(sheet["rows"])
        for column, cell in enumerate(cells)
        if unread(cell["value"], names)
    ]


def without_unread(decoded):
    """The decoded plan with "Chưa tính được" for each formula that is only shown as text."""
    names = [str(sheet.get("name")) for sheet in decoded["sheets"]]
    kept = copy.deepcopy(decoded)
    for sheet in kept["sheets"]:
        for cells in sheet["rows"]:
            for column, cell in enumerate(cells):
                if unread(formula_of(cell), names):
                    style = dict(cell) if type(cell) is dict else {}
                    style.pop("formula", None)
                    cells[column] = {**style, "value": NOT_COUNTED}
    return kept


ROW_NUMBER = re.compile(r"^(?:stt|so thu tu|no|thang|nam|ngay|quy|tuan)\b")
RESULT_TITLE = re.compile(
    r"^(?:tong|thanh tien|loi nhuan|ty (?:suat|trong|le)|con (?:lai|thieu|no)|thuc (?:linh|nhan)|"
    r"trung binh|chenh lech|ton cuoi|(?:so )?du cuoi)\b"
)


def short_rows(plan):
    """The rows of numbers that have fewer cells than the titles right above them.

    Measured twice on 2026-12-27: the cell under "Thông tin đầu tư" was left out, so
    100.000.000 stood there and 12 months stood under "Số tiền gửi".
    """
    found = []
    for sheet in plan["sheets"]:
        rows = sheet["rows"]
        for row in range(1, len(rows)):
            titles = [name_of(cell) for cell in rows[row - 1]]
            cells = rows[row]
            if (
                len(titles) > len(cells) > 0
                and len(titles) >= 2
                and all(titles)
                and not ROW_NUMBER.search(titles[0])
                and all(is_number(cell) or formula_of(cell) for cell in cells)
            ):
                found.append(f"{sheet['name']}!{row + 1}")
    return found


def blank_results(plan):
    """The titles of the columns and total rows that should hold a result and hold nothing."""
    found = []
    for sheet in plan["sheets"]:
        rows = sheet["rows"]
        if len(rows) < 3 or sum(1 for cell in rows[0] if name_of(cell)) < 3:
            continue
        for column, title in enumerate(rows[0]):
            below = [cells[column] for cells in rows[1:] if column < len(cells)]
            if RESULT_TITLE.search(name_of(title)) and not any(
                formula_of(cell) or value_of(cell) not in (None, "") for cell in below
            ):
                found.append(" ".join(str(value_of(title)).split()))
        for cells in rows[2:]:
            name = next((cell for cell in cells if name_of(cell)), None)
            if TOTAL_ROW.search(name_of(name)) and not any(
                formula_of(cell) or value_of(cell) not in (None, "")
                for cell in cells
                if cell is not name
            ):
                found.append(" ".join(str(value_of(name)).split()))
    return found


CALCULATED = re.compile(
    r"^(?:tong|thanh tien|ty|ti)\b|\bcon (?:lai|thieu|no)\b|" + RUNNING.pattern
)


def open_inputs(plan):
    """The titles of the columns whose amounts are all 0 or empty, for the user to fill in."""
    found = []
    for sheet in plan["sheets"]:
        rows, columns = sheet["rows"], {}
        for row, cells in enumerate(rows):
            header = header_above(rows, row)
            if header is None or SUMMARY_NAME.search(first_text(cells, len(cells))):
                continue
            for column, title in enumerate(rows[header]):
                if name_of(title) and column:
                    cell = cells[column] if column < len(cells) else None
                    value = formula_of(cell) or value_of(cell)
                    columns.setdefault((header, column), []).append(value)
        for (header, column), values in columns.items():
            title = rows[header][column]
            empty = [value for value in values if value in (None, "")]
            zeros = [value for value in values if type(value) in (int, float)]
            if any(zeros) or len(empty) + len(zeros) < 2:
                continue
            if CALCULATED.search(name_of(title)) or title_rate(title):
                continue
            # A column of remarks is empty too, and no amount.
            asked = INPUT_TITLE.search(name_of(title)) and len(empty) == len(values)
            if len(zeros) >= 2 or asked:
                found.append(" ".join(str(value_of(title)).split()))
    return list(dict.fromkeys(found))


RATE = re.compile(r"(?<![\w.,])(\d{1,3}(?:[.,]\d{1,3})?)\s*%")
FIGURE = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)?(?![\w])")


def made_up_rows(plan, source, given):
    """The names of table rows of which the user's words give neither the name nor a figure.

    ``given`` holds the figures of the user. A list made without a template came with fourteen
    guests and their gifts, and the answer said nothing of it (2026-12-30).
    """
    known = f" {' '.join(re.findall(r'[^\W_]+', fold(source)))} "
    found = []
    for sheet in plan["sheets"]:
        for row in sheet["rows"][1:]:
            cells = [value_of(cell) for cell in row]
            places = [
                n for n, one in enumerate(cells) if type(one) is str and one.strip()
            ]
            if not places or formula_of(row[places[0]]):
                continue
            typed = [
                one
                for one in cells[places[0] + 1 :]
                if type(one) in (int, float) and one
            ]
            name = " ".join(re.findall(r"[^\W_]+", fold(cells[places[0]])))
            if name and typed and f" {name} " not in known and not given & set(typed):
                found.append(cells[places[0]].strip())
    return list(dict.fromkeys(found))


def unused_rates(plan, request):
    """The rates the user gave ("0,4%") that no cell or formula of the workbook holds.

    Measured 2026-12-27: a savings plan at "lãi 0,4% một tháng" had a column of interest whose
    formulas never read the rate, so every month earned 0.
    """
    held = set()
    for sheet in plan["sheets"]:
        for cell in (cell for cells in sheet["rows"] for cell in cells):
            value = cell.get("value") if type(cell) is dict else cell
            for part in (value, formula_of(cell)):
                if part is None or type(part) is bool:
                    continue
                found = (
                    [part] if type(part) in (int, float) else FIGURE.findall(str(part))
                )
                held.update(float(str(item).replace(",", ".")) for item in found)
    missing = []
    for text in dict.fromkeys(RATE.findall(request)):
        rate = float(text.replace(",", "."))
        ways = (
            rate,
            rate / 100,
            1 + rate / 100,
            1 - rate / 100,
            100 - rate,
            100 + rate,
        )
        if not any(abs(way - number) < 1e-9 for way in ways for number in held):
            missing.append(f"{text}%")
    return missing


TYPED_NUMBER = re.compile(r"-?(?:0|[1-9]\d{0,14})(?:[.,]\d{1,6})?")


def with_typed_numbers(decoded):
    """The decoded plan with figures typed as text ("0,1", "12") as numbers.

    Only in a column where a formula reads the row: a house number or a code stays text. "0,1"
    times 90 was an error in Excel (2026-12-30).
    """
    fixed = copy.deepcopy(decoded)
    changed = 0
    for sheet in fixed["sheets"]:
        formulas = [
            formula
            for row in sheet["rows"]
            for cell in row
            if (formula := formula_of(cell))
        ]
        if not formulas:
            continue
        read = " ".join(formulas)
        titles = [str(value_of(cell) or "") for cell in sheet["rows"][0]]
        for number, row in enumerate(sheet["rows"], 1):
            for place, cell in enumerate(row):
                value = value_of(cell)
                if type(value) is not str or not TYPED_NUMBER.fullmatch(value.strip()):
                    continue
                name = f"{column_letters(place + 1)}{number}"
                title = titles[place] if place < len(titles) else ""
                used = re.search(rf"(?<![A-Z$]){name}(?!\d)", read.replace("$", ""))
                if not used and not (title and number > 1 and f"[@{title}]" in read):
                    continue
                figure = float(value.strip().replace(",", "."))
                figure = int(figure) if figure.is_integer() else figure
                row[place] = {**cell, "value": figure} if type(cell) is dict else figure
                changed += 1
    return fixed if changed else decoded


def unused_amounts(plan, request):
    """The amounts of money the user gave that no cell or formula of the workbook holds.

    "Mỗi buổi nghỉ trừ 50 nghìn" was nowhere in a sheet that took the whole fee off for every
    lesson (2026-12-30). An amount may stand in thousands or millions.
    """
    held = set()
    for sheet in plan["sheets"]:
        for cell in (cell for cells in sheet["rows"] for cell in cells):
            for part in (value_of(cell), formula_of(cell)):
                if type(part) in (int, float):
                    held.add(float(part))
                elif type(part) is str:
                    held |= {float(one) for one in re.findall(r"\d+(?:\.\d+)?", part)}
                    held |= {float(one) for one in amounts(part)}
    return [
        amount
        for amount in sorted(amounts(request))
        if amount >= 1000
        and not {amount / unit for unit in (1, 1000, 10**6, 10**9)} & held
    ]


SHORT_PERIOD = re.compile(r"^(?:tuan|ngay|ca|buoi)\b")
EACH_TIME = re.compile(r"\b(?:moi|mot|hang|tung) (?:tuan|ngay|ca|buoi)\b")


def spread_amounts(plan, request):
    """Amounts the user gave once for a month that stand in every week or day of a table.

    "Thuê nhà 12 triệu" of one month was paid in each of its four weeks, and a shop that earned
    26 million lost 54 (2026-12-30).
    """
    said = fold(request)
    if not re.search(r"\bthang\b", said) or EACH_TIME.search(said):
        return []
    stated = {float(amount) for amount in amounts(request)}
    found = []
    for sheet in plan["sheets"]:
        rows = sheet["rows"]
        if len(rows) < 4 or not rows[0] or not SHORT_PERIOD.match(name_of(rows[0][0])):
            continue
        for column in range(1, len(rows[0])):
            typed = [
                row[column]["value"]
                for row in rows[1:]
                if column < len(row) and type(row[column]["value"]) in (int, float)
            ]
            same = {float(value) for value in typed}
            if len(typed) > 2 and len(same) == 1 and same <= stated:
                found.append(f"{sheet['name']}: {rows[0][column]['value']}")
    return found


def not_counted(plan):
    """The names of the cells of a checked plan that hold "Chưa tính được"."""
    return [
        f"{sheet['name']}!{column_letters(column + 1)}{row + 1}"
        for sheet in plan["sheets"]
        for row, cells in enumerate(sheet["rows"])
        for column, cell in enumerate(cells)
        if cell["value"] == NOT_COUNTED
    ]


PART_OF = re.compile(
    r"=\s*\(?\s*[A-Z]{1,2}\d+(?:\s*[+-]\s*[A-Z]{1,2}\d+)*\s*\)?\s*\*\s*(?:\d+(?:\.\d+)?%|0?\.\d+)\s*"
)


def is_share(cell):
    """True for a cell that holds a part of one: a percent format or a figure below one."""
    if cell is None:
        return False
    if type(cell) is dict and "%" in str(cell.get("number_format") or ""):
        return True
    formula = formula_of(cell)
    if formula:
        # A quotient is a rate more often than an amount: its format is left alone.
        return "/" in formula
    return is_number(cell) and 0 < abs(value_of(cell)) <= 1


def right_format(cell, rows=()):
    """The cell without a percent format on an amount of money or on a figure times 100.

    Measured 2026-12-27: "=D2*5%" is 4.500 đ of tax and was shown as 450000.00%. Half of a
    percentage stays a percentage.
    """
    formula = formula_of(cell)
    if type(cell) is not dict or formula is None:
        return cell
    if "%" not in str(cell.get("number_format") or ""):
        return cell
    if PART_OF.fullmatch(formula):
        for letters, number in CELL.findall(formula):
            row, column = int(number) - 1, column_number(letters) - 1
            if 0 <= row < len(rows) and column < len(rows[row]):
                if is_share(rows[row][column]):
                    return cell
        return {**cell, "number_format": "#,##0"}
    if re.search(r"\*\s*100\s*(?:,\s*\d+\s*)?\)*\s*$", formula):
        return {**cell, "number_format": "0.00"}
    return cell


BARE_MEAN = re.compile(
    r"=\s*((?:\$?[A-Z]{1,3}\$?\d+\s*\+\s*)+\$?[A-Z]{1,3}\$?\d+)\s*/\s*(\d+)\s*"
)

BARE_SUM = re.compile(r"=\s*((?:\$?[A-Z]{1,3}\$?\d+\s*\+\s*)+\$?[A-Z]{1,3}\$?\d+)\s*")


def as_mean(rows, row, column, formula):
    """An average whose sum has its brackets: "=B4+C4/2" gave 11,5 for the marks 8 and 7.

    Only when the sum has as many cells as it is divided by, under a title that says average
    (live 2027-01-02).
    """
    found = BARE_MEAN.fullmatch(formula)
    plain = BARE_SUM.fullmatch(formula)
    if plain:
        # "=B4+C4" alone gave 15 for the marks 8 and 7 (measured 2027-01-02). Only typed
        # figures: parts that were divided or weighted before are added up rightly.
        cells = re.findall(r"([A-Z]{1,3})(\d+)", plain[1].replace("$", ""))
        places = [
            (int(line) - 1, column_number(letters) - 1) for letters, line in cells
        ]
        if len({*places}) < len(places) or not all(
            line < len(rows) and at < len(rows[line]) and is_number(rows[line][at])
            for line, at in places
        ):
            return formula
    elif not found or found[1].count("+") + 1 != int(found[2]):
        return formula
    titled = f"{title_of(rows, row, column)} {row_name(rows[row], column)}"
    if not re.search(r"\b(?:trung binh|binh quan|tb|dtb|average|mean)\b", fold(titled)):
        return formula
    if plain:
        # "Nguyễn Trung Bình", "áo cỡ trung bình" and "TB điện" are names.
        title, name = (
            fold(title_of(rows, row, column)),
            fold(row_name(rows[row], column)),
        )
        if re.search(r"\b(?:tong|total|sum)\b", fold(titled)) or not (
            # "Thu nhập bình quân" is a wage and what is paid beside it.
            re.fullmatch(
                r"(?:diem )?(?:trung binh|binh quan|tb|dtb|average|mean)"
                r"(?: (?:chung|mon|cong|cac mon|hoc ky|ca nam|diem)\b.*)?",
                title.strip(),
            )
            or re.match(r"(?:diem )?(?:trung binh|binh quan|dtb|average|mean)\b", name)
        ):
            return formula
        return f"=({plain[1].strip()})/{len(places)}"
    return f"=({found[1].strip()})/{found[2]}"


def within_limits(decoded):
    """The plan with titles that fit: one that is too long, or none at all, cost the file.

    Measured 2027-01-02: both plans were refused for such a text, and no file was made.
    """
    if type(decoded) is not dict or type(decoded.get("sheets")) is not list:
        return decoded

    def line(text, limit):
        return " ".join(text.split())[:limit].rstrip()

    if type(decoded.get("title")) is str:
        decoded = {**decoded, "title": line(decoded["title"], TITLE_CHARS)}
    sheets = []
    for sheet in decoded["sheets"]:
        if type(sheet) is dict and type(sheet.get("charts")) is list:
            charts = [
                {**chart, "title": line(str(chart.get("title") or ""), TITLE_CHARS)}
                if type(chart) is dict
                else chart
                for chart in sheet["charts"]
            ]
            sheet = {**sheet, "charts": charts}
        sheets.append(sheet)
    names = [
        s["name"] for s in sheets if type(s) is dict and type(s.get("name")) is str
    ]
    called = {}
    for name in names:
        if len(name) <= SHEET_CHARS or name in called:
            continue
        short, taken = line(name, SHEET_CHARS), {*names, *called.values()}
        for number in range(2, 30):
            if short and short not in taken:
                break
            # "… tháng 1" and "… tháng 2" begin alike.
            short = f"{line(name, SHEET_CHARS - 5)} ({number})"
        called[name] = short

    def renamed(part):
        """The same plan part, its formulas and ranges under the new names."""
        if type(part) is dict:
            return {key: renamed(value) for key, value in part.items()}
        if type(part) is list:
            return [renamed(value) for value in part]
        if type(part) is str and "!" in part:
            for name, short in called.items():
                part = part.replace(f"'{name}'!", f"'{short}'!")
                part = part.replace(f"{name}!", f"'{short}'!")
        return part

    if called:
        sheets = [
            {**renamed(s), "name": called.get(s.get("name"), s.get("name"))}
            if type(s) is dict
            else s
            for s in sheets
        ]
    return {**decoded, "sheets": sheets}


def mended_formulas(decoded):
    """The decoded workbook plan with its named cells resolved and no term counted twice."""
    if type(decoded) is not dict or type(decoded.get("sheets")) is not list:
        return decoded
    mended = copy.deepcopy(decoded)
    if not all(
        type(sheet) is dict and type(sheet.get("name")) is str
        for sheet in mended["sheets"]
    ):
        return decoded
    titles = [sheet["name"] for sheet in mended["sheets"]]
    places = {name.casefold(): place for place, name in enumerate(titles)}
    if not all(
        type(sheet.get("rows")) is list
        and all(type(row) is list for row in sheet["rows"])
        for sheet in mended["sheets"]
    ):
        return decoded
    for number, sheet in enumerate(mended["sheets"]):
        rows = sheet.get("rows") if type(sheet) is dict else None
        if type(rows) is not list or not all(type(row) is list for row in rows):
            continue
        if sheet.get("charts"):
            charts = sheet["charts"] if type(sheet["charts"]) is list else ()
            sheet["charts"] = [chart for chart in charts if type(chart) is dict]
        for cells in rows:
            for column, cell in enumerate(cells):
                cells[column] = plain_formula(cell)
        without_own_inputs(rows)
        with_open_inputs(rows)
        with_counted_title(rows)
        for mend in (
            lambda r, c, text, rows=rows: with_bare_titles(rows, r, text, titles),
            lambda r, c, text: with_plain_brackets(text),
            lambda r, c, text: with_quoted_criteria(text),
            lambda r, c, text: with_known_sheets(text, titles),
            lambda r, c, text, rows=rows: with_title_rates(rows, r, c, text),
            lambda r, c, text, rows=rows: with_row_above(rows, r, c, text),
            lambda r, c, text, rows=rows: with_named_cells(rows, r, c, text),
            lambda r, c, text, rows=rows: with_header_cells(rows, r, c, text),
            lambda r, c, text: with_cell_before(r, text),
            lambda r, c, text, rows=rows: of_own_column(rows, r, c, text),
            lambda r, c, text, rows=rows: with_missing_rate(rows, r, c, text),
            lambda r, c, text, number=number: with_filled_cells(
                mended["sheets"], places, number, r, text
            ),
            lambda r, c, text, rows=rows: as_share(rows, r, c, text),
            lambda r, c, text, rows=rows: with_own_total(rows, r, c, text),
            lambda r, c, text, rows=rows: as_mean(rows, r, c, text),
            lambda r, c, text, rows=rows: without_double_terms(rows, text),
        ):
            for row, cells in enumerate(rows):
                for column, cell in enumerate(cells):
                    formula = formula_of(cell)
                    if formula is None:
                        continue
                    better = mend(row, column, formula)
                    if better != formula:
                        cells[column] = with_formula(cell, better)
        # Once the names of columns are cells: "=SUM([@Tiền])" repeats a cell too.
        with_drawn_parts(sheet)
        without_chart_columns(sheet)
        others = [s for s in mended["sheets"] if s is not sheet]
        if rows and not read_from_afar(
            sheet["name"], column_letters(len(rows[0]) or 1), len(rows), others
        ):
            without_copied_total(sheet)
        with_named_sum(sheet)
        with_total_row(sheet, others)
        without_summed_growth(rows)
        without_first_growth(rows)
        without_wordy_charts(sheet)
        for cells in rows:
            cells[:] = [right_format(cell, rows) for cell in cells]
    return mended


TOTAL_ROW = re.compile(r"^\W*(?:tong\b|cong\W*$)")
PLAIN_TOTAL = re.compile(r"\W*(?:tong(?: cong)?|cong)\W*")
# "Số khách" and "Đơn giá" are factors.
NO_PART = re.compile(
    r"^\W*(?:so (?!tien\b)|don gia\b|gia\b|muc\b|ty le\b|ty gia\b|he so\b|lai suat\b|thue suat\b|"
    r"dien tich\b)"
)
# What is taken off, left over or set against each other is no plain sum.
NET = re.compile(
    r"\b(?:giam|tru|khau tru|chiet khau|hoan|no|con|thuc|loi nhuan|doanh thu|thu nhap|xuat|ton|"
    r"vang|nghi|lo|hao|hong|tra lai|thanh toan|sau (?:thue|giam)|net|tam tinh|tam ung|dat coc)\b"
)
MONEY_TOTAL = re.compile(r"^\W*tong (?:chi phi|so tien|tien|thu|chi)\b")
# A total worked out in the head is wrong by a little; one that is far off counts other things.
NEAR = 0.25
MOST_SIGNS = 10
NO_TOTAL = re.compile(r"\btong (?:giam doc|quan|bien tap|cuc|cong ty|hop)\b")


def is_number(cell):
    """True for a cell that holds a typed number."""
    return formula_of(cell) is None and type(value_of(cell)) in (int, float)


def by_signs(total, numbers):
    """True when ``total`` is the numbers added and subtracted in some way but the plain sum."""
    reached = {0}
    for number in numbers[:MOST_SIGNS]:
        reached = {part + sign * number for part in reached for sign in (1, -1)}
    return len(numbers) <= MOST_SIGNS and total in reached and total != sum(numbers)


def adds_up(rows, first, last, column):
    """True when the rows ``first`` to ``last`` of a column can be parts of one sum.

    A count over a price over their product is a calculation, not a list.
    """
    letters = column_letters(column + 1)
    for cells in rows[first : last + 1]:
        name = " ".join(name_of(cell) for cell in cells if name_of(cell))
        if NO_PART.search(name) or NET.search(name):
            return False
    for cells in rows[first:last]:
        read = {letter for letter, _ in CELL.findall(formula_of(cells[column]) or "")}
        if letters in read:
            return False
    return True


def with_counted_totals(decoded, stated=()):
    """The decoded workbook plan with SUM in each total row where a number was typed.

    Measured 2026-12-27: six costs that add up to 16.500.000 đ stood over a typed 17.000.000 đ.
    Only the first total under a column of numbers is changed, and only when the row is named
    a total by its first text. "Tổng kinh phí" under "Số lớp" and "Số học sinh" adds up nothing
    above it, and an amount the user gave (``stated``) is the user's.
    """
    if type(decoded) is not dict or type(decoded.get("sheets")) is not list:
        return decoded
    counted = copy.deepcopy(decoded)
    for sheet in counted["sheets"]:
        rows = sheet.get("rows") if type(sheet) is dict else None
        if type(rows) is not list or not all(type(row) is list for row in rows):
            continue
        for row, cells in enumerate(rows):
            name = next((name_of(cell) for cell in cells if name_of(cell)), "")
            if not TOTAL_ROW.search(name) or NO_TOTAL.search(name):
                continue
            for column, cell in enumerate(cells):
                if not is_number(cell):
                    continue
                first = row
                while first and column < len(rows[first - 1]):
                    above = rows[first - 1]
                    title = next((name_of(c) for c in above if name_of(c)), "")
                    if TOTAL_ROW.search(title) or not (
                        is_number(above[column]) or formula_of(above[column])
                    ):
                        break
                    first -= 1
                above = [cells[column] for cells in rows[first:row]]
                if not adds_up(rows, first, row, column) or any(
                    value_of(other) == value_of(cell) for other in above
                ):
                    continue
                typed = [value_of(cell) for cell in above if is_number(cell)]
                if by_signs(value_of(cell), typed):
                    continue
                near = (
                    abs(sum(typed) - value_of(cell)) <= NEAR * abs(value_of(cell))
                    if len(typed) == len(above)
                    else MONEY_TOTAL.search(name)
                )
                if (
                    row - first >= 2
                    and value_of(cell) not in stated
                    and (near or PLAIN_TOTAL.fullmatch(name))
                ):
                    letters = column_letters(column + 1)
                    cells[column] = with_formula(
                        cell, f"=SUM({letters}{first + 1}:{letters}{row})"
                    )
    return counted


def without_charts(decoded):
    """The plan without its charts: a chart that cannot be drawn must not cost the file."""
    return {
        **decoded,
        "sheets": [
            {key: value for key, value in sheet.items() if key != "charts"}
            for sheet in decoded["sheets"]
        ],
    }
