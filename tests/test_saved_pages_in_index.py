"""Index rows built from saved page text, and the search that must never fail because of them."""

import asyncio
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from apps.harness import attachments
from src.application.services import harness_index
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.harness_index import (
    CHUNK_BYTES_LADDER,
    HarnessIndexError,
    HarnessIndexService,
    HarnessRetrievalService,
    chunk_bytes,
)
from src.application.services.page_text import pack_numbers, unpack_numbers
from src.infrastructure import file_verifier, pdf_extractor
from src.infrastructure.artifact_store import RECORDING_HEAD, ArtifactStore
from src.infrastructure.page_store import PageStore, PageStoreError

OWNER = UUID("00000000-0000-0000-0000-000000000001")
ROOT = Path(__file__).resolve().parents[1]
SELECTION = json.loads((ROOT / "configs/embedding-selected.json").read_text())


class Vectors:
    """Keep the planned points of every file and activate them."""

    def __init__(self):
        self.plans = {}

    async def upsert(self, plan, batch):
        """Remember the latest plan of the file."""
        self.plans[plan.file_id] = plan

    async def activate(self, plan, batch):
        """Report every point as active."""
        return [point.point_id for point in plan.points]


class Encoder:
    """Embed nothing."""

    async def encode(self, plan):
        """Answer with the fingerprint alone."""
        return SimpleNamespace(model_fingerprint=plan.model_fingerprint)


@pytest.fixture(autouse=True)
def verified(monkeypatch):
    """Stand in for the sandboxed verifier."""
    monkeypatch.setattr(file_verifier, "verify_file", lambda *args, **kwargs: None)


@pytest.fixture
def store(tmp_path):
    """A file store with a page store, as the app builds them."""
    files = ArtifactStore(tmp_path / "state")
    files.pages = PageStore(tmp_path / "pages", "0" * 12)
    yield files
    files.pages.close()
    files.close()


@pytest.fixture
def service(store, tmp_path):
    """An index service over that store."""
    return HarnessIndexService(
        store,
        tmp_path / "index",
        selection=SELECTION,
        encoder=Encoder(),
        vectors=Vectors(),
        namespace_id=OWNER,
    )


@pytest.fixture
def pdf(store, monkeypatch):
    """Keep one PDF of these typed pages; the extractor tells the files apart by their bytes."""
    served = {}

    def extract(stream, *, max_file_bytes, first, text_budget):
        texts = served[stream.read().decode()]
        pages = [{"page_number": n, "text": text} for n, text in enumerate(texts, 1)]
        return pages[first - 1 :], len(texts)

    monkeypatch.setattr(pdf_extractor, "extract_pdf_range", extract)

    def add(name, texts, scans=None):
        served[name] = texts
        row = store.put(OWNER, name.encode(), name=name, kind="files", source="upload")
        if scans is not None:
            items = [{"n": number, "why": "no_text"} for number in scans]
            count = len(texts)
            store.pages.open_record(
                OWNER, row["sha256"], "pdf", count, count, items, []
            )
        return UUID(row["id"])

    return add


def save(store, file_id, number, text):
    """Save one page of a kept file; None is a page that could not be read."""
    state = "unreadable" if text is None else "read"
    store.pages.save_page(
        OWNER,
        store.owned(OWNER, "files", file_id)["sha256"],
        dict(n=number, state=state, text=text or ""),
    )


def payloads(service, file_id):
    """The payloads of the points last planned for one file."""
    return [json.loads(p.payload_json) for p in service.vectors.plans[file_id].points]


def retrieval_over(service, *file_ids):
    """A search that finds the first point of each of these files."""
    retrieval = HarnessRetrievalService.__new__(HarnessRetrievalService)
    retrieval.index, retrieval.closing = service, False
    retrieval._admission = asyncio.Lock()

    async def encode(query):
        return [0.0]

    async def search(owner, namespace, vector, *, top_k, file_ids):
        return [
            {"score": 0.9, "payload": payloads(service, item)[0]} for item in wanted
        ]

    wanted = file_ids
    retrieval.encoder = SimpleNamespace(encode=encode)
    retrieval.vectors = SimpleNamespace(search=search)
    return retrieval


