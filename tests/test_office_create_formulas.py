"""Explicit formula slot: valid Excel with empty optional arguments stays a formula (round 3)."""

import io

import pytest
from openpyxl import load_workbook

from apps.harness import document_tools
from src.application.services.office_plan_contract import validate_plan
from src.infrastructure.office_create_worker import (
    complete_formula,
    create,
    formula_text_cells,
    sheet_prefix,
)

EMPTY_ARGUMENT_FORMULAS = [
    "=IF(A1>0,B1,)",
    "=VLOOKUP(A1,B1:C3,2,)",
    "=ROUND(A1,)",
    "=IF(A1,,1)",
    "=IF(,A1,1)",
    "=SUM(A1,)",
]


def workbook(formulas):
    """Plan one header-less sheet with numbers in row 1 and explicit formulas in row 2."""
    return validate_plan(
        "xlsx",
        {
            "title": "Công thức",
            "sheets": [
                {
                    "name": "Sheet1",
                    "header": False,
                    "rows": [
                        [1, 2, 3],
                        [{"formula": formula} for formula in formulas],
                    ],
                }
            ],
        },
    )


@pytest.mark.parametrize("formula", EMPTY_ARGUMENT_FORMULAS)
def test_empty_optional_arguments_are_complete_in_the_explicit_mode(formula):
    assert complete_formula(formula, allow_empty_arguments=True) is True


@pytest.mark.parametrize("formula", EMPTY_ARGUMENT_FORMULAS)
def test_the_default_mode_stays_strict(formula):
    """complete_formula without the flag keeps the strict grammar for other callers."""
    assert complete_formula(formula) is False


@pytest.mark.parametrize(
    "formula",
    [
        "=SUM()",
        "=A1+",
        "=1 2",
        "= ",
        "=(A1",
        "=A1*/B1",
        "=TODAY(1)",
        "=IF(A1,,1",
        "=SUM(,)A1",
        "=IF(A1,+,1)",
        "=SUM(A1,,)B1",
        "=()",
        "=(,)",
        "=Sheet1!",
        "==========",
    ],
)
def test_incomplete_formulas_stay_refused_in_the_explicit_mode(formula):
    assert complete_formula(formula, allow_empty_arguments=True) is False


def test_explicit_formulas_with_empty_arguments_are_written_as_formulas():
    """Before the fix the first three were written as literal text and not counted."""
    formulas = [
        "=IF(A1>0,B1,)",
        "=VLOOKUP(A1,A1:C1,2,)",
        "=ROUND(A1,)",
        "=SUM(A1:A1)",
    ]
    plan = workbook(formulas)
    content, checks = create("xlsx", plan, ())
    assert checks["formulas"] == 4
    sheet = load_workbook(io.BytesIO(content))["Sheet1"]
    row = [(cell.value, cell.data_type) for cell in sheet[2]]
    assert row == [(formula, "f") for formula in formulas]
    _, stats = document_tools.describe_plan("xlsx", plan)
    assert stats["formulas"] == 4


def test_incomplete_explicit_formula_is_still_kept_as_text():
    plan = workbook(["=A1+", "=SUM()", "=VLOOKUP(A1,A1:C1,2,)"])
    content, checks = create("xlsx", plan, ())
    assert checks["formulas"] == 1
    sheet = load_workbook(io.BytesIO(content))["Sheet1"]
    assert sheet["A2"].data_type == "s" and sheet["A2"].value == "=A1+"
    assert sheet["B2"].data_type == "s" and sheet["B2"].value == "=SUM()"
    assert sheet["C2"].data_type == "f"


def value_workbook(values, name="Sheet1", extra_sheet=None):
    """Plan one header-less sheet with numbers in row 1 and value-slot texts in row 2."""
    sheets = [{"name": name, "header": False, "rows": [[1, 2, 3], list(values)]}]
    if extra_sheet is not None:
        sheets.append(extra_sheet)
    return validate_plan("xlsx", {"title": "Công thức", "sheets": sheets})


def test_value_slot_accepts_the_same_empty_argument_formulas():
    """Before the fix these were written as text with no notice; the explicit slot took them."""
    formulas = ["=VLOOKUP(A1,A1:C1,2,)", "=IF(A1>0,B1,)", "=ROUND(A1,)", "=SUM(A1,)"]
    plan = value_workbook(formulas)
    content, checks = create("xlsx", plan, ())
    assert checks["formulas"] == 4
    sheet = load_workbook(io.BytesIO(content))["Sheet1"]
    assert [(cell.value, cell.data_type) for cell in sheet[2]] == [
        (formula, "f") for formula in formulas
    ]
    lines, stats = document_tools.describe_plan("xlsx", plan)
    assert stats["formulas"] == 4 and stats["text_formulas"] == 0
    assert not any(line.startswith("Lưu ý") for line in lines)


