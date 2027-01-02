"""A chart the user asks for is drawn on every workbook, or its absence is told (ADR-240 §6)."""

import asyncio
import datetime
import json
import logging
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import chart_files, document_tools, knowledge, sheet_files
from apps.harness.chat_tools import ToolCall
from src.application.services import plan_charts, sheet_charts
from src.application.services.office_plan_contract import validate_plan

ASKED = "Tạo Excel tổng tiền từng phòng, có dòng tổng cộng và một biểu đồ cột"


def book(rows, name="Bảng", **more):
    return dict(
        title="Tổng hợp", sheets=[dict(name=name, header=True, rows=rows, **more)]
    )


def rooms():
    return book(
        [
            ["STT", "Phòng", "Số tiền"],
            [1, "Kế toán", 120],
            [2, "Kho", {"value": 93, "number_format": "#,##0"}],
            [None, "Tổng cộng", {"formula": "=SUM(C2:C3)", "bold": True}],
        ]
    )


def months():
    """Months as numbers, with a balance that reads the row above it on every row."""
    lines = [
        [
            n,
            n * 10,
            n * 4,
            {"formula": f"=D{n}+B{n + 1}-C{n + 1}" if n > 1 else "=B2-C2"},
        ]
        for n in range(1, 5)
    ]
    total = ["Tổng", {"formula": "=SUM(B2:B5)"}, {"formula": "=SUM(C2:C5)"}, None]
    return book([["Tháng", "Thu", "Chi", "Lũy kế"], *lines, total])


def parts():
    return book(
        [
            ["STT", "Khoản", "Số tiền"],
            [None, "Đầu tư", None],
            [1, "Bàn ghế", 20],
            [2, "Máy pha", 35],
            [None, "Cộng đầu tư", {"formula": "=SUM(C3:C4)"}],
            [None, "Hằng tháng", None],
            [3, "Mặt bằng", 10],
            [4, "Lương", 15],
            [None, "Cộng hằng tháng", {"formula": "=SUM(C7:C8)"}],
            [None, "Dự phòng (10%)", {"formula": "=(C5+C9)*10%"}],
        ]
    )


def held_by(decoded):
    found = plan_charts.tables(decoded)
    return found, plan_charts.choices(found, decoded)


def drawn(decoded, **chart):
    found, held = held_by(decoded)
    answer = dict(wanted=True, charts=[chart])
    charts, _ = plan_charts.specs(found, held, answer)
    plan = validate_plan("xlsx", plan_charts.with_charts(decoded, charts))
    return [c for sheet in plan["sheets"] for c in sheet["charts"]]


def test_a_total_is_no_bar_and_the_number_of_a_row_is_no_figure():
    (table,), held = held_by(rooms())
    assert table["runs"] == [("", 2, 3)]
    assert [*held["names"]] == ["Bảng › Phòng"]
    assert [*held["values"]] == ["Bảng › Số tiền"] and not held["parts"]
    (chart,) = drawn(
        rooms(), type="column", names="Bảng › Phòng", values=["Bảng › Số tiền"]
    )
    assert (chart["data"], chart["categories"]) == ("C1:C3", "B2:B3")
    assert chart["title"] == "Số tiền theo phòng" and chart["titles_from_data"]


def test_months_written_as_numbers_name_the_rows():
    (table,), held = held_by(months())
    assert table["runs"] == [("", 2, 5)]
    assert [*held["names"]] == ["Bảng › Tháng"]
    (chart,) = drawn(
        months(),
        type="line",
        names="Bảng › Tháng",
        values=["Bảng › Chi", "Bảng › Thu"],
    )
    assert (chart["data"], chart["categories"]) == ("B1:C5", "A2:A5")


def test_columns_apart_get_a_chart_each_and_a_pie_shows_one():
    both = ["Bảng › Thu", "Bảng › Lũy kế"]
    found = drawn(months(), type="column", names="Bảng › Tháng", values=both)
    assert [chart["data"] for chart in found] == ["B1:B5", "D1:D5"]
    found = drawn(months(), type="pie", names="Bảng › Tháng", values=both)
    assert [chart["data"] for chart in found] == ["B1:B5"]


@pytest.mark.parametrize(
    ("part", "ranges"),
    [
        (sheet_charts.ALL, ["C3:C4", "C7:C8"]),
        ("Bảng › Hằng tháng (7-8)", ["C7:C8"]),
    ],
)
def test_the_parts_of_a_list_are_charts_without_their_sums(part, ranges):
    _, held = held_by(parts())
    assert [*held["parts"]] == ["Bảng › Đầu tư (3-4)", "Bảng › Hằng tháng (7-8)"]
    found = drawn(
        parts(),
        type="column",
        names="Bảng › Khoản",
        values=["Bảng › Số tiền"],
        part=part,
    )
    assert [chart["data"] for chart in found] == ranges
    assert all(" – " in chart["title"] for chart in found)


def test_a_table_under_a_banner_and_names_beside_values_are_found():
    under = rooms()
    under["sheets"][0]["rows"][:0] = [["TỔNG HỢP"], [None]]
    under["sheets"][0]["header"] = False
    under["sheets"][0]["rows"][-1][2] = {"formula": "=SUM(C4:C5)"}
    (table,), _ = held_by(under)
    assert table["top"] == 2 and table["runs"] == [("", 4, 5)]
    (table,), held = held_by(book([["Thuê", 8], ["Điện", 2]]) | {})
    assert table["top"] is None and [*held["values"]] == ["Bảng › Giá trị"]


def test_a_sheet_of_words_has_nothing_to_draw():
    found, held = held_by(book([["Việc", "Người lo"], ["Dọn kho", "Hoa"]]))
    assert not found
    assert [*sheet_charts.schema(held)["properties"]] == ["wanted"]
    assert "Columns" not in sheet_charts.question(held, ASKED)


def test_a_rate_at_the_top_does_not_make_a_row_a_total():
    priced = book(
        [
            ["Món", "Giá", "Thuế"],
            ["Trà", 10, {"formula": "=B2*$E$1"}],
            ["Cà phê", 20, {"formula": "=B3*$E$1"}],
        ]
    )
    (table,), _ = held_by(priced)
    assert table["runs"] == [("", 2, 3)] and table["figures"] == [1, 2]


