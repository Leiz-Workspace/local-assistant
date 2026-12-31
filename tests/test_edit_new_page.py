"""One new page in a deck, and additions that keep what stands there."""

import asyncio
import io
import json
from types import SimpleNamespace

import pytest

from apps.harness import edit_choices, edit_new_page, edit_plan_checks, edit_plan_tool


def deck():
    """A cover with a picture, a list, and a last page of cards."""
    return edit_plan_checks.FileFacts(
        {
            (0, "ph0"): "Hệ tiêu hóa",
            (0, "ph2"): "Sinh học lớp 8",
            (1, "ph0"): "Mục tiêu",
            (1, "ph1"): "Nêu các cơ quan.\nNêu vai trò.",
            (2, "ph0"): "Bệnh lý",
            (2, "s3"): "Viêm dạ dày",
            (2, "s6"): "Táo bón",
        }
    )


def answer(**changes):
    return {
        "one_new_page": True,
        "title": "Câu hỏi ôn tập",
        "lines": ["Dạ dày có vai trò gì?", "Ruột non hấp thu gì?"],
        "after": 3,
        **changes,
    }


def test_the_host_copies_a_list_page_and_puts_it_where_the_user_says():
    said = "thêm 1 trang câu hỏi ôn tập trước trang cuối"
    ops = edit_new_page.new_page_plan(answer(), deck(), said)
    assert ops[0] == {"op": "duplicate_slide", "from": 1}
    assert [(op["slide"], op["shape"]) for op in ops[1:3]] == [(2, "ph0"), (2, "ph1")]
    # After page 2 is just where the copy of page 2 stands.
    assert len(ops) == 3
    ops = edit_new_page.new_page_plan(answer(), deck(), "thêm một trang ôn tập")
    assert ops[-1] == {"op": "move_slide", "from": 2, "to": 3}
    ops = edit_new_page.new_page_plan(answer(), deck(), "thêm trang ôn tập sau trang 1")
    assert ops[-1] == {"op": "move_slide", "from": 2, "to": 1}


def test_a_page_of_thanks_is_like_the_cover_and_has_no_open_place():
    thanks = answer(
        title="Lời cảm ơn",
        lines=["Bệnh lý: Táo bón.", "Hẹn gặp lại!", "Điện thoại: ……"],
    )
    ops = edit_new_page.new_page_plan(thanks, deck(), "Thêm trang cuối cảm ơn")
    assert ops[0]["from"] == 0 and ops[1]["text"] == "Cảm ơn mọi người đã lắng nghe!"
    assert (ops[2]["shape"], ops[2]["text"]) == ("ph2", "Hẹn gặp lại!")
    assert ops[-1] == {"op": "move_slide", "from": 1, "to": 3}


@pytest.mark.parametrize(
    "wrong",
    [
        None,
        answer(one_new_page=False),
        answer(title=" "),
        answer(lines=[]),
    ],
)
def test_an_answer_without_a_page_is_left_to_the_planner(wrong):
    assert edit_new_page.new_page_plan(wrong, deck(), "thêm một trang ôn tập") is None


def test_a_page_that_is_not_there_is_left_to_the_planner():
    said = "thêm trang ôn tập sau trang 9"
    assert edit_new_page.new_page_plan(answer(), deck(), said) is None
    cards = edit_plan_checks.FileFacts({(0, "ph0"): "Bìa", (1, "s3"): "Thẻ"})
    said = "thêm một trang ôn tập"
    assert edit_new_page.new_page_plan(answer(), cards, said) is None


@pytest.mark.parametrize(
    ("said", "asks"),
    [
        ("thêm 1 trang câu hỏi ôn tập trước trang cuối", True),
        ("them slide gioi thieu tac gia", True),
        ("add one more slide about costs", True),
        ("thêm ảnh vào trang 3", False),
        ("thêm lời cảm ơn ở trang cuối", False),
        ("nhân đôi slide 2, thêm slide giống vậy", False),
        ("thay trang cuối, thêm trang câu hỏi", False),
    ],
)
def test_only_a_wish_for_a_new_page_is_asked_about(said, asks):
    assert edit_new_page.asks_for_page(said) is asks


