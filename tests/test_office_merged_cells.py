"""Workbooks with merged cells: read, planned, edited, copied and kept (ADR-202 D13).

A merged title, merged column groups and a merged first column are in most sheets people
send. The edits run the real executor program and the real office worker; no model runs here.
"""

import asyncio
import io
import json
import os
import subprocess
import sys
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill

from apps.harness import edit_plan_checks, edit_plan_tool, office_text
from src.application.services.code_intent import file_code_inputs
from src.infrastructure.office_create import OfficeWorker
from src.infrastructure.xlsx_processor import process_xlsx
from tests.test_agent_file_code import done, kept_of, upload
from tests.test_office_edit_keeps_parts import (
    LIBRARY,
    kept,
    pytestmark,  # noqa: F401
    store,  # noqa: F401
    written,
)
from tests.test_office_links_and_pictures import READS, held

MERGES = [
    "A1:E1",
    "A2:A3",
    "A4:A6",
    "A7:A8",
    "A9:B9",
    "B2:B3",
    "C2:D2",
    "E2:E3",
]


@pytest.fixture
def library():
    """aevra_office as the sandbox imports it."""
    edit_plan_tool.use_library()
    import aevra_office

    return aevra_office


def saved(book):
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def budget():
    """A merged title, two header rows with merged groups, a merged first column, a total."""
    book = Workbook()
    sheet = book.active
    sheet.title = "Chi"
    for row in (
        ["DỰ TOÁN CHI PHÍ"],
        ["Nhóm", "Khoản", "Quý 1", None, "Cộng"],
        [None, None, "Kế hoạch", "Thực tế"],
        ["Cố định", "Điện", 5, 6, "=C4+D4"],
        [None, "Nước", 2, 3, "=C5+D5"],
        [None, "Gas", 1, 1, "=C6+D6"],
        ["Phát sinh", "Sửa chữa", 9, 8, "=C7+D7"],
        [None, "Sơn", 4, 4, "=C8+D8"],
        ["Tổng", None, "=SUM(C4:C8)", "=SUM(D4:D8)", "=SUM(E4:E8)"],
    ):
        sheet.append(row)
    for name in ("A2", "B2", "C2", "E2"):
        sheet[name].font = Font(bold=True)
        sheet[name].fill = PatternFill("solid", fgColor="1F4E78")
    for area in MERGES:
        sheet.merge_cells(area)
    return saved(book)


def merges(content, name="Chi"):
    sheet = load_workbook(io.BytesIO(content))[name]
    return sorted(str(item) for item in sheet.merged_cells.ranges)


def rows(content, name="Chi", first=1):
    sheet = load_workbook(io.BytesIO(content))[name]
    return [list(row) for row in sheet.iter_rows(min_row=first, values_only=True)]


def copy_of(tmp_path, store, data, *ops):  # noqa: F811
    """The copy the executor writes, accepted by the office worker with nothing lost."""
    work = tmp_path / f"work-{uuid4()}"
    work.mkdir()
    content = written(work, "chi.xlsx", data, ops)
    outcome = kept(store, content, "xlsx", data)
    assert outcome["state"] == "stored" and "lost" not in outcome, outcome
    return content


class LocalRunner:
    """Runs the program of a call with the host's own Python in a new folder."""

    ready = True

    def __init__(self, folder):
        self.folder = folder

    async def run(self, code, inputs=(), layout="data"):
        folder = self.folder / f"run-{uuid4()}"
        folder.mkdir()
        for name, content in inputs:
            (folder / name).write_bytes(content)
        ran = subprocess.run(
            [sys.executable, "-c", code.replace("/work/out/", f"{folder}/")],
            cwd=folder,
            env={**os.environ, "PYTHONPATH": str(LIBRARY)},
            capture_output=True,
        )
        assert ran.returncode == 0, ran.stderr[-800:]
        names = {name for name, _ in inputs}
        found = [(p.name, p.read_bytes()) for p in folder.iterdir()]
        return done(ran.stdout, [item for item in found if item[0] not in names])