class Planner:
    """Gives the next answer, or raises it."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    async def plan(self, messages, **_):
        self.asked.append(messages[-1]["content"])
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return json.dumps(answer), {}


COLUMN = dict(
    wanted=True,
    charts=[dict(type="column", names="Bảng › Phòng", values=["Bảng › Số tiền"])],
)


def made(monkeypatch, path, request, *answers, decoded=None):
    """(The workbook given to the worker, the tool text, CORE's questions)."""
    decoded, planner, files = decoded or rooms(), Planner(*answers), []

    async def nothing(*_, **__):
        return None

    async def built(*_, **__):
        return decoded, validate_plan("xlsx", decoded)

    async def figured(*_, **__):
        return *(await built()), ["Tổng: 213"]

    async def create(kind, plan, images):
        files.append(plan)
        return b"file", {}

    from apps.harness import figure_files

    monkeypatch.setattr(document_tools, "planner", lambda tools: planner)
    for where, name, own in (
        (sheet_files, "templated_sheet", "template"),
        (document_tools, "cost_plan", "cost"),
        (figure_files, "figure_plan", "figures"),
        (document_tools, "write_plan", "free"),
    ):
        run = figured if own == "figures" else built
        monkeypatch.setattr(where, name, run if path == own else nothing)
    now = datetime.datetime(2027, 1, 2, 9, 0, tzinfo=datetime.timezone.utc)
    tools = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace()),
        clock=lambda: now,
        office=SimpleNamespace(create=create),
    )
    call = ToolCall("xlsx", request, messages=(), owner_text=request)
    _, plan = asyncio.run(document_tools.planned_file(tools, uuid4(), call, "xlsx"))
    row = dict(id="1", name="a.xlsx", media_type="x", size=4, sha256="0")
    text, result, _ = document_tools.creation_text("xlsx", row, plan)
    return files[0], text, result, planner.asked


PATHS = ["cost", "figures", "free"]


@pytest.mark.parametrize("path", PATHS)
def test_every_way_to_a_workbook_draws_the_chart(monkeypatch, path):
    """Live 2027-01-02: the list of costs had none, and the answer told of one."""
    file, text, result, asked = made(monkeypatch, path, ASKED, COLUMN)
    (chart,) = file["sheets"][0]["charts"]
    # Two rows lower in the file, under the name the host puts on top.
    assert chart["data"] == "C3:C5"
    assert len(asked) == 1 and result["charts"] == 1
    assert sheet_charts.NOT_DRAWN not in text
    assert "số liệu Bảng!C3:C5" in text


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    "answer",
    [
        TimeoutError(),
        ValueError("no JSON"),
        [],
        dict(wanted=True),
        dict(wanted=True, charts=[]),
        dict(wanted=True, charts=[dict(type="column", names="x", values=["y"])]),
    ],
)
def test_a_chart_that_fails_costs_no_file_and_is_told(monkeypatch, path, answer):
    file, text, _, _ = made(monkeypatch, path, ASKED, answer)
    assert not file["sheets"][0].get("charts")
    assert sheet_charts.NOT_DRAWN in text


def test_no_chart_is_told_of_when_the_user_wants_none(monkeypatch):
    request = "Tạo Excel tiền từng phòng, không cần biểu đồ"
    file, text, _, asked = made(
        monkeypatch, "cost", request, dict(wanted=False, charts=[])
    )
    assert len(asked) == 1 and not file["sheets"][0].get("charts")
    assert sheet_charts.NOT_DRAWN not in text


def test_nothing_is_asked_without_a_word_for_a_chart(monkeypatch):
    _, _, _, asked = made(monkeypatch, "cost", "Tạo Excel tiền từng phòng")
    assert not asked


def with_own(kind):
    own = rooms()
    own["sheets"][0]["charts"] = [dict(type=kind, data="C1:C3", categories="B2:B3")]
    return own


def test_a_plan_with_its_own_chart_only_gets_the_kind_asked_for(monkeypatch):
    """Live 2027-01-02: "biểu đồ cột" came as bars that lie."""
    file, text, _, asked = made(monkeypatch, "free", ASKED, decoded=with_own("bar"))
    assert not asked
    assert [c["type"] for c in file["sheets"][0]["charts"]] == ["column"]
    # Told where it stands in the file, under the name of the table.
    assert "C3:C5" in text


def test_the_second_kind_asked_for_is_added_to_the_one_there(monkeypatch):
    request = "Tạo Excel tiền từng phòng, một biểu đồ cột và một biểu đồ tròn"
    pie = dict(wanted=True, charts=[dict(COLUMN["charts"][0], type="pie")])
    own = with_own("column")
    file, text, _, (asked,) = made(monkeypatch, "free", request, pie, decoded=own)
    assert [c["type"] for c in file["sheets"][0]["charts"]] == ["column", "pie"]
    assert "leave it out: column" in str(asked)
    # Without the second one the file still has what was there, and no false line.
    file, text, _, _ = made(
        monkeypatch, "free", request, TimeoutError(), decoded=with_own("column")
    )
    assert [c["type"] for c in file["sheets"][0]["charts"]] == ["column"]
    assert "còn thiếu biểu đồ tròn" in text


@pytest.mark.parametrize(
    ("words", "kinds"),
    [
        ("vẽ biểu đồ cột và tròn", ("column", "pie")),
        ("biểu đồ thanh ngang, đường", ("bar", "line")),
        ("một biểu đồ cột ngang", ("bar",)),
        ("biểu đồ hình tròn", ("pie",)),
        ("biểu đồ cột tồn cuối", ("column",)),
        ("a pie and bar chart", ("pie", "column")),
        ("a horizontal bar chart", ("bar",)),
        ("vẽ biểu đồ cho cột tiền", ()),
        ("thêm biểu đồ", ()),
        ("biểu đồ doanh thu dạng cột", ("column",)),
        ("vẽ hai biểu đồ: cột và tròn", ("column", "pie")),
        ("biểu đồ dạng hình tròn", ("pie",)),
        ("biểu đồ thanh", ("bar",)),
        ("biểu đồ thành tiền từng hạng mục", ()),
        ("biểu đồ tròn và cột tổng cộng", ("pie",)),
        ("biểu đồ tròn, cột ghi chú để trống", ("pie",)),
        ("vẽ biểu đồ cột doanh thu, không vẽ biểu đồ tròn", ("column",)),
        ("không cần vẽ biểu đồ cột đâu", ()),
        ("biểu đồ cột hoặc biểu đồ đường", ()),
        ("a pie chart or a bar chart", ()),
        ("ve bieu do duong gap khuc", ("line",)),
    ],
)
def test_the_kinds_the_user_names(words, kinds):
    assert sheet_charts.named_kinds(words) == kinds


def runs(rows, **more):
    return [table["runs"] for table in plan_charts.tables(book(rows, **more))]


