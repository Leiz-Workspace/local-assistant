"""Sheets and columns of a planned workbook get names people can read (ADR-233)."""

import pytest

from src.application.services.office_plan_contract import validate_plan
from src.application.services.sheet_names import with_readable_names

REQUEST = "excel lịch chạy bộ 8 tuần, khoảng cách tuần đầu 10 km"


def plan(name, header="Khoảng_cách_km", title="Lịch chạy bộ 8 tuần", **more):
    rows = [["Tuần", header], [1, 10], [2, {"formula": f"=[@{header}]*1"}]]
    return {"title": title, "sheets": [{"name": name, "rows": rows, **more}]}


def test_joined_names_become_words_with_accents():
    fixed = with_readable_names(plan("LichChayBo"), REQUEST)
    (sheet,) = fixed["sheets"]
    assert sheet["name"] == "Lịch chạy bộ"
    assert sheet["rows"][0][1] == "Khoảng cách km"
    assert sheet["rows"][2][1] == {"formula": "=[@Khoảng cách km]*1"}


def test_formulas_and_charts_follow_the_new_name():
    chart = {"type": "column", "data": "Lich_Chay_Bo!B1:B3"}
    chart["anchor"] = "Lich_Chay_Bo!D1"
    made = plan("Lich_Chay_Bo", header="Số km", charts=[chart])
    made["sheets"].append(
        {"name": "Tổng", "rows": [["Tổng"], [{"formula": "=SUM(Lich_Chay_Bo!B2:B3)"}]]}
    )
    fixed = with_readable_names(made, REQUEST)
    assert fixed["sheets"][1]["rows"][1][0]["formula"] == "=SUM('Lịch chạy bộ'!B2:B3)"
    assert fixed["sheets"][0]["charts"][0]["data"] == "'Lịch chạy bộ'!B1:B3"
    assert fixed["sheets"][0]["charts"][0]["anchor"] == "'Lịch chạy bộ'!D1"
    assert validate_plan("xlsx", fixed)


def test_a_name_nobody_can_place_takes_the_title():
    fixed = with_readable_names(plan("Doanh_Sau", header="Số km"), REQUEST)
    assert fixed["sheets"][0]["name"] == "Lịch chạy bộ 8 tuần"


@pytest.mark.parametrize(
    "request_text", ["lam excel lich chay bo", "excel cột ma_hang, tên", "make a plan"]
)
def test_what_the_user_types_that_way_stays(request_text):
    made = plan("Lich_Chay_Bo")
    assert with_readable_names(made, request_text) is made


def test_good_names_are_left_alone():
    made = plan("KPI", header="Số km")
    assert with_readable_names(made, REQUEST) == made


def test_the_second_chart_at_one_cell_moves():
    chart = {"type": "column", "data": "B1:B3", "anchor": "D1"}
    made = plan("KPI", header="Số km", charts=[chart, dict(chart, type="line")])
    first, second = validate_plan("xlsx", made)["sheets"][0]["charts"]
    assert first["anchor"] == "D1" and second["anchor"] not in ("D1", None)


def test_a_file_name_for_a_title_gives_way_to_the_request():
    said = "làm excel doanh số 6 tháng cuối năm: 120, 135"
    made = plan("Doanh_Sau", header="Số km", title="Doanh_Sau_6_Thang_Nam_2026.xlsx")
    assert (
        with_readable_names(made, said)["sheets"][0]["name"]
        == "Doanh số 6 tháng cuối năm"
    )