async def found(service, *file_ids):
    """The texts a search over these files gives, by file id."""
    async with retrieval_over(service, *file_ids).operation(OWNER, "phạt") as (
        result,
        _,
    ):
        return {UUID(hit["file_id"]): hit["text"] for hit in result["hits"]}


def production_chunk_bytes(row):
    """The rule of the release before saved pages (055b27f6), word for word."""
    value = (row or {}).get("chunk_max_bytes", 2048)
    return value if type(value) is int and value in CHUNK_BYTES_LADDER else None


@pytest.mark.asyncio
async def test_a_complete_scan_is_indexed_with_its_saved_text(store, service, pdf):
    file_id = pdf("quet.pdf", ["Bìa", "", "", ""], scans=[2, 3, 4])
    for number, text in ((2, "Tiền phạt 5 triệu"), (3, None), (4, "Điều 9")):
        save(store, file_id, number, text)
    row = await service.index(OWNER, file_id)
    assert row["state"] == "active" and row["chunk_max_bytes"] == 0
    assert set(row["pages"]) == {"numbers", "digest", "max_bytes"}
    assert row["pages"]["numbers"] == "2,4" and row["pages"]["max_bytes"] == 2048
    assert chunk_bytes(row) == 2048
    assert {item["processor"] for item in payloads(service, file_id)} == {
        f"harness-pdf-pages-v1:{row['pages']['digest'][:12]}"
    }
    text = (await found(service, file_id))[file_id]
    assert text == "Trang 1\nBìa\n\nTrang 2\nTiền phạt 5 triệu\n\nTrang 4\nĐiều 9"
    # The same pages give the same row, without a new embedding.
    service.vectors.plans.clear()
    assert (await service.index(OWNER, file_id))["generation"] == row["generation"]
    assert service.vectors.plans == {}


@pytest.mark.asyncio
async def test_a_file_without_read_pages_keeps_its_row_and_ids(
    store, service, pdf, tmp_path
):
    """A typed PDF, one with a record of no scans, and one whose scans are all unreadable."""
    plain = pdf("chu.pdf", ["Tiền phạt"])
    rows = [await service.index(OWNER, plain)]
    before = [item["chunk_id"] for item in payloads(service, plain)]
    digest = store.owned(OWNER, "files", plain)["sha256"]
    items = [{"n": 1, "why": "typed_over_scan"}]
    store.pages.open_record(OWNER, digest, "pdf", 1, 1, items, [])
    save(store, plain, 1, None)
    fresh = HarnessIndexService(
        store,
        tmp_path / "other",
        selection=SELECTION,
        encoder=Encoder(),
        vectors=Vectors(),
        namespace_id=OWNER,
    )
    rows.append(await fresh.index(OWNER, plain))
    typed = pdf("co-ho-so.pdf", ["Tiền phạt"], scans=[])
    rows.append(await service.index(OWNER, typed))
    for row in rows:
        assert "pages" not in row and row["chunk_max_bytes"] == 2048
    assert before == [item["chunk_id"] for item in payloads(fresh, plain)]
    for item in (*payloads(service, typed), *payloads(fresh, plain)):
        assert item["processor"] == "harness-pdf-v1"


@pytest.mark.asyncio
async def test_saved_text_waits_until_every_page_is_settled(store, service, pdf):
    file_id = pdf("quet.pdf", ["Bìa", "", ""], scans=[2, 3])
    save(store, file_id, 2, "Tiền phạt")
    row = await service.index(OWNER, file_id)
    assert "pages" not in row
    assert (await found(service, file_id))[file_id] == "Trang 1\nBìa"
    assert (await service.get_status(OWNER, file_id))["state"] == "active"
    save(store, file_id, 3, "Điều 9")
    status = await service.get_status(OWNER, file_id)
    assert (status["state"], status["stale_reason"]) == ("stale", "pages_added")
    counts = service.status(OWNER)
    assert (counts["active"], counts["stale"]) == (0, 1)
    # Still searched, with the text it was indexed with, until it is indexed again.
    assert service.active_ids(OWNER, [file_id]) == (file_id,)
    assert (await found(service, file_id))[file_id] == "Trang 1\nBìa"
    again = await service.index(OWNER, file_id)
    assert again["pages"]["numbers"] == "2-3"
    assert (await service.get_status(OWNER, file_id))["state"] == "active"
    assert "Điều 9" in (await found(service, file_id))[file_id]


