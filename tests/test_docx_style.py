"""Ordinary Word files are written in black Times New Roman (ADR-203 §41)."""

import io
import zipfile

import pytest
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Pt

from src.application.services.office_plan_contract import validate_plan
from src.infrastructure.docx_style import (
    BODY_SIZE,
    column_widths,
    restyle_text,
    title_index,
)
from src.infrastructure.office_create_worker import create
from src.infrastructure.office_theme import FONT

BLOCKS = [
    {"type": "heading", "level": 1, "text": "THÔNG BÁO"},
    {"type": "heading", "level": 2, "text": "Thời gian"},
    {"type": "heading", "level": 3, "text": "Buổi sáng"},
    {"type": "paragraph", "text": "Kính gửi các hộ dân", "bold": True},
    {"type": "paragraph", "text": "Trích dẫn", "style": "quote"},
    {"type": "list", "ordered": False, "items": ["Dọn rác"]},
    {"type": "list", "ordered": True, "items": ["Quét sân"]},
    {"type": "table", "header": ["Việc"], "rows": [["Quét sân"]]},
    {"type": "code", "text": "x = 1"},
]


@pytest.fixture(scope="module")
def content():
    plan = validate_plan("docx", {"title": "Thông báo", "blocks": BLOCKS})
    return create("docx", plan, {})[0]


def resolved(style, name):
    """A font setting of a style or of the first style it is based on that has one."""
    while style is not None:
        value = getattr(style.font, name)
        if value is not None:
            return value
        style = style.base_style
    return None


def test_every_text_is_times_new_roman(content):
    document = Document(io.BytesIO(content))
    cells = [cell for row in document.tables[0].rows for cell in row.cells]
    paragraphs = [p for cell in cells for p in cell.paragraphs] + document.paragraphs
    fonts = {}
    for paragraph in paragraphs:
        for run in paragraph.runs:
            fonts[run.text] = run.font.name or resolved(paragraph.style, "name")
    assert fonts.pop("x = 1") == "Consolas"
    assert len(fonts) == 8 and set(fonts.values()) == {FONT}


def test_sizes_and_colors_follow_vietnamese_documents(content):
    styles = Document(io.BytesIO(content)).styles
    assert resolved(styles["List Bullet"], "size").pt == BODY_SIZE == 13
    assert [resolved(styles[f"Heading {n}"], "size").pt for n in (1, 2, 3)] == [
        14,
        13,
        13,
    ]
    for name in ("Heading 1", "Heading 2", "Heading 3", "Caption", "Title", "Normal"):
        assert styles[name].font.color.rgb is None
        assert styles[name].font.color.theme_color is None


def test_no_part_names_the_old_fonts(content):
    with zipfile.ZipFile(io.BytesIO(content)) as package:
        styles = package.read("word/styles.xml").decode()
        theme = package.read("word/theme/theme1.xml").decode()
    assert "asciiTheme" not in styles and "hAnsiTheme" not in styles
    assert 'latin typeface="Calibri"' not in theme
    assert 'latin typeface="Cambria"' not in theme


def test_a_file_made_from_plain_text_gets_the_font_and_size():
    source = Document()
    source.styles["Normal"].font.name = "Liberation Mono"
    source.styles["Normal"].font.size = Pt(10)
    run = source.add_paragraph().add_run("Kính gửi")
    run.font.name, run.font.size = "Liberation Mono", Pt(10)
    raw = io.BytesIO()
    source.save(raw)
    restyled = Document(io.BytesIO(restyle_text(raw.getvalue())))
    (run,) = restyled.paragraphs[0].runs
    assert run.text == "Kính gửi"
    assert (run.font.name, run.font.size.pt) == (FONT, BODY_SIZE)
    assert restyled.styles["Normal"].font.name == FONT


def test_a_research_report_names_no_other_font(tmp_path):
    from src.infrastructure.report_export_worker import build_docx

    styles = ("Title", "Heading1", "Heading2", "Normal", "Quote", "Metadata")
    payload = {
        "blocks": [{"style": style, "text": f"Đoạn {style}"} for style in styles],
        "source_markdown_sha256": "0" * 64,
        "assessment_sha256": "1" * 64,
        "assessed_at": "2026-12-26T09:00:00+00:00",
    }
    build_docx(payload, tmp_path / "report.docx")
    document = Document(tmp_path / "report.docx")
    fonts = {resolved(row.style, "name") for row in document.paragraphs}
    assert len(document.paragraphs) == len(styles) and fonts == {FONT}
    # A theme font on a heading would win over the name in Word.
    assert "asciiTheme" not in document.styles.element.xml


def built(title, blocks):
    plan = validate_plan("docx", {"title": title, "blocks": blocks})
    return Document(io.BytesIO(create("docx", plan, {})[0]))


def heading(level, text):
    return {"type": "heading", "level": level, "text": text}


