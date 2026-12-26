"""Check that the answer sees the text of a new file and which place is made up (ADR-203 §38)."""

from datetime import date

import pytest

from apps.harness import document_tools
from apps.harness.answer_denials import with_proposal_note
from apps.harness.document_tools import describe_plan
from src.application.services.agent_loop import compact_tool_result
from src.application.services.plan_review import (
    PROPOSED_PLACES,
    event_lines,
    proposed_in,
)
from src.application.services.plan_wording import event_facts, proposed_places
from tests.test_document_tools import needs_sandbox
from tests.test_plan_review import Plans, create

ASK = "viet file word thong bao don ve sinh khu pho sang chu nhat"
FIELD = "sân tập thể dục khu phố"
ROW = {
    "id": "00000000-0000-0000-0000-000000000002",
    "name": "a.docx",
    "media_type": "m",
    "size": 9,
    "sha256": "0" * 64,
}


def paragraph(text):
    return {"type": "paragraph", "text": text}


def heading(text):
    return {"type": "heading", "level": 2, "text": text}


NOTICE = [
    paragraph("Kính gửi các hộ dân."),
    heading("Yêu cầu"),
    {"type": "list", "items": ["Dọn trước nhà.", "Dời xe\nra bãi."], "ordered": False},
    {"type": "table", "header": ["STT", "Việc"], "rows": [["1", "Quét sân"]]},
    heading("Liên hệ"),
    paragraph("Ban quản lý có mặt lúc 06 giờ 30."),
]


@pytest.mark.parametrize("kind", ["docx", "md", "pdf"])
def test_the_text_is_shown_under_its_heading(kind):
    lines = describe_plan(kind, {"title": "A", "blocks": NOTICE})[0]
    start = next(i for i, line in enumerate(lines) if line.startswith("Phần chữ"))
    assert lines[start + 1 :] == [
        "  [Mở đầu]",
        "  - Kính gửi các hộ dân.",
        "  [Yêu cầu] (2 ý)",
        "  - Dọn trước nhà.",
        "  - Dời xe ra bãi.",
        "  [Liên hệ]",
        "  - Ban quản lý có mặt lúc 06 giờ 30.",
    ]


def test_the_text_of_slides_is_shown():
    slides = [
        {"layout": "title", "title": "Tổ 3", "subtitle": "Năm 2026", "notes": ""},
        {"layout": "bullets", "title": "Việc", "bullets": ["Dọn rác"], "notes": ""},
        {
            "layout": "two_column",
            "title": "So sánh",
            "left": ["Trước"],
            "right": ["Sau"],
            "notes": "",
        },
        {"layout": "table", "title": "Số liệu", "table": [["A"]], "notes": ""},
    ]
    lines = describe_plan("pptx", {"title": "A", "slides": slides})[0]
    assert "  - Năm 2026" in lines and "  - Dọn rác" in lines
    assert lines[-3:] == [
        "  [Slide 3: So sánh] (2 ý: cột trái 1, cột phải 1)",
        "  - Trước",
        "  - Sau",
    ]


def test_a_file_without_text_adds_nothing():
    blocks = [heading("A"), NOTICE[3]]
    lines = describe_plan("docx", {"title": "A", "blocks": blocks})[0]
    assert not any(line.startswith("Phần chữ") for line in lines)


def test_a_long_text_is_cut_with_a_note():
    blocks = [paragraph(f"Câu {n} " + "dài " * 40) for n in range(60)]
    lines = describe_plan("docx", {"title": "A", "blocks": blocks})[0]
    assert lines[-1] == document_tools.TEXT_CUT
    assert len("\n".join(lines).encode()) < document_tools.TEXT_BYTES + 600


@pytest.mark.parametrize("rows,shown", [(1, True), (8, True)])
def test_the_text_gives_way_before_the_tables(rows, shown):
    table = {"type": "table", "header": ["Ô"] * 6, "rows": [["chữ " * 30] * 6] * rows}
    long = [heading("Đề mục " * 12)] * 24 + [paragraph("Dài " * 60)] * 20
    plan = {"title": "A", "blocks": long + [table] * 4}
    text, _, _ = document_tools.creation_text("docx", ROW, plan)
    assert not compact_tool_result(text)[1]
    assert "- Bảng 4:" in text and "Hãy báo ngắn gọn" in text


