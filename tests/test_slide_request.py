"""A deck is planned from the user's own words, not from the model's wording (ADR-203 §39).

So are a report and an introduction in Word.
"""

from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import pytest

from apps.harness.answer_denials import with_proposal_note
from apps.harness.chat_tools import ToolCall
from apps.harness.document_tools import (
    mend_plan,
    plan_faults,
    plan_schema,
    planned_request,
)
from src.application.services.office_plan_contract import validate_plan
from src.application.services.plan_review import (
    PROPOSED_FIGURES,
    deck_words,
    figure_lines,
    own_request,
    proposed_in,
    slide_count,
)
from src.application.services.plan_wording import (
    invented_figures,
    states_facts,
    with_open_contacts,
)
from src.application.services.tool_registry import ToolRegistry
from tests.test_document_tools import needs_sandbox
from tests.test_plan_review import Plans, create

NOW = datetime(2026, 12, 26, 9)
GROUP = "lam slide gioi thieu to dan pho van minh 3 trang"
CAFE = "Làm slide giới thiệu quán cà phê sáng tạo 4 slide"
WORDING = (
    "Tạo 4 slide giới thiệu quán cà phê sáng tạo.\nSlide 1: Giới thiệu\n"
    "Slide 4: Liên hệ\nĐịa chỉ: 123 Đường Nghệ Thuật, Quận 1\nHotline: 0909.123.456"
)


def call_for(owner, wording, **more):
    return ToolCall(
        "pptx",
        wording,
        messages=(dict(role="user", content=""),),
        owner_text=owner,
        **more,
    )


def deck(*bodies, title="Quán cà phê"):
    slides = [{"layout": "title", "title": title, "subtitle": "", "notes": ""}]
    for body in bodies:
        slides.append(
            {"layout": "bullets", "title": "Mục", "bullets": [body], "notes": ""}
        )
    return {"title": title, "slides": slides}


@pytest.mark.parametrize(
    "request_text,count",
    [
        (GROUP, 3),
        (CAFE, 4),
        ("Tạo slide về an toàn (5 trang)", 5),
        ("Tạo slide về an toàn", None),
        ("Tạo 5 slide, mỗi slide tóm tắt 2 trang", None),
    ],
)
def test_the_number_of_slides_is_read(request_text, count):
    assert slide_count(request_text) == count


def test_the_number_of_slides_is_not_part_of_a_name():
    words = deck_words(GROUP)
    assert "tổ dân phố văn minh" in words and "3" not in words
    assert "Tràng" not in words and "trang" not in words


def test_a_misread_wording_does_not_reach_the_planner():
    task = planned_request(
        call_for(GROUP, "Tạo 3 slide về Toà nhà Phố Văn Minh"), "pptx", NOW
    )
    assert "tổ dân phố văn minh" in task and "exactly 3 slides" in task
    assert "Toà nhà" not in task and "<outline>" not in task


def test_a_right_wording_is_only_an_outline_without_its_contacts():
    task = planned_request(call_for(CAFE, WORDING), "pptx", NOW)
    request, outline = task.split("<outline>")
    assert request.startswith("Làm slide giới thiệu quán cà phê sáng tạo")
    assert "Slide 4: Liên hệ" in outline
    assert "123" not in outline and "0909" not in outline


@pytest.mark.parametrize(
    "call",
    [
        # What a read step found is only in the wording.
        call_for(CAFE, WORDING, read=True),
        call_for("làm đi", WORDING),
        ToolCall("pptx", WORDING, messages=(dict(role="user", content=WORDING),)),
    ],
)
def test_the_wording_stays_when_the_users_line_is_not_the_whole_request(call):
    task = planned_request(call, "pptx", NOW)
    assert "Địa chỉ: 123 Đường Nghệ Thuật" in task and "<outline>" not in task


def test_an_introduction_in_word_is_planned_like_a_deck():
    ask = "Viết file word giới thiệu quán cà phê sáng tạo"
    call = replace(call_for(ask, WORDING), name="docx")
    request, outline = planned_request(call, "docx", NOW).split("<outline>")
    assert request.startswith(ask) and "slides" not in request
    assert "123" not in outline
    text = "Địa chỉ: 123 Đường Nghệ Thuật, Quận 1"
    plan = {"title": "Quán", "blocks": [{"type": "paragraph", "text": text}]}
    checked = validate_plan("docx", plan)
    mended, _ = mend_plan(call, "docx", plan, checked, (), NOW)
    assert mended["blocks"][0]["text"] == "Địa chỉ: ……"


def test_a_notice_is_planned_from_the_users_line_too():
    """ADR-233: the model's additions are an outline to read, not the user's facts."""
    call = replace(call_for("Viết file word thông báo họp", WORDING), name="docx")
    task = planned_request(call, "docx", NOW)
    assert task.startswith("Viết file word thông báo họp\n\nBefore this step")
    assert "123 Đường Nghệ Thuật" not in task and "<outline>" in task


@pytest.mark.parametrize(
    "ask,wording,closed",
    [
        (CAFE, "Không văng vật体外", True),
        ("Làm slide dạy tiếng Trung 4 slide", "Bài học", False),
    ],
)
def test_only_the_user_opens_a_file_to_chinese(ask, wording, closed):
    schema = {"type": "object", "properties": {"title": {"type": "string"}}}
    limited = plan_schema(call_for(ask, wording), schema)
    assert ("pattern" in limited["properties"]["title"]) is closed


def test_a_line_is_the_whole_request_only_for_one_file_and_no_read():
    assert own_request(CAFE)
    assert not own_request(CAFE, read=True)
    assert not own_request("làm đi") and not own_request("")


