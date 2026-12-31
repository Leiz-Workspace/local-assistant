"""ADR-233: a planned Word document and a filled form keep a good shape and the user's details."""

import json
from datetime import date

import pytest
from test_document_tools import FakeOffice, Planner, conversation, tools_for

from apps.harness import document_tools
from apps.harness.chat_tools import parse_command
from src.application.services import document_templates as templates
from src.application.services import plan_review, plan_shape

TODAY = date(2026, 12, 27)


def heading(text, level=2):
    return dict(type="heading", level=level, text=text)


def paragraph(text):
    return dict(type="paragraph", text=text)


def test_a_form_in_a_code_block_becomes_ordinary_paragraphs_and_lists():
    code = dict(type="code", text="Cần theo dõi:\n- Lượt xem\n- Lượt mua\nKý tên: ....")
    assert plan_shape.tidy_blocks([code], "thông báo mất thẻ") == [
        paragraph("Cần theo dõi:"),
        dict(type="list", ordered=False, items=["Lượt xem", "Lượt mua"]),
        paragraph("Ký tên: ...."),
    ]


@pytest.mark.parametrize(
    "block, request_text",
    [
        (dict(type="code", text="def run():\n    return 1"), "hướng dẫn"),
        (dict(type="code", text="aevra stop", language="bash"), "hướng dẫn"),
        (dict(type="code", text="dừng rồi chạy lại"), "các lệnh cần dùng"),
    ],
)
def test_real_code_stays_code(block, request_text):
    assert plan_shape.tidy_blocks([block], request_text) == [block]


def test_empty_headings_and_idle_page_breaks_are_left_out():
    rest = dict(type="page_break")
    blocks = [
        heading("Báo cáo", 1),
        heading("Phần một"),
        paragraph("Nội dung."),
        heading("Trống"),
        heading("Phần hai"),
        heading("Mục con", 3),
        paragraph("Chi tiết."),
        rest,
        heading("Phụ lục"),
        rest,
    ]
    assert plan_shape.tidy_blocks(blocks, "") == [
        blocks[0],
        blocks[1],
        blocks[2],
        blocks[4],
        blocks[5],
        blocks[6],
    ]


def test_typed_numbers_go_only_when_every_item_has_one():
    typed = dict(type="list", ordered=True, items=["1. Một", "2. Hai"])
    mixed = dict(type="list", ordered=True, items=["1. Một", "Hai"])
    assert plan_shape.tidy_blocks([typed], "")[0]["items"] == ["Một", "Hai"]
    assert plan_shape.tidy_blocks([mixed], "") == [mixed]


def test_open_slots_become_dots_but_links_and_the_users_brackets_stay():
    assert "[" not in plan_shape.open_slots("Tên: [Họ và tên], ngày [ngày/tháng]")
    assert plan_shape.open_slots("[Trang chủ](https://a.vn)").startswith("[Trang")
    assert plan_shape.open_slots("[Họ tên]", "giữ [Họ tên]") == "[Họ tên]"
    assert "để trống" not in plan_shape.open_slots(
        "Giá: (để trống cho người dùng điền)"
    )


def test_points_join_their_clause_and_a_chapter_is_named_once():
    assert plan_shape.grouped_clauses(
        ["1. Bên A có quyền:", "a) Kiểm tra", "- Từ chối", "2. Bên B trả tiền."]
    ) == ["Bên A có quyền:\na) Kiểm tra\nb) Từ chối", "Bên B trả tiền."]
    parts = [dict(chapter="Quy định chung"), dict(chapter="QUY ĐỊNH CHUNG")]
    parts += [dict(chapter="Thi hành"), dict(chapter="")]
    named = [part["chapter"] for part in plan_shape.named_once(parts)]
    assert named == ["Quy định chung", "", "Thi hành", ""]


@pytest.mark.parametrize(
    "request_text, page, lost",
    [
        ("Viết đơn xin nghỉ 3 ngày từ thứ tư", "nghỉ 03 ngày", ["thứ tư (30/12/2026)"]),
        ("Viết đơn xin nghỉ 3 ngày từ thứ tư", "nghỉ 03 ngày, từ 30/12/2026", []),
        ("Viết đơn xin xác nhận tạm trú", "ĐƠN XIN XÁC NHẬN", ["xác nhận tạm trú"]),
        ("Viết đơn xin xác nhận tạm trú", "xác nhận việc tạm trú", []),
        ("Bàn giao 3 máy tính", "Máy tính, số lượng: ", ["3 máy tính"]),
        ("Viết giấy mời họp", "GIẤY MỜI họp", []),
    ],
)
def test_lost_details_names_what_the_page_misses(request_text, page, lost):
    assert templates.lost_details(request_text, page, TODAY) == lost


@pytest.mark.parametrize(
    "request_text, chosen",
    [
        ("Viết biên bản kiểm kê kho hàng, có bảng", None),
        ("viet bien ban kiem ke kho", None),
        ("Viết biên bản họp tổ", "bien-ban"),
        ("Viết biên bản bàn giao tài sản", "bien-ban-ban-giao"),
        ("Viết đơn xin chuyển lớp cho con", "don-de-nghi"),
        ("Viết đơn xin chuyển trường cho con", "don-chuyen-truong"),
    ],
)
def test_a_form_is_only_used_for_its_own_subject(request_text, chosen):
    template = templates.choose_template(request_text)
    assert (template and template["id"]) == chosen