def edit_turn(tmp_path, monkeypatch, store, data, said, *ops):  # noqa: F811
    """(what the planner read, the stored copy) of one whole file.edit_plan call."""
    seen = []

    async def plan(messages, **_):
        seen.append(messages[0]["content"])
        return json.dumps({"schema": "edit-plan-v2", "ops": list(ops)}).encode(), {}

    monkeypatch.setattr(edit_plan_tool, "sandbox_ready", lambda: True)
    harness = SimpleNamespace(inference=SimpleNamespace(plan=plan))
    owner = uuid4()
    row = upload(store, owner, "chi.xlsx", data)
    result = asyncio.run(
        edit_plan_tool.run_edit_plan(
            SimpleNamespace(
                app=SimpleNamespace(state=SimpleNamespace(product_harness=harness))
            ),
            LocalRunner(tmp_path),
            store,
            owner,
            uuid4(),
            {"source": "chi.xlsx", "request": said},
            office=OfficeWorker(),
            inputs=file_code_inputs(
                [], [UUID(row["id"])], kept_of(store, owner)
            ).inputs,
            user_texts=(said,),
            known=(),
            outputs=(),
        )
    )
    (copy,) = result.artifacts
    # Later messages take the copy for this file, whatever the two are called.
    assert copy["edited_from"] == row["id"]
    _, stream = store.open(owner, UUID(copy["id"]), "artifacts")
    with stream:
        return seen[0], stream.read()


# --- the outline and the whole edit -----------------------------------------------------------


@pytest.mark.parametrize("areas", [["A1:C1"], ["A2:A3"], ["A1:C1", "A2:A3", "B2:C2"]])
def test_the_planner_reads_a_sheet_with_merged_cells(areas):
    book = Workbook()
    for row in (["Chi phí"], ["Khoản", "Tiền", "Ghi chú"], ["Điện", 5, "x"]):
        book.active.append(row)
    for area in areas:
        book.active.merge_cells(area)
    source = {"name": "chi.xlsx", "suffix": "xlsx", "bytes": saved(book)}
    outline = asyncio.run(edit_plan_tool.outline_of(source))
    assert "A1='Chi phí' | B1=''" in outline and "B3='5'" in outline
    assert "merged: " + ", ".join(sorted(areas)) in outline


def test_a_number_format_inside_a_merged_range_is_no_error(library):
    book = Workbook()
    book.active["A1"] = "Chi"
    book.active.merge_cells("A1:C1")
    book.active["B1"].number_format = "#,##0"
    assert "'B': '#,##0'" in library.inspect(book, rows="all", full=True)
    assert "'B': '#,##0'" in library.inspect(book)


def test_an_edit_of_a_sheet_with_a_merged_title_is_stored(
    tmp_path,
    monkeypatch,
    store,  # noqa: F811
):
    op = {"op": "set_cell", "sheet": "Chi", "cell": "C4", "value": 7}
    said = "Sửa kế hoạch tiền điện thành 7"
    read, copy = edit_turn(tmp_path, monkeypatch, store, budget(), said, op)
    assert "A1='DỰ TOÁN CHI PHÍ'" in read and "C4='5'" in read
    assert rows(copy)[3] == ["Cố định", "Điện", 7, 6, "=C4+D4"]
    assert merges(copy) == MERGES


def test_a_cell_inside_a_merged_range_means_that_range(
    tmp_path,
    monkeypatch,
    store,  # noqa: F811
):
    """The outline shows A5 empty, but the user sees "Cố định" there."""
    op = {"op": "set_cell", "sheet": "Chi", "cell": "A5", "value": "Thường xuyên"}
    said = "Đổi nhóm Cố định thành Thường xuyên"
    _, copy = edit_turn(tmp_path, monkeypatch, store, budget(), said, op)
    assert [row[0] for row in rows(copy)[3:6]] == ["Thường xuyên", None, None]


# --- rows -------------------------------------------------------------------------------------


@pytest.mark.parametrize("group", ["", None, "Cố định"])
def test_a_row_inserted_in_a_merged_group_joins_it(tmp_path, store, group):  # noqa: F811
    op = {"op": "insert_row", "sheet": "Chi", "at": 5, "values": [group, "Xăng", 7, 8]}
    copy = copy_of(tmp_path, store, budget(), op)
    assert merges(copy) == sorted(
        ["A1:E1", "A2:A3", "A4:A7", "A8:A9", "A10:B10", "B2:B3", "C2:D2", "E2:E3"]
    )
    assert rows(copy, first=4) == [
        ["Cố định", "Điện", 5, 6, "=C4+D4"],
        [None, "Xăng", 7, 8, "=C5+D5"],
        [None, "Nước", 2, 3, "=C6+D6"],
        [None, "Gas", 1, 1, "=C7+D7"],
        ["Phát sinh", "Sửa chữa", 9, 8, "=C8+D8"],
        [None, "Sơn", 4, 4, "=C9+D9"],
        ["Tổng", None, "=SUM(C4:C9)", "=SUM(D4:D9)", "=SUM(E4:E9)"],
    ]


