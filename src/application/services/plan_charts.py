"""The chart a user asks for on a workbook whose plan came without one (ADR-240 §6).

Live 2027-01-02: "có dòng tổng cộng và một biểu đồ cột" became a cost list whose rows the host
writes. That path knew no charts, and the answer described one on a second sheet. Here the
tables of any plan are read back, CORE answers one closed question about them, and the host
draws from the cells, so a chart holds no figure of the model. Pure functions: no I/O.
"""

from __future__ import annotations

import re

from src.application.services import figure_sheet
from src.application.services.cost_sheet import SUM_NAME
from src.application.services.file_claim_guard import fold
from src.application.services.office_plan_contract import (
    column_letters,
    column_number,
    range_text,
)
from src.application.services.sheet_charts import (
    ANY_CHART,
    KINDS,
    MOST_DRAWN,
    in_turn,
    is_told,
    may_be_meant,
    places_of,
    told_among,
    told_columns,
)
from src.application.services.sheet_frame import REFERENCE, formula_in, value_of

MOST_TABLES, LABEL_CHARS, PART_CHARS = 12, 60, 110
# The number of a row names nothing.
ORDER = re.compile(r"^(?:stt|tt|no\.?|#|số tt|số thứ tự)$", re.IGNORECASE)
TIME = re.compile(
    r"^(?:năm|tháng|quý|tuần|ngày|kỳ|year|month|quarter|week|day)\b", re.IGNORECASE
)
# "Quý 1" and "Ngày công" are figures of their own.
PERIOD = re.compile(
    r"(?:năm|tháng|quý|tuần|ngày|kỳ|year|month|quarter|week|day)", re.IGNORECASE
)
TARGET = re.compile(
    r"\$?[A-Z]{1,3}\$?\d+\s*(?:<>|[<>]=?|=)\s*(?:\$?[A-Z]{1,3}\$?\d+|[\d.]+|\"\")"
)
# Figures that are names: "Phòng 101", "Kỳ hạn 6".
NUMBERED = re.compile(
    r"(?:so )?(?:phong|can|lo|tang|ban|lop|khoi|ma|size|tuoi|ky han|so nha)\b"
)
# A second chart told in a later clause: "… Thêm một hình tròn", "tròn cho số lượng".
SHAPES = re.compile(
    r"\b(?:hinh|bieu do|do thi) (cot|tron|duong|thanh|mien|banh)\b"
    r"|\b(cot|tron|duong|thanh) (?:cho|the hien|ve)\b"
)
OTHER_SUMS = re.compile(r"^(?:grand total|trung bình|bình quân|average)\b")
COMPANY = re.compile(r"^tổng (?:công ty|cục)\b")
QUOTED = re.compile(r'"((?:[^"]|"")*)"')
# A word these compare with is no word the cell shows.
CRITERIA = re.compile(r"\b(?:SUM|COUNT|AVERAGE)IFS?\([^()]*\)", re.IGNORECASE)
COMPARED = re.compile(r'[=<>]\s*"(?:[^"]|"")*"')
CHART_SHEET = re.compile(
    r"\b(?:biểu đồ|đồ thị|bieu do|charts?|graphs?)\b", re.IGNORECASE
)
DIFFERENCE = re.compile(r"=\s*[A-Z]{1,3}\d+(?:\s*-\s*[A-Z]{1,3}\d+)+\s*")


def is_figure(cell):
    """Whether a cell shows a number."""
    formula = formula_in(cell)
    if formula is None:
        return type(value_of(cell)) in (int, float)
    # =IF(B2>7,"Đạt","Trượt") is a word, =IF(B2="","",C2*2) is a number.
    shown = COMPARED.sub("", CRITERIA.sub("0", formula.lstrip("= ")))
    return not any(re.search(r"[^\W\d_]", part) for part in QUOTED.findall(shown))


def is_empty(cell):
    """Whether a cell shows nothing yet."""
    return formula_in(cell) is None and value_of(cell) in (None, "")


def words_of(cell):
    """The text of a cell on one line, or nothing for a number or a formula."""
    value = value_of(cell)
    if formula_in(cell) is not None or type(value) is not str:
        return ""
    return " ".join(value.split())


def cell_at(row, at):
    """A cell of a row that may be shorter than the table."""
    return row[at] if at < len(row) else None


def titles_of(row):
    """The titles a row may hold: words, or years written as numbers after a first word."""
    titles = [words_of(cell) for cell in row]
    filled = [at for at, cell in enumerate(row) if not is_empty(cell)]
    if len(filled) < 2 or not titles[filled[0]] or titles[filled[0]].endswith(":"):
        return None
    for at in filled:
        value = value_of(row[at])
        if not titles[at]:
            if type(value) is not int or not 1900 <= value <= 2100:
                return None
            titles[at] = str(value)
    return titles


