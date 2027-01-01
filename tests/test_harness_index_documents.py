"""Test harness indexing of PDF and Office sources: budgets, cuts, the text cache and the slot."""

import ast
import asyncio
import io
import json
import shutil
import sys
import threading
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from apps.harness import attachments, chat_tools
from src.application.services import harness_index
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.harness_index import (
    MAX_INDEX_TEXT_BYTES,
    HarnessIndexError,
    HarnessIndexService,
    HarnessRetrievalService,
    document_text,
)
from src.infrastructure import file_verifier, pdf_extractor
from src.infrastructure.artifact_store import ArtifactStore

OWNER = UUID("00000000-0000-0000-0000-000000000001")
ROOT = Path(__file__).resolve().parents[1]
SELECTION = json.loads((ROOT / "configs/embedding-selected.json").read_text())
FIXTURE_PDF = ROOT / "tests/fixtures/pdf/native-pages.pdf"

needs_sandbox = pytest.mark.skipif(
    not shutil.which("bwrap"), reason="needs the bwrap sandbox"
)


class Vectors:
    """Fake ingestion adapter that stages and activates every planned point."""

    def __init__(self):
        self.calls = []

    async def upsert(self, plan, batch):
        self.calls.append("upsert")

    async def activate(self, plan, batch):
        self.calls.append("activate")
        return [point.point_id for point in plan.points]


class Encoder:
    async def encode(self, plan):
        return SimpleNamespace(model_fingerprint=plan.model_fingerprint)


def service_for(tmp_path, *, slot=None):
    store = ArtifactStore(tmp_path / "state")
    service = HarnessIndexService(
        store,
        tmp_path / "index",
        selection=SELECTION,
        encoder=Encoder(),
        vectors=Vectors(),
        namespace_id=OWNER,
        slot=slot,
    )
    return store, service


def put(store, data, name):
    row = store.put(OWNER, data, name=name, kind="files", source="upload")
    return UUID(str(row["id"]))


@pytest.fixture
def accept_any(monkeypatch):
    """Let fake bytes past the verifier so a stubbed reader decides what the file holds."""
    monkeypatch.setattr(file_verifier, "verify_file", lambda *a, **k: None)


def fake_office(monkeypatch, suffix, sections):
    monkeypatch.setitem(
        attachments.OFFICE_READERS, suffix, (lambda source: None, lambda _: sections)
    )


def long_lines(count, prefix="A"):
    return [
        f"{prefix}{row}: ma-{row} | B{row}: 12345 | C{row}: ok" for row in range(count)
    ]


# Finding 12: the PDF budget must pass extract_pdf_range's argument check.


def pdf_reply(pages, count):
    return {
        "extractor": pdf_extractor.EXTRACTOR_VERSION,
        "pages": pages,
        "page_count": count,
    }


def test_pdf_budget_is_within_the_extractor_limit(monkeypatch, accept_any):
    calls = []

    def run(source, arguments):
        calls.append(arguments)
        return pdf_reply([{"page_number": 1, "text": " Alpha 123 "}], 1)

    monkeypatch.setattr(pdf_extractor, "run_extractor", run)
    text, truncated = document_text(io.BytesIO(b"%PDF-1.4"), "pdf")
    assert (text, truncated) == ("Trang 1\nAlpha 123", False)
    assert len(calls) == 1
    budget = int(calls[0][1])
    assert 1 <= budget <= pdf_extractor.MAX_PREFIX_TEXT_BYTES


def test_pdf_stopped_past_the_budget_is_cut_at_a_page_and_marked(
    monkeypatch, accept_any
):
    """Eight full pages pass the budget; the cut keeps whole pages within 1 MiB."""
    size = pdf_extractor.MAX_PAGE_TEXT_BYTES
    pages = [{"page_number": n, "text": "a" * size} for n in range(1, 9)]
    monkeypatch.setattr(
        pdf_extractor, "run_extractor", lambda source, arguments: pdf_reply(pages, 10)
    )
    text, truncated = document_text(io.BytesIO(b"%PDF-1.4"), "pdf")
    assert truncated
    assert 0 < len(text.encode()) <= MAX_INDEX_TEXT_BYTES
    assert text.startswith("Trang 1\n") and "Trang 7\n" in text
    assert "Trang 8\n" not in text


def test_pdf_with_every_page_read_is_not_marked_cut(monkeypatch, accept_any):
    pages = [
        {"page_number": 1, "text": "Alpha"},
        {"page_number": 2, "text": ""},
        {"page_number": 3, "text": "Gamma"},
    ]
    monkeypatch.setattr(
        pdf_extractor, "run_extractor", lambda source, arguments: pdf_reply(pages, 3)
    )
    assert document_text(io.BytesIO(b"%PDF-1.4"), "pdf") == (
        "Trang 1\nAlpha\n\nTrang 3\nGamma",
        False,
    )


