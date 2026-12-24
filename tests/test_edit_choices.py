"""ADR-230 §22: a planned edit waits for the user when their words leave it open."""

import asyncio
import json

import docx
import openpyxl
import pptx
import pytest

from apps.harness import edit_choices, edit_plan_tool
from apps.harness import edit_plan_checks as checks
from src.application.services.agent_loop import ToolObservation
from src.application.services.file_turn_answer import (
    answer_policy,
    fixed_answer,
    turn_facts,
)
from tests.test_edit_plan_wave6 import saved

ROWS = [
    ["Mặt hàng", "Khu", "Số lượng", "Đơn giá"],
    ["Xẻng", "A", 5, 90],
    ["Chậu đất", "A", 12, 35],
    ["Xẻng", "B", 7, 90],
    ["Găng tay", "B", 30, 20],
]
LINES = [
    "Nội quy vườn",
    "Mở cửa ngày thường: 7 giờ.",
    "Mở cửa cuối tuần: 8 giờ.",
    "Điện thoại: 0900 000 111.",
]
SLIDES = [
    ("Vườn thử", "Mở cửa thứ Bảy"),
    ("Liên hệ", "Gặp tổ trưởng"),
    ("Liên hệ", "Gọi bảo vệ"),
]


def book():
    made = openpyxl.Workbook()
    made.active.title = "Kho"
    for row in ROWS:
        made.active.append(row)
    return saved(made)


def document():
    made = docx.Document()
    for line in LINES:
        made.add_paragraph(line)
    return saved(made)


def slides():
    made = pptx.Presentation()
    for title, body in SLIDES:
        slide = made.slides.add_slide(made.slide_layouts[1])
        slide.shapes.title.text = title
        slide.placeholders[1].text = body
    return saved(made)


def cell(name, value):
    return {"op": "set_cell", "sheet": "Kho", "cell": name, "value": value}


def swap(old, new):
    return {"op": "find_replace", "find": old, "replace": new}


def question(suffix, content, said, *ops, heard=()):
    facts = checks.read_facts(suffix, content)
    return edit_choices.open_question(list(ops), facts, said, (said, *heard), "tệp thử")


@pytest.mark.parametrize(
    ("said", "op", "asked"),
    [
        ("Đổi số lượng Xẻng thành 9", cell("C2", 9), "dòng 4 (Khu: B"),
        ("doi so luong Xeng thanh 9", cell("C2", 9), "dòng 4 (Khu: B"),
        ("Đổi số lượng Xẻng thành 9 nhé ạ", cell("C2", 9), "dòng 2 (Khu: A"),
        ("Đổi số lượng Xẻng ở khu B thành 9", cell("C4", 9), None),
        ("Đổi số lượng Xẻng từ 7 thành 9", cell("C4", 9), None),
        ("Đổi số lượng Xẻng ở dòng 4 thành 9", cell("C4", 9), None),
        ("Đổi số lượng của cả hai dòng Xẻng thành 9", cell("C2", 9), None),
        ("Đổi số lượng Xẻng đầu tiên thành 9", cell("C2", 9), None),
        ("Đổi số lượng Xẻng mua hồi tháng Ba thành 9", cell("C2", 9), None),
        ("Sửa Găng tay thành 40", cell("C5", 40), "Đơn giá (đang là 20)"),
        ("Sửa Găng tay thành 40", cell("A5", 40), "Đơn giá (đang là 20)"),
        ("Đổi tên Găng tay thành 40", cell("A5", 40), None),
        ("Sửa giá Găng tay thành 40", cell("D5", 40), None),
        ("Sửa Găng tay từ 20 thành 40", cell("D5", 40), None),
        ("Sửa Găng tay thành 40 nghìn", cell("D5", 40), None),
        ("Sửa tồn kho Găng tay thành 40", cell("C5", 40), None),
        ("Đổi số lượng Chậu đất thành 15", cell("C3", 15), None),
    ],
)
def test_an_excel_change_that_fits_several_cells(said, op, asked):
    got = question("xlsx", book(), said, op)
    assert (asked in got) if asked else got is None


