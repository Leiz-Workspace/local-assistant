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
        f"Tạo một file Word {LONG} dựa trên dữ liệu và một file Excel đính kèm",
    ],
)
def test_an_unjoined_or_refused_kind_stays_out(text):
    assert creation_intent(text) == {DOCX}
