"""Contract checks of the ADR-230 edit plan validators (software tests; no model, no files)."""

import json

import pytest

from src.application.services.edit_plan_contract import (
    MAX_OPS,
    OPS,
    SUFFIX_OPS,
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
        "add_table_row",
        "set_table_row",
        "delete_table_row",
        "append_row",
        "add_column",
        "number_format",
        "rename_sheet",
        "add_table_column",
        "delete_table_column",
        "add_table",
        "delete_column",
        "add_sheet",
        "add_chart",
        "sort_rows",
        "style_cells",
        "style_block",
        "style_shape",
        "page_color",
        "set_cell",
        "insert_row",
        # ADR-253: "xóa dòng thuê loa" had no operation of its own.
        "delete_row",
        "duplicate_slide",
        "delete_slide",
        "swap_slides",
        "move_slide",
        "set_slide_text",
        "set_shape_text",
        "unsupported",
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
        {"op": "set_shape_text", "slide": 1, "shape": "ph1", "text": "Một\ndòng\nnữa"},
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
        {"op": "insert_row", "sheet": "Kho", "at": 5, "values": [True]},
        {"op": "insert_row", "sheet": "Kho", "at": 5, "values": [float("nan")]},
        {"op": "insert_row", "sheet": "Kho", "at": 5, "values": [1, float("nan")]},
        {"op": "insert_row", "sheet": "Kho", "at": "5", "values": [1]},
        {"op": "insert_row", "sheet": "Kho", "at": 5, "values": []},
        {"op": "insert_row", "sheet": "Kho", "at": 5, "from": 4},
        {"op": "insert_row", "sheet": "Kho", "at": 100001, "values": [1]},
        {"op": "set_shape_text", "slide": 1, "shape": "body", "text": "x"},
        {"op": "set_shape_text", "slide": 1, "shape": "ph100", "text": "x"},
        {"op": "set_shape_text", "slide": 1, "shape": "ph1", "text": ""},
        {"op": "set_shape_text", "slide": 1, "shape": "ph1", "text": "=1+1"},
        {"op": "set_shape_text", "slide": -1, "shape": "ph1", "text": "x"},
        {"op": "set_shape_text", "slide": 1, "text": "x"},
        {"op": "set_shape_text", "slide": 1, "shape": "ph1"},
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


def test_each_file_type_offers_only_its_own_closed_operations():
    """The grammar requires every needed field and no operation of another file type."""
    assert set().union(*SUFFIX_OPS.values()) == set(OPS)
    for suffix, names in (*SUFFIX_OPS.items(), (None, OPS)):
        items = response_schema(suffix)["properties"]["ops"]["items"]
        assert set(items) == {"anyOf"}
        seen = set()
        for branch in items["anyOf"]:
            # llama.cpp reads a combinator beside properties as "any object" (r7).
            assert set(branch) == {
                "type",
                "properties",
                "required",
                "additionalProperties",
            }
            assert next(iter(branch["properties"])) == "op"
            assert branch["additionalProperties"] is False
            name = branch["properties"]["op"]["const"]
            assert set(_REQUIRED[name]) <= set(branch["required"])
            assert set(branch["required"]) <= set(branch["properties"])
            seen.add(name)
        assert seen == set(names)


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


def test_the_prompt_lists_fields_in_the_grammar_order():
    """llama.cpp emits properties in declaration order; r8 lost values/text to a mismatch."""
    import re

    from apps.harness.edit_plan_tool import OP_LINES

    assert set(OP_LINES) == set(OPS)
    for branch in response_schema()["properties"]["ops"]["items"]["anyOf"]:
        name = branch["properties"]["op"]["const"]
        listed = re.findall(r"[a-z]+", OP_LINES[name].split(" — ")[0])
        order = [field for field in branch["properties"] if field in listed]
        assert [field for field in listed if field in order] == order, name
        assert set(branch["required"]) <= set(listed), name


def _run_blocks(ops, blocks):
    """Apply sequential block operations to a list, as the executor does to a document."""
    blocks = list(blocks)
    for op in ops:
        if op["op"] == "set_text":
            blocks[op["where"]["block"]] = op["text"]
        elif op["op"] == "add_paragraph_like":
            blocks.insert(op["after"] + 1, op["text"])
        elif op["op"] == "copy_block":
            part = blocks[op["start"] : op["end"] + 1]
            blocks[op["after"] + 1 : op["after"] + 1] = part
        elif op["op"] == "delete_block":
            del blocks[op["start"] : op["end"] + 1]
    return "".join(blocks)


def _add(src, text, **fields):
    return {"op": "add_paragraph_like", "src": {"block": src}, "text": text, **fields}


def _delete(start, **fields):
    return {"op": "delete_block", "start": start, **fields}


@pytest.mark.parametrize(
    ("ops", "expected"),
    [
        ([_delete(1), _delete(4)], "acdf"),
        ([_delete(4), _delete(1)], "acdf"),
        ([_delete(1, end=3), _delete(2)], "aef"),
        ([_delete(1), _add(4, "X")], "acdeXf"),
        ([_add(1, "X"), _add(1, "Y"), _delete(2)], "abXYdef"),
        ([_delete(1), _add(1, "X")], "aXcdef"),
        ([_add(0, "X", after=5)], "abcdefX"),
        ([{"op": "copy_block", "start": 1, "end": 2, "after": 4}], "abcdebcf"),
        ([_add(0, "X"), {"op": "copy_block", "start": 1, "after": 3}], "aXbcdbef"),
        ([{"op": "copy_block", "start": 3, "after": 1}, _delete(3)], "abdcef"),
        ([_delete(0), {"op": "set_text", "where": {"block": 2}, "text": "Z"}], "bZdef"),
    ],
)
def test_v2_block_numbers_always_mean_the_outline(ops, expected):
    raw = json.dumps({"schema": "edit-plan-v2", "ops": ops}).encode()
    assert _run_blocks(decode_edit_plan(raw), "abcdef") == expected


def test_v1_block_numbers_stay_sequential():
    ops = [_delete(1), _delete(4)]
    raw = json.dumps({"schema": "edit-plan-v1", "ops": ops}).encode()
    assert decode_edit_plan(raw) == ops


def test_v2_leaves_other_operations_alone_and_refuses_a_split_copy():
    ops = [{"op": "delete_slide", "at": 1}, {"op": "delete_slide", "at": 2}]
    raw = json.dumps({"schema": "edit-plan-v2", "ops": ops}).encode()
    assert decode_edit_plan(raw) == ops
    ops = [_add(1, "X"), {"op": "copy_block", "start": 1, "end": 2, "after": 4}]
    with pytest.raises(OfficePlanError):
        decode_edit_plan(json.dumps({"schema": "edit-plan-v2", "ops": ops}).encode())


@pytest.mark.parametrize(
    ("op", "code"),
    [
        (
            {"op": "insert_row", "sheet": "Kho", "at": 9, "from": 8},
            "plan_row_values_missing",
        ),
        (
            {"op": "set_shape_text", "slide": 3, "shape": "ph1"},
            "plan_shape_text_missing",
        ),
    ],
)
def test_a_missing_field_refuses_with_its_own_code(op, code):
    with pytest.raises(OfficePlanError) as caught:
        validate_edit_plan(plan([op]))
    assert caught.value.code == code


def new_row(*more, values=("Bảo vệ",)):
    """The operations of a plan that puts a row at 8 and goes on with ``more``."""
    at = {"op": "insert_row", "sheet": "Chi phí", "at": 8, "values": list(values)}
    return decode_edit_plan(json.dumps({"schema": "edit-plan-v2", "ops": [at, *more]}))


def cell(place, **value):
    return {"op": "set_cell", "sheet": "Chi phí", "cell": place, **value}


def test_the_cells_of_a_new_row_go_into_it():
    """One empty cell refused a right plan, eight times in a turn (live 2027-01-02)."""
    (row, total) = new_row(
        cell("B8", value="An Ninh 24"),
        cell("C8", value=2500000),
        cell("D8", value=""),
        cell("C9", formula="=SUM(C3:C8)"),
    )
    assert row["values"] == ["Bảo vệ", "An Ninh 24", 2500000]
    assert total["cell"] == "C9" and total["formula"] == "=SUM(C3:C8)"


def test_a_cell_the_new_row_already_has_is_another_one():
    kept = new_row(cell("A8", value="Khác"), cell("C8", formula="=SUM(C3:C8)"))
    assert [op["op"] for op in kept] == ["insert_row", "set_cell", "set_cell"]
    # An empty cell anywhere else is still no edit this contract has.
    with pytest.raises(OfficePlanError):
        new_row(cell("D5", value=""))


def test_a_cell_beyond_a_gap_of_the_new_row_stays_a_cell():
    """Filled up with empty cells, the row lost the formula it gets (fourth review)."""
    kept = new_row(cell("C8", value=3), cell("E8", value="ít đá"))
    assert kept[0]["values"] == ["Bảo vệ"]
    assert [op.get("cell") for op in kept[1:]] == ["C8", "E8"]


def test_an_empty_cell_that_clears_another_row_is_refused_as_before():
    with pytest.raises(OfficePlanError):
        new_row(cell("D8", value=""))


def test_the_cells_of_two_rows_at_one_place_are_left_to_the_executor():
    row = {"op": "insert_row", "sheet": "Chi phí", "at": 8}
    plan = {
        "schema": "edit-plan-v2",
        "ops": [
            {**row, "values": ["Bảo vệ", "An Ninh", 2500]},
            {**row, "values": ["Vệ sinh", "Sạch Xanh", 1800]},
            cell("D8", value="trả trước"),
            cell("D9", value="trả sau"),
        ],
    }
    kept = decode_edit_plan(json.dumps(plan))
    assert [len(op["values"]) for op in kept[:2]] == [3, 3]
    assert [op["cell"] for op in kept[2:]] == ["D8", "D9"]
