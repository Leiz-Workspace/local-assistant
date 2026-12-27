"""File names as the document spells them, made-up e-mail addresses and streets (ADR-203 §45)."""

import pytest

from src.application.services import plan_review, plan_wording
from tests.test_document_tools import needs_sandbox
from tests.test_plan_review import Plans, create

ASK = "viet file word thong bao don ve sinh khu pho sang chu nhat"


def heading(text):
    return {"type": "heading", "level": 1, "text": text}


BODY = {"type": "paragraph", "text": "Thông báo của ông Nguyễn Văn Hùng, UBND phường."}


@pytest.mark.parametrize(
    "title,first,right",
    [
        # Live 2026-12-27.
        ("Thống báo dọn vệ sinh khu phố", "THÔNG BÁO", "Thông báo dọn vệ sinh khu phố"),
        (
            "Thong_bao_don_viet_sinh_khu_pho_27_12_2026",
            "THÔNG BÁO DỌN VỆ SINH KHU PHỐ SÁNG CHỦ NHẬT",
            "Thông báo dọn vệ sinh khu phố",
        ),
        (
            "Quyet_dinh_khen_ong_Nguyen_Van_Hung",
            "QUYẾT ĐỊNH KHEN ÔNG NGUYỄN VĂN HÙNG CỦA UBND",
            "Quyết định khen ông Nguyễn Văn Hùng",
        ),
        # The heading was a plain paragraph, and "bao" is also "bảo" in the text.
        (
            "Thong_bao_cat_nuoc_khu_pho_3",
            "THÔNG BÁO CẮT NƯỚC ĐỂ BẢO TRÌ TẠI KHU PHỐ 3",
            "Thông báo cắt nước khu phố 3",
        ),
        ("Ke_hoach_nam_2027", "Kế hoạch hoạt động", None),
        ("Thong_bao_hop", "THÔNG BÁO", None),
        # The document has the word with other letters, or not at all.
        ("Thông báo cắt điện", "THÔNG BÁO", None),
        ("THỐNG BÁO", "Thông báo họp", "THÔNG BÁO"),
    ],
)
def test_a_file_is_named_as_its_document_is_spelled(title, first, right):
    shown = plan_review.right_title(title, [heading(first), BODY], ASK)
    assert shown == (right or title)


def test_a_title_line_written_as_a_paragraph_names_the_file():
    lines = ["THÔNG BÁO CẮT NƯỚC", "Kính gửi Quý cư dân Khu phố 3,"]
    blocks = [{"type": "paragraph", "text": line} for line in lines]
    name = plan_review.right_title("Thong_bao_cat_nuoc_khu_pho_3", blocks, ASK)
    assert name == "Thông báo cắt nước khu phố 3"
    # A word the document lacks: its title line is taken.
    name = plan_review.right_title("Thong_bao_cat_nuoc_gap", blocks, ASK)
    assert name == "Thông báo cắt nước"


def test_a_file_name_as_a_title_and_a_mistyped_one_are_spelled_out():
    blocks = [heading("THÔNG BÁO"), heading("HỌP TỔ DÂN PHỐ")]
    name = plan_review.right_title("Thong_bao_hop_to_dan_pho.docx", blocks, ASK)
    assert name == "Thông báo họp tổ dân phố"
    dated = [*blocks, {"type": "paragraph", "text": "Ngày 2/1/2027"}]
    name = plan_review.right_title("Thong_bao_hop_to_dan_pho_2_1_2027", dated, ASK)
    assert name == "Thông báo họp tổ dân phố"
    # Only the user's own words hold the right ones.
    ask = "Viết file word thông báo dọn vệ sinh khu phố sáng chủ nhật"
    title = "Thong_bao_don_viet_sinh_khu_phot_27_12_2026"
    name = plan_review.right_title(title, [heading("THÔNG BÁO"), BODY], ask)
    assert name == "Thông báo dọn vệ sinh khu phố"
    # Words that are not close are another title.
    other = "Thong_bao_cat_dien_khu_pho"
    assert plan_review.right_title(other, [heading("THÔNG BÁO"), BODY], ask) == other


