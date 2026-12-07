"""Regression tests for the agent file tools: whole-file grep, honest ranges and off-loop work."""

import asyncio
import io
import threading
import time
import unicodedata
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.application.services.harness_file_tools import FileToolError, HarnessFileTools
from src.application.services.tool_registry import ToolRegistry


class Store:
    """One owner's single kept file served from memory."""

    def __init__(self, name, body):
        self.row = {"id": str(uuid4()), "name": name, "sha256": "a" * 64}
        self.body = body

    def get(self, owner, identifier, kind):
        if kind != "files" or str(identifier) != self.row["id"]:
            raise LookupError("not found")
        return self.row

    def list(self, owner, kind):
        return [self.row] if kind == "files" else []

    def open(self, owner, identifier, kind):
        return None, io.BytesIO(self.body)


@pytest.fixture(autouse=True)
def verified(monkeypatch):
    """Stand in for the bubblewrap verifier, which these unit tests do not need."""
    monkeypatch.setattr(
        "src.infrastructure.file_verifier.verify_file", lambda *args, **kwargs: None
    )


def long_text(count=599):
    return "".join(
        f"Điều {number}. Nội dung khoản mục số {number} của hợp đồng mua bán.\n"
        for number in range(1, count + 1)
    ).encode()


def test_grep_scans_the_whole_file_not_the_first_16_kib():
    """'Điều 500.' sits far past the 16 KiB read budget and must still be found."""
    store = Store("hop-dong.txt", long_text())
    tools = HarnessFileTools(store, uuid4())
    result = tools.grep(store.row["id"], "Điều 500.")
    assert "[500] Điều 500." in result.text
    assert result.total_matches == 1 and result.truncated is False
    assert "No matches." not in result.text


def test_grep_matches_decomposed_vietnamese_and_case_folds():
    """NFD file text matches an NFC pattern, and the reverse, case-insensitively by default."""
    text = unicodedata.normalize("NFD", "Quán Phúc Long ở quận 1\nkhác\n")
    store = Store("ghi-chu.txt", text.encode())
    tools = HarnessFileTools(store, uuid4())
    assert tools.grep(store.row["id"], "phúc long").total_matches == 1
    nfd_pattern = unicodedata.normalize("NFD", "Phúc Long")
    assert tools.grep(store.row["id"], nfd_pattern).total_matches == 1
    assert (
        tools.grep(store.row["id"], "phúc long", case_sensitive=True).total_matches == 0
    )


def test_grep_reports_every_match_and_marks_the_cap():
    store = Store("hop-dong.txt", long_text())
    tools = HarnessFileTools(store, uuid4())
    result = tools.grep(store.row["id"], "hợp đồng", max_matches=5)
    assert result.total_matches == 599 and result.truncated is True
    assert result.text.count("\n[") >= 5 and "[Hiện 5/599 kết quả" in result.text


def test_grep_reads_every_sheet_of_a_workbook(monkeypatch):
    from apps.harness import attachments

    sections = [(1, "Tháng 1", ["A1: Tên"]), (2, "Tháng 2", ["A9: Nguyễn Văn An"])]
    monkeypatch.setitem(
        attachments.OFFICE_READERS,
        "xlsx",
        (lambda stream: "view", lambda view: sections),
    )
    store = Store("bang.xlsx", b"PK")
    result = HarnessFileTools(store, uuid4()).grep(store.row["id"], "văn an")
    assert "[sheet:2] A9: Nguyễn Văn An" in result.text


def test_grep_reads_a_long_pdf_in_several_extractor_passes(monkeypatch):
    calls = []

    def extract(stream, *, max_file_bytes, first, text_budget):
        calls.append(first)
        pages = [
            {"page_number": number, "text": f"trang {number}"}
            for number in range(first, min(first + 3, 7) + 1)
        ]
        return pages, 7

    monkeypatch.setattr("src.infrastructure.pdf_extractor.extract_pdf_range", extract)
    store = Store("bao-cao.pdf", b"%PDF-1.7")
    result = HarnessFileTools(store, uuid4()).grep(store.row["id"], "trang 7")
    assert calls == [1, 5] and "[page:7] trang 7" in result.text
    assert result.truncated is False


