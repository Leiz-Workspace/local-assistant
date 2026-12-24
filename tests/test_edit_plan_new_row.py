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


def test_a_change_in_a_row_the_user_did_not_name_is_refused(monkeypatch, tmp_path):
    """Seen in development: the amounts of the new and the named row went astray."""
    ops = [insert(3, "Găng tay"), cell("B3", 9), cell("B4", 30)]
    with pytest.raises(edit_plan_tool.EditPlanError) as error:
        edited(monkeypatch, tmp_path, MIXED, ops)
    assert error.value.code == "plan_target_mismatch"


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