def test_pdf_extractor_refusal_keeps_its_code(monkeypatch, accept_any):
    def run(source, arguments):
        raise StoragePolicyError("extraction_timeout", 504)

    monkeypatch.setattr(pdf_extractor, "run_extractor", run)
    with pytest.raises(HarnessIndexError) as error:
        document_text(io.BytesIO(b"%PDF-1.4"), "pdf")
    assert (error.value.code, error.value.status) == ("extraction_timeout", 504)


@needs_sandbox
@pytest.mark.asyncio
async def test_real_pdf_is_indexed_through_the_sandboxed_extractor(tmp_path):
    store, service = service_for(tmp_path)
    file_id = put(store, FIXTURE_PDF.read_bytes(), "native-pages.pdf")
    result = await service.index(OWNER, file_id)
    assert result["state"] == "active"
    assert "text_truncated" not in result
    view = service._make_view(OWNER, service._source(OWNER, file_id))
    assert view["processor"] == "harness-pdf-v1"
    assert any("Alpha 123" in chunk["text"] for chunk in view["chunks"])


# Finding 13: an oversized single section is cut, never reported as empty.


def test_single_docx_section_over_the_budget_is_cut_not_empty(monkeypatch, accept_any):
    lines = long_lines(40_000)
    assert len("\n".join(lines).encode()) > MAX_INDEX_TEXT_BYTES
    fake_office(monkeypatch, "docx", [(1, None, lines)])
    text, truncated = document_text(io.BytesIO(b"PK"), "docx")
    assert truncated
    assert text.startswith(lines[0])
    assert 0 < len(text.encode()) <= MAX_INDEX_TEXT_BYTES
    # Cut at a line boundary: the last kept line is whole.
    assert text.split("\n")[-1] in lines


def test_single_worksheet_over_the_budget_is_cut_with_its_title(
    monkeypatch, accept_any
):
    fake_office(monkeypatch, "xlsx", [(1, "Dữ liệu", long_lines(40_000))])
    text, truncated = document_text(io.BytesIO(b"PK"), "xlsx")
    assert truncated
    assert text.startswith("--- Trang tính 1: Dữ liệu ---\nA0: ")
    assert len(text.encode()) <= MAX_INDEX_TEXT_BYTES


def test_second_worksheet_is_cut_partway_after_a_whole_first_one(
    monkeypatch, accept_any
):
    first = long_lines(10, "X")
    fake_office(
        monkeypatch,
        "xlsx",
        [
            (1, "Tổng", first),
            (2, "Chi tiết", long_lines(40_000)),
            (3, "Khác", ["Z1: z"]),
        ],
    )
    text, truncated = document_text(io.BytesIO(b"PK"), "xlsx")
    assert truncated
    assert text.startswith("--- Trang tính 1: Tổng ---\n" + "\n".join(first))
    assert "--- Trang tính 2: Chi tiết ---\nA0: " in text
    assert "Trang tính 3" not in text
    assert len(text.encode()) <= MAX_INDEX_TEXT_BYTES


def test_one_line_longer_than_the_budget_keeps_its_start(monkeypatch, accept_any):
    line = "ồ" * MAX_INDEX_TEXT_BYTES
    fake_office(monkeypatch, "docx", [(1, None, [line])])
    text, truncated = document_text(io.BytesIO(b"PK"), "docx")
    assert truncated
    assert text and set(text) == {"ồ"}
    assert len(text.encode()) <= MAX_INDEX_TEXT_BYTES


def test_office_text_within_the_budget_is_whole(monkeypatch, accept_any):
    fake_office(monkeypatch, "pptx", [(1, "", ["Mở đầu"]), (2, "", ["Kết luận"])])
    assert document_text(io.BytesIO(b"PK"), "pptx") == (
        "--- Slide 1 ---\nMở đầu\n\n--- Slide 2 ---\nKết luận",
        False,
    )


def test_office_without_text_is_still_empty(tmp_path, monkeypatch, accept_any):
    fake_office(monkeypatch, "docx", [(1, None, ["", "  "])])
    store, service = service_for(tmp_path)
    file_id = put(store, b"PK fake", "trong.docx")
    with pytest.raises(HarnessIndexError) as error:
        service._make_view(OWNER, service._source(OWNER, file_id))
    assert (error.value.code, error.value.status) == ("index_source_empty", 422)


