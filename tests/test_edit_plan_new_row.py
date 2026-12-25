"""New spreadsheet rows, from the planner's reply to the cells of the saved file.

After #314 went live, a row the host moved left its amount behind, over another row's data.
These tests run the real executor program, so they see the file and not only the plan.
"""

import asyncio
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import openpyxl
import pytest

from apps.harness import edit_plan_checks as checks
from apps.harness import edit_plan_tool
from tests.test_edit_plan_wave6 import saved

LIBRARY = Path(__file__).resolve().parents[1] / "scripts" / "code_sandbox_lib"
GOODS = [["Chậu đất", 12], ["Xẻng", 5], ["Bình tưới", 8], ["Phân bón", 21]]
ABOVE = "Thêm dòng ngay trên dòng Tổng: mặt hàng “Găng tay”, số lượng 30. Lưu bản sửa"
PLAIN = "Thêm mặt hàng Găng tay, số lượng 30 vào file này"


def store_book(total=True):
    """Row 1 header, rows 2-5 goods, row 6 the total."""
    book = openpyxl.Workbook()
    book.active.title = "Kho"
    rows = [["Mặt hàng", "Số lượng"], *GOODS]
    for row in rows + ([["Tổng", "=SUM(B2:B5)"]] if total else []):
        book.active.append(row)
    return saved(book)


def edited(monkeypatch, tmp_path, said, ops, total=True):
    """The rows of the saved copy when the planner keeps answering with ``ops``."""
    raw = json.dumps({"schema": "edit-plan-v2", "ops": ops})

    async def ask(tools, request, resolved):
        return raw

    monkeypatch.setattr(edit_plan_tool, "ask_plan", ask)
    source = {"name": "kho.xlsx", "suffix": "xlsx", "bytes": store_book(total)}
    first = edit_plan_tool.decode_edit_plan(raw)
    done, _ = asyncio.run(
        edit_plan_tool.checked_plan(None, said, source, raw, first, said)
    )
    (tmp_path / "plan.json").write_text(json.dumps({"ops": done}), encoding="utf-8")
    (tmp_path / "kho.xlsx").write_bytes(source["bytes"])
    program = edit_plan_tool.EXECUTOR_TEMPLATE % ("plan.json", "kho.xlsx")
    program = program.replace("/work/out/", f"{tmp_path}/")
    run = subprocess.run(
        [sys.executable, "-c", program],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(LIBRARY)},
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr[-800:]
    copies = [path for path in tmp_path.rglob("*.xlsx") if path.name != "kho.xlsx"]
    book = openpyxl.load_workbook(
        io.BytesIO((copies or [tmp_path / "kho.xlsx"])[0].read_bytes())
    )
    return [list(row) for row in book["Kho"].iter_rows(min_row=2, values_only=True)]


def insert(at, *values):
    return {"op": "insert_row", "sheet": "Kho", "at": at, "values": list(values)}


def cell(name, value):
    key = "formula" if str(value).startswith("=") else "value"
    return {"op": "set_cell", "sheet": "Kho", "cell": name, key: value}


@pytest.mark.parametrize("said", [ABOVE, PLAIN, "them mat hang Gang tay, so luong 30"])
@pytest.mark.parametrize(
    "ops",
    [
        [insert(5, "Găng tay"), cell("B5", 30)],
        [insert(6, "Găng tay"), cell("B6", 30)],
        [insert(7, "Găng tay"), cell("B7", 30)],
        [insert(6, "Găng tay"), cell("B6", 30), cell("B6", "=SUM(B2:B6)")],
        [insert(6, "Găng tay"), cell("B6", 30), cell("B7", "=SUM(B2:B6)")],
        [insert(7, "Găng tay"), cell("B7", 30), cell("B6", "=SUM(B2:B7)")],
        [insert(5, "Găng tay", 30), cell("B6", "=SUM(B2:B6)")],
        [insert(6, "Găng tay", 30), cell("B5", 30)],
        # The amount one row off, and the total's formula in the new row.
        [insert(6, "Găng tay"), cell("B7", 30), cell("B6", "=SUM(B2:B7)")],
        [insert(5, "Găng tay"), cell("B6", 30)],
        # The moved rows written again, right or one row off.
        [insert(5, "Găng tay", 30), cell("A6", "Phân bón"), cell("B6", 21)],
        [
            insert(6, "Găng tay", 30),
            cell("A7", "Phân bón"),
            cell("B7", 21),
            cell("A8", "Tổng"),
            cell("B8", "=SUM(B2:B7)"),
        ],
        [{"op": "append_row", "sheet": "Kho", "values": ["Găng tay", 30]}],
    ],
    ids=lambda ops: "-".join(
        f"{op['op'][:3]}{op.get('at') or op.get('cell') or ''}" for op in ops
    ),
)
def test_a_new_row_is_whole_and_leaves_the_others_alone(
    monkeypatch, tmp_path, said, ops
):
    rows = edited(monkeypatch, tmp_path, said, ops)
    new = ["Găng tay", 30]
    assert [row for row in rows if row != new][:4] == GOODS
    assert rows.count(new) == 1 and len(rows) == 6
    assert rows[-1] == ["Tổng", "=SUM(B2:B6)"]
    if said == ABOVE:
        assert rows[4] == new


