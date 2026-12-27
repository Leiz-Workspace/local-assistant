"""Notes to the author leave a finished file, whatever their wording (ADR-233)."""

import pytest

from src.application.services.document_templates import price_unit
from src.application.services.plan_wording import without_doubts
from src.application.services.author_words import (
    OPEN,
    without_author_cells,
    without_author_words,
    without_leftovers,
)


@pytest.mark.parametrize(
    ("text", "wanted"),
    [
        ("NEEDS_CHECK", OPEN),
        ("[Chức vụ, cần kiểm tra]", f"Chức vụ: {OPEN}"),
        ("Tôi là [Tên Công Ty] tại đây", f"Tôi là {OPEN} tại đây"),
        ("đăng tại [Link đăng ký tham gia/Website].", f"đăng tại {OPEN}."),
        ("Địa điểm: Cần xác định cụ thể", f"Địa điểm: {OPEN}"),
        ("Lập ngày 2026-12-27", "Lập ngày 27/12/2026"),
        ("Chưa cập nhật số liệu", OPEN),
        (
            "Đã xử lý (mô tả ngắn gọn, nếu không có thông tin thì bỏ qua)",
            "Đã xử lý",
        ),
    ],
)
def test_notes_to_the_author_become_open_places(text, wanted):
    assert without_author_words(text, "Tạo file Word báo cáo") == wanted


@pytest.mark.parametrize(
    "text",
    [
        "Cần kiểm tra nhật ký vận hành trước khi bàn giao ca",
        "Lưu ý: Cần kiểm tra ngày hết hạn",
        "Cần xác nhận thông tin với Ban quản lý",
        "Nhân viên cập nhật số liệu vào cuối ngày",
        "Theo tiêu chuẩn ISO 9001 và TCVN",
        "Xem [tài liệu](https://example.org)",
        "Xem [Link đăng ký](https://example.org)",
        "Bấm [Link tải về] để nhận tệp",
        "Theo [Website Tổng cục Thống kê], dân số tăng 1%.",
    ],
)
def test_content_for_the_reader_stays(text):
    assert without_author_words(text, "Tạo file Word quy trình") == text


def test_words_the_user_wrote_stay():
    asked = "Tạo mẫu có [Tên khách], mã NEEDS_CHECK, ngày 2026-12-27"
    text = "Gửi [Tên khách], mã NEEDS_CHECK, ngày 2026-12-27"
    assert without_author_words(text, asked) == text


def test_cells_to_be_checked_are_open_and_remarks_empty():
    table = {
        "type": "table",
        "header": ["Tên hàng", "Số lượng", "Ghi chú"],
        "rows": [["NEEDS_CHECK", "12", "Cần kiểm tra số liệu"]],
    }
    ((cleaned),) = without_author_cells([table], "Tạo biên bản kiểm kê")
    assert cleaned["rows"] == [[OPEN, "12", ""]]
    assert without_author_cells([table], "Tạo checklist") == [table]


def test_outline_below_the_signature_is_dropped():
    outline = "Thư chúc: Lời cảm ơn chân thành; Lời chúc năm mới"
    items = ["Lời cảm ơn chân thành", "Lời chúc năm mới"]
    body = [{"type": "list", "ordered": False, "items": items}]
    end = [{"type": "paragraph", "text": "Trân trọng,"}]
    assert without_leftovers(body + end + body, outline) == body + end
    other = [{"type": "list", "ordered": False, "items": ["Nơi nhận: như trên"]}]
    assert without_leftovers(end + other, outline) == end + other


@pytest.mark.parametrize(
    ("text", "left"),
    [
        ("Phần này cần được cập nhật với số thực tế. Các mục gồm:", "Các mục gồm:"),
        ("Các ô trống trong bảng trên cần được điền đầy đủ thông tin.", ""),
        ("Phần mềm này cần được cập nhật hằng tháng", None),
        ("Số liệu cần được cập nhật hằng ngày", None),
    ],
)
def test_sentences_about_the_file_itself_go(text, left):
    assert without_doubts(text, "Tạo file word") == (text if left is None else left)


def test_a_guess_offered_to_the_author_goes():
    text = "Tối 31/12 (lúc 18:00 hoặc 19:00 - người dùng có thể điều chỉnh nếu cần)."
    assert without_author_words(text, "Tạo thư mời") == "Tối 31/12."


def test_a_price_keeps_its_unit():
    ask = "hợp đồng gia sư 2 buổi một tuần, 200 nghìn một buổi"
    assert price_unit(ask, 200000) == " cho mỗi buổi"
    assert price_unit("hợp đồng 50 triệu làm trong một tháng", 50000000) == ""


def test_bare_wishes_to_fill_in_are_open():
    assert without_author_words("Tên người tổ chức: (Cần điền)", "x").endswith(OPEN)
    assert without_author_words("Bảo vệ (cần xác định cụ thể)", "x") == "Bảo vệ"
    table = {
        "type": "table",
        "header": ["Nội dung", "Chi tiết"],
        "rows": [["Thời gian xử lý", "Cần kiểm tra và xác nhận"]],
    }
    state = {**table, "header": ["Thiết bị", "Tình trạng"]}
    ((cleaned),) = without_author_cells([table], "Viết thư")
    assert cleaned["rows"][0][1] == OPEN
    assert without_author_cells([state], "Viết thư") == [state]


@pytest.mark.parametrize(
    "text, left",
    [
        (
            "Lưu ý: Các con số trên được tính toán dựa trên dữ liệu cung cấp trong yêu cầu. "
            "Vui lòng kiểm tra lại số liệu thực tế trước khi in ấn và phát hành chính thức.",
            "",
        ),
        ("Vui lòng kiểm tra lại hồ sơ trước khi nộp cho nhà trường.", None),
        ("Hồ sơ gồm dữ liệu nêu trong yêu cầu báo giá của bên A.", None),
        ("Giá dựa trên số liệu nêu trong yêu cầu.", None),
        ("Vui lòng kiểm tra lại số điện thoại và địa chỉ trước khi in ấn.", None),
    ],
)
def test_a_remark_about_the_request_is_not_content(text, left):
    shown = without_doubts(text, "Viết thông báo kết quả thu quỹ")
    assert shown.strip() == (text if left is None else left)
