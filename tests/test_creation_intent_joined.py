"""A file kind joined to an accepted one shares its request verb past WINDOW (live 2026-12-05).

"Tạo một file Word giới thiệu 3 cuốn sách hay về lịch sử Việt Nam và một file Excel ..."
offered only the Word tool: "Excel" sat more than WINDOW characters after "Tạo", so the
requested workbook could never be created.
"""

import pytest

from src.application.services.creation_intent import WINDOW, creation_intent

DOCX, XLSX, CSV = "doc.create_docx", "sheet.create_xlsx", "file.create_csv"
LONG = "giới thiệu 3 cuốn sách hay về lịch sử Việt Nam thời kỳ cận đại"


@pytest.mark.parametrize(
    "text,expected",
    [
        (f"Tạo một file Word {LONG} và một file Excel liệt kê tên sách", {DOCX, XLSX}),
        (
            "Create a Word report that introduces three classic novels in some detail,"
            " and an Excel file listing the authors",
            {DOCX, XLSX},
        ),
        (
            f"Tạo một báo cáo Word {LONG}, một file Excel so sánh và một file CSV",
            {DOCX, XLSX, CSV},
        ),
        # Live 2026-12-28: without "một" only the Word file was made.
        (f"Tạo file Word {LONG} và file Excel danh sách 10 hộ để ký tên", {DOCX, XLSX}),
        (f"Tạo file Word {LONG}, bảng Excel chi phí từng mục", {DOCX, XLSX}),
        (f"Tạo file Word {LONG} và làm file Excel chấm công", {DOCX, XLSX}),
        (
            "Tạo file Word giấy mời họp tổ dân phố lúc 19 giờ, thứ bảy, ngày 2/1 và file Excel"
            " danh sách hộ",
            {DOCX, XLSX},
        ),
    ],
)
def test_a_joined_kind_past_the_window_is_requested(text, expected):
    assert (
        text.lower().index("excel")
        - text.lower().index("tạo" if "Tạo" in text else "create")
        > WINDOW
    )
    assert creation_intent(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        f"Tạo một file Word {LONG}, không cần file Excel",
        f"Tạo một file Word {LONG} dựa trên dữ liệu và đọc file Excel",
        f"Tạo một file Word {LONG}. Bạn có file Excel không?",
        f"Tạo một file Word {LONG} theo file Excel đính kèm",
        f"Tạo một file Word {LONG}, file Excel mình gửi hôm qua có dữ liệu",
        f"Tạo một file Word {LONG}; một file Excel thì để sau",
        # Post-sweep review: a topic, a declined list or an existing file never joins.
        "Viết một file Word so sánh chi tiết ưu nhược điểm giữa Google Sheets và Excel cho"
        " sinh viên năm nhất",
        "Create a Word document explaining the differences between Google Sheets and Excel",
        "Tạo một file Word hướng dẫn nhân viên kế toán mới cách kết nối Power BI với Excel",
        "Tạo một file Word hướng dẫn chi tiết cho nhân viên mới cách dùng các phím tắt"
        " trong Word và Excel",
        f"Tạo một file Word {LONG}, không cần Excel và CSV",
        "Create a Word report introducing three good books on modern Vietnamese history,"
        " without Excel and CSV files",
        f"Tạo một file Word {LONG} và file Excel mình gửi hôm qua",
        f"Tạo một file Word {LONG} cùng file Excel",
        f"Tạo một file Word {LONG} và file Excel có sẵn",
        f"Tạo một file Word {LONG} và Excel nâng cao",
        f"Tạo một file Word {LONG} theo mẫu và file Excel danh sách",
        f"Tạo một file Word {LONG} và slide này",
        # The last item of a list the file is about.
        "Tạo file Word hướng dẫn nhân viên mới dùng máy in, máy chiếu và bảng tính Excel cơ bản",
        "Soạn hợp đồng Word thiết kế website, bên B bàn giao mã nguồn, tài liệu hướng dẫn và"
        " file Excel dữ liệu",
        "Tạo file Word biên bản bàn giao gồm máy tính, hồ sơ giấy và file Excel theo dõi kho",
        "Tạo file Word biên bản họp, nội dung thống nhất ngân sách, tiến độ và slide giới thiệu"
        " sản phẩm",
        "Tạo file Word kế hoạch bài dạy với đồ dùng là tranh ảnh, phiếu học tập và slide bài"
        " giảng",
        f"Tạo một file Word {LONG} dựa trên dữ liệu và một file Excel đính kèm",
    ],
)
def test_an_unjoined_or_refused_kind_stays_out(text):
    assert creation_intent(text) == {DOCX}


def test_slides_named_without_the_word_file_are_requested():
    text = (
        "Soạn file Word quy định sử dụng phòng gym của khu chung cư cho cư dân và khách"
    )
    text += " thuê ngắn hạn và slide 4 trang tóm tắt"
    assert creation_intent(text) == {DOCX, "deck.create_pptx"}