def test_a_name_the_user_gave_and_two_spellings_stay():
    blocks = [heading("THÔNG BÁO DỌN VỆ SINH KHU PHỐ"), BODY]
    ask = "viết file word tên Thong_bao_don_ve_sinh_khu_pho giúp tôi"
    name = "Thong_bao_don_ve_sinh_khu_pho"
    assert plan_review.right_title(name, blocks, ask) == name
    two = [heading("Bán bạn"), {"type": "paragraph", "text": "bản này"}]
    assert plan_review.right_title("Bàn giao", two, ASK) == "Bàn giao"


@pytest.mark.parametrize(
    "text,shown",
    [
        ("Email: banquanly@khuopho.edu.vn", "Email: ………………"),
        ("gửi về lan@gmail.com.", None),
        ("Ví dụ: ten@example.com", None),
        ("Tra cứu tại https://dichvucong.gov.vn", None),
    ],
)
def test_an_address_nobody_gave_becomes_dots(text, shown):
    source = "gửi về Lan@gmail.com"
    assert plan_wording.without_invented_email(text, source) == (shown or text)


@pytest.mark.parametrize(
    "row,shown",
    [
        # Live model, 2026-12-27.
        (["1", "Số điện thoại", "0912345678"], ["1", "Số điện thoại", "………………"]),
        (["1", "Điện thoại Ban quản lý:", "0912 345 678"], None),
        (["1", "Số điện thoại", "0987654321"], ["1", "Số điện thoại", "0987654321"]),
        (["1", "Mã hồ sơ", "0912345678"], ["1", "Mã hồ sơ", "0912345678"]),
    ],
)
def test_a_number_behind_its_label_in_a_row_becomes_dots(row, shown):
    table = {"type": "table", "header": ["STT", "Nội dung", "Chi tiết"], "rows": [row]}
    [block] = plan_wording.with_open_cells([table], ASK, "gọi 0987 654 321")
    assert block["rows"] == [shown or [*row[:2], "………………"]]
    # The user asked for made-up people.
    assert plan_wording.with_open_cells([table], ASK, None) == [table]


@pytest.mark.parametrize(
    "line,named",
    [
        (
            "Đường Nguyễn Văn Linh (từ cổng khu phố đến ngã tư)",
            ["Đường Nguyễn Văn Linh"],
        ),
        ("từ đường Lê Lợi đến phố Huế", ["đường Lê Lợi", "phố Huế"]),
        ("Đại lộ Bình Dương", ["Đại lộ Bình Dương"]),
        # The user's street, a street without a name, a block and a slogan.
        ("đường Quang Trung", []),
        ("Đường chính và vỉa hè", []),
        ("khu phố Văn Minh, tổ dân phố Hòa Bình", []),
        ("GIỮ ĐƯỜNG PHỐ SẠCH ĐẸP", []),
    ],
)
def test_a_street_nobody_named_is_told(line, named):
    source = "thông báo dọn vệ sinh ở quang trung"
    assert plan_wording.proposed_places([line], source) == named


@needs_sandbox
@pytest.mark.asyncio
async def test_the_file_and_the_note_of_a_live_notice(tmp_path):
    plan = {
        "title": "Thong_bao_don_viet_sinh_khu_pho_27_12_2026",
        "blocks": [
            heading("THÔNG BÁO DỌN VỆ SINH KHU PHỐ"),
            {"type": "paragraph", "text": "Dọn vệ sinh vào sáng Chủ nhật."},
            {"type": "paragraph", "text": "Email: banquanly@khuopho.edu.vn"},
            {
                "type": "table",
                "header": ["STT", "Khu vực"],
                "rows": [["1", "Đường Nguyễn Văn Linh (từ cổng khu phố)"]],
            },
        ],
    }
    outcome = await create(tmp_path, Plans(plan), "docx", ASK, "Thông báo")
    assert outcome.state == "done"
    evidence = outcome.evidence.decode()
    assert "Thông báo dọn vệ sinh khu phố" in evidence
    assert "khuopho" not in evidence and "viet_sinh" not in evidence
    assert plan_review.PROPOSED_PLACES + "Đường Nguyễn Văn Linh" in evidence