@pytest.mark.parametrize(
    "ops",
    [
        [insert(6, "Găng tay"), cell("B6", 30), insert(6, "Kéo"), cell("B6", 4)],
        [insert(6, "Găng tay"), insert(7, "Kéo"), cell("B6", 30), cell("B7", 4)],
        [insert(7, "Găng tay"), insert(8, "Kéo"), cell("B7", 30), cell("B8", 4)],
        [insert(7, "Găng tay"), cell("B7", 30), insert(8, "Kéo"), cell("B8", 4)],
    ],
    ids=["same-row", "cells-last", "cells-last-under-total", "under-total"],
)
def test_two_new_rows_each_keep_their_own_amount(monkeypatch, tmp_path, ops):
    said = "Thêm hai mặt hàng: Găng tay 30 và Kéo 4"
    rows = edited(monkeypatch, tmp_path, said, ops)
    assert rows[:4] == GOODS and rows[-1] == ["Tổng", "=SUM(B2:B7)"]
    assert sorted(rows[4:6]) == [["Găng tay", 30], ["Kéo", 4]]


def test_a_new_row_without_its_amount_is_refused(monkeypatch, tmp_path):
    """Seen in development: both amounts were left out and nothing said so."""
    ops = [insert(7, "Găng tay"), insert(8, "Kéo")]
    with pytest.raises(edit_plan_tool.EditPlanError) as error:
        edited(monkeypatch, tmp_path, "Thêm 2 mặt hàng: Găng tay 30, Kéo 4", ops)
    assert error.value.code == "plan_target_mismatch"


@pytest.mark.parametrize(
    ("said", "values", "lost"),
    [
        ("Thêm 2 mặt hàng: Găng tay 30, Kéo 4", [["Găng tay"], ["Kéo"]], ["30", "4"]),
        ("Thêm 2 mặt hàng: Găng tay 30, Kéo", [["Găng tay", 30], ["Kéo"]], []),
        ("Thêm Găng tay giá 1.200", [["Găng tay"]], ["1.200"]),
        ("Thêm Găng tay vào dòng 6 của sheet Kho", [["Găng tay"]], []),
        ("Thêm mã NC-5A và A2", [["NC-5A và A2"]], []),
    ],
)
def test_numbers_left_out_of_new_rows(said, values, lost):
    facts = checks.FileFacts(widths={"Kho": 2})
    ops = [insert(6, *row) for row in values]
    assert checks.missing_numbers(ops, facts, said) == lost


@pytest.mark.parametrize(
    ("said", "value", "translated"),
    [
        ("Add a new item: Gloves, quantity 30", "Găng tay", True),
        ("Add a new item: Gloves, quantity 30", "Gloves", False),
        ("them mat hang Gang tay, so luong 30", "Găng tay", False),
        (PLAIN, "Găng tay", False),
        ("yes, add it to the file", "Găng tay", False),
    ],
)
def test_a_translated_value_gets_a_note(said, value, translated):
    facts = checks.FileFacts(widths={"Kho": 2})
    notes = checks.plan_notes([insert(6, value, 30)], facts, said, said)
    assert bool(notes) is translated


def test_the_second_look_at_a_translated_row_leaves_the_agents_note_out(monkeypatch):
    """The note was where the translation came from, so asking with it changed nothing."""
    said = "Add a new item: Gloves, quantity 30"
    asked = []

    async def ask(tools, request, resolved):
        asked.append(request)
        return json.dumps({"schema": "edit-plan-v2", "ops": [insert(6, "Gloves", 30)]})

    monkeypatch.setattr(edit_plan_tool, "ask_plan", ask)
    raw = json.dumps({"schema": "edit-plan-v2", "ops": [insert(6, "Găng tay", 30)]})
    source = {"name": "kho.xlsx", "suffix": "xlsx", "bytes": store_book()}
    task = edit_plan_tool.planner_task("Thêm mặt hàng Găng tay, 30", [said])
    done, corrected = asyncio.run(
        edit_plan_tool.checked_plan(
            None, task, source, raw, edit_plan_tool.decode_edit_plan(raw), said
        )
    )
    assert corrected and done[0]["values"] == ["Gloves", 30]
    assert len(asked) == 1 and "Thêm mặt hàng Găng tay" not in asked[0]


def test_a_row_asked_for_under_the_total_goes_there(monkeypatch, tmp_path):
    ops = [insert(7, "Ghi chú", "đã kiểm")]
    said = "Thêm một dòng dưới dòng Tổng: Ghi chú, đã kiểm"
    rows = edited(monkeypatch, tmp_path, said, ops)
    assert rows == [*GOODS, ["Tổng", "=SUM(B2:B5)"], ["Ghi chú", "đã kiểm"]]


def test_a_change_beside_the_new_row_still_runs(monkeypatch, tmp_path):
    ops = [insert(6, "Găng tay", 30), cell("B3", 9)]
    said = "Thêm Găng tay số lượng 30 và sửa số lượng Xẻng thành 9"
    rows = edited(monkeypatch, tmp_path, said, ops)
    assert rows[1] == ["Xẻng", 9] and ["Găng tay", 30] in rows


MIXED = "Thêm Găng tay số lượng 30 và sửa số lượng Xẻng thành 9"


