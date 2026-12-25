"""Requests typed without Vietnamese accents (ADR-203 §29)."""

import pytest

from src.application.services.creation_intent import creation_intent
from src.application.services.file_claim_guard import fold
from src.application.services.unaccented_request import says_yes, with_accents

WORD, SHEET = "doc.create_docx", "sheet.create_xlsx"
OFFER = "Bạn có muốn mình tạo file Word không?"


@pytest.mark.parametrize(
    ("text", "tool"),
    [
        ("tao file word noi quy chung cu gom dung ba cau: Giu yen lang.", WORD),
        ("viet cho toi mot file word don xin nghi phep", WORD),
        ("Soan thong bao cup nuoc ra word", WORD),
        ("viet file word thong bao hop to dan pho", WORD),
        ("minh can mot file word", WORD),
        ("can file word don xin viec", WORD),
        ("lam file word ke hoach lam viec", WORD),
        ("tao file word ve lich su viet nam", WORD),
        ("xuat bang luong ra excel", SHEET),
        ("lap bang luong excel", SHEET),
        ("cho toi file excel tong hop chi phi", SHEET),
        ("doi bang nay thanh file excel", SHEET),
        ("tao bao gia dich vu ra file excel", SHEET),
        ("tao slide gioi thieu cong ty", "deck.create_pptx"),
        ("xuat ra pdf giup minh", "doc.create_pdf"),
    ],
)
def test_a_file_is_offered_for_an_unaccented_request(text, tool):
    assert creation_intent(text) == {tool}


@pytest.mark.parametrize(
    "text",
    [
        "dung tao file word",
        "lam on dung lam file word",
        "khong can file word dau",
        "lam sao de tao file word",
        "lam viec voi file word the nao",
        "doc file word nay giup toi",
        "tom tat file word nay",
        "sua file word do",
        "lam lai file word do giup toi",
        "viet lai cau dau trong file word",
        "them hang Kem 25 vao file excel",
        "chuyen file word nay sang pdf",
        "luu y file excel co cong thuc",
        "file excel nay co gi",
        "viet mot bai tho ve me",
        # English.
        "can you open the file word",
        "I can file Word reports",
        "Summarize the Viet restaurant word file",
        "The lap can show a word file",
    ],
)
def test_no_file_is_offered_for_other_unaccented_text(text):
    assert creation_intent(text) == frozenset()


@pytest.mark.parametrize(
    "text",
    [
        "Tạo file Excel, không cần Word",
        "Xuất ra excel thay vì word",
        "Tạo file Word giới thiệu công ty và một file Excel chi phí",
        "Chuyển nội dung này sang Word",
        "Viết giải thích về file Word",
        "Viết công thức Excel tính tổng",
        "Đọc file Word đính kèm rồi trả lời",
        "Tôi không muốn tạo file Word",
        "Xuất bảng này ra CSV",
        "Làm bài thuyết trình về an toàn điện",
    ],
)
def test_the_same_request_reads_the_same_without_accents(text):
    assert creation_intent(fold(text)) == creation_intent(text)


@pytest.mark.parametrize(
    ("reply", "agrees"),
    [
        ("co, lam di", True),
        ("dong y", True),
        ("ok tao di", True),
        ("duoc roi", True),
        ("da lam roi", False),
        ("chan lam", False),
        ("co gi moi khong", False),
        ("khong", False),
        ("", False),
    ],
)
def test_an_unaccented_yes_accepts_the_offer(reply, agrees):
    assert says_yes(reply) is agrees
    assert (creation_intent(reply, OFFER) == {WORD}) is agrees


@pytest.mark.parametrize(
    "line",
    [
        "tạo file word don xin viec",
        "create a word file about viet nam history",
        "can you put the table in the excel file",
        "convert this doi list to excel",
        "",
        "123",
    ],
)
def test_accented_and_english_lines_stay_as_they_are(line):
    assert with_accents(line) == line


def test_a_service_quote_is_not_a_translation():
    assert creation_intent("Tạo báo giá dịch vụ ra file excel") == {SHEET}
    assert creation_intent("Viết bản dịch file Word này") == frozenset()
