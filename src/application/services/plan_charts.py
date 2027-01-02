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
from src.application.services.office_plan_contract import (
    column_letters,
    column_number,
    range_text,
)
from src.application.services.sheet_charts import (
    KINDS,
    MOST_DRAWN,
    in_turn,
    is_told,
    places_of,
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
    if "*" not in formula or re.search(r"[+-]", formula):
        return set()
    letters = {
        re.sub(r"[$\d]", "", m["first"] or "") for m in REFERENCE.finditer(formula)
    }
    return {column_number(letter) - 1 for letter in letters if letter}


def misses(found, held, decoded, request):
    """Whether the user names a column for the chart and no chart of the plan shows it.

    "Biểu đồ cột điểm trung bình" came with the marks of one subject (live 2027-01-02).
    """
    words = told_columns(request)
    told = {
        found[number]["titles"][at]
        for label, (number, at) in held["values"].items()
        # "Theo tháng" names the rows.
        if is_told(label, words)
        and not PERIOD.fullmatch(found[number]["titles"][at].strip())
    }
    shown = set()
    for sheet in decoded["sheets"]:
        for chart in sheet.get("charts") or ():
            name, mark, cells = str(chart.get("data") or "").rpartition("!")
            home = name.strip().strip("'") if mark else sheet["name"]
            letters = re.findall(r"[A-Z]{1,3}", cells.replace("$", "").upper())
            if not letters:
                continue
            first, last = column_number(letters[0]) - 1, column_number(letters[-1]) - 1
            for table in found:
                if table["sheet"] == home:
                    shown |= {*table["titles"][first : last + 1]}
    # "Tổng doanh thu" of a summary is the sales too.
    shown |= {re.sub(r"(?i)^tổng ", "", title).capitalize() for title in shown}
    return bool(told - shown)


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