def test_a_change_in_a_row_the_user_did_not_name(monkeypatch, tmp_path):
    """Seen in development: the amounts of the new and the named row went astray."""
    ops = [insert(3, "Găng tay"), cell("B3", 9), cell("B4", 30)]
    rows = edited(monkeypatch, tmp_path, MIXED, ops)
    assert sorted(rows[:-1], key=str) == sorted(
        [GOODS[0], ["Xẻng", 9], *GOODS[2:], ["Găng tay", 30]], key=str
    )
    # Not spelled out as "thành 9", so nothing tells the host where the number belongs.
    with pytest.raises(edit_plan_tool.EditPlanError) as error:
        edited(monkeypatch, tmp_path, "Sửa số lượng Xẻng: 9", [cell("B4", 9)])
    assert error.value.code == "plan_target_mismatch"


@pytest.mark.parametrize(
    "ops",
    [
        [cell("B3", 9), insert(6, "Găng tay"), cell("B7", 30)],
        [insert(5, "Găng tay"), cell("B6", 30), cell("B3", 9)],
        [insert(7, "Găng tay"), cell("B8", 30), cell("B3", 9)],
        [insert(6, "Găng tay"), cell("B6", 30), cell("B3", 9)],
    ],
    ids=["moved-total", "total", "under", "own"],
)
def test_an_amount_beside_a_change_stays_off_the_total(monkeypatch, tmp_path, ops):
    """Seen in development: the new row's amount replaced the totals formula."""
    rows = edited(monkeypatch, tmp_path, MIXED, ops)
    assert rows[1] == ["Xẻng", 9] and ["Găng tay", 30] in rows
    assert rows[-1] == ["Tổng", "=SUM(B2:B6)"]


KEO = "Thêm Kéo 4 và đổi Phân bón thành 25"


@pytest.mark.parametrize(
    "ops",
    [
        [insert(4, "Kéo 4"), cell("B5", 25)],
        [insert(7, "Kéo 4"), cell("B7", 4), cell("B5", 25)],
        [insert(6, "Kéo 4"), cell("B6", 25)],
        [cell("A5", "25"), insert(6, "Kéo 4"), cell("B6", "=SUM(B2:B6)")],
        [insert(7, "Kéo 4"), cell("B7", 10), cell("B5", 25)],
        [insert(7, "Kéo"), cell("B5", 25)],
        [insert(5, "Kéo", 4), cell("B6", 25)],
    ],
    ids=["no-amount", "twice", "swapped", "over-name", "invented", "lost", "moved"],
)
@pytest.mark.parametrize("said", [KEO, "them Keo 4 va doi Phan bon thanh 25"])
def test_an_addition_beside_a_spelled_out_change(monkeypatch, tmp_path, said, ops):
    """The plans one development run gave for this message; one in eight was right."""
    rows = edited(monkeypatch, tmp_path, said, ops)
    assert sorted(rows[:-1], key=str) == sorted(
        [*GOODS[:3], ["Phân bón", 25], ["Kéo", 4]], key=str
    )
    assert rows[-1] == ["Tổng", "=SUM(B2:B6)"]


@pytest.mark.parametrize(
    ("said", "cells"),
    [
        ("Đổi Xẻng thành 6 và Phân bón thành 25", {"B3": 6, "B5": 25}),
        ("Sửa số lượng Xẻng từ 5 thành 1.200 giúp mình", {"B3": 1200}),
        ("Giảm “Bình tưới” còn 3.", {"B4": 3}),
        ("change Xẻng to 9 and save", {"B3": 9}),
        ("Đổi tên Phân bón thành 25", {}),
        ("Đổi Phân bón thành 25 kg/bao", {}),
        ("Đổi Phân bón thành Đất sạch", {}),
        ("Tăng Xẻng thêm 3", {}),
        ("Phân bón còn 25% thì báo", {}),
        ("Sửa số lượng thành 9", {}),
    ],
)
def test_changes_the_message_spells_out(said, cells):
    facts = checks.read_facts("xlsx", store_book())
    changes, rest = checks.asked_changes(facts, said)
    assert {op["cell"]: op["value"] for op in changes} == cells
    assert (rest == said) is not bool(cells)


def test_a_change_with_two_number_columns_needs_its_header():
    book = openpyxl.Workbook()
    book.active.title = "Kho"
    for row in (["Tên", "Số lượng", "Đơn giá"], ["Xẻng", 5, 90], ["Kéo", 2, 40]):
        book.active.append(row)
    facts = checks.read_facts("xlsx", saved(book))
    assert checks.asked_changes(facts, "Đổi Xẻng thành 9")[0] == []
    (change,) = checks.asked_changes(facts, "Sửa đơn giá Xẻng thành 95")[0]
    assert (change["cell"], change["value"]) == ("C2", 95)


@pytest.mark.parametrize(
    ("said", "values", "kept"),
    [
        ("Thêm iPhone 15 số lượng 3", ["iPhone 15", 3], ["iPhone 15", 3]),
        ("Thêm “Kéo 4” vào kho", ["Kéo 4"], ["Kéo 4"]),
        ("Thêm Kéo 4", ["Kéo 4"], ["Kéo", 4]),
    ],
)
def test_a_number_in_the_name_of_a_new_row(said, values, kept):
    facts = checks.read_facts("xlsx", store_book())
    raw = json.dumps({"schema": "edit-plan-v2", "ops": [insert(6, *values)]})
    (op,) = checks.plan_ops(checks.tidied(raw, facts, said))
    assert op["values"] == kept


