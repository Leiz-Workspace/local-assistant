"""Regression tests for the agent file tools: whole-file grep, honest ranges and off-loop work."""

import asyncio
import io
import threading
import time
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import chat_tools
from src.application.services.harness_file_tools import (
    MAX_OUTPUT_BYTES,
    FileToolError,
    HarnessFileTools,
)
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


def test_grep_reports_every_match_and_marks_the_cap():
    store = Store("hop-dong.txt", long_text())
    tools = HarnessFileTools(store, uuid4())
    result = tools.grep(store.row["id"], "hợp đồng", max_matches=5)
    assert result.total_matches == 599 and result.truncated is True
    assert result.text.count("\n[") >= 5 and "[Hiện 5/599 kết quả" in result.text
    lines = [line.split("]")[0] for line in result.text.split("\n")[1:-1]]
    assert lines[:3] == ["[1", "[2", "[3"] and lines[-2:] == ["[598", "[599"]
    assert "594 kết quả ở giữa" in lines[3]


def test_grep_shows_the_first_and_the_last_lines_within_its_bound():
    """Asked for the last error, the model saw only the first lines a search found."""
    store = Store("may-chu.log", long_text(4000))
    result = HarnessFileTools(store, uuid4()).grep(store.row["id"], "hợp đồng")
    assert result.total_matches == 4000 and result.truncated is True
    assert "\n[1] Điều 1." in result.text and "\n[4000] Điều 4000." in result.text
    assert "[Hiện 50/4000 kết quả, gồm các kết quả đầu và cuối" in result.text
    assert len(result.text.encode()) <= MAX_OUTPUT_BYTES


def test_grep_reads_a_bar_as_several_words():
    store = Store("a.log", b"INFO 1\nERROR 2\nx|y 3\nFATAL 4\ny 5\n")
    tools = HarnessFileTools(store, uuid4())
    either = tools.grep(store.row["id"], "ERROR | fatal")
    assert either.total_matches == 2 and either.truncated is False
    lines = "[2] ERROR 2\n[4] FATAL 4\n[Đủ 2 kết quả.]"
    assert f"{lines}\n[Số dòng có từng từ: “error” 1, “fatal” 1.]" in either.text
    assert tools.grep(store.row["id"], "x|y").total_matches == 2
    assert tools.grep(store.row["id"], "|").total_matches == 1
    assert tools.grep(store.row["id"], "||").total_matches == 0


def test_a_header_that_names_the_words_does_not_hide_their_lines():
    store = Store("a.log", b"# levels: ERROR|FATAL\nINFO 1\nERROR 2\nFATAL 3\n")
    found = HarnessFileTools(store, uuid4()).grep(store.row["id"], "ERROR|FATAL")
    assert "[3] ERROR 2\n[4] FATAL 3" in found.text and found.total_matches == 3


def test_a_search_is_whole_once_all_lines_of_one_word_are_shown():
    rows = [f"INFO yeu cau {n}" for n in range(1, 4001)]
    rows[0] = "# muc: ERROR|INFO"
    rows[36], rows[3979] = "ERROR yeu cau 37", "ERROR yeu cau 3980"
    store = Store("may-chu.log", "\n".join(rows).encode())
    tools = HarnessFileTools(store, uuid4())

    def whole(words):
        return tools.grep(store.row["id"], words).covered is not None

    assert whole("ERROR") and whole("ERROR|yeu cau") and whole("yeu cau|ERROR|khong co")
    # Found in part only, or nowhere; the line that lists the words shows none of them.
    assert not whole("yeu cau") and not whole("INFO|yeu cau")
    assert not whole("yeu cau|khong co") and not whole("khong co")


def test_a_word_of_every_line_does_not_hide_the_lines_of_another():
    rows = [f"INFO yeu cau {n} xong" for n in range(1, 4001)]
    rows[36], rows[3979] = "ERROR yeu cau 37", "ERROR yeu cau 3980"
    store = Store("may-chu.log", "\n".join(rows).encode())
    tools = HarnessFileTools(store, uuid4())
    for words in ("ERROR|yeu cau", "yeu cau|ERROR"):
        found = tools.grep(store.row["id"], words)
        assert "[37] ERROR" in found.text and "[3980] ERROR" in found.text
        assert "[1] INFO" in found.text and "[4000] INFO" in found.text
        assert "“error” 2" in found.text and "“yeu cau” 4000" in found.text
        assert found.total_matches == 4000 and found.truncated is True
        assert "[Hiện 50/4000 kết quả" in found.text
        assert len(found.text.encode()) <= MAX_OUTPUT_BYTES
    long = "\n".join(f"tu{n} " + "dài " * 400 for n in range(60))
    store = Store("dai.txt", long.encode())
    many = HarnessFileTools(store, uuid4()).grep(
        store.row["id"], "|".join(f"tu{n}" for n in range(60))
    )
    assert "[1] tu0" in many.text and many.truncated is True
    assert len(many.text.encode()) <= MAX_OUTPUT_BYTES


