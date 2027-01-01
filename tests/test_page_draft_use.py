"""Test that a rough reading leads a turn to the right page of a long scan, and goes nowhere else."""

import asyncio
import json
import logging
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from test_page_draft import scan
from test_page_jobs import World as WorkerWorld
from test_page_jobs import quick  # noqa: F401
from test_turn_pages import World as TurnWorld
from test_turn_pages import chat, named, sent, vision

from apps.harness import gpu_broker, turn_pages
from apps.harness import page_jobs as module
from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure import page_store
from src.infrastructure.page_draft import draft_pages
from src.infrastructure.page_store import PageStoreError

pytestmark = pytest.mark.asyncio
WHOLE = {"words": "", "need": "whole", "pages": []}
ROUGH = "chu-tho-khong-ai-thay"


@pytest.fixture
def turn(tmp_path, monkeypatch):
    """The stores and the fakes of a chat turn."""
    made = TurnWorld(tmp_path, monkeypatch)
    made.reply = WHOLE
    yield made
    made.store.close()
    made.pages.close()


@pytest_asyncio.fixture
async def worker(tmp_path, monkeypatch, quick):  # noqa: F811
    """The stores and the fakes of the page worker, which is closed at the end."""
    made = WorkerWorld(tmp_path, monkeypatch)
    yield made
    if made.jobs:
        async with asyncio.timeout(20):
            await made.jobs.close()
        assert made.jobs._drafts is None or made.jobs._drafts.done()
    made.artifacts.close()
    made.pages.close()


class Drafter:
    """Stand in for the sandbox: note every run and give each page a text."""

    def __init__(self, error=None):
        """Fail with ``error`` when there is one."""
        self.runs, self.error = [], error

    def __call__(self, source, numbers, *, max_file_bytes):
        """Note the file and its pages."""
        self.runs.append((source.read().decode(), numbers))
        if self.error:
            raise self.error
        return {number: f"{ROUGH} {number}" for number in numbers}


# --- the store --------------------------------------------------------------------------------


async def test_drafts_belong_to_one_person_and_go_with_the_file(turn):
    row, other = turn.keep("a", total=60), uuid4()
    turn.keep("a", total=60, owner=other)
    pages, key = turn.pages, row["sha256"]
    before = pages.usage(turn.owner)
    pages.save_drafts(turn.owner, key, {2: "hai", 57: "năm bảy"})
    pages.save_drafts(turn.owner, key, {3: "ba"})
    pages.save_drafts(other, key, {1: "của người khác"})
    assert pages.drafts(turn.owner, key) == {2: "hai", 3: "ba", 57: "năm bảy"}
    assert pages.drafts(other, key) == {1: "của người khác"}
    assert pages.usage(turn.owner) > before
    # They are no reading: nothing is saved, and every page is still to be read.
    assert pages.texts(turn.owner, key) == {}
    assert len(pages.unread(turn.owner, key)) == 60
    pages.sweep([(turn.owner, key), (other, key)])
    assert pages.drafts(turn.owner, key)
    pages.forget(turn.owner, key)
    assert pages.drafts(turn.owner, key) == {} and pages.drafts(other, key)
    with pytest.raises(PageStoreError, match="page_record_gone"):
        pages.save_drafts(turn.owner, key, {1: "muộn"})
    assert pages.usage(turn.owner) == 0


async def test_drafts_have_a_limit_and_damaged_ones_count_as_none(turn, monkeypatch):
    row = turn.keep("a", total=60)
    monkeypatch.setattr(page_store, "MAX_DRAFTS_BYTES", 60)
    turn.pages.save_drafts(turn.owner, row["sha256"], {1: "x" * 40})
    with pytest.raises(PageStoreError, match="storage_full"):
        turn.pages.save_drafts(turn.owner, row["sha256"], {2: "x" * 40})
    assert list(turn.pages.drafts(turn.owner, row["sha256"])) == [1]
    with turn.pages.folder(turn.owner, row["sha256"]) as folder:
        turn.pages.write(turn.owner, folder, [("drafts.json", b'[[1,"a"],[0,"b"]]')])
    assert turn.pages.drafts(turn.owner, row["sha256"]) == {}


# --- the worker -------------------------------------------------------------------------------


