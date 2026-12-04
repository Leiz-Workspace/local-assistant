"""Explicit formula slot: valid Excel with empty optional arguments stays a formula (round 3)."""

import io

import pytest
from openpyxl import load_workbook

from apps.harness import document_tools
from src.application.services.office_plan_contract import validate_plan
from src.infrastructure.office_create_worker import complete_formula, create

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
    """The value slot keeps the strict grammar, so a label such as '=SUM(A1,)' stays text."""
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


def test_value_slot_label_with_an_empty_argument_stays_text():
    plan = validate_plan(
        "xlsx",
        {
            "title": "Nhãn",
            "sheets": [{"name": "Sheet1", "header": False, "rows": [["=SUM(A1,)"]]}],
        },
    )
    content, checks = create("xlsx", plan, ())
    assert checks["formulas"] == 0
    sheet = load_workbook(io.BytesIO(content))["Sheet1"]
    assert sheet["A1"].data_type == "s" and sheet["A1"].value == "=SUM(A1,)"
