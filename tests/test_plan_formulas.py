"""Workbook formulas mended from the shape of their table (ADR-233)."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import document_tools
from apps.harness.chat_tools import ToolCall
from src.application.services import plan_formulas, plan_review
from src.application.services.office_plan_contract import validate_plan
from src.application.services.plan_formulas import (
    mended_formulas,
    only_a_name_is_wrong,
    with_counted_totals,
)
from tests.test_planner_read_data import NOW


def book(*rows, header=True, **more):
    sheet = {"name": "Bảng", "header": header, "rows": [list(row) for row in rows]}
    return {"title": "Bảng tính", "sheets": [{**sheet, **more}]}


def formula(decoded, row, column):
    return mended_formulas(decoded)["sheets"][0]["rows"][row][column]["formula"]


def test_a_name_of_a_row_means_the_cell_beside_it():
    """2026-12-27: interest on 100 million was kept as text and showed no number."""
    plan = book(
        ["Số tiền gửi (VND)", 100000000],
        ["Kỳ hạn (tháng)", 12],
        ["Lãi suất (%/năm)", 5.4],
        [
            "Lãi (VND)",
            "=ROUND([@Số tiền gửi (VND)] * [@Lãi suất (%/năm)] / 100 * [@Kỳ hạn (tháng)] / 12, 0)",
        ],
        ["Tổng", "=[@Số tiền gửi (VND)] + [@Lãi (VND)]"],
        header=False,
    )
    assert formula(plan, 3, 1) == "=ROUND(B1 * B3 / 100 * B2 / 12, 0)"
    assert formula(plan, 4, 1) == "=B1 + B4"
    cells = validate_plan("xlsx", mended_formulas(plan))["sheets"][0]["rows"]
    assert all(plan_review.formula_of(cells[row][1]) for row in (3, 4))


def test_a_name_of_a_column_is_found_under_a_title_line():
    plan = book(
        ["DỰ TOÁN"],
        ["Món", "Đơn giá", "Số suất", "Thành tiền"],
        ["Gỏi", 250000, 20, "=[@Đơn giá]*[@Số suất]"],
    )
    assert formula(plan, 2, 3) == "=B3*C3"


def test_a_name_that_is_unclear_is_left_alone():
    plan = book(["A", "Giá", "Giá", "B"], ["x", 1, 2, {"formula": "=[@Giá]*2"}])
    assert formula(plan, 1, 3) == "=[@Giá]*2"


@pytest.mark.parametrize(
    "net,expected",
    [
        ("=B2-C2-E2", "=B2-E2"),
        ("=B2-E2", "=B2-E2"),
        ("=B2+C2-E2", "=B2+C2-E2"),
        ("=B2-C2-D2", "=B2-C2-D2"),
        ("=ROUND(B2-C2-E2, 0)", "=ROUND(B2-C2-E2, 0)"),
    ],
)
@pytest.mark.parametrize("total", ["=C2+D2", "=SUM(C2:D2)"])
def test_a_deduction_is_not_taken_twice(net, expected, total):
    """2026-12-27: a pay sheet subtracted the insurance and then the total that holds it."""
    plan = book(
        ["Tên", "Thu nhập", "BHXH", "BHYT", "Tổng khấu trừ", "Thực lĩnh"],
        ["An", 100, "=B2*0.08", "=B2*0.015", total, {"formula": net}],
    )
    assert formula(plan, 1, 5) == expected


def test_the_unit_is_not_multiplied_behind_value():
    plan = book(
        ["Hạng mục", "Đơn vị tính", "Đơn giá", "Tổng số lượng", "Thành tiền"],
        ["Thực đơn", "Bàn", 5000000, 2, "=IFERROR(VALUE(B2)*VALUE(D2),0)"],
    )
    checked = validate_plan("xlsx", plan)
    faults = plan_review.formula_faults(checked)
    assert [(fault.cell, fault.why) for fault in faults] == [("E2", "text")]
    mended = plan_review.mend_products(plan, checked, faults)
    assert mended["sheets"][0]["rows"][1][4]["formula"] == "=C2*D2"


@pytest.mark.asyncio
async def test_a_chart_that_cannot_be_drawn_does_not_cost_the_file(monkeypatch):
    chart = {"type": "column", "data": "B2:Z90"}
    decoded = book(["Tên", "Lãi"], ["An", 5.4], ["Bình", 6], charts=[chart])

    class Planner:
        async def plan(self, messages, **_):
            return json.dumps(decoded), {}

    monkeypatch.setattr(document_tools, "planner", lambda tools: Planner())
    call = ToolCall("xlsx", "Bảng lãi", messages=(), owner_text="Bảng lãi có biểu đồ")
    tools = SimpleNamespace(clock=lambda: NOW)
    _, plan = await document_tools.write_plan(tools, uuid4(), call, "xlsx", [])
    assert plan["sheets"][0]["charts"] == [] and len(plan["sheets"][0]["rows"]) == 3


def test_a_typed_total_becomes_a_sum():
    """2026-12-27: costs of 16.500.000 đ stood over a typed total of 17.000.000 đ."""
    plan = book(
        ["Mục", "Số lượng", "Tổng"],
        ["Vé", 4, 8000000],
        ["Phòng", 3, "=B3*800000"],
        ["TỔNG CHI PHÍ", None, 17000000],
    )
    rows = with_counted_totals(plan)["sheets"][0]["rows"]
    assert rows[3][2] == {"formula": "=SUM(C2:C3)"}
    assert rows[1:3] == plan["sheets"][0]["rows"][1:3]
    assert plan["sheets"][0]["rows"][3][2] == 17000000


@pytest.mark.parametrize(
    "rows",
    [
        [["Chức vụ", "Tuổi"], ["An", 40], ["Bình", 41], ["Tổng giám đốc", 50]],
        [["Mục", "Tiền"], ["Vé", 5], ["Tổng cộng", 9]],
        [["Tổng chi phí", 17000000], ["Số người", 4], ["Mỗi người", 4250000]],
    ],
)
def test_other_typed_numbers_are_kept(rows):
    assert with_counted_totals(book(*rows)) == book(*rows)


def test_a_mean_over_a_name_and_a_row_below_the_table_are_faults():
    plan = book(
        ["STT", "Tên", "Toán", "Văn", "Anh", "ĐTB", "Thưởng"],
        [1, "An", 9.5, 8, 7.5, "=AVERAGE(B2:D2)", "=C9*2"],
    )
    faults = plan_review.formula_faults(validate_plan("xlsx", plan))
    assert [(fault.cell, fault.why) for fault in faults] == [
        ("F2", "text"),
        ("G2", "outside"),
    ]
    plan["sheets"][0]["rows"][1][5:] = ["=AVERAGE(C2:E2)", "=C2*2"]
    assert plan_review.formula_faults(validate_plan("xlsx", plan)) == []


def test_the_planner_is_told_to_name_columns_from_the_start():
    """Told only after a refusal, it counted columns and missed the one with the row number."""
    assert "[@Header]" in document_tools.INSTRUCTIONS["xlsx"]


@pytest.mark.parametrize(
    "written,right",
    [
        ("=[@Đơn giá]*[@Số lượng]*(1-[@Giảm giá]/100)", "=B2*C2*(1-D2/100)"),
        ("=Table1[@Đơn giá]*2", "=B2*2"),
        ("=[@[Giảm giá (%)]]*2", "=D2*2"),
        ('=IF([@Đơn giá]>0,"[@Đơn giá]","")', '=IF(B2>0,"[@Đơn giá]","")'),
        ("=[1]Sheet1!A1", "=[1]Sheet1!A1"),
        ("=[@Không có]*2", "=[@Không có]*2"),
    ],
)
def test_a_column_name_may_lack_its_unit(written, right):
    plan = book(
        ["Mặt hàng", "Đơn giá", "Số lượng", "Giảm giá (%)", "Thành tiền"],
        ["Bút", 5000, 50, 10, {"formula": written}],
    )
    assert formula(plan, 1, 4) == right


@pytest.mark.parametrize("name", ["[@Thành tiền]", "[Thành tiền]", "Bang[Thành tiền]"])
def test_a_column_name_in_a_total_row_means_the_column(name):
    plan = book(
        ["Mặt hàng", "Thành tiền"],
        ["Bút", 5000],
        ["Vở", 7000],
        ["Tổng doanh thu", {"formula": f"=SUM({name})"}],
    )
    assert formula(plan, 3, 1) == "=SUM(B2:B3)"


@pytest.mark.parametrize(
    "cell,right",
    [
        ({"formula": "B2*2", "bold": True}, {"formula": "=B2*2", "bold": True}),
        ({"formula": 5400000}, {"value": 5400000}),
        ({"formula": "5400000"}, {"value": 5400000.0}),
        ({"formula": ""}, {"value": None}),
    ],
)
def test_a_formula_slot_is_put_in_order(cell, right):
    plan = book(["Tên", "Số", "Kết quả"], ["An", 5, cell])
    assert mended_formulas(plan)["sheets"][0]["rows"][1][2] == right


@pytest.mark.asyncio
async def test_a_formula_broken_twice_does_not_cost_the_file(monkeypatch):
    """2026-12-27: two of six workbooks were lost to one name the host could not place."""
    decoded = book(["Tên", "Lãi", "Cộng"], ["An", 5.4, "=B2*2"], ["Bình", 6, None])
    decoded["sheets"][0]["rows"][2][2] = {"formula": "=[@Không có]*2", "bold": True}
    asked = []

    class Planner:
        async def plan(self, messages, **_):
            asked.append(messages)
            return json.dumps(decoded), {}

    monkeypatch.setattr(document_tools, "planner", lambda tools: Planner())
    call = ToolCall("xlsx", "Bảng lãi", messages=(), owner_text="Bảng lãi")
    tools = SimpleNamespace(clock=lambda: NOW)
    decoded, plan = await document_tools.write_plan(tools, uuid4(), call, "xlsx", [])
    rows = plan["sheets"][0]["rows"]
    assert len(asked) == 2 and rows[2][2]["value"] == "Chưa tính được"
    assert rows[1][2]["formula"] == "=B2*2" or rows[1][2]["value"] == "=B2*2"
    lines = document_tools.workbook_lines(call, plan)
    assert any("Chưa tính được" in line and "Bảng!C3" in line for line in lines)


@pytest.mark.parametrize(
    "formula",
    [
        "=[1]Sheet1!A1",
        '=WEBSERVICE("http://x")',
        "=cmd|'/c calc'!A1",
        "=[@Tên]&[b.xlsx]S!A1",
    ],
)
def test_only_a_wrong_name_is_forgiven(formula):
    assert not only_a_name_is_wrong(formula, ["Bảng"])


QUARTERS = ["Chi nhánh", "Q1", "Q2", "Q3", "Q4", "Tổng"]


@pytest.mark.parametrize("written", ["=SUM([@Q1]:[@Q4])", "=SUM(Q1:Q4)", "=SUM(B2:E2)"])
def test_a_column_titled_like_a_cell_is_the_column(written):
    plan = book(QUARTERS, ["A", 100, 120, 130, 150, {"formula": written}])
    assert formula(plan, 1, 5) == "=SUM(B2:E2)"


def test_a_total_reads_its_own_column():
    plan = book(
        QUARTERS[:4],
        ["A", 100, 120, 130],
        ["B", 80, 90, 95],
        ["Tổng", *({"formula": f"=SUM({c}2:{c}3)"} for c in "ABC")],
        ["Cao nhất", {"formula": "=MAX(C2:C3)"}, None, None],
    )
    assert [formula(plan, 3, place) for place in (1, 2, 3)] == [
        "=SUM(B2:B3)",
        "=SUM(C2:C3)",
        "=SUM(D2:D3)",
    ]
    assert formula(plan, 4, 1) == "=MAX(C2:C3)"


def test_a_default_sheet_name_and_a_blank_neighbour_are_found():
    plan = book(
        ["Mục", "Tiền", "Ghi chú"],
        ["Vé", 16],
        ["Tổng chi phí", {"formula": "=SUM(B2:B2)"}],
        ["Mỗi người", {"formula": "=C3/4"}],
    )
    plan["sheets"].append(
        {"name": "Tóm tắt", "rows": [["Tổng", {"formula": "=Sheet1!C3"}]]}
    )
    mended = mended_formulas(plan)["sheets"]
    assert mended[0]["rows"][3][1]["formula"] == "=B3/4"
    assert mended[1]["rows"][0][1]["formula"] == "='Bảng'!B3"


def test_crossed_brackets_and_a_table_further_up():
    plan = book(
        ["Giá", "Giảm giá (%)", "Tiền"],
        [100, 10, {"formula": "=[@[Giá]]*(1-[@[Giảm giá (%]])/100)"}],
        ["Kết quả", "Sau thuế", "Ghi chú"],
        [None, {"formula": "=[@Tiền]*2"}, None],
    )
    assert formula(plan, 1, 2) == "=A2*(1-B2/100)"
    assert formula(plan, 3, 1) == "=C2*2"


def test_a_right_formula_and_an_empty_form_stay_as_they_are():
    plan = book(
        ["Khoản", "Số tiền", "Ghi chú"],
        ["Điện", None, None],
        ["Nước", None, None],
        ["Tổng cộng", {"formula": "=SUM(B2:B3)"}, None],
        ["Mỗi người", {"formula": "=B2/4"}, None],
    )
    assert mended_formulas(plan) == plan


def test_a_row_with_a_cell_left_out_is_not_guessed():
    """2026-12-27: 12 months stood under "Số tiền gửi"; a guess would have shown a wrong sum."""
    plan = book(
        ["Thông tin", "Số tiền gửi", "Kỳ hạn"],
        [100000000, 12],
        ["Kết quả", "Tiền lãi", "Ghi chú"],
        [None, {"value": "=[@Số tiền gửi]*2"}, None],
    )
    assert mended_formulas(plan) == plan
    call = ToolCall("xlsx", "Tính lãi", messages=(), owner_text="Tính lãi")
    checked = validate_plan("xlsx", plan)
    note, faults = document_tools.plan_faults(call, "xlsx", plan, checked)
    # The short row and the name that would have read it.
    assert faults == 2 and "Bảng!B4" in note and "Bảng!2" in note


def test_a_column_named_twice_is_the_whole_column():
    """2026-12-27: "SUM([@Vật liệu]:[@Vật liệu])" was refused twice and the file was lost."""
    plan = book(
        ["Mô tả", "Vật liệu (VNĐ)", "Nhân công (VNĐ)", "Phát sinh"],
        ["Bê tông", None, None, None],
        ["Gạch", None, None, None],
        ["Tổng chi phí", "=SUM([@Vật liệu (VNĐ)]:[@Vật liệu (VNĐ)])", None, None],
        ["Phát sinh 10%", None, None, "=[@Tổng chi phí]*0.1"],
    )
    assert formula(plan, 3, 1) == "=SUM(B2:B3)"
    assert formula(plan, 4, 3) == "=B4*0.1"


def workbook_faults(plan):
    call = ToolCall("xlsx", "Bảng", messages=(), owner_text="Lập bảng")
    checked = validate_plan("xlsx", plan)
    note, count = document_tools.plan_faults(call, "xlsx", plan, checked)
    return note, count, " ".join(document_tools.workbook_lines(call, checked))


def test_numbers_under_the_wrong_titles_are_a_fault():
    plan = book(["Thông tin", "Số tiền gửi", "Kỳ hạn"], [100000000, 12])
    note, count, lines = workbook_faults(plan)
    assert count == 1 and "Bảng!2" in note and "sai cột" in lines
    plan = book(["Thông tin", "Số tiền gửi", "Kỳ hạn"], [None, 100000000, 12])
    assert workbook_faults(plan) == ("", 0, "")
    plan = book(["STT", "Giá", "Ghi chú"], [1, 5000], [2, 6000])
    assert workbook_faults(plan) == ("", 0, "")


def test_an_empty_result_column_is_a_fault():
    """2026-12-27: the answer said the formulas were there; the columns held nothing."""
    titles = ["Tháng", "Doanh thu", "Chi phí", "Lợi nhuận"]
    plan = book(titles, *([f"Tháng {n}", None, None, None] for n in (1, 2)))
    note, count, lines = workbook_faults(plan)
    assert count == 1 and "Lợi nhuận" in note and "chưa có công thức" in lines
    rows = [[f"Tháng {n}", None, None, f"=B{n + 1}-C{n + 1}"] for n in (1, 2)]
    plan = book(titles, *rows)
    note, _, lines = workbook_faults(plan)
    assert (
        "hold a result and are empty" not in note and "chưa có công thức" not in lines
    )


@pytest.mark.parametrize(
    "title,written,right",
    [
        ("Tỷ trọng (%)", "=D2/SUM(B2:B3)*100", "=D2/SUM(D2:D3)*100"),
        ("Tỷ trọng (%)", "=D2/SUM(D2:D3)*100", "=D2/SUM(D2:D3)*100"),
        ("So với quý 1", "=D2/SUM(B2:B3)*100", "=D2/SUM(B2:B3)*100"),
    ],
)
def test_a_share_is_of_its_own_total(title, written, right):
    plan = book(
        ["Chi nhánh", "Q1", "Q2", "Tổng", title],
        ["A", 1, 2, "=B2+C2", {"formula": written}],
        ["B", 3, 4, "=B3+C3", None],
    )
    assert formula(plan, 1, 4) == right


def test_a_total_reads_the_rows_it_names_and_not_itself():
    plan = book(
        ["Mô tả", "Vật liệu", "Phát sinh 10%", "Tổng cộng"],
        ["Gạch", None, None, "=[@Vật liệu]+[@Phát sinh 10%]"],
        ["Tổng chi phí", "=SUM(B2:B2)", None, None],
        ["Phát sinh 10%", None, "=[@Tổng chi phí]*0.1", None],
        ["Tổng dự toán", None, None, "=[@Tổng chi phí]+[@Phát sinh 10%]"],
    )
    assert formula(plan, 1, 3) == "=B2+C2"
    assert formula(plan, 4, 3) == "=B3+C4"


@pytest.mark.parametrize(
    "written,right",
    [
        ("=[@[Nguyên giá (VNĐ)]-@[Thanh lý (VNĐ)]]/[@[Số năm]]", "=(B2-C2)/D2"),
        ("=[@[Nguyên giá (VNĐ)] - @[Thanh lý (VNĐ)]] / @[Số năm]", "=(B2-C2) / D2"),
        ("=([@Nguyên giá (VNĐ)] / @[Số năm]) * 100", "=(B2 / D2) * 100"),
    ],
)
def test_an_at_sign_outside_the_brackets_is_understood(written, right):
    plan = book(
        ["Thiết bị", "Nguyên giá (VNĐ)", "Thanh lý (VNĐ)", "Số năm", "Khấu hao"],
        ["Máy in", 9000000, 1000000, 4, {"formula": written}],
    )
    assert formula(plan, 1, 4) == right


@pytest.mark.parametrize(
    "written,shown",
    [
        ("=B2*5%", "#,##0"),
        ("=(B2+C2)*0.08", "#,##0"),
        ("=C2/B2*100", "0.00"),
        ("=ROUND(C2/B2*100, 2)", "0.00"),
        ("=C2/B2", "0.00%"),
    ],
)
def test_money_is_not_shown_as_a_percentage(written, shown):
    cell = {"formula": written, "number_format": "0.00%"}
    plan = book(["Hộ", "Tiền", "Phí", "Thuế"], ["An", 90000, 10000, cell])
    kept = mended_formulas(plan)["sheets"][0]["rows"][1][3]
    assert kept == {"formula": written, "number_format": shown}


SAVINGS = ["Tháng", "Tiền gửi", "Lãi", "Số dư"]


def savings(interest, balance, months=4):
    """The formulas of a savings plan whose rows all hold the same two formulas."""
    rows = [
        [month, 5000000, {"formula": interest}, {"formula": balance}]
        for month in range(1, months + 1)
    ]
    plan = {
        "title": "Tiết kiệm",
        "sheets": [{"name": "Bảng", "header": True, "rows": [SAVINGS, *rows]}],
    }
    mended = plan_formulas.mended_formulas(plan)["sheets"][0]["rows"][1:]
    return [[cell["formula"] for cell in row[2:]] for row in mended]


@pytest.mark.parametrize(
    ("interest", "balance"),
    [
        ("=[^Số dư]*0.4%", "=[^Số dư]+[@Tiền gửi]+[@Lãi]"),
        ("=[@Số dư]-1]*0.4%", "=[@Số dư]-1]+[@Tiền gửi]+[@Lãi]"),
        ("=[@[^Số dư]]*0.4%", "=[@Số dư]+[@Tiền gửi]+[@Lãi]"),
        ("=^[[Số dư]]*0.4%", "=^[Số dư]+[@Tiền gửi]+[@Lãi]"),
        ("=[^[[Số dư]]]*0.4%", "=[^[Số dư]]+[@[Tiền gửi]]+[@Lãi]"),
    ],
)
def test_the_row_above_has_a_name(interest, balance):
    """2026-12-27: a plan for a running balance could not name the month before."""
    assert savings(interest, balance)[:3] == [
        ["=0*0.4%", "=0+B2+C2"],
        ["=D2*0.4%", "=D2+B3+C3"],
        ["=D3*0.4%", "=D3+B4+C4"],
    ]


def test_a_total_over_its_own_column_is_not_the_row_above():
    rows = [["Tên", "Tiền"], ["A", 5], ["B", 6], ["Tổng", {"formula": "=SUM([@Tiền])"}]]
    plan = {"title": "A", "sheets": [{"name": "B", "header": True, "rows": rows}]}
    last = plan_formulas.mended_formulas(plan)["sheets"][0]["rows"][3][1]
    assert last["formula"] == "=SUM(B2:B3)"


def test_a_formula_nobody_can_read_costs_its_cell_and_a_link_the_plan():
    def kept(formula):
        rows = [["Tên", "Tiền"], ["A", {"formula": formula}]]
        plan = {"title": "A", "sheets": [{"name": "B", "header": True, "rows": rows}]}
        return plan_formulas.without_broken_formulas(plan)["sheets"][0]["rows"][1][1]

    assert kept("=5]+3") == {"value": plan_formulas.NOT_COUNTED}
    for refused in ("=[Book.xlsx]Sheet!A1", "=[1]Sheet!A1]", '=WEBSERVICE("a")'):
        assert kept(refused) == {"formula": refused}


def test_the_growth_of_the_first_row_is_empty_and_not_an_error():
    growth = "=([@Tiền gửi]-[^Tiền gửi])/[^Tiền gửi]"
    first, second, *_ = savings(growth, "=[@Lãi]")
    assert first[0] == '=IFERROR((B2-0)/0,"")' and second[0] == "=(B3-B2)/B2"


def test_a_second_equals_sign_inside_a_formula_is_dropped():
    first, second, *_ = savings("=(=B3-B2)/B2*100", '=IF(B2>=5,"a=b",1)')
    assert second[0] == "=(B3-B2)/B2*100"
    assert second[1] == '=IF(B2>=5,"a=b",1)'
    assert savings("=IF(B2>=5,1,2)", "=IF(B2=5,1,2)")[1] == [
        "=IF(B2>=5,1,2)",
        "=IF(B2=5,1,2)",
    ]


def test_the_answer_names_the_columns_left_to_the_user():
    decoded = book(
        ["Khoản", "Số tiền", "Ghi chú"],
        ["Hoa", "=[@Số tiền]", None],
        ["Nước", "=[@Số tiền]", None],
        ["Tổng cộng", "=SUM(B2:B3)", None],
    )
    plan = validate_plan("xlsx", mended_formulas(decoded))
    call = ToolCall("xlsx", "Dự toán", messages=(), owner_text="Dự toán")
    lines = [
        line
        for line in document_tools.workbook_lines(call, plan)
        if "chờ người dùng điền" in line
    ]
    assert len(lines) == 1 and ": Số tiền. " in lines[0]


def test_rows_nobody_gave_are_told():
    """Fourteen made up guests and their gifts were not mentioned (2026-12-30)."""
    head = ["Họ tên", "Số người", "Tiền mừng"]
    rows = [["Nguyễn Văn A", 2, 500000], ["Trần Thị B", 1, 300000]]
    plan = book(head, *rows)
    ask = "tạo file excel danh sách khách mời đám cưới"
    names = ["Nguyễn Văn A", "Trần Thị B"]
    assert plan_formulas.made_up_rows(plan, ask, set()) == names
    said = "khách: Nguyễn Văn A 2 người, chị B mừng 300 nghìn"
    assert plan_formulas.made_up_rows(plan, said, {2, 300000}) == []


def previous_plan(formula):
    rows = [["Tháng", "Doanh số"], ["Tháng 7", 120], ["Tháng 8", 135]]
    rows = [[{"value": cell} for cell in row] for row in rows]
    for row, cell in zip(
        rows, ({"value": "Tăng"}, {"value": None}, {"value": formula})
    ):
        row.append(cell)
    return {"title": "Doanh số", "sheets": [{"name": "Doanh số", "rows": rows}]}


@pytest.mark.parametrize(
    "formula",
    [
        "=[@Doanh số]-PREV([@Doanh số])",
        "=B3-PREV(B3)",
        "=[@Doanh số]-LAG([@Doanh số],1)",
    ],
)
def test_the_row_before_has_no_function_of_its_own(formula):
    """ "=B3-PREV(B3)" stood as text in five cells of the user's file (2026-12-30)."""
    mended = plan_formulas.mended_formulas(previous_plan(formula))
    assert mended["sheets"][0]["rows"][2][2]["formula"] == "=B3-B2"


