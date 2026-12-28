"""Tests for the summary rows under a table of a workbook plan (ADR-233 §2.2)."""

import pytest

from src.application.services import plan_formulas
from src.application.services.office_plan_contract import validate_plan
from src.application.services.plan_totals import with_right_totals

HEADER = ["Khoản chi", "Số lượng", "Đơn giá", "Thành tiền"]
ITEMS = [["Hoa", 2, 100000], ["Nước", 5, 50000], ["Bánh", 3, 20000]]


def book(rows):
    return {"title": "Dự toán", "sheets": [{"name": "A", "rows": rows}]}


def shown(rows, column=3):
    """The formulas of the rows under the items, as the user gets them."""
    decoded = with_right_totals(plan_formulas.mended_formulas(book(rows)))
    validate_plan("xlsx", decoded)
    return [
        plan_formulas.formula_of(row[column]) for row in decoded["sheets"][0]["rows"]
    ]


def summary(*rows):
    """The formulas of summary rows (label, formula) under three items."""
    items = [
        [*item, {"formula": f"=B{place}*C{place}"}]
        for place, item in enumerate(ITEMS, 2)
    ]
    under = [[label, None, None, {"formula": formula}] for label, formula in rows]
    return shown([HEADER, *items, *under])[4:]


@pytest.mark.parametrize(
    ("rows", "right"),
    [
        # Measured 2026-12-28: the last item only, a missing item, quantities, prices.
        ([("Dự phòng 10%", "=D4*10%")], ["=SUM(D2:D4)*10%"]),
        ([("Dự phòng (10%)", "=SUM(D2:D3)*0.1")], ["=SUM(D2:D4)*10%"]),
        ([("Dự phòng 10%", "=SUM(B2:B5)*10%")], ["=SUM(D2:D4)*10%"]),
        ([("Phí phục vụ 5%", "=SUM(C2:C4)*5%")], ["=SUM(D2:D4)*5%"]),
        ([("Dự phòng rủi ro", "=SUM(B2:B4)*10%")], ["=SUM(D2:D4)*10%"]),
        ([("Tổng cộng", "=SUM(D2:D5)")], ["=SUM(D2:D4)"]),
        (
            [("Dự phòng 10%", "=SUM(D2:D4)*10%"), ("Tổng cộng", "=SUM(D2:D4)")],
            ["=SUM(D2:D4)*10%", "=SUM(D2:D4)+D5"],
        ),
        (
            [
                ("Tổng chi phí 3 khoản", "=SUM(D2:D4)"),
                ("Dự phòng (5%)", "=D5*5%"),
                ("Tổng kinh phí", "=D6+D6"),
            ],
            ["=SUM(D2:D4)", "=D5*5%", "=SUM(D2:D4)+D6"],
        ),
        (
            [
                ("Tạm tính", "=SUM(D2:D4)"),
                ("Chiết khấu 5%", "=D5*5%"),
                ("VAT 10%", "=D4*10%"),
                ("Tổng thanh toán", "=D5+D6+D7"),
            ],
            [
                "=SUM(D2:D4)",
                "=D5*5%",
                "=(SUM(D2:D4)-D6)*10%",
                "=SUM(D2:D4)-D6+D7",
            ],
        ),
    ],
)
def test_a_summary_row_takes_every_item_once(rows, right):
    assert summary(*rows) == right