SUM = {"formula": "=SUM(C2:C3)"}


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        # The reserve, a discount and a deposit under a list have no number.
        (
            [
                ["STT", "Khoản", "Số tiền"],
                [1, "Sân", 500],
                [2, "Cơm", 200],
                [None, "Tạm tính", SUM],
                [None, "Giảm giá", 50],
                [None, "Đã đặt cọc", 400],
                [None, "Còn phải trả", {"formula": "=C4-C5-C6"}],
            ],
            [[("", 2, 3)]],
        ),
        # The same without numbers: what only reads other rows is a total.
        (
            [
                ["Khoản", "Số tiền"],
                ["Sân", 500],
                ["Cơm", 200],
                ["Cộng hạng mục", {"formula": "=SUM(B2:B3)"}],
                ["Dự phòng", {"formula": "=B4*10%"}],
                ["Thanh toán", {"formula": "=B4+B5"}],
            ],
            [[("", 2, 3)]],
        ),
        # A growth rate reads the month above beside its own.
        (
            [
                ["Tháng", "Doanh thu", "Tăng trưởng"],
                ["T1", 100, None],
                ["T2", 120, {"formula": "=(B3-B2)/B2"}],
                ["T3", 150, {"formula": "=(B4-B3)/B3"}],
                ["Tổng", {"formula": "=SUM(B2:B4)"}, None],
            ],
            [[("", 2, 4)]],
        ),
        # The profit beside what it comes from; an overview made of totals.
        (
            [
                ["Chỉ tiêu", "Số tiền"],
                ["Doanh thu", 100],
                ["Chi phí", 60],
                ["Lợi nhuận", {"formula": "=B2-B3"}],
            ],
            [[("", 2, 4)]],
        ),
        (
            [["Chỉ tiêu", "Số tiền"], ["Tổng thu", 9], ["Tổng chi", 7]],
            [[("", 2, 3)]],
        ),
        # Years as titles, a name that only waits for its amount, a company "Tổng".
        (
            [["Chỉ tiêu", 2024, 2025], ["Thu", 100, 120], ["Chi", 60, 70]],
            [[("", 2, 3)]],
        ),
        (
            [["Phòng", "Số tiền"], ["A", 12], ["Kho", None], ["C", 8], ["D", 9]],
            [[("", 2, 5)]],
        ),
        (
            [["Khách", "Nợ"], ["Tổng công ty Điện lực", 50], ["Hoa", 4]],
            [[("", 2, 3)]],
        ),
        # A line about the sheet above the titles.
        (
            [["Đơn vị tính:", "triệu"], ["Tháng", "Thu"], ["T1", 5], ["T2", 6]],
            [[("", 3, 4)]],
        ),
        # Two tables on one sheet.
        (
            [
                ["Khoản thu", "Số tiền"],
                ["Học phí", 50],
                ["Tài trợ", 20],
                [None, None],
                ["Khoản chi", "Số tiền"],
                ["Lương", 30],
                ["Thuê", 10],
            ],
            [[("", 2, 3)], [("", 6, 7)]],
        ),
    ],
)
def test_the_bars_are_the_things_of_the_list(rows, expected):
    assert runs(rows) == expected


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        # A dash in the first growth cell costs the month nothing.
        (
            [
                ["Tháng", "Thu", "Tăng"],
                ["T1", 5, "-"],
                ["T2", 6, {"formula": "=B3/B2"}],
            ],
            [[("", 2, 3)]],
        ),
        # A note that speaks of a sum or an average is no total; neither is a numbered item.
        (
            [["STT", "Khoản", "Tiền", "Ghi chú"]]
            + [[1, "Tổng vệ sinh", 5, None], [2, "Cơm", 6, "Trung bình 50k/người"]],
            [[("", 2, 3)]],
        ),
        # A forecast from the year before; a profit after two kinds of costs.
        (
            [["Năm", "Thu"], [2025, 100], [2026, {"formula": "=B2*1.1"}]]
            + [[2027, {"formula": "=B3*1.1"}]],
            [[("", 2, 4)]],
        ),
        (
            [["Chỉ tiêu", "Tiền"], ["Thu", 100], ["Lương", 30], ["Thuê", 20]]
            + [["Lợi nhuận", {"formula": "=B2-B3-B4"}]],
            [[("", 2, 5)]],
        ),
        # A note under the table, and an item whose price is a word.
        (
            [
                ["Khoản", "Tiền"],
                ["A", 1],
                ["B", 2],
                ["Tổng", SUM],
                ["Giá đã có VAT", None],
            ],
            [[("", 2, 3)]],
        ),
        (
            [
                ["Món", "Giá"],
                ["Trà", 5],
                ["Nước lọc", "Miễn phí"],
                ["Cam", 6],
                ["Bún", 9],
            ],
            [[("", 2, 2), ("", 4, 5)]],
        ),
    ],
)
def test_ordinary_rows_keep_their_bars(rows, expected):
    assert runs(rows) == expected


def test_rooms_written_as_numbers_name_the_rows_beside_notes():
    rows = [
        ["Phòng", "Tiền", "Ghi chú"],
        [101, 5, None],
        [102, 6, "Nợ"],
        [103, 7, None],
    ]
    _, held = held_by(book(rows))
    assert [*held["names"]][0] == "Bảng › Phòng" and [*held["values"]] == [
        "Bảng › Tiền"
    ]


def test_a_column_of_results_is_no_factor_of_itself():
    rows = [
        ["Nội dung", "Giá trị"],
        ["Số bánh", 200],
        ["Giá", 15],
        ["Thu", {"formula": "=B2*B3"}],
    ]
    rows += [["Chi", {"formula": "=B4*0.6"}]]
    chart = dict(type="column", names="Bảng › Nội dung", values=["Bảng › Giá trị"])
    assert drawn(book(rows), **chart)


def test_an_english_chart_has_an_english_title():
    found, held = held_by(book([["Month", "Rain"], ["Jan", 20], ["Feb", 35]]))
    one = dict(type="column", names="Bảng › Month", values=["Bảng › Rain"])
    charts, _ = plan_charts.specs(found, held, dict(charts=[one]), english=True)
    assert charts["Bảng"][0]["title"] == "Rain by month"


def test_a_chart_of_another_column_is_drawn_again(monkeypatch):
    """Live 2027-01-02: the average was asked for and the marks of one subject were drawn."""
    rows = [["Tên", "Toán", "Văn", "Điểm trung bình"]]
    rows += [
        ["An", 8, 7, {"formula": "=(B2+C2)/2"}],
        ["Bình", 6, 9, {"formula": "=(B3+C3)/2"}],
    ]
    plan = book(rows)
    plan["sheets"][0]["charts"] = [
        dict(type="column", data="B1:B3", categories="A2:A3")
    ]
    found, held = held_by(plan)
    asked = "Bảng điểm có biểu đồ cột điểm trung bình"
    assert plan_charts.misses(found, held, plan, asked)
    assert not plan_charts.misses(
        found, held, plan, "Bảng điểm có biểu đồ cột môn Toán"
    )
    plan["sheets"][0]["charts"][0]["data"] = "D1:D3"
    assert not plan_charts.misses(found, held, plan, asked)


def test_only_the_named_column_is_drawn():
    values = ["Kho › Nhập", "Kho › Xuất", "Kho › Tồn cuối kỳ"]
    answer = dict(charts=[dict(type="bar", values=values)])
    for request, kept in (
        ("thêm biểu đồ thanh ngang tồn cuối", values[2:]),
        ("biểu đồ nhập, xuất", values[:2]),
        ("thêm một biểu đồ", values),
        ("biểu đồ so sánh nhập với bán ra", values),
    ):
        assert sheet_charts.as_told(answer, request)["charts"][0]["values"] == kept


def test_a_sheet_for_a_chart_alone_and_a_double_chart_go():
    plan = book([["Phòng", "Tiền"], ["A", 5], ["B", 6]])
    one = dict(type="column", data="Bảng!B1:B3", categories="Bảng!A2:A3")
    plan["sheets"][0]["charts"] = [dict(one, data="B1:B3", categories="A2:A3")]
    plan["sheets"].append(
        dict(name="Biểu đồ", header=False, rows=[["Biểu đồ từng phòng"]], charts=[one])
    )
    kept = plan_charts.without_spare_charts(plan, validate_plan("xlsx", plan))
    assert [s["name"] for s in kept["sheets"]] == ["Bảng"]
    assert len(kept["sheets"][0]["charts"]) == 1
    # The only chart stays where the model put it.
    plan["sheets"][0]["charts"] = []
    assert plan_charts.without_spare_charts(plan, validate_plan("xlsx", plan)) is plan


