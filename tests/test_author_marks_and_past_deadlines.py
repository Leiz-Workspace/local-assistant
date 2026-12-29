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


@pytest.mark.parametrize(
    "header,row,shown",
    [
        # Live 2026-12-27, the second notice after the first fix.
        (["Công việc", "Người liên hệ"], ["Dọn cỏ", "Cần kiểm tra"], DOTS),
        (["Việc", "Số điện thoại"], ["Dọn cỏ", "(cần bổ sung sau)"], DOTS),
        (["Mục", "Thông tin chi tiết"], ["Địa chỉ", "Cần xác nhận lại."], DOTS),
        ([], ["Người phụ trách", "Cần điền"], DOTS),
        (["Việc", "Người phụ trách"], ["Y tế", "Cần xác định"], DOTS),
        (["Mũi", "Ngày tiêm"], ["Mũi 1", "Cần kiểm tra"], DOTS),
        (["Nội dung", "Địa chỉ"], ["Ban quản lý", "Cần kiểm tra và cập nhật"], DOTS),
        # What a table of checks has to say.
        (["Thiết bị", "Tình trạng"], ["Bình chữa cháy", "Cần kiểm tra"], None),
        (["Hộ", "Tình trạng liên hệ"], ["Số 5", "Cần kiểm tra"], None),
        (["Người trực", "Ghi chú"], ["Tổ 1", "Cần kiểm tra"], None),
        (["Việc", "Người phụ trách"], ["Dọn cỏ", "Tổ cần kiểm tra điện"], None),
    ],
)
def test_a_bare_check_becomes_dots_where_a_person_is_named(header, row, shown):
    table = {"type": "table", "header": header, "rows": [row]}
    [result] = plan_wording.with_open_cells([table], ASK, ASK)
    assert result["rows"] == [[row[0], shown or row[1]]]
    assert plan_wording.with_open_cells([table], "ghi cần kiểm tra vào bảng", ASK) == [
        table
    ]


@pytest.mark.parametrize(
    "cell,shown",
    [
        # A development run, 2026-12-27.
        ("Cần kiểm tra và điền tên đường cụ thể tại đây", DOTS),
        ("Cần xác nhận và bổ sung đơn vị thi công", DOTS),
        ("(Điền số điện thoại vào đây)", DOTS),
        ("Vui lòng nhập ngày bắt đầu tại đây", DOTS),
        # Work that somebody has to do.
        ("Cần kiểm tra và sửa bình chữa cháy", None),
        ("Điền phiếu khảo sát tại nhà văn hóa", None),
        ("Bổ sung nước uống", None),
        ("Ghi tên đăng ký tham gia", None),
    ],
)
def test_a_cell_that_asks_its_author_to_fill_it_becomes_dots(cell, shown):
    header = ["STT", "Nội dung", "Thông tin chi tiết"]
    rows = [["1", "Tên đường cần sửa", cell]]
    table = {"type": "table", "header": header, "rows": rows}
    [result] = plan_wording.with_open_cells([table], ASK, ASK)
    assert result["rows"] == [["1", "Tên đường cần sửa", shown or cell]]
    named = ["dòng Tên đường cần sửa"] if shown else []
    assert plan_wording.open_people([result]) == named


def test_a_cell_with_a_value_keeps_its_form():
    cell = {"value": "Cần kiểm tra", "bold": True}
    table = {"type": "table", "header": ["STT", "Họ tên"], "rows": [["1", cell], ["2"]]}
    [result] = plan_wording.with_open_cells([table], ASK, ASK)
    assert result["rows"] == [["1", {"value": DOTS, "bold": True}], ["2"]]
    assert plan_wording.with_open_cells([{"type": "table", "rows": []}], ASK, ASK)


@pytest.mark.parametrize(
    "title,cell,shown",
    [
        # A development run, 2026-12-27: the answer called this column empty.
        ("Số điện thoại liên hệ", "0901.234.567", DOTS),
        ("SĐT", "0909.xxx.xxx", DOTS),
        ("Liên hệ", "0902 345 678 (tổ 2)", f"{DOTS} (tổ 2)"),
        ("Số tài khoản", "123456789012", DOTS),
        ("Số điện thoại", "0912 345 678", None),
        ("Số điện thoại", "+84 912345678", None),
        ("Số điện thoại", "+84 912345679", DOTS),
        ("Số điện thoại", "Chủ nhật, ngày 27/12/2026", None),
        ("Kinh phí", "15.000.000", None),
        ("Mã số", "0901.234.567", None),
    ],
)
def test_a_number_nobody_gave_leaves_the_table(title, cell, shown):
    source = "gọi anh Hùng 0912345678 nhé"
    table = {"type": "table", "header": ["STT", title], "rows": [["1", cell]]}
    [result] = plan_wording.with_open_cells([table], ASK, source)
    assert result["rows"] == [["1", shown or cell]]
    # The user asked for made-up people.
    assert plan_wording.with_open_cells([table], ASK, None) == [table]