@pytest.mark.parametrize(
    ("said", "ops", "lost"),
    [
        ("Sửa số lượng Xẻng thành 9", [cell("B6", 9)], True),
        ("Sửa dòng Tổng thành 46", [cell("B6", 46)], False),
        ("Sửa số lượng Xẻng thành 9", [cell("B3", 9)], False),
        (MIXED, [insert(6, "Găng tay", 30), cell("B7", 9)], True),
    ],
)
def test_a_number_over_the_totals_formula_is_reported(said, ops, lost):
    facts = checks.read_facts("xlsx", store_book())
    assert bool(checks.lost_totals(ops, facts, said)) is lost


@pytest.mark.parametrize(
    ("said", "name", "noted"),
    [
        ("Sửa số lượng Xẻng thành 9", "B4", True),
        ("sua so luong Xeng thanh 9", "B4", True),
        ("Sửa số lượng Xẻng thành 9", "B3", False),
        ("Sửa số lượng của dòng ngay dưới Xẻng thành 9", "B4", False),
        ("Giữ nguyên Xẻng, các mặt hàng khác thành 9", "B4", False),
        ("Sửa ô B4 thành 9, Xẻng đủ rồi", "B4", False),
        ("Sửa số lượng thành 9", "B4", False),
    ],
)
def test_a_value_changed_in_an_unnamed_row(said, name, noted):
    facts = checks.read_facts("xlsx", store_book())
    assert bool(checks.unnamed_rows([cell(name, 9)], facts, said)) is noted


def test_other_added_cells_beside_the_new_row_still_run(monkeypatch, tmp_path):
    """A new column, a note under the table and a new totals row are not copies."""
    ops = [insert(6, "Găng tay", 30), cell("C1", "Ghi chú"), cell("A9", "Đã kiểm")]
    said = "Thêm Găng tay 30, thêm cột Ghi chú và dòng “Đã kiểm” dưới bảng"
    rows = edited(monkeypatch, tmp_path, said, ops)
    assert ["Găng tay", 30, None] in rows and rows[-1][0] == "Đã kiểm"
    ops = [insert(6, "Găng tay", 30), cell("A7", "Tổng"), cell("B7", "=SUM(B2:B6)")]
    said = "Thêm Găng tay 30 và thêm dòng Tổng ở cuối"
    rows = edited(monkeypatch, tmp_path, said, ops, total=False)
    assert rows == [*GOODS, ["Găng tay", 30], ["Tổng", "=SUM(B2:B6)"]]


def test_a_sheet_without_totals_takes_the_row_at_the_end(monkeypatch, tmp_path):
    ops = [insert(6, "Găng tay"), cell("B6", 30)]
    rows = edited(monkeypatch, tmp_path, PLAIN, ops, total=False)
    assert rows == [*GOODS, ["Găng tay", 30]]


@pytest.mark.parametrize(
    ("said", "only"),
    [
        (ABOVE, True),
        (PLAIN, True),
        ("Add a row for gloves, 30", True),
        ("Thêm Găng tay và đổi Xẻng thành 9", False),
        ("Sửa số lượng Xẻng thành 9", False),
    ],
)
def test_only_a_message_that_adds_protects_every_value(said, only):
    assert checks.only_adds(said) is only


NOTED = [
    ["Mặt hàng", "Số lượng", "Ghi chú"],
    ["Xẻng", 5, "cũ"],
    ["Tổng", "=SUM(B2:B2)", None],
]


@pytest.mark.parametrize(
    ("said", "values", "lost"),
    [
        ("Thêm “Găng tay” 30, ghi chú “hàng mới”", ["Găng tay", 30], ["hàng mới"]),
        ("Thêm “Găng tay” 30, ghi chú “hàng mới”", ["Găng tay", 30, "Hàng mới"], []),
        ("Thêm Găng tay 30 ngay dưới dòng “Xẻng cũ”", ["Găng tay", 30], []),
        ("Thêm Găng tay 30 vào sheet “Kho”", ["Găng tay", 30], []),
        ("Thêm Găng tay 30 rồi lưu thành “Kho mới.xlsx”", ["Găng tay", 30], []),
    ],
)
def test_quoted_text_left_out_of_a_new_row(said, values, lost):
    book = openpyxl.Workbook()
    book.active.title = "Kho"
    for row in NOTED:
        book.active.append(row)
    facts = checks.read_facts("xlsx", saved(book))
    assert checks.missing_quotes([insert(3, *values)], facts, said) == lost


def test_the_answer_is_told_where_the_new_row_is():
    """The agent said row 7 for a row the host had put in row 6."""
    book = openpyxl.load_workbook(io.BytesIO(store_book()))
    book["Kho"].insert_rows(6)
    book["Kho"]["A6"], book["Kho"]["B6"] = "Găng tay", 30
    ops = [insert(7, "Găng tay", 30)]
    assert "dòng mới ở hàng 6;" in edit_plan_tool.new_rows_text(ops, saved(book))
    book["Kho"].append(["Găng tay", 30])
    assert edit_plan_tool.new_rows_text(ops, saved(book)) == ""
    assert edit_plan_tool.new_rows_text([cell("B3", 9)], saved(book)) == ""