async def test_a_long_scan_is_drafted_while_people_hold_core(worker):
    """Newest file first, ten pages at a time; a short file and read pages need none."""
    owner, key, _ = worker.add("dai", 23)
    worker.pages.save_page(owner, key, dict(n=2, state="read", text="đã đọc"))
    worker.add("ngan", 4)
    drafter = Drafter()
    async with worker.admission:
        jobs = worker.start(draft_pages=drafter)
        await worker.until(lambda: len(worker.pages.drafts(owner, key)) == 22)
        later, second, _ = worker.add("moi", 5)
        jobs.wake()
        await worker.until(lambda: worker.pages.drafts(later, second))
        assert worker.begun == []
    assert drafter.runs == [
        ("dai", [1, *range(3, 12)]),
        ("dai", list(range(12, 22))),
        ("dai", [22, 23]),
        ("moi", [1, 2, 3, 4, 5]),
    ]


async def test_pages_surveyed_later_are_drafted_too(worker, monkeypatch):
    owner, key, _ = worker.add("dai", 12, surveyed=6)
    drafter = Drafter()

    def survey(self, job, record, extracted):
        """Say that the other pages are scans as well."""
        items = [dict(n=number, why="no_text") for number in range(7, 13)]
        self.store.extend(*job.key, 12, items, [])
        return []

    monkeypatch.setattr(module.PageJobs, "_survey", survey)
    gate = asyncio.Event()

    async def wait(*page):
        """Let no page be read before all are drafted."""
        await gate.wait()

    worker.reading = wait
    worker.start(draft_pages=drafter)
    await worker.until(lambda: len(worker.pages.drafts(owner, key)) == 12)
    gate.set()


async def test_no_draft_is_made_during_a_measurement(worker, monkeypatch):
    held = ["measurement_lock_held"]
    monkeypatch.setattr(
        gpu_broker, "measurement_refusal", lambda root: held[0] if held else None
    )
    owner, key, _ = worker.add("dai", 9)
    drafter = Drafter()
    worker.start(draft_pages=drafter)
    await asyncio.sleep(0.1)
    assert drafter.runs == []
    held.clear()
    await worker.until(lambda: len(worker.pages.drafts(owner, key)) == 9)


async def test_a_failed_draft_is_not_tried_again_and_costs_no_page(worker, caplog):
    """The pages are read by CORE as without it."""
    drafter = Drafter(StoragePolicyError("page_draft_timeout", 413))
    file = worker.add("dai", 6)
    with caplog.at_level(logging.INFO):
        jobs = worker.start(draft_pages=drafter)
        await worker.until(lambda: drafter.runs)
        jobs.wake()
        await worker.finish(file)
        jobs.wake()
        await asyncio.sleep(0.05)
    assert len(drafter.runs) == 1 and len(worker.read) == 6
    assert "page_draft_failed" in caplog.text and "page_draft_timeout" in caplog.text
    assert "bí mật" not in caplog.text


async def test_a_file_deleted_during_its_draft_leaves_nothing(worker):
    owner, key, row = worker.add("dai", 9)
    runs = []

    def deleting(source, numbers, *, max_file_bytes):
        """Delete the file while its pages are read."""
        runs.append(numbers)
        worker.artifacts.remove(owner, UUID(row["id"]), "files")
        return dict.fromkeys(numbers, "muộn")

    async with worker.admission:
        worker.start(draft_pages=deleting)
        await worker.until(lambda: runs)
        await worker.until(lambda: worker.pages.record(owner, key) is None)
        await asyncio.sleep(0.05)
    assert len(runs) == 1 and worker.pages.directories() == []


async def test_the_real_reader_leads_a_turn_to_the_page(turn, monkeypatch):
    """The whole way: a made scan, the sandbox, the store and the question."""
    data = scan(*[f"Trang {n}\nSo {n}11/CV-UBND" for n in range(1, 7)])
    row = turn.store.put(turn.owner, data, name="quet.pdf", kind="files")
    items = [dict(n=number, why="no_text") for number in range(1, 7)]
    key = row["sha256"]
    turn.pages.open_record(turn.owner, key, "pdf", 6, 6, items, [])
    monkeypatch.setattr(turn_pages, "prepare_page", lambda *args: ("quet", args[2]))
    jobs = module.PageJobs(
        turn.pages, turn.store, turn.service, turn.slot, draft_pages=draft_pages
    )
    monkeypatch.setattr(
        "apps.harness.document_tools.open_verified_source",
        lambda store, owner, kind, row, suffix, reading: store.open(
            owner, UUID(row["id"]), kind
        )[1],
    )
    async with turn.admission:
        jobs.start()
        try:
            async with asyncio.timeout(60):
                while len(turn.pages.drafts(turn.owner, key)) < 6:
                    await asyncio.sleep(0.05)
        finally:
            await jobs.close()
    await turn.turn(chat("Công văn 511/CV-UBND nói gì?", files=[sent(row)]))
    assert [number for _, number in turn.read] == [5]