def title_row(rows, start=0):
    """The place of the row of titles: names side by side with a row of figures below."""
    for place in range(start, len(rows) - 1):
        titles, body = titles_of(rows[place]), rows[place + 1 :]
        if titles is None or not any(
            title and any(is_figure(cell_at(row, at)) for row in body)
            for at, title in enumerate(titles)
        ):
            continue
        # A line of two cells about the sheet stands above the wider titles.
        below = next((row for row in body if any(not is_empty(c) for c in row)), [])
        lower = titles_of(below)
        if lower and sum(map(bool, lower)) > sum(map(bool, titles)):
            continue
        return place
    return None


def untitled(plan):
    """The sheets of three columns or more whose first row is already an item.

    Live 2027-01-02: without its titles a list began one row higher than its own sums and its
    chart took it to, so both left the first item out.
    """
    found = []
    for sheet in plan["sheets"]:
        rows = [r for r in sheet["rows"] if any(not is_empty(c) for c in r)]
        wide = max((sum(not is_empty(c) for c in r) for r in rows), default=0)
        figures = sum(any(map(is_figure, row)) for row in rows)
        if sheet.get("layout") or len(rows) < 3 or wide < 3 or figures < 3:
            continue
        if any(map(is_figure, rows[0])) and title_row(sheet["rows"]) is None:
            found.append(sheet["name"])
    return found


def rows_read(cell, row, sheet):
    """(Whether a formula reads its own row ``row``, whether it reads only others)."""
    own = other = False
    for found in REFERENCE.finditer(formula_in(cell) or ""):
        name = found["sheet"]
        if found["text"] or (name and name[:-1].strip("'") != sheet):
            continue
        first, last = found["first"], found["last"]
        if not last and "$" in first:
            # "$B$1" is a rate at the top of the sheet, no row of the table.
            continue
        low, high = sorted(
            int(re.search(r"\d+$", end)[0]) for end in (first, last or first)
        )
        if low <= row <= high:
            own = True
        else:
            other = True
    return own, other


def is_summed(cells, row, sheet):
    """Whether the figures of a row add up other rows.

    A balance or a growth rate reads the row above too, but always beside its own.
    """
    read = [rows_read(cell, row, sheet) for cell in cells]
    return any(
        other and not own and "SUM(" in formula_in(cell).upper()
        for cell, (own, other) in zip(cells, read)
    ) or (any(other for _, other in read) and not any(own for own, _ in read))


def steps(cells, row, sheet):
    """Whether the figures of a row come from the row right above: a forecast, a growth."""
    read = set()
    for cell in cells:
        for found in REFERENCE.finditer(formula_in(cell) or ""):
            name = found["sheet"]
            if found["text"] or (name and name[:-1].strip("'") != sheet):
                continue
            if found["last"]:
                return False
            if "$" not in found["first"]:
                read.add(int(re.search(r"\d+$", found["first"])[0]))
    return row - 1 in read and read <= {row - 1, row}


def is_total(label):
    """Whether these words name a sum or an average of other rows."""
    label = label.lower()
    summed = SUM_NAME.search(label) and not COMPANY.match(label)
    return bool(summed or OTHER_SUMS.match(label))


def are_marks(cells):
    """Whether whole numbers that are all different stand here: rooms, grades, years."""
    values = [value_of(cell) for cell in cells if formula_in(cell) is None]
    whole = all(type(value) is int for value in values)
    return whole and len(set(values)) == len(cells)


def columns_of(titles, body):
    """(places of the columns of names, places of the columns of figures)."""
    names, figures = [], []
    for at, title in enumerate(titles):
        cells = [row[at] for row in body if at < len(row) and not is_empty(row[at])]
        if not title or ORDER.match(title) or not cells:
            continue
        numbers = sum(map(is_figure, cells))
        (figures if numbers * 2 > len(cells) else names).append(at)
    if len(figures) > 1 or (figures and names and TIME.match(titles[figures[0]])):
        first = figures[0]
        cells = [row[first] for row in body if first < len(row)]
        marks = are_marks([cell for cell in cells if not is_empty(cell)])
        # Months, years or rooms written as numbers name the rows, notes do not.
        if not names or (
            all(first < at for at in names) and (marks or TIME.match(titles[first]))
        ):
            if len(figures) > 1:
                names.insert(0, figures.pop(0))
    for at in figures[:-1]:
        # "Tháng" as numbers beside "Năm" names the rows too.
        if PERIOD.fullmatch(titles[at].strip()):
            figures.remove(at)
            names.append(at)
            break
    return names, figures