@pytest.mark.parametrize(
    "text,source,places",
    [
        (f"Địa điểm tập trung: {FIELD.capitalize()}.", ASK, [FIELD.capitalize()]),
        (f"Bắt đầu từ 7 giờ 00 sáng tại {FIELD}.", ASK, [FIELD]),
        (f"Địa điểm: {FIELD}", ASK + " tai san tap the duc", []),
        ("Địa điểm: Nhà văn hóa khu phố 3", "họp ở nhà văn hóa", []),
        ("Địa điểm: Khu phố", ASK, []),
        ("Địa điểm: Toàn bộ các tuyến đường trong khu phố", ASK, []),
        ("Địa điểm: ……………", ASK, []),
        ("Địa điểm: [Phòng họp/Lớp 5A]", ASK, []),
        ("Có mặt tại điểm tập trung lúc 06 giờ 30", ASK, []),
        # No time in the line: a place where something is kept, not where people meet.
        ("Thu gom rác tại các góc khuất", ASK, []),
        ("Thu gom rác hẻm 1, hẻm 3", ASK, ["hẻm 1", "hẻm 3"]),
        ("Thu gom rác hẻm 1, hẻm 3", ASK + " o hem 1", ["hẻm 3"]),
        ("Thu gom rác hẻm 1", ASK + " o hem 12", ["hẻm 1"]),
    ],
)
def test_a_place_nobody_gave_is_named(text, source, places):
    assert proposed_places([text], source) == places


def test_the_places_are_read_back_apart_from_the_times():
    told = "\n".join(event_lines(["Lúc 7 giờ"], ["7 giờ"], [FIELD, "hẻm 1"]))
    assert proposed_in(told) == ["7 giờ"]
    assert proposed_in(told, PROPOSED_PLACES) == [FIELD, "hẻm 1"]
    assert proposed_in("\n".join(event_lines([], [], [FIELD])), PROPOSED_PLACES)


@pytest.mark.parametrize(
    "answer,named",
    [
        ("Đã tạo tệp.", ["7 giờ", FIELD]),
        ("Khung giờ là do tôi đề xuất.", [FIELD]),
        ("Địa điểm này do tôi đề xuất.", ["7 giờ"]),
        (f"Tôi tự chọn {FIELD}.", ["7 giờ"]),
        ("Giờ và địa điểm là do tôi đề xuất.", []),
    ],
)
def test_the_line_names_only_what_the_answer_left_out(answer, named):
    noted = with_proposal_note(answer, ["7 giờ"], [FIELD])
    if not named:
        assert noted is None
    else:
        shown = ", ".join(f"“{item}”" for item in named)
        assert f"Lưu ý: {shown} trong tệp là do tôi đề xuất" in noted


@pytest.mark.parametrize(
    "answer,left",
    [
        # Live 2026-12-26, development runs.
        (
            'Tệp đã tự động điền ngày 27/12/2026 và địa điểm "sân tập thể dục".',
            ["7h00", "hẻm 1"],
        ),
        (
            "Các chi tiết (ví dụ: 7h00-7h30) và địa điểm (hẻm 1) là do hệ thống tự đề xuất.",
            ["ngày 5/1/2027", FIELD],
        ),
        ("Thời gian và địa điểm là do tôi đề xuất.", []),
        (
            'Địa điểm "hẻm 1" và "sân tập thể dục" là mẫu.',
            ["7h00", "ngày 5/1/2027"],
        ),
    ],
)
def test_a_proposal_covers_only_what_it_speaks_of(answer, left):
    noted = with_proposal_note(answer, ["7h00", "ngày 5/1/2027"], [FIELD, "hẻm 1"])
    shown = ", ".join(f"“{item}”" for item in left)
    assert (noted is None) if not left else f"Lưu ý: {shown} trong tệp" in noted


def test_a_day_named_without_accents_counts_beside_accented_text():
    source = f"{ASK}\nTạo thông báo tổ chức vệ sinh khu phố."
    line = "Thời gian: 7 giờ, ngày 27 tháng 12 năm 2026"
    assert event_facts([line], source, date(2026, 12, 26))[1] == ["7 giờ"]


def test_one_time_written_two_ways_is_named_once():
    texts = ["Bắt đầu từ 7 giờ 00 sáng.", "Thời gian: 7h00 - 9h00 sáng."]
    made_up = event_facts(texts, ASK, date(2026, 12, 26))[1]
    assert made_up == ["7 giờ 00 sáng", "9h00 sáng"]


@needs_sandbox
@pytest.mark.asyncio
async def test_the_answer_step_reads_the_file_and_its_proposed_place(tmp_path):
    blocks = [*NOTICE, paragraph(f"Sáng Chủ nhật.\nĐịa điểm: {FIELD}")]
    planner = Plans({"title": "Thông báo dọn vệ sinh", "blocks": blocks})
    outcome = await create(tmp_path, planner, "docx", ASK, "Thông báo dọn vệ sinh")
    assert outcome.state == "done", outcome
    told = outcome.evidence.decode()
    assert "- Dọn trước nhà." in told
    assert proposed_in(told, PROPOSED_PLACES) == [FIELD]