def test_a_formula_nobody_can_read_is_not_shown_as_text():
    plan = plan_formulas.without_unread(previous_plan("=B3-TREND_OF(B3)"))
    assert plan["sheets"][0]["rows"][2][2] == {"value": plan_formulas.NOT_COUNTED}
    for kept in ("=B3-B2", "= tổng thu trừ tổng chi", "ghi chú"):
        assert plan_formulas.without_unread(previous_plan(kept)) == previous_plan(kept)


def test_a_month_of_rent_is_not_paid_every_week():
    rows = [["Tuần", "Thu", "Thuê nhà"]] + [
        [n, n * 1000, 12000000] for n in (1, 2, 3, 4)
    ]
    cells = [[{"value": cell} for cell in row] for row in rows]
    plan = {"sheets": [{"name": "Thu chi", "rows": cells}]}
    said = "thu chi tháng 1 theo tuần, thuê nhà 12 triệu"
    assert plan_formulas.spread_amounts(plan, said) == ["Thu chi: Thuê nhà"]
    assert not plan_formulas.spread_amounts(plan, said + " mỗi tuần")
    cells[0][0]["value"] = "Tháng"
    assert not plan_formulas.spread_amounts(plan, said)


def test_an_average_gets_its_brackets():
    """Live 2027-01-02: "=B2+C2/2" gave 11,5 for the marks 8 and 7."""
    for title, formula, right in (
        ("Điểm trung bình", "=B2+C2/2", "=(B2+C2)/2"),
        ("Tổng", "=B2+C2/2", "=B2+C2/2"),
        ("Điểm trung bình", "=B2+C2/3", "=B2+C2/3"),
    ):
        rows = [["Tên", "Toán", "Văn", title], ["An", 8, 7, {"formula": formula}]]
        plan = dict(title="Điểm", sheets=[dict(name="Điểm", header=True, rows=rows)])
        mended = plan_formulas.mended_formulas(plan)["sheets"][0]["rows"][1][3]
        assert plan_formulas.formula_of(mended) == right