@pytest.mark.parametrize("text", ["=SUM()", "=A1+", "= ", "=SUM(,)A1", "=(,)"])
def test_value_slot_keeps_incomplete_formulas_as_text(text):
    plan = value_workbook([text])
    content, checks = create("xlsx", plan, ())
    assert checks["formulas"] == 0
    cell = load_workbook(io.BytesIO(content))["Sheet1"]["A2"]
    assert cell.data_type == "s" and cell.value == text


def note(cells, kinds, total=None):
    """Build the expected formula-as-text note for a short list of (reference, label)."""
    shown = ", ".join(f"{reference} ({label})" for reference, label in cells)
    return (
        f'Lưu ý: {total or len(cells)} ô bắt đầu bằng "=" không phải công thức hợp lệ nên '
        f"được ghi dưới dạng văn bản (không được tính): {shown}. Theo loại: {kinds}. "
        "Hãy nói rõ điều này với người dùng."
    )


def stats_of(plan):
    """Return the describe_plan lines and the four formula-as-text counts."""
    lines, stats = document_tools.describe_plan("xlsx", plan)
    counts = tuple(
        stats[key]
        for key in (
            "text_formulas",
            "text_formulas_incomplete",
            "text_formulas_refused",
            "text_formulas_invalid",
        )
    )
    return lines, counts


def test_incomplete_formulas_are_counted_and_named_in_the_result_text():
    plan = workbook(["=A1+", "=SUM()", "=SUM(A1:C1)"])
    _, checks = create("xlsx", plan, ())
    assert checks["formulas"] == 1
    lines, counts = stats_of(plan)
    assert counts == (2, 2, 0, 0)
    assert lines[-1] == note(
        [("A2", "chưa hoàn chỉnh"), ("B2", "chưa hoàn chỉnh")], "2 chưa hoàn chỉnh"
    )


INCOMPLETE_TEXT = [
    "=SUM(A1",
    "=IF(A1>0,B1",
    "=ROUND(A1;2",
    "=((A1",
    "=SUM(A1+",
    "=SUM((A1+)",
    "=A1+",
    "=SUM()",
    "=IF(A1,+,1)",
    "=" + "(" * 32 + "A1",
]
REFUSED_TEXT = [
    "=FOO(A1)",
    "=FOO(A1",
    '=HYPERLINK("https://x.example")',
    '=HYPERLINK("x"',
    '=INDIRECT("A1")',
    "=SUM(FOO(A1),1)",
    "=webservice(A1)",
]
INVALID_TEXT = [
    "=A1,B1",
    "=1,5",
    "=SUM(A1))",
    "=SUM(A1)))",
    "=A1)",
    "==========",
    "=-----",
    "= ",
    "=(",
    "=((((",
    "=(-----",
    "=Tổng",
    "=1 2",
    "=TODAY(1)",
    "=SUM(A1 B1",
    "=SUM(Khác!A1",
    "=Khác!A1",
    "=SUM(A1,1;2)",
    "=" + "(" * 33 + "A1",
    "=A1\nB1",
]
CATEGORIES = (
    [(text, "chưa hoàn chỉnh", (1, 1, 0, 0)) for text in INCOMPLETE_TEXT]
    + [(text, "hàm không được phép", (1, 0, 1, 0)) for text in REFUSED_TEXT]
    + [(text, "sai cú pháp", (1, 0, 0, 1)) for text in INVALID_TEXT]
)


@pytest.mark.parametrize(("text", "label", "counts"), CATEGORIES)
def test_every_text_kept_formula_is_counted_with_its_reason(text, label, counts):
    """Before the fix '=A1,B1', '=FOO(A1)', '=SUM(A1))' and dividers were written silently."""
    plan = value_workbook([text])
    content, checks = create("xlsx", plan, ())
    assert checks["formulas"] == 0
    cell = load_workbook(io.BytesIO(content))["Sheet1"]["A2"]
    assert cell.data_type == "s" and cell.value == text
    lines, found = stats_of(plan)
    assert found == counts
    assert lines[-1] == note([("A2", label)], f"1 {label}")


@pytest.mark.parametrize(
    "value", ["Tổng", " =SUM(A1", "a=b", "", None, 5, 1.5, True, "'=SUM(A1"]
)
def test_values_that_do_not_start_with_equals_are_not_reported(value):
    plan = value_workbook([value])
    lines, counts = stats_of(plan)
    assert counts == (0, 0, 0, 0)
    assert not any(line.startswith("Lưu ý") for line in lines)


