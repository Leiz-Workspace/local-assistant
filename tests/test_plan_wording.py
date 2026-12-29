"""Check the wording a file plan must not hold: misread accents, notes, deadlines (ADR-203 §32)."""

from datetime import date

import pytest

from src.application.services import document_templates, plan_review, plan_wording
from tests.test_document_tools import needs_sandbox
from tests.test_plan_review import ASK, Plans, create

TODAY = date(2026, 12, 26)
NOTICE = "Thông báo họp tổ dân phố lúc 19 giờ thứ bảy"


@pytest.mark.parametrize(
    "text,right",
    [
        # Live 2026-12-26: the title, the body and the file name of one notice.
        ("Mời họp tổng dân phố", "Mời họp tổ dân phố"),
        ("HỌP TỔNG DÂN PHỐ", "HỌP TỔ DÂN PHỐ"),
        ("Tổng dân phố số 5", "Tổ dân phố số 5"),
        ("Thong_bao_hop_tong_dan_pho.docx", "Thong_bao_hop_to_dan_pho.docx"),
        ("hop tong dan pho", "hop to dan pho"),
        ("họp to dân phố, tô dân phố", "họp tổ dân phố, tổ dân phố"),
        ("TỔ DAN PHỐ SỐ 5, Tổ Dân phố", "TỔ DÂN PHỐ SỐ 5, Tổ Dân phố"),
        ("Tổng dân số phường", "Tổng dân số phường"),
        ("tổng số dân phố cổ", "tổng số dân phố cổ"),
        ("tong_dan_so", "tong_dan_so"),
    ],
)
def test_a_misread_residents_group_is_put_right(text, right):
    assert plan_review.right_accents(text, ASK) == right


def test_a_request_that_says_the_words_keeps_them():
    ask = "viết bài về từ tổng dân phố"
    assert plan_review.right_accents("tổng dân phố", ask) == "tổng dân phố"


def test_the_planner_is_told_how_to_read_office_words():
    note = plan_review.request_note(
        "soan file word thu moi hop phu huynh toi thu sau", "Thư mới họp phụ huynh"
    )
    assert "“thư mời” for “thu moi”" in note
    assert "“họp phụ huynh” for “hop phu huynh”" in note
    note = plan_review.request_note("tao file word bang gia giay moi", "Bảng giá")
    assert "giấy mời" not in note


@pytest.mark.parametrize(
    "text,kept",
    [
        (
            "Thứ Bảy, ngày ... tháng ... năm 2026 (Người dùng cần điền ngày cụ thể).",
            "Thứ Bảy, ngày ... tháng ... năm 2026.",
        ),
        ("Địa điểm: [Tên phố] (bạn cần bổ sung sau)", "Địa điểm: [Tên phố]"),
        ("Ngày họp (người soạn điền ngày cụ thể)", "Ngày họp ……"),
        # A guide for the reader of the file, or plain brackets.
        ("Mã số: ...... (điền đủ 12 số)", None),
        ("Số CCCD (bạn cần điền đủ 12 số)", None),
        ("Họ tên (viết chữ in hoa)", None),
        ("Tổ dân phố (khu A)", None),
    ],
)
def test_only_a_note_to_the_author_is_dropped(text, kept):
    assert plan_wording.without_asides(text, ASK) == (kept or text)


def test_a_file_about_users_keeps_its_sentences():
    text = "Mã OTP (người dùng cần điền mã cụ thể)"
    ask = "Viết hướng dẫn cho người dùng ứng dụng"
    assert plan_wording.without_asides(text, ask) == text