def test_a_criterion_gets_its_quotes():
    for formula, right in (
        ("=SUMIF(Thu!B:B,<>)", '=SUMIF(Thu!B:B,"<>")'),
        ("=COUNTIF(B2:B9,>=5)", '=COUNTIF(B2:B9,">=5")'),
        ('=SUMIF(B:B,"<>")', '=SUMIF(B:B,"<>")'),
        ("=IF(B2>5,1,0)", "=IF(B2>5,1,0)"),
    ):
        assert plan_formulas.with_quoted_criteria(formula) == right


def test_a_total_repeated_on_every_row_becomes_one_row():
    """Live 2027-01-02: six months had "=SUM(B2)", "=SUM(B3)" and no total."""
    rows = [["Tháng", "Tiền", "Tổng"]]
    rows += [[n, 10 * n, {"formula": f"=SUM(B{n + 1})"}] for n in (1, 2, 3)]
    plan = dict(title="Điện", sheets=[dict(name="Điện", header=True, rows=rows)])
    mended = plan_formulas.mended_formulas(plan)["sheets"][0]["rows"]
    assert len(mended) == 5 and len(mended[0]) == 2
    assert mended[-1] == ["Tổng cộng", {"formula": "=SUM(B2:B4)"}]
    rows[2][2] = {"formula": "=A3*B3"}
    assert len(plan_formulas.mended_formulas(plan)["sheets"][0]["rows"]) == 4


