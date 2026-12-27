"""Days of the week nobody gave are named, and remarks behind words go (ADR-203 §47)."""

from datetime import date
from types import SimpleNamespace

import pytest

from apps.harness.answer_denials import with_proposal_note
from apps.harness.routes import answer_with_proposed_details
from src.application.services import plan_review, plan_wording

TODAY = date(2026, 12, 27)
ASK = "viet file word thong bao sua duong khu pho tu thu hai"
TABLE = ["Thứ Hai - Thứ Tư", "Thứ Năm - Thứ Bảy", "Chủ Nhật"]


@pytest.mark.parametrize(
    "ask,texts,days",
    [
        # Live 2026-12-27.
        (ASK, ["Từ thứ Hai tuần tới đến khi hoàn thành.", *TABLE], TABLE),
        (ASK, ["Thứ Hai", "sửa từ thứ Hai", "SỬA ĐƯỜNG TỪ THỨ HAI"], []),
        (ASK, ["Làm việc: thứ 2 đến thứ 6", "thứ 2 đến thứ 6"], ["thứ 2 đến thứ 6"]),
        ("cắt nước từ thứ tư đến thứ sáu", ["Thứ Năm", "Thứ Tư – Thứ Sáu"], []),
        ("cat nuoc tu thu tu den thu sau", ["Thứ Năm", "Thứ Bảy"], ["Thứ Bảy"]),
        ("trực từ thứ sáu đến thứ hai", ["Chủ nhật", "Thứ Ba"], ["Thứ Ba"]),
        # Days that follow from the user's words.
        ("họp ngày 5/1", ["Thứ Ba"], []),
        ("họp tối mai", ["Tối thứ Hai"], []),
        ("dọn vệ sinh cuối tuần", ["Sáng Chủ nhật"], []),
        ("sửa đường trong vòng 5 ngày", ["Thứ Năm"], []),
        # A day beside a date is named with the date.
        ("thông báo họp", ["Thứ Hai, ngày 28/12/2026", "28/12/2026 (Thứ Hai)"], []),
        ("thông báo họp", ["Thứ Hai, ngày ……/……"], ["Thứ Hai"]),
        # A count, not a day.
        ("thông báo họp", ["Lần thứ hai", "người thứ ba", "Khu phố thứ hai"], []),
        ("thông báo họp", ["Thứ nhất, giữ trật tự.", "Thứ hai, đúng giờ."], []),
    ],
)
def test_the_days_nobody_gave_are_listed(ask, texts, days):
    assert plan_wording.proposed_weekdays(texts, ask, TODAY) == days


@pytest.mark.parametrize(
    "subject,told",
    [
        ("Viết thông báo cắt nước, có bảng lịch từng tòa", True),
        ("Viết giấy mời họp kèm chương trình", True),
        ("Viết kế hoạch dọn vệ sinh", False),
        ("Lập thời khóa biểu lớp 5A", False),
    ],
)
def test_a_notice_with_a_timetable_still_owns_its_times(subject, told):
    assert plan_wording.tells_when(subject) == told


def _result(answer, told):
    return SimpleNamespace(
        answer=answer,
        artifacts=[object()],
        observations=[
            SimpleNamespace(tool="doc.create_docx", state="completed", text=told)
        ],
    )


def test_the_answer_says_that_the_days_are_a_proposal():
    told = "\n".join(plan_review.weekday_lines(TABLE))
    shown = answer_with_proposed_details(_result("Đã tạo tệp.", told))
    assert shown.endswith(
        "Lưu ý: “Thứ Hai - Thứ Tư”, “Thứ Năm - Thứ Bảy”, “Chủ Nhật” trong tệp là do tôi đề "
        "xuất, bạn chưa cho chi tiết này. Hãy kiểm tra lại trước khi dùng."
    )
    assert plan_review.weekday_lines([]) == []


@pytest.mark.parametrize(
    "answer,noted",
    [
        ("Lịch từng việc trong bảng là do tôi đề xuất.", False),
        ("Thứ Năm - Thứ Bảy là do tôi đề xuất.", False),
        ("Tên các đội thi công là do tôi đề xuất.", True),
        ("Đổ bê tông: Thứ Năm - Thứ Bảy.", True),
    ],
)
def test_the_note_is_added_only_when_the_answer_is_silent(answer, noted):
    assert bool(with_proposal_note(answer, ["Thứ Năm - Thứ Bảy"])) == noted


@pytest.mark.parametrize(
    "text,shown",
    [
        # A development run, 2026-12-27.
        (
            "Từ thứ Hai tuần tới (cần xác nhận ngày chính xác).",
            "Từ thứ Hai tuần tới …….",
        ),
        (
            "Các tuyến đường trong khu phố (cần kiểm tra danh sách chi tiết).",
            "Các tuyến đường trong khu phố …….",
        ),
        ("Ngày 28/12/2026 (cần xác nhận ngày chính xác)", "Ngày 28/12/2026 ……"),
        ("Nhà văn hóa (cần xác nhận địa điểm)", "Nhà văn hóa ……"),
        # The only sign that a figure is a guess.
        ("Phí 120.000 đồng (cần xác nhận số tiền chính xác)", None),
        # For the reader.
        ("Đơn (cần xác nhận của công an phường)", None),
        ("Bình chữa cháy (cần kiểm tra hàng tháng)", None),
        ("Lịch trực (cần xác nhận lại ngày với tổ trưởng)", None),
        ("Phiếu (cần điền đầy đủ, chi tiết)", None),
    ],
)
def test_a_remark_to_the_author_behind_words_leaves_an_open_place(text, shown):
    assert plan_wording.without_asides(text, ASK) == (shown or text)


def test_a_remark_the_user_asked_for_stays():
    text = "Từ thứ Hai (cần xác nhận ngày chính xác)"
    ask = "viết thông báo, chỗ nào chưa chắc ghi cần xác nhận"
    assert plan_wording.without_asides(text, ask) == text


def test_an_open_place_behind_words_names_its_row():
    rows = [
        ["1", "Thời gian thực hiện", "Từ thứ Hai tuần tới ……."],
        ["2", "Địa điểm", "Nhà văn hóa"],
        ["3", "Tổ trưởng ……", "Có mặt"],
    ]
    table = {"type": "table", "header": ["STT", "Nội dung", "Ghi chú"], "rows": rows}
    assert plan_wording.open_people([table]) == ["dòng Thời gian thực hiện"]


@pytest.mark.parametrize(
    "cell,shown",
    [
        # A development run, 2026-12-27.
        ("Cần kiểm tra tên đơn vị thi công", "………………"),
        ("Cần kiểm tra theo tiến độ thực tế", "………………"),
        ("Cần kiểm tra theo định kỳ hằng tháng", None),
        ("Cần kiểm tra bình chữa cháy", None),
    ],
)
def test_a_cell_that_is_only_a_doubt_becomes_dots(cell, shown):
    assert plan_wording.without_doubts(cell, ASK) == (shown or cell)