@pytest.mark.parametrize(
    "rows",
    [
        [("Dự phòng 10%", "=SUM(D2:D4)*10%"), ("Tổng cộng", "=SUM(D2:D5)")],
        [("Dự phòng 10%", "=ROUND(SUM(D2:D4)*10%,0)")],
        [("Tổng cộng", "=D2+D3+D4")],
        # A tax on the items or on the items with the fee; a discount written as negative.
        [("Phí phục vụ 5%", "=SUM(D2:D4)*5%"), ("VAT 8%", "=SUM(D2:D5)*8%")],
        [("Phí phục vụ 5%", "=SUM(D2:D4)*5%"), ("VAT 8%", "=SUM(D2:D4)*8%")],
        [("Giảm giá 5%", "=-SUM(D2:D4)*5%"), ("Tổng cộng", "=SUM(D2:D5)")],
        [
            ("Tổng cộng", "=SUM(D2:D4)"),
            ("Thuế VAT 8%", "=D5*8%"),
            ("Tổng trước thuế", "=D5"),
            ("Tổng thanh toán", "=D5+D6"),
        ],
        # Named parts, a difference, chosen rows, and results of another kind.
        [("Tổng tiền hoa", "=D2")],
        [("Tổng tiền cá", "=D4")],
        [("Tổng cộng", "=30000/6*6")],
        [("VAT 8% cho nước", "=D3*8%")],
        [("Đã bao gồm VAT 8%", "=SUM(D2:D4)*8/108")],
        [("Tổng cộng", "=D2+D3-D4")],
        [("Tổng cộng", "=D2+D4")],
        [("Tổng số món", "=SUM(B2:B4)")],
        [("Tổng số lượng", "=SUM(B2:B4)")],
        [("Tổng cộng", "=SUM(B2:B4)*50000")],
        [("Tổng cộng", "=SUMPRODUCT(B2:B4,C2:C4)")],
        [("Thuế TNDN 20%", "=D4*20%")],
        [("Tổng cộng", "=SUM(D2:D4)"), ("Chi phí mỗi người", "=D5/4")],
    ],
)
def test_a_right_or_unclear_summary_stays(rows):
    assert summary(*rows) == [formula for _label, formula in rows]


def test_sections_a_profit_and_a_balance_stay():
    sections = [
        ["Khoản", "Tiền"],
        ["I. Phần thô", "=SUM(B3:B4)"],
        ["Cát", 5],
        ["Đá", 6],
        ["II. Hoàn thiện", "=B6"],
        ["Sơn", 7],
        ["Tổng cộng", "=B2+B5"],
    ]
    profit = [
        ["Chỉ tiêu", "Năm nay"],
        ["Doanh thu", 900],
        ["Chi phí", 500],
        ["Lợi nhuận", "=B2-B3"],
        ["Thuế 20%", "=B4*20%"],
    ]
    balance = [
        ["Ngày", "Số dư"],
        ["Thứ hai", 5],
        ["Thứ ba", 8],
        ["Tổng cộng", "=B3"],
    ]
    for rows in (sections, profit, balance):
        written = [plan_formulas.formula_of(row[1]) for row in rows]
        assert shown(rows, column=1) == written


def test_a_name_of_a_row_is_not_the_row_above():
    rows = [
        ["STT", "Khoản mục", "Tổng chi phí"],
        [1, "In ấn", 10],
        [2, "Ăn trưa", 20],
        ["Tổng chi phí 2 khoản", None, "=SUM([@Tổng chi phí])"],
        ["Dự phòng (5%)", None, "=[^Tổng chi phí 2 khoản]*5%"],
        ["Tổng kinh phí", None, "=[^Tổng chi phí 2 khoản]+[^Dự phòng (5%)]"],
    ]
    assert shown(rows, column=2)[3:] == ["=SUM(C2:C3)", "=C4*5%", "=C4+C5"]
    rows = [
        ["STT", "Tên món", "Thành tiền"],
        [1, "Phở", 10],
        [2, "Chè", 20],
        ["", "Phí phục vụ (5%)", "=SUM([@Thành tiền])*5%"],
        ["", "Tổng cộng", "=SUM(C2:C3)+[@Phí phục vụ (5%)]"],
    ]
    assert shown(rows, column=2)[3:] == ["=SUM(C2:C3)*5%", "=SUM(C2:C3)+C4"]


def test_a_rate_in_a_title_is_the_rate_of_its_column():
    rows = [
        ["Thiết bị", "Giá", "VAT 10%", "Tổng phải trả"],
        ["Bàn", 500, "=[@Giá]*[@VAT 10%]", "=[@Giá]*(1+[@VAT 10%])"],
        ["Ghế", 300, "=[@Giá]*[@VAT 10%]", "=[@Giá]+[@VAT 10%]"],
    ]
    assert shown(rows, column=2)[1:] == ["=B2*10%", "=B3*10%"]
    assert shown(rows)[1:] == ["=B2*(1+10%)", "=B3+C3"]