def totals(title, *last, charts=(), end=None):
    rows = [["Tháng", "Tiền", title]]
    rows += [[f"T{n}", 10 * n, cell] for n, cell in enumerate(last, 1)]
    rows += [end] if end else []
    sheet = dict(name="Điện", header=True, rows=rows, charts=list(charts))
    return plan_formulas.mended_formulas(dict(title="Điện", sheets=[sheet]))["sheets"][
        0
    ]["rows"]


def test_a_running_total_called_the_total_becomes_one_row():
    chart = dict(type="column", data="B1:B4", categories="A2:A4")
    running = 10, {"formula": "=C2+B3"}, {"formula": "=C3+B4"}
    ranged = [{"formula": f"=SUM($B$2:B{n})"} for n in (2, 3, 4)]
    for cells in (running, ranged):
        rows = totals("Tổng", *cells, charts=[chart])
        assert (
            rows[-1] == ["Tổng cộng", {"formula": "=SUM(B2:B4)"}] and len(rows[0]) == 2
        )
    # Asked for as a running total, already summed, or drawn: it stays.
    assert len(totals("Cộng dồn", *running)[0]) == 3
    end = ["Tổng cộng", {"formula": "=SUM(B2:B4)"}, {"formula": "=B5"}]
    repeated = [{"formula": f"=SUM(B{n})"} for n in (2, 3, 4)]
    assert len(totals("Tổng", *repeated, end=end)) == 5
    assert len(totals("Tổng", *running, charts=[dict(chart, data="C1:C4")])[0]) == 3