@pytest.mark.asyncio
async def test_a_scan_that_is_not_read_yet_may_be_tried_again(store, service, pdf):
    file_id = pdf("quet.pdf", ["", ""], scans=[1, 2])
    save(store, file_id, 1, "Tiền phạt")
    with pytest.raises(HarnessIndexError) as error:
        await service.index(OWNER, file_id)
    assert (error.value.code, error.value.status) == ("index_pages_unread", 409)
    save(store, file_id, 2, None)
    assert (await service.index(OWNER, file_id))["pages"]["numbers"] == "1"
    lost = pdf("hong.pdf", [""], scans=[1])
    save(store, lost, 1, None)
    with pytest.raises(HarnessIndexError, match="index_source_empty"):
        await service.index(OWNER, lost)


@pytest.mark.asyncio
async def test_a_page_read_later_does_not_disturb_the_row(
    store, service, pdf, monkeypatch
):
    monkeypatch.setattr("src.infrastructure.page_store.PAGE_LIMIT", 2)
    file_id = pdf("dai.pdf", ["", "", ""], scans=[1, 2, 3])
    save(store, file_id, 1, "Tiền phạt")
    save(store, file_id, 2, "Điều 9")
    await service.index(OWNER, file_id)
    before = await found(service, file_id)
    save(store, file_id, 3, "Trang được hỏi tới")
    service._texts.clear()
    assert await found(service, file_id) == before
    assert (await service.get_status(OWNER, file_id))["state"] == "active"


def damaged(store, file_id):
    """Change the text of page 1 on disk."""
    digest = store.owned(OWNER, "files", file_id)["sha256"]
    with store.pages.folder(OWNER, digest) as folder:
        page = store.pages.load_page(folder, 1)
        ArtifactStore.publish(
            folder, "0001.json", json.dumps({**page, "text": "khác"}).encode()
        )


def forgotten(store, file_id):
    """Lose the whole record."""
    store.pages.forget(OWNER, store.owned(OWNER, "files", file_id)["sha256"])


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", [damaged, forgotten])
async def test_lost_page_data_never_fails_the_search_of_other_files(
    store, service, pdf, caplog, loss
):
    scan = pdf("mat.pdf", [""], scans=[1])
    save(store, scan, 1, "Tiền phạt")
    typed = pdf("chu.pdf", ["Tiền phạt gõ"])
    for file_id in (scan, typed):
        await service.index(OWNER, file_id)
    assert set(await found(service, scan, typed)) == {scan, typed}
    service._texts.clear()
    loss(store, scan)
    with caplog.at_level(logging.WARNING):
        assert set(await found(service, scan, typed)) == {typed}
    assert f"harness_index_pages_changed file_id={scan}" in caplog.text
    assert "mat.pdf" not in caplog.text and "phạt" not in caplog.text
    status = await service.get_status(OWNER, scan)
    assert (status["state"], status["stale_reason"]) == ("stale", "pages_changed")
    # Such a row is queued again by a new request, and not searched meanwhile.
    assert service.active_ids(OWNER, [scan, typed]) == (typed,)
    assert await service.mark_queued(OWNER, scan) == "queued"


def switched_off(store, monkeypatch):
    """Run without a page store."""
    monkeypatch.setattr(store, "pages", None)


def failing(store, monkeypatch):
    """Let the disk refuse for a moment."""

    def refuse(*args):
        raise PageStoreError("page_store_unavailable")

    monkeypatch.setattr(store.pages, "texts", refuse)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [switched_off, failing])
