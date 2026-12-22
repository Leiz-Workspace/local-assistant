"""Contract checks of the ADR-230 edit plan validators (software tests; no model, no files)."""

import json

import pytest

from src.application.services.edit_plan_contract import (
    MAX_OPS,
    OPS,
    decode_edit_plan,
    validate_edit_plan,
)
from src.application.services.office_plan_contract import OfficePlanError


def envelope(*ops):
    return {"schema": "edit-plan-v1", "ops": list(ops)}


def plan(ops):
    return {"ops": list(ops)}


def test_the_op_table_is_the_recorded_core_thirteen():
    assert OPS == (
        "set_text",
        "find_replace",
        "add_paragraph_like",
        "copy_block",
        "delete_block",
        "append_row",
        "add_column",
        "number_format",
        "set_cell",
        "insert_row",
        "duplicate_slide",
        "delete_slide",
        "swap_slides",
        "move_slide",
        "set_slide_text",
        "set_shape_text",
    )


@pytest.mark.parametrize(
    "op",
    [
        {"op": "set_text", "where": {"block": 3}, "text": "Đã cập nhật giá"},
        {"op": "find_replace", "find": "2025", "replace": "2026", "limit": 2},
        {"op": "find_replace", "find": "2025"},
        {"op": "add_paragraph_like", "src": {"block": 2}},
        {"op": "copy_block", "start": 1, "end": 4, "after": 18},
        {"op": "delete_block", "start": 9},
        {"op": "append_row", "sheet": "Kho", "values": ["Bút", 12000.5]},
        {
            "op": "add_column",
            "sheet": "Kho",
            "header": "Thành tiền",
            "formula": "=B{r}*C{r}",
        },
        {"op": "number_format", "sheet": "Kho", "area": "d2:d14", "format": "#,##0"},
        {"op": "duplicate_slide", "from": 2},
        {"op": "delete_slide", "at": 0},
        {"op": "swap_slides", "first": 1, "second": 4},
        {"op": "move_slide", "from": 5, "to": 2},
        {"op": "set_slide_text", "slide": 3, "lines": ["Tiêu đề", "Nội dung"]},
        {"op": "set_cell", "sheet": "Bảo hành", "cell": "b9", "value": "Keo dán alla"},
        {"op": "set_cell", "sheet": "Bảo hành", "cell": "D2", "value": 1250.5},
        {
            "op": "insert_row",
            "sheet": "Tồn kho",
            "at": 12,
            "values": ["VP-211", "Băng keo", 48, 22000],
        },
        {"op": "insert_row", "sheet": "Tồn kho", "at": 3, "values": ["chỉ A"]},
        {"op": "set_shape_text", "slide": 2, "shape": "ph1", "text": "Dòng mới"},
        {"op": "set_shape_text", "slide": 0, "shape": "ph0", "text": "Tiêu đề mới"},
    ],
)
def test_core_ops_validate(op):
    assert validate_edit_plan(plan([op])) == [op]


@pytest.mark.parametrize(
    "op",
    [
        {"op": "rm_rf", "path": "/"},
        {"op": "set_text", "where": {"block": -1}, "text": "x"},
        {"op": "set_text", "text": "no target"},
        {"op": "set_text", "where": {"block": 1}, "text": ""},
        {"op": "set_text", "where": {"block": 1}, "text": "=1+1"},
        {"op": "find_replace", "find": ""},
        {"op": "find_replace", "find": "=SUM(A1)", "replace": "x"},
        {"op": "copy_block", "start": 4, "end": 1},
        {"op": "delete_block", "start": "9"},
        {"op": "append_row", "sheet": "", "values": [1]},
        {"op": "append_row", "sheet": "Kho", "values": []},
        {"op": "append_row", "sheet": "Kho", "values": [True]},
        {"op": "append_row", "sheet": "Kho", "values": [float("nan")]},
        {"op": "add_column", "sheet": "Kho", "header": "  "},
        {"op": "add_column", "sheet": "Kho", "header": "C", "formula": "B*C"},
        {"op": "number_format", "sheet": "Kho", "area": "D2:D14", "format": "=SUM(A1)"},
        {"op": "number_format", "sheet": "Kho", "area": "D2", "format": "#,##0"},
        {"op": "swap_slides", "first": 1, "second": 1},
        {"op": "duplicate_slide", "from": -1},
        {"op": "set_slide_text", "slide": 2, "lines": []},
        {"op": "set_slide_text", "slide": 2, "lines": [42]},
        {"op": "set_cell", "sheet": "Kho", "cell": "B9B", "value": "x"},
        {"op": "set_cell", "sheet": "Kho", "cell": "B9", "value": "=SUM(A1)"},
        {"op": "set_cell", "sheet": "Kho", "cell": "", "value": "x"},
        {"op": "set_cell", "sheet": "Kho", "cell": "B9", "value": True},
        {"op": "set_cell", "sheet": "Kho", "cell": "B9", "value": float("nan")},
        {"op": "set_cell", "sheet": "Kho", "cell": "B9"},
        {"op": "insert_row", "sheet": "Kho", "at": 1, "values": [1]},
        {"op": "insert_row", "sheet": "Kho", "at": 0, "values": [1]},
        {"op": "insert_row", "sheet": "Kho", "at": 5, "values": []},
        {"op": "insert_row", "sheet": "Kho", "at": 5, "values": [True]},
        {"op": "insert_row", "sheet": "Kho", "at": 5, "values": [float("nan")]},
        {"op": "insert_row", "sheet": "Kho", "at": "5", "values": [1]},
        {"op": "insert_row", "sheet": "Kho", "at": 100001, "values": [1]},
        {"op": "set_shape_text", "slide": 1, "shape": "body", "text": "x"},
        {"op": "set_shape_text", "slide": 1, "shape": "ph100", "text": "x"},
        {"op": "set_shape_text", "slide": 1, "shape": "ph1", "text": ""},
        {"op": "set_shape_text", "slide": 1, "shape": "ph1", "text": "=1+1"},
        {"op": "set_shape_text", "slide": -1, "shape": "ph1", "text": "x"},
        {"op": "set_shape_text", "slide": 1, "text": "x"},
    ],
)
def test_bad_ops_refuse(op):
    with pytest.raises(OfficePlanError):
        validate_edit_plan(plan([op]))


def test_the_whole_plan_refuses_on_one_bad_op():
    ops = plan(
        [
            {"op": "set_text", "where": {"block": 1}, "text": "ok"},
            {"op": "delete_slide", "at": 99},
            {"op": "set_text", "where": {"block": -5}, "text": "late"},
        ]
    )
    with pytest.raises(OfficePlanError):
        validate_edit_plan(ops)


def test_plan_bounds():
    with pytest.raises(OfficePlanError):
        validate_edit_plan(plan([]))
    with pytest.raises(OfficePlanError):
        validate_edit_plan(
            plan(
                [{"op": "set_text", "where": {"block": 0}, "text": "x"}] * (MAX_OPS + 1)
            )
        )


def test_decode_reads_the_envelope_only():
    raw = json.dumps(
        envelope({"op": "set_text", "where": {"block": 1}, "text": "ok"})
    ).encode()
    assert len(decode_edit_plan(raw)) == 1
    # No schema, wrong schema, extra key, or a non-dict payload refuses.
    for raw in (
        b'{"ops": []}',
        b'{"schema": "office-plan-v1", "ops": []}',
        b'{"schema": "edit-plan-v1", "ops": [], "x": 1}',
        b"[]",
        b"",
    ):
        with pytest.raises(OfficePlanError):
            decode_edit_plan(raw)
