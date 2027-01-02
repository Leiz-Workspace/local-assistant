"""Shades, open rows, rewritten passages and list pages of an edited file (ADR-253)."""

import asyncio
import io
import json

import pytest

from apps.harness import edit_colors, edit_plan_checks, edit_plan_tool, edit_rewrite
from src.application.services.file_claim_guard import fold

edit_plan_tool.use_library()


@pytest.mark.parametrize(
    ("said", "code", "shaded"),
    [
        ("chữ tiêu đề màu xanh đậm", "#0000FF", "#000080"),
        ("nền vàng nhạt", "#FFFF00", "#FFFFB8"),
        ("chữ màu xanh", "#0000FF", "#0000FF"),
        ("in đậm chữ màu đỏ", "#FF0000", "#FF0000"),
        ("chữ đỏ đậm, nền vàng nhạt", "#FF0000", "#FF0000"),
    ],
)
def test_the_shade_is_the_one_the_user_says(said, code, shaded):
    assert edit_colors.as_shaded(code, said) == shaded


def deck():
    from pptx import Presentation
    from pptx.dml.color import RGBColor

    book = Presentation()
    for title, layout in (("Bìa", 0), ("Mục tiêu", 1), ("Liên hệ", 1)):
        page = book.slides.add_slide(book.slide_layouts[layout])
        page.shapes.title.text = title
    fill = book.slides[2].background.fill
    fill.solid()
    fill.fore_color.rgb = RGBColor(0x5A, 0x2A, 0x1E)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def test_titles_get_their_color_on_every_page_and_stay_readable():
    look = {"op": "style_shape", "shape": "ph0", "color": "#0000FF"}
    ops = [{**look, "slide": 1}, {**look, "slide": 2}]
    said = "chữ tiêu đề màu xanh đậm"
    made = edit_colors.right_colors(ops, "pptx", deck(), said)
    assert [(op["slide"], op["color"]) for op in made[:2]] == [
        (0, "#000080"),
        (1, "#000080"),
    ]
    # Dark blue can not be read on the brown page.
    assert made[2]["color"] == "#B8B8FF"
    one = "chữ tiêu đề trang 2 màu xanh"
    assert len(edit_colors.right_colors(ops[:1], "pptx", deck(), one)) == 1


def test_a_new_page_can_come_from_the_layout_for_lists():
    import aevra_office
    from pptx import Presentation

    book = Presentation(io.BytesIO(deck()))
    aevra_office.list_slide(book, 1)
    page = book.slides[2]
    assert len(book.slides) == 4 and page.slide_layout.name == "Title and Content"
    assert {p.placeholder_format.idx for p in page.placeholders} >= {0, 1}


def health():
    """Rows that wait for a day: their formulas are there, nothing else is."""
    cells = {("S", "A7"): "Ngày", ("S", "B7"): "Cân nặng", ("S", "C7"): "BMI"}
    cells |= {("S", "C8"): "kg/m2"}
    cells |= {("S", f"C{row}"): f"=B{row}/2" for row in range(9, 12)}
    return edit_plan_checks.FileFacts(cells=cells, heads={"S": 7}, widths={"S": 3})


def test_a_day_goes_into_the_first_row_that_waits_for_it():
    row = {"op": "insert_row", "sheet": "S", "at": 9, "values": ["01/01/2027", "", ""]}
    weight = {"op": "set_cell", "sheet": "S", "cell": "B9", "value": 62.5}
    steps = {"op": "set_cell", "sheet": "S", "cell": "D9", "value": 8000}
    column = {"op": "add_column", "sheet": "S", "header": "Số bước"}
    ops = [column, row, weight, steps]
    made = edit_plan_checks.into_open_row(ops, health(), "ngày 1 nặng 62,5 kg")
    assert made[0] == column
    assert [(op["cell"], op["value"]) for op in made[1:]] == [
        ("A9", "01/01/2027"),
        ("B9", 62.5),
        ("D9", 8000),
    ]
    said = "thêm một dòng ở trên cùng"
    assert edit_plan_checks.into_open_row(ops, health(), said) == ops


class Core:
    def __init__(self, *texts):
        self.texts = list(texts)

    async def plan(self, messages, *, schema, temperature):
        assert temperature > 0 and schema["properties"]["texts"]["minItems"] == 2
        assert "viết vui hơn" in messages[0]["content"]
        return json.dumps({"texts": self.texts}), {}