def test_grep_reads_every_sheet_of_a_workbook(monkeypatch):
    from apps.harness import attachments

    sections = [(1, "Tháng 1", ["A1: Tên"]), (2, "Tháng 2", ["A9: Nguyễn Văn An"])]
    monkeypatch.setitem(
        attachments.MARKED_READERS,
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
            attachments.MARKED_READERS,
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
    monkeypatch.setattr(chat_tools, "EXTRACTION_WAIT_SECONDS", 0.05)
    monkeypatch.setattr("apps.harness.attachments.EXTRACTIONS", 1)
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
    monkeypatch.setattr(chat_tools, "EXTRACTION_WAIT_SECONDS", 0.05)
    monkeypatch.setattr("apps.harness.attachments.EXTRACTIONS", 1)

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
        attachments.MARKED_READERS,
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
        attachments.MARKED_READERS,
        "docx",
        (lambda stream: "view", lambda view: [(1, None, lines)]),
    )
    store = Store("ghi-chu.docx", b"PK")
    result = HarnessFileTools(store, uuid4()).read_range(store.row["id"], start=1)
    assert result.continuation == "line:2-2"
    assert "[Đã cắt: line 1 dài hơn giới hạn một lần đọc" in result.text


PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


def file_calls(tools, reference):
    return (
        lambda: tools.outline(reference),
        lambda: tools.read_range(reference),
        lambda: tools.grep(reference, "IHDR"),
    )


@pytest.mark.parametrize("name", ["anh.png", "ANH.JPG", "anh.jpeg", "anh.webp"])
def test_file_tools_refuse_a_kept_picture(name):
    """A picture passes the verifier; its bytes came back as text lines and grep matches."""
    store = Store(name, PNG)
    for call in file_calls(HarnessFileTools(store, uuid4()), store.row["id"]):
        with pytest.raises(FileToolError) as error:
            call()
        assert (error.value.code, error.value.status) == ("file_is_picture", 415)


@pytest.mark.asyncio
async def test_a_refused_picture_frees_the_extraction_slot():
    store = Store("anh.png", PNG)
    app = SimpleNamespace(state=SimpleNamespace())
    registry = registry_for(store, app)
    with pytest.raises(RuntimeError) as error:
        await registry.execute(
            "file.grep", {"file_id": store.row["id"], "pattern": "IHDR"}
        )
    assert error.value.code == "file_is_picture"
    await asyncio.sleep(0)
    assert not app.state.attachment_slot.locked()


def pdf_tools(monkeypatch, texts, step=None):
    """Serve a PDF with these page texts, at most ``step`` pages an extractor pass."""

    def extract(stream, *, max_file_bytes, first, text_budget):
        pages = [
            {"page_number": number, "text": text}
            for number, text in enumerate(texts, 1)
            if number >= first
        ]
        return pages[:step], len(texts)

    monkeypatch.setattr("src.infrastructure.pdf_extractor.extract_pdf_range", extract)
    store = Store("quet.pdf", b"%PDF-1.7")
    return HarnessFileTools(store, uuid4()), store.row["id"]


def test_grep_names_the_scanned_pages_it_could_not_search(monkeypatch):
    """Pages 13-40 are scans: 'No matches.' alone said that the word is not in the file."""
    tools, reference = pdf_tools(monkeypatch, ["hợp đồng"] * 12 + [" \n"] * 28)
    missing = tools.grep(reference, "tiền phạt")
    assert (
        "No matches." in missing.text
        and "[Trang 13–40 (tổng 28 trang) không" in missing.text
    )
    assert "chưa đọc và chưa tìm chữ trong ảnh" in missing.text
    assert missing.total_matches == 0
    found = tools.grep(reference, "hợp đồng")
    assert "[page:12] hợp đồng" in found.text and "[Trang 13–40 (" in found.text
    assert found.total_matches == 12


