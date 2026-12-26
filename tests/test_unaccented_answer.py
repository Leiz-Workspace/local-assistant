"""Check the answer after an unaccented request, more office words and invented names (ADR-203 §34)."""

import json
from types import SimpleNamespace

import pytest

from apps.harness.answer_denials import without_denial
from apps.harness.routes import answer_for_unaccented
from src.application.services import document_templates, plan_review, plan_wording
from src.application.services.tool_registry import ToolRegistry
from tests.test_document_tools import needs_sandbox, template_answer
from tests.test_o3_loop import (
    MESSAGES,
    Registry,
    answer_reply,
    core,
    o3_loop,
    tool_call,
)
from tests.test_plan_review import ASK, Plans, create

__all__ = ["core"]
CLEAN = "viet file word thong bao don ve sinh khu pho sang chu nhat"
GROUP = "viet file word quyet dinh thanh lap to tu quan khu pho 3"

LIVE = (
    'Tôi đã tạo một file Word với tiêu đề "Thông báo họp tổ dân phố".\n\n'
    '**Lưu ý quan trọng:** Có vẻ như công cụ đã hiểu nhầm cụm từ "hop to" là "họp tổ" thay '
    'vì "họp đối tác" như ngữ cảnh ban đầu bạn định nói.\n\n'
    "Nội dung chính:\n\n- Thời gian: 19:00, thứ Bảy.\n\n"
    "Nếu bạn thực sự muốn một bản thông báo họp với đối tác, hãy cho tôi biết."
)


def test_the_claim_that_the_user_was_misread_goes_with_its_offer():
    assert without_denial(LIVE, ASK) == (
        'Tôi đã tạo một file Word với tiêu đề "Thông báo họp tổ dân phố".\n\n'
        "Nội dung chính:\n\n- Thời gian: 19:00, thứ Bảy."
    )


@pytest.mark.parametrize(
    "answer,request_text",
    [
        # A request with accents, an offer without a claim, the topic of the file itself.
        (LIVE, "Viết thông báo họp tổ dân phố"),
        ("Đã tạo tệp. Nếu bạn muốn thêm mục, hãy cho tôi biết.", ASK),
        ("Tệp nhắc cư dân tránh hiểu nhầm về mức phí.", ASK),
        # Nothing else would be left.
        ("Công cụ đã hiểu nhầm yêu cầu.", ASK),
    ],
)
def test_other_answers_stay(answer, request_text):
    assert without_denial(answer, request_text) is None


@pytest.mark.parametrize(
    "tool,state,stored,changed",
    [
        ("doc.create_docx", "completed", True, True),
        ("doc.create_docx", "failed", False, False),
        ("image.generate", "completed", True, False),
        ("file.search", "completed", True, False),
    ],
)
def test_only_an_answer_about_a_new_document_is_mended(tool, state, stored, changed):
    result = SimpleNamespace(
        answer="Đã tạo thông báo Đơn vệ sinh. Công cụ đã hiểu nhầm bạn.",
        artifacts=[{"id": "1"}] if stored else [],
        observations=[SimpleNamespace(tool=tool, state=state)],
    )
    messages = [{"role": "user", "content": CLEAN}]
    shown = answer_for_unaccented(result, messages)
    assert shown == ("Đã tạo thông báo Dọn vệ sinh." if changed else None)


@pytest.mark.parametrize(
    "request_text,argument,read",
    [
        (
            CLEAN,
            "Thông báo đơn vệ sinh khu phố Sáng",
            "dọn vệ sinh khu phố vào sáng chủ nhật",
        ),
        (GROUP, "Quyết định thành lập tổ tư vấn khu phố 3", "tổ tự quản khu phố 3"),
        (
            "viet file word ke hoach phong chay chua chay",
            "KẾ HOẠCH PHONG CHAY\nGiữ giới trong thời gian ăn chay",
            "phòng cháy chữa cháy",
        ),
        (
            "viet file word thong bao bao tri thang may",
            "Bảo trì tháng máy",
            "thang máy",
        ),
        ("viet file word bao cao thu chi quy lop", "Báo cáo quý lớp", "quỹ lớp"),
    ],
)
def test_measured_misreadings_are_found_and_read(request_text, argument, read):
    assert plan_review.reworded_wrongly(request_text, argument)
    assert read in plan_review.read_words(request_text)


def test_another_spelling_of_the_same_word_is_not_a_misreading():
    asked = "viet file word giay uy quyen nhan luong"
    assert not plan_review.reworded_wrongly(asked, "Giấy uỷ quyền nhận lương")