@pytest.mark.parametrize(
    ("said", "op", "asked"),
    [
        ("Sửa lại đơn giá Chậu đất giúp mình", cell("D3", 40), "đang là 35"),
        ("Cập nhật đơn giá Chậu đất của anh Nam", cell("D3", 40), "đang là 35"),
        ("Sửa đơn giá Chậu đất bằng giá Găng tay", cell("D3", 20), None),
        ("Tăng đơn giá Chậu đất gấp đôi", cell("D3", 70), None),
        ("Đổi đơn giá Chậu đất thành bốn mươi", cell("D3", 40), None),
        ("Thêm một dòng vào cuối", cell("D3", 40), None),
        ("Đổi đơn giá Chậu đất về năm", cell("D3", 5), None),
    ],
)
def test_an_amount_nobody_gave(said, op, asked):
    got = question("xlsx", book(), said, op)
    assert (asked in got) if asked else got is None


def test_an_amount_given_in_an_earlier_message_is_known():
    said = "Sửa đơn giá Chậu đất đi"
    assert question("xlsx", book(), said, cell("D3", 40)) is not None
    assert question("xlsx", book(), said, cell("D3", 40), heard=["Giá 40"]) is None


@pytest.mark.parametrize(
    ("said", "op", "asked"),
    [
        ("Đổi giờ mở cửa thành 9 giờ", swap("7 giờ", "9 giờ"), "Mở cửa cuối tuần"),
        ("Đổi giờ mở cửa cuối tuần thành 9 giờ", swap("8 giờ", "9 giờ"), None),
        ("Đổi 7 giờ thành 9 giờ", swap("7 giờ", "9 giờ"), None),
        ("Đổi giờ mở cửa các ngày thành 9 giờ", swap("7 giờ", "9 giờ"), None),
        (
            "Cập nhật số điện thoại mới vào file này",
            swap("0900 000 111", "0987 654 321"),
            "Điện thoại: 0900 000 111.",
        ),
        ("Đổi số điện thoại thành 0900 000 222", swap("111", "222"), None),
    ],
)
def test_a_word_change_that_is_left_open(said, op, asked):
    got = question("docx", document(), said, op)
    assert (asked in got) if asked else got is None


@pytest.mark.parametrize(
    ("said", "at", "asked"),
    [
        ("Xóa slide Liên hệ", 1, "slide 3 “Liên hệ” (Gọi bảo vệ)"),
        ("Xóa slide Liên hệ có dòng Gọi bảo vệ", 2, None),
        ("Xóa slide Liên hệ thứ hai", 2, None),
        ("Xóa slide 3", 2, None),
        ("Xóa slide Vườn thử", 0, None),
    ],
)
def test_a_slide_title_that_several_slides_have(said, at, asked):
    got = question("pptx", slides(), said, {"op": "delete_slide", "at": at})
    assert (asked in got and "muốn xóa chỗ nào" in got) if asked else got is None


@pytest.mark.parametrize("blank", ["[SỐ ĐIỆN THOẠI MỚI]", "<số mới>", "xxxx xxx xxx"])
def test_a_blank_is_never_written_into_the_file(blank):
    said = "Cập nhật số điện thoại mới vào file này"
    op = swap("0900 000 111", blank)
    assert "Điện thoại: 0900" in question("docx", document(), said, op)
    asked = f"Đổi số điện thoại thành “{blank}”"
    assert question("docx", document(), asked, op) is None


def test_file_text_in_the_question_cannot_format_or_link():
    assert edit_choices.clipped("![a](http://x) <b>\n`c`") == "! a (http://x) b c"


@pytest.mark.parametrize(
    ("op", "asked"),
    [
        ({"op": "duplicate_slide", "from": 1}, "muốn nhân đôi chỗ nào"),
        ({"op": "delete_slide", "at": 1}, "muốn xóa chỗ nào"),
        (
            {"op": "set_shape_text", "slide": 1, "shape": "ph1", "text": "Mới"},
            "muốn sửa chỗ nào",
        ),
    ],
)
def test_every_slide_operation_is_read_by_its_own_key(op, asked):
    assert asked in question("pptx", slides(), "Slide Liên hệ, làm giúp mình", op)


@pytest.mark.parametrize(
    "said", ["Năm mua Quạt sai, sửa lại đi", "sua nam mua Quat di"]
)
def test_a_column_named_like_a_number_is_no_number(said):
    made = openpyxl.Workbook()
    made.active.title = "Kho"
    for row in (["Thiết bị", "Số máy", "Năm mua"], ["Quạt", 6, 2019], ["Đèn", 3, 2020]):
        made.active.append(row)
    assert "đang là 2019" in question("xlsx", saved(made), said, cell("C2", 2022))


