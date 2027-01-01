"""Test how the pages of a PDF are told apart, from real files through the real sandboxes."""

import asyncio
import io
import logging
import tempfile

import pytest
from pypdf import PdfWriter
from pypdf.generic import NameObject
from test_page_probe import (
    CURVES,
    FULL,
    INLINE,
    LIMIT,
    add_page,
    saved,
    stream,
    strips,
    words,
)

from apps.harness import page_survey as module
from apps.harness.page_survey import survey
from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure.pdf_extractor import extract_pdf_prefix, extract_pdf_range

BODY = "\n".join(f"Line {line} of a page typed by hand" for line in "abcdefghijkl")
BANNER = "\n".join(
    f"{line} signed by the office of records and archives of the city"
    for line in ("First", "Second", "Third", "Fourth")
)
FIGURE = b"q 100 0 0 120 50 20 cm /Im Do Q "
LOGO = b"q 20 0 0 30 170 260 cm /Im Do Q "


def classes(*contents, first=1, **options):
    """Extract the pages as the upload does and return the class of each one in order."""
    writer = PdfWriter()
    for content in contents:
        add_page(writer, content, **options)
    found = classify(writer, first)
    assert list(found) == list(range(first, len(contents) + 1))
    return list(found.values())


def classify(writer, first=1):
    """Extract a document as the upload does and survey the pages that came back."""
    with tempfile.TemporaryFile() as source:
        source.write(saved(writer))
        if first == 1:
            pages, _ = extract_pdf_prefix(
                source, max_file_bytes=LIMIT, text_budget=65536
            )
        else:
            pages, _ = extract_pdf_range(
                source, max_file_bytes=LIMIT, first=first, text_budget=65536
            )
        found = survey(source, pages, max_file_bytes=LIMIT)
        assert source.tell() == 0
    return found


def fake_probe(monkeypatch, images=0.0, marks="some"):
    """Answer every probe the same way and return the list of page numbers asked for."""
    asked = []

    def answer(source, numbers, *, max_file_bytes):
        """Note the request and answer it."""
        asked.append(numbers)
        return {number: {"images": images, "marks": marks} for number in numbers}

    monkeypatch.setattr(module, "probe_pages", answer)
    return asked


def page(number, text):
    """Build one page as the extractor returns it."""
    return {"page_number": number, "text": text}


@pytest.mark.parametrize(
    "content,expected",
    [
        (words(BODY), "typed"),
        (LOGO + words(BODY), "typed"),
        (LOGO + words("Trang 1"), "typed"),
        (words("Trang 1"), "typed"),
        (b"", "blank"),
        # Word writes one space on an empty page.
        (words(" "), "blank"),
        (FULL, "no_text"),
        (strips(10), "no_text"),
        (INLINE, "no_text"),
        (CURVES, "no_text"),
        (b"/Missing Do", "no_text"),
        (FULL + words("A"), "typed_over_scan"),
        (FULL + words("CamScanner"), "typed_over_scan"),
        (strips(10) + words("Trang 1"), "typed_over_scan"),
        # The hidden text of a searchable scan is good text and is kept.
        (FULL + words(BODY, mode=3), "typed"),
        (FIGURE + words(BODY), "figure"),
        (words("Trang 1") + FIGURE, "figure"),
        # Lines and shading are no picture.
        (CURVES + words(BODY), "typed"),
    ],
)
def test_one_page(content, expected):
    """Give a page the class its text and pictures ask for."""
    assert classes(content) == [expected]


def test_scan_in_a_form_and_on_a_page_without_resources():
    """Find scans that are not drawn by the page itself."""
    assert classes(b"/Fm Do" + words("A"), form=FULL) == ["typed_over_scan"]
    assert classes(INLINE, b"", bare=True) == ["no_text", "blank"]