async def test_a_page_store_that_does_not_answer_costs_no_row(
    store, service, pdf, monkeypatch, fault
):
    """The file is skipped this time and found again later, without a new embedding."""
    scan = pdf("mat.pdf", [""], scans=[1])
    save(store, scan, 1, "Tiền phạt")
    typed = pdf("chu.pdf", ["Tiền phạt gõ"])
    for file_id in (scan, typed):
        await service.index(OWNER, file_id)
    service._texts.clear()
    with monkeypatch.context() as moment:
        fault(store, moment)
        assert set(await found(service, scan, typed)) == {typed}
    assert (await service.get_status(OWNER, scan))["state"] == "active"
    assert set(await found(service, scan, typed)) == {scan, typed}


@pytest.mark.asyncio
async def test_a_search_waits_a_moment_for_the_page_worker(store, service, pdf):
    """The worker holds the extraction slot for some seconds of every page it prepares."""
    typed = pdf("chu.pdf", ["Tiền phạt"])
    await service.index(OWNER, typed)
    service._texts.clear()
    service._slot = asyncio.Semaphore(1)
    await service._slot.acquire()
    search = asyncio.create_task(found(service, typed))
    await asyncio.sleep(0.05)
    assert not search.done()
    service._slot.release()
    assert set(await search) == {typed} and not service._slot.locked()


@pytest.mark.asyncio
async def test_a_journal_that_cannot_be_written_does_not_fail_the_search(
    store, service, pdf, monkeypatch
):
    scan = pdf("mat.pdf", [""], scans=[1])
    save(store, scan, 1, "Tiền phạt")
    typed = pdf("chu.pdf", ["Tiền phạt gõ"])
    for file_id in (scan, typed):
        await service.index(OWNER, file_id)
    service._texts.clear()
    damaged(store, scan)

    def refuse(rows):
        raise HarnessIndexError("index_journal_unavailable", 503)

    monkeypatch.setattr(service.journal_store, "_commit", refuse)
    assert set(await found(service, scan, typed)) == {typed}


@pytest.mark.asyncio
async def test_a_release_without_saved_pages_skips_the_row(
    store, service, pdf, monkeypatch, caplog
):
    """After a rollback the old rule reads 0, skips the file and still searches the others."""
    scan = pdf("quet.pdf", ["Bìa", ""], scans=[2])
    save(store, scan, 2, "Tiền phạt")
    typed = pdf("chu.pdf", ["Tiền phạt gõ"])
    row = await service.index(OWNER, scan)
    other = await service.index(OWNER, typed)
    assert production_chunk_bytes(row) is None
    assert production_chunk_bytes(other) == chunk_bytes(other) == 2048
    monkeypatch.setattr(harness_index, "chunk_bytes", production_chunk_bytes)
    with caplog.at_level(logging.WARNING):
        assert set(await found(service, scan, typed)) == {typed}
    assert "harness_retrieval_chunk_size_invalid" in caplog.text


@pytest.mark.asyncio
async def test_a_smaller_chunk_size_is_kept_with_the_pages(store, service, pdf):
    """The size the ladder settled on is found again, by search and by a new index run."""
    file_id = pdf("day.pdf", [""], scans=[1])
    save(store, file_id, 1, "0123456789 " * 400)

    async def preflight(plan):
        if any(len(point.text.encode()) > 1024 for point in plan.points):
            raise StoragePolicyError("ingestion_token_limit", 422)

    service._preflight = preflight
    row = await service.index(OWNER, file_id)
    assert row["pages"]["max_bytes"] == chunk_bytes(row) == 1024
    assert row["chunk_max_bytes"] == 0
    assert file_id in await found(service, file_id)


@pytest.mark.parametrize(
    "pages",
    [None, [], "1-2", {}, {"numbers": "1", "digest": "a"}]
    + [{"numbers": "1", "digest": "a", "max_bytes": size} for size in (0, 7, "2048")]
    + [{"numbers": 1, "digest": "a", "max_bytes": 2048}],
)
def test_a_damaged_pages_field_has_no_chunk_size(pages):
    assert chunk_bytes({"pages": pages, "chunk_max_bytes": 2048}) is None