def test_charts_lie_on_no_cells_and_on_no_other_chart():
    plan = book([["Phòng", "Tiền"], ["A", 5], ["B", 6]])
    chart = dict(type="column", data="B1:B3", categories="A2:A3")
    plan["sheets"][0]["charts"] = [dict(chart, anchor=at) for at in ("A1", "D3", "D12")]
    charts = validate_plan("xlsx", plan)["sheets"][0]["charts"]
    rows = sorted(int(c["anchor"][1:]) for c in charts)
    assert charts[1]["anchor"] == "D3" and all(c["anchor"][0] == "D" for c in charts)
    assert all(b - a >= 16 for a, b in zip(rows, rows[1:]))


def test_a_word_a_formula_compares_with_is_no_word_it_shows():
    sums = ['=SUMIF(Chi!B2:B9,"Ăn uống",Chi!C2:C9)', '=IF(B2="Nam",100,200)']
    assert all(plan_charts.is_figure({"formula": formula}) for formula in sums)
    assert not plan_charts.is_figure({"formula": '=IF(B2>7,"Đạt","Trượt")'})


def test_years_name_the_rows_beside_a_column_of_notes():
    rows = [["Năm", "Thu", "Ghi chú"], [2023, 10, "Dịch"], [2024, 15, None]]
    _, held = held_by(book(rows))
    assert [*held["names"]][0] == "Bảng › Năm" and [*held["values"]] == ["Bảng › Thu"]


def test_a_corner_without_a_title_still_names_the_rows():
    _, held = held_by(book([[None, "Q1", "Q2"], ["Thu", 5, 6], ["Chi", 3, 4]]))
    assert [*held["names"]] == ["Bảng › Tên"]
    assert [*held["values"]] == ["Bảng › Q1", "Bảng › Q2"]


def test_a_part_of_one_item_keeps_its_bar():
    rows = [
        ["STT", "Khoản", "Số tiền"],
        [None, "Địa điểm", None],
        [1, "Sân", 500],
        [None, "Ăn uống", None],
        [2, "Cơm", 200],
        [3, "Nước", 50],
    ]
    assert runs(rows) == [[("Địa điểm", 3, 3), ("Ăn uống", 5, 6)]]


def test_single_figures_stand_beside_those_of_their_unit():
    """500 con beside 30.000.000 đồng, and no profit, for "doanh thu, chi phí, lợi nhuận"."""
    given, step = "Số liệu đã cho", "Tính"
    rows = [
        ["Nội dung", "Giá trị", "Đơn vị", "Cách tính"],
        ["Số gà", 500, "con", given],
        ["Giá bán", 120000, "đồng", given],
        ["Doanh thu", {"formula": "=B2*B3"}, "đồng", step],
        ["Chi phí", {"formula": "=B3*9"}, "đồng", step],
        ["Lợi nhuận", {"formula": "=B4-B5"}, "đồng", step],
    ]
    _, held = held_by(book(rows))
    assert runs(rows) == [[("", 4, 6)]] and not held["parts"]


def test_a_line_total_stands_without_its_count_and_price():
    rows = [
        ["Hàng", "SL", "Giá", "Thành tiền"],
        ["Sơn", 2, 5, {"formula": "=B2*C2"}],
        ["Gạch", 3, 4, {"formula": "=B3*C3"}],
    ]
    every = ["Bảng › SL", "Bảng › Giá", "Bảng › Thành tiền"]
    (chart,) = drawn(book(rows), type="column", names="Bảng › Hàng", values=every)
    assert chart["data"] == "D1:D3"


def test_charts_without_room_are_told():
    found, held = held_by(parts())
    one = dict(names="Bảng › Khoản", values=["Bảng › Số tiền"], part=sheet_charts.ALL)
    answer = dict(wanted=True, charts=[dict(one, type=k) for k in ("column", "pie")])
    charts, left = plan_charts.specs(found, held, answer, room=3)
    assert [c["type"] for c in charts["Bảng"]] == ["column", "pie", "column"]
    (line,) = sheet_charts.undrawn(("line",), [dict(type="pie")])
    assert left == 1 and line.endswith("còn thiếu biểu đồ đường.")
    assert "còn 1 biểu đồ" in sheet_charts.undrawn((), [], left)[0]


def test_a_chart_moves_with_its_table_whatever_the_name_of_the_sheet():
    """Live 2027-01-02: "Danh sách!B2:B5" stayed while its table went two rows lower."""
    plan = book([["Lớp", "Số"], ["A", 25], ["B", 30]], name="Danh sách")
    for name in ("Danh sách", "'Danh sách'"):
        plan["sheets"][0]["charts"] = [
            dict(type="pie", data=f"{name}!B1:B3", categories=f"{name}!A2:A3")
        ]
        page, _ = document_tools.with_page(plan, "Tạo Excel có biểu đồ tròn")
        (chart,) = validate_plan("xlsx", page)["sheets"][0]["charts"]
        assert (chart["data"], chart["categories"]) == ("B3:B5", "A4:A5")


def test_rows_and_charts_are_told_by_their_place_in_the_file(monkeypatch):
    _, text, _, _ = made(monkeypatch, "cost", ASKED, COLUMN)
    assert "Dòng 3, tiêu đề cột" in text and "Dòng 4: 1 | Kế toán" in text
    assert "=SUM(C4:C5)" in text and "nhãn Bảng!B4:B5" in text


def test_a_planned_chart_goes_when_the_user_wants_none(monkeypatch):
    request, none = "Tạo Excel tiền từng phòng, không cần biểu đồ", dict(wanted=False)
    file, text, _, asked = made(
        monkeypatch, "free", request, none, decoded=with_own("bar")
    )
    assert len(asked) == 1 and not file["sheets"][0]["charts"]
    assert sheet_charts.NOT_DRAWN not in text


def test_the_user_reads_of_a_missing_chart_whoever_words_the_answer():
    told = f"Tệp: a.xlsx\n{sheet_charts.NO_PLACE}"
    answer = knowledge.with_notes("Tệp đã xong, có biểu đồ ở Sheet 2.", told)
    assert answer.endswith(sheet_charts.NO_PLACE)