def test_grep_collects_scanned_pages_over_every_pass(monkeypatch):
    """Garbled and letterless pages count too, as they do when a file is attached."""
    texts = ["", "chữ", "(cid:12)(cid:9)", "\ufffd\ufffd\ufffd", "7", "chữ"]
    tools, reference = pdf_tools(monkeypatch, texts, step=2)
    assert "[Trang 1, 3–5 (tổng 4 trang) không" in tools.grep(reference, "mất").text


def test_a_pdf_with_text_on_every_page_gets_no_scan_note(monkeypatch):
    tools, reference = pdf_tools(monkeypatch, ["một", "hai"])
    assert tools.grep(reference, "ba").text.endswith("\nNo matches.")
    assert "không có lớp chữ" not in tools.read_range(reference).text


def test_the_scan_note_stays_inside_the_output_bound(monkeypatch):
    """Every second page of 1000 is a scan and the matches fill the output."""
    texts = ["" if number % 2 else "khoản " + "ô" * 900 for number in range(1, 1001)]
    tools, reference = pdf_tools(monkeypatch, texts)
    result = tools.grep(reference, "khoản")
    assert len(result.text.encode()) <= MAX_OUTPUT_BYTES
    assert "23, … (tổng 500 trang) không có lớp chữ" in result.text
    assert f"/{result.total_matches} kết quả" in result.text


def test_read_range_names_only_the_scanned_pages_it_showed(monkeypatch):
    tools, reference = pdf_tools(monkeypatch, ["một", "", "", "bốn", ""])
    result = tools.read_range(reference, start=1, end=4)
    assert "[Trang 2–3 (tổng 2 trang) không có lớp chữ" in result.text
    assert result.citations[0].locator == "page:1-4"
    assert "không có lớp chữ" not in tools.read_range(reference, start=4, end=4).text


def test_a_cut_read_keeps_its_scan_note_and_its_hint(monkeypatch):
    """Many page ranges, a body at the budget and a hint still fit one observation."""
    # Pages 801-1000 alternate between a scan and text; the body fills at about page 850.
    texts = ["đ"] * 800 + ["" if number % 2 else "đ" * 75 for number in range(200)]
    tools, reference = pdf_tools(monkeypatch, texts)
    result = tools.read_range(reference, start=801, end=1000)
    assert result.continuation is not None and "[Còn tiếp:" in result.text
    assert ", … (tổng " in result.text
    assert len(result.text.encode()) <= MAX_OUTPUT_BYTES


@pytest.mark.skipif(
    not Path("/usr/bin/bwrap").is_file(), reason="needs the bubblewrap sandbox"
)
def test_a_real_pdf_page_without_a_text_layer_is_named(monkeypatch):
    """The fixture's third page has no text layer; the real extractor reads the file."""
    path = Path(__file__).parent / "fixtures/pdf/native-pages.pdf"
    store = Store("mau.pdf", b"")
    # The sandbox needs a real file descriptor, which the in-memory store does not have.
    monkeypatch.setattr(store, "open", lambda *args: (None, path.open("rb")))
    tools, reference = HarnessFileTools(store, uuid4()), store.row["id"]
    note = "[Trang 3 (tổng 1 trang) không"
    assert note in tools.grep(reference, "không-có-từ").text
    assert note in tools.read_range(reference).text


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        ("Hợp đồng.doc", "Hợp đồng.docx"),
        ("so quy.xls", "so quy.xlsx"),
        ("so quy.xls", "so quy.csv"),
        ("bai giang.ppt", "bai giang.pdf"),
        ("ho so.zip", "ho so.zip.txt"),
        ("so do.svg", "so do.png"),
        ("họp.m4a", "họp.m4a.txt"),
    ],
)
def test_a_converted_file_is_found_by_the_name_it_was_sent_under(sent, kept):
    """The person still calls it so; another name of the same stem finds nothing."""
    store, owner = Store(kept, b"x"), uuid4()
    assert chat_tools.resolve_stored(store, owner, sent.upper()) == ("files", store.row)
    with pytest.raises(chat_tools.ToolFailure):
        chat_tools.resolve_stored(store, owner, kept.rpartition(".")[0] + ".md")


def test_a_converted_attachment_of_this_turn_is_not_taken_for_an_older_one():
    """The file sent now was not kept, so the older one of that name does not stand in."""
    store = Store("hop dong.docx", b"old")
    call = SimpleNamespace(attachments=("hop dong.docx",), attachment_ids=(None,))
    with pytest.raises(chat_tools.ToolFailure) as error:
        chat_tools.resolve_stored(store, uuid4(), "hop dong.doc", call)
    assert error.value.code == "file_not_kept"