@pytest.mark.parametrize(
    ("said", "new", "asked"),
    [
        ("Thay tên người phụ trách giúp mình", "Phụ trách: anh Minh.", True),
        ("Thay tên người phụ trách, chị Hoa nhé", "Phụ trách: chị Hoa.", False),
        ("Sửa câu phụ trách cho lịch sự hơn", "Người phụ trách là cô Lan.", False),
    ],
)
def test_a_name_nobody_gave_is_asked_for(said, new, asked):
    made = docx.Document()
    for text in ("Thông báo", "Phụ trách: cô Lan."):
        made.add_paragraph(text)
    op = {"op": "set_text", "where": {"block": 1}, "text": new}
    got = question("docx", saved(made), said, op)
    assert (got is not None and "nội dung nào" in got) is asked


def test_the_old_value_written_again_means_the_new_one_is_missing():
    got = question("xlsx", book(), "Cập nhật lại số lượng Chậu đất nhé", cell("C3", 12))
    assert got and "giá trị nào" in got


def test_a_file_name_in_the_message_is_no_hint():
    facts = checks.read_facts("xlsx", book())
    said = "Đổi số lượng Xẻng trong Kho khu B.xlsx thành 9"
    ops = [cell("C2", 9)]
    assert edit_choices.open_question(ops, facts, said, (said,), "Kho khu B.xlsx")


def test_the_edit_tool_asks_and_saves_nothing(monkeypatch):
    """The planner picked a row; the call ends with the question and no artifact."""
    said = "Đổi số lượng Xẻng thành 9"
    raw = json.dumps({"schema": "edit-plan-v2", "ops": [cell("C2", 9)]}).encode()

    async def ask(*_):
        return raw

    async def source(*_):
        return {"name": "kho.xlsx", "suffix": "xlsx", "bytes": book()}

    async def never(*_):
        raise AssertionError("the plan must not run")

    monkeypatch.setattr(edit_plan_tool, "ask_plan", ask)
    monkeypatch.setattr(edit_plan_tool, "resolve_source", source)
    monkeypatch.setattr(edit_plan_tool, "execute", never)
    monkeypatch.setattr(edit_plan_tool, "sandbox_ready", lambda: True)
    item = type("Input", (), {"name": "kho.xlsx", "id": "f1", "file_id": "f1"})()
    # The agent's own pick in the request does not settle it: only the user's words do.
    result = asyncio.run(
        edit_plan_tool.run_edit_plan(
            None,
            object(),
            object(),
            "owner",
            "run",
            {"source": "kho.xlsx", "request": "Đổi Xẻng ở khu A thành 9"},
            office=None,
            inputs=(item,),
            user_texts=(said,),
            known=(),
            outputs=(),
        )
    )
    assert not result.artifacts
    assert "dòng 4 (Khu: B" in result.text and "CHƯA sửa" in result.text
    seen = ToolObservation(
        "1", "file.edit_plan", "completed", result.text, display=result.display
    )
    facts = turn_facts([seen], file_layout=True, exit="answer", edit_asked=True)
    text, _ = fixed_answer(facts, answer_policy(facts, True))
    # The host shows its own question, whatever the model wrote.
    assert facts.failed == 0 and text.startswith("Tệp có 2 chỗ khớp")
    assert text.endswith("> Lượt này không tạo tệp mới nào.")
    assert edit_choices.exchange(
        [
            {"role": "user", "content": said},
            {"role": "assistant", "content": text},
            {"role": "user", "content": "khu B"},
        ]
    )


ASKED = "Bạn muốn sửa dòng nào?\n\n> Lượt này không tạo tệp mới nào."