def test_growth_rates_are_not_added_up():
    rows = [
        ["Quý", "Thu", "Tăng trưởng %"],
        [1, 420, 0],
        [2, 515, {"formula": "=(B3-B2)/B2"}],
    ]
    rows += [["Tổng", {"formula": "=SUM(B2:B3)"}, {"formula": "=SUM(C2:C3)"}]]
    plan = dict(title="Quý", sheets=[dict(name="Quý", header=True, rows=rows)])
    last = plan_formulas.mended_formulas(plan)["sheets"][0]["rows"][-1]
    assert plan_formulas.formula_of(last[1]) and last[2] is None


def test_a_chart_of_one_repeated_total_shows_the_parts():
    rows = [["Lớp", "Số lượng", "Tổng"]]
    rows += [
        [name, n, {"formula": "=SUM(B2:B4)"}]
        for name, n in (("A", 25), ("B", 30), ("C", 18))
    ]
    pie = dict(type="pie", data="C1:C4", categories="A2:A4")
    sheet = dict(name="Lớp", header=True, rows=rows, charts=[pie])
    mended = plan_formulas.mended_formulas(dict(title="Lớp", sheets=[sheet]))["sheets"][
        0
    ]
    assert mended["charts"][0]["data"] == "B1:B4"
    rows[2][2] = {"formula": "=B3*2"}
    mended = plan_formulas.mended_formulas(dict(title="Lớp", sheets=[sheet]))["sheets"][
        0
    ]
    assert mended["charts"][0]["data"] == "C1:C4"


