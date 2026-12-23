"""Validate the typed edit plans CORE writes for the host-executed file edits (ADR-230).

One plan is a closed list of operations applied in order to one source file. The model never
writes code: it names the operation and its arguments, every reference must resolve on the
outline the host read before the call, and every string goes through the same XML-representable
text rule as ``office_plan_contract``. One invalid operation refuses the whole plan (fail
closed, no repair). The validators run twice: on the host before the worker, and inside the
worker on the decoded payload.
"""

from __future__ import annotations

import json
import re

from src.application.services.office_plan_contract import (
    MAX_PLAN_BYTES,
    OfficePlanError,
    keys,
    refuse,
    text,
    unique_pairs,
    reject_constant,
)

PLAN_SCHEMA = "edit-plan-v1"
MAX_OPS = 12
MAX_REPLACE_CHARS = 8000
MAX_LINES = 40
MAX_LINE_CHARS = 2000
MAX_VALUES = 30
MAX_VALUE_CHARS = 2000

OPS = (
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

# Excel column letters only (A..XFD, at most 3 letters, no digits); a bare "A1:..D14" area.
SHEET_NAME_CHARS = 31
COLUMN = re.compile(r"[A-Za-z]{1,3}")
AREA = re.compile(r"^([A-Za-z]{1,3}[1-9][0-9]{0,6}):([A-Za-z]{1,3}[1-9][0-9]{0,6})$")
CELL = re.compile(r"^([A-Za-z]{1,3})([1-9][0-9]{0,6})$")


def _cell(value, what="cell"):
    """One A1 cell: bounded column letters and row; uppercase, never a formula."""
    if type(value) is not str or not CELL.fullmatch(value):
        refuse(f"plan_{what}_invalid")
    return value.upper()


def _column(value, what="column"):
    if type(value) is not str or not COLUMN.fullmatch(value):
        refuse(f"plan_{what}_invalid")
    return value.upper()


def _area(value, what="area"):
    """One bounded A1:XY area, both ends parsed; order is normalized later."""
    if type(value) is not str or not AREA.fullmatch(value):
        refuse(f"plan_{what}_invalid")
    first, last = value.split(":", 1)
    return f"{_cell(first, what)}:{_cell(last, what)}"


def _marker(value):
    """One bounded non-empty string that is text, never a formula (no leading '=')."""
    if type(value) is not str:
        refuse()
    if value.startswith("="):
        refuse("plan_formula_invalid")
    return text(value, MAX_VALUE_CHARS, empty=False)


def _no_ellipsis(value):
    """A plan text field is whole text: no truncation mark (the r6 FD-02/FL-04 lesson)."""
    if "…" in value or "..." in value:
        refuse("plan_ellipsis_invalid")


def validate_edit_plan(value):
    """Validate one whole edit plan; return it unchanged when every operation passes."""
    keys(value, ("ops",))
    ops = value["ops"]
    if type(ops) is not list or not 1 <= len(ops) <= MAX_OPS:
        refuse("plan_too_large" if type(ops) is list and len(ops) > MAX_OPS else None)
    return [_validate_op(op) for op in ops]


def _validate_op(op):
    if type(op) is not dict:
        refuse()
    name = op.get("op")
    if name not in OPS:
        refuse("plan_op_unknown")
    checker = _CHECKS[name]
    checker(op)
    return op


def _doc_target(op):
    """The where target of a document op: one resolved block number."""
    where = op.get("where")
    if type(where) is not dict:
        refuse("plan_block_invalid")
    keys(where, ("block",))
    block = where["block"]
    if type(block) is not int or block < 0 or block > 100000:
        refuse("plan_block_invalid")
    return block


def _set_text(op):
    _doc_target(op)
    text_value = op.get("text")
    if type(text_value) is not str:
        refuse()
    _marker(text_value)
    _no_ellipsis(text_value)
    text(text_value, MAX_REPLACE_CHARS, empty=False)


def _find_replace(op):
    find_value = op.get("find")
    if type(find_value) is not str:
        refuse()
    _find = _marker(find_value)
    _replace = op.get("replace", "")
    if type(_replace) is not str:
        refuse()
    text(_replace, MAX_REPLACE_CHARS)
    # The r6 FD-02/FL-04 lesson: the model truncated its own text with an ellipsis
    # ("cập nh…", "Kéo…"), the op matched nothing and the plan silently no-oped. Both
    # fields must carry whole text, never a truncation mark.
    for value in (find_value, _replace):
        if "…" in value or "..." in value:
            refuse("plan_ellipsis_invalid")
    limit = op.get("limit", 0)
    if type(limit) is not int or limit < 0 or limit > 1000:
        refuse("plan_limit_invalid")
    return _find, _replace, limit


def _like_block(op):
    src = op.get("src")
    if type(src) is not dict:
        refuse("plan_block_invalid")
    keys(src, ("block",))
    block = src["block"]
    if type(block) is not int or block < 0 or block > 100000:
        refuse("plan_block_invalid")
    if type(op.get("text")) is str:
        _no_ellipsis(op["text"])
    after = op.get("after", src["block"])
    if type(after) is not int or after < -1 or after > 100000:
        refuse("plan_block_invalid")
    return block, after


def _copy_block(op):
    start = op.get("start")
    end = op.get("end", start)
    if type(start) is not int or type(end) is not int:
        refuse("plan_block_invalid")
    if not 0 <= start <= end <= 100000:
        refuse("plan_block_invalid")
    after = op.get("after")
    if after is not None and (type(after) is not int or after < -1 or after > 100000):
        refuse("plan_block_invalid")


def _delete_block(op):
    start = op.get("start")
    end = op.get("end", start)
    if type(start) is not int or type(end) is not int:
        refuse("plan_block_invalid")
    if not 0 <= start <= end <= 100000:
        refuse("plan_block_invalid")


def _sheet(op):
    name = op.get("sheet")
    if type(name) is not str or not 1 <= len(name) <= SHEET_NAME_CHARS:
        refuse("plan_sheet_invalid")
    return name


def _append_row(op):
    _sheet(op)
    values = op.get("values")
    if type(values) is not list or not 1 <= len(values) <= MAX_VALUES:
        refuse("plan_too_large")
    for value in values:
        if type(value) is str:
            _no_ellipsis(value)
            text(value, MAX_VALUE_CHARS)
        elif type(value) in (int, float) and not isinstance(value, bool):
            if isinstance(value, float):
                if value != value or value in (float("inf"), float("-inf")):
                    refuse()
        else:
            refuse()


def _add_column(op):
    _sheet(op)
    header = op.get("header")
    if type(header) is not str or not header.strip():
        refuse("plan_header_invalid")
    text(header, 120)
    formula = op.get("formula")
    if formula is not None:
        if type(formula) is not str or not formula.startswith("="):
            refuse("plan_formula_invalid")
        text(formula, 1000)
    like = op.get("like", -1)
    if type(like) is not int or like < -1 or like > 100000:
        refuse("plan_like_invalid")


def _number_format(op):
    _sheet(op)
    _area(op["area"], "area") if "area" in op else None
    if "area" not in op:
        refuse()
    fmt = op.get("format")
    if type(fmt) is not str or not 1 <= len(fmt) <= 64 or "=" in fmt:
        refuse("plan_format_invalid" if type(fmt) is str else None)
    return fmt


def _set_cell(op):
    """One xlsx cell: a bounded A1 address, a text-or-number value or a formula (FX-05).

    ``formula`` is the wave-2 addition (r6 lesson): a totals cell like ``=SUM(D2:D12)``
    needs an edit, and the r6 contract refused every value starting with ``=``
    (``plan_formula_invalid``). The formula starts with ``=`` and uses ``{row}`` for the
    current row, like ``add_column``. ``value`` and ``formula`` are exclusive.
    """
    _sheet(op)
    cell = op.get("cell")
    if type(cell) is not str:
        refuse("plan_cell_invalid")
    if not 1 <= len(cell) <= 8 or not CELL.fullmatch(cell):
        refuse("plan_cell_invalid")
    formula = op.get("formula")
    if formula is not None:
        if type(formula) is not str or not formula.startswith("="):
            refuse("plan_formula_invalid")
        text(formula, 1000)
        if "value" in op:
            refuse()
        return cell.upper(), formula
    value = op.get("value")
    if type(value) is str:
        _marker(value)
        _no_ellipsis(value)
        value = value.strip()
    elif type(value) in (int, float) and not isinstance(value, bool):
        if isinstance(value, float):
            if value != value or value in (float("inf"), float("-inf")):
                refuse()
    else:
        refuse()
    return cell.upper(), value


def _insert_row(op):
    """One new xlsx row at 1-based ``at`` (>= 2: a row needs a styled row above it)."""
    _sheet(op)
    at = op.get("at")
    if type(at) is not int or not 2 <= at <= 100000:
        refuse("plan_row_invalid")
    values = op.get("values", [])
    if type(values) is not list or not 1 <= len(values) <= MAX_VALUES:
        refuse("plan_too_large")
    for value in values:
        if type(value) is str:
            _no_ellipsis(value)
            text(value, MAX_VALUE_CHARS)
        elif type(value) in (int, float) and not isinstance(value, bool):
            if isinstance(value, float):
                if value != value or value in (float("inf"), float("-inf")):
                    refuse()
        else:
            refuse()
    return at


def _slide_index(value, what="slide"):
    if type(value) is not int or value < 0 or value > 10000:
        refuse(f"plan_{what}_invalid" if what != "slide" else None)
    return value


def _duplicate_slide(op):
    _slide_index(op.get("from"))


def _delete_slide(op):
    _slide_index(op.get("at"))


def _swap_slides(op):
    first, second = _slide_index(op.get("first")), _slide_index(op.get("second"))
    if first == second:
        refuse()


def _move_slide(op):
    _slide_index(op.get("from"), "from")
    _slide_index(op.get("to"), "to")


def _set_slide_text(op):
    slide = _slide_index(op.get("slide"))
    lines = op.get("lines")
    if type(lines) is not list or not 1 <= len(lines) <= MAX_LINES:
        refuse("plan_too_large")
    for line in lines:
        if type(line) is not str:
            refuse()
        _no_ellipsis(line)
        text(line, MAX_LINE_CHARS)
    return slide


_PLACEHOLDER = re.compile(r"^ph[0-9]{1,2}$")


def _set_shape_text(op):
    """One pptx placeholder shape (``ph0`` is the title, ``ph1`` the first body)."""
    slide = _slide_index(op.get("slide"))
    shape = op.get("shape")
    if type(shape) is not str or not _PLACEHOLDER.fullmatch(shape):
        refuse("plan_shape_invalid")
    text_value = op.get("text")
    if type(text_value) is not str:
        refuse()
    _marker(text_value)
    _no_ellipsis(text_value)
    text(text_value, MAX_REPLACE_CHARS, empty=False)
    return slide, shape


_CHECKS = {
    "set_text": _set_text,
    "find_replace": lambda op: _find_replace(op),
    "add_paragraph_like": _like_block,
    "copy_block": _copy_block,
    "delete_block": _delete_block,
    "append_row": _append_row,
    "add_column": _add_column,
    "number_format": _number_format,
    "duplicate_slide": _duplicate_slide,
    "delete_slide": _delete_slide,
    "swap_slides": _swap_slides,
    "move_slide": _move_slide,
    "set_slide_text": _set_slide_text,
    "set_cell": _set_cell,
    "insert_row": _insert_row,
    "set_shape_text": _set_shape_text,
}


def decode_edit_plan(raw):
    """Parse the model's JSON strictly and validate the plan; one refusal refuses all."""
    try:
        if type(raw) is str:
            raw = raw.encode("utf-8")
        if type(raw) is not bytes or not 1 <= len(raw) <= MAX_PLAN_BYTES:
            refuse("plan_too_large" if type(raw) is bytes and raw else None)
        value = json.loads(
            raw, object_pairs_hook=unique_pairs, parse_constant=reject_constant
        )
    except OfficePlanError:
        raise
    except (ValueError, UnicodeError, RecursionError):
        refuse()
    if type(value) is not dict or value.get("schema") != PLAN_SCHEMA:
        refuse()
    if set(value) - {"schema", "ops"}:
        refuse()
    return validate_edit_plan({"ops": value["ops"]})


# Response schema (structure only; the bounds live in the validators above). One op object
# per branch, closed with additionalProperties False.
_BLOCK = {
    "type": "object",
    "properties": {"block": {"type": "integer"}},
    "required": ["block"],
    "additionalProperties": False,
}
_STR = {"type": "string"}
_INT = {"type": "integer"}

_OP_SCHEMAS = {
    "set_text": {
        "where": _BLOCK,
        "text": _STR,
    },
    "find_replace": {
        "find": _STR,
        "replace": _STR,
        "limit": _INT,
    },
    "add_paragraph_like": {
        "src": _BLOCK,
        "text": _STR,
        "after": _INT,
    },
    "copy_block": {"start": _INT, "end": _INT, "after": _INT},
    "delete_block": {"start": _INT, "end": _INT},
    "append_row": {
        "sheet": _STR,
        "values": {"type": "array", "items": {"type": ["string", "number"]}},
    },
    "add_column": {"sheet": _STR, "header": _STR, "formula": _STR, "like": _INT},
    "number_format": {"sheet": _STR, "area": _STR, "format": _STR},
    "set_cell": {
        "sheet": _STR,
        "cell": _STR,
        "value": {"type": ["string", "number"]},
        "formula": _STR,
    },
    "insert_row": {
        "sheet": _STR,
        "at": _INT,
        "values": {"type": "array", "items": {"type": ["string", "number"]}},
    },
    "duplicate_slide": {"from": _INT},
    "delete_slide": {"at": _INT},
    "swap_slides": {"first": _INT, "second": _INT},
    "move_slide": {"from": _INT, "to": _INT},
    "set_slide_text": {"slide": _INT, "lines": {"type": "array", "items": _STR}},
    "set_shape_text": {"slide": _INT, "shape": _STR, "text": _STR},
}

_REQUIRED = {
    "set_text": ("op", "where", "text"),
    "find_replace": ("op", "find"),
    "add_paragraph_like": ("op", "src", "text"),
    "copy_block": ("op", "start"),
    "delete_block": ("op", "start"),
    "append_row": ("op", "sheet", "values"),
    "add_column": ("op", "sheet", "header"),
    "number_format": ("op", "sheet", "area", "format"),
    "set_cell": ("op", "sheet", "cell"),
    "insert_row": ("op", "sheet", "at", "values"),
    "duplicate_slide": ("op", "from"),
    "delete_slide": ("op", "at"),
    "swap_slides": ("op", "first", "second"),
    "move_slide": ("op", "from", "to"),
    "set_slide_text": ("op", "slide", "lines"),
    "set_shape_text": ("op", "slide", "shape", "text"),
}


def _op_schema(name):
    properties = dict(_OP_SCHEMAS[name])
    properties["op"] = {"const": name}
    schema = {
        "type": "object",
        "properties": properties,
        "required": list(_REQUIRED[name]),
        "additionalProperties": False,
    }
    if name == "set_cell":
        # One op object: value XOR formula (the FX-05 lesson; the validator refuses both).
        schema["oneOf"] = [
            {"required": ["value"]},
            {"required": ["formula"]},
        ]
    return schema


# The flat response grammar (ADR-230 §14, the r7 lesson): llama.cpp's json_schema→GBNF
# conversion produces garbage under the 16-branch oneOf (verified live: op names dropped,
# shapes from no branch), so the grammar carries a flat op object — one enum choice and
# every field optional, additionalProperties false. The strict decode_edit_plan validators
# still enforce per-op required keys and refuse unknown ones (fail closed, unchanged).
_FLAT_OP_FIELDS = (
    "where",
    "src",
    "after",
    "text",
    "find",
    "replace",
    "limit",
    "start",
    "end",
    "sheet",
    "values",
    "header",
    "formula",
    "like",
    "area",
    "format",
    "cell",
    "value",
    "at",
    "from",
    "to",
    "slide",
    "first",
    "second",
    "lines",
    "shape",
)

_FLAT_FIELD_TYPES = {
    "where": {
        "type": "object",
        "properties": {"block": {"type": "integer"}},
        "required": ["block"],
    },
    "src": {
        "type": "object",
        "properties": {"block": {"type": "integer"}},
        "required": ["block"],
    },
    "text": {"type": "string"},
    "find": {"type": "string"},
    "replace": {"type": "string"},
    "limit": {"type": "integer"},
    "start": {"type": "integer"},
    "end": {"type": "integer"},
    "sheet": {"type": "string"},
    "values": {"type": "array"},
    "header": {"type": "string"},
    "formula": {"type": "string"},
    "like": {"type": "integer"},
    "after": {"type": "integer"},
    "area": {"type": "string"},
    "format": {"type": "string"},
    "cell": {"type": "string"},
    "value": {"type": ["string", "number"]},
    "at": {"type": "integer"},
    "from": {"type": "integer"},
    "to": {"type": "integer"},
    "slide": {"type": "integer"},
    "first": {"type": "integer"},
    "second": {"type": "integer"},
    "lines": {"type": "array"},
    "shape": {"type": "string"},
}

_FLAT_OP = {
    "type": "object",
    "properties": {
        "op": {"enum": list(OPS)},
        **{name: _FLAT_FIELD_TYPES[name] for name in _FLAT_OP_FIELDS},
    },
    "required": ["op"],
    "additionalProperties": False,
}


def response_schema():
    """Return the response_format schema of one edit plan (ADR-230 §14: flat grammar).

    The r7 run proved llama.cpp cannot convert the 16-branch oneOf into a working grammar
    (plan_block_invalid ×13, zero block ops emitted, verified live with a probe). The
    grammar now carries one flat op object; the strict validator in decode_edit_plan
    remains the only per-op gate.
    """
    return {
        "type": "object",
        "properties": {
            "schema": {"const": PLAN_SCHEMA},
            "ops": {
                "type": "array",
                "items": _FLAT_OP,
                "minItems": 1,
                "maxItems": MAX_OPS,
            },
        },
        "required": ["schema", "ops"],
        "additionalProperties": False,
    }