@pytest.mark.parametrize(
    ("first", "asked", "reply", "joined"),
    [
        ("Đổi Xẻng thành 9", ASKED, "khu B", True),
        ("Đổi Xẻng thành 9", ASKED, "cả hai", True),
        ("Đổi Xẻng thành 9", ASKED, "sửa khu B", True),
        ("Đổi Xẻng thành 9", ASKED, "sửa dòng 4", True),
        ("Đổi Xẻng thành 9", ASKED, "sửa dòng 4 thành 30", False),
        ("Giảm lương của Hạnh xuống 5", ASKED, "sửa dòng 2", True),
        ("Giảm lương của Hạnh xuống 5", ASKED, "xóa dòng 2", False),
        # Live after #317: "tăng" was no edit verb, so the reply stood alone.
        ("Tăng số lượng Xẻng lên 9", ASKED, "khu B", True),
        ("Lùi hạn đăng ký tới 20/3", ASKED, "khóa tối", True),
        ("giam so luong Xeng xuong 3", ASKED, "khu B", True),
        ("Tăng số lượng Xẻng lên 9", ASKED, "Giảm Găng tay xuống 3", False),
        ("Doanh thu tăng thế nào?", ASKED, "tháng 3", False),
        ("Đổi Xẻng thành 9", ASKED, "Tóm tắt file này", False),
        ("Đổi Xẻng thành 9", ASKED, "thôi, vẽ biểu đồ giúp mình", False),
        ("Đổi Xẻng thành 9", ASKED, "sửa cả hai đi", True),
        ("Xóa slide Liên hệ", ASKED, "xóa cái cuối", True),
        ("Xóa slide Liên hệ", ASKED, "sửa cái cuối", False),
        ("Đổi Xẻng thành 9", ASKED, "Sửa Găng tay thành 3", False),
        ("Đổi Xẻng thành 9", ASKED, "thôi khỏi", False),
        ("Đổi Xẻng thành 9", ASKED, "Khu B là khu nào?", False),
        ("Đổi Xẻng thành 9", ASKED, "Xóa dòng Găng tay", False),
        ("Đổi Xẻng thành 9", ASKED, "khu B " * 40, False),
        ("Đổi Xẻng thành 9", "Đã sửa xong.", "khu B", False),
        ("Tóm tắt tệp này", ASKED, "khu B", False),
    ],
)
def test_a_short_reply_goes_with_the_edit_it_answers(first, asked, reply, joined):
    messages = [
        {"role": "user", "content": first},
        {"role": "assistant", "content": asked},
        {"role": "user", "content": reply},
    ]
    got = edit_choices.answered(messages)
    assert got == (f"{first}\n{reply}" if joined else None)
    assert edit_choices.answered(messages[1:]) is None


@pytest.mark.parametrize(
    ("reply", "off"),
    [("thôi khỏi", True), ("Không cần nữa", True), ("khu B", False)],
)
def test_a_reply_that_calls_the_edit_off(reply, off):
    messages = [
        {"role": "user", "content": "Đổi Xẻng thành 9"},
        {"role": "assistant", "content": ASKED},
        {"role": "user", "content": reply},
    ]
    assert edit_choices.dropped(messages) is off
    facts = turn_facts([], file_layout=True, exit="answer", dropped=off)
    fixed = fixed_answer(facts, answer_policy(facts, True))
    assert (fixed is not None and "không sửa gì" in fixed[0]) is off


def test_the_agent_sees_the_whole_request_after_a_reply():
    messages = [
        {"role": "user", "content": "Sửa Găng tay thành 40"},
        {"role": "assistant", "content": ASKED},
        {"role": "user", "content": "đơn giá"},
    ]
    seen = edit_choices.resumed_messages(messages, edit_choices.answered(messages))
    assert "Sửa Găng tay thành 40 — đơn giá" in seen[-1]["content"]
    assert messages[-1]["content"] == "đơn giá" and seen[:-1] == messages[:-1]


@pytest.mark.parametrize(
    ("text", "off"),
    [
        ("thôi khỏi", True),
        ("Thôi, không cần sửa nữa nhé", True),
        ("thoi khoi", True),
        ("bỏ qua đi", True),
        ("cancel that please", True),
        ("Thôi sửa cả hai đi", False),
        ("không cần tiêu đề, xóa slide 2", False),
        ("Hủy bỏ dòng Găng tay", False),
        ("khu B", False),
    ],
)
def test_only_a_plain_cancellation_calls_the_edit_off(text, off):
    assert edit_choices.calls_off(text) is off


def test_the_edit_tool_refuses_after_a_cancellation(monkeypatch):
    """Development: after "thôi khỏi" the agent called the tool and the file was edited."""
    monkeypatch.setattr(edit_plan_tool, "sandbox_ready", lambda: True)
    item = type("Input", (), {"name": "kho.xlsx", "id": "f1", "file_id": "f1"})()
    with pytest.raises(edit_plan_tool.EditPlanError) as error:
        asyncio.run(
            edit_plan_tool.run_edit_plan(
                None,
                object(),
                object(),
                "owner",
                "run",
                {"source": "kho.xlsx", "request": "Đổi Xẻng thành 9"},
                office=None,
                inputs=(item,),
                user_texts=("Đổi Xẻng thành 9", "thôi khỏi"),
                known=(),
                outputs=(),
            )
        )
    assert error.value.code == "edit_called_off"
