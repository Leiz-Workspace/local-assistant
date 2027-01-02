"""The page around a table the model planned itself: its name on top, a grid, a clear first row.

Workbooks from a template have their name, their borders and their amounts laid out (ADR-237).
A table planned freely started at A1 with nothing around it (seen on 2026-12-30). The rows
move down for the name, and every formula and chart follows them.

Pure functions: no store, no logging, no I/O.
"""

from __future__ import annotations

import re

from src.application.services.file_claim_guard import fold
from src.application.services.office_plan_contract import (
    column_letters,
    resolve_row_references,
)

REFERENCE = re.compile(
    r'(?P<text>"(?:[^"]|"")*")'
    r"|(?P<sheet>(?:'(?:[^']|'')+'|(?<![\w.'])[^\W\d][\w.]*)!)?"
    r"(?<![\w.$])(?P<first>\$?[A-Z]{1,3}\$?\d+)(?::(?P<last>\$?[A-Z]{1,3}\$?\d+))?(?![\w(.])"
)
# Their results depend on where a row stands, not only on what it holds.
PLACED = re.compile(r"\b(?:ROW|OFFSET|INDIRECT|ADDRESS|CELL)\(", re.IGNORECASE)
CHART_ASKED = re.compile(r"\bbieu do\b|\bdo thi\b|\bcharts?\b|\bgraphs?\b")


def value_of(cell):
    """What a cell of a plan shows, without its formula."""
    return cell.get("value") if type(cell) is dict else cell


def formula_in(cell):
    """The formula of a cell, in either of the two places the planner writes one."""
    if type(cell) is dict and type(cell.get("formula")) is str:
        return cell["formula"]
    value = value_of(cell)
    return value if type(value) is str and value.startswith("=") else None


def as_formula(cell):
    """A cell that names a column of its row, in the form the contract resolves."""
    formula = formula_in(cell)
    if formula is None or "[@" not in formula:
        return cell
    rest = cell.items() if type(cell) is dict else ()
    return {**{k: v for k, v in rest if k != "value"}, "formula": formula}


def kind_of(sheet):
    """ "table" under a row of titles, "facts" for names beside their values, or None."""
    rows = sheet["rows"]
    if len(rows) < 2 or any(sheet.get(key) for key in ("layout", "pivot")):
        return None
    first = [value_of(cell) for cell in rows[0]]
    if len(first) < 2 or not all(type(row) is list and row for row in rows):
        return None
    if any(formula_in(cell) for cell in rows[0][:1]):
        return None
    titled = all(type(value) is str and value.strip() for value in first)
    if titled and not any(formula_in(cell) for cell in rows[0]):
        return "table" if max(map(len, rows)) <= len(first) else None
    named = all(
        len(row) == 2 and type(value_of(row[0])) is str and not formula_in(row[0])
        for row in rows
    )
    return "facts" if named else None


def moved(text, own, offsets):
    """A formula or a range whose cells stand lower; ``own`` is the sheet it is on."""

    def down(match):
        if match["text"]:
            return match[0]
        name = match["sheet"]
        name = name[:-1].strip("'").replace("''", "'") if name else own
        more = offsets.get(name, 0)
        cells = [
            re.sub(r"\d+$", lambda number: str(int(number[0]) + more), cell)
            for cell in (match["first"], match["last"])
            if cell
        ]
        return (match["sheet"] or "") + ":".join(cells)

    return REFERENCE.sub(down, text)