@pytest.mark.asyncio
async def test_cut_document_is_indexed_and_the_cut_is_recorded(
    tmp_path, monkeypatch, accept_any
):
    fake_office(monkeypatch, "docx", [(1, None, long_lines(40_000))])
    store, service = service_for(tmp_path)
    file_id = put(store, b"PK fake", "lon.docx")
    result = await service.index(OWNER, file_id)
    assert result["state"] == "active"
    assert result["text_truncated"] is True
    assert (await service.journal.get(OWNER, file_id))["text_truncated"] is True

    fake_office(monkeypatch, "docx", [(1, None, ["Sao lưu lúc 02:30."])])
    small = put(store, b"PK small", "nho.docx")
    assert "text_truncated" not in await service.index(OWNER, small)


@pytest.mark.asyncio
async def test_the_cut_flag_does_not_change_the_plan_generation(
    tmp_path, monkeypatch, accept_any
):
    """The flag rides outside the digested view, so existing generations still match."""
    from src.application.services.ingestion_contract import plan_ingestion

    fake_office(monkeypatch, "docx", [(1, None, long_lines(40_000))])
    store, service = service_for(tmp_path)
    file_id = put(store, b"PK fake", "lon.docx")
    source = service._source(OWNER, file_id)
    view = service._make_view(OWNER, source)
    assert view.truncated and "text_truncated" not in view
    plan = plan_ingestion(source, OWNER, OWNER, dict(view), SELECTION)
    result = await service.index(OWNER, file_id)
    assert result["generation"] == plan.generation


@needs_sandbox
@pytest.mark.asyncio
async def test_real_workbook_over_the_budget_is_indexed_in_part(tmp_path):
    """A real sheet whose rendered text passes 1 MiB goes through the sandboxed reader."""
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = "Dữ liệu"
    # 20,000 cells of 48 characters: under the reader's 1 MiB of cell text and the
    # verifier's 2 MiB of sheet XML, but over 1 MiB once rendered with cell addresses.
    for row in range(1, 5_001):
        sheet.append(
            [f"{row:06d}-{column}-" + "x" * 38 for column in ("ma", "kh", "sp", "gc")]
        )
    buffer = io.BytesIO()
    book.save(buffer)
    store, service = service_for(tmp_path)
    file_id = put(store, buffer.getvalue(), "lon.xlsx")
    result = await service.index(OWNER, file_id)
    assert result["state"] == "active"
    view = service._make_view(OWNER, service._source(OWNER, file_id))
    assert view["processor"] == "harness-xlsx-v1"
    assert view["chunks"]
    text, _, truncated = next(iter(service._texts.values()))
    assert truncated and result["text_truncated"] is True
    assert text.startswith("--- Trang tính 1: Dữ liệu ---\nA1: 000001-ma-xxx")
    assert len(text.encode()) <= MAX_INDEX_TEXT_BYTES


# Finding 14: the text cache is shared by index and retrieval worker threads.


class GuardedCache(OrderedDict):
    """Fail if any cache operation runs without the service's cache lock."""

    def __init__(self, lock):
        super().__init__()
        self.lock = lock

    def _check(self):
        assert self.lock.locked(), "text cache touched without its lock"

    def get(self, key, default=None):
        self._check()
        return super().get(key, default)

    def move_to_end(self, key, last=True):
        self._check()
        return super().move_to_end(key, last)

    def popitem(self, last=True):
        self._check()
        return super().popitem(last)

    def __setitem__(self, key, value):
        self._check()
        return super().__setitem__(key, value)


class BytesStore:
    """Minimal store: every file is a small markdown document."""

    def open(self, owner, file_id, kind):
        return None, io.BytesIO(f"# {file_id}\n\nNội dung.\n".encode())


def text_row(number):
    return {"id": UUID(int=number + 1), "name": "a.md", "sha256": f"{number:064x}"}


def test_text_cache_is_only_touched_under_its_lock(tmp_path):
    service = HarnessIndexService(BytesStore(), tmp_path)
    service._texts = GuardedCache(service._texts_lock)
    for number in range(harness_index.TEXT_CACHE_ITEMS + 3):
        service._extract(OWNER, text_row(number), "md")
    # Hit path and eviction path both ran under the lock.
    assert service._extract(OWNER, text_row(5), "md")[1] == "harness-text-v1"
    assert len(service._texts) == harness_index.TEXT_CACHE_ITEMS