TABLE = {"type": "table", "header": ["Việc"], "rows": [["Quét sân"]]}


def test_the_title_is_centered_and_larger_than_the_headings_below_it():
    document = built("Tệp", [heading(1, "THÔNG BÁO"), heading(2, "Thời gian")])
    title, below = document.paragraphs
    assert title.style.name == "Heading 1"
    assert title.alignment == WD_ALIGN_PARAGRAPH.CENTER
    assert title.runs[0].font.size.pt == 16
    assert below.alignment is None and below.runs[0].font.size is None


@pytest.mark.parametrize(
    "title,blocks,index",
    [
        # Sections of one level: only the words of the file's title tell the first apart.
        ("Kế hoạch", [heading(1, "Mục đích"), heading(1, "Nội dung")], None),
        ("Kế hoạch", [heading(1, "KẾ  HOẠCH"), heading(1, "Nội dung")], 0),
        ("Kế hoạch", [heading(2, "Mục đích"), heading(1, "Nội dung")], None),
        ("Kế hoạch", [{"type": "paragraph", "text": "a"}, heading(1, "Ghi chú")], None),
        (
            "Kế hoạch",
            [{"type": "paragraph", "text": "a"}, heading(1, "Kế hoạch")],
            1,
        ),
        ("Kế hoạch", [TABLE], None),
    ],
)
def test_only_the_title_of_the_whole_document_counts(title, blocks, index):
    plan = validate_plan("docx", {"title": title, "blocks": blocks})
    assert title_index(plan) == index


def test_a_table_has_a_gap_below_it():
    text = {"type": "paragraph", "text": "Trân trọng"}
    document = built("Tệp", [TABLE, text, TABLE, TABLE, heading(2, "Ghi chú"), TABLE])
    assert len(document.tables) == 4
    after, between, note = document.paragraphs
    assert after.paragraph_format.space_before.pt == 10
    # Word joins two tables with nothing between them.
    assert between.text == "" and note.paragraph_format.space_before is None


def test_a_table_row_stays_on_one_page_and_its_header_repeats():
    """Live 2026-12-27 the fourth row of a notice was split over two pages."""
    document = built("Tệp", [TABLE, {**TABLE, "header": []}])
    marks = [
        [
            [
                node.tag.rpartition("}")[2]
                for node in row._tr.trPr
                if row._tr.trPr is not None
            ]
            for row in table.rows
        ]
        for table in document.tables
    ]
    titled, plain = marks
    assert titled[0] == ["cantSplit", "tblHeader"]
    assert all(row == ["cantSplit"] for row in [*titled[1:], *plain])


def test_a_counting_column_is_narrow_and_long_text_gets_more_room():
    rows = [["STT", "Công việc", "Ghi chú"], ["1", "Kiểm tra hệ thống điện " * 4, "Có"]]
    count, work, note = column_widths(rows, 16.6)
    assert count == 1.5 and work > note >= 1.8
    assert round(count + work + note, 3) == 16.6


def test_columns_without_a_count_or_of_equal_text_stay_equal():
    assert column_widths([["Ngày", "Ca"], ["28/", "Sán"]], 16) == [8, 8]
    assert column_widths([["Tên"]], 16) == [16]
    assert column_widths([["STT", "Tên"], ["Phòng hành chính", "A"]], 16)[0] > 2


def numbers_of(document):
    """The numbering each numbered item is drawn with, in order."""
    return [
        p._p.pPr.numPr.numId.val
        for p in document.paragraphs
        if p.style.name == "List Number"
    ]


def test_each_numbered_list_starts_at_one():
    """Measured 2026-12-27: the second list of a plan was numbered 6 to 10."""
    first = {"type": "list", "ordered": True, "items": ["A", "B"]}
    between = {"type": "paragraph", "text": "Lịch"}
    document = built("Kế hoạch", [first, between, {**first, "items": ["C", "D"]}])
    a, b, c, d = numbers_of(document)
    assert a == b and c == d and a != c
    numbering = document.part.numbering_part.numbering_definitions._numbering
    for used in (a, c):
        override = numbering.num_having_numId(used).lvlOverride_lst[0]
        assert override.startOverride.val == 1


def test_steps_go_on_across_a_listing():
    steps = {"type": "list", "ordered": True, "items": ["Mở tệp"]}
    listing = {"type": "code", "language": "bash", "text": "ls"}
    a, b = numbers_of(built("Kế hoạch", [steps, listing, {**steps, "items": ["Lưu"]}]))
    assert a == b


def test_open_places_stay_on_one_line_in_a_wide_table():
    row = ["1", "………………", "Phòng 2", "", "Tổ…"]
    table = {"type": "table", "header": ["STT", "A", "B", "C", "D"], "rows": [row]}
    document = built("Lịch", [table])
    shown = [cell.text for cell in document.tables[0].rows[1].cells]
    assert shown == ["1", "………", "Phòng 2", "", "Tổ…"]