def test_bare_titles_in_a_formula_are_the_cells_of_the_row():
    """Live 2027-01-02: the averages of five pupils said that they can not be counted."""
    for written, right in (
        ("=(Toán+Văn)/2", "=(B2+C2)/2"),
        ("=AVERAGE(Toán, Văn)", "=AVERAGE(B2, C2)"),
        ("=AVG(B2,C2)", "=AVERAGE(B2,C2)"),
        ("=AVERAGE(B2:C2)", "=AVERAGE(B2:C2)"),
    ):
        rows = [["Tên", "Toán", "Văn", "TB"], ["An", 8, 7, {"formula": written}]]
        plan = dict(title="Điểm", sheets=[dict(name="Điểm", header=True, rows=rows)])
        cell = plan_formulas.mended_formulas(plan)["sheets"][0]["rows"][1][3]
        assert cell["formula"] == right


def test_one_total_beside_every_row_becomes_the_last_row():
    chart = dict(type="column", data="B1:B4", categories="A2:A4")
    whole = [{"formula": "=SUM(B2:B4)"}] * 3
    rows = totals("Tổng quỹ lương", *whole, charts=[chart])
    assert len(rows[0]) == 2 and rows[-1] == ["Tổng cộng", {"formula": "=SUM(B2:B4)"}]
    repeated = [{"formula": f"=SUM(B{n})"} for n in (2, 3, 4)]
    assert len(totals("Tổng tiền", *repeated)) == 5
    # A part of the column is no total of it.
    assert len(totals("Tổng", *[{"formula": "=SUM(B2:B3)"}] * 3)[0]) == 3


def test_a_running_total_or_a_second_total_is_left_alone():
    running = [{"formula": f"=SUM(B$2:B{n})"} for n in (2, 3, 4)]
    for title in ("Tổng số km đã chạy", "Tổng tiền tích lũy"):
        assert len(totals(title, *running)[0]) == 3
    named = [["STT", "Khoản", "Tiền", "Tổng"]]
    named += [[n, "Gạo", 5, {"formula": f"=C{n + 1}"}] for n in (1, 2)]
    named += [[None, "Tổng cộng", {"formula": "=SUM(C2:C3)"}, {"formula": "=C4"}]]
    plan = dict(title="x", sheets=[dict(name="x", header=True, rows=named)])
    assert len(plan_formulas.mended_formulas(plan)["sheets"][0]["rows"]) == 4


def test_the_quarter_before_is_the_cell_above():
    """Live 2027-01-02: "=(B4-B2:B3)/B2:B3" is an error in Excel."""
    growth = '=IFERROR(([@[Thu (triệu)]]-[Thu (triệu)])/[Thu (triệu)]*100, "")'
    rows = [["Quý", "Thu (triệu)", "Tăng trưởng"], ["Quý 1", 420, None]]
    rows += [
        [name, n, {"formula": growth}] for name, n in (("Quý 2", 515), ("Quý 3", 480))
    ]
    plan = dict(title="Quý", sheets=[dict(name="Quý", header=True, rows=rows)])
    cells = [r[2] for r in plan_formulas.mended_formulas(plan)["sheets"][0]["rows"][2:]]
    assert [cell["formula"] for cell in cells] == [
        '=IFERROR((B3-B2)/B2*100, "")',
        '=IFERROR((B4-B3)/B3*100, "")',
    ]
    for kept in ("=B4/SUM(B2:B3)", "=B4-SUM(B2:B3)", "=SUM(B2:B3)"):
        assert plan_formulas.with_cell_before(3, kept) == kept


def test_the_first_quarter_has_no_growth():
    """Live 2027-01-02: "=(B2-B1)/B1" read the title "Doanh thu"."""
    rows = [["Quý", "Thu", "Tăng"]]
    rows += [
        [n, 400 + n, {"formula": f"=IF(B{n + 1}=0,0,(B{n + 1}-B{n})/B{n}*100)"}]
        for n in (1, 2)
    ]
    plan = dict(title="Quý", sheets=[dict(name="Quý", header=True, rows=rows)])
    cells = [r[2] for r in plan_formulas.mended_formulas(plan)["sheets"][0]["rows"][1:]]
    assert cells[0] is None and "B3-B2" in cells[1]["formula"]


def test_a_total_that_names_its_column_becomes_the_last_row():
    """Live 2027-01-02: "=SUM([@Tiền])" became "=SUM(B2)" after the check for totals."""
    rows = totals("Tổng", *[{"formula": "=SUM([@Tiền])"}] * 3)
    assert rows[-1] == ["Tổng cộng", {"formula": "=SUM(B2:B4)"}] and len(rows[0]) == 2


def test_a_chart_of_names_is_left_out():
    rows = [["Tên", "Lương"], ["Hoa", 5], ["Nam", 6], ["Lan", 7]]
    names = dict(type="column", data="A3:A4", categories="A3:A4")
    wages = dict(type="column", data="B1:B4", categories="A2:A4")
    charts = ["a chart", names, wages]
    sheet = dict(name="Lương", header=True, rows=rows, charts=charts)
    plan = plan_formulas.mended_formulas(dict(title="Lương", sheets=[sheet]))
    assert plan["sheets"][0]["charts"] == [wages]


def test_a_sheet_name_with_a_space_gets_its_quotes():
    names = ["Bảng lương", "Bảng lương 2", "Chi", "Tom's list"]
    for said, right in (
        ("=Bảng lương!D4", "='Bảng lương'!D4"),
        ("=SUM(bảng lương 2!D2:D3)", "=SUM('Bảng lương 2'!D2:D3)"),
        ("=Tom's list!A1", "='Tom''s list'!A1"),
    ):
        assert plan_formulas.with_known_sheets(said, names) == right
    for kept in (
        "='Bảng lương'!D4",
        "=Chi!D4",
        '=IF(A1="Bảng lương!",1,2)',
        "=[khác.xlsx]Bảng lương!D4",
    ):
        assert plan_formulas.with_known_sheets(kept, names) == kept