def test_locale_and_quoted_sheet_formulas_are_written_and_not_reported():
    other = {"name": "Thu chi", "header": False, "rows": [[1]]}
    plan = value_workbook(
        ["=SUM(A1;1,5)", "='Thu chi'!A1*2", "=ROUND(A1;2)"], extra_sheet=other
    )
    content, checks = create("xlsx", plan, ())
    assert checks["formulas"] == 3
    _, counts = stats_of(plan)
    assert counts == (0, 0, 0, 0)


def test_the_count_is_total_against_the_written_workbook():
    """Every "=" cell the workbook stores as text is named, and no formula cell is."""
    from src.infrastructure.office_create_worker import formula_text_cells

    texts = INCOMPLETE_TEXT + REFUSED_TEXT + INVALID_TEXT
    texts += ["=SUM(A1:A2)", "=SUM(A1,)", "=-A1%", '="a"&"b"', "=PI()", "Nhãn"]
    rows = [[1, 2]] + [[text] for text in texts]
    rows.append([{"formula": "=A1+"}, {"formula": "=1 2"}])
    rows.append([{"formula": "=SUM(A1:A2)"}, {"formula": "=SUM()"}])
    plan = validate_plan(
        "xlsx",
        {"title": "t", "sheets": [{"name": "Sheet1", "header": False, "rows": rows}]},
    )
    content, checks = create("xlsx", plan, ())
    sheet = load_workbook(io.BytesIO(content))["Sheet1"]
    stored_as_text = [
        cell.coordinate
        for row in sheet.iter_rows()
        for cell in row
        if cell.data_type == "s"
        and isinstance(cell.value, str)
        and cell.value.startswith("=")
    ]
    found = formula_text_cells(plan)
    assert [reference for reference, _ in found] == stored_as_text
    # Five formulas and one plain label are not counted; three explicit failures are.
    assert len(found) == len(texts) - 6 + 3
    assert checks["formulas"] == 5 + 1
    lines, counts = stats_of(plan)
    assert counts[0] == len(found) == sum(counts[1:])


def test_explicit_slot_failures_get_a_reason_and_refused_functions_still_fail_closed():
    """Round 3 counts plus audit r13 finding 2: harmless refusals are text, denied ones refuse."""
    from src.application.services.office_plan_contract import OfficePlanError

    plan = workbook(["=A1+", "=1 2", "=TODAY(1)", "=SUM()"])
    lines, counts = stats_of(plan)
    assert counts == (4, 2, 0, 2)
    assert lines[-1] == note(
        [
            ("A2", "chưa hoàn chỉnh"),
            ("B2", "sai cú pháp"),
            ("C2", "sai cú pháp"),
            ("D2", "chưa hoàn chỉnh"),
        ],
        "2 chưa hoàn chỉnh, 2 sai cú pháp",
    )
    # Audit r13 finding 2: a harmless refusal in the explicit slot (unlisted function,
    # top-level comma, unbalanced parenthesis) becomes counted text, never a formula.
    harmless = workbook(["=FOO(A1)", "=A1,B1", "=SUM(A1))", "=SUM(A1"])
    cells = harmless["sheets"][0]["rows"][1]
    assert [cell["formula"] for cell in cells] == [None] * 4
    assert [cell["value"] for cell in cells] == [
        "=FOO(A1)",
        "=A1,B1",
        "=SUM(A1))",
        "=SUM(A1",
    ]
    content, checks = create("xlsx", harmless, ())
    assert checks["formulas"] == 0
    stored = load_workbook(io.BytesIO(content))["Sheet1"]
    assert [stored.cell(2, column).data_type for column in range(1, 5)] == ["s"] * 4
    lines, counts = stats_of(harmless)
    assert counts == (4, 1, 1, 2)
    assert lines[-1] == note(
        [
            ("A2", "hàm không được phép"),
            ("B2", "sai cú pháp"),
            ("C2", "sai cú pháp"),
            ("D2", "chưa hoàn chỉnh"),
        ],
        "1 chưa hoàn chỉnh, 1 hàm không được phép, 2 sai cú pháp",
    )
    # Denied functions, external workbooks and DDE in the explicit slot still refuse.
    for formula in (
        '=HYPERLINK("x")',
        '=WEBSERVICE("http://example.com")',
        "=INDIRECT(A1)",
        '=CUBEVALUE("x")',
        "=SUM([Book.xlsx]Sheet1!A1)",
        "=cmd|'/c calc'!A1",
    ):
        with pytest.raises(OfficePlanError):
            workbook([formula])


