"""Size, colors and text fit of the decks the host builds (ADR-203 §40)."""

import io

import pytest

from src.application.services.office_plan_contract import validate_plan
from src.infrastructure.deck_style import (
    BODY_HEIGHT,
    BODY_SIZES,
    BODY_TOP,
    BULLET_INDENT,
    COLUMN_WIDTH,
    CONTENT_WIDTH,
    MARGIN,
    POINT,
    SLIDE_HEIGHT,
    SLIDE_WIDTH,
    TABLE_SIZES,
    THEME_COLORS,
    TITLE_SIZES,
    fitting_size,
    line_count,
    table_rows,
    text_height,
    text_width,
)

pptx = pytest.importorskip("pptx")
LONG = ("Phối hợp với chính quyền địa phương giải quyết khó khăn. " * 6)[:299].strip()
SHORT = ["Dọn rác", "Trồng cây"]


def built(*slides):
    """Build a deck with the worker's own code and open it again."""
    from src.infrastructure.office_create_worker import create

    plan = validate_plan("pptx", {"title": "Thử", "slides": list(slides)})
    data, _ = create("pptx", plan, {})
    return pptx.Presentation(io.BytesIO(data))


def bullets(items, title="Mục"):
    return {"layout": "bullets", "title": title, "bullets": items}


def columns(left, right):
    return {"layout": "two_column", "title": "Mục", "left": left, "right": right}


def sizes(shape):
    """The explicit font sizes of a shape in points; None is the layout's own size."""
    return {
        run.font.size and run.font.size.pt
        for paragraph in shape.text_frame.paragraphs
        for run in paragraph.runs
    }


def test_the_text_uses_the_whole_width_of_the_slide():
    deck = built(
        {"layout": "title", "title": "Tổ 3", "subtitle": "Năm 2026"},
        bullets(SHORT),
        columns(SHORT, SHORT),
    )
    assert (deck.slide_width, deck.slide_height) == (SLIDE_WIDTH, SLIDE_HEIGHT)
    cover, single, double = deck.slides
    for shape in (*cover.placeholders, *single.placeholders, double.shapes.title):
        assert (shape.left, shape.width) == (MARGIN, CONTENT_WIDTH)
    left, right = double.placeholders[1], double.placeholders[2]
    assert left.left == MARGIN and left.left + left.width < right.left
    assert right.left + right.width == SLIDE_WIDTH - MARGIN


def test_no_part_of_the_template_reaches_past_the_slide():
    deck = built(bullets(SHORT))
    for sheet in (deck.slide_master, *deck.slide_layouts):
        for shape in sheet.placeholders:
            assert 0 <= shape.left and shape.left + shape.width <= SLIDE_WIDTH
            assert 0 <= shape.top and shape.top + shape.height <= SLIDE_HEIGHT


def test_the_colors_are_in_the_theme_and_the_layouts():
    deck = built({"layout": "title", "title": "Tổ 3"}, bullets(SHORT))
    theme = next(
        relation.target_part.blob.decode()
        for relation in deck.slide_master.part.rels.values()
        if relation.reltype.endswith("/theme")
    )
    assert all(value in theme for value in THEME_COLORS.values())
    assert theme.count('latin typeface="Times New Roman"') == 2
    assert "Calibri" not in theme
    cover, single = deck.slides
    assert cover.slide_layout.background.fill.fore_color.theme_color == 15
    names = [shape.name for shape in single.slide_layout.shapes]
    assert names.count("Accent bar") == 2
    # The slides themselves carry no decoration, so a changed theme changes them all.
    assert all(shape.is_placeholder for shape in (*cover.shapes, *single.shapes))


def test_short_text_keeps_the_size_of_the_layout():
    slide = built(bullets(SHORT)).slides[0]
    assert sizes(slide.placeholders[1]) == {None}
    assert sizes(slide.shapes.title) == {None}


def test_long_text_gets_a_smaller_size_that_fits():
    slide = built(bullets([LONG] * 8, title=("Tiêu đề dài " * 10).strip())).slides[0]
    (size,) = sizes(slide.placeholders[1])
    assert BODY_SIZES[-1] <= size < BODY_SIZES[0]
    height = text_height([LONG] * 8, size, CONTENT_WIDTH / POINT, indent=BULLET_INDENT)
    assert height <= BODY_HEIGHT / POINT
    (title,) = sizes(slide.shapes.title)
    assert title in TITLE_SIZES[1:]


def test_both_columns_get_the_size_of_the_fuller_one():
    slide = built(columns([LONG] * 8, SHORT)).slides[0]
    assert sizes(slide.placeholders[1]) == sizes(slide.placeholders[2]) != {None}


def test_the_fullest_columns_the_contract_allows_fit():
    size = fitting_size(
        [LONG] * 8, BODY_SIZES, COLUMN_WIDTH, BODY_HEIGHT, indent=BULLET_INDENT
    )
    height = text_height([LONG] * 8, size, COLUMN_WIDTH / POINT, indent=BULLET_INDENT)
    assert height <= BODY_HEIGHT / POINT


@pytest.mark.parametrize("cell,largest", [("Quét sân", True), (LONG[:90], False)])
def test_a_table_stays_on_the_slide(cell, largest):
    rows = [["Cột"] * 4] + [[cell] * 4] * 7
    slide = built({"layout": "table", "title": "Bảng", "table": rows}).slides[0]
    shape = next(shape for shape in slide.shapes if shape.has_table)
    heights = sum(row.height for row in shape.table.rows)
    assert shape.top == BODY_TOP and heights <= BODY_HEIGHT
    assert shape.left + shape.width <= SLIDE_WIDTH - MARGIN
    (size,) = sizes(shape.table.cell(1, 0))
    assert (size == TABLE_SIZES[0]) is largest


def test_a_table_too_full_for_any_size_gets_the_smallest():
    size, heights = table_rows([["a" * 200] * 8] * 10, CONTENT_WIDTH, BODY_HEIGHT)
    assert size == TABLE_SIZES[-1] and len(heights) == 10


def test_lines_break_between_words_and_inside_a_long_one():
    assert line_count("", 10) == line_count("một hai", 10) == 1
    assert line_count("một hai ba bốn", text_width("một hai ")) == 2
    assert line_count("a" * 100, text_width("a" * 30)) == 4
    # A URL gets one more line, since it is broken at its slashes.
    assert line_count("a" * 50 + "/" + "a" * 49, text_width("a" * 30)) == 5


def test_an_accent_does_not_change_the_width():
    assert text_width("tổ") == text_width("to")
    assert text_width("to\u0302\u0309") == text_width("tổ")
    assert text_width("字") == 1
