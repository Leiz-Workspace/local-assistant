"""Recognize requests for a new PDF or PowerPoint deck, and keep every measured request unchanged (ADR-209 §8.3)."""

import pytest

from apps.harness.inference import (
    ACTION_POLICY,
    CREATE_ACTION_POLICY,
    CREATE_FORMAT_RULE,
    CREATE_TOOL_NAMES,
    build_action_request,
    decision_tokens,
)
from benchmarks.scripts import tpe2_production_o2 as runner
from src.application.services.agent_loop import CREATION_KINDS
from src.application.services.capabilities import CREATE_ORDER
from src.application.services.creation_intent import creation_intent
from src.application.services.tool_registry import (
    CREATE_DESCRIPTIONS,
    CREATE_TOOLS,
    MAX_CREATE_ITEMS,
)

PDF = "doc.create_pdf"
PPTX = "deck.create_pptx"
NEW = {PDF, PPTX}

PDF_REQUESTS = [
    "Xuất báo cáo pdf về doanh thu quý 3",
    "Tạo file PDF giới thiệu công ty",
    "Tôi cần một file pdf về nội quy văn phòng",
    "Xuất ra pdf giúp mình bản kế hoạch tuần",
    "Soạn thư mời họp dạng PDF",
    "Làm một tệp pdf tóm tắt dự án",
    "Create a PDF report on our hiring plan",
    "Export the sales report as PDF",
    "Make a pdf with the meeting agenda",
    "I need a PDF of the onboarding checklist",
]
PPTX_REQUESTS = [
    "Làm slide giới thiệu sản phẩm mới",
    "Tạo bài thuyết trình về trí tuệ nhân tạo",
    "Tạo 5 slide về lịch sử Việt Nam",
    "Soạn bài trình chiếu cho buổi họp sáng mai",
    "Làm bản trình chiếu PowerPoint về an toàn lao động",
    "Xuất file pptx tổng kết năm",
    "Create a PowerPoint deck about climate change",
    "Make a power point about cats",
    "Build slides for the quarterly review",
    "Prepare a deck for the investor meeting",
]
NOT_NEW = [
    # Conversion of an existing file is file.convert's job.
    "chuyển file này sang pdf",
    "Đổi file Word này sang PDF",
    "Lưu file Word này thành pdf",
    "Save this file as PDF",
    "Convert the attached document to PDF",
    "Biến file đính kèm thành pdf",
    # Reading, explaining or summarizing an existing file.
    "Đọc file pdf này",
    "Tóm tắt slide đính kèm",
    "Viết tóm tắt cho file PDF",
    "Giải thích nội dung bài thuyết trình đã gửi",
    "Explain the slides I sent",
    # Questions, how-to, negation and code.
    "PDF là gì?",
    "Cách tạo file pdf",
    "How do I make a PowerPoint deck?",
    "Đừng tạo pdf, chỉ trả lời",
    "Don't make slides, just answer",
    "Viết code python tạo pdf",
    "Write a Python script that exports slides",
    "Slide 3 của bài giảng nói gì?",
]


@pytest.mark.parametrize("text", PDF_REQUESTS)
def test_pdf_requests_ask_for_a_new_pdf(text):
    """A request for a new PDF offers doc.create_pdf and no slide deck."""
    found = creation_intent(text)
    assert PDF in found and PPTX not in found


@pytest.mark.parametrize("text", PPTX_REQUESTS)
def test_deck_requests_ask_for_a_new_pptx(text):
    """A request for slides or a PowerPoint deck offers deck.create_pptx and no PDF."""
    found = creation_intent(text)
    assert PPTX in found and PDF not in found


@pytest.mark.parametrize("text", NOT_NEW)
def test_conversion_reading_questions_and_negation_ask_for_neither(text):
    """Conversion, reading, questions, how-to, negation and code ask for no new PDF or deck."""
    assert not creation_intent(text) & NEW


def test_existing_kinds_are_unchanged_alongside_the_new_ones():
    """A message naming several kinds still gets each; conversion to Word still converts."""
    assert creation_intent("Tạo file Word và một file PDF về nội quy") >= {
        "doc.create_docx",
        PDF,
    }
    assert creation_intent("Chuyển ghi chú này sang Word") == {"doc.create_docx"}
    assert creation_intent("Tạo bảng tính Excel chi phí") == {"sheet.create_xlsx"}