def test_a_value_that_a_merged_group_would_hide_is_refused(library):
    book = load_workbook(io.BytesIO(budget()))
    row = library.insert_row_like(book["Chi"], 4)
    with pytest.raises(ValueError, match="merged range"):
        library._in_range(book["Chi"].cell(row, 1), "Nhóm khác")


def test_a_formula_of_a_merged_group_is_not_copied_behind_it(library):
    book = load_workbook(io.BytesIO(budget()))
    sheet = book["Chi"]
    sheet["F4"] = "=SUM(E4:E6)"
    sheet.merge_cells("F4:F6")
    library.insert_row_like(sheet, 4)
    assert sheet["F4"].value == "=SUM(E4:E7)" and sheet["F5"].value is None
    assert type(sheet["F5"]).__name__ == "MergedCell"
    # openpyxl still finds the moved ranges.
    sheet.unmerge_cells("F4:F7")
    sheet.unmerge_cells("A8:A9")


def test_a_row_added_above_a_merged_total_keeps_every_range(tmp_path, store):  # noqa: F811
    values = ["Khác", "Quà", 3, 3]
    copy = copy_of(
        tmp_path,
        store,
        budget(),
        {"op": "append_row", "sheet": "Chi", "values": values},
    )
    assert merges(copy) == sorted(["A10:B10", *(m for m in MERGES if m != "A9:B9")])
    assert rows(copy)[8] == [*values, "=C9+D9"]
    assert rows(copy)[9][:3] == ["Tổng", None, "=SUM(C4:C9)"]


def test_a_row_added_under_a_merged_last_group_goes_below_it(tmp_path, store):  # noqa: F811
    book = Workbook()
    book.active.title = "Chi"
    for row in (["Nhóm", "Tiền"], ["Một", 1], ["Hai", 2]):
        book.active.append(row)
    book.active["A3"].font = Font(bold=True)
    book.active.merge_cells("A3:A5")
    op = {"op": "append_row", "sheet": "Chi", "values": ["Ba", 3]}
    copy = copy_of(tmp_path, store, saved(book), op)
    assert rows(copy)[5] == ["Ba", 3] and merges(copy) == ["A3:A5"]
    assert load_workbook(io.BytesIO(copy))["Chi"]["A6"].font.b is True


def test_a_new_row_has_the_merged_cells_of_the_row_it_follows(tmp_path, store):  # noqa: F811
    book = Workbook()
    book.active.title = "Chi"
    for row in (["Khoản", None, "Tiền"], ["Điện", None, 5], ["Nước", None, 2]):
        book.active.append(row)
    for number in (1, 2, 3):
        book.active.merge_cells(f"A{number}:B{number}")
    ops = [
        {"op": "insert_row", "sheet": "Chi", "at": 3, "values": ["Gas", "", 1]},
        {"op": "append_row", "sheet": "Chi", "values": ["Xăng", None, 9]},
        # A value in the second cell stays visible: that row is not merged.
        {"op": "append_row", "sheet": "Chi", "values": ["Sơn", "đỏ", 4]},
    ]
    copy = copy_of(tmp_path, store, saved(book), *ops)
    assert merges(copy) == ["A1:B1", "A2:B2", "A3:B3", "A4:B4", "A5:B5"]
    assert rows(copy)[2] == ["Gas", None, 1] and rows(copy)[4] == ["Xăng", None, 9]
    assert rows(copy)[5] == ["Sơn", "đỏ", 4]


def test_the_numbers_of_the_new_row_are_told(tmp_path, monkeypatch, store):  # noqa: F811
    data = budget()
    op = {"op": "insert_row", "sheet": "Chi", "at": 5, "values": ["", "Xăng", 7, 8]}
    content = copy_of(tmp_path, store, data, op)
    assert "dòng mới ở hàng 5" in edit_plan_tool.new_rows_text([op], content)


# --- columns, texts, sheets -------------------------------------------------------------------


def test_a_column_goes_beside_the_table_and_not_beside_its_title(tmp_path, store):  # noqa: F811
    op = {
        "op": "add_column",
        "sheet": "Chi",
        "header": "Còn lại",
        "formula": "=C{row}-D{row}",
    }
    copy = copy_of(tmp_path, store, budget(), op)
    sheet = load_workbook(io.BytesIO(copy))["Chi"]
    assert [sheet[f"F{row}"].value for row in range(1, 10)] == [
        None,
        "Còn lại",
        None,
        *(f"=C{row}-D{row}" for row in range(4, 9)),
        None,
    ]
    assert "F2:F3" in merges(copy)
    assert sheet["F2"].font.b is True and sheet["F2"].fill.fgColor.rgb == "001F4E78"