def test_an_input_that_reads_itself_is_left_to_fill_in():
    product = "=[@Đơn giá]*[@Số lượng]"
    rows = [
        ["Khoản chi", "Đơn giá", "Số lượng", "Thành tiền"],
        ["Hoa", product, product, product],
        ["Nước", 5, 2, product],
    ]
    decoded = plan_formulas.mended_formulas(book(rows))["sheets"][0]["rows"]
    assert [plan_formulas.value_of(cell) for cell in decoded[1][1:3]] == [None, None]
    assert plan_formulas.formula_of(decoded[1][3]) == "=B2*C2"
    assert decoded[2][1:3] == [5, 2]


@pytest.mark.parametrize("decoded", [None, {}, {"sheets": [None, {"rows": 3}]}])
def test_a_plan_of_another_shape_is_returned(decoded):
    assert with_right_totals(decoded) == decoded


@pytest.mark.parametrize(
    "rows",
    [
        # Right workbooks that a first version of this check broke (review of 2026-12-28).
        [
            ["Doanh thu", 900],
            ["Giá vốn", 500],
            ["Lương", 100],
            ["Tổng chi phí", "=SUM(B3:B4)"],
        ],
        [
            ["Tiền mang theo", 900],
            ["Vé xe", 50],
            ["Ăn", 70],
            ["Tổng chi", "=SUM(B3:B4)"],
        ],
        [["Hoa", 5], ["Bánh", 6], ["Đã đặt cọc", 3], ["Tổng cộng", "=SUM(B2:B3)"]],
        [
            ["Áo", 5],
            ["Quần", 6],
            ["Phí vận chuyển", 3],
            ["Tổng tiền hàng", "=SUM(B2:B3)"],
        ],
        [["Áo", 5], ["Quần", 6], ["Tổng cộng (đã gồm VAT 10%)", "=SUM(B2:B3)*1.1"]],
        [
            ["Vé", 5],
            ["Phòng", 6],
            ["Tổng cộng", "=SUM(B2:B3)"],
            ["Tổng cộng (VNĐ)", "=B4*25400"],
        ],
        [
            ["Áo", 5],
            ["Quần", 6],
            ["Tổng cộng", "=SUM(B2:B3)"],
            ["Tổng tiền sau chiết khấu 5%", "=B4*95%"],
        ],
        [["Doanh thu", 900], ["Giá vốn", 500], ["Thuế khoán 1,5%", "=B2*1.5%"]],
        [
            ["Món ăn", 500],
            ["Bia", 300],
            ["VAT 8% món ăn", "=B2*8%"],
            ["VAT 10% bia", "=B3*10%"],
        ],
        [
            ["Áo", 5],
            ["Quần", 6],
            ["Tổng cộng", "=SUM(B2:B3)"],
            ["Trong đó thuế VAT 8%", "=B4*8/108"],
            ["Tổng thanh toán", "=B4"],
        ],
        [
            ["Áo", 5],
            ["Quần", 6],
            ["Tổng cộng", "=SUM(B2:B3)"],
            ["Chiết khấu 2% nếu trả sớm", "=B4*2%"],
            ["Tổng phải trả", "=B4"],
        ],
        [
            ["Phở", 5],
            ["Chè", 6],
            ["Phí phục vụ 5%", "=SUM(B2:B3)*5%"],
            ["VAT 8%", "=SUM(B2:B3)*8%"],
            ["Tổng thuế và phí", "=B4+B5"],
            ["Tổng thanh toán", "=SUM(B2:B3)+B6"],
        ],
        [
            ["Vé", 5],
            ["Tài trợ", 6],
            ["Khoản chi", None],
            ["Loa", 3],
            ["Hoa", 2],
            ["Tổng chi", "=SUM(B5:B6)"],
        ],
    ],
)
def test_a_total_of_chosen_rows_stays(rows):
    rows = [["Khoản", "Số tiền"], *rows]
    assert shown(rows, column=1) == [plan_formulas.formula_of(row[1]) for row in rows]


