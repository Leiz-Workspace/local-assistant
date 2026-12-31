"""The computed lines of an Excel workbook, one for each sheet that is a clean table (ADR-252 §2.7).

Asked who earns the most, the model named the wrong one of 40 rows it had read in full
(2026-12-31). A sheet with something the model does not see, or with a formula whose result is
neither in the file nor worked out here, gets no line.
"""

import io
import re
from datetime import date, datetime, time

from src.application.services.table_sums import sheet_line

SUFFIX = ".xlsx"
MOST_BYTES = 2 * 1024 * 1024
MOST_ROWS, MOST_COLUMNS, MOST_SHEETS = 20000, 40, 4
MAX_LINES_BYTES = 2400
# A result that is a day would be added up as a number.
DATED = re.compile(r"TODAY|EDATE|DATE\(|[ymd]{2}", re.IGNORECASE)
# Three digits after the mark could also be thousands: 35.125.
_THREE = re.compile(r"-?\d{1,3}\.\d{3}")


def text_of(value, number_format):
    """A cell as the text a table file would hold, so that a number is read in one way only."""
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        if isinstance(value, datetime) and value.time() == time():
            value = value.date()
        if isinstance(value, date) and not isinstance(value, datetime):
            return value.strftime("%d/%m/%Y")
        return " ".join(str(value).split())
    percent = "%" in str(number_format)
    value = round(value * 100, 10) if percent else value
    text = format(value, "f") if isinstance(value, float) else str(value)
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text + "0" * bool(_THREE.fullmatch(text)) + "%" * percent


def hides(sheet):
    """Whether a sheet, or a row or column of it, is hidden from the user."""
    return sheet.sheet_state != "visible" or any(
        item.hidden
        for item in (*sheet.row_dimensions.values(), *sheet.column_dimensions.values())
    )


def results_of(book):
    """The host's own results of the formulas of a small workbook, or None."""
    from apps.harness.edit_plan_tool import RESULT_CELLS, worked_out

    if sum(s.max_row * s.max_column for s in book.worksheets) > RESULT_CELLS:
        return None
    return worked_out(book.worksheets)


def sheet_rows(sheet, formulas, results=None):
    """The rows of a sheet as texts of one width, or None when a line could mislead."""
    if hides(sheet) or sheet.max_row > MOST_ROWS or sheet.max_column > MOST_COLUMNS:
        return None
    rows = []
    for cells, sources in zip(sheet.iter_rows(), formulas.iter_rows()):
        row = []
        for cell, source in zip(cells, sources):
            value = cell.value
            if value is None and source.value is not None:
                # A file no Excel has saved yet holds the formula alone.
                value = results and results.shown(
                    sheet.title, source.row, source.column
                )
                if type(value) not in (int, float) or DATED.search(
                    f"{source.value} {source.number_format}"
                ):
                    return None
            row.append(text_of(value, cell.number_format))
        if any(row):
            rows.append(row)
    filled = [n for n, column in enumerate(zip(*rows)) if any(column)]
    if not filled:
        return None
    return [row[filled[0] : filled[-1] + 1] for row in rows]


def workbook_line(content):
    """The lines of the first sheets of a workbook, one after the other, or ""."""
    if len(content) > MOST_BYTES:
        return ""
    import openpyxl

    values = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
    formulas = openpyxl.load_workbook(io.BytesIO(content))
    told, results = "", results_of(formulas)
    for sheet in values.worksheets[:MOST_SHEETS]:
        rows = sheet_rows(sheet, formulas[sheet.title], results)
        line = sheet_line(sheet.title, rows) if rows else ""
        longer = f"{told} {line}".strip()
        if line and len(longer.encode("utf-8")) <= MAX_LINES_BYTES:
            told = longer
    return told
