"""A calculation from single figures is written by the host (ADR-233)."""

import copy

import pytest

from apps.harness import figure_files
from src.application.services import figure_sheet, plan_formulas
from src.application.services.office_plan_contract import validate_plan


def figure(name, value, unit="đồng"):
    return dict(name=name, value=value, unit=unit)


def step(name, formula, unit="đồng"):
    return dict(name=name, unit=unit, formula=formula)


PLAN = dict(
    fits=True,
    language="vi",
    title="Nuôi gà",
    given=[
        figure("Số gà", 500, "con"),
        figure("Tỷ lệ chết", 3, "%"),
        figure("Cân nặng một con", 2, "kg"),
        figure("Giá bán một kg", 90000),
    ],
    steps=[
        step("Số gà bán được", "[Số gà] * (100 - [Tỷ lệ chết]) / 100", "con"),
        step(
            "Tiền bán gà",
            "[Số gà bán được] * [Cân nặng một con] * [Giá bán một kg]",
        ),
    ],
)
HELD = {500.0, 3.0, 2.0, 90000.0}


def test_every_figure_has_a_cell_and_every_step_reads_them():
    assert figure_sheet.faults(PLAN, HELD, {90000.0, 3.0}) == []
    made = figure_sheet.workbook(PLAN)
    rows = made["sheets"][0]["rows"]
    assert rows[2][1] == {"value": 3, "number_format": "#,##0"}
    assert rows[5][1]["formula"] == "=B2 * (100 - B3) / 100"
    assert rows[5][3]["value"] == "Số gà × (100 − Tỷ lệ chết) ÷ 100"
    assert rows[6][1]["formula"] == "=B6 * B4 * B5"
    assert validate_plan("xlsx", made)
    assert figure_sheet.told(PLAN) == [
        "Số gà bán được: 485 con",
        "Tiền bán gà: 87.300.000 đồng",
    ]


@pytest.mark.parametrize(
    "change, said",
    [
        (lambda p: p["given"][0].update(value=600), "never gave 600"),
        (lambda p: p["given"].pop(1), "cannot be read"),
        (lambda p: p["steps"][1].update(formula="[Số gà] * 2.5"), "instead of a name"),
        (lambda p: p["steps"][1].update(formula="SUM([Số gà])"), "cannot be read"),
        (lambda p: p["steps"][1].update(formula="[Số gà] / 0"), "cannot be read"),
        (lambda p: p["steps"].pop(1), "no step uses"),
        (lambda p: p["steps"][1].update(name="Số gà"), "used twice"),
        (lambda p: p["steps"].clear(), "no steps"),
    ],
)
def test_a_wrong_calculation_is_sent_back(change, said):
    plan = copy.deepcopy(PLAN)
    change(plan)
    assert any(said in fault for fault in figure_sheet.faults(plan, HELD, set()))


def test_a_figure_left_out_is_named():
    assert "the figure 50000 is missing" in figure_sheet.faults(PLAN, HELD, {50000.0})


def test_figures_typed_as_text_become_numbers_where_a_formula_reads_them():
    rows = [["Mã", "Cám (kg)", "Tổng"], ["12", "0,1", {"formula": "=[@Cám (kg)]*90"}]]
    plan = {"title": "A", "sheets": [{"name": "A", "rows": rows}]}
    fixed = plan_formulas.with_typed_numbers(plan)["sheets"][0]["rows"][1]
    assert fixed[:2] == ["12", 0.1]
    rows[1][2] = "ghi chú"
    assert plan_formulas.with_typed_numbers(plan) is plan


def test_formulas_on_ids_become_formulas_on_names():
    plan = copy.deepcopy(PLAN)
    for part, letter in (("given", "g"), ("steps", "s")):
        for number, one in enumerate(plan[part], 1):
            one["id"] = f"{letter}{number}"
    plan["given"][0]["name"] = "số_gà"
    plan["steps"][0]["formula"] = "g1 * (100 - g2) / 100"
    plan["steps"][1]["formula"] = "s1 * g3 * g4"
    made = figure_sheet.tidy(plan)
    assert [one["formula"] for one in made["steps"]] == [
        one["formula"] for one in PLAN["steps"]
    ]
    assert made["given"][0]["name"] == "Số gà"
    plan["steps"][0]["formula"] = "g1 * (1 - g2)"
    wrong = figure_sheet.faults(figure_sheet.tidy(plan), HELD, set())
    assert any("dividing it by 100" in one for one in wrong)
    plan["steps"][0]["formula"] = "g1 * g9"
    wrong = figure_sheet.faults(figure_sheet.tidy(plan), HELD, set())
    assert any("cannot be read" in one for one in wrong)


def test_a_cost_list_that_drops_the_figures_is_not_kept():
    said = "tính tiền xăng 640 km, xe ăn 7,5 lít trên 100 km, xăng 21 nghìn một lít"
    row = [{"value": "Tiền xăng"}, {"value": None}, {"value": 21000}]
    plan = {"sheets": [{"rows": [row]}]}
    assert figure_files.leaves_out(plan, said)
    row[1] = {"formula": "=640*7.5/100"}
    assert not figure_files.leaves_out(plan, said)


def test_an_amount_with_a_comma_is_one_figure():
    held, asked = figure_files.figures_said("phân bón 1,1 triệu, 0,5 kg, hao hụt 8%")
    assert asked == {1100000.0, 0.5, 8.0} and asked <= held