def runs_of(body, titles, names, figures, sheet):
    """[(title, first row, last row)] of the plain rows, each named; rows count from 1.

    ``body`` is [(row number, cells)]. A total inside a chart would count everything twice,
    and the title of a part is no bar.
    """
    lone = {place for place, row in body if sum(not is_empty(c) for c in row) == 1}
    filled = [place for place, row in body if any(not is_empty(c) for c in row)]
    # Parts start the table; further down, a lone name only waits for its amount.
    parted = filled and filled[0] in lone and len(lone) * 2 <= len(filled)
    headed = lone if parted else set()
    order = next((at for at, title in enumerate(titles) if ORDER.match(title)), None)
    numbered = order is not None and any(is_figure(cell_at(r, order)) for _, r in body)
    plain = set()

    def named(row):
        return any(not is_empty(cell_at(row, at)) for at in names)

    for place, row in body:
        label = next((text for at in names if (text := words_of(cell_at(row, at)))), "")
        cells = [cell_at(row, at) for at in figures]
        if place in headed or not named(row):
            continue
        if any(map(words_of, cells)) and not any(map(is_figure, cells)):
            continue
        if numbered and not is_figure(cell_at(row, order)):
            # The reserve, the discount and the deposit under a list have no number.
            continue
        if not numbered and is_total(label):
            continue
        less = next(
            (f for c in cells if DIFFERENCE.fullmatch(f := formula_in(c) or "")), ""
        )
        # The profit under the income and the costs is a bar beside them.
        beside = less and {int(n) for n in re.findall(r"[A-Z](\d+)", less)} <= plain
        # A year worked out from the one before is a year like it.
        after = place - 1 in plain and steps(cells, place, sheet)
        if beside or after or not is_summed(cells, place, sheet):
            plain.add(place)
    if not plain and not headed and not numbered:
        # "Tổng thu", "Tổng chi", "Còn lại": here the totals are the table.
        plain = {
            place
            for place, row in body
            if named(row) and any(is_figure(cell_at(row, at)) for at in figures)
        }
    if len(plain) < 2:
        return []
    found, title, start = [], "", None
    for place, row in [*body, (body[-1][0] + 1, [])]:
        if start is not None and place not in plain:
            found.append((title, start, place - 1))
            start = None
        elif start is None and place in plain:
            start = place
        if place in headed:
            title = next(words_of(c) for c in row if not is_empty(c))
    rows = dict(body)
    # A note under the table is no part of it.
    return [
        run
        for run in found
        if any(
            is_figure(cell_at(rows[place], at))
            for place in range(run[1], run[2] + 1)
            if place in rows
            for at in figures
        )
    ]


def unit_runs(body):
    """The runs of a sheet of single figures: side by side only what has one unit.

    500 con beside 30.000.000 đồng says nothing; given figures and results stand apart.
    """
    found, before = [], None
    for place, row in body:
        unit = words_of(cell_at(row, 2)), words_of(cell_at(row, 3)) in GIVEN
        if before == unit:
            found[-1][2] = place
        else:
            found.append(["", place, place])
        before = unit
    return [tuple(run) for run in found if run[2] > run[1]]


SINGLE = {words[:4] for words in figure_sheet.WORDS.values()}
GIVEN = {words[4] for words in figure_sheet.WORDS.values()}


def tables(decoded):
    """What charts may show: a dict for every table of the plan with two rows of figures."""
    found = []
    for sheet in decoded["sheets"]:
        rows = [row for row in sheet["rows"] if type(row) is list]
        if len(rows) != len(sheet["rows"]) or sheet.get("pivot"):
            continue
        top = title_row(rows)
        if top is None:
            # Names beside their values have no titles.
            one = table_of(sheet["name"], rows, None, ["Tên", "Giá trị"], len(rows))
            found += [one] if one else []
        while top is not None:
            titles = titles_of(rows[top])
            end = next_table(rows, top, titles)
            one = table_of(sheet["name"], rows, top, titles, end)
            found += [one] if one else []
            top = title_row(rows, end)
    return found[:MOST_TABLES]


def next_table(rows, top, titles):
    """Where the next row of titles of the sheet stands, or the end of the sheet."""
    _, figures = columns_of(titles, rows[top + 1 :])
    for place in range(top + 2, len(rows) - 1):
        again = titles_of(rows[place])
        before = [cell for cell in rows[place - 1] if not is_empty(cell)]
        # "Nước lọc | Miễn phí" in the middle of a list is an item, no new titles.
        apart = len(before) < 2 or again == titles or is_total(words_of(before[0]))
        if (
            again
            and apart
            and any(words_of(cell_at(rows[place], at)) for at in figures)
            and any(is_figure(cell) for cell in rows[place + 1])
        ):
            return place
    return len(rows)


def table_of(name, rows, top, titles, end):
    """One table of a sheet with the runs of its plain rows, or None."""
    first = 0 if top is None else top + 1
    body = rows[first:end]
    under = [row[0] for row in body if row and not is_empty(row[0])]
    if not titles[0] and sum(map(bool, map(words_of, under))) * 2 > len(under):
        titles = ["Tên", *titles[1:]]
    names, figures = columns_of(titles, body)
    if not names or not figures:
        return None
    numbered = list(enumerate(body, first + 1))
    single = tuple(titles[:4]) in SINGLE
    runs = (
        unit_runs(numbered)
        if single
        else runs_of(numbered, titles, names, figures, name)
    )
    if not runs:
        return None
    return dict(
        sheet=name,
        titles=titles,
        top=top,
        names=names,
        figures=figures,
        runs=runs,
        single=single,
    )