def test_the_whole_change_runs_in_a_real_deck():
    from pptx import Presentation

    book = Presentation()
    for layout, title, text in ((0, "Bìa", "Lớp 8"), (1, "Mục tiêu", "Một\nHai")):
        page = book.slides.add_slide(book.slide_layouts[layout])
        page.shapes.title.text, page.placeholders[1].text = title, text
    out = io.BytesIO()
    book.save(out)

    class Core:
        async def plan(self, messages, *, schema, **_):
            assert set(schema["properties"]) == set(
                edit_new_page.PAGE_SCHEMA["properties"]
            )
            return json.dumps(answer(after=2)), {}

    state = SimpleNamespace(product_harness=SimpleNamespace(inference=Core()))
    tools = SimpleNamespace(app=SimpleNamespace(state=state))
    held = {"suffix": "pptx", "bytes": out.getvalue(), "name": "a.pptx"}
    said = ["thêm trang câu hỏi trước trang cuối"]
    ops = asyncio.run(edit_plan_tool.added_page(tools, held, said))
    assert ops[-1] == {"op": "move_slide", "from": 2, "to": 1}
    assert asyncio.run(edit_plan_tool.added_page(tools, held, ["xóa trang 2"])) is None


def test_a_second_reason_stands_beside_the_first():
    held = edit_plan_checks.FileFacts({4: "Lý do: Gia đình em chuyển nhà."})
    over = {"op": "set_text", "where": {"block": 4}, "text": "Lý do: Bố mẹ đổi chỗ làm"}
    said = "Thêm lý do là bố mẹ đổi chỗ làm"
    (op,) = edit_choices.kept_beside([over], held, said)
    assert op["text"] == "Lý do: Gia đình em chuyển nhà; bố mẹ đổi chỗ làm"
    assert edit_choices.lost_by_adding([op], held, said) == []
    change = "Sửa lý do thành bố mẹ đổi chỗ làm"
    assert edit_choices.kept_beside([over], held, change) == [over]


def test_the_planner_is_told_which_row_the_second_pupil_is():
    held = edit_plan_checks.FileFacts(
        cells={
            ("L", "A3"): "STT",
            ("L", "A4"): "1",
            ("L", "A5"): "2",
            ("L", "C3"): "1",
            ("L", "D3"): "Đã thu",
        },
        heads={"L": 3},
        widths={"L": 4},
    )
    note = edit_plan_checks.numbered_row_note(held, "em thứ 2 tên Hà đã đóng 600 nghìn")
    assert "row 5" in note and "set_cell" in note
    assert "D5 = Đã thu" in note and "C5" not in note
    said = "em thứ 2 tên Hà đã đóng 600 nghìn"
    name = {"op": "set_cell", "sheet": "L", "cell": "B5", "value": "Hà"}
    assert edit_plan_checks.unwritten_amounts([name], held, said) == [600000.0]
    paid = {**name, "cell": "D5", "value": 600000}
    assert edit_plan_checks.unwritten_amounts([name, paid], held, said) == []
    for other in ("em thứ 9 đã đóng", "thêm em thứ 2 tên Hà", "tô vàng cột 2"):
        assert edit_plan_checks.numbered_row_note(held, other) == ""


def test_thanks_planned_as_a_copy_of_the_last_page_are_made_like_the_cover():
    page = {"op": "set_shape_text", "slide": 3}
    plan = [
        {"op": "duplicate_slide", "from": 2},
        {**page, "shape": "ph0", "text": "Cảm ơn các bạn đã lắng nghe!"},
        {**page, "shape": "s3", "text": "Viêm dạ dày"},
    ]
    said = "trang cuối cùng thêm lời cảm ơn"
    made = edit_plan_checks.new_page(plan, deck(), said)
    assert made[0]["from"] == 0 and made[2]["shape"] == "ph2" and made[2]["text"] == ""
    assert made[-1] == {"op": "move_slide", "from": 1, "to": 3}