def test_read_range_marks_a_budget_cut_and_continues_from_the_last_line():
    """Lines 1-200 do not fit in 16 KiB: the result is truncated with a real continuation."""
    store = Store("hop-dong.txt", long_text())
    result = HarnessFileTools(store, uuid4()).read_range(
        store.row["id"], unit="line", start=1, end=200
    )
    last = int(result.citations[0].locator.split("-")[1])
    assert 1 < last < 200
    assert result.truncated is True
    assert result.continuation == f"line:{last + 1}-200"
    assert f"start={last + 1}, end=200" in result.text


def test_read_range_whole_small_file_is_complete():
    store = Store("ngan.txt", b"mot\nhai\nba\n")
    result = HarnessFileTools(store, uuid4()).read_range(
        store.row["id"], start=1, end=3
    )
    assert result.truncated is False and result.continuation is None
    assert result.citations[0].locator == "line:1-3"


@pytest.mark.parametrize(
    "name, unit",
    [("bao-cao.pdf", "page"), ("bang.xlsx", "sheet"), ("trinh-bay.pptx", "slide")],
)
def test_read_range_without_unit_uses_the_files_natural_unit(monkeypatch, name, unit):
    seen = []

    def read_stored(store, owner, kind, row, first, last, budget):
        seen.append((first, last))
        return {
            "body": "nội dung",
            "included": [3, 4, 5],
            "total": 9,
            "truncated": False,
        }

    monkeypatch.setattr(
        "src.application.services.harness_file_tools.chat_tools.read_stored",
        read_stored,
    )
    from apps.harness import attachments

    # Sheets and slides are read by the file tools themselves, through the same readers.
    sections = [(number, f"S{number}", [f"A1: ô {number}"]) for number in range(1, 10)]
    suffix = name.rsplit(".", 1)[1]
    if suffix in ("xlsx", "pptx"):
        monkeypatch.setitem(
            attachments.OFFICE_READERS,
            suffix,
            (lambda stream: seen.append((3, 5)) or "view", lambda view: sections),
        )
    store = Store(name, b"x")
    tools = HarnessFileTools(store, uuid4())
    result = tools.read_range(store.row["id"], start=3, end=5)
    assert seen == [(3, 5)] and result.citations[0].locator == f"{unit}:3-5"
    assert result.truncated is False and result.continuation is None
    with pytest.raises(FileToolError, match="file_range_unit_invalid"):
        tools.read_range(store.row["id"], unit="line", start=3, end=5)


def registry_for(store, app):
    tools = SimpleNamespace(app=app)
    return ToolRegistry(tools, uuid4(), store=store)


@pytest.mark.asyncio
async def test_agent_file_tool_runs_off_the_loop_and_times_out_on_time(monkeypatch):
    """A slow sandboxed read must not freeze the loop, and wait_for must cancel on time.

    The extraction slot stays held until the uninterruptible work ends, then is released.
    """
    release = threading.Event()

    def slow_read(*args):
        release.wait(5)
        return {"body": "[1] a", "included": [1], "total": 1, "truncated": False}

    monkeypatch.setattr(
        "src.application.services.harness_file_tools.chat_tools.read_stored", slow_read
    )
    store = Store("bao-cao.pdf", b"%PDF-1.7")
    app = SimpleNamespace(state=SimpleNamespace())
    registry = registry_for(store, app)
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    beat = asyncio.create_task(ticker())
    started = time.monotonic()
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            registry.execute(
                "file.read_range", {"file_id": store.row["id"], "start": 1}
            ),
            0.2,
        )
    elapsed = time.monotonic() - started
    beat.cancel()
    assert elapsed < 1.0
    assert ticks >= 5
    slot = app.state.attachment_slot
    assert slot.locked(), "the slot is held while the sandboxed work still runs"
    with pytest.raises(RuntimeError) as busy:
        await registry.execute(
            "file.grep", {"file_id": store.row["id"], "pattern": "a"}
        )
    assert busy.value.code == "read_busy"
    release.set()
    for _ in range(200):
        if not slot.locked():
            break
        await asyncio.sleep(0.01)
    assert not slot.locked()