def test_letters_that_come_out_as_spaces_are_not_blank():
    """Read a page whose font names every letter a space, as some files do against copying."""
    writer = PdfWriter()
    typed = add_page(writer, words("ABAB\nBABA"))
    typed["/Resources"]["/Font"]["/F1"][NameObject("/ToUnicode")] = stream(
        writer,
        b"1 begincodespacerange <00> <FF> endcodespacerange "
        b"2 beginbfchar <41> <0020> <42> <0020> endbfchar",
    )
    # Empty paragraphs, each with its one space.
    add_page(writer, words(" \n \n "))
    assert classify(writer) == {1: "no_text", 2: "blank"}


def test_long_banner_does_not_hide_scans():
    """Take the lines on every page away before the letters are counted."""
    banner = words(BANNER, top=60)
    assert sum(map(str.isalpha, BANNER)) >= module.TYPED_LETTERS
    assert classes(FULL + banner, FULL + banner, banner + words(BODY), banner) == [
        "typed_over_scan",
        "typed_over_scan",
        "typed",
        "typed",
    ]


def test_slice_that_starts_later():
    """Keep the real page numbers of a slice from the middle of a file."""
    assert classes(FULL, words(BODY), FULL, b"", first=2) == [
        "typed",
        "no_text",
        "blank",
    ]


def test_a_letterhead_on_every_page_is_no_figure():
    """A strip that is the same on page after page says nothing; a larger picture does."""
    strip = b"q 180 0 0 40 10 255 cm /Im Do Q "
    assert classes(*[strip + words(f"{n} {BODY}") for n in range(3)]) == ["typed"] * 3
    assert classes(*[strip + words(f"{n} {BODY}") for n in range(2)]) == ["figure"] * 2
    many = [FIGURE + words(f"{n} {BODY}") for n in range(3)]
    assert classes(*many, strip + words(BODY)) == ["figure"] * 4


def test_banner_needs_three_pages_and_half_of_the_slice(monkeypatch):
    """Take a line away only when it is on enough pages; two alike pages are not enough."""
    fake_probe(monkeypatch, images=1.0)
    long = "x" * module.TYPED_LETTERS
    found = survey(None, [page(1, long), page(2, long)], max_file_bytes=LIMIT)
    assert set(found.values()) == {"typed"}
    others = [page(number, f"{number} {long}") for number in range(4, 7)]
    alike = [page(n, long) for n in (1, 2, 3)]
    found = survey(None, alike + others, max_file_bytes=LIMIT)
    assert [n for n in found if found[n] == "typed_over_scan"] == [1, 2, 3]
    others.append(page(7, f"7 {long}"))
    found = survey(None, alike + others, max_file_bytes=LIMIT)
    assert set(found.values()) == {"typed"}


def test_line_repeated_on_one_page_is_its_own_text(monkeypatch):
    """Count pages, not lines, when looking for a banner."""
    fake_probe(monkeypatch, images=1.0)
    text = "\n".join(["a table row that says the same"] * 9)
    assert survey(None, [page(1, text)], max_file_bytes=LIMIT) == {1: "typed"}


def test_thresholds(monkeypatch):
    """A page of few letters under a third of pictures is a scan, one of many has a figure."""
    asked = fake_probe(monkeypatch, images=0.35)
    limit = module.TYPED_LETTERS
    pages = [page(1, "a" * limit), page(2, "b" * (limit - 1) + " 12 -")]
    assert survey(None, pages, max_file_bytes=LIMIT) == {
        1: "figure",
        2: "typed_over_scan",
    }
    # One look for all of it.
    assert asked == [[1, 2]]
    for images, kind in (
        (0.3475, "figure"),
        (0.05, "figure"),
        (0.0475, "typed"),
        (0.9475, "figure"),
    ):
        fake_probe(monkeypatch, images=images)
        found = survey(None, pages, max_file_bytes=LIMIT)
        assert found[2] == ("typed_over_scan" if images > 0.9 else kind)
        assert found[1] == kind
    fake_probe(monkeypatch, images=0.95)
    assert survey(None, pages, max_file_bytes=LIMIT)[1] == "typed"


