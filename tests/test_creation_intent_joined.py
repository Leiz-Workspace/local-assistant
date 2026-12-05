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
        (f"Tạo một file Word {LONG} và file Excel liệt kê tên sách", {DOCX, XLSX}),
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
    ],
)
def test_an_unjoined_or_refused_kind_stays_out(text):
    assert creation_intent(text) == {DOCX}