@pytest.mark.asyncio
async def test_agent_file_tool_refuses_while_an_attachment_holds_the_slot(monkeypatch):
    def unexpected(*args):
        raise AssertionError("no extraction may start while the slot is held")

    monkeypatch.setattr(
        "src.application.services.harness_file_tools.chat_tools.read_stored", unexpected
    )
    store = Store("ghi-chu.txt", b"a\n")
    app = SimpleNamespace(state=SimpleNamespace())
    registry = registry_for(store, app)
    from apps.harness.attachments import upload_slot

    slot = upload_slot(app)
    await slot.acquire()
    try:
        with pytest.raises(RuntimeError) as busy:
            await registry.execute(
                "file.read_range", {"file_id": store.row["id"], "start": 1}
            )
        assert busy.value.code == "read_busy"
    finally:
        slot.release()


@pytest.mark.asyncio
async def test_agent_file_tool_returns_its_result_and_frees_the_slot():
    store = Store("ghi-chu.txt", b"alpha\nneedle value\n")
    app = SimpleNamespace(state=SimpleNamespace())
    registry = registry_for(store, app)
    result = await registry.execute(
        "file.grep", {"file_id": store.row["id"], "pattern": "needle"}
    )
    assert "[2] needle value" in result.text
    assert not app.state.attachment_slot.locked()


def test_open_ended_read_continuation_stays_within_one_call():
    """Without an end the hint covers at most 201 lines, which read_range accepts."""
    store = Store("hop-dong.txt", long_text())
    tools = HarnessFileTools(store, uuid4())
    result = tools.read_range(store.row["id"], start=1)
    first, last = map(int, result.continuation.split(":")[1].split("-"))
    assert result.truncated is True and last - first == 200
    following = tools.read_range(store.row["id"], start=first, end=last)
    assert following.citations[0].locator.startswith(f"line:{first}-")


def test_grep_finds_a_match_past_the_first_64_kib_of_one_line():
    """A 254 KB single-line JSON or 70000 'A's then the code: no confident 'No matches.'."""
    body = ("A" * 70000 + " mã HD-9 ").encode()
    store = Store("dai.txt", body)
    tools = HarnessFileTools(store, uuid4())
    result = tools.grep(store.row["id"], "HD-9")
    assert result.total_matches == 1 and result.truncated is False
    assert "No matches." not in result.text
    assert "[1] …" in result.text and "mã HD-9" in result.text
    blob = '{"items":[' + ",".join(f'"HD-2025-{n:03d}"' for n in range(1, 1000))
    blob += ',"HD-2025-777x"]}'
    blob = blob * 20
    store = Store("du-lieu.json", blob.encode())
    result = HarnessFileTools(store, uuid4()).grep(store.row["id"], "HD-2025-777x")
    assert result.total_matches == 1 and "HD-2025-777x" in result.text


def test_grep_finds_a_match_straddling_a_piece_boundary_in_nfd_text():
    from src.application.services import harness_file_tools

    word = unicodedata.normalize("NFD", "Nguyễn Văn Bình")
    filler = harness_file_tools.SCAN_CHARS - 5
    body = ("x" * filler + word + " y\nnext\n" + word + "\n").encode()
    store = Store("ten.txt", body)
    result = HarnessFileTools(store, uuid4()).grep(store.row["id"], "nguyễn văn bình")
    assert result.total_matches == 2
    assert "[1] …" in result.text and "[3] Nguyễn Văn Bình" in result.text


def test_grep_note_counts_only_the_matches_really_shown():
    """50 matches of about 1.6 KB do not fit in 16 KiB: the note names the shown count."""
    line = "dòng " + "nội dung dài " * 120
    store = Store("dai.txt", "".join(f"{line}{n}\n" for n in range(60)).encode())
    result = HarnessFileTools(store, uuid4()).grep(store.row["id"], "dòng")
    shown = result.text.count("\n[") - 1
    assert result.truncated is True and result.total_matches == 60
    assert 1 <= shown < 50
    assert f"[Hiện {shown}/60 kết quả" in result.text
    assert "output truncated by host" not in result.text
    body = result.text.split("\n", 1)[1].encode()
    assert len(body) <= 16 * 1024
    store = Store("dai.txt", "".join(f"{line}{n}\n" for n in range(50)).encode())
    result = HarnessFileTools(store, uuid4()).grep(store.row["id"], "dòng")
    assert result.truncated is True and "/50 kết quả" in result.text