@pytest.mark.parametrize(
    "rows",
    [
        # Second review: the row below takes off or adds what the total leaves out.
        [
            ["Giảm giá 10%", "=SUM(B2:B3)*10%"],
            ["Tổng cộng", "=SUM(B2:B3)"],
            ["Còn phải trả", "=B5-B4"],
        ],
        [
            ["VAT 10%", "=SUM(B2:B3)*10%"],
            ["Tổng cộng", "=SUM(B2:B3)"],
            ["Tổng sau thuế", "=B5+B4"],
        ],
        [["Tiền cọc", 3], ["Tổng cộng", "=SUM(B2:B3)"], ["Còn phải trả", "=B5-B4"]],
        [["Nhà trường hỗ trợ", 3], ["Tổng cộng", "=SUM(B2:B3)"]],
        [["Phí dịch vụ 5%", "=SUM(B2:B3)*5%"], ["Tổng cộng", "=SUM(B2:B3)-B4"]],
    ],
)
def test_a_total_with_its_rest_below_stays(rows):
    rows = [["Khoản", "Số tiền"], ["Áo", 50], ["Quần", 60], *rows]
    assert shown(rows, column=1) == [plan_formulas.formula_of(row[1]) for row in rows]


@pytest.mark.parametrize(
    "label", ["Tổng giờ làm", "Tổng học sinh", "Tổng sản phẩm", "Tổng điện tiêu thụ"]
)
def test_a_count_under_the_money_stays_a_count(label):
    assert summary((label, "=SUM(B2:B4)")) == ["=SUM(B2:B4)"]


@pytest.mark.parametrize(
    ("title", "formula"),
    [
        ("Tiền thuê (đã gồm VAT 8%)", "=[@Lương]+[@Phụ cấp]"),
        ("Vật tư (đã gồm VAT 10%)", "=[@Lương]+[@Phụ cấp]"),
        ("Phí thuê (tăng 5%/năm)", "=[@Lương]+[@Phụ cấp]"),
        ("Bảo hiểm (tối đa 10%)", "=[@Lương]+[@Phụ cấp]"),
        ("Thuế 10%", "=[@Lương]+[@Phụ cấp]"),
    ],
)
def test_a_percentage_that_is_a_remark_is_not_applied(title, formula):
    rows = [
        ["Tên", "Lương", "Phụ cấp", title],
        ["An", 9, 1, formula],
        ["Bình", 8, 1, formula],
    ]
    assert shown(rows)[1:] == ["=B2+C2", "=B3+C3"]


@pytest.mark.parametrize(
    "rows",
    [
        [
            ["Khoản", "Chi phí", "Quỹ dự phòng"],
            ["A", 50, "=B2*10%"],
            ["B", 60, "=B3*10%"],
        ],
        [
            ["Khoản", "Chi phí", "Số tiền"],
            ["Dự phòng nhân công", 5, 5],
            ["Dự phòng thiết bị", 6, 6],
        ],
    ],
)
def test_a_sum_of_reserves_is_not_reduced_again(rows):
    rows = [*rows, ["Tổng dự phòng (10%)", None, "=SUM(C2:C3)"]]
    assert shown(rows, column=2)[-1] == "=SUM(C2:C3)"


def test_a_debt_is_no_total_and_an_empty_setting_is_not_read():
    rows = [
        ["Ngày", "Thu", "Công nợ (đ)"],
        ["Công nợ (đầu kỳ)", None, 100],
        ["1/12", 5, "=[^Công nợ]-[@Thu]"],
        ["2/12", 6, "=[^Công nợ]-[@Thu]"],
    ]
    assert shown(rows, column=2)[2:] == ["=C2-B3", "=C3-B4"]
    rows = [
        ["STT", "Mục", "Mức"],
        [1, "Giá điện", 3000],
        ["Phòng", "Số điện", "Phụ phí", "Phải trả"],
        ["P1", 50, 10, "=[@Số điện]*[@Giá điện]+[@Phụ phí]"],
    ]
    decoded = plan_formulas.mended_formulas(book(rows))["sheets"][0]["rows"]
    assert "[@Giá điện]" in plan_formulas.formula_of(decoded[3][3])


@pytest.mark.parametrize("title", ["Dư nợ cuối kỳ", "Tích lũy", "Số dư"])
def test_a_balance_is_not_added_up(title):
    rows = [["Kỳ", title], ["Tháng 1", 300], ["Tháng 2", 200], ["Tổng cộng", "=B3"]]
    assert shown(rows, column=1)[-1] == "=B3"


