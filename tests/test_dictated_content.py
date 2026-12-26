"""A new document holds the lines the user dictated and nothing else (ADR-203 §28)."""

from datetime import datetime

import pytest

from apps.harness import document_tools
from src.application.services.dictated_content import Dictated, dictated, kept_to
from src.application.services.office_plan_contract import validate_plan
from tests.test_plan_script import parsed

RULES = "Giữ yên lặng sau 22 giờ. Không hút thuốc ở hành lang. Gọi 114 khi có cháy."
LINES = (
    "Giữ yên lặng sau 22 giờ.",
    "Không hút thuốc ở hành lang.",
    "Gọi 114 khi có cháy.",
)
ASK = "Tạo file word nội quy chung cư gồm đúng ba câu: " + RULES


def heading(text, level=1):
    return {"type": "heading", "level": level, "text": text}


def paragraph(text, **fields):
    return {"type": "paragraph", "text": text, **fields}


def items(*texts, ordered=False):
    return {"type": "list", "ordered": ordered, "items": list(texts)}


@pytest.mark.parametrize(
    ("said", "lines", "title"),
    [
        (ASK, LINES, True),
        ("tao file word noi quy gom dung 2 cau: Di nhe. Noi khe.", 2, True),
        ("Tạo file word chỉ ghi hai dòng: Họp lúc 19 giờ. Mang giấy mời.", 2, False),
        (
            "Viết word, chỉ có đúng 2 câu sau, không thêm gì khác: Cúp nước. Trữ nước.",
            2,
            False,
        ),
        ("Tạo word gồm ba câu: Tắt chuông. Đến đúng giờ. Tắt điện khi ra về.", 3, True),
        ("Tạo word danh sách gồm đúng 3 món: kem, khăn và nước", 3, True),
        ("Tạo word danh sách đúng 2 mục:\n1. Kem chống nắng\n2. Khăn tắm", 2, True),
        ("Tạo word đúng 2 câu: 1. Đi nhẹ. 2. Nói khẽ.", 2, True),
        ('Tạo word đúng 2 câu: "Đi nhẹ. Nói khẽ."', 2, True),
        ("Tạo word đúng 2 câu: Đi nhẹ. Nói khẽ. Không thêm gì nữa.", 2, False),
        ("Tạo word đúng 2 câu: Nếu có cháy, gọi 114. Không thêm muối.", 2, True),
        ("Viết bằng tiếng Việt file word đúng 2 câu: Đi nhẹ. Nói khẽ.", 2, True),
        ("Tạo word có tiêu đề Nội quy, chỉ ghi 2 câu: Đi nhẹ. Nói khẽ.", 2, True),
        (
            "Create a Word file with exactly two sentences: Be quiet. No smoking.",
            2,
            True,
        ),
        ("Tạo file word chỉ ghi: Hẹn gặp TP. Hồ Chí Minh lúc 9:30.", 1, False),
    ],
)
def test_the_dictated_lines_are_read(said, lines, title):
    content = dictated(said)
    assert content.title is title
    if isinstance(lines, tuple):
        assert content.lines == lines
    else:
        assert len(content.lines) == lines


@pytest.mark.parametrize(
    "said",
    [
        "Tạo file word có lời mở đầu ngắn và đúng ba câu: Đi nhẹ. Nói khẽ. Cười duyên.",
        "Tạo file word gồm đúng hai câu về nước sạch",
        "Tạo word đúng ba câu: Đi nhẹ. Nói khẽ.",
        "Tạo báo cáo word chỉ gồm 3 mục: Doanh thu; Chi phí; Lợi nhuận",
        "Dịch sang tiếng Anh vào file word đúng 2 câu: Đi nhẹ. Nói khẽ.",
        "Tạo hai file word, mỗi file đúng 2 câu: Đi nhẹ. Nói khẽ.",
        "Viết word đúng 2 câu: câu 1 nói về nước; câu 2 nói về điện",
        "Tạo báo cáo word chỉ gồm: doanh thu, chi phí",
    ],
)
def test_an_unclear_exact_request_only_reminds_the_planner(said):
    assert dictated(said) == Dictated()


@pytest.mark.parametrize(
    "said",
    [
        "",
        "Tạo file word giới thiệu ngắn về lợi ích của việc đi bộ",
        "Viết đơn xin nghỉ phép, tôi chỉ có thông tin sau: tên An, nghỉ 2 ngày",
        "Tạo file word trả lời, tôi có hai câu hỏi: Vì sao trời xanh? Vì sao biển mặn?",
        "Tạo báo cáo word gồm 3 mục: Doanh thu; Chi phí; Lợi nhuận",
        "Viết báo cáo khoảng 3 câu: nêu doanh thu",
    ],
)
def test_other_requests_are_left_to_the_planner(said):
    assert dictated(said) is None