# --- the turn ---------------------------------------------------------------------------------


def letters(turn, wrong=()):
    """What CORE reads: page n holds the letter n + 900, but not on the ``wrong`` pages."""

    async def reading(name, number):
        """Read one page."""
        return vision("trống" if number in wrong else f"Số: {number + 900}/QĐ-UBND")

    turn.reading = reading


async def test_a_code_on_page_57_is_found_before_the_scan_is_read(turn, caplog):
    row = turn.keep("a", total=60)
    drafts = {n: f"{ROUGH} So: {n + 900}/QD-UBND" for n in range(1, 61)}
    turn.pages.save_drafts(turn.owner, row["sha256"], drafts)
    letters(turn)
    with caplog.at_level(logging.INFO):
        seen, told = await turn.turn(
            chat("Quyết định 957/QĐ-UBND nói gì?", files=[sent(row)])
        )
    assert [number for _, number in turn.read] == [57]
    assert told[0] == {"state": "reading_page", "page": 57}
    (item,) = seen.attachments
    assert "957/QĐ-UBND" in item.content
    # What CORE read says that it is the page, not the draft.
    assert turn.note == (
        "> Aevra tìm thấy mã hoặc số bạn nêu ở trang 57 của “a.pdf” "
        "(tệp còn 59 trang chưa đọc)."
    )
    assert turn.searched == {row["id"]}
    # The rough text is in nothing that anybody reads.
    told = [item.content, turn.note, caplog.text, json.dumps(turn.questions)]
    saved = turn.pages.texts(turn.owner, row["sha256"])
    assert ROUGH not in "".join([*told, json.dumps(saved)]) and list(saved) == [57]


async def test_a_page_the_draft_misread_is_not_said_to_be_found(turn):
    row = turn.keep("a", total=60)
    turn.pages.save_drafts(turn.owner, row["sha256"], {9: "So: 957/QD-UBND"})
    letters(turn)
    await turn.turn(chat("Quyết định 957/QĐ-UBND nói gì?", files=[sent(row)]))
    assert [number for _, number in turn.read] == [9]
    assert "tìm thấy" not in turn.note and "mới đọc 1/60" in turn.note
    assert not turn.searched


async def test_without_a_hit_the_first_pages_are_read_as_before(turn):
    row = turn.keep("a", total=60)
    turn.pages.save_drafts(turn.owner, row["sha256"], {9: "So: 9S7/QD-UBND"})
    await turn.turn(chat("Quyết định 957/QĐ-UBND nói gì?", files=[sent(row)]))
    assert [number for _, number in turn.read] == [1, 2, 3, 4]


async def test_a_page_named_by_its_number_stays_first_and_four_is_the_limit(turn):
    row = turn.keep("a", total=60, saved=[1])
    drafts = {n: "So: 957/QD-UBND" for n in (1, 3, 20, 57)}
    turn.pages.save_drafts(turn.owner, row["sha256"], drafts)
    turn.reply = named((1, 30), (1, 31), (1, 3))
    letters(turn)
    await turn.turn(
        chat("Trang 30, 31 và 3 có nhắc 957/QĐ-UBND không?", files=[sent(row)])
    )
    assert [number for _, number in turn.read] == [30, 31, 3, 20]


async def test_a_message_that_is_not_about_the_files_reads_no_page(turn):
    row = turn.keep("a", total=60)
    turn.pages.save_drafts(turn.owner, row["sha256"], {9: "So: 957/QD-UBND"})
    turn.reply = {"words": "", "need": "none", "pages": []}
    await turn.turn(chat("957/QĐ-UBND là kiểu số gì?", earlier=[sent(row)]))
    assert turn.read == []


async def test_a_page_core_has_read_no_longer_counts_by_its_draft(turn):
    """Its rough text named another letter; the page itself does not."""
    row = turn.keep("a", total=60, saved=[9])
    turn.pages.save_drafts(
        turn.owner, row["sha256"], {9: "957/QD-UBND", 12: "957/QD-UBND"}
    )
    letters(turn)
    await turn.turn(chat("Quyết định 957/QĐ-UBND nói gì?", files=[sent(row)]))
    assert [number for _, number in turn.read] == [12]