@pytest.mark.parametrize(
    ("rows", "column", "right"),
    [
        # The row above, although an opening row has the name of the column.
        (
            [
                ["Ngày", "Diễn giải", "Thu", "Số dư (đ)"],
                ["", "Số dư", None, 1000],
                ["01/12", "Bán hàng", 500, "=[^Số dư]+[@Thu]"],
                ["02/12", "Bán hàng", 200, "=[@Số dư]+[@Thu]"],
            ],
            3,
            ["=D2+C3", "=D3+C4"],
        ),
        (
            [
                ["Tháng", "Gửi", "Số dư (lãi 0,5%/tháng)"],
                ["Tháng 1", 100, "=[@Gửi]"],
                ["Tháng 2", 100, "=[@Số dư]*1.005+[@Gửi]"],
            ],
            2,
            ["=B2", "=C2*1.005+B3"],
        ),
        (
            [
                ["Tên", "Lương", "Tỷ lệ thưởng (tối đa 20%)", "Thực nhận"],
                ["An", 100, "=MIN([@Lương]/1000,20%)", "=[@Lương]*(1+[@Tỷ lệ thưởng])"],
                [
                    "Bình",
                    90,
                    "=MIN([@Lương]/1000,20%)",
                    "=[@Lương]*(1+[@Tỷ lệ thưởng])",
                ],
            ],
            3,
            ["=B2*(1+C2)", "=B3*(1+C3)"],
        ),
        # A price that repeats the one above is no input to fill in.
        (
            [
                ["Món", "Đơn giá", "Số lượng"],
                ["A", 100, 2],
                ["B", "=[@Đơn giá]", 3],
            ],
            1,
            [None, "=B2"],
        ),
        # Insurance of the whole wage, and a tax that is a difference of two amounts.
        (
            [
                ["Tên", "Lương", "Phụ cấp", "Bảo hiểm (10,5%)"],
                ["An", 100, 10, "=[@Lương]+[@Phụ cấp]"],
                ["Bình", 90, 10, "=([@Lương]+[@Phụ cấp])*10.5%"],
            ],
            3,
            ["=(B2+C2)*10.5%", "=(B3+C3)*10.5%"],
        ),
        (
            [
                ["Món", "Sau thuế", "Trước thuế", "VAT 10%"],
                ["A", 110, 100, "=[@Sau thuế]-[@Trước thuế]"],
                ["B", 220, 200, "=[@Sau thuế]-[@Trước thuế]"],
            ],
            3,
            ["=B2-C2", "=B3-C3"],
        ),
    ],
)
def test_names_and_rates_of_columns(rows, column, right):
    assert shown(rows, column=column)[-2:] == right


def test_a_column_of_words_is_a_range_of_sumif():
    rows = [
        ["Việc", "Phần", "Thành tiền"],
        ["Đào móng", "Thô", 5],
        ["Sơn", "Hoàn thiện", 7],
        ["Tổng phần thô", None, '=SUMIF([Phần],"Thô",[Thành tiền])'],
    ]
    assert shown(rows, column=2)[-1] == '=SUMIF(B2:B3,"Thô",C2:C3)'


def test_an_empty_total_row_is_told():
    rows = [["Tháng", "Thu", "Chi"], ["Tháng 1", None, None], ["Tháng 2", None, None]]
    plan = validate_plan("xlsx", book([*rows, ["Tổng cộng", None, None]]))
    assert plan_formulas.blank_results(plan) == ["Tổng cộng"]
    plan = validate_plan("xlsx", book([*rows, ["Tổng cộng", "=SUM(B2:B3)", None]]))
    assert plan_formulas.blank_results(plan) == []


def test_a_named_part_adds_up_its_own_column():
    assert summary(("Tổng chi phí trước dự phòng", "=SUM(B2:B4)")) == ["=SUM(D2:D4)"]
    assert summary(("Tổng tiền đồ ăn", "=SUM(C3:C4)")) == ["=SUM(D3:D4)"]
    # The label names a column of its own.
    assert summary(("Tổng đơn giá", "=SUM(B2:B4)")) == ["=SUM(C2:C4)"]
    assert summary(("Tổng số lượng đồ ăn", "=SUM(B3:B4)")) == ["=SUM(B3:B4)"]


