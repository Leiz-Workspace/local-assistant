"""Check who is named in charge and the number of points on a slide (ADR-203 §42)."""

from types import SimpleNamespace

import pytest

from apps.harness.answer_denials import with_proposal_note, with_right_counts
from apps.harness.document_tools import describe_plan
from apps.harness.routes import answer_with_proposed_details
from src.application.services.office_plan_contract import validate_plan
from src.application.services.plan_review import (
    PROPOSED_DUTIES,
    duty_lines,
    proposed_in,
)
from src.application.services.plan_wording import proposed_duties

REQUEST = "viet file word thong bao don ve sinh khu pho sang chu nhat"
TEAM = "Nhóm tình nguyện viên"


def table(title, *cells):
    return {
        "type": "table",
        "header": ["Công việc", title],
        "rows": [["Dọn rác", cell] for cell in cells],
    }


def test_people_in_charge_that_nobody_named_are_found_once():
    blocks = [
        {"type": "paragraph", "text": "Kính gửi"},
        table("Người phụ trách", TEAM, "nhóm tình nguyện viên", "Ban văn hóa khu phố"),
    ]
    assert proposed_duties(blocks, REQUEST) == [TEAM, "Ban văn hóa khu phố"]
    assert proposed_duties(blocks, f"{REQUEST}, nhom tinh nguyen vien don rac") == [
        "Ban văn hóa khu phố"
    ]


@pytest.mark.parametrize(
    "title,cell",
    [
        ("Công việc phụ trách", "Dọn cống rãnh"),
        ("Thời gian thực hiện", "Buổi sáng"),
        ("Đơn vị", "Kilôgam"),
        ("Người phụ trách", ""),
        ("Người phụ trách", "………………"),
        ("Người phụ trách", "Toàn thể cư dân"),
    ],
)
def test_other_columns_and_open_cells_are_left_alone(title, cell):
    assert proposed_duties([table(title, cell)], REQUEST) == []


def test_a_table_without_titles_or_with_short_rows_is_read():
    short = {"type": "table", "header": ["Việc", "Phụ trách"], "rows": [["Dọn rác"]]}
    bare = {"type": "table", "header": [], "rows": [["Dọn rác", TEAM]]}
    assert proposed_duties([short, bare], REQUEST) == []


def test_the_duties_reach_the_answer():
    told = "\n".join(duty_lines([TEAM, "Tổ trưởng"]))
    assert proposed_in(told, PROPOSED_DUTIES) == [TEAM, "Tổ trưởng"]
    noted = with_proposal_note("Đã tạo tệp.", [], (), (), [TEAM])
    assert noted.startswith("Đã tạo tệp.\n\nLưu ý: người phụ trách (“Nhóm")
    said = "Phân công trong bảng là do tôi đề xuất."
    assert with_proposal_note(said, [], (), (), [TEAM]) is None
    # Hours that are called proposed say nothing about the people.
    hours = "Giờ 7:00 là do tôi đề xuất."
    assert with_proposal_note(hours, [], (), (), [TEAM]).endswith("trước khi dùng.")


DECK = validate_plan(
    "pptx",
    {
        "title": "Tổ dân phố",
        "slides": [
            {"layout": "title", "title": "Tổ dân phố", "subtitle": "Đoàn kết"},
            {
                "layout": "bullets",
                "title": "Tiêu chí",
                "bullets": [f"Ý {letter}" for letter in "abcdefg"] + ["Đủ 20 mục"],
            },
            {
                "layout": "two_column",
                "title": "Hoạt động",
                "left": ["Họp dân", "Dọn rác"],
                "right": ["Địa chỉ: ……"],
            },
        ],
    },
)
TOLD = "\n".join(describe_plan("pptx", DECK)[0])


def test_the_summary_gives_the_number_of_points():
    assert "  [Slide 1: Tổ dân phố]\n" in TOLD
    assert "  [Slide 2: Tiêu chí] (8 ý)" in TOLD
    assert "  [Slide 3: Hoạt động] (3 ý: cột trái 2, cột phải 1)" in TOLD


def test_the_summary_of_a_document_counts_list_items_only():
    blocks = [
        {"type": "heading", "level": 1, "text": "Việc"},
        {"type": "paragraph", "text": "Gồm " + "nhiều việc " * 80},
        {"type": "list", "ordered": False, "items": ["Dọn rác", "Quét sân"]},
    ]
    plan = validate_plan("docx", {"title": "A", "blocks": blocks})
    assert "  [Việc] (2 ý)" in describe_plan("docx", plan)[0]


@pytest.mark.parametrize(
    "line,shown",
    [
        ("- **Slide 2:** Các tiêu chí (gồm 9 điểm: a, b)", "gồm 8 điểm"),
        ("Slide 3: **5 ý** về hoạt động", "**3 ý**"),
        # Live 2026-12-27: a numbered list, and the number one line below the slide.
        ("2. **Slide 2:** Liệt kê 9 tiêu chí", "Liệt kê 8 tiêu chí"),
        ("*   **Trang 2: Tiêu chí**\n    *   Liệt kê 9 tiêu chí: a", "Liệt kê 8 tiêu"),
        ("**Slide 2:**\n\n- Gồm 9 ý", "- Gồm 8 ý"),
        # The list below belongs to the slide only as far as it goes.
        ("- Slide 2: tiêu chí\n- Còn 12 mục cần điền", None),
        ("**Slide 2:** tiêu chí\n\nCòn 12 mục cần điền.\n- 12 mục", None),
        ("Slide 3:\n- Slide 7: 9 điểm", None),
        # Part of the points, the right number, a number of the slide, or another slide.
        ("Slide 2: nêu 3 điểm chính", None),
        ("Slide 2: 8 tiêu chí", None),
        ("Slide 2: đủ 20 mục", None),
        ("Slide 7: 9 điểm", None),
        ("Bộ slide có 12 ý ở slide 2", None),
    ],
)
def test_a_slide_is_not_said_to_have_more_points_than_it_has(line, shown):
    answer = f"Đã tạo tệp.\n{line}\nHết."
    fixed = with_right_counts(answer, TOLD)
    assert fixed is None if shown is None else shown in fixed


@pytest.mark.parametrize("decks", [1, 2])
def test_only_the_answer_about_one_deck_is_counted(decks):
    seen = SimpleNamespace(tool="deck.create_pptx", state="completed", text=TOLD)
    result = SimpleNamespace(
        answer="Slide 2: 9 điểm.",
        artifacts=[{"id": str(n)} for n in range(decks)],
        observations=[seen] * decks,
    )
    shown = answer_with_proposed_details(result)
    assert shown == ("Slide 2: 8 điểm." if decks == 1 else None)