@pytest.mark.parametrize(
    "text,notice,right",
    [
        ("Anh Nguyễn Văn A", False, "………………"),
        ("Phụ trách: chị Trần Thị B, tổ trưởng", True, "Phụ trách: ………………, tổ trưởng"),
        ("Liên hệ anh Nguyễn Văn Hùng", True, "Liên hệ ………………"),
        # A real looking name stays in a file that is no notice; the answer names it.
        ("Liên hệ anh Nguyễn Văn Hùng", False, "Liên hệ anh Nguyễn Văn Hùng"),
        ("Đường Nguyễn Thị Minh Khai", True, "Đường Nguyễn Thị Minh Khai"),
        (
            "Bên A và Bên B, tổ A, các anh chị",
            True,
            "Bên A và Bên B, tổ A, các anh chị",
        ),
        # The user gave it, with or without accents.
        ("Bà Lê Thị Mai", True, "Bà Lê Thị Mai"),
    ],
)
def test_a_name_nobody_gave_is_open(text, notice, right):
    source = "thong bao don ve sinh, ba le thi mai phu trach"
    assert plan_wording.without_invented_people(text, source, notice) == right


def test_an_exercise_keeps_its_made_up_people():
    assert plan_wording.names_made_up_people("viet bai tap tinh huong ve hop dong")
    assert plan_wording.names_made_up_people("Soạn hợp đồng giả định")
    assert not plan_wording.names_made_up_people("viet thong bao cho cac ho gia dinh")


def cleaning(name):
    """A decoded notice whose table puts this person in charge."""
    return {
        "title": "Thông báo đơn vệ sinh",
        "blocks": [
            {"type": "paragraph", "text": "Ngày đơn vệ sinh: sáng chủ nhật."},
            {
                "type": "table",
                "header": ["Việc", "Người phụ trách"],
                "rows": [["Thu gom rác", name]],
            },
        ],
    }


@needs_sandbox
@pytest.mark.asyncio
async def test_a_notice_leaves_the_person_open_and_the_answer_says_so(tmp_path):
    planner = Plans(cleaning("Anh Nguyễn Văn A"))
    outcome = await create(tmp_path, planner, "docx", CLEAN, "Thông báo đơn vệ sinh")
    assert outcome.state == "done"
    evidence = outcome.evidence.decode()
    assert "Nguyễn Văn A" not in evidence and "đơn vệ sinh" not in evidence.lower()
    assert "Thông báo dọn vệ sinh.docx" in evidence
    assert "cột Người phụ trách" in evidence
    assert "hiểu sai" not in evidence


@needs_sandbox
@pytest.mark.asyncio
async def test_a_template_answer_gets_the_subject_of_the_file(tmp_path, monkeypatch):
    monkeypatch.setenv("ASSISTANT_DOC_TEMPLATES", "1")
    reply = template_answer("quyet-dinh")
    fields = json.loads(reply) if type(reply) is str else dict(reply)
    fields["trich_yeu"] = "Về việc thành lập Tổ tự quản khu phố 3"
    outcome = await create(tmp_path, Plans(fields), "docx", GROUP, "Lập tổ tư vấn")
    assert outcome.state == "done"
    evidence = outcome.evidence.decode()
    assert "Trích yếu trong tệp: “Về việc thành lập Tổ tự quản khu phố 3”" in evidence


def test_a_file_name_typed_without_accents_keeps_its_title():
    template = document_templates.choose_template(GROUP)
    assert template["id"] == "quyet-dinh"
    title = "Quyết định thành lập Tổ tự quản khu phố 3"
    assert document_templates.file_title(template, title, GROUP) == title
    other = "Quyết định thành lập Tổ tư vấn khu phố 3"
    assert document_templates.file_title(template, other, GROUP) != other


def registry_for(asked):
    """The two methods under test on a bare registry with this user message."""
    registry = ToolRegistry.__new__(ToolRegistry)
    registry.memory_turn = SimpleNamespace(user_texts=(asked,))
    return registry


@pytest.mark.parametrize(
    "tool,asked,own",
    [
        ("doc.create_docx", ASK, True),
        ("doc.create_pdf", ASK.replace("word", "pdf"), True),
        # A workbook is planned from the wording, and an accented request was understood.
        ("sheet.create_xlsx", ASK.replace("word", "excel"), False),
        ("doc.create_docx", "Viết file word thông báo họp tổ dân phố", False),
    ],
)
def test_the_answer_step_reads_the_line_the_file_follows(tool, asked, own):
    args = {"request": "Thông báo họp đối tác"}
    heard = registry_for(asked).heard_arguments(tool, args)
    assert ("họp tổ dân phố" in heard["request"]) is own
    assert args == {"request": "Thông báo họp đối tác"}