def test_concurrent_extract_threads_never_raise(tmp_path, monkeypatch):
    monkeypatch.setattr(harness_index, "TEXT_CACHE_ITEMS", 2)
    service = HarnessIndexService(BytesStore(), tmp_path)
    errors = []
    previous = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)

    def work(offset):
        try:
            for step in range(400):
                service._extract(OWNER, text_row((step + offset) % 5), "md")
        except BaseException as error:
            errors.append(error)

    try:
        threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        sys.setswitchinterval(previous)
    assert errors == []
    assert len(service._texts) <= 2


# Finding 15: uncached PDF/Office extraction takes the shared slot or answers busy.


@pytest.fixture
def short_wait(monkeypatch):
    """Do not wait the whole time for a slot that stays held."""
    monkeypatch.setattr(chat_tools, "EXTRACTION_WAIT_SECONDS", 0.05)


def counting_document_text(monkeypatch, slot, seen):
    def extract(stream, suffix):
        seen.append(slot.locked())
        return "Sao lưu Postgres lúc 02:30 mỗi đêm.", False

    monkeypatch.setattr(harness_index, "document_text", extract)


@pytest.mark.asyncio
async def test_index_with_the_slot_held_answers_busy(tmp_path, monkeypatch, short_wait):
    slot = asyncio.Semaphore(1)
    seen = []
    counting_document_text(monkeypatch, slot, seen)
    store, service = service_for(tmp_path, slot=slot)
    file_id = put(store, b"PK fake", "quy-trinh.docx")
    await slot.acquire()
    try:
        with pytest.raises(HarnessIndexError) as error:
            await service.index(OWNER, file_id)
    finally:
        slot.release()
    assert (error.value.code, error.value.status) == ("index_busy", 429)
    assert seen == [] and await service.journal.get(OWNER, file_id) is None
    # With the slot free the extraction runs while holding it, then releases it.
    result = await service.index(OWNER, file_id)
    assert result["state"] == "active"
    assert seen == [True] and not slot.locked()


@pytest.mark.asyncio
async def test_cached_document_and_text_files_do_not_touch_the_slot(
    tmp_path, monkeypatch
):
    slot = asyncio.Semaphore(1)
    seen = []
    counting_document_text(monkeypatch, slot, seen)
    store, service = service_for(tmp_path, slot=slot)
    document = put(store, b"PK fake", "quy-trinh.docx")
    note = put(store, b"# Ghi chu\n\nSao luu 02:30.\n", "ghi-chu.md")
    await service.index(OWNER, document)
    assert seen == [True]
    await slot.acquire()
    try:
        assert (await service.index(OWNER, document))["state"] == "active"
        assert (await service.index(OWNER, note))["state"] == "active"
    finally:
        slot.release()
    assert seen == [True]


@pytest.mark.asyncio
async def test_extraction_error_releases_the_slot(tmp_path, monkeypatch):
    slot = asyncio.Semaphore(1)

    def broken(stream, suffix):
        raise HarnessIndexError("index_extraction_failed", 502)

    monkeypatch.setattr(harness_index, "document_text", broken)
    store, service = service_for(tmp_path, slot=slot)
    file_id = put(store, b"PK fake", "hong.docx")
    with pytest.raises(HarnessIndexError) as error:
        await service.index(OWNER, file_id)
    assert error.value.code == "index_extraction_failed"
    assert not slot.locked()


@pytest.mark.asyncio
async def test_cancelled_index_keeps_the_slot_until_the_extraction_ends(
    tmp_path, monkeypatch
):
    slot = asyncio.Semaphore(1)
    started, finish = threading.Event(), threading.Event()

    def slow(stream, suffix):
        started.set()
        finish.wait(10)
        return "Nội dung.", False

    monkeypatch.setattr(harness_index, "document_text", slow)
    store, service = service_for(tmp_path, slot=slot)
    file_id = put(store, b"PK fake", "cham.docx")
    task = asyncio.create_task(service.index(OWNER, file_id))
    while not started.is_set():
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The sandboxed work is still running, so the slot stays held.
    assert slot.locked()
    finish.set()
    for _ in range(500):
        if not slot.locked():
            break
        await asyncio.sleep(0.01)
    assert not slot.locked()


def retrieval_for(service, file_id, chunk_id, digest):
    retrieval = HarnessRetrievalService.__new__(HarnessRetrievalService)
    retrieval.index, retrieval.closing = service, False
    retrieval._admission = asyncio.Lock()

    class QueryEncoder:
        async def encode(self, query):
            return [0.0]

    class Search:
        async def search(self, owner, namespace, vector, *, top_k, file_ids):
            return [
                {
                    "score": 0.9,
                    "payload": {
                        "file_id": str(file_id),
                        "source_sha256": digest,
                        "index_generation": "g1",
                        "chunk_id": chunk_id,
                    },
                }
            ]

    retrieval.encoder, retrieval.vectors = QueryEncoder(), Search()
    return retrieval


