"""A chart the user asks for is drawn on every workbook, or its absence is told (ADR-240 §6)."""

import asyncio
import datetime
import json
import logging
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import document_tools, knowledge, sheet_files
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