def filled(identifier, source, **values):
    template = templates.library()[identifier]
    return templates.clean_values(template, values, source, TODAY)[0]


def test_quantities_come_from_the_request_when_the_planner_leaves_them_open():
    template = templates.library()["bien-ban-ban-giao"]
    grid = next(f for f in template["fields"] if f.get("kind") == "grid")
    rows = [
        {c["key"]: name if c["key"] == "ten" else "" for c in templates.asked(grid)}
        for name in ("Máy tính", "Máy in")
    ]
    source = "Viết biên bản bàn giao tài sản gồm 3 máy tính và 2 máy in"
    values = filled("bien-ban-ban-giao", source, **{grid["key"]: rows})
    assert [row[1] for row in values[grid["key"]]] == ["3", "2"]


def test_a_day_without_an_hour_still_fills_the_time_of_an_invitation():
    source = "Viết giấy mời họp phụ huynh lớp 3B tối thứ sáu"
    values = filled("giay-moi", source, thoi_gian="19 giờ, thứ Sáu ngày 01/01/2027")
    assert values["thoi_gian"] == "tối thứ sáu, ngày 1/1/2027"


class Tries(Planner):
    """Answers each plan call with the next reply; an exception is raised."""

    async def plan(self, messages, **options):
        self.reply = self.replies.pop(0)
        self.error = self.reply if isinstance(self.reply, Exception) else None
        return await super().plan(messages, **options)


async def fill(store, replies, given=None):
    planner = Tries()
    planner.replies = list(replies)
    tools = tools_for(store, planner, FakeOffice(b"docx"))
    call = parse_command(conversation("/docx Viết đơn xin xác nhận tạm trú"))
    call.evidence = ()
    if given is not None:
        call.given, call.read = given, True
    template = templates.library()["don-xin-xac-nhan"]
    _, plan = await document_tools.templated_file(tools, "owner", call, template)
    return planner, plan


EMPTY = {"noi_dung": ["Tôi xin xác nhận."]}
WHOLE = {"noi_dung": ["Tôi xin xác nhận việc tạm trú."]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replies, tries",
    [
        ([WHOLE], 1),
        ([EMPTY, WHOLE], 2),
        ([EMPTY, EMPTY], 2),
        ([EMPTY, ValueError()], 2),
    ],
)
async def test_a_form_that_lost_a_detail_gets_one_more_try(tmp_path, replies, tries):
    planner, plan = await fill(None, replies)
    assert len(planner.calls) == tries and plan["form"]["template"]
    if tries == 2:
        assert "xác nhận tạm trú" in planner.calls[1]["messages"][-1]["content"]
        assert json.loads(planner.calls[1]["messages"][-2]["content"]) == EMPTY


@pytest.mark.asyncio
async def test_a_form_written_after_a_read_tells_the_names_no_source_gives():
    named = {
        "noi_dung": ["Tôi xin xác nhận việc tạm trú, có Trần Quốc Hùng chứng kiến."]
    }
    told = plan_review.unsourced_lines(["Trần Quốc Hùng"])
    _, plan = await fill(None, [named], given=("Quy định về tạm trú",))
    assert [line for line in plan["review"] if line in told] == told
    row = {"id": "a", "name": "don.docx", "media_type": "x", "size": 1, "sha256": "0"}
    text, _, _ = document_tools.creation_text("docx", row, plan)
    assert text.count(told[0]) == 1
    _, plan = await fill(None, [named], given=("Ông Trần Quốc Hùng, cán bộ",))
    assert not [line for line in plan["review"] if line in told]


@pytest.mark.asyncio
async def test_a_form_that_was_cut_off_is_asked_for_once_more():
    """Measured 2026-12-29: a CV ran past the output limit and there was no file at all."""
    cut = document_tools.IncompleteCompletion("INCOMPLETE")
    planner, plan = await fill(None, [cut, WHOLE])
    assert plan["title"] and len(planner.calls) == 2
    assert "ran past the output limit" in planner.calls[1]["messages"][-1]["content"]
    with pytest.raises(document_tools.CreationFailure) as failure:
        await fill(None, [cut, cut])
    assert failure.value.code == "plan_truncated"


def test_a_word_in_the_place_of_a_roman_numeral_is_put_right():
    def heads(*texts):
        return [{"type": "heading", "level": 2, "text": text} for text in texts]

    fixed = plan_shape.with_right_numerals(
        heads("IV. PHÂN CÔNG", "Và. KINH PHÍ", "VI. LỘ TRÌNH")
    )
    assert [block["text"] for block in fixed][1] == "V. KINH PHÍ"
    for kept in (
        heads("IV. A", "Và. KINH PHÍ", "VII. B"),
        heads("a. A", "b. B", "c. C"),
        heads("I. A", "II. B", "III. C"),
        heads("Và. KINH PHÍ"),
    ):
        assert plan_shape.with_right_numerals(kept) == kept