@pytest.mark.parametrize(
    ("title", "formula", "shown"),
    [
        ("Điểm trung bình", "=B2+C2", "=(B2+C2)/2"),
        ("Tổng điểm", "=B2+C2", "=B2+C2"),
        ("Điểm trung bình", "=B2+D2", "=B2+D2"),
    ],
)
def test_an_average_is_no_sum(title, formula, shown):
    """Measured 2027-01-02: the marks 8 and 7 had an average of 15."""
    half = {"formula": "=C2/2"}
    rows = [
        ["Tên", "Toán", "Văn", "Nửa", title],
        ["An", 8, 7, half, dict(formula=formula)],
    ]
    plan = dict(title="Điểm", sheets=[dict(name="Bảng", rows=rows, charts=[])])
    mended = plan_formulas.mended_formulas(plan)
    assert mended["sheets"][0]["rows"][1][4]["formula"] == shown


def test_a_title_that_is_too_long_costs_no_file():
    name = "Bảng tính tiền điện của ba phòng trọ tháng này"
    chart = dict(type="column", title=None, data="B1:B3", categories="A2:A3")
    rows = [["Phòng", "Tiền"], ["Một", 5], ["Hai", 6]]
    plan = dict(
        title="Tiền điện " * 30,
        sheets=[
            dict(name=name, header=True, rows=rows, charts=[chart]),
            dict(name="Tổng", header=False, rows=[["Cả", f"=SUM('{name}'!B2:B3)"]]),
        ],
    )
    found = plan_formulas.within_limits(plan)
    checked = validate_plan("xlsx", found)
    short = checked["sheets"][0]["name"]
    assert len(short) <= 31 and name.startswith(short)
    assert found["sheets"][1]["rows"][0][1] == f"=SUM('{short}'!B2:B3)"


def test_a_column_called_chart_and_a_repeated_sum_make_one_last_row():
    """Measured 2027-01-02: the wages of all three stood beside each of them, twice."""
    titles = [
        "Tên",
        "Lương ngày",
        "Số ngày",
        "Lương tháng",
        "Biểu đồ cột lương",
        "Tổng quỹ lương",
    ]
    every = {"formula": "=SUM('Bảng lương'!D2:D4)"}
    people = [("Mai", 320_000, 25), ("Dũng", 360_000, 23), ("Hạnh", 290_000, 26)]
    rows = [
        [*p, {"formula": f"=B{n}*C{n}"}, every, every] for n, p in enumerate(people, 2)
    ]
    chart = dict(type="column", data="D2:D4", categories="A2:A4")
    plan = dict(title="Lương", sheets=[dict(name="Bảng lương", header=True)])
    plan["sheets"][0] |= dict(rows=[titles, *rows], charts=[chart])
    found = plan_formulas.mended_formulas(plan)["sheets"][0]
    assert found["rows"][0] == titles[:4]
    assert found["rows"][-1][0] == "Tổng cộng"
    assert found["rows"][-1][3]["formula"] == "=SUM(D2:D4)"


def test_long_names_that_begin_alike_stay_two_sheets():
    names = [f'Doanh thu quán "Hoa Mai" ở Hoàn Kiếm tháng {n}' for n in (1, 2)]
    sheets = [dict(name=n, header=True, rows=[["A", "B"], ["x", 1]]) for n in names]
    total = [[{"formula": f"='{name}'!B2"}] for name in names]
    sheets.append(dict(name="Tổng", header=False, rows=total))
    found = plan_formulas.within_limits(dict(title="Doanh thu", sheets=sheets))[
        "sheets"
    ]
    short = [sheet["name"] for sheet in found]
    assert len({*short}) == 3 and max(map(len, short)) <= 31
    assert [row[0]["formula"] for row in found[2]["rows"]] == [
        f"='{name}'!B2" for name in short[:2]
    ]


@pytest.mark.parametrize("name", ["Nguyễn Trung Bình", "Áo cỡ trung bình", "TB điện"])
def test_a_name_is_no_average(name):
    rows = [["Tên", "Lương", "Thưởng", "Thực nhận"], [name, 9, 1, "=B2+C2"]]
    assert plan_formulas.as_mean(rows, 1, 3, "=B2+C2") == "=B2+C2"
    rows[0][3] = "Trung bình"
    assert plan_formulas.as_mean(rows, 1, 3, "=B2+C2") == "=(B2+C2)/2"


def test_a_last_column_that_says_the_one_before_again_goes():
    """Measured twice 2027-01-02: 25 | 25, 30 | 30 beside the pupils of each class."""
    rows = [["Lớp", "Số học viên", "Tổng"]]
    rows += [[n, 25, {"formula": f"=B{i}"}] for i, n in enumerate("AB", 2)]
    rows.append(["Tổng", {"formula": "=SUM(B2:B3)"}, {"formula": "=SUM(C2:C3)"}])
    plan = dict(title="Lớp", sheets=[dict(name="Lớp", header=True, rows=rows)])
    found = plan_formulas.mended_formulas(plan)["sheets"][0]["rows"]
    assert {len(row) for row in found} == {2} and found[-1][0] == "Tổng"


def mended_rows(rows, *more):
    """The rows of the first sheet once the formulas are mended."""
    sheets = [dict(name="Bảng", header=True, rows=rows), *more]
    return plan_formulas.mended_formulas(dict(title="T", sheets=sheets))["sheets"][0][
        "rows"
    ]


def test_a_sum_in_the_column_of_names_is_no_pupil():
    """Measured 2027-01-02: "=SUM(D2:D6)" stood as the sixth pupil of the class."""
    last = [{"formula": "=SUM(B2:B4)"}, None]
    marks = [["Tên", "Trung bình"], ["An", 7], ["Bình", 8], ["Chi", 9], last]
    assert [row[0] for row in mended_rows(marks)] == ["Tên", "An", "Bình", "Chi"]
    money = [["Tên", "Tiền"], ["An", 7], ["Bình", 8], ["Chi", 9], last]
    found = mended_rows(money)[-1]
    assert found[0] == "Tổng cộng" and found[1]["formula"] == "=SUM(B2:B4)"