def test_the_text_cell_list_is_bounded():
    rows = [[f"=A{number}+" for number in range(1, 9)] for _ in range(3)]
    rows.append(["=FOO(A1)", "=A1,B1"])
    plan = validate_plan(
        "xlsx",
        {
            "title": "Nhiều ô",
            "sheets": [{"name": "Sheet1", "header": False, "rows": rows}],
        },
    )
    lines, counts = stats_of(plan)
    assert counts == (26, 24, 1, 1)
    text = lines[-1]
    assert text.startswith('Lưu ý: 26 ô bắt đầu bằng "="')
    shown = document_tools.TEXT_FORMULA_CELLS_SHOWN
    assert text.count(" (chưa hoàn chỉnh)") == shown
    assert f"và {26 - shown} ô khác." in text
    assert "A1 (chưa hoàn chỉnh), B1 (chưa hoàn chỉnh)" in text
    assert "H3" not in text and "A4" not in text
    # Cells past the bound are still in the per-reason totals.
    assert (
        "Theo loại: 24 chưa hoàn chỉnh, 1 hàm không được phép, 1 sai cú pháp." in text
    )


def test_references_name_the_sheet_when_the_workbook_has_several():
    other = {"name": "Thu chi", "header": False, "rows": [[{"formula": "=SUM()"}]]}
    plan = value_workbook(["=A1+", "=FOO(A1)"], extra_sheet=other)
    lines, counts = stats_of(plan)
    assert counts == (3, 2, 1, 0)
    assert (
        "Sheet1!A2 (chưa hoàn chỉnh), Sheet1!B2 (hàm không được phép), "
        "'Thu chi'!A1 (chưa hoàn chỉnh)." in lines[-1]
    )


@pytest.mark.parametrize(
    "name",
    [
        "Q1",
        "A1",
        "ab12",
        "XFD9",
        "R1C1",
        "rc",
        "R",
        "C",
        "C3",
        "R2C",
        "RC7",
        "TRUE",
        "False",
    ],
)
def test_sheet_names_that_read_as_a_cell_are_quoted(name):
    """Excel quotes these plain-looking names, so the note must not show Q1!B7."""
    assert sheet_prefix(name) == f"'{name}'!"
    other = {"name": "Khác", "header": False, "rows": [[1]]}
    plan = value_workbook(["=SUM(A1"], name=name, extra_sheet=other)
    assert formula_text_cells(plan) == [(f"'{name}'!A2", "incomplete")]
    lines, counts = stats_of(plan)
    assert counts == (1, 1, 0, 0)
    assert f"'{name}'!A2 (chưa hoàn chỉnh)" in lines[-1]


@pytest.mark.parametrize(
    "name, prefix",
    [
        ("Sheet1", "Sheet1!"),
        ("ABCD1", "ABCD1!"),
        ("Q1x", "Q1x!"),
        ("_A1", "_A1!"),
        ("Data.2", "Data.2!"),
        ("RCX", "RCX!"),
        ("Truest", "Truest!"),
        ("Thu chi", "'Thu chi'!"),
        ("1Q", "'1Q'!"),
        ("Tổng", "'Tổng'!"),
        ("O'Brien", "'O''Brien'!"),
    ],
)
def test_sheet_prefix_quotes_only_when_excel_needs_it(name, prefix):
    assert sheet_prefix(name) == prefix


def test_every_category_in_one_sheet_is_counted_together():
    plan = validate_plan(
        "xlsx",
        {
            "title": "t",
            "sheets": [
                {
                    "name": "S",
                    "header": False,
                    "rows": [
                        [1, 2],
                        ["=SUM(A1", "=IF(A1>0,B1"],
                        ["=ROUND(A1;2", "=A1+"],
                        ["=A1,B1", "=1,5"],
                        ["=FOO(A1)", "=SUM(A1))"],
                    ],
                }
            ],
        },
    )
    lines, counts = stats_of(plan)
    assert counts == (8, 4, 1, 3)
    assert lines[-1] == note(
        [
            ("A2", "chưa hoàn chỉnh"),
            ("B2", "chưa hoàn chỉnh"),
            ("A3", "chưa hoàn chỉnh"),
            ("B3", "chưa hoàn chỉnh"),
            ("A4", "sai cú pháp"),
            ("B4", "sai cú pháp"),
            ("A5", "hàm không được phép"),
            ("B5", "sai cú pháp"),
        ],
        "4 chưa hoàn chỉnh, 1 hàm không được phép, 3 sai cú pháp",
    )


def test_reason_labels_cover_every_worker_reason():
    from src.infrastructure.office_create_worker import FORMULA_TEXT_REASONS

    assert tuple(document_tools.TEXT_FORMULA_REASONS) == FORMULA_TEXT_REASONS
    assert set(document_tools.text_formula_counts([])) == set(FORMULA_TEXT_REASONS)