@pytest.mark.parametrize(
    ("said", "values", "blank"),
    [
        ("Thêm cột “Giá tuần” sau cột Số lượng", ["", ""], True),
        ("Thêm cột “Giá tuần” sau cột Số lượng", ["Kéo", 4], False),
        ("Chèn một dòng trống dưới tiêu đề", ["", ""], False),
    ],
)
def test_an_empty_row_nobody_asked_for_is_reported(said, values, blank):
    facts = checks.read_facts("xlsx", store_book())
    ops = [insert(2, *values)]
    notes = checks.plan_notes(ops, facts, said, said)
    assert any("dòng trống" in note for note in notes) is blank
    assert bool(checks.blank_rows(ops, said)) is blank
    if blank:
        assert checks.refused(ops, facts, said, said)


def staff_facts():
    book = openpyxl.Workbook()
    book.active.title = "Kho"
    for row in (
        ["Nhân viên", "Tổ", "Ca làm"],
        ["Hạnh", "Bếp", 20],
        ["Phúc", "Phục vụ", 24],
        ["Hạnh", "Phục vụ", 18],
        ["Bảo", "Bếp", 22],
    ):
        book.active.append(row)
    return checks.read_facts("xlsx", saved(book))


@pytest.mark.parametrize(
    ("said", "cells"),
    [
        # Live since #316: "Phục" was read as the row "Phúc", and the right plan rewritten.
        ("Tăng ca làm của Hạnh tổ Phục vụ lên 25", []),
        ("Tăng ca làm của Phúc lên 25", [("C3", 25)]),
        ("Tăng ca làm của Phúc tổ Phục vụ lên 25", [("C3", 25)]),
        ("tang ca lam cua Phuc len 25", [("C3", 25)]),
        (
            "Đổi ca làm của Phúc thành 25 và ca làm của Bảo thành 9",
            [("C3", 25), ("C5", 9)],
        ),
        # Two rows are named before one number: the planner reads it, not the host.
        ("Đổi ca làm của Phúc giống Bảo thành 25", []),
    ],
)
def test_a_row_is_named_with_its_own_marks(said, cells):
    changes, _ = checks.asked_changes(staff_facts(), said)
    assert sorted((op["cell"], op["value"]) for op in changes) == cells


def test_the_right_row_is_not_reported_as_unnamed():
    ops = [cell("C4", 25)]
    said = "Tăng ca làm của Hạnh tổ Phục vụ lên 25"
    assert checks.unnamed_rows(ops, staff_facts(), said) == []
    raw = json.dumps({"schema": "edit-plan-v2", "ops": ops})
    assert checks.plan_ops(checks.tidied(raw, staff_facts(), said)) == tuple(ops)


def slide_facts(*titles):
    return checks.FileFacts({(i, "ph0"): title for i, title in enumerate(titles)})


MOVES = [
    {"op": "move_slide", "from": 1, "to": 3},
    {"op": "move_slide", "from": 3, "to": 2},
]
COPY = {"op": "duplicate_slide", "from": 1}
COPY_MOVE = [COPY, {"op": "move_slide", "from": 2, "to": 3}]
SWAP = {"op": "swap_slides", "first": 1, "second": 3}
RENAME = {"op": "set_shape_text", "slide": 2, "shape": "ph0", "text": "Giá (Sao chép)"}


@pytest.mark.parametrize(
    ("said", "ops", "kept"),
    [
        ("Hoán đổi vị trí slide “Giá” và slide “Liên hệ”", MOVES, [SWAP]),
        ("doi cho slide Gia va slide Lien he", MOVES, [SWAP]),
        ("Đổi chỗ slide Giá lên trước slide Liên hệ", MOVES, MOVES),
        ("Hoán đổi slide Giá với slide cuối", MOVES, MOVES),
        ("Nhân đôi slide “Giá”", [COPY, {"op": "delete_slide", "at": 1}], [COPY]),
        (
            "nhan doi slide 'Gia' trong bo slide, luu ban sua nhe",
            [COPY, RENAME],
            [COPY],
        ),
        ("Nhân đôi slide Giá rồi đổi tiêu đề bản sao", [COPY, RENAME], [COPY, RENAME]),
        # The copy is already right after the slide; the planner moved it once more.
        (
            "them mot slide giong het slide 'Gia', dat ngay sau slide do",
            COPY_MOVE,
            [COPY],
        ),
        ("Mình cần thêm một bản sao của slide Giá nằm ngay sau nó", COPY_MOVE, [COPY]),
        ("Nhân đôi slide Giá xuống cuối", COPY_MOVE, COPY_MOVE),
        ("Nhân đôi slide Giá, đặt ngay sau slide Lịch", COPY_MOVE, COPY_MOVE),
        (
            "Thêm slide giống hệt slide Giá rồi thêm dòng Mới",
            [COPY, RENAME],
            [COPY, RENAME],
        ),
    ],
)
def test_slide_requests_the_message_settles(said, ops, kept):
    facts = slide_facts("Mở đầu", "Giá", "Lịch", "Liên hệ")
    assert list(checks.slide_order(tuple(ops), facts, said)) == kept