def with_titles_in_place(decoded):
    """The plan without the name of the file in front of the titles of a table.

    Live 2027-01-02: "Monthly Rainfall 2027 | Month | Rainfall" stood over "Jan | 20", so
    every title was one column too far right.
    """

    def width(row):
        return max(
            (at for at, c in enumerate(row, 1) if c not in (None, "", {})), default=0
        )

    sheets = []
    name = re.sub(r"\.xlsx$", "", str(decoded.get("title") or "")).strip().casefold()
    for sheet in decoded["sheets"]:
        rows = sheet["rows"]
        wide = {width(row) for row in rows[1:] if width(row)}
        if (
            len(name.split()) > 2
            and len(rows) > 2
            and rows[0]
            and str(value_of(rows[0][0]) or "").strip().casefold() == name
            and wide == {width(rows[0]) - 1}
            # An empty cell the planner wrote is a column the user fills in.
            and max(map(len, rows[1:])) < len(rows[0])
        ):
            sheet = {**sheet, "rows": [rows[0][1:], *rows[1:]]}
        sheets.append(sheet)
    if all(new is old for new, old in zip(sheets, decoded["sheets"])):
        return decoded
    return {**decoded, "sheets": sheets}


def moved_range(text, own, offsets):
    """The range of a chart; the planner writes "Danh sách!B2:B5" without the quotes."""
    name, mark, cells = text.rpartition("!")
    if not mark:
        return moved(text, own, offsets)
    name = name.strip()
    bare = name[1:-1].replace("''", "'") if name[:1] == name[-1:] == "'" else name
    return f"{name}!{moved(cells, bare, offsets)}"


def moved_cell(cell, own, offsets):
    """A cell with its formula rewritten for the new rows."""
    formula = formula_in(cell)
    if formula is None:
        return cell
    if type(cell) is dict and type(cell.get("formula")) is str:
        return {**cell, "formula": moved(formula, own, offsets)}
    if type(cell) is dict:
        return {**cell, "value": moved(formula, own, offsets)}
    return moved(formula, own, offsets)


def framed(decoded, request, language="vi", charted=False):
    """(The decoded plan with a page around every table, how far each sheet moved)."""
    kinds = {sheet["name"]: kind_of(sheet) for sheet in decoded["sheets"]}
    cells = [cell for s in decoded["sheets"] for row in s["rows"] for cell in row]
    if not any(kinds.values()) or any(
        PLACED.search(formula_in(c) or "") for c in cells
    ):
        return decoded, {}
    # The name and an empty row; names beside values get titles of their own too.
    offsets = {
        name: {"table": 2, "facts": 3}.get(kind, 0) for name, kind in kinds.items()
    }
    titles = ["Thông tin", "Giá trị"] if language == "vi" else ["Item", "Value"]
    sheets = []
    for place, sheet in enumerate(decoded["sheets"]):
        name, kind = sheet["name"], kinds[sheet["name"]]
        rows = sheet["rows"]
        if sheet.get("header") is not False:
            rows = resolve_row_references([[as_formula(c) for c in r] for r in rows])
        rows = [[moved_cell(cell, name, offsets) for cell in row] for row in rows]
        charts = [
            {
                key: moved_range(value, name, offsets)
                if key in ("data", "categories", "anchor") and type(value) is str
                else value
                for key, value in chart.items()
            }
            for chart in sheet.get("charts") or ()
        ]
        new = {**sheet, "charts": charts}
        if kind is None:
            sheets.append({**new, "rows": rows})
            continue
        if kind == "facts":
            rows = [titles, *rows]
            if not charted and not CHART_ASKED.search(fold(request)):
                # Figures of different units side by side: 12.000 đồng beside 0,1 kg.
                new["charts"] = []
        wide = max(map(len, rows))
        whole = decoded["title"] if place == 0 else name
        title = re.sub(r"\.xlsx$", "", str(whole)).replace("_", " ").strip().upper()
        new |= {
            "rows": [[title], [None], *rows],
            "header": False,
            "freeze": "A4",
            "layout": {
                "header": [3, 3],
                "table": [3, len(rows) + 2],
                "banners": [[1, "title"]],
                "merges": [f"A1:{column_letters(wide)}1"],
                "heights": [[1, 26]],
                "plain": True,
            },
        }
        sheets.append(new)
    return {**decoded, "sheets": sheets}, {k: v for k, v in offsets.items() if v}