@pytest.mark.asyncio
async def test_retrieval_cache_miss_with_the_slot_held_answers_busy(
    tmp_path, monkeypatch, short_wait
):
    slot = asyncio.Semaphore(1)
    seen = []
    counting_document_text(monkeypatch, slot, seen)
    store, service = service_for(tmp_path, slot=slot)
    file_id = put(store, b"PK fake", "quy-trinh.docx")
    source = service._source(OWNER, file_id)
    # Chunk ids are deterministic; compute them on a slot-free twin, then drop its cache.
    _, twin = service_for(tmp_path / "twin")
    twin.store = store
    chunk_id = twin._make_view(OWNER, source)["chunks"][0]["id"]
    seen.clear()
    await service.journal.put(
        {
            "key": f"{OWNER}:{file_id}",
            "owner_id": str(OWNER),
            "file_id": str(file_id),
            "state": "active",
            "source_sha256": source["actual_sha256"],
            "generation": "g1",
        }
    )
    retrieval = retrieval_for(service, file_id, chunk_id, source["actual_sha256"])
    await slot.acquire()
    try:
        with pytest.raises(StoragePolicyError) as error:
            async with retrieval.operation(OWNER, "sao lưu"):
                pass
    finally:
        slot.release()
    assert (error.value.code, error.value.status_code) == ("retrieval_busy", 429)
    assert seen == [] and not retrieval._admission.locked()

    async with retrieval.operation(OWNER, "sao lưu") as (result, _):
        assert [hit["chunk_id"] for hit in result["hits"]] == [chunk_id]
    assert seen == [True] and not slot.locked()
    # Now cached: a held slot no longer matters.
    await slot.acquire()
    try:
        async with retrieval.operation(OWNER, "sao lưu") as (result, _):
            assert len(result["hits"]) == 1
    finally:
        slot.release()
    assert seen == [True]


@pytest.mark.asyncio
async def test_search_maps_retrieval_busy_from_the_slot(
    tmp_path, monkeypatch, short_wait
):
    slot = asyncio.Semaphore(1)
    counting_document_text(monkeypatch, slot, [])
    store, service = service_for(tmp_path, slot=slot)
    file_id = put(store, b"PK fake", "quy-trinh.docx")
    source = service._source(OWNER, file_id)
    retrieval = retrieval_for(service, file_id, "c1", source["actual_sha256"])
    await service.journal.put(
        {
            "key": f"{OWNER}:{file_id}",
            "owner_id": str(OWNER),
            "file_id": str(file_id),
            "state": "active",
            "source_sha256": source["actual_sha256"],
            "generation": "g1",
        }
    )
    service._retrieval = retrieval
    await slot.acquire()
    try:
        with pytest.raises(HarnessIndexError) as error:
            await service.search(OWNER, "sao lưu")
    finally:
        slot.release()
    assert (error.value.code, error.value.status) == ("retrieval_busy", 429)


def test_service_without_a_slot_still_extracts(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        harness_index,
        "document_text",
        lambda stream, suffix: seen.append(suffix) or ("Nội dung.", False),
    )
    store, service = service_for(tmp_path)
    file_id = put(store, b"PK fake", "a.pptx")
    view = asyncio.run(
        service._view(OWNER, service._source(OWNER, file_id), RuntimeError())
    )
    assert view["processor"] == "harness-pptx-v1" and seen == ["pptx"]


ROOT = Path(__file__).resolve().parents[1]


def _main_passes_index_slot():
    """Whether apps/harness/main.py builds HarnessIndexService with a slot= keyword."""
    tree = ast.parse((ROOT / "apps/harness/main.py").read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", getattr(node.func, "attr", None))
        == "HarnessIndexService"
    ]
    assert calls, "main.py no longer builds HarnessIndexService"
    return all(any(kw.arg == "slot" for kw in call.keywords) for call in calls)


def test_runbook_busy_codes_match_main_wiring():
    runbook = (ROOT / "docs/AEVRA_STACKS_RUNBOOK.md").read_text(encoding="utf-8")
    row = next(
        line
        for line in runbook.splitlines()
        if line.startswith("| ") and "harness_rag_readiness" in line
    )
    assert "index_busy" in row and "retrieval_busy" in row
    pending = "**Not yet live:**" in row
    # The runbook must not promise busy codes the running app cannot produce, and must
    # drop the pending note once main.py passes the extraction slot.
    assert pending != _main_passes_index_slot()