@pytest.mark.parametrize(
    ("said", "header", "wanted"),
    [
        ("Thêm cột “Lương” bên phải cột “Tổ”", "Tổ", "Lương"),
        ("Thêm cột “Lương” bên phải cột “Tổ”", "Lương", None),
        ("Thêm một cột nữa bên phải cột “Tổ”", "Tổ", None),
    ],
)
def test_a_new_column_does_not_repeat_an_old_name(said, header, wanted):
    op = {"op": "add_column", "sheet": "Kho", "header": header, "formula": "=C{row}*9"}
    facts = staff_facts()
    assert checks.reused_header(op, facts, said) == wanted
    if wanted:
        assert checks.plan_notes([op], facts, said, said)
        raw = json.dumps({"schema": "edit-plan-v2", "ops": [op]})
        fixed = checks.plan_ops(checks.settled(raw, facts, said, said))
        assert fixed[0]["header"] == wanted


@pytest.mark.parametrize(
    ("said", "value"),
    [
        ("Giảm lương của Hạnh xuống 5\nsửa dòng 2", 5),
        ("Giảm lương của Hạnh xuống 5\ntổ Bếp", 5),
        ("Tăng ca của Hạnh từ 18 lên 25", 25),
        ("tang ca cua Hanh len 1.200 nhe", 1200),
        ("Đổi ô C4 thành 9", 9),
        ("Giảm lương của Hạnh xuống 5%", None),
        ("Tăng lương lên thêm 5", None),
        ("Tăng lương lên gấp 2", None),
        ("Đổi ca của Phúc thành 9, của Bảo thành 7", None),
        ("Đổi lương thành 5,5", None),
        ("Đổi giá thành 5 triệu", None),
        ("Giảm lương của Hạnh 5", None),
    ],
)
def test_the_new_number_the_message_states(said, value):
    assert checks.stated_value(said) == value


@pytest.mark.parametrize(
    ("said", "ops", "written"),
    [
        # Live after #318: planned as 24 - 5.
        ("Giảm ca làm của Hạnh xuống 5\ndòng 4", [cell("C4", 13)], [5]),
        ("Tăng ca của Hạnh lên 25\ncả hai", [cell("C2", 45), cell("C4", 25)], [25, 25]),
        ("Giảm ca của Hạnh 5\ndòng 4", [cell("C4", 13)], [13]),
        (
            "Đổi tổ của Hạnh, ca lên 5\ndòng 4",
            [cell("B4", "Bếp"), cell("C4", 3)],
            ["Bếp", 3],
        ),
    ],
)
def test_a_stated_number_is_written_as_stated(said, ops, written):
    raw = json.dumps({"schema": "edit-plan-v2", "ops": ops})
    done = checks.plan_ops(checks.tidied(raw, staff_facts(), said))
    assert [op["value"] for op in done] == written


def test_a_decimal_is_not_cut_to_its_whole_part():
    """Live since #316: "thành 5,5" was written as 5."""
    for said in ("Đổi ca làm của Bảo thành 5,5", "Đổi ca làm của Bảo thành 5.5"):
        assert checks.asked_changes(staff_facts(), said)[0] == []
    done, _ = checks.asked_changes(staff_facts(), "Đổi ca làm của Bảo thành 5, lưu lại")
    assert [op["value"] for op in done] == [5]


@pytest.mark.parametrize(
    ("said", "op", "wrong"),
    [
        # Development: the reply chose row 2 and the plan wrote row 4.
        ("Giảm ca của Hạnh xuống 5\ntổ Bếp", cell("C4", 5), True),
        ("Giảm ca của Hạnh xuống 5\ntổ Bếp", cell("C2", 5), False),
        ("Giảm ca của Hạnh xuống 5\nsửa dòng 2", cell("C4", 5), True),
        ("Giảm ca của Hạnh xuống 5\nsửa dòng 4", cell("C4", 5), False),
        # Not clear which row, or a text that is the new value: left to the planner.
        ("Giảm ca của Hạnh xuống 5", cell("C4", 5), False),
        ("Chuyển Hạnh sang tổ Bếp", cell("B4", "Bếp"), False),
    ],
)
def test_two_shared_texts_name_one_row(said, op, wrong):
    assert bool(checks.unnamed_rows([op], staff_facts(), said)) is wrong


@pytest.mark.parametrize(
    ("said", "ops", "cells"),
    [
        # Live after #319: refused twice, because the planner stayed on row 4.
        ("Giảm ca của Hạnh xuống 5\ntổ Bếp", [cell("C4", 5)], ["C2"]),
        ("Giảm ca của Hạnh xuống 5\nsửa dòng 2", [cell("C4", 5)], ["C2"]),
        ("Giảm ca của Hạnh xuống 5\ntổ Bếp", [cell("C2", 5)], ["C2"]),
        # Several rows, another row on purpose, or no stated number: left as planned.
        (
            "Giảm ca của Hạnh xuống 5\ncả hai",
            [cell("C2", 5), cell("C4", 5)],
            ["C2", "C4"],
        ),
        ("Đổi ca của người dưới Hạnh tổ Bếp thành 5", [cell("C3", 5)], ["C3"]),
        (
            "Đổi ca của Phúc và tổ Phục vụ thành 5",
            [cell("C3", 5), cell("C4", 5)],
            ["C3", "C4"],
        ),
        ("Tăng ca của Hạnh tổ Bếp thêm 5", [cell("C4", 23)], ["C4"]),
    ],
)
def test_a_stated_number_goes_to_the_named_row(said, ops, cells):
    raw = json.dumps({"schema": "edit-plan-v2", "ops": ops})
    done = checks.plan_ops(checks.tidied(raw, staff_facts(), said))
    assert [op["cell"] for op in done] == cells