def test_an_agreeing_reply_takes_the_offered_deck():
    """A short yes after an offer to make slides asks for the deck."""
    previous = "Bạn có muốn mình tạo bài thuyết trình PowerPoint không?"
    assert creation_intent("Có, làm đi", previous) == {PPTX}


def test_no_tpe2_runner_prompt_asks_for_a_pdf_or_deck():
    """Every one of the 700 TPE-2 runner prompts keeps its measured creation result."""
    cases = runner.select_cases(
        runner.STRATA + runner.CREATE_STRATA + runner.EXTRA_STRATA
    )
    assert len(cases) == 700
    asked = []
    for case in cases:
        history = runner.CONTEXT_HISTORY.get(case.case_id, [])
        previous = (
            history[-1]["content"]
            if history and history[-1].get("role") == "assistant"
            else None
        )
        if creation_intent(runner.prompt_for(case), previous) & NEW:
            asked.append(case.case_id)
    assert asked == []


def test_registry_loop_and_inference_name_the_same_creation_tools():
    """The new tools are appended after image.generate, so the measured order does not move."""
    assert list(CREATE_TOOLS)[-3:] == [PDF, PPTX, "music.generate"]
    assert list(CREATE_TOOLS)[:5] == [
        "doc.create_docx",
        "sheet.create_xlsx",
        "file.create_md",
        "file.create_csv",
        "image.generate",
    ]
    assert CREATE_TOOLS[PDF] == "pdf" and CREATE_TOOLS[PPTX] == "pptx"
    assert set(CREATE_TOOLS) == set(CREATE_DESCRIPTIONS) == set(CREATE_TOOL_NAMES)
    assert set(CREATION_KINDS) == set(CREATE_TOOLS)
    # All of them come from the capability registry's CREATE_ORDER (ADR-210 §8.2).
    assert list(CREATE_TOOLS) == list(CREATE_DESCRIPTIONS) == list(CREATE_ORDER)
    assert list(CREATION_KINDS) == list(CREATE_ORDER)
    assert CREATION_KINDS[PDF] == "PDF (.pdf)"
    assert CREATION_KINDS[PPTX] == "PowerPoint (.pptx)"
    assert MAX_CREATE_ITEMS == 5


def item(name, effect="A"):
    """Return one catalog entry."""
    return {"name": name, "effect": effect, "description": CREATE_DESCRIPTIONS[name]}


def final_text(catalog):
    """Return the host text appended to the final user message for one catalog."""
    content, _, _ = build_action_request(
        [{"role": "user", "content": "Tạo slide giới thiệu Aevra"}], catalog=catalog
    )
    return content[-1]["content"]


def test_format_rule_follows_the_policy_only_when_pdf_or_pptx_is_offered():
    """CREATE_FORMAT_RULE comes right after the creation policy, and only with pdf/pptx."""
    assert CREATE_FORMAT_RULE.startswith("[Host: file formats]\n")
    for name in (PDF, PPTX):
        text = final_text([item(name)])
        assert CREATE_ACTION_POLICY + "\n\n" + CREATE_FORMAT_RULE in text
        assert text.count(CREATE_FORMAT_RULE) == 1
        assert decision_tokens([item(name)]) is None
    for catalog in ([item("doc.create_docx")], []):
        assert CREATE_FORMAT_RULE not in final_text(catalog)
    assert ACTION_POLICY in final_text([])


def test_format_rule_text_is_pinned():
    """The exact rule text of ADR-209 §8.3."""
    assert CREATE_FORMAT_RULE == (
        "[Host: file formats]\n"
        "To create a new PDF document call doc.create_pdf; to create a new PowerPoint slide "
        "deck call deck.create_pptx. Pass the user's full request, with every fact, figure "
        "and source URL the file needs. Tạo tệp PDF mới -> gọi doc.create_pdf; tạo bài "
        "trình chiếu PowerPoint mới -> gọi deck.create_pptx, đưa đủ yêu cầu và dữ kiện vào "
        "request."
    )