def test_the_outcome_is_logged_without_the_request(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    made(monkeypatch, "cost", ASKED, COLUMN)
    (line,) = [
        r.getMessage() for r in caplog.records if "chat_tool_charts " in r.getMessage()
    ]
    assert "outcome=drawn" in line and "phòng" not in line


def test_a_kind_named_later_can_be_answered():
    words = "biểu đồ cột cho doanh thu, tròn cho số lượng"
    assert sheet_charts.named_kinds(words) == ("column",)
    assert sheet_charts.open_kinds(words) == ("column", "pie")
    assert sheet_charts.open_kinds("biểu đồ cột") == ("column",)


def test_a_refused_chart_is_not_told_as_missing(monkeypatch):
    request = "Tạo Excel tiền từng phòng, không cần biểu đồ"
    assert sheet_charts.is_refused(request)
    _, text, _, _ = made(monkeypatch, "free", request, TimeoutError())
    assert sheet_charts.NOT_DRAWN not in text


def test_a_list_without_titles_is_told():
    rows = [["Hội phí", "Thu", 6], ["Ủng hộ", "Thu", 2], ["Quà", "Chi", 3]]
    assert plan_charts.untitled(book(rows)) == ["Bảng"]
    assert not plan_charts.untitled(book([["Khoản", "Loại", "Tiền"], *rows]))
    assert not plan_charts.untitled(book([["Số gà", 5], ["Giá", 2], ["Thu", 10]]))


def test_the_axis_the_user_names_is_no_missing_column():
    rows = [["Năm", "Tháng", "Doanh thu"]]
    rows += [[year, month, 5] for year in (2025, 2026) for month in (1, 2)]
    plan = book(rows)
    plan["sheets"][0]["charts"] = [dict(type="line", data="C1:C5", categories="B2:B5")]
    found, held = held_by(plan)
    assert "Bảng › Tháng" in held["names"]
    assert not plan_charts.misses(found, held, plan, "biểu đồ doanh thu theo tháng")


def test_quarters_side_by_side_are_figures():
    rows = [
        ["Sản phẩm", "Quý 1", "Quý 2", "Ngày công"],
        ["Gạo", 5, 6, 7],
        ["Muối", 8, 9, 3],
    ]
    _, held = held_by(book(rows))
    assert {label.split(" › ")[-1] for label in held["values"]} == {*rows[0][1:]}


def wages(chart="Biểu đồ"):
    """The plan of 2027-01-02: a second sheet copied the table and drew the wrong columns."""
    titles = ["Tên nhân viên", "Lương ngày", "Số ngày làm", "Tổng lương"]
    people = [("Mai", 320_000, 25), ("Dũng", 360_000, 23), ("Hạnh", 290_000, 26)]
    rows = [[*one, {"formula": f"=B{n}*C{n}"}] for n, one in enumerate(people, 2)]
    plan = book([titles, *rows, ["Tổng cộng", None, None, "=SUM(D2:D4)"]], "Bảng lương")
    drawn_ = dict(type="column", data="B1:C4", categories="A2:A4")
    copied = [[*one, one[1] * one[2]] for one in people]
    plan["sheets"].append(
        dict(name=chart, header=True, rows=[titles, *copied], charts=[drawn_])
    )
    return plan


WAGES = "Lập bảng lương Excel, tổng quỹ lương, kèm biểu đồ cột lương từng người"


def test_wages_of_a_day_are_not_the_wages():
    plan = wages()
    found, held = held_by(plan)
    for request in (WAGES, WAGES + " nhé", "Bảng lương kèm biểu đồ cột"):
        assert plan_charts.misses(found, held, plan, request)
    for request in ("biểu đồ cột lương ngày", "biểu đồ số ngày làm"):
        assert not plan_charts.misses(found, held, plan, request)
    plan["sheets"][1]["charts"][0]["data"] = "D1:D4"
    assert not plan_charts.misses(found, held, plan, WAGES)


def test_a_count_is_no_wage():
    """Without its marks "số lượng" ends like "lương"."""
    assert not sheet_charts.sum_is_told("Bảng › Tổng lương", "biểu đồ số lượng")
    assert sheet_charts.sum_is_told("Bảng › Tổng lương", "biểu đồ lương từng người")
    assert sheet_charts.sum_is_told("Bảng › Tổng doanh thu", "bieu do doanh thu")


def test_the_copied_sheet_goes_with_its_chart():
    plan = wages()
    found, _ = held_by(plan)
    bare, kept = plan_charts.without_copies(plan, found)
    assert [sheet["name"] for sheet in bare["sheets"]] == ["Bảng lương"]
    assert [table["sheet"] for table in kept] == ["Bảng lương"]
    # A sheet with a name of its own, or one a formula reads, stays.
    plan = wages("Tháng 12")
    assert plan_charts.without_copies(plan, held_by(plan)[0])[0] == plan
    plan = wages()
    plan["sheets"][0]["rows"][1][3] = {"formula": "='Biểu đồ'!B2*C2"}
    assert plan_charts.without_copies(plan, held_by(plan)[0])[0] == plan


def test_a_right_chart_is_left_alone():
    """A tax is no result of the amount it is taken of, and a price may be what is meant."""
    titles = ["Món", "Số lượng", "Đơn giá", "Thành tiền", "Thuế VAT"]
    rows = [
        [name, 5, 9, {"formula": f"=B{n}*C{n}"}, {"formula": f"=D{n}*8%"}]
        for n, name in enumerate(("Phở", "Bún"), 2)
    ]
    plan = book([titles, *rows])
    for data, request in (
        ("D1:D3", "bảng bán hàng có cột thuế VAT 8%, kèm biểu đồ cột"),
        ("C1:C3", "kèm biểu đồ cột so sánh giá bán từng món"),
        ("B1:B3", "kèm biểu đồ cột số suất bán được"),
    ):
        plan["sheets"][0]["charts"] = [
            dict(type="column", data=data, categories="A2:A3")
        ]
        found, held = held_by(plan)
        assert not plan_charts.misses(found, held, plan, request), request


def test_a_summary_is_no_copy():
    """One row for each dish, from the rows of every day."""
    titles = ["Món", "Số lượng", "Doanh thu"]
    days = [["Phở", 5, 50], ["Bún", 4, 40], ["Phở", 6, 60], ["Bún", 2, 20]]
    plan = book([titles, *days], "Bán hàng")
    summary = [
        [
            name,
            *(
                {"formula": f"=SUMIF('Bán hàng'!A:A,A{n},'Bán hàng'!{c}:{c})"}
                for c in "BC"
            ),
        ]
        for n, name in enumerate(("Phở", "Bún"), 2)
    ]
    plan["sheets"].append(
        dict(name="Biểu đồ doanh thu", header=True, rows=[titles, *summary])
    )
    assert plan_charts.without_copies(plan, held_by(plan)[0])[0] == plan


@pytest.mark.parametrize(
    ("request_", "apart"),
    [
        ("Lập file Excel 2 sheets: bảng lương và biểu đồ cột", True),
        ("có worksheet riêng vẽ biểu đồ", True),
        ("biểu đồ nằm ở trang riêng", True),
        ("bảng lương thợ trang trí, kèm biểu đồ cột", False),
    ],
)
def test_a_sheet_of_its_own_for_the_chart(request_, apart):
    assert bool(chart_files.APART.search(chart_files.fold(request_))) is apart


def test_a_chart_of_names_is_drawn_again():
    plan = wages()
    plan["sheets"] = plan["sheets"][:1]
    plan["sheets"][0]["rows"][0][3] = "Tổng lương (nghìn)"
    plan["sheets"][0]["charts"] = [
        dict(type="column", data="A3:A4", categories="A3:A4")
    ]
    found, held = held_by(plan)
    assert plan_charts.misses(found, held, plan, "kèm biểu đồ cột")
    label = "Bảng › Tổng lương (nghìn)"
    assert sheet_charts.sum_is_told(label, "biểu đồ cột lương từng người")


def test_what_a_count_and_a_price_come_to_is_drawn():
    """Measured 2027-01-02: cups beside prices, and not the sales."""
    titles = ["Món", "Số lượng", "Đơn giá", "Thành tiền"]
    rows = [
        [name, 140, 45_000, {"formula": f"=B{n}*C{n}"}]
        for n, name in enumerate(("Phở", "Bún"), 2)
    ]
    _, held = held_by(book([titles, *rows]))
    both = ["Bảng › Số lượng", "Bảng › Đơn giá"]
    answer = dict(charts=[dict(type="column", names="Bảng › Món", values=both)])

    def shown(request):
        return sheet_charts.as_told(answer, request, held)["charts"][0]["values"]

    assert shown("có dòng tổng và biểu đồ cột") == ["Bảng › Thành tiền"]
    assert shown("biểu đồ cột số lượng và đơn giá") == both


def test_the_sum_asked_for_is_the_last_row():
    plan = wages()
    plan["sheets"] = plan["sheets"][:1]
    rows = plan["sheets"][0]["rows"]
    rows.pop()
    found = plan_charts.with_asked_total(plan, "Tính lương, tổng quỹ lương")
    last = found["sheets"][0]["rows"][-1]
    assert last[0]["value"] == "Tổng cộng" and last[3]["formula"] == "=SUM(D2:D4)"
    assert validate_plan("xlsx", found) and len(rows) == 4
    assert plan_charts.with_asked_total(found, "tổng quỹ lương") is found
    for other in ("Bảng lương tổng hợp", "Bảng lương của tổng công ty", "Bảng lương"):
        assert plan_charts.with_asked_total(plan, other) is plan


def goods(*more, price="Đơn giá", result="Thành tiền"):
    rows = [
        [name, 140, 45_000, {"formula": f"=B{n}*C{n}"}, *(f(n) for _, f in more)]
        for n, name in enumerate(("Phở", "Bún", "Cơm"), 2)
    ]
    titles = ["Món", "Số lượng", price, result, *(title for title, _ in more)]
    return book([titles, *rows])


@pytest.mark.parametrize(
    "request_",
    [
        "thể hiện số lượng bán của từng món bằng biểu đồ cột",
        "an Excel file with a column chart of cups sold",
        "kèm biểu đồ cột món bán chạy nhất",
    ],
)
def test_a_count_named_in_any_way_stays_on_the_chart(request_):
    plan = goods()
    plan["sheets"][0]["charts"] = [
        dict(type="column", data="B2:B4", categories="A2:A4")
    ]
    found, held = held_by(plan)
    assert not plan_charts.misses(found, held, plan, request_)
    one = ["Bảng › Số lượng"]
    answer = dict(charts=[dict(type="column", names="Bảng › Món", values=one)])
    told = sheet_charts.as_told(answer, request_, held)
    assert told["charts"][0]["values"] == one


def test_income_and_costs_stay_together():
    rows = [[f"Tháng {n}", 9 * n, 4 * n] for n in (1, 2, 3)]
    _, held = held_by(book([["Tháng", "Tổng thu", "Chi phí"], *rows]))
    both = ["Bảng › Tổng thu", "Bảng › Chi phí"]
    answer = dict(charts=[dict(type="column", names="Bảng › Tháng", values=both)])
    told = sheet_charts.as_told(answer, "kèm biểu đồ cột thu chi từng tháng", held)
    assert told["charts"][0]["values"] == both


@pytest.mark.parametrize(
    ("plan", "request_"),
    [
        (goods(("Hạng", lambda n: {"formula": f"=RANK(D{n},D:D)"})), "tính tổng"),
        (goods(), "Lập bảng, không cần dòng tổng"),
        (goods(), "Payroll sheet without a total row"),
        (goods(), "So sánh báo giá ba nhà, tính tổng tiền của từng bên"),
        (goods(result="Giá bán"), "bảng giá, có tổng"),
        (goods(("Thuế", lambda n: {"formula": f"=D{n}*0.1"})), "có dòng tổng"),
        (
            book(goods()["sheets"][0]["rows"] + [["Cộng tiền hàng", None, None, 9e6]]),
            "có dòng tổng",
        ),
    ],
)
def test_no_sum_where_it_would_be_wrong(plan, request_):
    assert plan_charts.with_asked_total(plan, request_) is plan


def test_a_sum_reaches_what_is_made_of_the_result():
    """ "Tổng cộng" under the electricity alone was read as the whole rent."""
    plan = goods(
        ("Tiền phòng", lambda n: 2_000_000),
        ("Tổng tiền", lambda n: {"formula": f"=D{n}+E{n}"}),
    )
    last = plan_charts.with_asked_total(plan, "có dòng tổng")["sheets"][0]["rows"][-1]
    assert last[3]["formula"] == "=SUM(D2:D4)" and last[5]["formula"] == "=SUM(F2:F4)"
    assert last[1] is last[4] is None


def test_a_comment_under_a_copied_table_is_kept():
    plan = wages()
    found = plan_charts.tables(plan)
    assert len(plan_charts.without_copies(plan, found)[0]["sheets"]) == 1
    plan["sheets"][1]["rows"] += [[None], ["Nhận xét: Dũng có lương cao nhất"]]
    found = plan_charts.tables(plan)
    assert len(plan_charts.without_copies(plan, found)[0]["sheets"]) == 2


def test_a_sheet_for_a_chart_reads_the_column_of_its_title():
    """Measured twice 2027-01-02: “Tổng lương” of the second sheet read the days."""
    plan = wages()
    rows = [["Tên nhân viên", "Tổng lương"]]
    rows += [[w, {"formula": f"='Bảng lương'!C{n}"}] for n, w in enumerate("ABC", 2)]
    plan["sheets"][1]["rows"] = rows
    found = plan_charts.with_right_sources(plan)["sheets"][1]["rows"]
    assert [row[1]["formula"] for row in found[1:]] == [
        f"='Bảng lương'!D{n}" for n in (2, 3, 4)
    ]
    rows[0][1] = "Công"
    assert plan_charts.with_right_sources(plan) is plan


def test_charts_that_do_not_show_the_wages_are_drawn_again():
    plan = wages()
    first = plan["sheets"][0]
    for data in ("B4:D4", "B2:B4", "B2:D4"):
        # One person in three columns, and the wage of a day beside the right chart.
        first["charts"] = [
            dict(type="column", data=data, categories="A2:A4"),
            dict(type="column", data="D2:D4", categories="A2:A4"),
        ]
        alone = dict(plan, sheets=[first])
        found, held = held_by(alone)
        assert plan_charts.misses(found, held, alone, WAGES)
    first["charts"] = first["charts"][1:]
    found, held = held_by(dict(plan, sheets=[first]))
    assert not plan_charts.misses(found, held, dict(plan, sheets=[first]), WAGES)


def test_a_sum_is_added_beside_a_sheet_for_the_chart():
    plan = wages()
    plan["sheets"][0]["rows"].pop()
    found = plan_charts.with_asked_total(plan, WAGES)
    assert found["sheets"][0]["rows"][-1][3]["formula"] == "=SUM(D2:D4)"


def test_figures_said_over_in_every_row_are_a_fault():
    """Measured 2027-01-02: four classes had the pupils of all four."""
    counts = [25, 30, 18, 22]
    titles = ["Lớp", *(f"Lớp {name}" for name in "ABCD")]
    plan = book([titles, *([name, *counts] for name in "ABCD")])
    assert plan_charts.said_over(plan) == ["Bảng"]
    plan["sheets"][0]["rows"][2][1] = 26
    assert plan_charts.said_over(plan) == []
    same = [["Tên", "Ngày", "Giờ", "Ca"], *([n, 26, 8, 2] for n in ("Mai", "An", "Hà"))]
    assert plan_charts.said_over(book(same)) == []


def test_marks_drawn_over_other_marks_are_drawn_again():
    """Measured 2027-01-02: the marks of one subject stood over those of another."""
    titles = ["Tên học sinh", "Toán", "Văn", "Điểm trung bình"]
    marks = [("An", 8, 7), ("Bình", 6, 9), ("Chi", 9, 8)]
    rows = [
        [*one, {"formula": f"=AVERAGE(B{n}:C{n})"}] for n, one in enumerate(marks, 2)
    ]
    plan = book([titles, *rows], "Bảng điểm")
    right = dict(type="column", data="D2:D4", categories="A2:A4")
    plan["sheets"][0]["charts"] = [dict(right, data="C2:C4", categories="B2:B4"), right]
    found, held = held_by(plan)
    request = "bảng điểm có biểu đồ cột điểm trung bình"
    assert plan_charts.misses(found, held, plan, request)
    plan["sheets"][0]["charts"] = [right]
    assert not plan_charts.misses(found, held, plan, request)


def test_wages_under_another_name_are_still_the_wages():
    """Measured 2027-01-02: “Lương thực lĩnh” is what "lương từng người" means."""
    plan = wages()
    first = plan["sheets"][0]
    first["rows"][0] = ["Họ tên", "Lương ngày (đ)", "Số ngày", "Lương thực lĩnh (đ)"]
    alone = dict(plan, sheets=[first])
    chart = dict(type="column", categories="A2:A4")
    first["charts"] = [dict(chart, data="B2:B4"), dict(chart, data="C2:C4")]
    found, held = held_by(alone)
    assert plan_charts.misses(found, held, alone, WAGES)
    first["charts"] = [dict(chart, data="D2:D4")]
    assert not plan_charts.misses(found, held, alone, WAGES)


def test_the_stock_left_is_what_the_next_month_begins_with():
    """Found by review 2027-01-02: “Tồn đầu” of month 2 was turned to that of month 1."""
    titles = ["Hàng", "Tồn đầu", "Nhập", "Tồn cuối"]
    first = [
        [n, 10, 5, {"formula": f"=B{i}+C{i}"}] for i, n in ((2, "Gạo"), (3, "Muối"))
    ]
    after = [
        [n, {"formula": f"='Tháng 1'!D{i}"}, 7, {"formula": f"=B{i}+C{i}"}]
        for i, n in ((2, "Gạo"), (3, "Muối"))
    ]
    plan = book([titles, *first], "Tháng 1")
    plan["sheets"].append(dict(name="Tháng 2", header=True, rows=[titles, *after]))
    assert plan_charts.with_right_sources(plan) is plan


def test_a_share_is_no_result_of_a_count_and_a_price():
    titles = ["Nhân viên", "Chỉ tiêu", "Thực hiện", "Tỷ lệ (%)"]
    rows = [
        [n, 100, 81, {"formula": f"=C{i}/B{i}*100"}] for i, n in enumerate("ABC", 2)
    ]
    plan = book([titles, *rows])
    chart = dict(type="column", data="B1:C4", categories="A2:A4")
    plan["sheets"][0]["charts"] = [chart]
    found, held = held_by(plan)
    assert not plan_charts.misses(found, held, plan, "bảng KPI kèm biểu đồ cột")
    assert plan_charts.with_asked_total(plan, "bảng KPI, tính tổng") is plan


def test_right_charts_stay():
    """Found by review 2027-01-02: a digit in the name of the sheet, and a second chart."""
    titles = ["Món", "Số lượng", "Đơn giá", "Doanh thu"]
    rows = [[n, 10, 5000, {"formula": f"=B{i}*C{i}"}] for i, n in enumerate("ABC", 2)]
    plan = book([titles, *rows], "Bán T12")
    bars = dict(type="column", data="'Bán T12'!D2:D4", categories="'Bán T12'!A2:A4")
    plan["sheets"][0]["charts"] = [bars]
    found, held = held_by(plan)
    assert not plan_charts.misses(found, held, plan, "kèm biểu đồ cột doanh thu")
    plan["sheets"][0]["charts"] = [dict(bars, categories="A1:A4")]
    assert not plan_charts.misses(found, held, plan, "kèm biểu đồ cột doanh thu")
    plan["sheets"][0]["charts"] = [bars, dict(bars, type="pie", data="B2:B4")]
    request = "Vẽ biểu đồ cột doanh thu từng món. Thêm một biểu đồ tròn số lượng bán."
    assert not plan_charts.misses(found, held, plan, request)


def test_a_chart_of_the_small_summary_below_stays():
    titles = ["Khoản chi", "Nhóm", "Số tiền"]
    rows = [["Gạo", "Ăn", 300], ["Xăng", "Đi lại", 200], ["Rau", "Ăn", 100]]
    below = [
        [None],
        ["Nhóm", "Tổng tiền"],
        ["Ăn", {"formula": "=SUMIF(B2:B4,A7,C2:C4)"}],
    ]
    below.append(["Đi lại", {"formula": "=SUMIF(B2:B4,A8,C2:C4)"}])
    plan = book([titles, *rows, *below])
    plan["sheets"][0]["charts"] = [dict(type="pie", data="B7:B8", categories="A7:A8")]
    found, held = held_by(plan)
    request = "bảng chi tiêu kèm biểu đồ tròn theo nhóm"
    assert not plan_charts.misses(found, held, plan, request)


def test_the_same_sessions_every_week_are_no_fault():
    titles = ["Tuần", "Buổi 1", "Buổi 2", "Buổi 3"]
    rows = [[f"Tuần {n}", 3, 5, 7] for n in (1, 2, 3)]
    assert plan_charts.said_over(book([titles, *rows])) == []


def test_a_result_beside_its_price_and_count_is_drawn_alone():
    """Measured 2027-01-02: 120 units and 3.500 đồng stood beside 420.000 đồng."""
    titles = ["Phòng", "Số điện", "Giá", "Tiền phải trả"]
    rows = [[n, 120, 3500, {"formula": f"=B{i}*C{i}"}] for i, n in enumerate("ABC", 2)]
    plan = book([titles, *rows])
    plan["sheets"][0]["charts"] = [
        dict(type="column", data="B1:D4", categories="A2:A4")
    ]
    found, held = held_by(plan)
    assert plan_charts.misses(found, held, plan, "có tổng và biểu đồ cột")


def test_a_chart_of_names_or_of_the_total_is_drawn_anew():
    """Measured 2027-01-02: the departments were a series of their own, with the total row."""
    rows = [["Phòng", "Số tiền"], ["Kho", 93], ["Kế toán", 120], ["Kỹ thuật", 77]]
    rows.append(["Tổng cộng", {"formula": "=SUM(B2:B4)"}])
    wish = "có dòng tổng cộng và một biểu đồ cột"
    for data, names, wrong in (
        ("A2:B5", None, True),
        ("B2:B5", "A2:A5", True),
        ("B1:B4", "A2:A4", False),
    ):
        plan = book(rows)
        plan["sheets"][0]["charts"] = [dict(type="column", data=data, categories=names)]
        found, held = held_by(plan)
        assert plan_charts.misses(found, held, plan, wish) is wrong, data


def test_two_factors_in_one_chart_are_drawn_anew_beside_a_right_one():
    """Measured 2027-01-02: wage of a day and days on one sheet, the wages on another."""
    titles = ["Tên", "Lương ngày", "Số ngày", "Lương thực tế"]
    rows = [[n, 320, 25, {"formula": f"=B{i}*C{i}"}] for i, n in enumerate("ABC", 2)]
    plan = book([titles, *rows])
    plan["sheets"][0]["charts"] = [
        dict(type="column", data="B1:C4", categories="A2:A4"),
        dict(type="column", data="D1:D4", categories="A2:A4"),
    ]
    found, held = held_by(plan)
    assert plan_charts.misses(found, held, plan, "kèm biểu đồ cột lương từng người")


RIGHT_CHARTS = {
    "quarters side by side": (
        [["Chi nhánh", "Quý 1", "Quý 2"], ["Hà Nội", 120, 135], ["Đà Nẵng", 80, 85]],
        [("line", "A2:C3", "B1:C1")],
        "kèm biểu đồ đường doanh thu theo quý",
    ),
    "names in the range and as names": (
        [["Tháng", "Thu", "Chi"], ["Tháng 1", 50, 40], ["Tháng 2", 55, 42]],
        [("column", "A1:C3", "A2:A3")],
        "Bảng thu chi kèm biểu đồ cột",
    ),
    "a target beside what was reached": (
        [["Nhân viên", "Chỉ tiêu", "Thực hiện", "Thưởng"]]
        + [
            [n, 100, 90 + i, {"formula": f"=IF(C{i}>=B{i},C{i}*5%,0)"}]
            for i, n in enumerate(("Mai", "Dũng", "Hạnh"), 2)
        ],
        [("column", "B1:C4", "A2:A4")],
        "Bảng KPI kèm biểu đồ cột",
    ),
    "rooms by their numbers": (
        [["Khách thuê", "Phòng", "Tiền thuê"], ["Mai", 101, 25], ["Dũng", 102, 27]],
        [("column", "C1:C3", "B2:B3")],
        "Bảng tiền thuê kèm biểu đồ cột",
    ),
    "a cost named total": (
        [["Khoản", "Tiền"], ["Thuê sân", 5], ["Đồ ăn", 12], ["Tổng vệ sinh", 2]],
        [("column", "B1:B4", "A2:A4")],
        "Dự toán kèm biểu đồ cột",
    ),
    "the marks that a total adds up": (
        [["Họ tên", "Toán", "Văn", "Anh", "Tổng điểm"]]
        + [
            [n, 8, 7, 6, {"formula": f"=SUM(B{i}:D{i})"}]
            for i, n in enumerate("ABC", 2)
        ],
        [("column", "B1:D4", "A2:A4")],
        "Làm bảng điểm, kèm biểu đồ cột điểm các môn của từng học sinh",
    ),
    "what came in, went out and is left": (
        [["Mặt hàng", "Nhập", "Xuất", "Tồn cuối", "Đơn giá", "Giá trị tồn"]]
        + [
            [n, 9, 4, {"formula": f"=B{i}-C{i}"}, 20, {"formula": f"=D{i}*E{i}"}]
            for i, n in enumerate(("Gạo", "Muối", "Đường"), 2)
        ],
        [("column", "B1:D4", "A2:A4")],
        "Lập bảng nhập xuất tồn kho 3 mặt hàng, kèm biểu đồ cột",
    ),
    "the rates to compare": (
        [["Ngân hàng", "Số tiền gửi", "Lãi suất", "Tiền lãi"]]
        + [[n, 100, 0.05, {"formula": f"=B{i}*C{i}"}] for i, n in enumerate("ABC", 2)],
        [("column", "C1:C4", "A2:A4")],
        "So sánh lãi suất tiết kiệm của 3 ngân hàng khi gửi 100 triệu, kèm biểu đồ cột",
    ),
    "two shapes": (
        [["Món", "Số lượng", "Đơn giá", "Doanh thu"]]
        + [[n, 9, 45, {"formula": f"=B{i}*C{i}"}] for i, n in enumerate("ABC", 2)],
        [("column", "D1:D4", "A2:A4"), ("pie", "B1:B4", "A2:A4")],
        "Vẽ biểu đồ cột doanh thu từng món. Thêm một hình tròn cho số lượng bán.",
    ),
}


@pytest.mark.parametrize("case", RIGHT_CHARTS)
def test_a_right_chart_is_not_drawn_anew(case):
    """Review 2027-01-02: each of these was thrown away by a rule meant for another fault."""
    rows, charts, wish = RIGHT_CHARTS[case]
    plan = book(rows)
    plan["sheets"][0]["charts"] = [
        dict(type=kind, data=data, categories=names) for kind, data, names in charts
    ]
    found, held = held_by(plan)
    assert not plan_charts.misses(found, held, plan, wish)


@pytest.mark.asyncio
async def test_a_sheet_goes_with_the_chart_it_was_made_for(monkeypatch):
    """Measured 2027-01-02: its wrong chart was drawn anew on the table, its title stayed."""
    rows = [[n, 320, 25, {"formula": f"=B{i}*C{i}"}] for i, n in enumerate("ABC", 2)]
    plan = book([["Tên", "Lương ngày", "Số ngày", "Tổng lương"], *rows])
    chart = dict(type="column", data="Bảng!B1:B4", categories="Bảng!A2:A4")
    plan["sheets"].append(
        dict(name="Biểu đồ lương", header=False, rows=[["So sánh"]], charts=[chart])
    )
    found, held = held_by(plan)
    (name,) = held["names"]
    answer = dict(type="column", names=name, values=["Bảng › Tổng lương"])

    class Planner:
        async def plan(self, messages, **more):
            return json.dumps(dict(wanted=True, charts=[answer])), None

    monkeypatch.setattr(document_tools, "planner", lambda tools: Planner())
    wish = "Lập bảng lương, kèm biểu đồ cột lương từng người"
    call = SimpleNamespace(
        identifier="t",
        argument=wish,
        owner_text=wish,
        messages=[dict(role="user", content=wish)],
    )
    tools = SimpleNamespace(clock=lambda: None)
    checked = validate_plan("xlsx", plan)
    shown, _, added, _ = await chart_files.with_asked_charts(tools, call, plan, checked)
    assert added and [sheet["name"] for sheet in shown["sheets"]] == ["Bảng"]
    assert [c["data"] for c in shown["sheets"][0]["charts"]] == ["D1:D4"]
