"""Check that the answer is told the time a notice gives and which part is made up (ADR-203 §36)."""

from datetime import date

import pytest

from src.application.services.plan_review import event_lines
from src.application.services.plan_wording import event_facts
from tests.test_document_tools import needs_sandbox
from tests.test_plan_review import Plans, create

ASK = "viet file word thong bao don ve sinh khu pho sang chu nhat"
TODAY = date(2026, 12, 26)
LIVE = (
    "Thời gian: Sáng Chủ nhật, ngày 27 tháng 12 năm 2026 (từ 7 giờ 00 đến 10 giờ 00)."
)


@pytest.mark.parametrize(
    "text,source,made_up",
    [
        # The date is the Sunday the user named; the hours are nobody's.
        (LIVE, ASK, ["7 giờ 00", "10 giờ 00"]),
        (LIVE, ASK + " tu 7 gio den 10 gio", []),
        (LIVE, ASK + " tu 7h", ["10 giờ 00"]),
        ("Thời gian: 19 giờ, thứ Bảy", "họp lúc 7 giờ tối thứ bảy", []),
        ("Thời gian: 19:00 ngày 5/1/2027", "thông báo họp", ["19:00", "ngày 5/1/2027"]),
        ("Thời gian: 8h ngày 5/1/2027", "họp 8h ngày 5/1", []),
        ("Địa điểm: Nhà văn hóa khu phố", "thông báo họp", []),
    ],
)
def test_a_time_or_place_line_is_shown_and_its_made_up_part_named(
    text, source, made_up
):
    assert event_facts([text], source, TODAY) == ([text], made_up)


@pytest.mark.parametrize(
    "text",
    [
        "Kính gửi các hộ dân",
        "Căn cứ Luật số 27/2001/QH10 ngày 29/06/2001",
        "Địa điểm: ……………",
        "Thời gian:",
        "Mỗi hộ tham gia trong 3 giờ",
    ],
)
def test_other_lines_are_not_shown(text):
    assert event_facts([text], ASK, TODAY) == ([], [])


def test_long_and_many_lines_are_bounded():
    texts = [f"Lúc {hour} giờ: " + "x" * 400 for hour in range(6, 12)]
    lines, made_up = event_facts(["\n".join(texts), LIVE, LIVE], ASK, TODAY)
    assert len(lines) == 3 and max(map(len, lines)) == 200
    assert event_lines(lines, made_up)[1].count(";") < len(made_up)


def test_nothing_is_told_without_a_line():
    assert event_lines([], []) == []


def notice(title, text):
    return {"title": title, "blocks": [{"type": "paragraph", "text": text}]}


@needs_sandbox
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["docx", "md"])
async def test_the_answer_step_reads_the_time_in_the_file(tmp_path, kind):
    planner = Plans(notice("Thông báo dọn vệ sinh", LIVE))
    outcome = await create(tmp_path, planner, kind, ASK, "Thông báo dọn vệ sinh")
    told = outcome.evidence.decode()
    assert outcome.state == "done"
    assert "từ 7 giờ 00 đến 10 giờ 00" in told and "không nói là chưa điền" in told
    assert "bạn tự đề xuất, người dùng chưa cho: 7 giờ 00; 10 giờ 00" in told


@needs_sandbox
@pytest.mark.asyncio
async def test_rules_made_of_times_are_not_listed(tmp_path):
    planner = Plans(notice("Giới thiệu hồ bơi", "Mở cửa từ 6 giờ đến 21 giờ."))
    ask = "Viết bài giới thiệu hồ bơi"
    outcome = await create(tmp_path, planner, "docx", ask, "Giới thiệu hồ bơi")
    assert "ĐÃ ghi thời gian" not in outcome.evidence.decode()