def choices(found, decoded):
    """{"names", "values", "parts", "factors"}: every answer CORE may give and its place."""
    names, values, parts, factors = {}, {}, {}, {}
    rows = {sheet["name"]: sheet["rows"] for sheet in decoded["sheets"]}

    def put(held, label, at, place):
        if label in held:
            label = f"{label} (cột {column_letters(at + 1)})"
        held.setdefault(label, place)

    for number, table in enumerate(found):
        head = f"{table['sheet']} › "
        own = rows[table["sheet"]]
        for at in table["names"]:
            put(names, head + table["titles"][at][:LABEL_CHARS], at, (number, at))
        for at in table["figures"]:
            put(values, head + table["titles"][at][:LABEL_CHARS], at, (number, at))
            made = factors_of(cell_at(own[table["runs"][0][1] - 1], at)) - {at}
            if made:
                factors[(number, at)] = made
        if len(table["runs"]) < 2:
            continue
        for place, (title, first, last) in enumerate(table["runs"]):
            label = title or named_rows(own, table, first, last)
            parts[f"{head}{label} ({first}-{last})"] = (number, place)
    return dict(names=names, values=values, parts=parts, factors=factors)


def named_rows(rows, table, first, last):
    """A part without a title, by its rows: all of them for single figures."""
    at = table["names"][0]
    texts = [words_of(cell_at(row, at)) for row in rows[first - 1 : last]]
    texts = [text for text in texts if text]
    if table["single"]:
        return ", ".join(texts)[:PART_CHARS]
    return " … ".join(dict.fromkeys((*texts[:1], *texts[-1:])))[:LABEL_CHARS]


def factors_of(cell):
    """The columns a line total multiplies: a count and the price of one."""
    formula = formula_in(cell) or ""
    # "=C2/B2*100" is a share, not what a count and a price come to.
    if "*" not in formula or re.search(r"[+-]|/\s*\$?[A-Z]", formula):
        return set()
    # "=IF(C2>=B2,C2*5%,0)" only compares the target.
    formula = TARGET.sub(" ", formula)
    letters = {
        re.sub(r"[$\d]", "", m["first"] or "") for m in REFERENCE.finditer(formula)
    }
    return {column_number(letter) - 1 for letter in letters if letter}


def misses(found, held, decoded, request):
    """Whether the charts of the plan leave out the column the user wants to see.

    "Biểu đồ cột điểm trung bình" came with the marks of one subject, and "biểu đồ cột lương
    từng người" with the wage of a day beside the days (live 2027-01-02).
    """
    # "Theo tháng" names the rows.
    titles = {
        label: title
        for label, (number, at) in held["values"].items()
        if not PERIOD.fullmatch((title := found[number]["titles"][at]).strip())
    }
    told = {titles[label] for label in told_among(titles, request)}
    shown, each, apart = set(), [], False
    for sheet in decoded["sheets"]:
        for chart in sheet.get("charts") or ():
            name, mark, cells = str(chart.get("data") or "").rpartition("!")
            home = name.strip().strip("'") if mark else sheet["name"]
            letters = re.findall(r"[A-Z]{1,3}", cells.replace("$", "").upper())
            if not letters:
                continue
            first, last = column_number(letters[0]) - 1, column_number(letters[-1]) - 1
            own = [t for t in found if t["sheet"] == home and is_read(cells, t)]
            # A small summary under the list, which is no table here, has a chart of its own.
            apart = apart or not own
            for table in own:
                each.append({*table["titles"][first : last + 1]})
                shown |= each[-1]
                names = str(chart.get("categories") or "").split("!")[-1]
                if by_rows(names):
                    # One line for each branch over the quarters of the title row.
                    continue
                if 2 * lines_of(cells) <= lines_of(str(chart.get("categories") or "")):
                    # "B6:D6" beside the names of three people.
                    return True
                if drawn_by_figures(chart, table):
                    # The marks of one subject over those of another.
                    return True
                if not any(first <= at <= last for at in table["figures"]):
                    # Bars of the names of people show nothing.
                    return True
                if first in table["names"] and not names.replace("$", "").startswith(
                    column_letters(first + 1)
                ):
                    # "A4:B8" without names drew the departments as a row of zeros.
                    return True
                if reaches_total(cells, table, decoded):
                    return True
    if apart:
        return False
    if not told:
        # A count and a price beside what they come to, which nothing shows. "So sánh giá
        # bán" means the price, and a tax is no such result.
        for (number, at), factors in held["factors"].items():
            own = found[number]["titles"]
            made = {own[place] for place in factors if place < len(own)}
            # "Nhập xuất tồn" shows what is left too, and that is a factor of its value.
            drawn = [one for one in each if one & made and one <= made | {own[at]}]
            if (
                len(made) > 1
                and (
                    own[at] not in shown
                    # The wages stand in one chart, and their two factors in another.
                    or any(len(one) > 1 for one in drawn)
                )
                # "Biểu đồ lương từng người" is no “Lương ngày” where the wages stand too.
                and (not may_be_meant(shown, request) or is_named(own[at], request))
                and any(not is_compared(one, request) for one in drawn)
            ):
                return True
    for (number, at), factors in held["factors"].items():
        # The wage of a day beside the wages, in the same chart or in one of its own.
        own = found[number]["titles"]
        made = {own[place] for place in factors if place < len(own)}
        if (
            own[at] in told
            # "… doanh thu. Thêm một biểu đồ tròn số lượng": both were asked for.
            and not asks_for_more(request)
            and any(one & (made - told) for one in each)
        ):
            return True
    # "Tổng doanh thu" of a summary is the sales too.
    shown |= {re.sub(r"(?i)^tổng ", "", title).capitalize() for title in shown}
    return any(
        title not in shown and not shows_parts(title, shown, found, decoded, request)
        for title in told
    )


