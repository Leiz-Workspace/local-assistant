"""The planner writes headings in small letters and the host sets the capitals (ADR-203 §48)."""

import pytest

from apps.harness import document_tools
from src.application.services.plan_review import with_heading_case

ASK = "Viết file word thông báo sửa đường khu phố"


def headings(texts, request=ASK, capitals=True, title="Thông báo sửa đường khu phố"):
    blocks = [
        {"type": "heading", "level": level, "text": text} for level, text in texts
    ]
    blocks.insert(1, {"type": "paragraph", "text": "kính gửi các hộ dân"})
    shown = with_heading_case({"title": title, "blocks": blocks}, request, capitals)
    assert shown["blocks"][1] == blocks[1]
    return [block["text"] for block in shown["blocks"] if block["type"] == "heading"]


def test_the_main_heading_is_in_capitals_and_the_others_start_with_one():
    # Measured 2026-12-27.
    assert headings(
        [(1, "thông báo về việc sửa đường khu phố"), (2, "lịch trình thi công")]
    ) == ["THÔNG BÁO VỀ VIỆC SỬA ĐƯỜNG KHU PHỐ", "Lịch trình thi công"]


@pytest.mark.parametrize(
    "text,shown",
    [
        ("1. thời gian và địa điểm", "1. Thời gian và địa điểm"),
        ("II. kết quả", "II. Kết quả"),
        ("2.1. an ninh trật tự", "2.1. An ninh trật tự"),
        ("a) đối tượng", "a) Đối tượng"),
        ("a) Đối tượng", "a) Đối tượng"),
        ("LIÊN HỆ", "LIÊN HỆ"),
        ("iPhone và iPad", "iPhone và iPad"),
        ("5S trong sản xuất", "5S trong sản xuất"),
        ("ý kiến đóng góp", "Ý kiến đóng góp"),
        ("……", "……"),
    ],
)
def test_a_heading_starts_with_a_capital(text, shown):
    assert headings([(1, "Thông báo"), (2, text)])[1] == shown


@pytest.mark.parametrize(
    "text,shown",
    [
        # Measured 2026-12-27.
        ("Biên bản hoằp tổ dân phố", "BIÊN BẢN HỌP TỔ DÂN PHỐ"),
        ("BIÊN BẢN HOEP TỔ DÂN PHỐ", "BIÊN BẢN HỌP TỔ DÂN PHỐ"),
        ("Biên bản họp về việc sử đường", "BIÊN BẢN HỌP VỀ VIỆC SỬA ĐƯỜNG"),
        (
            "BIÊN BẢN HOEP TO DAN PHO VE VIET SUA DUONG",
            "BIÊN BẢN HỌP TỔ DÂN PHỐ VỀ VIỆC SỬA ĐƯỜNG",
        ),
        (
            "Biên bản họp tổ dân phố về việc mở đường",
            "BIÊN BẢN HỌP TỔ DÂN PHỐ VỀ VIỆC MỞ ĐƯỜNG",
        ),
        # Other words: no close one there, or the document has them.
        ("Biên bản họp mở đường", "BIÊN BẢN HỌP MỞ ĐƯỜNG"),
        ("Biên bản các hộ dân", "BIÊN BẢN CÁC HỘ DÂN"),
    ],
)
def test_a_mistyped_word_takes_the_one_of_the_title(text, shown):
    title = "Biên bản họp tổ dân phố về việc sửa đường"
    assert headings([(1, text)], title=title) == [shown]


def test_the_first_of_several_chapters_is_no_title():
    chapters = [(1, "Giới thiệu chung"), (1, "Kết luận")]
    assert headings(chapters) == ["Giới thiệu chung", "Kết luận"]
    # The words of the file's name show the title, whatever follows it.
    assert headings([(1, "Thông báo sửa đường"), (1, "Kết luận")]) == [
        "THÔNG BÁO SỬA ĐƯỜNG",
        "Kết luận",
    ]


def test_a_heading_the_user_gave_stays():
    ask = "Viết file word giới thiệu quán, tiêu đề: Quán Cà Phê Mộc"
    assert headings([(1, "Quán Cà Phê Mộc")], ask) == ["Quán Cà Phê Mộc"]
    # Without "tiêu đề" the words only say what the file is about.
    ask = "Viết file word Thông báo sửa đường"
    assert headings([(1, "Thông báo sửa đường")], ask) == ["THÔNG BÁO SỬA ĐƯỜNG"]


def test_markdown_and_english_keep_small_letters():
    assert headings([(1, "thông báo")], capitals=False) == ["Thông báo"]
    ask = "Write a Word report on office safety"
    shown = headings([(1, "Report on office safety")], ask, title="Office safety")
    assert shown == ["Report on office safety"]


def test_a_document_without_a_heading_stays():
    plan = {"title": "đơn xin nghỉ", "blocks": [{"type": "paragraph", "text": "đơn"}]}
    assert with_heading_case(plan, ASK, True) == {**plan, "title": "Đơn xin nghỉ"}


@pytest.mark.parametrize("kind", ["docx", "md"])
def test_the_planner_is_told_to_write_small_letters(kind):
    assert document_tools.HEADING_NOTE in document_tools.INSTRUCTIONS[kind]


@pytest.mark.parametrize(
    "text,shown",
    [
        # Measured 2026-12-27: the last word of the heading was nobody's.
        ("Thông báo cúp điện tòa THỜI", "THÔNG BÁO CÚP ĐIỆN TÒA B"),
        ("Thông báo cúp điện tòa nhà B", "THÔNG BÁO CÚP ĐIỆN TÒA NHÀ B"),
        ("Thông báo cúp điện khẩn", "THÔNG BÁO CÚP ĐIỆN KHẨN"),
    ],
)
def test_a_last_word_nobody_said_takes_the_one_of_the_title(text, shown):
    title = "Thông báo cúp điện tòa B ngày 5-1"
    assert headings([(1, text)], title=title) == [shown]


def test_a_right_word_between_other_words_stays():
    """Three of three files said "Giới thiệu công về công ty" (2026-12-30)."""
    title = "Giới thiệu công ty vận tải Hoàng Long"
    text = "Giới thiệu chung về công ty vận tải Hoàng Long"
    assert headings([(1, text)], title=title) == [text.upper()]