@pytest.mark.parametrize(
    "text,source,shown",
    [
        ("Địa chỉ: 123 Đường Nghệ Thuật, Quận 1", CAFE, "Địa chỉ: ……"),
        ("Địa chỉ: 5 Lê Lợi", "quán ở 5 Lê Lợi", "Địa chỉ: 5 Lê Lợi"),
        ("Hotline: 0909.123.456", CAFE, "Hotline: ……"),
        ("Giờ mở cửa: 7:00 - 21:00", CAFE, "Giờ mở cửa: ……"),
        ("Ngân sách: [Điền số tiền]", CAFE, "Ngân sách: ……"),
        ("Ghi [Tên quán] ở đây", "để [Tên quán] cho tôi", "Ghi [Tên quán] ở đây"),
        ("Giải thưởng (cần kiểm tra)", CAFE, "Giải thưởng: ……"),
        ("Hotline liên hệ cần điền số điện thoại.", CAFE, "Hotline liên hệ: ……"),
        ("Liên hệ: 0909.xxx.xxx, a@b.com", CAFE, "Liên hệ: ……"),
        ("Liên hệ: Ban quản lý", CAFE, "Liên hệ: Ban quản lý"),
        ("Xem www.quan.vn nhé", CAFE, "Xem …… nhé"),
        ("Viết về a@b.vn", "thư a@b.vn", "Viết về a@b.vn"),
        ("Menu: cà phê, trà", CAFE, "Menu: cà phê, trà"),
        ("Người dân cần kiểm tra bếp gas.", CAFE, "Người dân cần kiểm tra bếp gas."),
    ],
)
def test_a_contact_nobody_gave_is_left_open(text, source, shown):
    assert with_open_contacts(text, source) == shown


def test_a_figure_nobody_gave_is_named_once():
    texts = ["Giảm 30% vi phạm", "Hỗ trợ 15 hộ gia đình", "Giảm 30% rác", "120 hộ dân"]
    figures = invented_figures(texts, "tổ có 120 hộ")
    assert figures == ["30%", "15 hộ gia đình"]
    told = "\n".join(figure_lines(figures))
    assert proposed_in(told, PROPOSED_FIGURES) == figures
    assert figure_lines([]) == []


def test_only_reports_and_introductions_state_facts():
    assert states_facts("viet bao cao hoat dong to dan pho")
    assert states_facts("Viết file word giới thiệu quán cà phê")
    assert not states_facts("Viết nội quy chung cư")
    assert not states_facts("Viết báo cáo ví dụ cho bài tập")


def test_the_answer_names_made_up_figures_unless_it_did():
    noted = with_proposal_note("Đã tạo tệp.", [], (), ["30%"])
    assert "“30%”" in noted and "chưa có nguồn" in noted
    said = "Đã tạo tệp. Lưu ý: các số liệu trong tệp là do tôi tự đề xuất."
    assert with_proposal_note(said, [], (), ["30%"]) is None


def test_a_deck_of_another_length_is_planned_again():
    call = call_for(CAFE, WORDING)
    short, right = deck("a", "b"), deck("a", "b", "c")
    note, faults = plan_faults(call, "pptx", short, validate_plan("pptx", short))
    assert faults == 1 and "exactly 4 slides" in note
    assert plan_faults(call, "pptx", right, validate_plan("pptx", right)) == ("", 0)


def test_a_file_name_as_a_title_gives_way_to_the_first_slide():
    plan = {**deck("Địa chỉ: 12 Phố X"), "title": "Tao_Slide_Quan_Ca_Phe"}
    mended, _ = mend_plan(
        call_for(CAFE, WORDING), "pptx", plan, validate_plan("pptx", plan), (), NOW
    )
    assert mended["title"] == "Quán cà phê"
    assert mended["slides"][1]["bullets"] == ["Địa chỉ: ……"]


def test_the_answer_step_reads_the_users_line_for_a_deck():
    registry = ToolRegistry.__new__(ToolRegistry)
    registry.memory_turn = SimpleNamespace(user_texts=(CAFE,))
    registry.read = False
    args = {"request": WORDING}
    assert registry.heard_arguments("deck.create_pptx", args)["request"] == CAFE
    assert registry.heard_arguments("doc.create_docx", args)["request"] == CAFE
    registry.read = True
    assert registry.heard_arguments("deck.create_pptx", args)["request"] == WORDING


@needs_sandbox
@pytest.mark.asyncio
async def test_a_deck_and_a_report_name_their_made_up_figures(tmp_path):
    for name in ("deck", "report"):
        (tmp_path / name).mkdir(mode=0o700)
    slides = deck("Giảm 30% vi phạm", "b", "c")
    outline = dict(outline="khong", user_parts=[], sample_figures=False)
    plans = Plans(outline, slides)
    outcome = await create(tmp_path / "deck", plans, "pptx", CAFE, WORDING)
    assert outcome.state == "done", outcome
    assert proposed_in(outcome.evidence.decode(), PROPOSED_FIGURES) == ["30%"]
    report = {
        "title": "Báo cáo",
        "blocks": [{"type": "paragraph", "text": "Tổ chức 12 buổi họp dân."}],
    }
    ask = "Viết file word báo cáo hoạt động tổ dân phố năm 2026"
    outcome = await create(
        tmp_path / "report", Plans(report), "docx", ask, "Báo cáo hoạt động"
    )
    assert outcome.state == "done", outcome
    assert proposed_in(outcome.evidence.decode(), PROPOSED_FIGURES) == ["12 buổi"]