def test_garbled_text_needs_the_reader_without_a_probe(monkeypatch):
    """Send a page with a useless text layer to the reader, however long that layer is."""
    asked = fake_probe(monkeypatch, marks="none")
    garbled = ["�" * 9 + "a" * 300, "(cid:12)" * 90, "12 34 -- 56"]
    pages = [page(number, text) for number, text in enumerate(garbled, 1)]
    assert set(survey(None, pages, max_file_bytes=LIMIT).values()) == {"no_text"}
    assert asked == []


def test_a_document_too_large_for_the_probe_loses_only_its_figures(monkeypatch):
    """The pages that decide about a scan are asked again alone; an empty slice asks nothing."""
    asked = []

    def busy(source, numbers, *, max_file_bytes):
        """Refuse more than one page."""
        asked.append(numbers)
        if len(numbers) > 1:
            raise StoragePolicyError("page_probe_unavailable", 503)
        return {number: {"images": 0.6, "marks": "some"} for number in numbers}

    monkeypatch.setattr(module, "probe_pages", busy)
    pages = [page(1, BODY), page(2, f"2 {BODY}"), page(3, "Trang 3")]
    assert survey(None, pages, max_file_bytes=LIMIT) == {
        1: "typed",
        2: "typed",
        3: "typed_over_scan",
    }
    assert survey(None, [], max_file_bytes=LIMIT) == {}
    assert asked == [[1, 2, 3], [3]]


@pytest.mark.parametrize(
    "text,marks,expected",
    [
        ("", "none", "blank"),
        (" \n ", "text", "blank"),
        ("  ", "none", "blank"),
        ("  ", "text", "no_text"),
        # Letters were painted, but the extractor could not name one of them.
        ("", "text", "no_text"),
        (" ", "some", "no_text"),
        ("", "unknown", "no_text"),
    ],
)
def test_blank_only_when_nothing_was_painted(monkeypatch, text, marks, expected):
    """Call a page blank only when that is certain."""
    fake_probe(monkeypatch, marks=marks)
    assert survey(None, [page(1, text)], max_file_bytes=LIMIT) == {1: expected}


def test_failed_probe_leaves_the_decision_to_the_text(caplog):
    """Fall back to the text alone when the real worker refuses, and log only codes and counts."""
    pages = [page(1, ""), page(2, "Private words"), page(3, BODY * 2)]
    with caplog.at_level(logging.INFO):
        found = survey(io.BytesIO(b"x"), pages, max_file_bytes=0)
    assert found == {1: "no_text", 2: "typed", 3: "typed"}
    assert "page_probe_failed pages=2 code=page_probe_unavailable" in caplog.text
    assert "page_survey_completed pages=3 probed=0 no_text=1" in caplog.text
    assert "Private" not in caplog.text


def test_hostile_reply_and_cancellation(monkeypatch):
    """Fall back after a hostile worker reply, but let a cancellation through."""
    from src.infrastructure import page_probe

    def hostile(command, **kwargs):
        """Claim that a page nobody asked for is empty."""
        kwargs["stdout"].write(
            b'{"pages":[{"page_number":9,"images":0,"marks":"none"}]}'
        )
        return type("Result", (), {"returncode": 0})

    def cancelled(command, **kwargs):
        """Stop while the worker runs."""
        raise asyncio.CancelledError

    with tempfile.TemporaryFile() as source:
        monkeypatch.setattr(page_probe, "run_sandbox", hostile)
        with pytest.raises(StoragePolicyError):
            page_probe.probe_pages(source, [1], max_file_bytes=LIMIT)
        assert survey(source, [page(1, "")], max_file_bytes=LIMIT) == {1: "no_text"}
        monkeypatch.setattr(page_probe, "run_sandbox", cancelled)
        with pytest.raises(asyncio.CancelledError):
            survey(source, [page(1, "")], max_file_bytes=LIMIT)