def sheets_reader(monkeypatch, sections):
    from apps.harness import attachments

    monkeypatch.setitem(
        attachments.OFFICE_READERS,
        "xlsx",
        (lambda stream: "view", lambda view: sections),
    )


def test_read_range_resumes_inside_a_sheet_cut_partway(monkeypatch):
    """Sheet 1 small, sheet 2 30 KB: the hint must restart at sheet 2, not skip to sheet 3."""
    big = [f"A{row}: " + "giá trị " * 20 for row in range(1, 200)]
    sections = [(1, "Nhỏ", ["A1: tên"]), (2, "Lớn", big), (3, "Cuối", ["A1: x"])]
    sheets_reader(monkeypatch, sections)
    store = Store("bang.xlsx", b"PK")
    result = HarnessFileTools(store, uuid4()).read_range(
        store.row["id"], start=1, end=3
    )
    assert result.truncated is True
    assert result.continuation == "sheet:2-3"
    assert "start=2, end=3" in result.text
    assert "sheet 2 chỉ hiện phần đầu" in result.text
    # Read alone, sheet 2 shows more of itself; it is still too big, so the hint moves on.
    alone = HarnessFileTools(store, uuid4()).read_range(store.row["id"], start=2, end=3)
    assert alone.continuation == "sheet:3-3"
    assert "sheet 2 dài hơn giới hạn một lần đọc" in alone.text


def test_read_range_complete_sheets_continue_after_the_last_one(monkeypatch):
    rows = [f"A{row}: " + "x" * 100 for row in range(1, 120)]
    sections = [(1, "Một", rows[:60]), (2, "Hai", rows), (3, "Ba", ["A1: y"])]
    sheets_reader(monkeypatch, sections)
    store = Store("bang.xlsx", b"PK")
    result = HarnessFileTools(store, uuid4()).read_range(
        store.row["id"], start=1, end=1
    )
    assert result.truncated is False and result.continuation is None
    whole = HarnessFileTools(store, uuid4()).read_range(store.row["id"], start=1)
    assert whole.continuation == "sheet:2-3"


def test_file_tools_pass_the_verifier_code_through(monkeypatch):
    """A refused upload keeps its finite code (e.g. text_encoding_unsupported) in every tool."""
    from src.application.services.file_storage_policy import StoragePolicyError

    def refused(*args, **kwargs):
        raise StoragePolicyError("text_encoding_unsupported", 415)

    monkeypatch.setattr("src.infrastructure.file_verifier.verify_file", refused)
    monkeypatch.setattr("apps.harness.chat_tools.verify_file", refused, raising=False)
    for name in ("bang.csv", "bang.xlsx"):
        store = Store(name, "Họ tên".encode("utf-16"))
        tools = HarnessFileTools(store, uuid4())
        for call in (
            lambda: tools.read_range(store.row["id"], start=1),
            lambda: tools.grep(store.row["id"], "tên"),
            lambda: tools.outline(store.row["id"]),
        ):
            with pytest.raises(FileToolError) as error:
                call()
            assert (error.value.code, error.value.status) == (
                "text_encoding_unsupported",
                415,
            )


def test_cut_section_read_keeps_its_notes_inside_the_observation_bound(monkeypatch):
    """The cut note and continuation hint used to fall past the agent's 16 KiB head cut."""
    from types import SimpleNamespace
    from uuid import uuid4

    from src.application.services import harness_file_tools as module
    from src.application.services.agent_loop import OBSERVATION_BYTES, bound_observation

    tools = module.HarnessFileTools(SimpleNamespace(), uuid4())
    row = {"id": str(uuid4()), "name": "big.xlsx", "sha256": "0" * 64}
    monkeypatch.setattr(tools, "_resolve", lambda reference: ("files", row))
    filler = "ô" * module.BODY_BYTES  # two bytes each: well over the body budget

    def read(kind, found, start, end):
        return dict(body=filler, included=[1, 2], total=3, truncated=True, partial=True)

    monkeypatch.setattr(tools, "_read", read)
    result = tools.read_range(row["id"], start=1)
    assert len(result.text.encode()) <= OBSERVATION_BYTES
    kept, cut = bound_observation(result.text)
    assert not cut
    assert "[Đã cắt:" in kept and "[Còn tiếp:" in kept


