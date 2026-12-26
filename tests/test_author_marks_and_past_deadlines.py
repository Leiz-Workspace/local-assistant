"""Check marks for the author and deadlines that are over in a file for print (ADR-203 §43)."""

from datetime import date

import pytest

from apps.harness import document_tools
from src.application.services import plan_wording
from src.application.services.office_plan_contract import content_texts
from tests.test_document_tools import needs_sandbox
from tests.test_plan_review import Plans, create

TODAY = date(2026, 12, 27)
ASK = "viet file word thong bao don ve sinh khu pho sang chu nhat"
DOTS = "………………"
NOTE = (
    "Lưu ý: Các thông tin về số điện thoại và địa chỉ cụ thể trong bảng dưới đây cần được kiểm "
    "tra và cập nhật chính xác trước khi in ấn hoặc gửi đến các hộ dân, vì dữ liệu này chưa "
    "được cung cấp trong yêu cầu và có thể thay đổi."
)


@pytest.mark.parametrize(
    "text,shown",
    [
        ("[Cần kiểm tra]", DOTS),
        # Live 2026-12-27, the second notice.
        (
            "Mọi thắc mắc xin liên hệ qua số điện thoại: [cần kiểm tra số điện thoại cụ thể].",
            f"Mọi thắc mắc xin liên hệ qua số điện thoại: {DOTS}.",
        ),
        ("Số điện thoại (cần kiểm tra)", f"Số điện thoại: {DOTS}"),
        ("Quét sơn cổng (cần xác nhận)", "Quét sơn cổng"),
        # The mark is the only sign that a figure is a guess.
        ("Kinh phí 5.000.000đ [cần kiểm tra]", None),
        ("Khoảng 120 hộ (cần kiểm tra)", None),
        # Other places are named to the user as they are.
        ("Kính gửi [Tên khu phố]", None),
        ("Cần kiểm tra bình chữa cháy hằng tháng", None),
    ],
)
def test_a_check_mark_becomes_dots_or_goes(text, shown):
    assert plan_wording.without_check_marks(text, ASK) == (shown or text)


def test_a_user_who_writes_about_checks_keeps_the_marks():
    ask = "viết phiếu, ghi cần kiểm tra ở cột cuối"
    assert plan_wording.without_check_marks("[Cần kiểm tra]", ask) == "[Cần kiểm tra]"
    heading = [{"type": "heading", "level": 1, "text": "Bình (cần kiểm tra)"}]
    assert plan_wording.without_marked_titles(heading, ask) == heading


def test_titles_lose_the_mark_and_a_mark_alone_stays():
    blocks = [
        {"type": "heading", "level": 2, "text": "PHÂN CÔNG CHI TIẾT (CẦN KIỂM TRA)"},
        {"type": "table", "header": ["SĐT (cần bổ sung)", {"value": "Việc"}]},
        {"type": "heading", "level": 2, "text": "(cần kiểm tra)"},
        {"type": "paragraph", "text": "Kính gửi"},
    ]
    heading, table, alone, text = plan_wording.without_marked_titles(blocks, ASK)
    assert heading["text"] == "PHÂN CÔNG CHI TIẾT"
    assert table["header"] == ["SĐT", {"value": "Việc"}]
    assert alone["text"] == "(cần kiểm tra)" and text == blocks[3]


@pytest.mark.parametrize(
    "text,left",
    [
        (NOTE, ""),
        (f"Mời các hộ tham gia. {NOTE}", "Mời các hộ tham gia."),
        ("Số tiền chưa được nêu trong yêu cầu.", ""),
        ("Người dùng chưa cung cấp địa chỉ.", ""),
        # Words to the reader of the file.
        ("Thông tin cần được kiểm tra trước khi gửi hồ sơ.", None),
        ("Nếu người dùng không cung cấp số điện thoại, tài khoản bị khóa.", None),
        ("Người dùng chưa cung cấp giấy tờ sẽ bị khóa tài khoản.", None),
        ("Vật tư không nêu trong yêu cầu kỹ thuật thì không nghiệm thu.", None),
        ("Hồ sơ không có giấy tờ hợp lệ sẽ bị trả lại.", None),
        ("Đề nghị kiểm tra nguồn điện trước khi ra về.", None),
    ],
)
def test_a_sentence_about_the_request_goes(text, left):
    shown = plan_wording.without_doubts(text, ASK)
    assert shown == (text if left is None else left)


@pytest.mark.parametrize(
    "text,shown",
    [
        # A Sunday, but the one before the cleaning.
        ("liên hệ trước ngày 20/12/2026.", "liên hệ trước ngày ……/……/2026."),
        ("liên hệ trước ngày 19/12/2026.", "liên hệ trước ngày ……/……/2026."),
        ("có mặt trước ngày 27/12/2026", None),
        ("nhà xây trước ngày 15/10/1993", None),
        ("hồ sơ nộp trước ngày 01/7/2024", None),
        # Without a year the next such day is meant: 3/1/2027 is a Sunday.
        ("góp ý trước ngày 3/1", None),
        ("góp ý trước ngày 4/1", "góp ý trước ngày ……/……"),
        ("góp ý trước ngày 29/2", None),
    ],
)
def test_a_deadline_that_is_over_becomes_dots(text, shown):
    assert plan_wording.open_deadlines(text, ASK, TODAY) == (shown or text)


def test_a_past_deadline_the_user_gave_stays():
    text = "Các hộ đã nộp trước ngày 20/12/2026 không phải nộp lại."
    ask = "thông báo thu phí, ai đã nộp trước 20/12/2026 thì thôi"
    assert plan_wording.open_deadlines(text, ask, TODAY) == text


def test_an_open_telephone_column_is_named():
    table = {"type": "table", "header": ["Việc", "SĐT"], "rows": [["Dọn rác", DOTS]]}
    assert plan_wording.open_people([table]) == ["cột SĐT"]


@needs_sandbox
@pytest.mark.asyncio
async def test_the_live_notice_is_ready_for_print(tmp_path, monkeypatch):
    plan = {
        "title": "Thông báo dọn vệ sinh khu phố",
        "blocks": [
            {"type": "heading", "level": 1, "text": "THÔNG BÁO DỌN VỆ SINH KHU PHỐ"},
            {"type": "paragraph", "text": "Mời các hộ dân tham gia sáng Chủ nhật."},
            {"type": "heading", "level": 2, "text": "BẢNG PHÂN CÔNG (CẦN KIỂM TRA)"},
            {"type": "paragraph", "text": NOTE},
            {
                "type": "table",
                "header": ["Nhiệm vụ", "Số điện thoại liên hệ", "Ghi chú"],
                "rows": [["Dọn rác", "[Cần kiểm tra]", "Buổi sáng"]],
            },
        ],
    }
    seen = []
    checked = document_tools.reviewed
    monkeypatch.setattr(
        document_tools,
        "reviewed",
        lambda call, kind, decoded, *rest: (
            seen.append(decoded) or checked(call, kind, decoded, *rest)
        ),
    )
    outcome = await create(tmp_path, Plans(plan), "docx", ASK, "Thông báo")
    assert outcome.state == "done"
    texts = content_texts("docx", seen[0])
    assert not any("kiểm tra" in text.lower() for text in texts)
    assert "BẢNG PHÂN CÔNG" in texts and DOTS in texts
    assert "cột Số điện thoại liên hệ" in outcome.evidence.decode()