def test_a_share_of_the_last_part_becomes_one_of_the_whole():
    """Measured 2027-01-02: class D, the last of four, had 100 %."""

    def table(*names):
        rows = [["Lớp", "Số học viên", "Tỷ lệ %"]]
        counts = [25, 30, 18, 22 if names[-1] == "D" else 73]
        return rows + [
            [n, c, {"formula": f"=B{i}/$B$5"}]
            for i, (n, c) in enumerate(zip(names, counts), 2)
        ]

    assert mended_rows(table(*"ABCD"))[1][2]["formula"] == "=B2/SUM(B$2:B$5)"
    assert mended_rows(table("A", "B", "C", "Cả trường"))[1][2]["formula"] == "=B2/$B$5"


def test_a_column_of_totals_becomes_a_row_though_another_sheet_reads_the_table():
    """Measured 2027-01-02: "Tổng quỹ lương" was =SUM(D2), =SUM(D3), … beside each wage."""
    rows = [["Tên", "Lương ngày", "Lương", "Tổng quỹ lương"]]
    rows += [
        [n, 320, {"formula": f"=B{i}*25"}, {"formula": f"=SUM(C{i})"}]
        for i, n in enumerate("ABC", 2)
    ]
    copy = [["Tên", "Lương"], ["A", {"formula": "='Bảng'!C2"}]]
    found = mended_rows(rows, dict(name="Biểu đồ", header=True, rows=copy))
    assert len(found[0]) == 3 and found[-1][2]["formula"] == "=SUM(C2:C4)"


def test_a_share_of_the_whole_or_of_a_chosen_year_stays():
    """Review 2027-01-02: a last row that holds the whole, or the base, is no last part."""
    kinds = ("Học sinh giỏi", "Học sinh khá", "Học sinh nữ", "Sĩ số lớp")
    for title, names, counts in (
        ("Tỷ lệ (%)", kinds, (12, 18, 19, 35)),
        ("Tỷ lệ so với năm 2026 (%)", ("2023", "2024", "2025", "2026"), (9, 8, 7, 6)),
    ):
        rows = [["Chỉ tiêu", "Số lượng", title]]
        rows += [
            [n, c, {"formula": f"=B{i}/$B$5*100"}]
            for i, (n, c) in enumerate(zip(names, counts), 2)
        ]
        assert mended_rows(rows)[1][2]["formula"] == "=B2/$B$5*100", title


def test_the_only_total_of_a_table_stays():
    """Review 2027-01-02: the copied column went, and with it the one sum of the wages."""

    def wages(text, *last):
        rows = [["Họ tên", "Ngày công", "Lương", "Tổng"]]
        rows += [
            [n, 25, 8, {"formula": text.format(i)}] for i, n in enumerate("ABC", 2)
        ]
        return [*rows, *last]

    assert mended_rows(wages("=C{}"))[-1][2]["formula"] == "=SUM(C2:C4)"
    last = ["Tổng cộng", None, None, {"formula": "=SUM(D2:D4)"}]
    assert mended_rows(wages("=C{}", last))[-1][3]["formula"] == "=SUM(D2:D4)"
    # "=SUM('Bảng'!C2:C100)" would count the new row too.
    far = [["Tổng lương", "Số"], ["Cả tổ", {"formula": "=SUM('Bảng'!C2:C100)"}]]
    other = dict(name="Tổng hợp", header=True, rows=far)
    assert len(mended_rows(wages("=SUM(C{})"), other)) == 4


def test_a_row_of_sums_without_a_name_keeps_all_of_them():
    """Review 2027-01-02: two of three sums were taken for empty cells and went."""
    rows = [["Họ tên", "Lương", "Phụ cấp"], ["A", 8, 1], ["B", 9, 2], ["C", 7, 3]]
    last = [{"formula": "=SUM(B2:B4)"}, {"formula": "=SUM(C2:C4)"}, None]
    assert sum(bool(type(c) is dict) for c in mended_rows([*rows, last])[-1]) == 2


def test_the_chart_ends_with_the_rows_that_are_left():
    """Review 2027-01-02: the sum went, its chart read one row more, and the chart was lost."""
    rows = [["Tên", "Trung bình"], ["An", 7], ["Bình", 8], ["Chi", 9]]
    rows.append([{"formula": "=SUM(B2:B4)"}, None])
    chart = dict(type="column", data="B1:B5", categories="A2:A5")
    sheet = dict(name="Bảng", header=True, rows=rows, charts=[chart])
    plan = plan_formulas.mended_formulas(dict(title="T", sheets=[sheet]))
    (found,) = plan["sheets"][0]["charts"]
    assert (found["data"], found["categories"]) == ("B1:B4", "A2:A4")


def test_a_zero_under_the_price_of_one_is_no_sum():
    """Measured twice 2027-01-02: 0 and 0 under the wages of a day and the days."""
    rows = [["Tên", "Lương ngày", "Số ngày", "Lương", "Còn nợ"]]
    rows += [
        [n, 320, 25, {"formula": f"=B{i}*C{i}"}, i] for i, n in enumerate("ABC", 2)
    ]
    rows.append(["Tổng quỹ lương", 0, 0, {"formula": "=SUM(D2:D4)"}, 0])
    plan = dict(title="T", sheets=[dict(name="Bảng", header=True, rows=rows)])
    found = plan_formulas.without_zero_sums(plan)["sheets"][0]["rows"][-1]
    assert found[1:3] == [None, None] and found[4] == 0


def test_a_share_of_the_cost_price_stays():
    """Review 2027-01-02: four prices were added up as the parts of a whole."""
    rows = [["Loại giá", "Giá", "% giá vốn"]]
    rows += [
        [n, c, {"formula": f"=B{i}/$B$4"}]
        for i, (n, c) in enumerate(
            (("Bán lẻ", 150), ("Bán sỉ", 130), ("Giá vốn", 100)), 2
        )
    ]
    assert mended_rows(rows)[1][2]["formula"] == "=B2/$B$4"


def test_an_income_is_no_mean_of_its_parts():
    """Review 2027-01-02: wage and allowance were divided by two."""
    for title, text in (("Thu nhập bình quân", "=B2+C2"), ("Điểm TB", "=(B2+C2)/2")):
        rows = [["Tên", "Một", "Hai", title], ["A", 9, 1, {"formula": "=B2+C2"}]]
        rows.append(["B", 8, 2, {"formula": "=B3+C3"}])
        assert mended_rows(rows)[1][3]["formula"] == text