def test_a_forgotten_percentage_is_put_in():
    rows = [("Tổng dự phòng (10%)", "=SUM(D2:D4)"), ("Tổng cộng", "=SUM(D2:D4)+D5")]
    assert summary(*rows) == ["=SUM(D2:D4)*10%", "=SUM(D2:D4)+D5"]
    taxes = [
        ["Món", "Giá", "VAT 10%"],
        ["A", 100, "=B2*10%"],
        ["B", 200, "=B3*10%"],
        ["Tổng VAT 10%", None, "=SUM(C2:C3)"],
    ]
    assert shown(taxes, column=2)[-1] == "=SUM(C2:C3)"


def test_a_title_line_that_was_not_counted():
    def table(first, second, total):
        return [
            ["Theo dõi chi tiêu", None, None, None],
            ["Hạng mục", "Tháng 1", "Tháng 2", "Tổng tiền"],
            ["Ăn", 5, 6, first],
            ["Nhà", 7, 8, second],
            ["Tổng", total, None, None],
        ]

    high = table("=SUM(B2:C2)", "=SUM(B3:C3)", "=SUM(B2:B3)")
    assert shown(high)[2:4] == ["=SUM(B3:C3)", "=SUM(B4:C4)"]
    assert shown(high, column=1)[4] == "=SUM(B3:B4)"
    right = table("=SUM(B3:C3)", "=SUM(B4:C4)", "=SUM(B3:B4)")
    assert shown(right)[2:4] == ["=SUM(B3:C3)", "=SUM(B4:C4)"]
    balance = table("=B3", "=D3+B4", "=SUM(B3:B4)")
    assert shown(balance)[2:4] == ["=B3", "=D3+B4"]


def test_a_row_is_found_by_its_first_text_when_no_column_has_the_name():
    rows = [
        ["STT", "Khoản", "Thành tiền"],
        [1, "Vé", 90],
        [2, "Mỗi học sinh đóng", "=C2/45"],
        [3, "Thu của lớp", "=[^Mỗi học sinh đóng]*45"],
    ]
    assert shown(rows, column=2)[-1] == "=C3*45"


def test_a_sum_of_names_or_shares_adds_up_the_money():
    rows = [
        ["STT", "Khoản mục", "Dự kiến chi phí"],
        [1, "Hoa", 50],
        [2, "Loa", 60],
        [3, "Quà", 70],
        [4, "Dự phòng chi phí phát sinh", "=SUM(B2:B3)*0.08"],
        ["Tổng cộng", None, "=SUM(B2:B4)"],
    ]
    assert shown(rows, column=2)[4:] == ["=SUM(C2:C4)*8%", "=SUM(C2:C4)+C5"]
    empty = [
        ["STT", "Khoản", "Chi phí (VNĐ)", "Tỷ lệ (%)"],
        [1, "Giống", None, None],
        [2, "Phân", None, None],
        [None, "Tổng chi phí cơ bản", "=SUM(D2:D3)", None],
    ]
    assert shown(empty, column=2)[-1] == "=SUM(C2:C3)"


def test_a_sum_of_another_column_of_numbers_is_left_alone():
    rows = [
        ["Tên", "Tỷ lệ", "Chi phí"],
        ["A", 40, 1],
        ["B", 60, 2],
        ["Tổng tỷ lệ", None, "=SUM(B2:B3)"],
    ]
    assert shown(rows, column=2)[-1] == "=SUM(B2:B3)"
    rows = [
        ["Tên", "Ghi", "Chi phí"],
        ["A", "5.000 đ", 1],
        ["B", "6.000 đ", 2],
        ["Tạm giữ", None, "=SUM(B2:B3)"],
    ]
    assert shown(rows, column=2)[-1] == "=SUM(B2:B3)"


def test_a_sum_of_names_that_would_take_a_total_twice_is_left_alone():
    rows = [
        ["STT", "Chi tiết", "Thành tiền"],
        [1, "Móng", 50],
        [2, "Tường", 60],
        [3, "Tổng phần thô", "=SUM(B2:B3)"],
        [4, "Sơn", 70],
        [5, "Tổng phần hoàn thiện", "=SUM(B2:B5)"],
    ]
    rows.append([6, "Dự phòng 5%", "=SUM(B2:B6)*5%"])
    assert shown(rows, column=2)[3::2] == ["=SUM(B2:B3)", "=SUM(B2:B5)"]
    assert shown(rows, column=2)[-1] == "=SUM(B2:B6)*5%"