def shows_parts(title, shown, found, decoded, request):
    """Whether the charts show every column this one adds up: "điểm các môn" of “Tổng điểm”."""
    if is_told(title, told_columns(request)):
        return False
    rows = {sheet["name"]: sheet["rows"] for sheet in decoded["sheets"]}
    for table in found:
        for at, name in enumerate(table["titles"]):
            cell = cell_at(rows[table["sheet"]][table["runs"][0][1] - 1], at)
            text = re.sub(r"[$\d]", "", formula_in(cell) or "")
            area = re.fullmatch(r"=SUM\(([A-Z]{1,3}):([A-Z]{1,3})\)", text)
            if name != title or not (
                area or re.fullmatch(r"=[A-Z]+(?:\+[A-Z]+)+", text)
            ):
                continue
            places = [column_number(one) - 1 for one in re.findall(r"[A-Z]+", text[1:])]
            if area:
                first, last = (column_number(one) - 1 for one in area.groups())
                places = range(first, last + 1)
            if {*(table["titles"][one] for one in places)} <= shown:
                return True
    return False


def is_compared(titles, request):
    """Whether the request begins with the one column of a chart: "So sánh lãi suất …"."""
    words = re.findall(r"\w+", fold(next(iter(titles))))[:2]
    text = " ".join(re.findall(r"\w+", fold(request)))
    return (
        len(titles) == 1
        and ANY_CHART.fullmatch(told_columns(request)) is not None
        and re.search(rf"\b(?:so sanh|bang) {' '.join(words)}\b", text) is not None
    )


def is_named(title, request):
    """Whether the words about the chart hold the first word of a title: "lương", "điểm"."""
    words = re.findall(r"\w+", fold(title))
    words = [word for word in words if word not in ("tong", "total", "so")]
    return bool(words) and words[0] in re.findall(r"\w+", told_columns(request))


def is_read(cells, table):
    """Whether a range reads the rows of this table: two may stand on one sheet."""
    ends = [int(end) for end in re.findall(r"(?<=[A-Z])\d+", cells.replace("$", ""))]
    first, last = table["runs"][0][1], table["runs"][-1][2]
    return not ends or (min(ends) <= last and max(ends) >= first)


def reaches_total(cells, table, decoded):
    """Whether a range goes past the rows of the table into the one that adds them up."""
    ends = [int(end) for end in re.findall(r"(?<=[A-Z])\d+", cells.replace("$", ""))]
    rows = next(s["rows"] for s in decoded["sheets"] if s["name"] == table["sheet"])
    if not ends or not table["runs"][-1][2] < max(ends) <= len(rows):
        return False
    row = rows[max(ends) - 1]
    label = words_of(cell_at(row, table["names"][0]))
    # "Tổng vệ sinh" may be one of the costs, and "Tổng chi phí" a line of a statement.
    return is_total(label) and (
        # A sum over another sheet counts nothing twice.
        any(re.search(r"SUM\([^!]*$", (formula_in(c) or "").upper()) for c in row)
        or fold(label).strip() in ("tong", "tong cong", "cong", "total")
    )


def by_rows(names):
    """Whether the names of a chart stand side by side in one row: "B1:E1"."""
    found = re.fullmatch(r"([A-Z]{1,3})(\d+):([A-Z]{1,3})(\d+)", names.replace("$", ""))
    return bool(found) and found[2] == found[4] and found[1] != found[3]


def asks_for_more(request):
    """Whether the user names two charts, or two things for one."""
    words = fold(request)
    return (
        len(re.findall(r"\b(?:bieu do|do thi|charts?|graphs?)\b", words)) > 1
        or len({a or b for a, b in SHAPES.findall(words)}) > 1
        or re.search(r"\b(?:va|and)\b", told_columns(request)) is not None
    )


