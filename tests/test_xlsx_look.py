"""How a created workbook looks: titles, grid and columns wide enough (ADR-233)."""

import io

from openpyxl import load_workbook

from src.application.services.office_plan_contract import validate_plan
from src.infrastructure.office_create_worker import build_xlsx


def sheet_of(rows, **more):
    plan = {"title": "Bảng", "sheets": [{"name": "Bảng", "rows": rows, **more}]}
    data, _, _ = build_xlsx(validate_plan("xlsx", plan))
    return load_workbook(io.BytesIO(data)).active


ROWS = [["Tên", "Số khối", "Thuế 5%"], ["An", 250000, {"formula": "=B2*0.05"}]]


def test_titles_are_marked_when_the_plan_did_not_say_so():
    sheet = sheet_of(ROWS)
    assert sheet["A1"].font.bold and sheet["A1"].fill.fgColor.rgb != "00000000"
    assert sheet["B2"].border.left.style == "thin" and sheet.freeze_panes == "A2"


def test_a_narrow_width_of_the_plan_does_not_hide_a_result():
    """2026-12-27: the tax column of a water bill showed "###"."""
    sheet = sheet_of(ROWS, column_widths=[5, 5, 5])
    assert sheet.column_dimensions["C"].width >= 16
    assert sheet.column_dimensions["B"].width >= 9


def test_large_numbers_are_grouped_and_a_year_is_not():
    sheet = sheet_of([["Năm", "Tiền"], [2026, 250000]])
    assert sheet["A2"].number_format == "General"
    assert sheet["B2"].number_format == "#,##0"


def test_a_list_of_labels_and_values_gets_no_titles():
    sheet = sheet_of([["Số tiền gửi", 100000000], ["Kỳ hạn", 12]])
    assert not sheet["A1"].font.bold and sheet["A1"].border.left.style is None


def test_a_column_of_dong_is_grouped_whatever_plain_format_the_plan_chose():
    """2026-12-27: a table of fees showed "5000000.00"."""
    plain = {"number_format": "0.00"}
    sheet = sheet_of(
        [
            ["STT", "Học phí (VNĐ)", "Còn nợ (VNĐ)", "Giá (triệu/lượng)", "Tỷ lệ thuế"],
            [
                {"value": 1, "number_format": "0"},
                {"value": 5000000, **plain},
                {"formula": "=B2-500000", **plain},
                {"value": 131.5, **plain},
                {"value": 0.05, "number_format": "0%"},
            ],
        ]
    )
    shown = [sheet.cell(2, column).number_format for column in range(1, 6)]
    assert shown == ["0", "#,##0", "#,##0", "0.00", "0%"]
    sheet = sheet_of([["Tên", "Đơn giá (đ)"], ["A", {"value": 1250.5, **plain}]])
    assert sheet["B2"].number_format == "#,##0.00"


def test_a_table_of_settings_keeps_its_rates_and_years():
    sheet = sheet_of(
        [["Thông số", "Giá trị"], ["Lãi suất tháng", 0.008], ["Năm bắt đầu", 2027]]
    )
    assert [sheet[cell].number_format for cell in ("B2", "B3")] == ["General"] * 2
    sheet = sheet_of([["Món", "Giá (đ)"], ["Hệ số", 0.5], ["Bún", 45000]])
    assert [sheet[cell].number_format for cell in ("B2", "B3")] == [
        "General",
        "#,##0.00",
    ]
