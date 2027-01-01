"""The whole text of a kept file as numbered units: its scans, its line numbers, its limits and the slot."""

import asyncio
import re
import time
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from apps.harness import attachments, chat_tools, whole_text
from apps.harness.whole_text import file_units, open_text_record
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.harness_file_tools import HarnessFileTools
from src.infrastructure import file_verifier
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.page_store import PageStore

FIXTURE_PDF = Path(__file__).parent / "fixtures/pdf/native-pages.pdf"


@pytest.fixture
def store(tmp_path, monkeypatch):
    """A file store with a page store, no sandboxed verifier and no text of an earlier test."""
    monkeypatch.setattr(file_verifier, "verify_file", lambda *args, **kwargs: None)
    monkeypatch.setattr(whole_text, "TEXTS", {})
    files = ArtifactStore(tmp_path / "state", free_reserve_bytes=0)
    files.pages = PageStore(tmp_path / "pages", "0" * 12, reserve_bytes=0)
    yield files
    files.pages.close()
    files.close()


@pytest.fixture
def slot():
    """The one extraction slot; every test must give it back."""
    made = asyncio.Semaphore(1)
    yield made
    assert not made.locked()


def keep(store, name, data=b"noi dung", owner=None):
    """Keep one upload; return (owner, its row)."""
    owner = owner or uuid4()
    return owner, store.put(owner, data, name=name, kind="files")


def serve_pdf(monkeypatch, texts, per_pass=1000, before=None):
    """Make the extractor give these pages, a few in each pass; return the first page of each pass."""
    passes = []

    def extract(stream, *, max_file_bytes, first, text_budget):
        passes.append(first)
        if before:
            before(first)
        pages = [
            {"page_number": number, "text": text}
            for number, text in enumerate(texts, 1)
            if first <= number < first + per_pass
        ]
        return pages, len(texts)

    monkeypatch.setattr(whole_text, "extract_pdf_range", extract)
    return passes


def take(slot, store, owner, row, seconds=60, **options):
    """Call ``file_units`` for a kept upload with this much time."""
    until = time.monotonic() + seconds
    return file_units(slot, store, owner, "files", row, until, **options)


@pytest.mark.asyncio
async def test_a_pdf_has_a_unit_for_each_page_with_a_text(store, slot, monkeypatch):
    """A read scan counts with what was read; an unread, unreadable or blank page is no unit."""
    texts = ["Phụ lục", "", "(cid:4)", "", " ", "Điều 9"]
    passes = serve_pdf(monkeypatch, texts, per_pass=2)
    owner, row = keep(store, "quet.pdf")
    scans = [dict(n=number, why="no_text") for number in (2, 3, 4)]
    store.pages.open_record(owner, row["sha256"], "pdf", 6, 6, scans, [])
    page = dict(n=2, state="read", text="Tiền phạt")
    store.pages.save_page(owner, row["sha256"], page)
    store.pages.save_page(owner, row["sha256"], dict(n=4, state="unreadable"))
    units, complete = await take(slot, store, owner, row)
    assert [(unit.number, unit.text) for unit in units] == [
        (1, "Phụ lục"),
        (2, "Tiền phạt"),
        (6, "Điều 9"),
    ]
    assert complete and units[0].label == "trang 1" and passes == [1, 3, 5]
    # The second question takes the text from memory, until one more page was read.
    assert await take(slot, store, owner, row) == (units, True) and len(passes) == 3
    store.pages.save_page(owner, row["sha256"], dict(page, n=3, text="Con dấu"))
    units, _ = await take(slot, store, owner, row)
    assert [unit.number for unit in units] == [1, 2, 3, 6] and len(passes) == 6
    # Another owner of the same bytes has no pages read, and gets nothing of this one's.
    other, same = keep(store, "quet.pdf")
    units, complete = await take(slot, store, other, same)
    assert [unit.number for unit in units] == [1, 6] and not complete


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["txt", "docx"])
async def test_a_passage_names_the_lines_as_the_file_tool_counts_them(
    store, slot, monkeypatch, suffix
):
    """What the label says leads file.read_range to the same words."""
    lines = [f"Dòng thứ {n} " + "chữ " * 40 if n % 3 else "" for n in range(1, 61)]
    monkeypatch.setitem(
        attachments.MARKED_READERS,
        "docx",
        (lambda stream: {"pictures": 0}, lambda view: [(1, None, lines)]),
    )
    owner, row = keep(store, f"dai.{suffix}", "\n".join(lines).encode())
    units, complete = await take(slot, store, owner, row)
    assert complete and len(units) > 3
    assert [unit.number for unit in units] == list(range(1, len(units) + 1))
    assert all(len(unit.text.encode()) <= 2000 for unit in units)
    tools = HarnessFileTools(store, owner, lambda *args: None)
    for unit in units[1:3]:
        first, last = map(int, re.fullmatch(r"dòng (\d+)–(\d+)", unit.label).groups())
        shown = tools.read_range(row["id"], start=first, end=last).text
        mine = unit.text.split("\n")
        assert f"[{first}] {mine[0]}" in shown and f"[{last}] {mine[-1]}" in shown
    said = [line for unit in units for line in unit.text.split("\n")]
    assert said == [line for line in lines if line]


