"""Contract checks of the ADR-230 edit plan validators (software tests; no model, no files)."""

import json

import pytest

from src.application.services.edit_plan_contract import (
    MAX_OPS,
    OPS,
    _REQUIRED,
    decode_edit_plan,
    response_schema,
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


def test_the_response_grammar_is_flat_no_oneof():
    """ADR-230 §14 (the r7 lesson): llama.cpp's json_schema→GBNF breaks under the
    16-branch oneOf (plan_block_invalid ×13, zero block ops); the grammar is one flat
    op object with an op enum, and the strict validators stay the only per-op gate."""
    schema = response_schema()
    items = schema["properties"]["ops"]["items"]
    assert "oneOf" not in items
    assert items["required"] == ["op"]
    assert items["additionalProperties"] is False
    assert items["properties"]["op"]["enum"] == list(OPS)
    # Every per-op field is optional in the grammar; the validator still enforces them.
    for name in OPS:
        for field in _REQUIRED[name]:
            if field != "op" and field not in items["properties"]:
                raise AssertionError(
                    f"{name} field {field} missing from the flat grammar"
                )
    # The strict decode still refuses a plan without the per-op required keys.
    with pytest.raises(OfficePlanError):
        decode_edit_plan(json.dumps(envelope({"op": "set_text", "text": "x"})).encode())


def test_the_flat_grammar_keeps_the_strict_per_op_refusals():
    """Every refusal code from the r7 taxonomy still fires under the flat grammar."""
    bad = (
        (
            {"op": "set_text", "where": {"block": "2"}, "text": "x"},
            "plan_block_invalid",
        ),
        ({"op": "delete_block", "value": 11}, "plan_block_invalid"),
        ({"op": "find_replace", "find": "a…"}, "plan_ellipsis_invalid"),
        (
            {"op": "set_shape_text", "slide": 0, "shape": "phX", "text": "t"},
            "plan_shape_invalid",
        ),
        (
            {
                "op": "set_cell",
                "sheet": "S",
                "cell": "B9",
                "value": 1,
                "formula": "=A1",
            },
            "plan_invalid",
        ),
        ({"op": "move_slide", "from": 1}, "plan_to_invalid"),
        ({"op": "no_such_op", "start": 1}, "plan_op_unknown"),
    )
    for op, code in bad:
        with pytest.raises(OfficePlanError) as caught:
            validate_edit_plan(plan([op]))
        assert caught.value.code == code, (op, caught.value.code, code)