def test_a_number_with_open_places_leaves_a_sentence():
    text = "liên hệ qua số điện thoại: 0909.xxx.xxx."
    shown = f"liên hệ qua số điện thoại: {DOTS}."
    assert plan_wording.without_invented_contact(text, ASK) == shown
    assert plan_wording.without_invented_contact(text, text) == text


@pytest.mark.parametrize(
    "text,shown",
    [
        # A development run, 2026-12-27.
        (
            "qua số điện thoại tổng đài: 0909.567.890.",
            f"qua số điện thoại tổng đài: {DOTS}.",
        ),
        ("Hotline của Ban quản lý 1900 1234", f"Hotline của Ban quản lý {DOTS}"),
        ("số điện thoại của anh Hùng: 0912 345 678", None),
        ("Phí điện thoại mỗi tháng: 500.000 đồng", None),
        ("gọi điện thoại trước ngày 05/01/2027", None),
        ("gọi điện thoại từ 07:00 đến 09:30", None),
    ],
)
def test_words_between_the_label_and_the_number_do_not_hide_it(text, shown):
    source = "gọi anh Hùng 0912345678 nhé"
    assert plan_wording.without_invented_contact(text, source) == (shown or text)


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
                "header": ["Nhiệm vụ", "Số điện thoại liên hệ", "Người liên hệ"],
                "rows": [["Dọn rác", "[Cần kiểm tra]", "Cần kiểm tra"]],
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
    evidence = outcome.evidence.decode()
    assert "cột Số điện thoại liên hệ" in evidence and "cột Người liên hệ" in evidence


def test_a_row_that_only_says_to_check_is_open():
    """Measured 2026-12-27: every cell of a vaccination table held "Cần kiểm tra"."""
    header = ["Ngày tiêm", "Loại vắc-xin", "Ghi chú"]
    table = {"type": "table", "header": header, "rows": [["Cần kiểm tra"] * 3]}
    [result] = plan_wording.with_open_cells([table], ASK, ASK)
    assert result["rows"] == [[DOTS] * 3]


def test_an_empty_column_is_open_and_a_partly_filled_one_is_not():
    header = ["Hạng mục", "Ngân sách", "Ghi chú", "Môn"]
    rows = [["In ấn", "", "", "Cần kiểm tra"], ["Quà", "", "Gấp", "Cần kiểm tra"]]
    table = {"type": "table", "header": header, "rows": rows}
    [result] = plan_wording.with_open_cells([table], ASK, ASK)
    assert result["rows"] == [["In ấn", DOTS, "", DOTS], ["Quà", DOTS, "Gấp", DOTS]]


@pytest.mark.parametrize(
    "text,shown",
    [
        ("Người dùng cần điền cụ thể nội dung học và khung giờ vào các mục trống.", ""),
        ("Vui lòng bổ sung các thông tin này để hoàn thiện bảng lịch trình.", ""),
        (
            "Bảng chưa đủ. Người dùng cần điền các thông tin này trước khi sử dụng kế hoạch.",
            "Bảng chưa đủ.",
        ),
        (
            "Báo cáo tổng hợp tháng 12. Các số liệu cụ thể cần được kiểm tra và điền vào "
            "các phần tương ứng dựa trên dữ liệu thực tế.",
            "Báo cáo tổng hợp tháng 12.",
        ),
        ("Con số cần được xác minh từ sổ kế toán trước khi đưa vào báo cáo.", ""),
        ("Lưu ý: các con số trong bảng trên đều để trống.", ""),
        # Words to the readers of the file.
        ("Đơn cần được điền vào buổi sáng.", None),
        ("Hồ sơ cần được kiểm tra trước khi nộp.", None),
        ("Người dùng cần kiểm tra máy chiếu trước khi rời phòng.", None),
        ("Vui lòng điền phiếu khảo sát và nộp cho tổ trưởng.", None),
        ("Bạn cần cập nhật phần mềm hằng tuần.", None),
    ],
)
def test_a_sentence_to_the_author_is_left_out(text, shown):
    ask = "Viết kế hoạch ôn thi"
    assert plan_wording.without_doubts(text, ask) == (text if shown is None else shown)


@pytest.mark.parametrize(
    ("text", "source", "told"),
    [
        ("Cục Y tế: 024 3845 5555", "", "Cục Y tế: ……"),
        ("Tổng đài 1900 9095.", "gọi 19009095 khi cần", "Tổng đài 1900 9095."),
        ("Tổng đài 1900 9095", "", "Tổng đài ……"),
        ("1900 124", "", "……"),
        ("Gọi 0912.345.678 ngay", "", "Gọi …… ngay"),
        ("Gọi 115, năm 1954, 131.500 viên", "", "Gọi 115, năm 1954, 131.500 viên"),
        ("Giai đoạn 1900 1975 và 1900-1975", "", "Giai đoạn 1900 1975 và 1900-1975"),
    ],
)
def test_a_telephone_number_needs_a_source(text, source, told):
    """A deck on dengue fever gave a health office a number of its own (2026-12-29)."""
    assert plan_wording.without_invented_phone(text, source) == told