@pytest.mark.parametrize(
    ("label", "formula"),
    [
        ("Đã thu", "=SUM(B2:B3)"),
        ("Tổng số học sinh", "=SUM(A2:A3)"),
        ("Tổng tiền", "=SUM(A2:A3)*100"),
        ("Tổng tiền thuê", "=SUM(B2:B3)"),
    ],
)
def test_a_visible_zero_is_not_made_a_plausible_amount(label, formula):
    rows = [
        ["Học sinh", "Trạng thái", "Số tiền"],
        ["An", "Đã đóng", 100],
        ["Bình", "Chưa đóng", 100],
        [label, None, formula],
    ]
    assert shown(rows, column=2)[-1] == formula


def test_a_sum_of_shares_times_a_budget_stays():
    rows = [
        ["Đợt", "Tỷ lệ", "Số tiền"],
        ["Đợt 1", 0.3, 3000],
        ["Đợt 2", 0.4, 4000],
        ["Tổng tiền thanh toán", None, "=SUM(B2:B3)*10000"],
    ]
    assert shown(rows, column=2)[-1] == "=SUM(B2:B3)*10000"


@pytest.mark.parametrize(
    ("rate", "after"),
    [
        ("Giảm giá 10%", "=B5*90%"),
        ("VAT 10%", "=B5*1.1"),
        ("Giảm giá 10%", "=SUM(B2:B3)-B4"),
    ],
)
def test_a_total_read_with_a_factor_stays(rate, after):
    rows = [
        ["Khoản", "Số tiền"],
        ["Áo", 50],
        ["Quần", 60],
        [rate, "=SUM(B2:B3)*10%"],
        ["Tổng cộng", "=SUM(B2:B3)"],
        ["Còn phải trả", after],
    ]
    assert shown(rows, column=1)[4:] == ["=SUM(B2:B3)", after]


def test_a_highest_discount_is_not_the_discount():
    rows = [
        ["Khách", "Giá", "Số năm", "Chiết khấu tối đa 10%", "Phải trả"],
        ["A", 9, 3, "=[@Số năm]*1%", "=[@Giá]*(1-[@Chiết khấu tối đa 10%])"],
    ]
    assert shown(rows, column=4)[-1] == "=B2*(1-D2)"


def test_a_setting_with_two_numbers_is_left_as_a_name():
    rows = [
        ["Giá điện", "đ/kWh", 3000, 2900],
        [],
        ["Phòng", "Người", "Số điện", "Phụ phí", "Thành tiền"],
        ["P1", 2, 50, 10, "=[@Số điện]*[@Giá điện]"],
        ["P2", 3, 60, 10, "=[@Số điện]*[@Giá điện]"],
    ]
    rows = plan_formulas.mended_formulas(book(rows))["sheets"][0]["rows"]
    assert plan_formulas.formula_of(rows[3][4]) == "=C4*[@Giá điện]"


def test_a_setting_with_one_number_is_read_there():
    rows = [
        ["Giá điện", 3000, "đ/kWh"],
        [],
        ["Phòng", "Người", "Số điện", "Thành tiền"],
        ["P1", 2, 50, "=[@Số điện]*[@Giá điện]"],
        ["P2", 3, 60, "=[@Số điện]*[@Giá điện]"],
    ]
    rows = plan_formulas.mended_formulas(book(rows))["sheets"][0]["rows"]
    assert [plan_formulas.formula_of(row[3]) for row in rows[3:]] == [
        "=C4*B1",
        "=C5*B1",
    ]


def test_a_name_that_two_rows_have_is_not_guessed():
    rows = [
        ["Mục", "Mức", "Số tiền"],
        ["Doanh thu", 5, None],
        ["Doanh thu", None, 9],
        ["Thuế", None, "=[@Doanh thu]*10%"],
    ]
    rows = plan_formulas.mended_formulas(book(rows))["sheets"][0]["rows"]
    assert "[@Doanh thu]" in plan_formulas.formula_of(rows[3][2])


def costs(cell, *under):
    """Eight costs with one column of money, as in the workbook of 2026-12-28."""
    rows = [["STT", "Khoản chi", "Số tiền (VNĐ)"]]
    rows += [[n, f"Khoản {n}", cell and {"formula": cell}] for n in range(1, 9)]
    return [*rows, *([None, label, {"formula": text}] for label, text in under)]


