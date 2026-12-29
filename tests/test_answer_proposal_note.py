"""Check the host's line on proposed times and the row count of a document table (ADR-203 §37)."""

from types import SimpleNamespace

import pytest

from apps.harness.answer_denials import with_proposal_note
from apps.harness.document_tools import describe_plan
from apps.harness.routes import (
    answer_with_proposed_details,
    answer_with_source_notes,
)
from src.application.services.plan_review import event_lines, proposed_in

HOURS = ["7 giờ 00", "10 giờ 00"]
NOTE = (
    "Lưu ý: “7 giờ 00”, “10 giờ 00” trong tệp là do tôi đề xuất, bạn chưa cho chi tiết này. "
    "Hãy kiểm tra lại trước khi dùng."
)
# The second live answer: right hours, a reminder to check, no word on who chose them.
SILENT = (
    "Thời gian: Sáng Chủ nhật (từ 07:00 đến 10:00).\n\n"
    "Lưu ý: Bạn vui lòng kiểm tra lại khung giờ (07:00 - 10:00) trước khi phát hành."
)


def test_the_proposed_times_are_read_back_from_the_observation():
    text = "\n".join(["Tiêu đề: A; B.", *event_lines(["Từ 7 giờ 00"], HOURS), "Hết."])
    assert proposed_in(text) == HOURS
    assert proposed_in("\n".join(event_lines(["Từ 7 giờ 00"], []))) == []


def test_an_answer_that_does_not_say_so_gets_the_line():
    assert with_proposal_note(SILENT, HOURS) == f"{SILENT}\n\n{NOTE}"


@pytest.mark.parametrize(
    "answer",
    [
        "Lưu ý: Các khung giờ (7:00 – 10:00) là do hệ thống đề xuất tự động.",
        "Thời gian: 7 giờ đến 10 giờ. *Giờ giấc này là do tôi đề xuất.*",
        "Khung giờ 7h-10h là giờ mặc định, bạn hãy sửa lại.",
        "Bạn chưa cung cấp giờ cụ thể nên tôi ghi 7:00.",
        "",
    ],
)
def test_an_answer_that_says_so_stays(answer):
    assert with_proposal_note(answer, HOURS) is None


def test_a_proposal_about_something_else_does_not_count():
    answer = "Tôi đề xuất thêm bảng phân công. Thời gian: 7 giờ đến 10 giờ."
    assert with_proposal_note(answer, HOURS).endswith(NOTE)


@pytest.mark.parametrize(
    "tool,state,stored,added",
    [
        ("doc.create_docx", "completed", True, True),
        ("doc.create_docx", "failed", False, False),
        ("web.fetch", "completed", True, False),
    ],
)
def test_only_a_new_document_adds_the_line(tool, state, stored, added):
    result = SimpleNamespace(
        answer=SILENT,
        artifacts=[{"id": "1"}] if stored else [],
        observations=[
            SimpleNamespace(
                tool=tool, state=state, text="\n".join(event_lines(["Từ 7 giờ"], HOURS))
            )
        ],
    )
    assert answer_with_proposed_details(result) == (
        f"{SILENT}\n\n{NOTE}" if added else None
    )


@pytest.mark.parametrize("kind", ["docx", "md"])
def test_the_title_row_of_a_document_table_is_not_counted(kind):
    table = {
        "type": "table",
        "header": ["STT", "Việc"],
        "rows": [[str(n), "Dọn rác"] for n in range(1, 5)],
    }
    lines = describe_plan(kind, {"title": "A", "blocks": [table]})[0]
    assert (
        "- Bảng 1: 4 dòng nội dung × 2 cột (cột A–B), chưa kể dòng tiêu đề cột" in lines
    )
    assert "  Dòng 1: 1 | Dọn rác" in lines
    assert not any("5 dòng" in line or "Dòng 5" in line for line in lines)


@pytest.mark.parametrize(
    "tool,state,stored,added",
    [
        ("deck.create_pptx", "completed", True, True),
        ("deck.create_pptx", "failed", False, False),
        ("web.fetch", "completed", True, False),
    ],
)
def test_only_a_new_document_adds_its_sources(tool, state, stored, added):
    """The sources of a deck were missing from the words of CORE (live 2026-12-29)."""
    line = "Đã tra web khi viết, nguồn: Huế (https://vi.wikipedia.org/wiki/Hue)."
    result = SimpleNamespace(
        answer="Đã tạo 8 slide.",
        artifacts=[{"id": "1"}] if stored else [],
        observations=[SimpleNamespace(tool=tool, state=state, text=f"Xong.\n{line}")],
    )
    assert answer_with_source_notes(result) == (
        "Đã tạo 8 slide.\n\nNguồn đã tra khi viết: "
        "[Huế](https://vi.wikipedia.org/wiki/Hue)."
        if added
        else None
    )