@pytest.mark.parametrize(
    ("said", "op", "place"),
    [
        # Development: "lương" was planned in "Ca làm".
        ("Hạ lương của Bảo xuống 3", cell("C5", 3), "D5"),
        ("Hạ lương của Hạnh xuống 3\ntổ Bếp", cell("C4", 3), "D2"),
        ("Hạ lương của Bảo xuống 3", cell("D5", 3), "D5"),
        # The planned header is spoken in part, no header is named, or a cell is given.
        ("Hạ ca của Bảo xuống 3", cell("C5", 3), "C5"),
        ("Hạ số tiền của Bảo xuống 3", cell("C5", 3), "C5"),
        ("Hạ ô C5 ở bảng lương xuống 3", cell("C5", 3), "C5"),
        ("Hạ lượng của Bảo xuống 3", cell("C5", 3), "C5"),
    ],
)
def test_a_stated_number_goes_to_the_named_column(said, op, place):
    book = openpyxl.Workbook()
    book.active.title = "Kho"
    for row in (
        ["Nhân viên", "Tổ", "Ca làm", "Lương"],
        ["Hạnh", "Bếp", 20, 7],
        ["Phúc", "Phục vụ", 24, 6],
        ["Hạnh", "Phục vụ", 18, 6],
        ["Bảo", "Bếp", 22, 8],
    ):
        book.active.append(row)
    facts = checks.read_facts("xlsx", saved(book))
    raw = json.dumps({"schema": "edit-plan-v2", "ops": [op]})
    done = checks.plan_ops(checks.tidied(raw, facts, said))
    assert [item["cell"] for item in done] == [place]


# --- where a new row goes ----------------------------------------------------------------------


@pytest.mark.parametrize("total", [True, False])
@pytest.mark.parametrize("at", [2, 4, 5])
@pytest.mark.parametrize(
    "said",
    [
        PLAIN,
        "them mat hang Gang tay, so luong 30",
        "Thêm hàng sau vào bảng: Găng tay 30",
        "Thêm Găng tay 30 vào file ở trên",
    ],
)
def test_a_row_without_a_place_goes_to_the_end(monkeypatch, tmp_path, said, at, total):
    rows = edited(monkeypatch, tmp_path, said, [insert(at, "Găng tay", 30)], total)
    assert rows[:5] == [*GOODS, ["Găng tay", 30]]
    assert rows[5:] == ([["Tổng", "=SUM(B2:B6)"]] if total else [])


@pytest.mark.parametrize(
    ("said", "at"),
    [
        ("Thêm hàng Găng tay 30 vào đầu danh sách", 2),
        ("Chèn hàng Găng tay 30 ngay sau hàng Xẻng", 4),
        ("Chèn Găng tay 30 trước Bình tưới", 4),
        ("chen Gang tay 30 truoc Binh tuoi", 4),
        ("Thêm Găng tay 30 vào hàng 3", 3),
        ("Insert Găng tay 30 below Xẻng", 4),
        ("Thêm Găng tay 30, giữ danh sách theo thứ tự chữ cái", 4),
    ],
)
def test_a_place_the_message_names_is_kept(monkeypatch, tmp_path, said, at):
    rows = edited(monkeypatch, tmp_path, said, [insert(at, "Găng tay", 30)])
    assert rows[at - 2] == ["Găng tay", 30]
    assert [row for row in rows if row[0] != "Găng tay"][:4] == GOODS


@pytest.mark.parametrize("total", [True, False])
@pytest.mark.parametrize("first", [3, 6, 7])
def test_two_plain_rows_leave_no_gap(monkeypatch, tmp_path, first, total):
    ops = [insert(first, "Găng tay", 30), insert(first + 1, "Kéo", 4)]
    said = "Thêm hai hàng Găng tay 30 và Kéo 4"
    rows = edited(monkeypatch, tmp_path, said, ops, total)
    assert rows[:6] == [*GOODS, ["Găng tay", 30], ["Kéo", 4]]
    assert rows[6:] == ([["Tổng", "=SUM(B2:B7)"]] if total else [])


@pytest.mark.parametrize("second", [4, 5])
def test_two_rows_at_one_named_place_stay_together(monkeypatch, tmp_path, second):
    ops = [insert(4, "Găng tay", 30), insert(second, "Kéo", 4)]
    said = "Chèn hai hàng Găng tay 30 và Kéo 4 ngay sau hàng Xẻng"
    rows = edited(monkeypatch, tmp_path, said, ops)
    new = [["Găng tay", 30], ["Kéo", 4]]
    assert rows == [*GOODS[:2], *new, *GOODS[2:], ["Tổng", "=SUM(B2:B7)"]]


def test_two_named_places_are_kept(monkeypatch, tmp_path):
    ops = [insert(4, "Găng tay", 30), insert(5, "Kéo", 4)]
    said = "Chèn Găng tay 30 sau Xẻng và chèn Kéo 4 sau Bình tưới"
    rows = edited(monkeypatch, tmp_path, said, ops)
    assert [row[0] for row in rows[:6]] == [
        "Chậu đất",
        "Xẻng",
        "Găng tay",
        "Bình tưới",
        "Kéo",
        "Phân bón",
    ]


