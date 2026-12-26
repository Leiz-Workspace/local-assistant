"""Ordinary Word files are written in black Times New Roman (ADR-203 §41)."""

import io
import zipfile

import pytest
from docx import Document

from src.application.services.office_plan_contract import validate_plan
from src.infrastructure.docx_style import BODY_SIZE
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