@pytest.mark.parametrize(
    "text,source,shown",
    [
        # Live 2026-12-26, two notices.
        (
            "Mọi ý kiến gửi về Tổ trưởng trước 18 giờ cùng ngày./.",
            NOTICE,
            "Mọi ý kiến gửi về Tổ trưởng trước …… giờ cùng ngày./.",
        ),
        (
            "Trước 17 giờ, thứ Bảy, ngày 26/12/2026",
            NOTICE,
            "Trước …… giờ, thứ Bảy, ngày 26/12/2026",
        ),
        ("chậm nhất là 17h30 chiều nay", NOTICE, "chậm nhất là …… giờ chiều nay"),
        ("Hạn nộp: 16:00", NOTICE, "Hạn nộp: …… giờ"),
        (
            "phản hồi trước ngày 30/12/2026.",
            NOTICE,
            "phản hồi trước ngày ……/……/2026.",
        ),
        (
            "gửi trước 17 giờ ngày 30 tháng 12 năm 2026",
            NOTICE,
            "gửi trước …… giờ ngày ……/……/2026",
        ),
        ("Vui lòng báo trước 17 giờ cùng ngày", NOTICE, "báo trước …… giờ"),
        # The user gave it, in this or another form.
        ("có mặt trước 19 giờ", NOTICE, None),
        ("có mặt trước 7 giờ tối", NOTICE, None),
        ("nộp trước 17 giờ ngày 30/12/2026", "nộp trước 5 giờ chiều 30/12", None),
        ("nộp trước ngày 26/12/2026", NOTICE, None),
        ("có mặt trước 18 giờ 45", f"{NOTICE}, đến trước 15 phút", None),
        ("nộp trước ngày 31/12/2026", "thông báo nộp phí cuối tháng", None),
        # Not a deadline.
        ("Vui lòng báo trước 24 giờ", NOTICE, None),
        ("Vui lòng báo trước 2 giờ nếu vắng", NOTICE, None),
        ("Hạn chót: 15/02/2026", NOTICE, "Hạn chót: ……/……/2026"),
        ("nhà xây trước ngày 15/10/1993", NOTICE, None),
        ("Khai mạc lúc 8 giờ", NOTICE, None),
        ("trước khi họp", NOTICE, None),
    ],
)
def test_a_deadline_nobody_gave_becomes_dots(text, source, shown):
    result = plan_wording.open_deadlines(text, source, TODAY)
    if shown is None:
        assert result == text
        assert plan_wording.invented_deadlines([text], source, TODAY) == []
    else:
        assert shown in result
        assert plan_wording.invented_deadlines([text], source, TODAY)


@pytest.mark.parametrize(
    "subject,notice",
    [
        (NOTICE, True),
        (ASK, True),
        ("Giấy mời họp phụ huynh", True),
        ("Nội quy chung cư", False),
        ("Thông báo lịch trực Tết", False),
        ("Kế hoạch tổ chức hội nghị", False),
    ],
)
def test_only_a_notice_has_its_deadline_opened(subject, notice):
    assert plan_wording.is_notice(subject) is notice


def test_open_deadlines_are_open_places():
    texts = [
        "gửi về trước …… giờ cùng ngày",
        "Hạn nộp: …… giờ",
        "chậm nhất là ngày ……/……/2026",
        "Thời gian: …… giờ",
    ]
    assert plan_review.placeholders(texts) == [
        "trước …… giờ",
        "Hạn nộp: …… giờ",
        "chậm nhất là ngày ……/……",
    ]


def test_a_template_opens_the_deadline_nobody_gave():
    template = document_templates.library()["thong-bao"]
    raw = {
        "title": "Thông báo",
        "trich_yeu": "Về việc họp tổng dân phố",
        "mo_dau": ["Tổ trưởng thông báo họp (Người dùng cần điền ngày cụ thể)."],
        "noi_dung": [
            {
                "heading": "",
                "paragraphs": ["Họp lúc 19 giờ.", "Góp ý trước 18 giờ cùng ngày."],
            }
        ],
    }
    values, missing, _ = document_templates.clean_values(template, raw, NOTICE, TODAY)
    page = "\n".join(plan_wording.all_texts(values))
    assert "họp tổ dân phố" in page and "Người dùng" not in page
    assert "19 giờ" in page and "trước …… giờ cùng ngày" in page
    assert "chỗ trống (trước …… giờ)" in missing


def letter(*texts):
    """A decoded Word plan with these paragraphs."""
    return {
        "title": "Tài liệu",
        "blocks": [{"type": "paragraph", "text": text} for text in texts],
    }


@needs_sandbox
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ask,said",
    [
        (ASK, "Chỗ còn để trống trong tệp: trước …… giờ."),
        (
            "viết tài liệu về chung cư ra file word",
            "người dùng chưa cho: trước 17 giờ.",
        ),
    ],
)
async def test_the_answer_is_told_of_the_deadline(tmp_path, ask, said):
    plan = letter("Họp lúc 19 giờ thứ Bảy.", "Góp ý trước 17 giờ cùng ngày.")
    planner = Plans(plan)
    outcome = await create(tmp_path, planner, "docx", ask, "Tài liệu")
    assert outcome.state == "done" and len(planner.calls) == 1
    assert said in outcome.evidence.decode()
