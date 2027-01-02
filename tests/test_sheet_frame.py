"""A table the model planned gets its name, a grid and grouped amounts (ADR-237)."""

from io import BytesIO

from openpyxl import load_workbook

from src.application.services.office_plan_contract import validate_plan
from src.application.services.plan_formulas import unused_amounts
from src.application.services.sheet_frame import (
    framed,
    moved,
    with_titles_in_place,
)
from src.infrastructure.office_create_worker import build_xlsx

ASKED = "bảng lương 3 người"


def built(plan):
    content = build_xlsx(validate_plan("xlsx", plan))
    content = content[0] if type(content) is tuple else content
    return load_workbook(BytesIO(content))


def salaries(**more):
    rows = [["Tên", "Lương cứng", "Hoa hồng"], ["Lan", 6000000, "=[@Lương cứng]*2%"]]
    rows.append(["Tổng cộng", "=SUM(B2:B2)", "=SUM(C2:C2)"])
    return {"title": "Bảng lương", "sheets": [{"name": "Lương", "rows": rows, **more}]}


def test_the_rows_move_down_with_their_formulas_and_charts():
    chart = {"type": "column", "data": "B1:B2", "categories": "A2:A2", "anchor": "E1"}
    page, offsets = framed(salaries(charts=[chart], freeze="A2"), ASKED)
    assert offsets == {"Lương": 2}
    sheet = page["sheets"][0]
    assert sheet["rows"][0] == ["BẢNG LƯƠNG"]
    assert sheet["charts"][0]["data"] == "B3:B4"
    assert sheet["charts"][0]["anchor"] == "E3"
    made = built(page)["Lương"]
    assert made["C4"].value == "=B4*2%" and made["B5"].value == "=SUM(B4:B4)"
    assert made["A3"].border.left.style and made.freeze_panes == "A4"
    # The long name on top widens no column, and a computed amount is grouped.
    assert "#,##0" in made["C4"].number_format


def test_names_beside_values_get_titles_and_lose_a_chart_nobody_asked_for():
    rows = [["Số gà", 500], ["Giá cám (đ/kg)", 12000], ["Tiền cám", "=B1*B2"]]
    chart = {"type": "column", "data": "B1:B3"}
    plan = {
        "title": "Nuôi gà",
        "sheets": [{"name": "Gà", "rows": rows, "charts": [chart]}],
    }
    page, offsets = framed(plan, "excel nuôi gà")
    assert offsets == {"Gà": 3} and not page["sheets"][0]["charts"]
    assert built(page)["Gà"]["B6"].value == "=B4*B5"
    assert framed(plan, "excel nuôi gà, vẽ biểu đồ")[0]["sheets"][0]["charts"]


def test_references_to_other_sheets_move_as_far_as_those_sheets():
    offsets = {"Lương": 2, "Dữ liệu": 3}
    text = "=SUM('Dữ liệu'!B2:$B$9)+Lương!A1+B2+LOG10(B3)&\"B2\"+Khác!B2"
    wanted = "=SUM('Dữ liệu'!B5:$B$12)+Lương!A3+B4+LOG10(B5)&\"B2\"+Khác!B2"
    assert moved(text, "Lương", offsets) == wanted


def test_a_formula_that_reads_its_own_place_keeps_the_sheet_as_it_was():
    plan = salaries()
    plan["sheets"][0]["rows"][1][2] = "=ROW()*2"
    assert framed(plan, ASKED) == (plan, {})


def test_an_amount_of_the_user_that_no_cell_holds_is_found():
    plan = validate_plan("xlsx", salaries())
    assert unused_amounts(plan, "lương 6 triệu, nghỉ một buổi trừ 50 nghìn") == [50000]
    assert unused_amounts(plan, "lương 6 triệu") == []


def test_the_name_of_the_file_is_no_title_of_a_column():
    """Live 2027-01-02: every title stood one column too far right."""
    rows = [["Monthly Rainfall 2027", "Month", "Rain"], ["Jan", 20], ["Feb", 35]]
    plan = dict(title="Monthly Rainfall 2027", sheets=[dict(name="Rain", rows=rows)])
    assert with_titles_in_place(plan)["sheets"][0]["rows"][0] == [
        "Month",
        "Rain",
    ]
    rows[1:] = [["Jan", 20, None], ["Feb", 35, None]]
    assert with_titles_in_place(plan) is plan
    plan["title"] = "Mưa"
    assert with_titles_in_place(plan) is plan
