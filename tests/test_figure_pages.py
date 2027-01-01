"""Pictures on typed PDF pages: told of at once, read only when somebody names the page."""

import pytest
from pypdf import PdfWriter

from src.application.services import page_text
from tests.test_harness_attachments import (
    BACKGROUND,
    isolated_model,  # noqa: F401
    keeping,  # noqa: F401
    needs_bwrap,
    send,
)
from tests.test_page_jobs import quick, world as worker  # noqa: F401
from tests.test_page_probe import add_page, saved, words
from tests.test_turn_pages import chat, named, sent, world as turns  # noqa: F401

FIGURE = b"q 100 0 0 120 50 20 cm /Im Do Q "
BODY = "\n".join(f"Line {line} of a page typed by hand" for line in "abcdefghijkl")
ITEMS = [{"n": 2, "why": "figure"}]
NATIVE = [[1, None, ["Điều 1"]], [2, None, ["Doanh thu 40 triệu, xem biểu đồ"]]]


@needs_bwrap
@pytest.mark.parametrize("headers", [{}, BACKGROUND])
def test_an_upload_tells_of_figures_and_reads_none(keeping, headers):  # noqa: F811
    """The typed text is all there; CORE is not asked and nothing is waited for."""
    writer = PdfWriter()
    for content in (words(BODY), FIGURE + words(BODY), words(BODY + " end")):
        add_page(writer, content)
    body = send(keeping, saved(writer), **headers).json()
    assert keeping.core.calls == [] and body["included_pages"] == [1, 2, 3]
    assert "[1 trang có hình chưa được đọc (trang PDF 2)" in body["content"]
    assert body["content"].count("Line a of a page") == 3
    assert body["content"].count(page_text.FIGURE_TEXT) == 1
    assert body["omitted_pages"] == [] and body["pages"]["state"] == "done"
    assert body["pages"]["scanned"] == body["pages"]["over_limit"] == 0


@pytest.mark.asyncio
async def test_a_turn_reads_the_figure_of_the_page_it_names(turns):  # noqa: F811
    """Both the picture and the typed text are then in the evidence; other turns read nothing."""
    row = turns.keep("bao cao", total=2, items=ITEMS, native=NATIVE)
    body, told = await turns.turn(chat("Tóm tắt", files=[sent(row)]))
    assert turns.read == [] and told == [] and not turns.note
    turns.reply = named((1, 2))
    body, _ = await turns.turn(chat("Biểu đồ ở trang 2 nói gì?", files=[sent(row)]))
    assert turns.read == [("bao cao.pdf", 2)]
    (item,) = body.attachments
    assert "Chữ của bao cao.pdf trang 2" in item.content
    assert "Doanh thu 40 triệu" in item.content and "Điều 1" in item.content
    assert "hình chưa được đọc" not in item.content


@pytest.mark.asyncio
async def test_the_worker_leaves_figures_until_one_is_asked_for(worker):  # noqa: F811
    """Two hundred slides with pictures cost CORE nothing, and hide no scan behind them."""
    items = [{"n": n, "why": "figure"} for n in range(1, 202)]
    file = worker.add("a", 202, items=[*items, {"n": 202, "why": "no_text"}])
    jobs = worker.start()
    await worker.until(lambda: worker.read == [("a", 202)])
    await worker.finish(file)
    progress = worker.pages.progress(*file[:2])
    assert (progress["scanned"], progress["read"]) == (1, 1)
    jobs.ask(*file[:2], [7])
    await worker.until(lambda: len(worker.read) == 2)
    await worker.finish(file)
    assert worker.read[1] == ("a", 7)
    assert set(worker.states(file)) == {7, 202}


def test_a_figure_that_cannot_be_read_costs_no_typed_text():
    """The page stays typed, and its picture stays named as unread."""
    record = dict(kind="pdf", total=2, surveyed=2, items=ITEMS)
    pages = page_text.SavedPages(record, {2: dict(n=2, state="unreadable", text="")})
    page = pages.page(2, "Doanh thu 40 triệu")
    assert page.state == page_text.TYPED and page.text.startswith("Doanh thu 40 triệu")
    assert pages.complete and pages.numbers(page_text.UNREADABLE) == []
    assert "trang PDF 2" in page_text.unread_lines(pages)[0]