def signed_letter():
    """A request with a table of two signatures, each name between a gap and "(Ký…)"."""
    import docx

    document = docx.Document()
    document.add_paragraph("Lý do: đi khám")
    table = document.add_table(2, 2)
    for cell, lines in zip(
        table.rows[0].cells,
        (["", "Ý KIẾN CỦA NGƯỜI DUYỆT", "(Ký)"], ["Ngày …", "NGƯỜI LÀM ĐƠN", "(Ký)"]),
    ):
        cell.text = lines[0]
        for line in lines[1:]:
            cell.add_paragraph(line)
    for cell in table.rows[1].cells:
        cell.text = "………………"
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def test_a_place_to_sign_is_one_more_column_of_the_signatures(tmp_path):
    import docx

    edit_plan_tool.use_library()
    import aevra_office

    content = signed_letter()
    held = edit_plan_checks.read_facts("docx", content)
    loose = [{"op": "add_paragraph_like", "src": {"block": 1}, "text": "TRƯỞNG PHÒNG"}]
    said = "thêm chỗ ký của trưởng phòng"
    (op,) = edit_plan_checks.new_signer(loose, held, said)
    assert (op["block"], op["header"]) == (1, "TRƯỞNG PHÒNG")
    for other in ("thêm chỗ ký của người làm đơn", "xóa chỗ ký của trưởng phòng"):
        assert edit_plan_checks.new_signer(loose, held, other) == loose
    document = docx.Document(io.BytesIO(content))
    aevra_office.add_signer(document.tables[0], op["header"])
    first, second = document.tables[0].rows
    names = [[p.text for p in cell.paragraphs] for cell in first.cells]
    assert names[0][1] == "Ý KIẾN CỦA NGƯỜI DUYỆT" and names[2][1] == "NGƯỜI LÀM ĐƠN"
    assert names[1] == ["", "TRƯỞNG PHÒNG", "(Ký)"] and len(second.cells) == 3


def test_a_new_paragraph_never_takes_a_table_as_its_model():
    held = edit_plan_checks.read_facts("docx", signed_letter())
    loose = {"op": "add_paragraph_like", "src": {"block": 1}, "text": "Ghi chú"}
    op = edit_plan_checks.like_a_paragraph(loose, held)
    assert op["src"] == {"block": 0} and op["after"] == 1


def test_a_column_the_table_has_is_not_added_twice():
    held = edit_plan_checks.FileFacts(
        cells={("S", "A7"): "Ngày", ("S", "I7"): "Ghi chú", ("S", "A9"): "Giờ"},
        heads={"S": 7},
    )
    add = {"op": "add_column", "sheet": "S", "header": "ghi chú"}
    assert edit_choices.column_there([add], held) == ("S", "Ghi chú", "I7")
    assert edit_choices.column_there([{**add, "header": "Giờ"}], held) is None


def test_a_long_name_is_not_cut_inside_a_number():
    from src.application.services.output_naming import clean_base

    name = "Bảng theo dõi cân nặng và số bước đi tháng 1-2027"
    assert clean_base(name) == name
    long = "Bảng theo dõi cân nặng, huyết áp, số bước đi của cả nhà ta tháng 12-2027"
    assert clean_base(long).endswith("cả nhà ta tháng")
    assert clean_base("Giấy mời") == "Giấy mời"


def test_a_template_gets_the_columns_the_user_names():
    from src.application.services import sheet_templates, template_catalog

    health = template_catalog.usable("sheet")["suc-khoe"]
    more = sheet_templates.with_columns(health, [("Số bước đi", "number")])
    titles = [column["title"] for column in more["sheets"][0]["columns"]]
    assert titles[-2:] == ["Số bước đi", "Ghi chú"]
    assert sheet_templates.has_place(more, "số bước đi")
    assert not sheet_templates.has_place(health, "số bước đi")
    assert sheet_templates.workbook(more, {})["sheets"]
    assert sheet_templates.with_columns(health, []) is health


def test_thanks_for_a_last_page_of_cards_get_a_page_of_their_own():
    said = "trang cuối cùng thêm lời cảm ơn"
    assert edit_new_page.asks_for_thanks(deck(), said)
    assert not edit_new_page.asks_for_thanks(deck(), "trang cuối thêm số điện thoại")
    lists = {**deck().places, (3, "ph0"): "Hết", (3, "ph1"): "Một"}
    assert not edit_new_page.asks_for_thanks(edit_plan_checks.FileFacts(lists), said)
    ops = edit_new_page.new_page_plan(edit_new_page.THANKS_PAGE, deck(), said)
    assert ops[1]["text"] == "Cảm ơn mọi người đã lắng nghe!"
    assert ops[-1] == {"op": "move_slide", "from": 1, "to": 3}
