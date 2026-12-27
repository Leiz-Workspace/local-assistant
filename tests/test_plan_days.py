"""The days and shifts of a table are counted by the host (ADR-233)."""

from datetime import date

import pytest

from src.application.services.plan_days import (
    day_faults,
    days_asked,
    with_right_day_cells,
    without_wrong_totals,
)

TODAY = date(2026, 12, 27)


def table(rows, header=("Thứ", "Ngày", "Việc")):
    return {"type": "table", "header": list(header), "rows": rows}


@pytest.mark.parametrize(
    ("row", "day"),
    [
        (["Chủ Nhật", "28/12/2026", "x"], "Thứ Hai"),
        (["thứ hai", "3/1", "x"], "chủ nhật"),
        (["Thứ Hai", "28/12", "x"], "Thứ Hai"),
        (["Buổi sáng", "28/12", "x"], "Buổi sáng"),
        (["Thứ Hai", "Tuần 1", "x"], "Thứ Hai"),
    ],
)
def test_weekday_follows_the_date_of_its_row(row, day):
    ((fixed),) = with_right_day_cells([table([row])], TODAY, True)
    assert fixed["rows"][0][0] == day


@pytest.mark.parametrize(
    ("request_text", "days"),
    [
        ("lịch trực từ 28/12 đến 3/1", 7),
        ("kế hoạch ôn thi trong 2 tuần", 14),
        ("lịch 5 ngày", 5),
        ("lịch trực", None),
        ("nghỉ 3 ngày trong 2 tuần", None),
    ],
)
def test_days_asked(request_text, days):
    assert days_asked(request_text, TODAY) == days


def test_missing_days_and_shifts_ask_for_a_second_plan():
    rows = [["Thứ Hai", "28/12", "x"], ["Thứ Ba", "29/12", "y"]]
    short = day_faults("Tạo lịch trực dạng bảng từ 28/12 đến 3/1", [table(rows)], TODAY)
    assert short and "7 days" in short[0]
    shifts = day_faults("Tạo bảng lịch trực chia 3 ca", [table(rows)], TODAY)
    assert shifts and "3 shifts" in shifts[0]
    columns = table(
        [["28/12", "", "", ""], ["29/12", "", "", ""]], ("Ngày", "Ca 1", "Ca 2", "Ca 3")
    )
    assert day_faults("Tạo bảng lịch trực chia 3 ca", [columns], TODAY) == []


def test_other_tables_have_no_day_faults():
    price = table([["1", "Bàn", "2"]], ("STT", "Tên", "Số lượng"))
    assert day_faults("Tạo bảng báo giá, giao trong 3 ngày", [price], TODAY) == []


def test_a_total_over_other_days_goes():
    text = (
        "Tổng số lần tưới trong tuần là 28 lần (14 ngày nhân với 2 lần). Tưới vừa đủ."
    )
    assert without_wrong_totals(text, 7) == "Tưới vừa đủ."
    assert without_wrong_totals(text, 14) == text
    assert without_wrong_totals("Nghỉ 2 ngày cuối tuần.", 7) == "Nghỉ 2 ngày cuối tuần."