def oversized_pdf(monkeypatch, total):
    """Serve pages of about 20 KB each, larger than one read's body budget."""

    def extract(stream, *, max_file_bytes, first, text_budget):
        pages = [
            {
                "page_number": number,
                "text": "\n".join(
                    f"dòng {line} của trang {number}" for line in range(1, 1000)
                ),
            }
            for number in range(first, total + 1)
        ]
        return pages, total

    monkeypatch.setattr("src.infrastructure.pdf_extractor.extract_pdf_range", extract)


@pytest.mark.parametrize("total", [1, 3])
def test_read_range_says_when_a_single_pdf_page_was_cut(monkeypatch, total):
    """Review round 3: a 20 KB page ended mid-line with no note, and the hint skipped it."""
    from src.application.services.agent_loop import bound_observation

    oversized_pdf(monkeypatch, total)
    store = Store("bao-cao.pdf", b"%PDF-1.7")
    result = HarnessFileTools(store, uuid4()).read_range(store.row["id"], start=1)
    assert result.truncated is True
    assert result.citations[0].locator == "page:1-1"
    assert "dòng 999 của trang 1" not in result.text
    kept, cut = bound_observation(result.text)
    assert not cut
    assert "[Đã cắt: page 1 dài hơn giới hạn một lần đọc, chỉ hiện phần đầu.]" in kept
    if total == 1:
        assert result.continuation is None and "[Còn tiếp:" not in kept
    else:
        assert result.continuation == "page:2-3"
        assert "start=2, end=3" in kept


def test_read_range_pdf_pages_that_fit_get_no_cut_note(monkeypatch):
    def extract(stream, *, max_file_bytes, first, text_budget):
        return [
            {"page_number": 1, "text": "ngắn"},
            {"page_number": 2, "text": "gọn"},
        ], 2

    monkeypatch.setattr("src.infrastructure.pdf_extractor.extract_pdf_range", extract)
    store = Store("bao-cao.pdf", b"%PDF-1.7")
    result = HarnessFileTools(store, uuid4()).read_range(store.row["id"], start=1)
    assert result.truncated is False and result.continuation is None
    assert "[Đã cắt:" not in result.text


@pytest.mark.parametrize("following", [0, 2])
def test_read_range_says_when_a_single_text_line_was_cut(following):
    """One 20 KB line is larger than a read: it is cut with a note and the hint moves on."""
    from src.application.services.agent_loop import bound_observation

    body = ("đ" * 10000 + "\n" + "sau\n" * following).encode()
    store = Store("mot-dong.txt", body)
    result = HarnessFileTools(store, uuid4()).read_range(store.row["id"], start=1)
    kept, cut = bound_observation(result.text)
    assert not cut and result.truncated is True
    assert "[Đã cắt: line 1 dài hơn giới hạn một lần đọc, chỉ hiện phần đầu.]" in kept
    if following:
        assert result.continuation == f"line:2-{following + 1}"
    else:
        assert result.continuation is None


def test_read_range_says_when_a_single_docx_line_was_cut(monkeypatch):
    from apps.harness import attachments

    lines = ["ô" * 10000, "dòng hai"]
    monkeypatch.setitem(
        attachments.OFFICE_READERS,
        "docx",
        (lambda stream: "view", lambda view: [(1, None, lines)]),
    )
    store = Store("ghi-chu.docx", b"PK")
    result = HarnessFileTools(store, uuid4()).read_range(store.row["id"], start=1)
    assert result.continuation == "line:2-2"
    assert "[Đã cắt: line 1 dài hơn giới hạn một lần đọc" in result.text