@pytest.mark.parametrize(
    "cell",
    (
        "=[@Số tiền (VNĐ)]",
        "=[@[Số tiền (VNĐ)]]",
        "=[@Số tiền]",
        "=@[Số tiền]",
        "=>@[Số tiền]",
        "=[Số tiền (VNĐ)]",
    ),
)
def test_a_cell_that_names_itself_is_left_to_the_user(cell):
    rows = costs(
        cell, ("Dự phòng (10%)", "=SUM(D2:D9)*10%"), ("TỔNG CỘNG", "=SUM(C2:C10)")
    )
    decoded = with_right_totals(plan_formulas.mended_formulas(book(rows)))
    cells = [row[2] for row in decoded["sheets"][0]["rows"][1:]]
    assert [plan_formulas.value_of(cell) for cell in cells[:8]] == [0] * 8
    # Live 2026-12-28 the reserve read column D of a table that ends at column C.
    assert [plan_formulas.formula_of(cell) for cell in cells[8:]] == [
        "=SUM(C2:C9)*10%",
        "=SUM(C2:C10)",
    ]
    plan = validate_plan("xlsx", decoded)
    assert plan_formulas.open_inputs(plan) == ["Số tiền (VNĐ)"]


def test_the_first_item_of_a_section_does_not_copy_a_total():
    own = {"formula": "=[@Số tiền]"}
    rows = [
        ["Khoản chi", "Số tiền"],
        ["Hoa", 500000],
        ["Tổng phần một", {"formula": "=SUM(B2:B2)"}],
        ["Nước", own],
        ["Bánh", own],
    ]
    decoded = plan_formulas.mended_formulas(book(rows))
    cells = [row[1] for row in decoded["sheets"][0]["rows"]]
    assert [plan_formulas.value_of(cell) for cell in cells[3:]] == [0, 0]


@pytest.mark.parametrize(
    ("title", "cell", "right"),
    (
        # A balance goes on from the row above, and "[^...]" asks for that row.
        ("Số dư", "=[@Số dư]", "=B2"),
        ("Tiền gốc", "=[^Tiền gốc]", "=B2"),
        ("Số dư", "=[@Số dư]*1.05", "=B2*1.05"),
    ),
)
def test_a_row_that_goes_on_from_the_one_above_stays(title, cell, right):
    rows = [["Tháng", title], ["Một", 100], ["Hai", {"formula": cell}]]
    decoded = plan_formulas.mended_formulas(book(rows))
    assert plan_formulas.formula_of(decoded["sheets"][0]["rows"][2][1]) == right


@pytest.mark.parametrize(
    ("titles", "label", "formula", "right"),
    (
        (["Khoản", "Số tiền"], "Tổng cộng", "=SUM(C2:C4)", "=SUM(B2:B4)"),
        (["Khoản", "Số tiền", "Ghi chú"], "VAT 8%", "=SUM(C2:C4)*8%", "=SUM(B2:B4)*8%"),
        # An empty column with a title of its own may be filled in later.
        (
            ["Khoản", "Số tiền", "Thực chi"],
            "VAT 8%",
            "=SUM(C2:C4)*8%",
            "=SUM(C2:C4)*8%",
        ),
        # The label says something else than the sum of this column.
        (["Khoản", "Số tiền"], "Đã thu", "=SUM(C2:C4)", "=SUM(C2:C4)"),
    ),
)
def test_a_total_does_not_add_up_an_empty_place(titles, label, formula, right):
    rows = [titles, ["Hoa", 100], ["Nước", 200], ["Bánh", 300]]
    assert shown([*rows, [label, {"formula": formula}]], column=1)[4] == right


def test_only_columns_without_any_amount_wait_for_the_user():
    rows = [
        ["Khoản", "Đơn giá", "Số lượng", "Thành tiền", "Ghi chú", "Còn lại"],
        ["Hoa", None, 2, {"formula": "=B2*C2"}, None, 0],
        ["Nước", None, 0, {"formula": "=B3*C3"}, None, 0],
        ["Tổng cộng", None, None, {"formula": "=SUM(D2:D3)"}, None, None],
    ]
    plan = validate_plan("xlsx", book(rows))
    assert plan_formulas.open_inputs(plan) == ["Đơn giá"]