def test_rows_from_before_keep_their_chunk_size():
    assert chunk_bytes(None) == chunk_bytes({}) == 2048
    assert chunk_bytes({"chunk_max_bytes": 1536}) == 1536
    assert chunk_bytes({"chunk_max_bytes": 0}) is None


@pytest.mark.asyncio
async def test_pictures_of_an_office_file_are_indexed_at_their_slide(
    store, service, monkeypatch
):
    sections = [(1, None, ["Doanh thu"]), (2, None, [])]
    monkeypatch.setitem(
        attachments.OFFICE_READERS,
        "pptx",
        (lambda stream: "view", lambda view: sections),
    )
    row = store.put(OWNER, b"deck", name="a.pptx", kind="files", source="upload")
    file_id = UUID(row["id"])
    items = [{"n": 1, "why": "picture", "place": {"slide": 2}}]
    store.pages.open_record(OWNER, row["sha256"], "pptx", 1, 1, items, [])
    save(store, file_id, 1, "Tiền phạt 5 tỷ")
    assert (await service.index(OWNER, file_id))["pages"]["numbers"] == "1"
    text = (await found(service, file_id))[file_id]
    assert text == (
        "--- Slide 1 ---\nDoanh thu\n\n"
        "--- Slide 2 ---\n--- Hình 1 (local_vlm) ---\nTiền phạt 5 tỷ"
    )


def test_page_numbers_round_trip_in_full():
    numbers = [*range(1, 39), 40, *range(50, 120, 2)]
    text = pack_numbers(numbers)
    assert text.startswith("1-38,40,50,52,") and re.fullmatch(r"[0-9,-]+", text)
    assert unpack_numbers(text, range(1, 200)) == numbers
    # Only known numbers come back, however large a damaged range is.
    assert unpack_numbers("1-99999999999", [2, 3]) == [2, 3]
    for broken in ("", "a", "1,,2", "3-"):
        with pytest.raises(ValueError):
            unpack_numbers(broken, [1])


@pytest.mark.asyncio
async def test_a_recording_is_indexed_only_when_all_of_it_is_heard(store, service):
    """Half a transcript in the index would answer that something was never said."""
    row = store.put(
        OWNER, RECORDING_HEAD.encode(), name="a.mp3.txt", kind="files", source="upload"
    )
    file_id = UUID(row["id"])
    items = [
        dict(
            n=n, why="speech", place={"from": a, "to": a + 180, "pieces": [[a, a + 9]]}
        )
        for n, a in ((1, 0), (2, 180))
    ]
    store.pages.open_record(OWNER, row["sha256"], "audio", 2, 2, items, [], seconds=360)
    save(store, file_id, 1, "[00:00] Tiền phạt 5 triệu")
    with pytest.raises(HarnessIndexError) as error:
        await service.index(OWNER, file_id)
    assert (error.value.code, error.value.status) == ("index_pages_unread", 409)
    save(store, file_id, 2, None)
    assert (await service.index(OWNER, file_id))["state"] == "active"
    assert "Tiền phạt 5 triệu" in (await found(service, file_id))[file_id]
    # Sent again and heard anew: the search goes on without it until it is indexed again.
    store.pages.forget(OWNER, row["sha256"])
    store.pages.open_record(OWNER, row["sha256"], "audio", 2, 2, items, [], seconds=360)
    save(store, file_id, 1, "[00:00] Tiền phạt 5 triệu")
    # What a restart forgets; before it the text that was indexed is still at hand.
    service._texts.clear()
    assert await found(service, file_id) == {}
    assert (await service.get_status(OWNER, file_id))["state"] == "stale"
    save(store, file_id, 2, "[03:00] và 3 triệu")
    assert (await service.index(OWNER, file_id))["state"] == "active"
    assert "và 3 triệu" in (await found(service, file_id))[file_id]