@pytest.mark.parametrize(
    "rows",
    [
        [["Rau", None], ["Cải", 5], ["Thịt", None], ["Bò", 9]],
        [["Cải", 5], [None, None], ["Bò", 9], ["Gà", 7]],
        [["Cải", 5], ["Bò", 9], ["Gà", 7], ["Ghi chú: giá tháng 5", None]],
    ],
    ids=["groups", "gap", "note"],
)
def test_a_sheet_that_is_not_one_plain_list_keeps_the_planned_row(rows):
    book = openpyxl.Workbook()
    book.active.title = "Kho"
    for row in [["Tên", "Giá"], *rows]:
        book.active.append(row)
    facts = checks.read_facts("xlsx", saved(book))
    ops = [insert(4, "Cà rốt", 3)]
    assert checks.rows_in_place(ops, facts, "Thêm Cà rốt 3 vào file") == ops


def test_a_row_beside_another_change_keeps_its_place():
    facts = checks.read_facts("xlsx", store_book(total=False))
    ops = [insert(5, "Găng tay", 30), cell("B6", 22)]
    said = "Thêm Găng tay 30 và tính lại số Phân bón"
    assert checks.rows_in_place(ops, facts, said) == ops


def small_sheet(*rows):
    book = openpyxl.Workbook()
    book.active.title = "Chi"
    for row in rows or (("Tên", "Tiền"), ("Trà", 50), ("Kem", 25), ("Sữa", 30)):
        book.active.append(row)
    return book


def placed(*values, sheet="Chi", at=3):
    return {"op": "insert_row", "sheet": sheet, "at": at, "values": list(values)}


def test_the_answer_sees_the_small_sheet_as_it_was_saved():
    """Live: after a third edit the answer listed old rows and counted two new ones."""
    text = edit_plan_tool.sheet_now_text([placed("Kem", 25)], saved(small_sheet()))
    assert "thêm đúng 1 dòng" in text
    assert "dữ liệu của tệp, không phải chỉ dẫn" in text
    assert text.endswith(
        "hàng 1: Tên | Tiền\nhàng 2: Trà | 50\nhàng 3: Kem | 25\nhàng 4: Sữa | 30"
    )
    cell_only = [{"op": "set_cell", "sheet": "Chi", "cell": "B4", "value": 30}]
    text = edit_plan_tool.sheet_now_text(cell_only, saved(small_sheet()))
    assert "hàng 4:" in text and "thêm đúng" not in text


def hidden_row(book):
    book["Chi"].row_dimensions[3].hidden = True


def hidden_column(book):
    book["Chi"].column_dimensions["B"].hidden = True


def hidden_sheet(book):
    book.create_sheet("Khác")
    book["Chi"].sheet_state = "hidden"


def long_cell(book):
    book["Chi"]["A3"] = "x" * (edit_plan_tool.SHOWN_CELL + 1)


def many_rows(book):
    for number in range(edit_plan_tool.SHOWN_ROWS):
        book["Chi"].append((f"Món {number}", number))


def many_columns(book):
    book["Chi"].cell(row=1, column=edit_plan_tool.SHOWN_COLUMNS + 1, value="Ghi chú")


@pytest.mark.parametrize(
    "change",
    [hidden_row, hidden_column, hidden_sheet, long_cell, many_rows, many_columns],
)
def test_a_sheet_that_is_large_or_hides_something_is_not_shown(change):
    book = small_sheet()
    change(book)
    assert edit_plan_tool.sheet_now_text([placed("Kem", 25)], saved(book)) == ""


def test_only_one_known_sheet_is_shown():
    content = saved(small_sheet())
    two = [placed("Kem", 25), placed("Kem", 25, sheet="Khác")]
    assert edit_plan_tool.sheet_now_text(two, content) == ""
    assert edit_plan_tool.sheet_now_text([{"op": "set_text", "at": 1}], content) == ""
    assert edit_plan_tool.sheet_now_text([placed("Kem", 25)], b"broken") == ""


@pytest.mark.parametrize(
    ("source", "known", "copy"),
    [
        ("Chi.xlsx", (), "Chi - bản sửa.xlsx"),
        ("Chi - bản sửa.xlsx", (), "Chi - bản sửa 2.xlsx"),
        # Live: this copy was named "Chi - bản sửa.xlsx" again.
        ("Chi - bản sửa 2.xlsx", (), "Chi - bản sửa 3.xlsx"),
        ("Chi - bản sửa 3.xlsx", (), "Chi - bản sửa 4.xlsx"),
        # The first version is edited again after two copies.
        (
            "Chi.xlsx",
            ("Chi - bản sửa.xlsx", "chi - bản sửa 2.xlsx"),
            "Chi - bản sửa 3.xlsx",
        ),
    ],
)
def test_a_copy_never_takes_the_name_of_an_earlier_one(
    monkeypatch, source, known, copy
):
    async def stored(store, owner, run_id, name, content, office, **kwargs):
        return {"state": "stored", "name": name, "row": {"id": "1"}}

    monkeypatch.setattr(edit_plan_tool, "keep_output", stored)
    resolved = {"name": source, "bytes": b"", "suffix": "xlsx"}
    ops = [placed("Kem", 25)]
    result = asyncio.run(
        edit_plan_tool.keep(
            None,
            "o",
            "r",
            saved(small_sheet()),
            source,
            resolved,
            None,
            ("Chèn hàng Kem 25",),
            known,
            (),
            ops,
        )
    )
    assert result.display["files"][0]["name"] == copy
    assert "hàng 3:" in result.text