@pytest.mark.asyncio
async def test_a_long_sheet_is_cut_by_rows_and_keeps_its_number(
    store, slot, monkeypatch
):
    rows = [f"A{n}: Mục {n} | B{n}: {'x' * 90}" for n in range(1, 201)]
    sections = [(1, "Tháng\n1", rows), (2, "Trống", [" "]), (3, "Tổng", ["A1: 5"])]
    monkeypatch.setitem(
        attachments.MARKED_READERS,
        "xlsx",
        (lambda stream: {"pictures": 0}, lambda view: sections),
    )
    owner, row = keep(store, "so.xlsx")
    units, _ = await take(slot, store, owner, row)
    assert {unit.number for unit in units[:-1]} == {1} and len(units) > 2
    assert units[0].label == "trang tính Tháng 1" and units[-1].number == 3
    assert "\n".join(unit.text for unit in units[:-1]).split("\n") == rows


@pytest.mark.asyncio
async def test_a_text_past_its_limit_says_so_and_loses_no_word_before(store, slot):
    words = " ".join(f"từ{n}" for n in range(6000))
    owner, row = keep(store, "mot-dong.txt", words.encode())
    units, complete = await take(slot, store, owner, row)
    assert complete and " ".join(unit.text for unit in units) == words
    owner, row = keep(store, "nhat-ky.txt", b"abcdefghi\n" * 500)
    units, complete = await take(slot, store, owner, row, limit=1000)
    assert not complete and sum(len(unit.text) + 1 for unit in units) == 1000


@pytest.mark.asyncio
async def test_the_slot_is_free_between_two_passes(store, slot, monkeypatch):
    """An upload of somebody else gets in while a long file is taken apart."""
    ran, waiting, loop = [], [], asyncio.get_running_loop()

    async def upload():
        async with slot:
            ran.append("upload")

    def before(first):
        ran.append(first)
        if first == 1:
            loop.call_soon_threadsafe(
                lambda: waiting.append(asyncio.create_task(upload()))
            )
            # The upload stands in line before this pass ends.
            asyncio.run_coroutine_threadsafe(asyncio.sleep(0.01), loop).result()

    serve_pdf(monkeypatch, ["Một", "Hai", "Ba"], per_pass=1, before=before)
    owner, row = keep(store, "dai.pdf")
    assert (await take(slot, store, owner, row))[1]
    assert ran == [1, "upload", 2, 3]


@pytest.mark.asyncio
async def test_what_cannot_be_taken_now_is_told_and_tried_again(
    store, slot, monkeypatch
):
    """The time, a busy slot and a sandbox that fails leave what there is, and nothing is kept."""

    def fail(first):
        if first == 3:
            raise StoragePolicyError("extraction_timeout", 413)

    texts = ["Một", "Hai", "Ba"]
    serve_pdf(monkeypatch, texts, per_pass=1, before=fail)
    owner, row = keep(store, "dai.pdf")
    units, complete = await take(slot, store, owner, row)
    assert [unit.number for unit in units] == [1, 2] and not complete
    assert await take(slot, store, owner, row, seconds=-1) == ([], False)
    monkeypatch.setattr(chat_tools, "EXTRACTION_WAIT_SECONDS", 0.01)
    async with slot:
        assert await take(slot, store, owner, row) == ([], False)
    serve_pdf(monkeypatch, texts)
    units, complete = await take(slot, store, owner, row)
    assert len(units) == 3 and complete
    store.remove(owner, UUID(row["id"]), "files")
    whole_text.TEXTS.clear()
    assert await take(slot, store, owner, row) == ([], False)


@pytest.mark.asyncio
async def test_stop_during_a_pass_gives_the_slot_back(store, slot, monkeypatch):
    loop, started = asyncio.get_running_loop(), asyncio.Event()

    def before(first):
        loop.call_soon_threadsafe(started.set)
        time.sleep(0.02)

    serve_pdf(monkeypatch, ["Một"], before=before)
    owner, row = keep(store, "dai.pdf")
    task = asyncio.create_task(take(slot, store, owner, row))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not whole_text.TEXTS


@pytest.mark.asyncio
async def test_what_is_heard_of_a_recording_meanwhile_is_not_missed(store, slot):
    """Its text comes from its record, not from its bytes, so it is never kept in memory."""
    owner, row = keep(store, "hop.m4a.txt", b"mot")
    place = dict([("from", 0), ("to", 9)], pieces=[])
    items = [dict(n=1, why="speech", place=place)]
    store.pages.open_record(owner, row["sha256"], "audio", 1, 1, items, [], seconds=9.0)
    units, complete = await take(slot, store, owner, row)
    assert complete and units[0].text == "mot" and not whole_text.TEXTS


def test_notes_beside_a_text_file_go_with_it(store):
    """A file deleted while its record is made leaves nothing on the disk."""
    owner, row = keep(store, "ghi-chu.txt")
    assert open_text_record(store, owner, row)
    assert store.pages.record(owner, row["sha256"])["kind"] == "text"
    store.remove(owner, UUID(row["id"]), "files")
    assert store.pages.directories() == []
    assert not open_text_record(store, owner, row)
    assert store.pages.directories() == []
    # The wrong kind of record would keep the scans of a PDF from being read.
    owner, row = keep(store, "quet.pdf")
    assert not open_text_record(store, owner, row)
    assert store.pages.record(owner, row["sha256"]) is None


@pytest.mark.asyncio
@pytest.mark.skipif(
    not attachments.sandbox_ready(), reason="needs bubblewrap and poppler"
)
async def test_a_real_pdf_goes_through_the_real_sandboxes(
    store, slot, monkeypatch, request
):
    monkeypatch.undo()
    owner, row = keep(store, "that.pdf", FIXTURE_PDF.read_bytes())
    units, _ = await take(slot, store, owner, row)
    assert units and units[0].number == 1 and units[0].text.strip()