def test_passages_that_were_only_copied_are_written_anew():
    facts = edit_plan_checks.FileFacts({0: "Mở đầu", 1: "Bà khóc.", 2: "– Tạm biệt."})
    ops = [
        {"op": "set_text", "where": {"block": n}, "text": facts.places[n]}
        for n in (1, 2)
    ]
    said = "đoạn kết buồn quá, viết vui hơn"
    made = asyncio.run(
        edit_rewrite.rewritten(Core("Bà cười.", "– Tạm biệt."), ops, facts, said)
    )
    assert made == [{"op": "set_text", "where": {"block": 1}, "text": "Bà cười."}]
    same = Core("Bà khóc.", "– Tạm biệt.")
    assert asyncio.run(edit_rewrite.rewritten(same, ops, facts, said)) is None
    other = [*ops, {"op": "delete_block", "start": 0}]
    assert asyncio.run(edit_rewrite.rewritten(None, other, facts, said)) is None


def test_a_bare_day_is_a_date_of_the_month_of_the_file():
    op = {"op": "set_cell", "sheet": "S", "cell": "A9", "value": "Ngày 1"}
    (made,) = edit_plan_checks.full_days([op], health(), "Theo dõi tháng 1-2027.xlsx")
    assert made["value"] == "01/01/2027"
    assert edit_plan_checks.full_days([op], health(), "Theo dõi.xlsx") == [op]
    weight = {**op, "cell": "B9", "value": 5}
    assert edit_plan_checks.full_days([weight], health(), "tháng 1-2027") == [weight]


def test_the_passage_to_write_anew_is_the_one_core_names():
    words = "một hai ba bốn năm sáu bảy tám chín mười " * 5
    facts = edit_plan_checks.FileFacts({0: "Tên", 1: words, 2: words, 3: "", 4: words})
    assert edit_rewrite.is_prose(facts)
    assert not edit_rewrite.is_prose(edit_plan_checks.FileFacts({0: "Đơn", 1: words}))
    answer = {"rewrite": True, "first": 2, "last": 4}
    ops = edit_rewrite.part_named(answer, facts)
    assert [op["where"]["block"] for op in ops] == [2, 4]
    assert edit_rewrite.part_named({**answer, "rewrite": False}, facts) is None
    assert edit_rewrite.part_named({**answer, "first": 9, "last": 9}, facts) is None


def test_the_day_is_the_one_the_user_says_and_numbers_are_numbers():
    facts, name = health(), "Theo dõi tháng 1-2027.xlsx"
    tenth = {"op": "set_cell", "sheet": "S", "cell": "A10", "value": "10/01/2027"}
    said = "ngày 2 nặng 62,2 đi 10.500 bước"
    (made,) = edit_plan_checks.full_days([tenth], facts, name, said)
    assert made["value"] == "02/01/2027"
    assert edit_plan_checks.full_days([tenth], facts, name, "nặng 62,2") == [tenth]
    two = "ngày 2 nặng 62, ngày 10 nặng 61"
    assert edit_plan_checks.full_days([tenth], facts, name, two) == [tenth]
    ops = [
        {"op": "set_cell", "sheet": "S", "cell": "B10", "value": value}
        for value in ("62.5", "10.500", "8000", "0912345678", "P101")
    ]
    made = edit_plan_checks.real_numbers(ops, facts)
    assert [op["value"] for op in made] == [62.5, 10500, 8000, "0912345678", "P101"]


def test_a_new_title_keeps_the_capitals_of_the_old_one():
    facts = edit_plan_checks.FileFacts({0: "BẾP QUẠT", 1: "Bà Cúc bán bánh."})
    op = {"op": "set_text", "where": {"block": 0}, "text": "Chuyến tàu cuối ngày"}
    said = "đặt lại tên truyện hay hơn"
    (made,) = edit_plan_checks.kept_capitals([op], facts, said)
    assert made["text"] == "CHUYẾN TÀU CUỐI NGÀY"
    typed = "đổi tên truyện thành Chuyến tàu cuối ngày"
    assert edit_plan_checks.kept_capitals([op], facts, typed) == [op]
    line = {**op, "where": {"block": 1}}
    assert edit_plan_checks.kept_capitals([line], facts, said) == [line]