def drawn_by_figures(chart, table):
    """Whether the bars of a chart are named by a column of figures, where names stand."""
    place = re.match(
        r"([A-Z]{1,3})\d*:", str(chart.get("categories") or "").split("!")[-1]
    )
    if not place or chart.get("type") == "scatter":
        return False
    at = column_number(place[1]) - 1
    title = table["titles"][at] if at < len(table["titles"]) else ""
    return (
        at in table["figures"]
        and at not in table["names"]
        and not PERIOD.fullmatch(title.strip())
        and not NUMBERED.match(fold(title))
    )


def lines_of(cells):
    """How many rows a range spans."""
    # "'Lương T12'!A2:A4" has three.
    cells = cells.rpartition("!")[2].replace("$", "")
    ends = [int(end) for end in re.findall(r"(?<=[A-Z])\d+", cells)]
    return max(ends) - min(ends) + 1 if ends else 0


SOURCE = re.compile(r"=\s*(?:'([^']+)'|(\w+))!\$?([A-Z]{1,3})\$?(\d+)\s*")


def with_right_sources(decoded):
    """The plan with a column that is read from another sheet taken from under its own title.

    “Tổng lương” of a sheet for the chart read the days: ='Bảng lương'!C2 (measured twice on
    2027-01-02). Anywhere else “Tồn đầu” may well read the “Tồn cuối” of the month before.
    """
    titled = {}
    for sheet in decoded["sheets"]:
        top = title_row(sheet["rows"])
        if top is not None:
            titles = [words_of(cell).lower() for cell in sheet["rows"][top]]
            titled[sheet["name"]] = (top, titles)
    sheets = []
    for sheet in decoded["sheets"]:
        top, titles = titled.get(sheet["name"], (0, []))
        rows = [list(row) for row in sheet["rows"]]
        if not CHART_SHEET.search(sheet["name"]):
            titles = []
        for at, title in enumerate(titles):
            for row in rows[top + 1 :] if title else ():
                read = SOURCE.fullmatch(formula_in(cell_at(row, at)) or "")
                name = read and (read[1] or read[2])
                if not read or name == sheet["name"] or name not in titled:
                    continue
                first, there = titled[name]
                column = column_number(read[3]) - 1
                if (
                    int(read[4]) > first + 1
                    and column < len(there)
                    and there[column] != title
                    and there.count(title) == 1
                ):
                    letters = column_letters(there.index(title) + 1)
                    cell = row[at] if type(row[at]) is dict else {}
                    formula = f"='{name}'!{letters}{read[4]}"
                    row[at] = {**cell, "formula": formula}
        same = rows == [list(row) for row in sheet["rows"]]
        sheets.append(sheet if same else {**sheet, "rows": rows})
    if all(new is old for new, old in zip(sheets, decoded["sheets"])):
        return decoded
    return {**decoded, "sheets": sheets}


def said_over(plan):
    """The sheets where every row repeats the figures of the others, under its own name.

    The pupils of four classes stood four times, as “Lớp A” to “Lớp D” beside each class
    (measured 2027-01-02).
    """
    found = []
    for table in tables(plan):
        rows = next(s["rows"] for s in plan["sheets"] if s["name"] == table["sheet"])
        label = table["names"][0]
        body = [row for _, a, b in table["runs"] for row in rows[a - 1 : b]]
        typed = {
            tuple(
                value
                for at, cell in enumerate(row)
                if at != label and type(value := value_of(cell)) in (int, float)
            )
            for row in body
        }
        names = [words_of(cell_at(row, label)).lower() for row in body]
        titles = [title.lower() for title in table["titles"] if title]
        ends = {*titles, *(title.split()[-1] for title in titles)}
        if (
            len(body) > 2
            and len(typed) == 1
            and len({*next(iter(typed))}) > 2
            # "Tuần 1" beside "Buổi 1" is a grid of its own.
            and all(name in ends and not name.isdigit() for name in names)
        ):
            found.append(table["sheet"])
    return found


def named_by(table, rows):
    """The names of the plain rows of a table."""
    at = table["names"][0]
    return [
        words_of(cell_at(row, at)).lower()
        for _, first, last in table["runs"]
        for row in rows[table["sheet"]][first - 1 : last]
    ]


def is_copy(table, found, rows):
    """Whether a table on a sheet made for a chart only repeats another sheet, row by row."""
    if not CHART_SHEET.search(table["sheet"]):
        return False
    own = {title for title in table["titles"] if title}
    held = {at for _, first, last in table["runs"] for at in range(first, last + 1)}
    held.add(table["top"] + 1 if table["top"] is not None else 0)
    for number, row in enumerate(rows[table["sheet"]], 1):
        texts = [text for text in map(words_of, row) if text]
        # A comment under the copy stands nowhere else.
        below = number > min(held)
        if number not in held and below and texts and not is_total(texts[0]):
            return False
    return any(
        own <= {*other["titles"]} and named_by(table, rows) == named_by(other, rows)
        for other in found
        if other["sheet"] != table["sheet"] and not CHART_SHEET.search(other["sheet"])
    )


