"""The page numbers of a table of contents come from the text of the PDF (ADR-238)."""

from types import SimpleNamespace

import pypdf
import pytest

from src.infrastructure.form_pages import heading_pages

PAGES = [
    "SÓNG",
    "MỤC LỤC\nChương 1. Bão về.......\nChương 2. Một cái tên rất dài\nđến hai dòng......",
    "3\nChương 1. Bão về \nMặt trời lặn.",
    "Tùng nhớ Chương 1. Bão về",
    "Chương 2. Một cái tên  rất dài\nđến hai dòng\nGió lên.",
]


@pytest.fixture(autouse=True)
def pdf(monkeypatch):
    """A PDF with those five pages."""
    pages = [SimpleNamespace(extract_text=lambda text=text: text) for text in PAGES]
    monkeypatch.setattr(pypdf, "PdfReader", lambda _: SimpleNamespace(pages=pages))


def test_the_contents_page_itself_does_not_count():
    """A heading counts where it stands alone on its lines."""
    names = ["Chương 1. Bão về", "Chương 2. Một cái tên rất dài đến hai dòng"]
    assert heading_pages(b"", names) == [3, 5]


def test_a_heading_that_is_not_there_is_an_error():
    """The caller then leaves the numbers to Word."""
    with pytest.raises(ValueError):
        heading_pages(b"", ["Chương 9. Không có"])