def pay():
    names = ("STT", "Họ và tên", "Số giờ thường", "Phụ cấp, thưởng")
    cells = {("L", f"{letter}5"): name for letter, name in zip("ABCD", names)}
    cells |= {("L", f"A{row}"): row - 5 for row in range(6, 11)}
    return edit_plan_checks.FileFacts(cells=cells, heads={"L": 5}, widths={"L": 4})


def test_a_number_no_cell_gets_is_told_to_the_planner():
    name = {"op": "set_cell", "sheet": "L", "cell": "B6", "value": "Lan"}
    said = "người thứ nhất là Lan làm 180 giờ"
    assert edit_plan_checks.left_numbers([name], pay(), said) == ["180"]
    notes = edit_plan_checks.plan_notes([name], pay(), said, said)
    assert any("số 180 " in note for note in notes)
    hours = {**name, "cell": "C6", "value": 180}
    assert edit_plan_checks.left_numbers([name, hours], pay(), said) == []
    for other in (
        "ngày 12 Lan nghỉ",
        "dòng 7 ghi Lan",
        "Lan sinh 12/5/2001",
        "giảm 10%",
    ):
        assert edit_plan_checks.left_numbers([name], pay(), other) == []


def costs(**cells):
    names = ("STT", "Khoản", "Dự định (đ)", "Thực tế", "Còn lại", "Ghi chú")
    held = {("L", f"{letter}5"): name for letter, name in zip("ABCDEF", names)}
    held |= {("L", f"A{row}"): row - 5 for row in (6, 7, 8)}
    held |= {("L", f"E{row}"): f"=C{row}-D{row}" for row in (6, 7, 8)}
    held |= {("L", cell): value for cell, value in cells.items()}
    return edit_plan_checks.FileFacts(cells=held, heads={"L": 5}, widths={"L": 6})


def told(said, *values, facts=None, **cells):
    """The amounts told of a plan: a new row of ``values``, or these cells."""
    ops = [
        {"op": "set_cell", "sheet": "L", "cell": cell, "value": value}
        for cell, value in cells.items()
    ]
    if values:
        ops.append({"op": "append_row", "sheet": "L", "values": [4, *values]})
    left = edit_plan_checks.left_numbers(ops, facts or costs(), said)
    # Bare figures ("năm 2026") have a rule of their own.
    return [number for number in left if number.count(".") and len(number) > 5]


@pytest.mark.parametrize(
    ("amount", "number"),
    [
        ("5 triệu 420 nghìn", "5.420.000"),
        ("là 5 triệu", "5.000.000"),
        (": 1,5 tỷ", "1.500.000.000"),
        ("250k", "250.000"),
        ("4.500.000đ", "4.500.000"),
        ("120 nghin", "120.000"),
        # These can be read in two ways, or are the price of one.
        ("1tr2", None),
        ("15 triệu 3 tháng", None),
        ("2 triệu tư", None),
        ("2 triệu lẻ 50 nghìn", None),
        ("2 triệu và 50 nghìn", None),
        ("5 triệu/người", None),
    ],
)
def test_an_amount_behind_the_head_of_an_empty_column_is_told(amount, number):
    said = f"tiền ăn dự định 6 triệu, thực tế {amount}"
    left = [number] if number else []
    assert told(said, C6=6000000) == left
    assert told(said, "Ăn", 6000000) == left
    assert told(said, C6=6000000, D6=1) == told(said, "Ăn", 6000000, 1) == []
    # The column has a value there, or one the sheet works out.
    assert told(said, C6=6000000, facts=costs(D6=7)) == []
    assert told(said, C6=6000000, facts=costs(D7="=C7")) == []


@pytest.mark.parametrize(
    ("said", "values"),
    [
        ("ghi tiền ăn 6 triệu, à nhầm, 5 triệu 420 nghìn", ["Ăn", 5420000]),
        ("tiền ăn không phải 6 triệu mà là 5 triệu 420 nghìn", ["Ăn", 5420000]),
        ("thêm tiền điện 650 nghìn, tháng trước chỉ 500 nghìn", ["Điện", 650000]),
        ("nhà 2 triệu gồm 1 triệu 700 nghìn tiền phòng, 300 nghìn điện", ["Nhà", 2e6]),
        ("thưởng Lan 2 triệu vì bán được 50 triệu tiền hàng", ["Lan", 2000000]),
        ("thêm tiền ăn 6 triệu, ghi chú đã ứng 2 triệu", ["Ăn", 6e6, "", "", "Đã ứng"]),
        ("thêm dòng Gói vay 50 triệu", ["Gói vay 50 triệu"]),
        ("dự định 5 triệu 420 nghìn", ["Thưởng", 5.42]),
        ("mua 3 bao gạo mỗi bao 250k", ["3 bao gạo", 750000]),
        ("thêm tiền điện 1 triệu, còn lại 500 nghìn", ["Điện", 1000000]),
        ("tiền điện tháng 12 năm 2026 là 500 nghìn", ["Điện", 500000]),
        ("mua tivi 4K giá 12 triệu", ["Tivi", 12000000]),
    ],
)
def test_an_amount_said_in_any_other_way_is_not_told(said, values):
    assert told(said, *values) == []