def without_copies(decoded, found):
    """(The plan, its tables) without the sheets that copy a table to draw a chart from it.

    The copy holds typed results, so its chart would stay as it is when a figure changes.
    """
    rows = {sheet["name"]: sheet["rows"] for sheet in decoded["sheets"]}
    copies = [is_copy(table, found, rows) for table in found]
    copied = {table["sheet"] for table, copy in zip(found, copies) if copy}
    copied -= {table["sheet"] for table, copy in zip(found, copies) if not copy}
    texts = [
        formula_in(cell) or ""
        for sheet in decoded["sheets"]
        if sheet["name"] not in copied
        for row in sheet["rows"]
        for cell in row
    ]
    copied = {name for name in copied if not any(name in text for text in texts)}
    sheets = [sheet for sheet in decoded["sheets"] if sheet["name"] not in copied]
    return (
        {**decoded, "sheets": sheets},
        [table for table in found if table["sheet"] not in copied],
    )


def specs(found, held, answer, room=MOST_DRAWN, english=False):
    """({sheet name: [chart of the plan]}, how many had no room) of the answer."""
    asked = []
    for one in answer["charts"]:
        home = places_of(held, one)
        if one["type"] not in KINDS or home is None:
            continue
        number, label, places, part = home
        table = found[number]
        places = places[:1] if one["type"] == "pie" else sorted(places)
        charts = []
        for run in [table["runs"][part[1]]] if part else table["runs"]:
            # Right under the titles one block of columns makes one chart with a legend.
            headed = table["top"] is not None and run[1] == table["top"] + 2
            groups = []
            for at in places:
                if headed and groups and groups[-1][-1] == at - 1:
                    groups[-1].append(at)
                else:
                    groups.append([at])
            charts += [
                (
                    table["sheet"],
                    chart_of(one["type"], table, label, group, run, headed, english),
                )
                for group in groups
            ]
        asked.append(charts)
    drawn, left = in_turn(asked, room)
    charts = {}
    for name, chart in drawn:
        charts.setdefault(name, []).append(chart)
    return charts, left


def chart_of(kind, table, label, group, run, headed, english=False):
    """One chart over the cells of the plan."""
    titles, (part, first, last) = table["titles"], run
    both, by = ("and", "by") if english else ("và", "theo")
    shown = f" {both} ".join(titles[at] for at in group)
    title = f"{shown} {by} {titles[label][:1].lower()}{titles[label][1:]}"
    title += f" – {part}" if part else ""
    start = first - 1 if headed else first
    return dict(
        type=kind,
        title=title[:100],
        data=range_text(start, group[0] + 1, last, group[-1] + 1),
        categories=range_text(first, label + 1, last, label + 1),
        titles_from_data=headed,
    )


def with_charts(decoded, drawn):
    """The plan with these charts beside their tables, after those it has."""
    sheets = [
        {**sheet, "charts": [*(sheet.get("charts") or ()), *drawn[sheet["name"]]]}
        if sheet["name"] in drawn
        else sheet
        for sheet in decoded["sheets"]
    ]
    return {**decoded, "sheets": sheets}


def without_charts(decoded):
    """The plan for a user who wants none."""
    return {**decoded, "sheets": [{**s, "charts": []} for s in decoded["sheets"]]}


def without_spare_charts(decoded, plan):
    """The plan without a chart drawn twice and without the sheet made for a chart alone.

    Live 2027-01-02: a sheet "Biểu đồ" held two titles and nothing else, or the same chart as
    the sheet of the table. ``plan`` is the checked form of ``decoded``.
    """
    seen, sheets = set(), []
    for sheet, checked in zip(decoded["sheets"], plan["sheets"], strict=True):
        charts = []
        for chart, read in zip(
            sheet.get("charts") or (), checked["charts"], strict=True
        ):
            drawn = read["type"], read["data_sheet"], read["data"]
            if drawn not in seen:
                charts.append(chart)
            seen.add(drawn)
        same = len(charts) == len(sheet.get("charts") or ())
        sheets.append(sheet if same else {**sheet, "charts": charts})
    texts = [formula_in(c) or "" for s in sheets for row in s["rows"] for c in row]
    texts += [str(c.get("data")) for s in sheets for c in s.get("charts") or ()]
    kept = []
    for sheet in sheets:
        rows = [row for row in sheet["rows"] if any(not is_empty(cell) for cell in row)]
        bare = len(rows) < 3 and not any(is_figure(c) for row in rows for c in row)
        bare = bare and not sheet.get("charts") and not sheet.get("pivot")
        first = (
            words_of(next((c for c in rows[0] if not is_empty(c)), None))
            if rows
            else ""
        )
        named = CHART_SHEET.search(f"{sheet['name']} {first}")
        if bare and named and not any(sheet["name"] in text for text in texts):
            continue
        kept.append(sheet)
    if not kept or (
        len(kept) == len(sheets)
        and all(new is old for new, old in zip(kept, decoded["sheets"], strict=True))
    ):
        return decoded
    return {**decoded, "sheets": kept}