@pytest.mark.asyncio
async def test_the_loop_shows_the_heard_call_and_runs_the_models_own(core):
    core["replies"] += [
        {
            "finish_reason": "tool_calls",
            "message": {
                "content": "",
                "tool_calls": [tool_call(1, query="hop doi tac")],
            },
        },
        answer_reply("Xong."),
    ]
    registry = Registry(core["executed"], effect="A")
    registry.given = ()
    registry.heard_arguments = lambda name, args: {**args, "query": "họp tổ dân phố"}
    result = await o3_loop(core["inference"], registry, text_with_calls="continue").run(
        MESSAGES
    )
    assert result.answer == "Xong."
    assert core["executed"][0][1]["query"] == "hop doi tac"
    called = [m for m in core["bodies"][1]["messages"] if m.get("tool_calls")]
    shown = json.loads(called[0]["tool_calls"][0]["function"]["arguments"])
    assert shown["query"] == "họp tổ dân phố"
    # The user's words are known to the file even when the turn read nothing.
    assert MESSAGES[-1]["content"] in "\n".join(registry.given)


def test_an_empty_title_takes_the_name_of_the_template():
    template = document_templates.choose_template(GROUP)
    assert document_templates.file_title(template, "", GROUP).startswith("Quyết định")


def test_a_note_to_the_author_with_a_label_leaves_no_marks():
    note = "*(Lưu ý: Số điện thoại liên hệ Ban quản lý cần được điền vào đây để dễ liên hệ).*"
    assert "điền" not in plan_wording.without_asides(note, CLEAN)
    assert not plan_wording.without_asides(note, CLEAN).startswith("*")
    kept = "Đi thang bộ (Lưu ý: mang giày bảo hộ)"
    assert plan_wording.without_asides(kept, CLEAN) == kept


@pytest.mark.parametrize(
    "asked,argument,prose,own",
    [
        (
            CLEAN,
            "THÔNG BÁO\nDỖN VỆNH KẺ PHỐ\nV/v dọn vệ sinh khu phố\nKính gửi",
            True,
            True,
        ),
        (CLEAN, "Thông báo dọn vệ sinh khu phố sáng chủ nhật", True, False),
        # The lines of a workbook are its columns; a line without an office word may lean on
        # the conversation; an accented request was understood.
        (
            ASK.replace("word", "excel"),
            "Thông báo họp tổ dân phố lúc 19 giờ thứ Bảy\nSTT\nHộ\nTên",
            False,
            False,
        ),
        ("viet file word tiep di", "A\nB\nC\nD", True, False),
        ("Viết file word thông báo dọn vệ sinh", "A\nB\nC\nD", True, False),
    ],
)
def test_a_whole_draft_is_not_the_users_request(asked, argument, prose, own):
    assert plan_review.misread_request(asked, argument, prose=prose) is own


@needs_sandbox
@pytest.mark.asyncio
async def test_a_line_break_in_a_title_does_not_refuse_the_file(tmp_path):
    plan = {
        "title": "Thông báo số 45/TB-TDP\nhọp tổ dân phố",
        "blocks": [
            {
                "type": "heading",
                "level": 1,
                "text": "THÔNG BÁO SỐ 45/TB-TDP\nHỌP TỔ DÂN PHỐ",
            },
            {"type": "paragraph", "text": "Kính gửi:\nCác hộ dân"},
            {"type": "table", "header": ["Việc\nlàm"], "rows": [["Họp"]]},
        ],
    }
    ask = "Tạo file word thông báo số 45/TB-TDP họp tổ dân phố"
    outcome = await create(tmp_path, Plans(plan), "docx", ask, ask)
    assert outcome.state == "done"
    assert "THÔNG BÁO SỐ 45/TB-TDP HỌP TỔ DÂN PHỐ" in outcome.evidence.decode()
    mended = plan_review.one_line_titles(plan)
    assert mended["blocks"][1] == plan["blocks"][1]
    assert mended["blocks"][2]["header"] == ["Việc làm"]


@pytest.mark.parametrize(
    "plan", [{}, {"title": 3, "blocks": [1, {"type": "heading"}]}, {"slides": "x"}]
)
def test_a_broken_plan_is_left_for_the_plan_check(plan):
    assert plan_review.one_line_titles(plan) == plan


def test_a_slide_title_is_one_line():
    plan = {"title": "A", "slides": [{"layout": "title", "title": "Tổ\ndân phố"}]}
    assert plan_review.one_line_titles(plan)["slides"][0]["title"] == "Tổ dân phố"