def test_the_words_of_the_head_are_no_part_of_a_number():
    op = {"op": "set_cell", "sheet": "L", "cell": "C6", "value": "180 giờ"}
    (made,) = edit_plan_checks.real_numbers([op], pay())
    assert made["value"] == 180
    late = {**op, "value": "180 giờ trễ"}
    assert edit_plan_checks.real_numbers([late], pay()) == [late]


@pytest.mark.parametrize(
    ("code", "name"),
    [
        ("#E8F5E9", "xanh lá nhạt"),
        ("#000080", "xanh dương đậm"),
        ("#1F3864", "xanh dương đậm"),
        ("#FFF2CC", "vàng nhạt"),
        ("#FFFF00", "vàng"),
        ("#C00000", "đỏ"),
        ("#000000", "đen"),
        ("#FFFFFF", "trắng"),
        ("#FCE4EC", "hồng nhạt"),
        ("#7B3F00", "nâu"),
    ],
)
def test_a_color_is_told_by_its_own_name(code, name):
    from src.application.services.edit_answer import _hue

    assert _hue(code) == name


def test_a_look_for_all_text_reaches_every_page():
    look = {"op": "style_shape", "color": "#5B2C83"}
    ops = [{**look, "slide": n, "shape": "ph0"} for n in (0, 1, 2)]
    made = edit_colors.right_colors(ops[:2] + ops[:1], "pptx", deck(), "chữ màu tím")
    assert {op["slide"] for op in made} == {0, 1, 2}
    said = "chữ nội dung màu tím"
    assert len(edit_colors.right_colors(ops, "pptx", deck(), said)) == 3


def test_a_numbered_empty_row_is_filled_not_pushed_down():
    row = {"op": "insert_row", "sheet": "L", "at": 6, "values": [1, "Lan", 180, ""]}
    made = edit_plan_checks.into_open_row([row], pay(), "Lan làm 180 giờ")
    assert [(op["cell"], op["value"]) for op in made] == [("B6", "Lan"), ("C6", 180)]


def test_the_new_name_is_for_the_one_animal_the_story_is_about():
    from apps.harness import edit_choices

    lines = {0: "CHÚ RÙA", 1: "Chú Rùa gặp bà Rùa.", 2: "Rồi chú Rùa về."}
    facts = edit_plan_checks.FileFacts(lines)
    answer = {"what": "person", "now": "Chú Rùa", "new": "Bống"}
    said = "đổi tên rùa thành Bống"
    pairs = {
        (op["find"], op["replace"]) for op in edit_choices.renaming(answer, facts, said)
    }
    assert pairs == {
        ("chú Rùa", "chú Bống"),
        ("Chú Rùa", "Chú Bống"),
        ("CHÚ RÙA", "CHÚ BỐNG"),
    }


@pytest.mark.parametrize(
    "said",
    ["Vẽ thêm biểu đồ cột các khoản chi vào tệp đó.", "chèn đồ thị cột vào sheet này"],
)
def test_a_column_chart_is_no_new_column(said):
    """The plan was told to add a column and left the chart out (live 2027-01-02)."""
    assert not edit_plan_checks.NEW_COLUMN.search(fold(said))
    name = {"op": "set_cell", "sheet": "L", "cell": "A2", "value": "x"}
    notes = edit_plan_checks.plan_notes([name], pay(), said, said)
    assert any("add_chart" in note for note in notes)
    assert not any("add_column" in note for note in notes)
    chart = {"op": "add_chart", "sheet": "L", "labels": "A2:A3", "values": "B2:B3"}
    notes = edit_plan_checks.plan_notes([chart], pay(), said, said)
    assert not any("add_chart" in note for note in notes)
    assert edit_plan_checks.NEW_COLUMN.search(fold("thêm một cột ghi chú"))