@pytest.mark.parametrize("merged", [True, False])
def test_a_column_of_a_sheet_with_a_title_row(library, merged):
    book = Workbook()
    sheet = book.active
    for row in (["BẢNG LƯƠNG"], ["Tên", "Công", "Đơn giá"], ["An", 2, 5], ["Bé", 3, 4]):
        sheet.append(row)
    if merged:
        sheet.merge_cells("A1:C1")
    assert library.add_column_like(sheet, "Tiền", "=B3*C3") == "D"
    values = [sheet[f"D{row}"].value for row in range(1, 5)]
    assert values == [None, "Tiền", "=B3*C3", "=B4*C4"]


def test_merged_group_lines_get_no_formula(library):
    book = Workbook()
    sheet = book.active
    for row in (
        ["Tên", "SL", "Giá"],
        ["I. Vật tư"],
        ["Sơn", 2, 5],
        ["II. Công"],
        ["An", 1, 9],
    ):
        sheet.append(row)
    sheet.merge_cells("A2:C2")
    sheet.merge_cells("A4:C4")
    library.add_column_like(sheet, "Tiền", "=B{row}*C{row}")
    values = [sheet[f"D{row}"].value for row in range(1, 6)]
    assert values == ["Tiền", None, "=B3*C3", None, "=B5*C5"]


def test_words_and_formats_change_inside_merged_ranges(tmp_path, store):  # noqa: F811
    ops = [
        {"op": "find_replace", "find": "DỰ TOÁN", "replace": "QUYẾT TOÁN"},
        {"op": "number_format", "sheet": "Chi", "area": "A1:E9", "format": "#,##0"},
    ]
    copy = copy_of(tmp_path, store, budget(), *ops)
    assert rows(copy)[0][0] == "QUYẾT TOÁN CHI PHÍ" and merges(copy) == MERGES


def test_a_copied_sheet_has_its_own_merged_ranges(library):
    book = load_workbook(io.BytesIO(budget()))
    copy = library.add_sheet_like(book, "Chi", "Chi 2")
    library.insert_row_like(copy, 4)
    assert sorted(map(str, book["Chi"].merged_cells.ranges)) == MERGES
    assert "A4:A7" in map(str, copy.merged_cells.ranges)
    with pytest.raises(ValueError, match="merged range"):
        library.set_text(copy["B1"], "x")
    empty = library.add_sheet_like(book, "Chi", "Trống", values=False)
    assert empty["A1"].value is None and len(empty.merged_cells.ranges) == len(MERGES)


def test_a_chart_follows_a_row_inserted_in_a_merged_group(tmp_path, store):  # noqa: F811
    import xlsxwriter

    output = io.BytesIO()
    book = xlsxwriter.Workbook(output, {"in_memory": True})
    sheet = book.add_worksheet("Chi")
    sheet.merge_range("A1:C1", "Chi phí")
    sheet.write_row("A2", ["Nhóm", "Khoản", "Tiền"])
    sheet.merge_range("A3:A5", "Cố định")
    for number, name in enumerate(["Điện", "Nước", "Gas"], start=3):
        sheet.write_row(f"B{number}", [name, number])
    chart = book.add_chart({"type": "column"})
    chart.add_series({"categories": "=Chi!$B$3:$B$5", "values": "=Chi!$C$3:$C$5"})
    sheet.insert_chart("E2", chart)
    book.close()
    op = {"op": "insert_row", "sheet": "Chi", "at": 4, "values": ["", "Xăng", 7]}
    copy = copy_of(tmp_path, store, output.getvalue(), op)
    assert merges(copy) == ["A1:C1", "A3:A6"]
    (drawn,) = load_workbook(io.BytesIO(copy))["Chi"]._charts
    assert drawn.series[0].val.numRef.f == "Chi!$C$3:$C$6"


# --- the plan checks and the reader -----------------------------------------------------------


def test_the_width_of_a_table_is_not_the_width_of_its_title():
    facts = edit_plan_checks.read_facts("xlsx", budget())
    assert facts.widths == {"Chi": 5}


def test_the_reader_shows_a_sheet_with_merged_cells():
    with held(budget()) as source:
        view = process_xlsx(source, "display", **READS)
    ((_, name, lines),) = office_text.xlsx_sections(view)
    assert name == "Chi" and lines[0] == "A1: DỰ TOÁN CHI PHÍ"
    assert lines[1] == "A2: Nhóm | B2: Khoản | C2: Quý 1 | E2: Cộng"
    assert view["sheets"][0]["merged_ranges"]