def test_extra_text_goes_and_the_planned_blocks_stay():
    plan = {
        "title": "Nội quy",
        "blocks": [
            heading("Nội quy chung cư"),
            paragraph("Để đảm bảo an toàn, xin tuân thủ:"),
            items(*LINES, ordered=True),
            heading("Lưu ý", 2),
            paragraph("Cảm ơn quý cư dân."),
        ],
    }
    assert kept_to(plan, dictated(ASK))["blocks"] == [
        heading("Nội quy chung cư"),
        items(*LINES, ordered=True),
    ]


@pytest.mark.parametrize(
    "blocks",
    [
        [paragraph("Giữ yên lặng từ 22 giờ và không hút thuốc.")],
        [items(LINES[1], LINES[0], LINES[2])],
        [paragraph(LINES[0]), items(*LINES)],
        [items(*LINES[:2])],
        [paragraph(RULES)],
    ],
    ids=["reworded", "order", "twice", "missing", "one-paragraph"],
)
def test_a_plan_without_the_exact_lines_is_written_by_the_host(blocks):
    plan = {"title": "Nội quy", "blocks": [heading("Nội quy"), *blocks]}
    kept = kept_to(plan, dictated(ASK))
    assert kept["blocks"] == [heading("Nội quy"), *map(paragraph, LINES)]
    validate_plan("docx", kept)


def test_a_file_that_holds_only_two_lines_has_no_title():
    said = "Tạo file word chỉ ghi hai dòng: Họp lúc 19 giờ. Mang giấy mời."
    plan = {"title": "Họp", "blocks": [heading("THÔNG BÁO"), paragraph("Kính mời.")]}
    assert kept_to(plan, dictated(said))["blocks"] == [
        paragraph("Họp lúc 19 giờ."),
        paragraph("Mang giấy mời."),
    ]


def test_an_odd_plan_is_left_to_the_validator():
    for plan in (None, [], {"title": "x"}, {"title": "x", "blocks": "y"}):
        assert kept_to(plan, dictated(ASK)) is plan


@pytest.mark.parametrize("kind", ["docx", "md"])
def test_the_host_keeps_the_file_to_the_owners_words(kind):
    """The agent's own request may have lost "đúng ba câu"; the owner's message decides."""
    call = parsed(f"/{kind} Viết nội quy chung cư", owner_text=ASK)
    raw = {"title": "Nội quy", "blocks": [heading("Nội quy"), paragraph("Xin chào.")]}
    plan = validate_plan(kind, raw)
    decoded, checked = document_tools.keep_dictated(call, kind, raw, plan, [])
    assert decoded["blocks"] == [heading("Nội quy"), *map(paragraph, LINES)]
    assert checked["dictated"] == 3
    lines, _ = document_tools.describe_plan(kind, checked)
    assert any("đúng 3 câu" in line for line in lines)
    task = document_tools.planner_messages(call, kind, [], datetime(2026, 12, 26))[-1][
        "content"
    ]
    assert ASK in task and "Host note: the user fixed" in task


def test_other_files_and_requests_keep_the_planned_content():
    raw = {"title": "Đi bộ", "blocks": [paragraph("Đi bộ tốt cho tim.")]}
    plan = validate_plan("docx", raw)
    call = parsed("/docx Giới thiệu lợi ích của đi bộ")
    assert document_tools.keep_dictated(call, "docx", raw, plan, []) == (raw, plan)
    task = document_tools.planner_messages(call, "docx", [], datetime(2026, 12, 26))[
        -1
    ]["content"]
    assert "Host note" not in task
    sheet = parsed("/xlsx bảng", owner_text=ASK)
    assert document_tools.keep_dictated(sheet, "xlsx", raw, plan, []) == (raw, plan)


def test_a_line_past_the_block_limit_keeps_the_planned_file():
    said = "Tạo file word chỉ ghi: " + "a" * 200_000
    raw = {"title": "Dài", "blocks": [paragraph("Ngắn.")]}
    plan = validate_plan("docx", raw)
    call = parsed("/docx Viết", owner_text=said)
    assert document_tools.keep_dictated(call, "docx", raw, plan, []) == (raw, plan)


def test_the_answer_sees_the_whole_text_of_a_short_file():
    blocks = [heading("Điện"), paragraph("Tắt đèn khi\nra ngoài."), items("Rút sạc.")]
    plan = validate_plan("docx", {"title": "Điện", "blocks": blocks})
    lines, _ = document_tools.describe_plan("docx", plan)
    assert "- Tắt đèn khi ra ngoài." in lines and "- Rút sạc." in lines


@pytest.mark.parametrize(
    "extra",
    [
        paragraph("Câu dài. " * 100),
        {"type": "table", "header": ["A"], "rows": [["1"]]},
    ],
    ids=["long", "table"],
)
def test_a_longer_file_shows_its_text_by_section(extra):
    blocks = [paragraph("Tắt đèn."), extra]
    plan = validate_plan("docx", {"title": "Điện", "blocks": blocks})
    lines, _ = document_tools.describe_plan("docx", plan)
    assert "- Tắt đèn." not in lines and "  - Tắt đèn." in lines