# "Tổng hợp", "Tổng công ty" and "tổng giám đốc" ask for no sum.
SUM_ASKED = re.compile(
    r"\b(?:tổng(?! (?:hợp|kết|quan|quát|công ty|cục|đài|đại lý|duyệt|giám đốc|vệ sinh))"
    r"|totals?)\b",
    re.IGNORECASE,
)
NO_SUM = re.compile(
    r"\b(?:không|đừng|khỏi|chẳng|no|not|don't|without)(?: [^\W\d_]+){0,3}? (?:tổng|totals?)\b",
    re.IGNORECASE,
)
# Three offers to choose from are not added up, unless the row itself is asked for.
CHOICE = re.compile(r"\b(?:so sánh|chọn|compare|choose)\b", re.IGNORECASE)
SUM_ROW = re.compile(
    r"\b(?:(?:dòng|hàng) tổng|tổng cộng|(?:total|sum) (?:row|line)|grand total)\b",
    re.IGNORECASE,
)
UNIT_PRICE = re.compile(r"\W*(?:đơn giá|giá|unit price|price)\b", re.IGNORECASE)
WHOLE_COLUMN = re.compile(r"(?<![A-Z])[A-Z]{1,3}:[A-Z]{1,3}(?![A-Z\d])")


def asks_for_sum(request):
    """Whether the user wants a last row that adds up."""
    request = NO_SUM.sub(" ; ", request)
    wanted = SUM_ROW if CHOICE.search(request) else SUM_ASKED
    return wanted.search(request) is not None


def summed_columns(rows, table, result):
    """The columns to add up: a result and what is made of it by adding, or none.

    "Tiền điện" goes into "Tổng tiền" with the rent: a sum of the first alone would be read
    as the whole.
    """
    found, row = [result], rows[table["runs"][0][1] - 1]
    for at, cell in enumerate(row):
        formula = (formula_in(cell) or "").replace("$", "")
        read = {
            column_number(re.sub(r"\d", "", m["first"] or "A")) - 1
            for m in REFERENCE.finditer(formula)
        }
        if at == result or not read & {*found}:
            continue
        if not re.fullmatch(r"=[A-Z]{1,3}\d+(?:[+-][A-Z]{1,3}\d+)+", formula):
            return []
        found.append(at)
    return found


def with_asked_total(decoded, request, label="Tổng cộng"):
    """The plan with the last row the user asks for, where a list of products has none.

    "Tính lương, tổng quỹ lương" came without that sum in two of seven tables, and the answer
    told of none (measured 2027-01-02).
    """
    found = [t for t in tables(decoded) if not CHART_SHEET.search(t["sheet"])]
    if len(found) != 1 or not asks_for_sum(request):
        return decoded
    table, held = found[0], choices(found, decoded)
    sheet = next(s for s in decoded["sheets"] if s["name"] == table["sheet"])
    rows, runs = sheet["rows"], table["runs"]
    results = [at for (_, at), made in held["factors"].items() if len(made) > 1]
    cells = [cell for s in decoded["sheets"] for row in s["rows"] for cell in row]
    texts = [(formula_in(cell) or "").upper().replace("$", "") for cell in cells]
    if (
        len(runs) != 1
        or len(results) != 1
        or runs[0][2] != len(rows)
        or results[0] == table["names"][0]
        # "Cộng tiền hàng", or a note: the last row is no product.
        or not factors_of(cell_at(rows[-1], results[0]))
        or UNIT_PRICE.match(table["titles"][results[0]])
        # A rank or an average over "D:D" would count the new row too.
        or any("SUM(" in text or WHOLE_COLUMN.search(text) for text in texts)
        or any(is_total(words_of(row[0])) for row in rows[runs[0][1] - 1 :] if row)
    ):
        return decoded
    places = summed_columns(rows, table, results[0])
    if not places:
        return decoded
    row = [None] * max(map(len, rows))
    row[table["names"][0]] = {"value": label, "bold": True}
    for at in places:
        above, letters = cell_at(rows[-1], at), column_letters(at + 1)
        shown = above.get("number_format") if type(above) is dict else None
        row[at] = {"formula": f"=SUM({letters}{runs[0][1]}:{letters}{len(rows)})"}
        row[at] |= {"bold": True} | ({"number_format": shown} if shown else {})
    return {
        **decoded,
        "sheets": [
            {**s, "rows": [*rows, row]} if s is sheet else s for s in decoded["sheets"]
        ],
    }
